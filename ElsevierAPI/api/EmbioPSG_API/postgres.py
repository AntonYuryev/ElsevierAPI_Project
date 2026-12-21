import psycopg2,ast,re,threading
from psycopg2.pool import ThreadedConnectionPool
from contextlib import contextmanager
from psycopg2.sql import SQL,Identifier,Literal
from psycopg2.extras import Json
from collections import defaultdict
from contextlib import closing
from time import sleep
from ..ResnetAPI.NetworkxObjects import PSRelation,RELATIONID, PSObject
from ...utils.utils import ThreadPoolExecutor,time,as_completed,load_api_config,print_error_info,execution_time,deterministic_hash64,unpack
from ...utils.pandas.panda_tricks import df,pd
from ..ResnetAPI.references import AUTHORS,JOURNAL,MEDLINETA,SENTENCE,PUBYEAR,TITLE,Reference, ARTICLE_ID_TYPES,REFERENCE_POSTGRES_COLS
import numpy as np

#  !!!!!!!!!!!!!!!!!RELATIONID != RELATION_ID !!!!!!!!!!!!!!!!
SNIPPET_ID = 'unique_id'
MAX_READ_CONNECTIONS = 8 # connections used in parallel by reference/scopus queries
RELATION_ID = 'id'
REFID2ATTR = {'doi':'DOI','pmid':'PMID','embase':'EMBASE','pii':'PII', 'pui':'PUI','nct_id':'NCT ID','title':TITLE}#,'clinvar_rcv_id':'Clinvar RCV ID'}
#DB_SCHEMA = 'resnet18'
DB_SCHEMA = 'resnetcustomnov'

SENTENCE_PROPS = {'msrc':SENTENCE,'organism':'Organism','source':'Source','textmods':'TextMods','organ':'Organ','tissue':'Tissue',
  'biomarkertype':'BiomarkerType', 'celllinename':'CellLineName','celltype':'CellType', 'px':'pX','quantitativetype':'QuantitativeType',
  'changetype':'ChangeType','collaborator':'Collaborator','company':'Company','condition':'Condition',
  'experimental_system':'Experimental System','intervention':'Intervention','percent':'Percent',
  'phase':'Phase','start':'Start', 'studytype':'StudyType','trialstatus':'TrialStatus','url':'URL'}

COLUMN2ATTR = {'authors':AUTHORS,'title':TITLE,'pubyear':PUBYEAR,'journal':JOURNAL,'medlineta':MEDLINETA,
               'issn':'ISSN','essn':'ESSN','id':'Postgres ID'}

SCOPUS_DATA = {'citation_type':'Article type', 'citation_count':'Citations', 'fwci':'FWCI', 
'fwci_perc':f'FWCI %ile', 'citation_count_ns':'Non-self citations', 'fwci_ns':'Non-self FWCI', 
'fwci_perc_ns':f'Non-self FWCI %ile', 'citescore2024':'CiteScore2024', 
'min_asjc_citescore_percentile_raw':f'CiteScore %ile', 'patent_citation_count':'Patent citations', 
'corporate':'Corporate', 'num_refs':'References', 'independent_ref_count':'Independent References', 
'document_score':'Document score', 'relation_score':'Relation score'}

IDENTIFIER_COLUMNS = {attr:column for column,attr in REFID2ATTR.items()}


#reference table columns:
#column_name	data_type	character_maximum_length	is_nullable
#unique_id	bigint		NO
#authors	text		YES
#biomarkertype	text		YES
#celllinename	text		YES
#cellobject	text		YES
#celltype	text		YES
#changetype	text		YES
#collaborator	text		YES
#company	text		YES
#condition	text		YES
#doi	text		YES
#embase	text		YES
#c	text		YES
#essn	text		YES
#experimental_system	text		YES
#intervention	text		YES
#issn	text		YES
#journal	text		YES
#medlineta	text		YES
#mode_of_action	text		YES
#mref	text		YES
#msrc	text		YES
#nct_id	text		YES
#organ	text		YES
#organism	text		YES
#percent	text		YES
#phase	text		YES
#phenotype	text		YES
#pii	text		YES
#pmid	text		YES
#pubversion	text		YES
#pubyear	integer		YES
#pui	text		YES
#px	double precision		YES
#quantitativetype	text		YES
#source	text		YES
#start	text		YES
#studytype	text		YES
#textmods	text		YES
#textref	text		YES
#tissue	text		YES
#title	text		YES
#trialstatus	text		YES
#url	text		YES
#id	bigint		YES
#unique_ref	text		YES


_SQL_IDENT = re.compile(r'^[A-Za-z_][A-Za-z0-9_]{0,62}$')
_SQL_COMPARATORS = {'=','<','>','<=','>=','<>','!='}

def _safe_ident(name:str)->str:
  '''SQL identifiers (schema, table, column names) cannot be bound as parameters, so they are validated strictly'''
  if not isinstance(name,str) or not _SQL_IDENT.match(name):
    raise ValueError(f'Invalid SQL identifier: {name!r}')
  return name


class _RefJob:
  '''One reference-retrieval future with the relation ids it was submitted for.
  claimed: a thread has taken the job over to turn its rows into References; done is set when rel2refDict has them.'''
  __slots__ = ('future','ids','claimed','done','error')
  def __init__(self, future, ids:set):
    self.future = future
    self.ids = ids
    self.claimed = False
    self.done = threading.Event()
    self.error = None


class PostgreSQL:
  def __init__(self, APIconfig:dict={}):
    if not APIconfig:
      APIconfig = load_api_config()
    self.schema = _safe_ident(APIconfig.get('postgreSQschema', DB_SCHEMA))
    self.rel2refDict = dict() # {int(relid):[Reference]}
    self.executor = ThreadPoolExecutor(thread_name_prefix='postgres')
    self.futures = [] # futures of reference retrieval
    # ids of relations whose references were already requested (by an earlier or still running future): they are
    # not submitted again. rel2refDict is filled only when load_refs() drains the futures, so it cannot tell
    # submit_refs() what is already on its way.
    self.submitted_ids = set() # {int(relid)}
    # Threads: self.futures and self.rel2refDict are shared by parallel ranking tasks -> every change is made under _refs_lock.
    # Reference queries do not use self.db: each runs on its own connection from a small pool (read_conn)
    self._refs_lock = threading.RLock()
    self._pool_lock = threading.Lock()
    self._pool = None
    self._conn_slots = threading.BoundedSemaphore(MAX_READ_CONNECTIONS)
    
    try:
      self.conn_params = dict(
          database = APIconfig['postgreSQLdb'],
          host = APIconfig['postgreSQLhost'],
          user = APIconfig['postgreSQLuser'],
          password = APIconfig['postgreSQLpswd'],
          port = APIconfig['postgreSQLport']
        )
      self.db = psycopg2.connect(**self.conn_params)
      print('Connected to Postgres')
    except Exception as e:
      self.db = None
      print("Error connecting to PostgreSQL:", e)

  def close(self):
    """
    Closes the connection to PostgreSQL.
    """
    if self.db:
      self.db.close()
      print('Postgres connection closed')


  @contextmanager
  def read_conn(self):
    '''
    A connection of its own for the calling thread (psycopg2 cursors of one connection run one after another, and a
    rollback on a shared connection ends the transaction of every other thread). At most MAX_READ_CONNECTIONS are open;
    further callers wait. The transaction is rolled back (read-only use) and the connection returned to the pool.
    '''
    if self.db is None or not hasattr(self,'conn_params'):
      raise RuntimeError('No connection to Postgres')
    with self._pool_lock:
      if self._pool is None:
        self._pool = ThreadedConnectionPool(1,MAX_READ_CONNECTIONS,**self.conn_params)
    with self._conn_slots:
      conn = self._pool.getconn()
      try:
        yield conn
      finally:
        try:
          conn.rollback()
        except Exception:
          pass
        self._pool.putconn(conn)


  def full_table_name(self,table:str):
    return f'{self.schema}.{table}'


  def get_relprops(self,relations_id:list[str]):
    relid_str = ','.join(str(int(i)) for i in relations_id) # ints only
    sql = f"SELECT * FROM {self.schema}.control WHERE {self.schema}.control.id IN ({relid_str})"

    with self.db.cursor() as cur:
        cur.execute(sql)
        data = cur.fetchall()
        colnames = [desc[0] for desc in cur.description]

    return df.from_rows(data, columns=colnames)
  

  @staticmethod
  def _comparator(sign:str)->str:
    if sign not in _SQL_COMPARATORS:
      raise ValueError(f'Invalid SQL comparator: {sign!r}')
    return sign


  def get_stats(self,table:str, columns:list[str],filter:dict[str:tuple[str,int]]=dict()):
    '''
    input:
      filter = {columns_name:(sign,value)}
    '''
    count_str = ','.join([f'count({_safe_ident(c)})' for c in columns])
    count_str += ',count(*)'
    sql = f'SELECT {count_str} from {self.schema}.{_safe_ident(table)}'
    if filter:
      clauses = [f'{_safe_ident(colname)} {self._comparator(value[0])} {float(value[1])!r}' for colname,value in filter.items()]
      sql += ' WHERE '+ ' AND '.join(clauses)
    with self.db.cursor() as cur:
      cur.execute(sql)
      data = cur.fetchall()
      counts = list(data[0])
      row_count = counts[-1]
      result_str = f'"{table}" table has {row_count} rows\n'
      for i,count in enumerate(counts[:-1]):
        result_str += f'{columns[i]}: {count}\n'
      print('Counts:\n'+result_str)
      return
    

  def averages(self,table:str, columns:list[str],min_values:dict[str:tuple[str,int]]=dict()):
    '''
    input:
      filter = {columns_name:(sign,value)}
    '''
    count_str = ','.join([f'AVG({_safe_ident(c)})' for c in columns])
    sql = f'SELECT {count_str} from {self.schema}.{_safe_ident(table)}'
    if min_values:
      clauses = [f'{_safe_ident(colname)} {self._comparator(value[0])} {float(value[1])!r}' for colname,value in min_values.items()]
      sql += ' WHERE '+ ' AND '.join(clauses)
    with self.db.cursor() as cur:
      cur.execute(sql)
      data = cur.fetchall()
      averages = list(data[0])
      result_str = ''
      for i,average in enumerate(averages):
        result_str += f'Average of {columns[i]}: {average:.2f}\n'
      print(result_str)
      return averages
    
  
  def execute_sql(self, sql:str):
    with self.db.cursor() as cur:
      cur.execute(sql)
      data = cur.fetchall()
      return list(data)


  def plot_distribution(self,table:str,columns:list[str],outdir=''):
    my_df = df(columns=columns)
    for col in columns:
      sql = f'SELECT {_safe_ident(col)} FROM {self.schema}.{_safe_ident(table)}'
      with self.db.cursor() as cur:
        cur.execute(sql)
        rows = [list(r) for r in cur.fetchall()]
        my_df[col] = rows

    print(f'Will plot distribution for {columns} in {table} with {len(my_df)} rows')
    my_df.plot_distribution(columns,outdir=outdir)
    return
  

  def sql2df(self,sql:str):
    with self.db.cursor() as cur:
      cur.execute(sql)
      rows = cur.fetchall()
      colnames = [desc[0] for desc in cur.description]
      rows = [list(r) for r in rows]
      return df.from_rows(rows,columns=colnames)


  def get_refs(self,relations_id:set[str]):
    new_relids = set(map(int, relations_id))
    new_relids = new_relids.difference(self.rel2refDict)
    if not new_relids:
      return pd.DataFrame(columns=[SNIPPET_ID,'textref'])
    sql = f"SELECT * FROM {self.schema}.reference WHERE {self.schema}.reference.id = ANY(%s)"

    for attempt in range(3):
      try:
        with self.read_conn() as conn, conn.cursor() as cur:
          cur.execute(sql, (list(new_relids),))
          rows = cur.fetchall()
          colnames = [desc[0] for desc in cur.description]
        rows = [list(r) for r in rows]
        ref_pd = pd.DataFrame(rows,columns=colnames)
        return ref_pd
      except Exception as e:
        print(f'Fetching references from Postgres with SQL {sql[:255]} has finished with error:')
        print_error_info(e)
        sleep(2**attempt)
    print(f'Failed to fetch references from Postgres after 3 attempts with SQL {sql[:255]}')
    with self._refs_lock:
      self.submitted_ids.difference_update(new_relids) # allow a later retry
    return pd.DataFrame()
    
    

  def submit_refs(self, relations_ids:set[str],batch_size=50000):
    """
      submits reference fetching job to ThreadPoolExecutor future that is added to self.futures
    """
    if relations_ids:
      if len(relations_ids) > batch_size:
        print(f'Submitting reference retrieval for {len(relations_ids)} relations to Postgres executor in batches of {batch_size}')
      
      with self._refs_lock:
        # only the ids that no earlier future has requested yet
        relid_list = [i for i in {int(r) for r in relations_ids} if i not in self.submitted_ids and i not in self.rel2refDict]
        self.submitted_ids.update(relid_list)
      skipped = len(relations_ids) - len(relid_list)
      if skipped > 0:
        print(f'Skipped {skipped} out of {len(relations_ids)} relations: references already requested')
      for i in range(0, len(relid_list), batch_size):
        batch = set(relid_list[i:i+batch_size])
        future = self.executor.submit(self.get_refs,batch)
        with self._refs_lock:
          self.futures.append(_RefJob(future,batch))


  def scopus_data(self, refids:list[int]):
    '''
      scopus_data.reference_id is joined with reference.unique_id
    '''
    refid_str = ','.join(str(int(i)) for i in refids) # ints only
    sql = f"SELECT * FROM {self.schema}.scopus_data WHERE {self.schema}.scopus_data.reference_id IN ({refid_str})"
    try:
      with self.read_conn() as conn, conn.cursor() as cur:
        cur.execute(sql)
        rows = cur.fetchall()
        colnames = [desc[0] for desc in cur.description]
    except Exception as e:
      if getattr(e,'pgcode',None) == '42P01':
        print('Postgres does not have Scopus data') #
      else:
        print(f'Fetching Scopus data from Postgres with SQL {sql[:255]} has finished with error:')
        print(e)
      return pd.DataFrame()
      
    rows = [list(r) for r in rows]
    scopus_pd = pd.DataFrame(rows,columns=colnames)
    #no_list_cols = [col for col in scopus_pd.columns if col != 'author_ids_masked']
    #scopus_pd = scopus_pd.drop_duplicates(subset = no_list_cols,ignore_index=True)
    scopus_pd = scopus_pd.set_index('reference_id')
    return scopus_pd
  

  def __rows2refs(self,ref_pd:pd.DataFrame,scopus_pd:pd.DataFrame)->dict[str,list[Reference]]:
    '''
    output:
      {relation_id:[Reference]}
      scopus_data.reference_id is joined with reference.unique_id
    '''
    relid2refs = defaultdict(list)
    ref_idtypes = list(REFID2ATTR.keys())
    # plain dict rows instead of ref_pd.at[row,col] lookups (the latter is several times slower)
    # and one dictionary of the Scopus rows instead of scopus_pd.loc[[id]] for every reference
    scopus_rows = {}
    if not scopus_pd.empty:
      scopus_rows = scopus_pd[~scopus_pd.index.duplicated(keep='first')].to_dict('index') # in case of duplicates take the first one
    for row in ref_pd.to_dict('records'):
      relid = row[RELATION_ID]
      textref = row['textref']
      ref = dict()
      for idtype_idx, idtype in enumerate(ref_idtypes):
        refid = row[idtype]
        if not pd.isna(refid):
          ref = Reference(REFID2ATTR[idtype],refid)
          for idt in ref_idtypes[idtype_idx+1:]:
            id = row[idt]
            if not pd.isna(id):
              ref.Identifiers[REFID2ATTR[idt]] = id
          break

      if isinstance(ref,Reference):
        for col, attr in SENTENCE_PROPS.items():
          attr_val = row[col]
          if not pd.isna(attr_val):
            ref.add_sentence_prop(textref,attr,attr_val)

        for col, attr in COLUMN2ATTR.items():
          attr_val = row[col]
          if not pd.isna(attr_val):
            if attr in [PUBYEAR]:
              attr_val = int(attr_val)
            ref[attr] = [attr_val]

        ref_scopus_data = scopus_rows.get(int(row[SNIPPET_ID]))
        if ref_scopus_data is not None:
          ref.update({SCOPUS_DATA[k]:[v] for k,v in ref_scopus_data.items() if k in SCOPUS_DATA})

        ref.toAuthors()
        relid2refs[int(relid)].append(ref)

    return dict(relid2refs)


  def load_refs(self, relation_ids=None):
    """
    load self.rel2refDict
    input:
      relation_ids: ids of the relations the caller needs. Only the retrieval jobs that contain some of them are
        processed (other parallel ranking tasks do their own); None = process all pending jobs
    output:
      {embio_relation_id:[Reference]} - a copy, for the requested relations only when relation_ids is given
    """
    wanted_ids = None if relation_ids is None else {int(i) for i in relation_ids}
    # claim the jobs this call needs; the rows -> References conversion runs OUTSIDE the lock, so tasks that need
    # different jobs convert them at the same time and only wait for a job another task is already converting
    with self._refs_lock:
      wanted = [j for j in self.futures if not j.done.is_set() and (wanted_ids is None or not j.ids.isdisjoint(wanted_ids))]
      mine = []
      for j in wanted:
        if not j.claimed:
          j.claimed = True
          mine.append(j)
    first_error = None
    if mine:
      print(f'Got {len(mine)} Postgres futures to process')
    by_future = {j.future:j for j in mine}
    for fut in as_completed(list(by_future)):
      job = by_future[fut]
      try:
        ref_pd = fut.result()
        scopus_pd = self.scopus_data(set(ref_pd[SNIPPET_ID].to_list()))
        refs = self.__rows2refs(ref_pd,scopus_pd)
        with self._refs_lock:
          self.rel2refDict.update(refs)
      except BaseException as e:
        job.error = e
        if first_error is None: first_error = e
      finally:
        job.done.set()
    for j in wanted:
      if j not in mine:
        j.done.wait()
        if j.error is not None and first_error is None: first_error = j.error
    with self._refs_lock:
      self.futures = [j for j in self.futures if not j.done.is_set()]
      if mine:
        print(f'Cached references for {len(self.rel2refDict)} relations from Postgres')
      if first_error is not None:
        raise first_error
      # A COPY: the callers (NetworkxObjects.PSRelation.refs) pop what they use from the dictionary they get.
      # With submitted_ids a relation is requested from Postgres only once, so the pops must not empty self.rel2refDict,
      # otherwise a second graph with the same relation would find no references.
      if wanted_ids is None:
        return {k:list(v) for k,v in self.rel2refDict.items()}
      return {k:list(self.rel2refDict[k]) for k in wanted_ids if k in self.rel2refDict}


  def add_refs(self,to_rels:set[PSRelation]):
    '''
    input:
      to_rels: list of PSRelation objects that need references to be added
    output:
      to_rels with added references
    '''
    self.load_refs(unpack([rel[RELATIONID] for rel in to_rels]))
    add_counter = 0
    for rel in to_rels:
      for relid in rel[RELATIONID]:
        irelid = int(relid)
        if irelid in self.rel2refDict:
          self.submitted_ids.discard(irelid) # references were consumed: a later request must fetch them again
          new_refs = self.rel2refDict.pop(irelid) # use pop here to keep memory use down, assuming that each relation has around 10 refs, this should free up memory after processing 100 relations
          [rel.references.append(ref) for ref in new_refs if ref not in rel.references]
          add_counter += 1
    print(f'Added references to {add_counter} out of {len(to_rels)} relations')
    return to_rels
  
  
  def snippets_with(self,keywords:list[str])->dict[int,list[Reference]]:
    '''
    output:
      {relation_id:[Reference]},
      relation IDs for references containing any of the keywords in their sentences
    '''
    start = time.time()
    vrsn = self.schema
    sql = f'''SELECT * FROM {vrsn}.reference
          WHERE {vrsn}.reference.msrc ILIKE ANY (ARRAY[{','.join([f"\'%{str(kw).replace(chr(39),chr(39)*2)}%\'" for kw in keywords])}]);
      '''
    ref_pd = self.get_refs(sql)
    rel2refs = self.__rows2refs(ref_pd)
    print(f'Snippet search for keywords {keywords} found {len(rel2refs)} relations and {len(ref_pd)} snippets in {execution_time(start)}')
    return rel2refs
  

  def select_citation_score(self,rels:list[PSRelation]):
    relids = set()
    [relids.update(rel[RELATIONID]) for rel in rels if rel[RELATIONID]]
    #relid_str = ','.join([str(relid) for relid in relids])
  #  sql = f"""SELECT DISTINCT reference.id, relation_score
  #       FROM {self.schema}.reference, {self.schema}.scopus_data
  #        WHERE {self.schema}.reference.unique_id = {self.schema}.scopus_data.reference_id
  #        AND {self.schema}.reference.id IN ({relid_str})
  #        """
    sql = f"""SELECT DISTINCT control_attribute, relation_score
          FROM {self.schema}.control_attribute_summary
          WHERE control_attribute IN (%s)"""
    
    with self.db.cursor() as cur:
      try:
        cur.execute(sql, (tuple(relids),))
        rows = cur.fetchall()
        if rows:
          return {str(row[0]):row[1] for row in rows}
        else:
          return dict()
      except Exception as e:
        print(f'Error fetching citation score from Postgres for relation_ids {relids} with SQL {sql[:255]}:')
        print(e)
        self.db.rollback()
        return dict()


  def add_citation_score(self,rels:list[PSRelation]):
    relid2citation_score = self.select_citation_score(rels)
    rels_with_score = []
    for rel in rels:
      rel_ids = rel[RELATIONID]
      for rel_id in rel_ids:
        if rel_id in relid2citation_score:
          rel['Citation score'] = [round(relid2citation_score[rel_id], 4)]
          rels_with_score.append(rel)
          break # if one of the relation IDs has a citation score, add it to the relation and move on to the next relation
    print(f'\nAdded citation score to {len(rels_with_score)} out of {len(rels)} relations based on Scopus data from Postgres')
    return rels_with_score


  def add_column(self,_2df:df,using_sql:str, relid_col= RELATIONID, 
                 column_name='new_column', how2agg=None, new_col_dtype='string'):
    '''
    add a new column to the dataframe with a specified value for rows that have a relation ID, otherwise leave it as NA\n
    how2agg = min,max,avg.  Shows how to aggregate values for rows with list of relation IDs in string format (e.g. "[123,456,789]"),\n 
    if how2agg=None, will return a comma-separated list of values for the relation IDs in the list
    new_col_dtype = Int64, float, string, etc.  The dtype of the new column, used for proper NA handling and aggregation.  If how2agg is not None, new_col_dtype must be numeric.  If how2agg is None, new_col_dtype can be string to return comma-separated list of values.
    '''
    chunk_size = 10000
    number_of_batches = (len(_2df) // chunk_size) + 1
    print(f'Adding "{column_name}" to "{_2df._name_}" dataframe with {len(_2df)} rows using streaming cursor in batches of {chunk_size} for {number_of_batches} batches...')
    relid2prop = dict()
    with self.db.cursor(name=f'fetch{column_name.title()}') as srv_cur:
      srv_cur.itersize = chunk_size
      srv_cur.execute(using_sql)
      for row in srv_cur:
        relid2prop[row[0]] = row[1]

    print(f'Retreived {column_name} for {len(relid2prop)} relation IDs from Postgres, now mapping to dataframe...')
    
    relid_series = _2df[relid_col].astype(str).str.strip() # ensure that relation IDs are strings and strip any whitespace
    list_mask = relid_series.str.startswith('[') # mask for rows where relation ID is a list of relation IDs in string format (e.g. "[123,456,789]"), we will need to parse these and take the earliest publication year among the list of relation IDs
    scalar_relids = pd.to_numeric(relid_series[~list_mask], errors='coerce') # Vectorized fast path for scalar relation IDs.
    scalar_relids = scalar_relids.dropna().astype(int)
    my_dype = 'float' if how2agg == 'avg' else new_col_dtype
    default_val = '' if my_dype == 'string' else (np.nan if my_dype == 'float' else pd.NA)
    _2df[column_name] = pd.Series(default_val, index=_2df.index, dtype=my_dype) # nullable integer dtype to allow NA values
    _2df.loc[scalar_relids.index, column_name] = scalar_relids.map(relid2prop)
    mapped_count = _2df[column_name].notna().sum()
    print(f'Mapped {mapped_count} out of {len(_2df)} rows with scalar relation IDs, now processing list-like relation IDs...')

    # Parse list-like relation IDs and take the earliest mapped publication year.
    def list2list(relid_value:str):
      relid_list = list(map(int, ast.literal_eval(relid_value)))
      if how2agg is None or new_col_dtype == 'string':
        value_list = [str(relid2prop[relid]) for relid in relid_list if relid in relid2prop and relid2prop[relid] is not None]
        return f'{",".join(value_list)}'
      elif how2agg == 'min':
        values = [relid2prop[relid] for relid in relid_list if relid in relid2prop and relid2prop[relid] is not None]
        if values:
          return int(min(values)) if new_col_dtype == 'Int64' else float(min(values))
        return default_val
      elif how2agg == 'max':
        values = [relid2prop[relid] for relid in relid_list if relid in relid2prop and relid2prop[relid] is not None]
        if values:
          return int(max(values)) if new_col_dtype == 'Int64' else float(max(values))
        return default_val
      elif how2agg == 'avg':
        values = [relid2prop[relid] for relid in relid_list if relid in relid2prop and relid2prop[relid] is not None]
        if values:
          return float(sum(values)/len(values))
        return default_val
      else:
        raise ValueError(f'Unsupported aggregation method: {how2agg}')

    if list_mask.any():
      _2df.loc[list_mask, column_name] = relid_series[list_mask].apply(list2list)

    mapped_count = _2df[column_name].notna().sum()
    print(f"Finished mapping {column_name} for {_2df._name_} rows using streaming cursor")
    print(f'Mapped {mapped_count}' f' out of {len(_2df)} rows, {mapped_count/len(_2df)*100:.2f}% coverage')
    return _2df


  def add_1st_pubyear(self,_2df:df, relid_col= RELATIONID, pubyear_col='1stPubYear', stream=True):
    '''
    use stream to add 1st publication year to large number of RelationsIDs
    handles "relid_col" to be either a single relation ID or a list of relation IDs in string format (e.g. "[123,456,789]")
    '''
    chunk_size = 10000
    batch_counter = 0
    # ensure that relation IDs are strings and strip any whitespace
    number_of_batches = (len(_2df) // chunk_size) + 1
    if stream:
      sql = f'''SELECT id, MIN(pubyear) as first_pubyear
          FROM {self.schema}.reference
          WHERE {self.schema}.reference.pubyear IS NOT NULL
          GROUP BY id'''
      df_year = self.add_column(_2df, using_sql=sql, relid_col=relid_col, column_name=pubyear_col, how2agg='min', new_col_dtype='Int64')
    else: # batching without server-side cursor, not recommended for large number of relation IDs due to memory use, but can be faster for small number of relation IDs
      sql = f'''SELECT id::text AS id, MIN(pubyear) as first_pubyear
          FROM {self.schema}.reference
          WHERE {self.schema}.reference.id IN '''
      sql += '''(%s)
          GROUP BY id'''
      
      _2df[relid_col] = _2df[relid_col].astype(int).str.strip() 
      for idx in range(0, len(_2df), chunk_size):
        chunk = _2df.iloc[idx:idx+chunk_size][relid_col].to_list()
        #relid_str = ','.join([str(relid) for relid in set().union(*chunk[relid_col].to_list())])
        #sql = sql.format(relid_str=relid_str)
        # 'cursor_name' makes this a server-side cursor
        with self.db.cursor() as cur:
          try:
            cur.execute(sql, (tuple(set(chunk)),))
            rows = cur.fetchall()
            if rows:
              relid2pubyear = {row[0]: row[1] for row in rows}
              _2df[pubyear_col] = _2df[relid_col].map(relid2pubyear)
              batch_counter += 1
              print(f"Processed batch {batch_counter} of {number_of_batches}, {len(rows)} rows...")
          except Exception as e:
            print(f'Error fetching MIN PubYear from Postgres for relation_ids {chunk} with SQL {sql[:255]}:')
            print(e)
            self.db.rollback()
      df_year = _2df
      df_year[pubyear_col] = df_year[pubyear_col].astype('Int64')
    return df_year

  # node table columns:
  #column_name	data_type	character_maximum_length	is_nullable
  # id	bigint		NO
  # urn	text		YES
  # name	text		YES
  # nodetype	text		YES
  # attributes	ARRAY		YES
  
  # attr table columns:
  # column_name	data_type	character_maximum_length	is_nullable
  # id	bigint		NO
  # name	text		YES
  # value	text		YES
  def nodeid2prop(self,nodeids:list[str], prop:str)->dict[int,list[str]]:
    '''
    output:
      {nodeid:prop_value}
    '''
    id_str = ','.join([f"{nodeid}" for nodeid in nodeids])
    sql = f"""SELECT n.id::int AS id, a.value
              FROM {self.schema}.node as n
              JOIN {self.schema}.attr as a ON a.id = ANY(n.attributes)
              WHERE a.name = %s
              AND n.id = ANY(%s)"""
    
    node_ids = list(map(int, nodeids))
    with self.db.cursor() as cur:
      try:
        cur.execute(sql, (prop, node_ids))
        #colnames = [desc[0] for desc in cur.description]
        rows = cur.fetchall()
        if rows:
          nodeid2values = defaultdict(list)       
          [nodeid2values[row[0]].append(row[1]) for row in rows]
          return dict(nodeid2values)
        else:
          return dict()
      except Exception as e:
        print(f'Error fetching {prop} from Postgres for URNs {id_str} with SQL {sql[:255]}:')
        print(e)
        self.db.rollback()
        return dict()


  @staticmethod
  def attr_id(attr:str, value:str)->int:
    return deterministic_hash64(f"{attr}|{value}")


  def _insert_node_(self,node:PSObject):
    '''
    Inserts a node into the Postgres database.
    input:
      node: PSObject representing the node to be inserted
    '''
    node_attrs = []
    attr_ids = []
    for attr_name, attr_values in node.items():
      for val in attr_values:
        attr_id = self.attr_id(attr_name, val)
        attr_row = (attr_id, attr_name, val)
        node_attrs.append(attr_row)
        attr_ids.append(attr_id)

    sql = f"""INSERT INTO {self.schema}.node (id, urn, name, nodetype, attributes)
              VALUES (%s, %s, %s, %s, %s)"""
    with self.db.cursor() as cur:
      try:
        cur.execute(sql, (
          node['id'],
          node.get('urn'),
          node.get('name'),
          node.get('nodetype'),
          attr_ids
        ))
        self.db.commit()
      except Exception as e:
        print(f'Error inserting node {node["id"]} into Postgres:')
        print(e)
        self.db.rollback()

      if node_attrs:
        sql_attrs = f"""INSERT INTO {self.schema}.attr (id, name, value)
                        VALUES (%s, %s, %s)
                        ON CONFLICT (id) DO NOTHING"""
        with self.db.cursor() as cur:
          try:
            cur.executemany(sql_attrs, node_attrs)
            self.db.commit()
          except Exception as e:
            print(f'Error inserting node attributes for node {node["id"]} into Postgres:')
            print(e)
            self.db.rollback()


  def _insert_nodes_(self,nodes:list[PSObject])->int:
    '''
    Insert nodes and their attributes using UNNEST in a single transaction.
    Return the inserted node count; roll back and propagate database errors.
    '''
    if not nodes:
      return 0

    node_rows = []
    attributes = {}
    for node in nodes:
      node_id = node.neo4j_NodeID()
      attr_ids = []
      for attr_name, attr_values in node.items():
        for val in attr_values:
          attr_id = self.__class__.attr_id(attr_name, val)
          attributes[attr_id] = (attr_id, attr_name, str(val))
          attr_ids.append(attr_id)
      # Text array literals allow different attribute counts for each node.
      attr_array = '{' + ','.join(map(str, attr_ids)) + '}'
      node_rows.append((node_id, node.urn(), node.name(), node.objtype(), attr_array))

    node_sql = SQL(
      'INSERT INTO {}.{} (id, urn, name, nodetype, attributes) '
      'SELECT id, urn, name, nodetype, attributes::bigint[] '
      'FROM UNNEST(%s::bigint[], %s::text[], %s::text[], %s::text[], %s::text[]) '
      'AS incoming(id, urn, name, nodetype, attributes)'
      'ON CONFLICT (id) DO NOTHING'
    ).format(Identifier(self.schema), Identifier('node'))

    attr_sql = SQL(
      'INSERT INTO {}.{} (id, name, value) '
      'SELECT id, name, value FROM UNNEST(%s::bigint[], %s::text[], %s::text[]) '
      'AS incoming(id, name, value) ON CONFLICT (id) DO NOTHING'
    ).format(Identifier(self.schema), Identifier('attr'))

    INSERT_CHUNK_ROWS = 20000
    inserted_count = 0
    print(f'Inserting {len(node_rows)} nodes and {len(attributes)} attributes in chunks of {INSERT_CHUNK_ROWS} into Postgres')
    with self.db:
      with self.db.cursor() as cur:
        attribute_rows = list(attributes.values())
        for start in range(0, len(attribute_rows), INSERT_CHUNK_ROWS):
          chunk = attribute_rows[start:start + INSERT_CHUNK_ROWS]
          cur.execute(attr_sql, [list(values) for values in zip(*chunk)])
        for start in range(0, len(node_rows), INSERT_CHUNK_ROWS):
          chunk = node_rows[start:start + INSERT_CHUNK_ROWS]
          cur.execute(node_sql, [list(values) for values in zip(*chunk)])
          inserted_count += cur.rowcount
        print(f'Inserted {inserted_count} out of {len(node_rows)} nodes into Postgres')
    return inserted_count


  def refExists(self, ref:Reference, _4relid:int)->bool:
    matches = [
      (IDENTIFIER_COLUMNS[idtype], value)
      for idtype,value in ref.Identifiers.items()
      if idtype in IDENTIFIER_COLUMNS and value not in (None, '')
    ]
    if not matches:
      return False

    clauses = [SQL('{} = %s').format(Identifier(column)) for column,_ in matches]
    query = SQL(
      'SELECT EXISTS (SELECT 1 FROM {}.{} WHERE {} = %s AND ({}))'
    ).format(
      Identifier(self.schema), Identifier('reference'), Identifier(RELATION_ID),
      SQL(' OR ').join(clauses)
    )
    parameters = [_4relid] + [value for _,value in matches]
    with self.db.cursor() as cur:
      try:
        cur.execute(query, parameters)
        return bool(cur.fetchone()[0])
      except Exception:
        self.db.rollback()
        raise


  def refsNotExist(self, relid2refs:dict[int,list[Reference]])->dict[int,list[Reference]]:
    '''
    output:
      a list of identifiers containing the identifier value and relation ID that either empty or do not exist in the database
    '''
    refcount = sum(len(refs) for refs in relid2refs.values())
    print(f'Checking existence of {refcount} references for {len(relid2refs)} relations using all identifier types',flush=True)

    search4refs = []
    missing_positions = set()
    missing_refs = defaultdict(list)
  
    identifiers = [(ref.identifiers(ARTICLE_ID_TYPES), relid, ref) for relid,refs in relid2refs.items() for ref in refs]
    for position,(ids,relid,ref) in enumerate(identifiers):
      search4refs.append((position,ids,relid))
      
    if not search4refs:
      return dict(missing_refs)

    clauses = [
      SQL('(identifier_pair.value->>0 = {} AND reference_row.{} = identifier_pair.value->>1)').format(
        Literal(idtype), Identifier(column)
      )
      for idtype,column in IDENTIFIER_COLUMNS.items()
    ]
    query = SQL(
      'SELECT incoming.position '
      'FROM UNNEST(%s::integer[], %s::jsonb[], %s::bigint[]) '
      'AS incoming(position, ids, relid) '
      'WHERE NOT EXISTS (SELECT 1 FROM {}.{} AS reference_row '
      'CROSS JOIN LATERAL jsonb_array_elements(incoming.ids) AS identifier_pair(value) '
      'WHERE reference_row.{} = incoming.relid '
      'AND ({}))'
    ).format(
      Identifier(self.schema), Identifier('reference'),
      Identifier(RELATION_ID), SQL(' OR ').join(clauses)
    )
    def query_chunk(chunk:list)->list[int]:
      # psycopg2 serializes queries on a connection, so each chunk needs its own connection to run in parallel.
      conn = psycopg2.connect(**self.conn_params)
      try:
        conn.set_session(readonly=True, autocommit=True)
        positions,idtype2id,relids = zip(*chunk)
        parameters = [list(positions), [Json(ids) for ids in idtype2id], list(relids)]
        with conn.cursor() as cur:
          #sql_str = cur.mogrify(query, parameters).decode(conn.encoding) # for debug only
          cur.execute(query, parameters)
          return [row[0] for row in cur.fetchall()]
      finally:
        conn.close()

    QUERY_CHUNK_ROWS = 20000
    MAX_QUERY_THREADS = 8
    chunks = [search4refs[start:start + QUERY_CHUNK_ROWS] for start in range(0, len(search4refs), QUERY_CHUNK_ROWS)]
    with ThreadPoolExecutor(max_workers=min(MAX_QUERY_THREADS, len(chunks)), thread_name_prefix='RefsNotExist') as ex:
      futures = [ex.submit(query_chunk, chunk) for chunk in chunks]
      for future in as_completed(futures):
        missing_positions.update(future.result())

    for position in missing_positions:
      ids, relid, ref = identifiers[position]
      missing_refs[relid].append(ref) 

    missing_refcount = sum(len(refs) for refs in missing_refs.values())
    print(f'{missing_refcount} references out of {refcount} are not found in database', flush=True)
    return dict(missing_refs)


  def _insert_refs_(self, relid2refs:dict[int,list[Reference]])->int:
    '''
    Insert {relation_id: [missing references]} using one UNNEST statement and commit.
    Skip rows conflicting with unique or exclusion constraints and report inserted and skipped counts.
    Roll back and propagate other database errors.
    Return inserted row count.
    '''
    rows = []
    missing_ref_count = 0
    for relid, missing_refs in relid2refs.items():
      for ref in missing_refs:
        rows.extend(ref.postgres_refs(relid))
        missing_ref_count += 1

    if not rows:
      return 0

    columns = ['unique_id']+[column.lower().replace(' ', '_') for column in REFERENCE_POSTGRES_COLS]
    columns.extend([RELATION_ID, 'unique_ref'])
    if any(len(row) != len(columns) for row in rows):
      raise ValueError('Reference row length does not match the insert columns')

    numeric_types = {'unique_id':'bigint', RELATION_ID:'bigint', 'pubyear':'integer', 'px':'double precision'}
    expressions = [
      SQL("NULLIF(incoming.{}, '')::{}").format(Identifier(column), SQL(numeric_types[column]))
      if column in numeric_types else SQL('incoming.{}').format(Identifier(column))
      for column in columns
    ]
    column_names = SQL(', ').join(Identifier(column) for column in columns)
    query = SQL(
      'INSERT INTO {}.{} ({}) SELECT {} FROM UNNEST({}) AS incoming ({}) '
      'ON CONFLICT DO NOTHING'
    ).format(
      Identifier(self.schema), Identifier('reference'),
      column_names, SQL(', ').join(expressions),
      SQL(', ').join(SQL('%s::text[]') for column in columns), column_names
    )
    # Every column travels as ONE text[] array parameter, and PostgreSQL rejects any single
    # value above 1 GB ("invalid memory alloc request size ..."). A large RNEF <resnet> can
    # carry hundreds of thousands of relations, so the rows are sent in chunks. All chunks
    # run in the same transaction (the `with self.db` block), so the batch is still
    # all-or-nothing.
    INSERT_CHUNK_ROWS = 20000
    inserted_count = 0
    print(f'Inserting {len(rows)} rows for {missing_ref_count} references in chunks of {INSERT_CHUNK_ROWS}')
    with self.db:
      with self.db.cursor() as cur:
        try:
          for start in range(0, len(rows), INSERT_CHUNK_ROWS):
            chunk = rows[start:start + INSERT_CHUNK_ROWS]
            parameters = [list(values) for values in zip(*chunk)]
            cur.execute(query, parameters)
            inserted_count += cur.rowcount
        except Exception as e:
          self.db.rollback()
          raise e
  
    print(f'Inserted {inserted_count} rows; skipped {len(rows)-inserted_count} duplicate rows')
    return inserted_count


  def import_refs(self,fromExistRels:list[PSRelation], fromNewRels:list[PSRelation])->int:
    '''Returns count of newly inserted references'''
    newrefcount = 0

    if fromNewRels:
      new_refs = {r.neo4j_relationID(): r.refs() for r in fromNewRels}
      if len(new_refs) == 0:
        print("!!!! No new references to insert from new relations !!!!")
      else:
        newrefcount = self._insert_refs_(new_refs)
        print(f"Inserted {newrefcount} new references from new relations",flush=True)
    else:
      print('No new relations to insert references from',flush=True)

    if fromExistRels:
      existing_refs = {r.neo4j_relationID(): r.refs() for r in fromExistRels}
      missing_refs = self.refsNotExist(existing_refs)
      if missing_refs:
        insert_row_count = self._insert_refs_(missing_refs)
        if insert_row_count == 0:
          print(f"No missing references to insert for {len(fromExistRels)} existing relation(s)",flush=True)
        newrefcount += insert_row_count
        if insert_row_count > 0:
          print(f"Inserted {insert_row_count} missing references for {len(fromExistRels)} existing relations",flush=True)
        else:
          print(f"{len(fromExistRels)} existing relations have no new references",flush=True)
      else:
        print(f"No existing relations to insert references from",flush=True)
  
    return newrefcount

  # The 65,535 Parameter Limit (CRITICAL)
  # If you are using PostgreSQL (psycopg2), passing a batch of 50,000 tuples with 2 columns means you are sending 100,000 parameters. 
  # The PostgreSQL extended query protocol has a hard limit of 65,535 parameters per query.
  def existing_reference_columns(self, columns:list[str])->list[str]:
    '''returns those of the (lowercased) column names that exist in the reference table, in the given order'''
    wanted = [_safe_ident(c.lower()) for c in columns]
    with closing(psycopg2.connect(**self.conn_params)) as conn:
      with conn.cursor() as cur:
        cur.execute('SELECT column_name FROM information_schema.columns WHERE table_schema = %s AND table_name = %s',
                    (self.schema,'reference'))
        have = {row[0] for row in cur.fetchall()}
    return [c for c in wanted if c in have]


  def select_relprops(self, relids:list[list[int]|int], columns:list[str],
                      chunk_size=20000, attempts=3)->dict[tuple[int,...],dict[str,list[str]]]:
    '''
    input:
      relids - RelationID of Neo4j relations: an integer or a list of integers (relations merged by Database->Curate have a list)
      columns - columns of the reference table (must exist, see existing_reference_columns)
    output:
      {tuple(relation ids): {column: [distinct non-empty values as text, sorted]}}; columns without values are omitted
      and relations without any value are not in the result. Values are collected from all references of all ids of the relation.
    '''
    if chunk_size <= 0 or attempts <= 0:
      raise ValueError('chunk_size and attempts must be positive')
    cols = [_safe_ident(c.lower()) for c in columns]
    total = len(relids)
    if not total or not cols:
      return {}
    aggs = ',\n'.join(
      f"array_remove(array_agg(DISTINCT NULLIF(btrim(r.{c}::text),'')),NULL) AS {c}" for c in cols)
    sql = f'''WITH BatchInput AS (
                SELECT * FROM jsonb_to_recordset(%s::jsonb) AS input(id bigint[])
              )
              SELECT b.id AS id, {aggs}
              FROM BatchInput b
              JOIN {self.schema}.reference r ON r.id = ANY(b.id)
              GROUP BY b.id'''

    def fetch_chunk(start:int):
      batch = [{'id': i if isinstance(i,list) else [i]} for i in relids[start:start+chunk_size]]
      for attempt in range(attempts):
        try:
          with closing(psycopg2.connect(**self.conn_params)) as conn:
            with conn:
              with conn.cursor() as cur:
                cur.execute(sql, (Json(batch),))
                return cur.fetchall()
        except psycopg2.Error as e:
          print(f'Error fetching relation properties from Postgres for relations {start}-{start+len(batch)} (attempt {attempt+1}): {e}')
          if attempt + 1 == attempts:
            raise
          sleep(2**attempt)

    result = {}
    with ThreadPoolExecutor(max_workers=10, thread_name_prefix='RelPropRetriever') as executor:
      for index, rows in enumerate(executor.map(fetch_chunk, range(0, total, chunk_size)), start=1):
        for row in rows:
          props = {c:sorted(v) for c,v in zip(cols,row[1:]) if v}
          if props:
            result[tuple(row[0])] = props
        print(f'Retrieved properties of {min(index*chunk_size, total)} out of {total} relations from Postgres', flush=True)
    return result


  def has_scopus_score(self)->bool:
    '''True if the schema has the table scopus_data with the column relation_score'''
    with closing(psycopg2.connect(**self.conn_params)) as conn:
      with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM information_schema.columns WHERE table_schema = %s AND table_name = 'scopus_data' AND column_name = 'relation_score'",
                    (self.schema,))
        return cur.fetchone() is not None


  def select_relation_scores(self, relids:list[list[int]|int], chunk_size=20000, attempts=3)->dict[tuple[int,...],float]:
    '''
    input:
      relids - RelationID of Neo4j relations: an integer or a list of integers (relations merged by Database->Curate have a list)
    output:
      {tuple(relation ids): max(scopus_data.relation_score)}; relations without a score are not in the result.
    relation_score is the same for all references of one RelationID, so a relation with one id has one score; a relation merged by
    Database->Curate has several ids and gets the maximum over all of them.
    The pairs (RelationID, relation_score) come from
      SELECT reference.id, scopus_data.relation_score FROM reference, scopus_data WHERE reference.unique_id = scopus_data.reference_id
    restricted to the ids asked for and made distinct.
    '''
    if chunk_size <= 0 or attempts <= 0:
      raise ValueError('chunk_size and attempts must be positive')
    total = len(relids)
    if not total:
      return {}
    sql = f'''WITH BatchInput AS (
                SELECT * FROM jsonb_to_recordset(%s::jsonb) AS input(id bigint[])
              )
              SELECT b.id AS id, max(s.relation_score) AS score
              FROM BatchInput b
              JOIN {self.schema}.reference r ON r.id = ANY(b.id)
              JOIN {self.schema}.scopus_data s ON r.unique_id = s.reference_id
              WHERE s.relation_score IS NOT NULL
              GROUP BY b.id'''

    def fetch_chunk(start:int):
      batch = [{'id': i if isinstance(i,list) else [i]} for i in relids[start:start+chunk_size]]
      for attempt in range(attempts):
        try:
          with closing(psycopg2.connect(**self.conn_params)) as conn:
            with conn:
              with conn.cursor() as cur:
                cur.execute(sql, (Json(batch),))
                return cur.fetchall()
        except psycopg2.Error as e:
          print(f'Error fetching relation scores from Postgres for relations {start}-{start+len(batch)} (attempt {attempt+1}): {e}')
          if attempt + 1 == attempts:
            raise
          sleep(2**attempt)

    result = {}
    with ThreadPoolExecutor(max_workers=10, thread_name_prefix='RelScoreRetriever') as executor:
      for index, rows in enumerate(executor.map(fetch_chunk, range(0, total, chunk_size)), start=1):
        for row in rows:
          if row[1] is not None:
            result[tuple(row[0])] = float(row[1])
        print(f'Retrieved scores of {min(index*chunk_size, total)} out of {total} relations from Postgres', flush=True)
    return result


  def select_refcounts(self, relid_sentnums:list[tuple[list[int] | int,int]],
                       chunk_size=30000, attempts=3, only_greater=True)->list[tuple[list[int],int,int]]:
    '''
    input:
      relid_sentnums - [(RelationID, Neo4jRelationNumberOfSentences)]; RelationID is an integer or list of integers
      chunk_size - number of relations sent to Postgres per query
      Up to 10 chunks execute concurrently using independent connections.
      A chunk that exhausts its retries raises its database error.
      only_greater - if True, only return relations whose sentence count in Postgres exceeds that in Neo4j
    output:
      [(relation_ids, sentcount, refcount)] for relations whose sentence count in Postgres
      exceeds Neo4jRelationNumberOfSentences, if only_greater is True.
      If only_greater is False, all relations whose sentence count unequal to Neo4jRelationNumberOfSentences are returned.
      Counts are aggregated across each relationship's complete ID list.
      Refcount uses each row's first non-null identifier: doi, pmid, pii, embase,
      pui, then title, and counts distinct identifiers across the group.
    '''
    # Prepare the SQL query to fetch reference counts for relations whose sentence count in Postgres exceeds that in Neo4j
    # JSON records support variable-length ID lists, unlike PostgreSQL multidimensional arrays.
    sign = '>' if only_greater else '!='
    refcountSQL = f'''WITH BatchInput AS (
                      SELECT * FROM jsonb_to_recordset(%s::jsonb)
                      AS input(id bigint[], sentnum bigint)
                    )
                  SELECT b.id AS id,
                    -- Calculates sentcount ONLY for rows where msrc is not null (has sentences)
                    COUNT(r.unique_id) FILTER (WHERE r.msrc IS NOT NULL)::bigint AS sentcount,
                    
                    -- Calculates refcount across ALL rows matched to b.id
                    COUNT(DISTINCT r.unique_ref)::bigint AS refcount
                  FROM BatchInput b
                  --- LEFT JOIN must be used in the query to retain batches with sentnum = 0 when sign is !=
                  LEFT JOIN {self.schema}.reference r 
                    ON r.id = ANY(b.id)
                  GROUP BY
                    b.id,
                    b.sentnum
                  -- b.sentnum is max(RelationNumberOfSentences, RelationNumberOfReferences) of the Neo4j relation, so it is compared with
                  -- the same max of the Postgres counts. Comparing it with the sentence count alone flags forever the relations whose
                  -- references outnumber their sentences (references without msrc): the update stores refs > sentences, and the next run
                  -- reads max = refs, which differs from the sentence count again.
                  HAVING GREATEST(COUNT(r.unique_id) FILTER (WHERE r.msrc IS NOT NULL),
                                  COUNT(DISTINCT r.unique_ref)) {sign} b.sentnum'''

    if chunk_size <= 0 or attempts <= 0:
      raise ValueError('chunk_size and attempts must be positive')

    total = len(relid_sentnums)
    if not total:
      return []

    def fetch_chunk(start:int)->list[tuple[list[int],int,int]]:
      chunk = relid_sentnums[start:start+chunk_size]
      batch = [
        {'id': relid if isinstance(relid, list) else [relid],
         'sentnum': sentnum if sentnum is not None else 0}
        for relid, sentnum in chunk
      ]

      for attempt in range(attempts):
        try:
          with closing(psycopg2.connect(**self.conn_params)) as conn:
            with conn:
              with conn.cursor() as cur:
                cur.execute(refcountSQL, (Json(batch),))
                rows = [tuple(row) for row in cur.fetchall()]
            return rows
        except psycopg2.Error as e:
          print(f'Error fetching refcounts from Postgres for relations {start}-{start+len(chunk)} (attempt {attempt+1}): {e}')
          if attempt + 1 == attempts:
            raise
          sleep(2**attempt)

    results = []
    with ThreadPoolExecutor(max_workers=10, thread_name_prefix='RefcountRetriever') as executor:
      for index, rows in enumerate(executor.map(fetch_chunk, range(0, total, chunk_size)), start=1):
        results.extend(rows)
        print(f'Processed {min(index*chunk_size, total)} out of {total} relations: {len(results)} need refcount update', flush=True)
    return results


  def yield_nodeIDs(self,chunk_size = 5000):
    sql = f'select distinct id from {self.schema}.node'
    with self.db.cursor() as cur:
      cur.execute(sql)
      while True:
        rows = cur.fetchmany(chunk_size)
        if not rows:
            break
        else:
          yield rows


  def refcount4relids(self, relids:list[tuple[int,list[int]]],chunk_size=5000):
    '''
    input:
      [(nodeID, [relatedIDs]), ...]
    yields:
      tuples of (nodeID, refcount, relcount), including zero for nodes without matching references
    '''
    sql = f'''
      WITH BatchInput AS (
        SELECT * FROM jsonb_to_recordset(%s::jsonb)
        AS input(node_id bigint, related_ids bigint[])
      )
      SELECT b.node_id, c.refcount, cardinality(b.related_ids) AS relcount
      FROM BatchInput b
      CROSS JOIN LATERAL (
        SELECT COUNT(DISTINCT r.unique_ref)::bigint AS refcount -- always one row: 0 for a node without references
        FROM {self.schema}.reference r
        WHERE r.id = ANY(b.related_ids)
          AND r.source = 'Medscan' -- citation count counts only literature asserted by Medscan
          AND r.unique_ref IS NOT NULL -- lets index reference_id_source_uref_idx (id, source) INCLUDE (unique_ref) WHERE unique_ref IS NOT NULL answer by an index-only scan
      ) c
      -- The count is made inside the subquery so that only unique_ref reaches the sort of COUNT(DISTINCT). With related_ids used after the
      -- join (MAX(cardinality(b.related_ids)) or GROUP BY b.related_ids) every joined row carried a copy of the whole array: tens of KB per
      -- row, so batches of nodes with many relations sorted gigabytes in temp files and took hours.
    '''

    refcounts = {}
    if not relids:
      return refcounts
    with self.read_conn() as conn, conn.cursor() as cur: # own connection per thread: callers run this in parallel
      # Postgres does not notice that its client is gone while a query runs, so a batch of a stopped or crashed job would keep
      # reading the disk for hours. With this setting (PostgreSQL 14+) the backend checks the socket every 10 s during the
      # query and aborts it when the client has disconnected. Older servers do not know the setting: then keep going without it.
      try:
        cur.execute("SET client_connection_check_interval = '10s'")
      except psycopg2.Error:
        conn.rollback()
      for start in range(0, len(relids), chunk_size):
        batch = [
          {'node_id':node_id, 'related_ids':related_ids}
          for node_id, related_ids in relids[start:start+chunk_size]
        ]
        cur.execute(sql, (Json(batch),))
        yield from cur.fetchall()


  def nodes_with_citation_density(self, node_ids, reltype:str, chunk_size=50000)->set[int]:
    '''
    output:
      the subset of node_ids (int) that already have the attribute "Citation density (reltype)" in the attr table
      (looked up by the deterministic attr id, as in write_refcounts())
    '''
    attrName = f'Citation density ({reltype})'
    attrid2node = {self.__class__.attr_id(node_id, attrName): node_id for node_id in node_ids}
    attr_ids = list(attrid2node)
    sql = f'SELECT id FROM {self.schema}.attr WHERE id = ANY(%s)'
    found = set()
    with self.read_conn() as conn, conn.cursor() as cur:
      for start in range(0, len(attr_ids), chunk_size):
        cur.execute(sql, (attr_ids[start:start+chunk_size],))
        found.update(attrid2node[row[0]] for row in cur.fetchall())
    return found


  def citation_densities(self, node_ids:list[int], reltype:str)->dict[int,float]:
    '''
    input:
      node_ids: NodeIDs (int)
      reltype: relation type
    output:
      {nodeID: citation density = refcount/relcount} from the node attribute "Citation density (reltype)" written by write_refcounts().
      Nodes without the attribute (or with relcount 0) are not in the result.
    The attr row of a node has the deterministic id attr_id(nodeID, attrName), exactly as in write_refcounts(): it is read by its primary key.
    '''
    attrName = f'Citation density ({reltype})'
    attrid2node = {self.__class__.attr_id(node_id, attrName): node_id for node_id in node_ids}
    if not attrid2node:
      return {}
    sql = f'SELECT id, value FROM {self.schema}.attr WHERE id = ANY(%s)'
    densities = {}
    with self.read_conn() as conn, conn.cursor() as cur:
      cur.execute(sql, (list(attrid2node),))
      for attr_id, value in cur.fetchall():
        try:
          refcount, relcount = str(value).split('/')
          if int(relcount) > 0:
            densities[attrid2node[attr_id]] = int(refcount) / int(relcount)
        except (ValueError, KeyError):
          continue # not in the format refcount/relcount
    return densities


  def add_node_attr(self, node_id:int, attrName:str, value):
    '''Upserts an attribute value and appends its ID to the existing node's attributes.'''
    attr_id = self.__class__.attr_id(node_id, attrName) #permanent attr_id for single value property
    attr_sql = SQL(
      'INSERT INTO {}.attr (id, name, value) VALUES (%s, %s, %s) '
      'ON CONFLICT (id) DO UPDATE SET value = EXCLUDED.value'
    ).format(Identifier(self.schema))
    node_sql = SQL(
      'UPDATE {}.node SET attributes = array_append(attributes, %s::bigint) '
      'WHERE id = %s AND %s::bigint NOT IN (attributes)'
    ).format(Identifier(self.schema))
    with self.db:
      with self.db.cursor() as cur:
        cur.execute(attr_sql, (attr_id, attrName, str(value)))
        cur.execute(node_sql, (attr_id, node_id, attr_id))


  def write_refcounts(self, refcounts:dict[int,float], reltype:str, chunk_size=5000):
    '''
    Writes node attribute "Citation density (reltype)" = refcount for every nodeID in refcounts.
    The attribute has one permanent row in attr per node (see add_node_attr), so rerunning overwrites the value.
    '''
    attrName = f'Citation density ({reltype})'
    # one statement per table and batch (unnest of arrays) instead of one round trip per node: executemany() sends every row separately
    attr_sql = SQL(
      'INSERT INTO {}.attr (id, name, value) SELECT v.id, %s, v.value FROM unnest(%s::bigint[], %s::text[]) AS v(id, value) '
      'ON CONFLICT (id) DO UPDATE SET value = EXCLUDED.value'
    ).format(Identifier(self.schema))
    node_sql = SQL(
      'UPDATE {0}.node n SET attributes = array_append(n.attributes, v.aid) '
      'FROM unnest(%s::bigint[], %s::bigint[]) AS v(aid, nid) '
      'WHERE n.id = v.nid AND NOT (v.aid = ANY(COALESCE(n.attributes, ARRAY[]::bigint[])))'
    ).format(Identifier(self.schema))
    items = [(self.__class__.attr_id(node_id, attrName), node_id, str(refcount)) for node_id, refcount in refcounts.items()]
    with self.db.cursor() as cur:
      for start in range(0, len(items), chunk_size):
        batch = items[start:start+chunk_size]
        attr_ids = [aid for aid,_,_ in batch]
        cur.execute(attr_sql, (attrName, attr_ids, [val for _,_,val in batch]))
        cur.execute(node_sql, (attr_ids, [node_id for _,node_id,_ in batch]))
    self.db.commit()
