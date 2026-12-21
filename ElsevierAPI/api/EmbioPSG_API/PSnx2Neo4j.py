import atexit, csv, neo4j, re, time
from contextlib import nullcontext
from threading import Event, Lock
from numpy import nan as NAN
from collections import Counter, defaultdict
from ..ResnetAPI.ResnetGraph import ResnetGraph, PSObject, PSRelation, RELATIONID,df
from ...utils.utils import execution_time, load_api_config, ThreadPoolExecutor, unpack,as_completed,print_error_info,deterministic_hash64,list2chunks_generator
from ..ResnetAPI.NetworkxObjects import OBJECT_TYPE,CHILDS,CONNECTIVITY,DBID, NONDIRECTIONAL, REFCOUNT, RESNET_REL_TYPES
from neo4j import GraphDatabase, NotificationSeverity,Record
from neo4j import ManagedTransaction as tx
from neo4j.exceptions import ClientError
from .cypher import Cypher
from .postgres import PostgreSQL,pd


NODECOLUMN2ATTR = {'id':DBID,'urn':'URN'}
MAX_RELS_PER_PASS = 2_000_000 # node_citation_count(): relationships of one type collected per Neo4j pass
import os as _os
MAX_IDS_PER_CITATION_BATCH = int(_os.environ.get('CITATION_BATCH_IDS', 100_000)) # node_citation_count(): RelationIDs + NodeIDs sent to Postgres in one query (its sort spills to temp files on disk)
CITATION_COUNT_WORKERS = int(_os.environ.get('CITATION_WORKERS', 2)) # node_citation_count(): Postgres queries running at the same time
CITATION_ENRICHMENT_PROP = 'CitationEnrichement' # relation_citation_enrichment(): Neo4j relationship property (spelling as requested)
ENRICHMENT_BATCH_RELATIONS = int(_os.environ.get('ENRICHMENT_BATCH', 20_000)) # relation_citation_enrichment(): relations scored by one Postgres batch (the log of a run showed Postgres scoring is not the slow part)
RELPROPS_QUERY_ROWS = int(_os.environ.get('RELPROPS_QUERY_ROWS', 200_000)) # _update_relprops(): rows sent to Neo4j by one query (the server splits them into concurrent transactions)
ENRICHMENT_WRITE_CHUNK = int(_os.environ.get('ENRICHMENT_WRITE_CHUNK', 20_000)) # relation_citation_enrichment(): relations updated by one Neo4j write transaction
# Cypher condition (on the relationship r) that is true for relations with Medscan among their Source values (Source is a string or a list)
MEDSCAN_SOURCE_CYPHER = "any(s IN CASE WHEN r.Source IS :: LIST<ANY> THEN r.Source ELSE [r.Source] END WHERE toLower(toString(s)) CONTAINS 'medscan')"
CONFIDENCE_PROP = 'Assertion confidence' # relation_confidence(): Neo4j relationship property = 100 * empirical p-value of CITATION_ENRICHMENT_PROP among the relations of the type
CONFIDENCE_TAIL = 'lower' # 'lower': p = share of the relations of the type with a score STRICTLY below the score of the relation, so the higher the Citation enrichment, the higher the confidence, and relations with the lowest score (0) get 0; 'upper' would be the classic p-value (share with a score >= it: the higher the enrichment, the smaller the number)
CONFIDENCE_QUERY_ROWS = int(_os.environ.get('CONFIDENCE_QUERY_ROWS', 500_000)) # relation_confidence(): rows sent to Neo4j in one query (the server splits it into transactions of ENRICHMENT_WRITE_CHUNK rows)
nondirectional_reltype = list(map(str.upper,NONDIRECTIONAL))

POSTGRES2NEO4J_RELPROPS = {'source': 'Source', 
                          'effect': 'Effect', 
                          'celllinename': 'CellLineName',
                          'celltype': 'CellType',
                          'changetype': 'ChangeType',
                          'effect': 'Effect',
                          'mechanism': 'Mechanism',
                          'modificationtype': 'ModificationType',
                          'nct_id': 'NCT_ID',
                          'organ': 'Organ',
                          'organism': 'Organism',
                          'quantitativeType': 'QuantitativeType',
                          'id': RELATIONID,
                          'tissue': 'Tissue'}

class neo4j_nx(GraphDatabase):
  def __init__(self, APIconfig:dict={},**kwargs):
    '''
    required kwargs: uriNeo4j, userNeo4j, password, database
    optional kwargs: notifications_min_severity, connect_postgres (default True)
    '''
    if not APIconfig:
      APIconfig = load_api_config()

    self.NODE_REGISTRY = set()
    self.uri = APIconfig['neo4juri']
    self.database = APIconfig['neo4jdb']
    self.user =  APIconfig['neo4juser']
    self.password = APIconfig['neo4jpswd']
    verbosity = kwargs.get('notifications_min_severity',NotificationSeverity.WARNING)
    self._closed = False
    self.__driver__ = super().driver(self.uri, 
                                     auth=(self.user, self.password),
                                     notifications_min_severity=verbosity
                                     )
    # connect_postgres=False: for Neo4j-only jobs (e.g. relation confidence); self.postgres is then None
    self.postgres = PostgreSQL(APIconfig) if kwargs.get('connect_postgres',True) else None
    atexit.register(self.close)


  def __enter__(self):
    return self


  def __exit__(self, exc_type, exc, tb):
    self.close()
    return False
  

  def session(self,**kwargs):
    return self.__driver__.session(database=self.database, **kwargs)


  def run_cypher(self,cypher:str,parameters:dict=None,lock:Lock=None)->tuple[list[Record], str]:
    '''
    output:
      (result,request_name) where result is [Record] returned by Neo4j for the cypher
    '''
    cypher_start = time.time()
    if parameters is None: parameters = dict()
    row_count = max([len(par) for par in parameters.values() if isinstance(par, list)], default=0)
    request_name = parameters.get('request_name', cypher[:25])
    print(f'Executing cypher query "{request_name}" with {row_count} rows',flush=True)
    try:
      with lock or nullcontext(),self.session() as session:
        result = list(session.run(cypher,parameters))
        if len(result) > 1:
          print(f'Cypher query "{request_name}" returned {len(result)} records in {execution_time(cypher_start)}',flush=True)
        return result,request_name
    except Exception as e:
      print(f'Cypher query "{request_name}" failed with exception: {e}',flush=True)
      raise
    

  def write(self,cypher:str,parameters:dict=None,lock:Lock=None):
    if parameters is None: parameters = dict()
    reqname = parameters.get('request_name',cypher[:25])
    with lock or nullcontext(),self.session() as session:
      result = session.execute_write(lambda tx: list(tx.run(cypher, parameters)))
      print(f'Cypher query "{reqname}" returned {len(result)} records',flush=True)
    return result,reqname
 

  def _unwind_(self,cypher_params:list[tuple[str,dict]],lock:Lock=None,max_workers=2):
    '''
    input:
      cypher_params - list of tuples, each containing (cypher query string, parameters dictionary)
    output:
      Yields tuples of ([Record], request_name) for each cypher query executed in parallel.
    '''
    cypher_start = time.time()
    print(f'Executing {len(cypher_params)} cypher batches in parallel',flush=True)
    with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix='unwind') as ex:
      futures = dict()
      for c,p in cypher_params:
        request_name = p.get('request_name', c[:25])
        futures[ex.submit(self.run_cypher,c,p,lock=lock)] = request_name

      # run_cypher returns query result as [Records] and request_name
      for future in as_completed(futures):
        request_name = futures[future]
        result = future.result()
        print(f'Cypher query "{request_name}" completed with {len(result[0])} records in {execution_time(cypher_start)}')
        yield result # yields ([Record], request_name) tuple


  def _unwind_write_(self,cypher_params:list[tuple[str,dict]],lock:Lock=None,max_workers=2):
    '''
    input:
      cypher_params - list of tuples, each containing (cypher query string, parameters dictionary)
    output:
      Yields tuples of ([Record], request_name) for each cypher batch executed in parallel.
    '''
    cypher_start = time.time()
    print(f'Executing {len(cypher_params)} cypher batches in parallel',flush=True)
    with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix='unwind_write') as ex:
      futures = dict()
      for c, p in cypher_params:
        request_name = p.get('request_name', c[:25])
        futures[ex.submit(self.write,c,p,lock=lock)] = request_name

    # write returns ([Record], request_name) tuple
    for future in as_completed(futures):
      request_name = futures[future]
      result = future.result()
      print(f'Cypher query "{request_name}" completed with {len(result[0])} records in {execution_time(cypher_start)}',flush=True)
      yield result # yields ([Record], request_name) tuple


  def DBrelTypes(self):
    cypher = 'CALL db.relationshipTypes() YIELD relationshipType RETURN relationshipType'
    with self.session() as session:
      result = list(session.run(cypher))
      return sorted([record['relationshipType'] for record in result])
    

  def DBnodeLabels(self):
    cypher = 'CALL db.labels() YIELD label RETURN label'
    with self.session() as session:
      result = list(session.run(cypher))
      return sorted([record['label'] for record in result])


  def close(self):
    # Close once; avoid late-shutdown exceptions from driver finalization.
    if self._closed:
      return
    self._closed = True
    try:
      self.__driver__.close()
    except Exception:
      # Interpreter shutdown can tear down logging before driver finalizers run.
      pass


  @staticmethod
  def __record2psobj(node_record:neo4j.Record)->PSObject:
    props = node_record._properties if hasattr(node_record, '_properties') else dict(node_record)
    for prop, val in props.items():
      prop_name = NODECOLUMN2ATTR.get(prop,prop)
      if isinstance(val, list):
        props[prop_name] = [v for v in val if v not in ['_','']]
      elif val not in ['_','']:
          props[prop_name] = [val]
        
    psobj = PSObject({k:v for k,v in props.items() if v not in ['_','']})
    labels = node_record.labels if hasattr(node_record, 'labels') else []
    psobj[OBJECT_TYPE] = list(labels)
    return psobj


  def find_nodes_by_names(self, names:list[str], objtypes=[], with_connectivity=False,exact_match=True)->dict[str,list[PSObject]]:
    '''
    input:
      objtype (label) can be empty, but the query will be slower
    '''
    ftsearch, ftparams = Cypher.aliasFT(names)
    ftparams['request_name'] = f'Alias fulltext search'
    try:
      records, request_name = self.run_cypher(ftsearch, ftparams)
      to_return = dict()
      for record in records:
        search_string = record["search_string"]
        hits = record["hits"]
        match_nodes = []
        for h in hits:
          node = self.__record2psobj(h["node"])
          node.set_property('AliasSearchScore', h["score"])
          if exact_match:
            node_aliases = node.get_props('Alias') + [node.name()]
            if search_string.lower() in {s.lower() for s in node_aliases}:
              match_nodes.append(node)
          else:
            match_nodes.append(node)
        else:
          to_return[search_string] = match_nodes
      return to_return
    except ClientError as e:
      if e.code == "Neo.ClientError.Procedure.ProcedureCallFailed" and "no such fulltext" in (e.message or ""):
        objtype_str = '|'.join(objtypes) if objtypes else ''
        cypher,params = Cypher.match_node_by_names(names,objtype_str,'a',with_connectivity)

        to_return = defaultdict(list)
        # _unwind_ yields (records_list, request_name) tuples
        params['request_name'] = f'Find {len(names)} nodes by names'
        records, request_name = self.run_cypher(cypher,params)
        if with_connectivity:
          for record in records:
            if record:
              name = record[0]
              node = self.__record2psobj(record[1])
              node.update_with_value(CONNECTIVITY,record[2])
              to_return[name].append(node)
        else:
          for record in records:
            if record:
              name = record[0]
              node = self.__record2psobj(record[1])
              to_return[name].append(node)
      else:
        raise
    return dict(to_return)


  def _triple2psrel(self, triple:neo4j.Record,add_reldbid=False)->PSRelation:
      '''
        triple: regulator-relation-target
      '''
      assert(len(triple) == 3), 'Only triples Regulator-relationship-target are considered'
      regulator = PSObject({k:[v] for k,v in triple[0].items() if v not in ['_','']})
      regulator[OBJECT_TYPE] =  list(triple[0].labels)
      regulator['URN'] =  regulator.pop('urn',regulator['URN'])
      target = PSObject({k:[v] for k,v in triple[2].items() if v not in ['_','']})
      target[OBJECT_TYPE] =  list(triple[2].labels)
      target['URN'] =  target.pop('urn',target['URN'])
      reldict = dict()
      for k,v in triple[1].items():
        if isinstance(v,list):
          v_clean = [x for x in v if x != '_'] # to support merged relations
          if v_clean:
            reldict[k] = v_clean
        elif v not in ['_','']:
          reldict[k] = [v]
      reldict[OBJECT_TYPE] = [triple[1].type]
      if add_reldbid:
        reldict[DBID] = [triple[1].element_id]
      is_directional = reldict[OBJECT_TYPE][0].upper() not in nondirectional_reltype   # nondirectional_reltype is upper case
      rel_obj = PSRelation.make_rel(regulator,target,reldict,[],is_directional)
      return rel_obj
  

  def triple2dics(self,triple:neo4j.Record)->tuple[dict,dict,dict]:
    '''
      support graph visualisation in yFiles.
      output: (regulator-relation-target)
    '''
    reg_record = triple[0]
    reg_props = {k:[v] for k,v in reg_record.items() if v not in ['_','']}
    reg_urn = reg_props['URN'][0]
    regulator = { "id": reg_urn,
                  "properties": reg_props,
                  "labels": list(reg_record.labels)
                }
    
    target_record = triple[2]
    target_props = {k:[v] for k,v in target_record.items() if v not in ['_','']}
    tar_urn = target_props['URN'][0]
    target = { "id": tar_urn,
                "properties": target_props,
                "labels": list(target_record.labels)
              }
    
    rel_record = triple[1]
    rel_props = {k:[v] for k,v in rel_record.items() if v not in ['_','']}
    rel = {
        "id": rel_record.element_id,
        "start": reg_urn,
        "end": tar_urn,
        "properties": rel_props,
        "label": rel_record.type
    }
    return regulator, rel, target


  def fetch_graph(self,cypher:str,parameters:dict={},request_name='')->ResnetGraph:
    '''
    input:
      cypher must RETURN (regulator)-[relation]->(target) 
      parameters["with_references"] is optional and is True by default
      parameters["edge_duplication"] is optional and is True by default
    '''
    edge_duplication = parameters.pop('edge_duplication',True)
    with self.session() as session:
      psrels = []
      try:
        start = time.time()
        neo4j_result = list(session.run(cypher,parameters))
        print(f'Cypher query "{request_name}" fetched {len(neo4j_result)} triples in {execution_time(start)}')
        psrels = [self._triple2psrel(record) for record in neo4j_result]
        if psrels:
          if parameters.pop('with_references',True):
            # must use set() here: relations with the same RELATIONID can be duplicated
            relation_ids = unpack([n[RELATIONID] for n in psrels])
            self.postgres.submit_refs(list(relation_ids))

          to_return = ResnetGraph.from_rels(psrels,edge_duplication)
          if request_name:
            print(f"loaded network with {len(to_return)} nodes and {to_return.number_of_edges()} edges")
          return to_return
        else:
          if request_name:
            print(f'Cypher query "{request_name}" did not fetch any data')
          return ResnetGraph()
      except Exception as e:
        print(f"Error during network retrival: {e}")
        raise

  
  def _connect_(self,regulator_objtypes:list[str], regulator_props:list[str],regulator_propName:str,
                target_objtypes:list[str], target_props:list[str],target_propName:str,
                by_relProps:dict[str,list[str|int|float]]={}, dir=False, request_name='Connect nodes',
                with_references=True,edge_duplication=True):
    '''
    input:
      if not dir connects regulators, targets in BOTH directions, otherwise connects regulator->target
      by_relProps = {reltype:[propValue1,propValue2,...]},
    '''
    cypher, params = Cypher.connect(regulator_objtypes, regulator_props,regulator_propName,
                                      target_objtypes, target_props,target_propName,by_relProps,dir)
    params['with_references'] = with_references
    params['edge_duplication'] = edge_duplication
    return self.fetch_graph(cypher, params, request_name=request_name)


  def connect_objs(self,regulators:set[PSObject],targets:set[PSObject],
                   by_relProps:dict[str,list[str|int|float]]={}, dir=False,
                   with_references=True,edge_duplication=True)->ResnetGraph:
    '''
      uses URNs to identify the regulator and target nodes in the graph.
    '''
    request_name = f'Connect {len(regulators)} regulators and {len(targets)} targets'
    cypher,params = Cypher.connect_objs(regulators,targets,by_relProps,dir)
    params['with_references'] = with_references
    params['edge_duplication'] = edge_duplication
    return self.fetch_graph(cypher, params, request_name=request_name)
  
  
  def get_ppi(self,interactors:set[PSObject], minref=2,with_references=True)->ResnetGraph:
    cypher, params = Cypher.ppi(list(interactors), minref=minref)
    params.update({'with_references':with_references})
    return self.fetch_graph(cypher, params)


  def neighborhood(self, seeds:list[PSObject],_2targettypes:list[str]=[],
                    by_relProps:dict[str,list[str|int|float]]={},dir='',with_references=True)->ResnetGraph:
    '''
    input:
      by_relProps = {reltype:[propValue1,propValue2,...]},
      use OBJECT_TYPE string to specify filtering by relation type
      dir: '', 'upstream', 'downstream'
      with_references: whether to fetch references for the relations
    '''
    seed_names = ResnetGraph.names(seeds)
    return self._neighborhood_(seed_names,'Name',_2targettypes,by_relProps,dir,with_references)
  

  def _neighborhood_(self,seedProps:list[str],propType='Name',_2targettypes:list[str]=[],
                    by_relProps:dict[str,list[str|int|float]]={},dir='',with_references=True)->ResnetGraph:
    '''
    input:
      by_relProps = {reltype:[propValue1,propValue2,...]},
      use OBJECT_TYPE string to specify filtering by relation type
      dir: '', 'upstream', 'downstream'
      with_references: whether to fetch references for the relations
    '''
    cypher,param = Cypher.expand(seedProps,propType,_2targettypes,by_relProps,dir)    
    param['with_references'] = with_references
    request_name = f'Neighborhood of {len(seedProps)} seeds with {_2targettypes}'
    return self.fetch_graph(cypher,param,request_name=request_name)
  

  def add_connectivity(self,to_nodes:list[PSObject]):
     cypher,params = Cypher.node_connectivity(to_nodes)
     with self.session() as session:
      result = list(session.run(cypher,params))
      urn2connectivity = dict()
      for record in result:
        urn = record['urn']
        connectivity = record[CONNECTIVITY]
        urn2connectivity[urn] = connectivity

      for n in to_nodes:
        n[CONNECTIVITY] = [urn2connectivity[n.urn()]]
      return to_nodes


  def retrieve_childs(self,parent:PSObject,max_childs:int=None,
                      with_connectivity = False,depth = None)->list[PSObject]:
    '''
    output:
      if max_childs is None or zero loads all children,
      otherwise loads children only for parents with number of children less than max_childs
      parents with number of children exceeding max_childs are annotated with 
      parent[CHILDS] = [PSObject()]*count
    '''
    if CHILDS in parent:
      return parent
    children = []
    with self.session() as session:
      cypher,params = Cypher.get_childs(parent, max_childs,depth)
      record = session.run(cypher,params).single()
      if record:
        count = record['count']
        children_records = record['childs']
        if count > 0:
          if not max_childs or count <= max_childs:
            children = [self.__record2psobj(record) for record in children_records]
            if with_connectivity:
              children = self.add_connectivity(children)
          else:
            children = [PSObject()]*count
    parent[CHILDS] = children
    return parent
  

  def _load_children_(self,parents:list[PSObject],max_childs=None,depth=None)->list[PSObject]:
    '''
    output:
      list of parent annotated with CHILDS attributed
      if max_childs is None or zero loads all children,
      otherwise loads children only for parents with number of children less than max_childs
      parents with number of children exceeding max_childs are annotated with 
      parent[CHILDS] = [PSObject()]*count
    '''
    def process_single(parent:PSObject):
      return self.retrieve_childs(parent,max_childs,depth=depth)
    
    results = []
    with ThreadPoolExecutor(max_workers=20) as executor:
      futures = executor.map(process_single,parents)
      for res in futures:
        results.append(res)
    return results


  def retrieve_parents(self,child:PSObject,with_connectivity = False,depth = None)->list[PSObject]:
    '''
    output:
      if max_childs is None or zero loads all parents,
      otherwise loads parents only for children with number of parents less than max_childs
    '''
    parents = []
    with self.session() as session:
      cypher,params = Cypher.get_parents(child, depth=depth)
      record = session.run(cypher,params).single()
      if record:
        parents_records = record['parents']
        if parents_records:
          parents = [self.__record2psobj(record) for record in parents_records]
          if with_connectivity:
            parents = self.add_connectivity(parents)
        else:
          parents = []
    return parents


  def _load_parents_(self,childs:list[PSObject],depth=3)->list[PSObject]:
    '''
    output:
      list of parents annotated with childs
    '''
    def process_single(child:PSObject):
      return self.retrieve_parents(child,depth=depth)
    
    all_parents = set()
    with ThreadPoolExecutor(max_workers=20) as executor:
      futures = executor.map(process_single,childs)  
      for res in futures:
        all_parents.update(res)

    return list(all_parents)
    

  def count_nodes(self, objtype:str,propName='',propVals=[])->int:
    cypher = f'MATCH (n:{Cypher.ident(objtype)})\n'
    if propName:
      cypher += f' WHERE n.{Cypher.ident(propName)} IN $propVals\n'
      params = {'propVals':propVals}
    else:
      params = {}
    cypher += 'RETURN COUNT(n) AS count'

    with self.session() as session:
      result = session.run(cypher,params)
      record = result.single()
      if record:
        return record['count']
      else:
        return 0


  def get_nodes(self,objtype:str,propName:str,propVals:list[str],
                with_childs=False,with_connectivity=False)->set[PSObject]:
    """
    input:
      objtype (label) can be empty, but the query will be slower
    """
    cypher,params = Cypher.get_nodes(objtype,propName,propVals,with_connectivity)
    with self.session() as session:
      result = list(session.run(cypher,params))
      if with_connectivity:
        nodes = []
        for record in result:
          node = self.__record2psobj(record[0])
          node.update_with_value(CONNECTIVITY,record[1])
          nodes.append(node)
      else:
        nodes = [self.__record2psobj(record[0]) for record in result]

      if with_childs:
        childs = []
        for node in nodes:
          self.retrieve_childs(node,with_connectivity=with_connectivity)
          childs += node[CHILDS]
        nodes += childs
      return set(nodes)
  

  def select_drugs(self,only_from:list[PSObject]=[]):
    cypher,params = Cypher.select_drugs(only_from)
    with self.session() as session:
      result = list(session.run(cypher,params))
      return [self.__record2psobj(record[0]) for record in result]
    

  def mine_sentences(self, with_keywords:list[str])->ResnetGraph:
    rel2refs = self.postgres.snippets_with(with_keywords)
    rel_ids = list(map(str,rel2refs.keys()))
    cypher = 'MATCH (u)-[r]->(t) WHERE r.RelationID IN $rel_ids RETURN u,r,t'
    params = {'rel_ids':rel_ids}
    my_graph = self.fetch_graph(cypher,params,request_name='Sentence mining')
    [rel.refs(relid2refs=rel2refs) for _, _, rel in my_graph.edges.data('relation')]
    return my_graph
  

  def __quintuple2psrel(self, quintuple:neo4j.Record)->PSRelation:
    '''
    input:
      quintuple: (n1)-[r1]-(common)-[r2]-(n2), used by fetch_common_neighbors()
    '''
    assert(len(quintuple) == 5), 'Only quintuples (n1)-[r1]-(common)-[r2]-(n2) are considered'
    n1 = quintuple['n1']
    node1 = PSObject({k:[v] for k,v in n1._properties.items() if v not in ['_','']})
    node1[OBJECT_TYPE] =  list(n1.labels)
    node1['URN'] =  node1.pop('urn',node1['URN'])

    n2 = quintuple['n2']
    node2 = PSObject({k:[v] for k,v in n2._properties.items() if v not in ['_','']})
    node2[OBJECT_TYPE] =  list(n2.labels)
    node2['URN'] =  node2.pop('urn',node2['URN'])

    common = quintuple['common']
    common_node = PSObject({k:[v] for k,v in common._properties.items() if v not in ['_','']})
    common_node[OBJECT_TYPE] =  list(common.labels)
    common_node['URN'] =  common_node.pop('urn',common_node['URN'])

    r1 = quintuple['r1']
    reldict = {k:[v] for k,v in r1._properties.items() if v not in ['_','']}
    reldict[OBJECT_TYPE] = [r1.type]
    is_directional = reldict[OBJECT_TYPE][0].upper() not in nondirectional_reltype

    if n1 == r1.start_node:
      r1obj = PSRelation.make_rel(node1,common_node,reldict,[],is_directional)
    else:
      r1obj = PSRelation.make_rel(common_node,node1,reldict,[],is_directional)

    r2 = quintuple['r2']
    reldict = {k:[v] for k,v in r2._properties.items() if v not in ['_','']}
    reldict[OBJECT_TYPE] = [r2.type]
    is_directional = reldict[OBJECT_TYPE][0].upper() not in nondirectional_reltype
    if n2 == r2.start_node:
      r2obj = PSRelation.make_rel(node2,common_node,reldict,[],is_directional)  
    else:
      r2obj = PSRelation.make_rel(common_node,node2,reldict,[],is_directional)
      
    return [r1obj,r2obj]


  def fetch_common_neighbors(self,cypher:str,parameters=dict(),request_name='')->ResnetGraph:
    '''
    input:
      cypher must MATCH (n1)-[r1]-(common)-[r2]-(n2) WHERE .....
      parameters["with_references"] is optional and is True by default, if True, references for all relations between common neighbor and nodes1 and nodes2 are fetched from Postgres and added to relation objects as refs attribute
    '''
    if request_name:
      print(f'Fetching common neighbors with query "{request_name}"')
    else:
      print(f'Fetching common neighbors with between {len(parameters['urnList1'])} and {len(parameters['urnList2'])} nodes')

    edge_duplication = parameters.pop('edge_duplication',True)
    with self.session() as session:
      psrels = []
      try:
        neo4j_result = list(session.run(cypher,parameters))
        psrels = set()
        [psrels.update(self.__quintuple2psrel(record)) for record in neo4j_result]
        if psrels:
          if parameters.pop('with_references',True):
            relation_ids = unpack([n[RELATIONID] for n in psrels])
            self.postgres.submit_refs(relation_ids)

          to_return = ResnetGraph.from_rels(psrels,edge_duplication)
          if request_name:
            print(f'Cypher query "{request_name}" found data:')
          print(f"Loaded network with {len(to_return)} nodes and {to_return.number_of_edges()} edges")
          return to_return
        else:
          if request_name:
            print(f'Cypher query "{request_name}" did not fetch any data')
          return ResnetGraph()
      except Exception as e:
        print(f"Error during network retrival: {e}")
        raise


  def export_relation_properties(self,fout:str, relProps:dict[str,bool],_4reltypes=[]):
    '''
    input:
      relProps: {relation_property_name: cannot_have_null_values}, if cannot_have_null_values is True, rows with null values for this property will be skipped in the output
      _4reltypes: if specified, export only for these relation types, otherwise export all relation types in the database
    '''
    prop_names = list(relProps.keys())
    reltypes = _4reltypes if _4reltypes else self.DBrelTypes()
    reltypes = Cypher.idents(reltypes)
    match = f"MATCH ()-[r:{reltypes}]->()"
    start = time.time()
    
    where_clauses = []
    for prop in prop_names:
      if relProps[prop]:
         quoted_name = Cypher.quoted_prop(prop)
         where_clauses.append(f'r.{quoted_name} IS NOT NULL AND r.{quoted_name} <> ["", "_"]')
    if where_clauses:
      match += ' WHERE ' + ' AND '.join(where_clauses)
    
    cypher2count = match + ' RETURN COUNT(r) AS count'
    clean_props = [prop.translate(str.maketrans(' ()%', '____')) for prop in prop_names]
    #clean_props = [c.strip('_') for c in clean_props]
    cypher4export = match + ' RETURN ' + ', '.join([f'r.{Cypher.quoted_prop(prop)} AS {clean_prop}' 
                                                for prop, clean_prop in zip(prop_names, clean_props)])

    
    count_rels = self.run_cypher(cypher2count,request_name='Count relations for export')[0][0]['count']
    print(f'Exporting {count_rels} relations with properties {list(relProps.keys())}')
    
    counter = 0
    with self.session(fetch_size=10000) as session:
      result = session.run(cypher4export)
      with open(fout, 'w', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(prop_names) # header
        for record in result:
          row_values = [record[prop] for prop in clean_props]      
          writer.writerow(row_values)
          counter += 1
          percent = (counter / count_rels) * 100
          if percent % 10 == 0:
            print(f'Exported {counter} ({percent:.2f}%) of {count_rels} relations... in {execution_time(start)}')

    print('Export of relation properties finished in', execution_time(start))
         
#################################################################################################


    
################ LOAD INTO NEO4J ####################### LOAD INTO NEO4J ########################
  def update_rels(self, with_prop:str, from_rels:list[PSRelation]):
    reltypes = '|'.join(set(rel.objtype() for rel in from_rels))
    regulators = set()
    targets = set()
    for rel in from_rels:
      regulators.update(rel.regulators())
      targets.update(rel.targets())
    regulator_nodetypes = '|'.join(set(n.objtype() for n in regulators))
    target_nodetypes = '|'.join(set(n.objtype() for n in targets))
    return self._update_rels_(with_prop, from_rels, regulator_nodetypes, reltypes, target_nodetypes)


  def _update_rels_(self, with_prop:str, from_rels:list[PSRelation],regulatorType:str,relType:str,targetType:str)->int:
    '''
    from_rels must be list of PSRelation with the same regulatorType, relType and targetType
    output:
      (number of updated relations, number of input relations, match used to select relations in Neo4j)
    '''
    dir = '-' if relType in NONDIRECTIONAL  else '->'
    match = f'(a:{Cypher.ident(regulatorType)} {{URN:row.rURN}})-[r:{Cypher.ident(relType)}]{dir}(b:{Cypher.ident(targetType)} {{URN:row.tURN}})'
    print(f'updating {len(from_rels)} relations matched by {match}')

    cypher = '\n'.join([
          'UNWIND $batch AS row',
          'CALL (row) {',
          f"MATCH {match}",
          "WHERE (r.Effect = row.effect OR (r.Effect IS NULL AND row.effect = ''))",
          "AND (r.Mechanism = row.mechanism OR (r.Mechanism IS NULL AND row.mechanism = ''))",
          f"SET r.{Cypher.ident(with_prop)} = row.propValue",
          "RETURN COUNT(r) AS updatedCount",
          "} IN TRANSACTIONS OF 1000 ROWS",
          "RETURN sum(updatedCount) AS updatedCount"
        ])

    batch = []
    for rel in from_rels:
      if with_prop in rel:
        prop_values = rel.get_props(with_prop)
        prop_value = rel[with_prop] if len(prop_values) > 1 else rel[with_prop][0]
        regulators = rel.regulators()
        targets = rel.targets()
        rel_effect = rel.effect(unknown='_')
        rel_mechanism = rel.mechanism(if_missing_return='_')
        for r in regulators:
          for t in targets:
            batch.append({'rURN': r.urn(),
                          'tURN': t.urn(),
                          'effect': rel_effect,
                          'mechanism': rel_mechanism,
                          'propValue': prop_value})
    
    total_updated = 0
    parameters = {'batch': batch, 'request_name': f'Update relation with {with_prop}'} 
    for result,request_name in self.run_cypher(cypher,parameters):
      batch_updated = result[0]['updatedCount'] if result else 0
      total_updated += batch_updated
      print(f'Batch updated {batch_updated} relations. Total updated so far: {total_updated}')
    return total_updated, len(from_rels), match


  def create_group(self,group_name:str,link_type:str,members:list[PSObject]):
    '''
    if link_type = "part_of" , creates Group with members
    if link_type = "is_a" creates ontology concept with label equal to label of the first member with members linked by "is_a"
    '''
    memberUrns = ResnetGraph.urns(members)
    if link_type == "part_of":
      cypher,params = Cypher.create_group(group_name,memberUrns)
    else:
      label = members[0].objtype()
      cypher,params = Cypher.create_ontology_group(group_name,label,memberUrns)
      
    with self.session() as session:
      result = session.run(cypher,params)
      record = result.single()
      if record:
        p_name = record["p"]["Name"]
        linked_count = len(record["LinkedUrns"])
        print(f"✅ Success! Merged '{p_name}' and linked {linked_count} new compounds.")
        print(f"Linked URNs: {record['LinkedUrns']}")
      else:
        print("⚠️ Query ran, but no group was created.")


  def add2group(self,group_name:str,link_type:str,nodeProps:dict[str,list[str|int|float]],with_childs=False):
    '''
    if link_type = "part_of" , adds members to Group
    if link_type = "is_a" adds members to ontology concept with label equal to label of the first member with members linked by "is_a"
    nodeProps = {propName:[propValue1,propValue2,...]}, use OBJECT_TYPE string to speed up node selection
    '''
    objtype = nodeProps.pop(OBJECT_TYPE,[])[0]
    members = set()
    for propName, propList in nodeProps.items():
      members.update(self.get_nodes(objtype,propName,propList,with_childs=with_childs))
    members = list(members)
    memberUrns = ResnetGraph.urns(members)

    if link_type == "part_of":
      cypher,params = Cypher.create_group(group_name,memberUrns)
    else:
      label = objtype if objtype else members[0].objtype()
      cypher,params = Cypher.create_ontology_group(group_name,label,memberUrns)
      
    with self.session() as session:
      result = session.run(cypher,params)
      record = result.single()
      if record:
        p_name = record["p"]["Name"]
        linked_urns = set(memberUrns).intersection(record["LinkedUrns"])
        print(f"✅ Success! Added '{len(linked_urns)}' to {p_name}.")
        print(f"Linked URNs: {linked_urns}")
      else:
        print("⚠️ Query ran, but no group was updated.")


  @staticmethod
  def _find_and_return_node(tx:tx, node:PSObject):
      query = (
          'MATCH (n:{type}) WHERE n.URN = $urn '
          'RETURN n.Name AS Name, n.URN as urn, labels(n) as ObjTypeName'
          # labels(n) returns list
      )
      query = query.format(type=Cypher.ident(node.objtype()))
      neo4j_result = tx.run(query, urn=node.urn())
      return {(record["Name"], record["urn"], record['ObjTypeName'][0]) for record in neo4j_result}
  
  """
  def __create_node(self, tx:tx, n: PSObject):
      node_found = self._find_and_return_node(tx, n)
      if len(node_found) > 0:
          return {(node[0], node[1], node[2][0]) for node in node_found}
      else:
          node_type = n['ObjTypeName'][0]
          query = ('CREATE (n:' + node_type + '{' + self.__get_node_labels(n) + '})'
                                                                                'RETURN n.Name as Name, n.URN as urn, labels(n) as ObjTypeName'
                    )  # labels(n) returns list
          neo4j_result = tx.run(query)
          try:
              return {(record["Name"], record["urn"], record['ObjTypeName'][0]) for record in neo4j_result}
          # Capture any errors along with the query and data for traceability
          except ServiceUnavailable as exception:
              logging.error(f"{query} raised an error:\n{exception}")
              raise


  def load_nodes_1by1(self, resnet:ResnetGraph):
      nodes = resnet.nodes(data=True)
      with self.session() as session:
          # Write transactions allow the driver to handle retries and transient errors
          for i, d in nodes:
              neo4j_result = session.execute_write(self.__create_node, d)
              for record in neo4j_result:
                  print(f'Neo4j got node: \"{record[0]}\" of type {record[2]} with URN={record[1]}')
  """
  
  def __create_nodes(self, tx:tx, nodes:list): #OLD
      create_node_count = 0
      for n in nodes:
          node_found = self._find_and_return_node(tx, n)
          if len(node_found) > 0:
              continue
          else:
              node_type = n['ObjTypeName'][0]
              query = ('CREATE (n:' + node_type + '{' + self.__get_node_labels(n) + '})'
                          'RETURN n.Name as Name, n.URN as urn, labels(n) as ObjTypeName'
                      )  # labels(n) returns list
              tx.run(query)
              create_node_count += 1
      return create_node_count

  
  def load_node_list(self, nodes:list):#OLD
      with self.driver.session() as session:
          # Write transactions allow the driver to handle retries and transient errors
          create_node_count = session.execute_write(self.__create_nodes, nodes)
      return create_node_count


  def load_nodes(self,resnet:ResnetGraph,max_wokers=5):#OLD
      start = time.time()
      nodes = resnet._get_nodes()
      with ThreadPoolExecutor(max_workers=max_wokers, thread_name_prefix='loading nodes') as executor:
          chunk_len = int(len(nodes)/max_wokers)
          chunks = [nodes[x:x+chunk_len] for x in range(0, len(nodes), chunk_len)]
          futures = list()
          for chunk in chunks:
              futures.append(executor.submit(self.load_node_list,chunk))
          
          create_node_count = 0
          for f in futures:
              create_node_count += f.result()

      print('%d nodes were loaded in %s' % (create_node_count,execution_time(start)))
      print('%d nodes were found in database' % (len(nodes) - int(create_node_count)))


  def __import_rel(self, relation:PSRelation):#OLD
    cypher, params = Cypher.importRel(relation)
    with self.session() as session:
      try:
        session.run(cypher, params)
        return len(params['pairs'])
      except Exception as e:
        print(f"Error during network retrival: {e}")
        raise


  def import_rels(self, rels:list[PSRelation], max_workers=None):#OLD
    start = time.time()
    relcount = 0
    with self.session() as session:
      for cypher, params in Cypher.importRels(rels):
        try:
          relcount += session.run(cypher, params)
        except Exception as e:
          print(f"Error during network retrival: {e}")
          raise

      print(f'{relcount} relations were loaded in {execution_time(start)}')
    return relcount


  def load_relations_1by1(self, resnet:ResnetGraph):#OLD
    with self.session() as session:
      rel_counter = 0
      for _, _, rel in resnet.edges.data('relation'):
        neo4j_result = session.execute_write(self.__import_rel, rel)
        for record in neo4j_result:
          print(f"Created {record[1]}: {record[0]} -> {record[2]} relation")
          rel_counter += 1
          if rel_counter%10000 == 0:
            print(f'\n\nImported {rel_counter} relations\n\n')

  
  def load_graph2neo4j(self, resnet:ResnetGraph):#OLD
      resnet_size = resnet.number_of_edges()
      print('Importing Resnet with %d edges into local Neo4j' % resnet_size)
      import_start = time.time()
      resnet.load_references()
      for cypher, params in Cypher.importNodes(resnet._get_nodes()):
        with self.session() as session:
          session.run(cypher, params)
        
      if resnet_size > 50000:
        self.import_rels(resnet._psrels())
      else:
        self.load_relations_1by1(resnet)

      print("Graph with %d nodes and %d edges was imported into Neo4j in %s ---" % 
          (resnet.number_of_nodes(), resnet_size, execution_time(import_start)))

  from concurrent.futures import ThreadPoolExecutor


  @staticmethod
  def __update(tx, update_cypher:str, batch:list):#OLD
    """
    This function represents the work done inside a single transaction.
    The 'tx' object is provided by the driver's execute_write method.
    """
    result = tx.run(update_cypher, batch=batch)
    return list(result)


  def process_update(self, update_cypher:str, chunk:list):#OLD
    """
    Each thread runs this: opens a session and calls execute_write.
    """
    with self.session() as session:
      return session.execute_write(self.__update, update_cypher, chunk)


  def _unwind_tx_(self, update_cypher:str, full_list:list, 
               chunk_size=10000,request_name='',multithread=True):#OLD
    '''
      Cypher query must contain UNWIND $batch AS row and use row.{item} to refer to items in the list
    '''
    if request_name:
      print(f'Multithread update with query "{request_name}" with chunks {chunk_size} and total input {len(full_list)}')
    
    if multithread:
      with ThreadPoolExecutor() as ex:
        futures = [
          ex.submit(self.process_update, update_cypher, chunk) 
          for chunk in [full_list[i:i + chunk_size] for i in range(0, len(full_list), chunk_size)]
        ]
      for future in as_completed(futures):
        try:
          yield future.result()
        except Exception as e:
          print(f"A batch failed: {e}")
    else:
      for chunk in [full_list[i:i + chunk_size] for i in range(0, len(full_list), chunk_size)]:
        yield self.process_update(update_cypher, chunk)


  def ExistnotExist(self, rels:list[PSRelation])->tuple[list[PSRelation],list[PSRelation]]:
    '''
    Return (missing relations, existing relations), preserving input order in each list.
    Use parallel RelationID lookups grouped by relationship type.
    Database errors propagate to the caller.
    '''
    ids_by_type = {}
    for rel in rels:
      # RelationID must go to Cypher as an INTEGER (int64), as it is stored in Neo4j; a string would never match
      ids_by_type.setdefault(rel.objtype(), set()).add(int(rel.neo4j_relationID()))
    self._ensure_relid_indexes_once(ids_by_type)   # without the index each chunk scans all relations of the type

    cypher = '\n'.join([
      'MATCH ()-[r:`{reltype}`]->()',
      'WHERE r.RelationID IN $rel_ids',
      'RETURN collect(DISTINCT r.RelationID) AS found_ids'
      ])
    
    CHUNK_SIZE = 5000
    exist_ids_by_type = {reltype: set() for reltype in ids_by_type}
    with ThreadPoolExecutor() as ex:
      futures = {}
      for reltype, rel_ids in ids_by_type.items():
        query = cypher.format(reltype=Cypher.ident(reltype)[1:-1])
        id_list = list(rel_ids)
        for start in range(0, len(id_list), CHUNK_SIZE):
          chunk = id_list[start:start + CHUNK_SIZE]
          future = ex.submit(
            self.run_cypher, query,
            {'rel_ids': chunk, 'request_name': f'ExistNotExist4{reltype}_{start // CHUNK_SIZE}'}
          )
          futures[future] = reltype

      for future in as_completed(futures):
        records, _ = future.result()
        exist_ids = exist_ids_by_type[futures[future]]
        for record in records:
          exist_ids.update(record['found_ids'])

    missing_rels = []
    existing_rels = []
    for rel in rels:
      if rel.neo4j_relationID() in exist_ids_by_type[rel.objtype()]:
        existing_rels.append(rel)
      else:
        missing_rels.append(rel)

    return existing_rels, missing_rels


  def _ensure_relid_indexes_once(self, reltypes):
    '''ensure_relationid_indexes() for the relation types not yet checked by this object (cheap when called per batch)'''
    checked = self.__dict__.setdefault('_relid_index_types', set())
    new_types = [t for t in reltypes if t not in checked]
    if new_types:
      checked.update(new_types)
      self.ensure_relationid_indexes(new_types)


  def add_source_to_rels(self, rels:list[PSRelation], source:str, chunk_size=5000)->int:
    '''
    Adds source to the Source property of the relations in Neo4j that have the RelationID of the rels.
    An existing Source is never replaced: a string value is converted to a list, and source is appended
    to it unless it is already there. Returns the number of relations whose Source changed.
    '''
    if not source or not rels:
      return 0
    ids_by_type = defaultdict(set)
    for rel in rels:
      # RelationID must go to Cypher as an INTEGER (int64), as it is stored in Neo4j; a string would never match
      ids_by_type[rel.objtype()].add(int(rel.neo4j_relationID()))
    # Relations are found by RelationID. Without an index on it every lookup scans ALL relations of the type, so the index
    # is created once per type (IF NOT EXISTS: a no-op when it exists) and the lookup is ONE `IN $ids` match per chunk:
    # an index multi-seek with the index, a single scan per chunk (not one scan per id) without it.
    self._ensure_relid_indexes_once(ids_by_type)
    changed = 0
    for reltype, ids in ids_by_type.items():
      id_list = list(ids)
      cypher = '\n'.join([
        f'MATCH ()-[r:{Cypher.ident(reltype)}]->()',
        'WHERE r.RelationID IN $ids',
        'WITH r, [] + coalesce(r.Source, []) AS current',    # string -> [string]; list stays a list
        'WITH r, current, NOT $source IN current AS needs',
        'FOREACH (_ IN CASE WHEN needs THEN [1] ELSE [] END | SET r.Source = current + $source)',
        'RETURN count(r) AS matched, sum(CASE WHEN needs THEN 1 ELSE 0 END) AS changed, collect(r.Source)[0] AS sample'])
      matched = 0
      type_changed = 0
      sample = None
      for i in range(0, len(id_list), chunk_size):
        with self.session() as s:
          rec = s.run(cypher, ids=id_list[i:i+chunk_size], source=source).single()
          if rec:
            matched += rec['matched']
            type_changed += rec['changed'] or 0
            if sample is None: sample = rec['sample']
      changed += type_changed
      print(f"Source '{source}' - {reltype}: {matched} of {len(id_list)} RelationIDs found in Neo4j database '{self.database}' at {self.uri}, Source added to {type_changed}; Source of the first relation now: {sample!r}",flush=True)
    return changed


  def _resolve_node_labels(self, nodes:list[PSObject], chunk_size=20000)->tuple[dict[str,str],dict[str,tuple[str,str]]]:
    '''
    A URN identifies ONE node, whatever label the imported file gives it. Returns
      urn2label - {URN: label to use}: the label the node already has in the database, else the label of the first
                  node with that URN in this batch
      changed   - {URN: (label in the file, label used)} for the nodes whose label differs, i.e. the ones merged
                  into an existing node (or into another node of this batch) of another type
    '''
    wanted = dict()
    for n in nodes:
      wanted.setdefault(n.urn(), n.objtype())
    urns = list(wanted)
    in_db = dict()
    if urns:
      for label in self.DBnodeLabels():
        for i in range(0, len(urns), chunk_size):
          part = urns[i:i+chunk_size]
          with self.session() as s:
            for rec in s.run(f'MATCH (n:{Cypher.ident(label)}) WHERE n.URN IN $urns RETURN n.URN AS urn', urns=part):
              urn = rec['urn']
              if urn not in in_db or label == wanted.get(urn):  # a node that already has the file's own label wins
                in_db[urn] = label
    urn2label = {urn: in_db.get(urn, label) for urn, label in wanted.items()}
    changed = {urn: (wanted[urn], used) for urn, used in urn2label.items() if used != wanted[urn]}
    return urn2label, changed


  def ensure_urn_constraints(self, labels, await_seconds=600):
    '''
    Uniqueness constraint on URN for every label (CREATE CONSTRAINT ... IF NOT EXISTS): MERGE alone does not stop two
    concurrent writers from both creating the same node. A constraint is per label, so the same URN under two
    labels is stopped by _resolve_node_labels, not by the constraint.
    Cannot be created while the label already holds duplicate URNs (or an index on URN exists): a message says so, the import goes on.
    '''
    checked = self.__dict__.setdefault('_urn_constraint_labels', set())
    created = 0
    for label in sorted(set(labels) - checked):
      checked.add(label)
      name = 'urn_unique_' + re.sub(r'\W', '_', label)
      try:
        with self.session() as s:
          s.run(f'CREATE CONSTRAINT `{name}` IF NOT EXISTS FOR (n:{Cypher.ident(label)}) REQUIRE n.URN IS UNIQUE').consume()
        created += 1
      except Exception as e:
        print(f'Could not create the URN uniqueness constraint for {label} nodes (duplicate URNs, an existing index on URN, or no permission): {str(e)[:300]}',flush=True)
    if created:
      try:
        with self.session() as s:
          s.run(f'CALL db.awaitIndexes({int(await_seconds)})').consume()
      except Exception as e:
        print(f'URN constraints are still being built, continuing: {e}',flush=True)


  def _ensure_nodeids(self, nodes:list[PSObject], urn2label:dict[str,str], chunk_size=20000)->int:
    '''
    Sets NodeID (PSObject.neo4j_NodeID(), the hash of the URN) on the nodes of the batch that are in Neo4j without it:
    nodes written by an older import or by another tool, including the existing node an imported node was merged into.
    Returns the number of nodes that got a NodeID.
    '''
    rows_by_label = defaultdict(dict)
    for n in nodes:
      rows_by_label[urn2label.get(n.urn(), n.objtype())][n.urn()] = n.neo4j_NodeID()
    fixed = 0
    for label, id_by_urn in rows_by_label.items():
      rows = [{'urn':u, 'id':i} for u,i in id_by_urn.items()]
      for i in range(0, len(rows), chunk_size):
        with self.session() as s:
          rec = s.run(f'UNWIND $rows AS row MATCH (n:{Cypher.ident(label)} {{URN: row.urn}}) WHERE n.NodeID IS NULL '
                      'SET n.NodeID = row.id RETURN count(n) AS fixed', rows=rows[i:i+chunk_size]).single()
          fixed += rec['fixed'] if rec else 0
    return fixed


  def add_missing_nodeids(self, batch_size=50000)->int:
    '''
    Gives every node in the database that has a URN but no NodeID its NodeID = deterministic_hash64(URN) (the same value
    PSObject.neo4j_NodeID() computes). Run once to repair nodes imported before NodeID was always written.
    '''
    total = 0
    while True:
      with self.session() as s:
        urns = [r['urn'] for r in s.run('MATCH (n) WHERE n.URN IS NOT NULL AND n.NodeID IS NULL RETURN n.URN AS urn LIMIT $n', n=batch_size)]
        if not urns:
          break
        rows = [{'urn':u, 'id':deterministic_hash64(u)} for u in urns]
        fixed = s.run('UNWIND $rows AS row MATCH (n {URN: row.urn}) WHERE n.NodeID IS NULL SET n.NodeID = row.id RETURN count(n) AS fixed', rows=rows).single()['fixed']
      total += fixed
      print(f'NodeID added to {total} nodes so far',flush=True)
      if not fixed:
        break
    return total


  def importGraph(self, nodes:list[PSObject], rels:list[PSRelation], add_source='')->int:
    '''
    Import graph data, serializing reference batches that share the PostgreSQL connection.
    Neo4j batches run in parallel.
    add_source - if given, it is added to Source of ALL imported relations, also of those that already exist in Neo4j
                 (same RelationID); an existing Source is kept and extended into a list
    '''
    start = time.time()
    node_created_count = 0
    print(f'Start importing {len(rels)} relations for {len(nodes)} nodes',flush=True)
    urn2label = dict()
    nodes_for_postgres = nodes
    for n in nodes:
      n.neo4j_NodeID()   # set NodeID now, before the Postgres thread and the Cypher builder read the node in parallel
    if nodes:
      # one URN = one node: a node whose URN is already in the database under another label is merged into that node
      urn2label, merged = self._resolve_node_labels(nodes)
      self.ensure_urn_constraints(set(urn2label.values()))
      if merged:
        print(f'{len(merged)} node(s) have a URN that already exists with another label and are merged into the existing node, e.g.:',flush=True)
        for urn, (file_label, used_label) in list(merged.items())[:5]:
          print(f'    {urn}: {file_label} -> {used_label}',flush=True)
        nodes_for_postgres = [n for n in nodes if n.urn() not in merged]

      node_created_count = 0
      with ThreadPoolExecutor(max_workers=2,thread_name_prefix="ImportNodes") as ex:
        postgres_nodes_future = ex.submit(self.postgres._insert_nodes_, nodes_for_postgres)
        for records, request_name in self._unwind_(Cypher.importNodes(nodes, urn2label=urn2label)):
          node_type = request_name.split('_')[-1]
          for record in records:
            created_count, total_processed = record['createdCount'], record['totalProcessed']
            node_created_count += created_count
            print(f'Created {created_count} new {node_type} out of {total_processed} submitted {request_name}',flush=True)
        try:
          postgres_nodes_future.result()
        except Exception as e:
          print_error_info(f"Postgres batch failed: {e}")
    print(f"Imported {node_created_count} new nodes out of {len(nodes)} in {execution_time(start)}",flush=True)
    
    if nodes:
      try:
        fixed = self._ensure_nodeids(nodes, urn2label)
        if fixed:
          print(f'Added the missing NodeID to {fixed} existing node(s)',flush=True)
      except Exception as e:
        print(f'Could not add the missing NodeIDs: {e}',flush=True)

    # splitting rels into new and existing first in Python is the faster strategy than using node+rel status checks in Neo4j
    # finding new relations and importing them into Neo4j:
    exist_rels, new_rels = self.ExistnotExist(rels)
    print (f"In {len(rels)} relations: {len(exist_rels)} existing, {len(new_rels)} new",flush=True)
   
    stats = Counter()
    total_created_rel = 0
    total_inserted_ref = 0
    with ThreadPoolExecutor(max_workers=2,thread_name_prefix="ImportRels") as ex:
      postgres_rels_future = ex.submit(self.postgres.import_refs, exist_rels, new_rels)
      if add_source and exist_rels:
        n_src_future = ex.submit(self.add_source_to_rels, exist_rels, add_source)
      if new_rels:
        for c,p in Cypher.importRels(new_rels, urn2label=urn2label):
          records,request_name = self.run_cypher(c,p)
          # request_name = 'importRels:{aType}/{relType}/{bType}' (see Cypher.importRels); '/' cannot occur in a type name,
          # unlike '_' (e.g. SmallMol_is_a_SmallMol, "is_a")
          regulatorType, relType, targetType = request_name.split(':', 1)[1].split('/')
          for record in records:
            count = record['relcount']
            stats[(regulatorType, relType, targetType)] += count
            print(f'Created {count} relations for {regulatorType}-{relType}->{targetType} triple',flush=True)
        
        relTypeCounter = Counter()
        for (regulatorType, relType, targetType), count in stats.items():
          relTypeCounter[relType] += count
        print(f"Created relation type breakdown: {dict(relTypeCounter)}",flush=True)
        print(f"Created triples breakdown: {dict(stats)}",flush=True)
        total_created_rel = sum(stats.values())
        print(f"Imported {total_created_rel} out of {len(new_rels)} new relations into Neo4j in {execution_time(start)}.",flush=True)
      else:
        print("No new relations to import into Neo4j")
        
      try:
        total_inserted_ref = postgres_rels_future.result()
      except Exception as e:
        print_error_info(f"Postgres batch failed: {e}")
        
      if add_source and exist_rels:
        try:
          n_src = n_src_future.result()
          print(f"Added Source '{add_source}' to {n_src} of {len(exist_rels)} existing relations",flush=True)
        except Exception as e:
          print(f"Could not add Source '{add_source}' to existing relations: {e}",flush=True)

    return node_created_count, total_created_rel, total_inserted_ref
   
  ########################### CURATION METHODS ########################### CURATION METHODS ###########################
  def delete_rels_with(self, values:list[str], in_propName:str):
    cypher = f'UNWIND $relIds AS idToDelete MATCH ()-[r]->() WHERE r.{Cypher.ident(in_propName)} = idToDelete DELETE r'
    with self.session() as session:
      session.run(cypher, {'relIds': values})
      print(f"Deleted {len(values)} relations with {in_propName}: {values}")


  def node_citation_count(self,seedtype='',reltype='', neighbortype='', source='Medscan') -> dict[str, PSObject]:
    '''
    input:
      seedtype: filter for seed node type (label), if empty retreives data for all node types
      reltype: filter for relation type, if empty retreives data for all relation types linked to each seed node,
      neighbortype: filter for neighbor node type (label), if retreives data for any neighbor type linked to each seed node,
      set neighbortype to empty to calculate citation count for non-directional relations connecting nodes of the same type, e.g. protein-protein interactions
    output:
      dict[str, PSObject] - mapping from node URNs to PSObjects updated with 'CitationCount' and 'Connectivity'
    '''
    print('Collecting reference density and connectivity for nodes in Neo4j...')
    s = f's:{Cypher.ident(seedtype)}' if seedtype else 's'
    r = f'r:{Cypher.ident(reltype)}' if reltype else 'r'
    n = f'n:{Cypher.ident(neighbortype)}' if neighbortype else '' #if neighbortype is empty will match any neighbor node
    source = Cypher.strlit(source)

    cypher = f"MATCH ({s})-[{r}]-({n}) WHERE r.Source = {source} RETURN count(DISTINCT s) AS ConnectedNodeCount, count(r) AS TotalRelCount"
    if neighbortype:
      cypher += f', count(DISTINCT n) AS NeighborNodeCount'
    result = self.session().run(cypher)
    record = result.single()
    nodeCount = record['ConnectedNodeCount']
    relCount = record['TotalRelCount']
    if neighbortype:
      neighborCount = record['NeighborNodeCount']
    s_type = seedtype if seedtype else 'any type of node'
    n_type = neighbortype if neighbortype else 'any type of neighbor node'
    rel_type = reltype if reltype else 'any type of relation'
    if neighbortype:
      print(f'{nodeCount} {s_type}s are connected via {rel_type} to {neighborCount} {n_type}s in database with {relCount} relations')
    else:
      print(f'{nodeCount} {s_type}s are connected via {rel_type} in database with {relCount} relations')
    if nodeCount == 0:
      return dict()
    
    # match in both directions to calculate citationCount for both regulators and targets
    # RelationNumberOfReferences is list in merged relations. 
    # "reduce" is used to accomodate both single value and multivalue RelationNumberOfReferences. 
    # and sum() sums up RelationNumberOfReferences across all matched relations to calculate total citation count for a node
    seed_cypher = f"""
      MATCH ({s})
      WHERE EXISTS {{({s})-[]-()}}
      MATCH ({s})-[{r}]-({n})
      WHERE r.Source = {source}
      RETURN s as seed, count(r) AS relCount, 
      sum(reduce(total = 0, x IN apoc.convert.toList(r.RelationNumberOfReferences) | total + x)) AS citationCount
    """
    start = time.time()
    node_dict = dict()
    with self.session() as session:
      result = session.run(seed_cypher)
      for record in result:
        node = self.__record2psobj(record['seed'])
        citation_count = record['citationCount']
        rel_count = record['relCount']
        if citation_count > 0 :
          node.update_with_value('CitationCount',citation_count)
          node.update_with_value(CONNECTIVITY,rel_count)
          node_dict[node.urn()] = node

      if neighbortype:
        target_cypher = f"""
          MATCH ({s})-[{r}]-({n})
          WHERE r.Source = {source}
          RETURN n as target, count(r) AS relCount, 
          sum(reduce(total = 0, x IN apoc.convert.toList(r.RelationNumberOfReferences) | total + x)) AS citationCount
        """
        result = session.run(target_cypher)
        for record in result:
          return_node = self.__record2psobj(record['target'])
          citation_count = record['citationCount']
          rel_count = record['relCount']

          return_urn = return_node.urn()
          if return_urn in node_dict:
            my_node = node_dict[return_urn]
            my_node['CitationCount'][0] += citation_count
            my_node[CONNECTIVITY][0] += rel_count
          else:
            return_node.update_with_value('CitationCount',citation_count)
            return_node.update_with_value(CONNECTIVITY,rel_count)
            node_dict[return_node.urn()] = return_node
      
      print(f'Total collected {len(node_dict)} nodes in {execution_time(start)}')
    return node_dict
  

  def snippets_df(self,relids: list[str], only_reltypes=[]):
    '''
    output:
      pd.Dataframe with columns: ['Regulators','Targets','msrc','Effect','Confidence (%)','Citation score',
      'RelType,ID','journal','title','doi','pmid']
    '''
    print(f'Fetching snippets from Postgres for {len(relids)} relations ...')
    r = f"r:{'|'.join(only_reltypes)}" if only_reltypes else "r"
    cypher = f"""
    MATCH (a)-[{r}]->(b) 
    WHERE r.RelationID IN $id_list
    RETURN a, r, b
    """
    requeste_name = f"Fetch snippets for {len(relids)} relations"
    params = {'id_list': relids}
    graph2display = self.fetch_graph(cypher, parameters=params, request_name=requeste_name)
    graph2display = self.annotate_nodes(graph2display, with_prop="MedScan ID")

    relid2attrs = {}
    for rel in graph2display._psrels():
      raw_ids = rel.get('RelationID')
      if isinstance(raw_ids, str):
        raw_ids = [raw_ids]

      regulators = ','.join([n.name()+':'+n.get_prop("MedScan ID") for n in rel.regulators()])
      targets = ','.join([n.name()+':'+n.get_prop("MedScan ID")  for n in rel.targets()])
      confidence = rel['Confidence (%)'][0] if 'Confidence (%)' in rel else NAN
      citation_score = rel['Citation score'][0] if 'Citation score' in rel else NAN
      refcount = rel.count_refs()
      rel_attrs = (regulators, targets, rel.objtype(), rel.effect(), confidence, citation_score, refcount)

      for raw_id in raw_ids:
        relid2attrs[raw_id] = rel_attrs

    rel_props = self.postgres.get_refs(set(relid2attrs.keys()))
    row_count = len(rel_props)
    rel_props = rel_props[rel_props['msrc'].notna()]
    rel_props = rel_props[rel_props['msrc'].astype(str).str.strip().ne('')]
    print(f'Fetched {len(rel_props)} rows with non-empty snippets out of {row_count} total rows for {len(relid2attrs)} relation ids')
    
    rel_props['id'] = rel_props['id'].astype(str)
    default_attrs = ('', '', '', '', 0, 0, 0)
    mapped_attrs = rel_props['id'].map(lambda rid: relid2attrs.get(rid, default_attrs))
    rel_props[['Regulators', 'Targets', 'RelType', 'Effect', 'Confidence (%)', 'Citation score',REFCOUNT]] = pd.DataFrame(
      mapped_attrs.tolist(), index=rel_props.index)

    #rel_props['RelType,ID'] = rel_props['RelType']+": "+rel_props['id']
    
    # deduplicating rows
    def sentences_key(row):
      return row['Regulators']+'_'+row['Targets']+'_'+row['msrc'][0:30]+row['RelType']+' '+row['Effect']

    rel_props = rel_props.sort_values(by='msrc', key=lambda x: x.str.len(), ascending=False)
    rel_props['sentence_key'] = rel_props.apply(sentences_key, axis=1)
    rel_props = rel_props.drop_duplicates(subset='sentence_key', keep='first')

    col2display = ['Regulators','Targets','msrc','RelType','Effect','journal','title','doi','pmid','id',REFCOUNT]
    snippets_df = rel_props[col2display]
    snippets_df = snippets_df.rename(columns={'id':RELATIONID})
    snippets_df = snippets_df.drop_duplicates(subset=['Regulators','Targets','msrc','Effect','RelType',RELATIONID], keep='first')
    print(f'Finished fetching {len(snippets_df)} snippets for {len(relids)}')
    snippets_df = df.from_pd(snippets_df, dfname='Snippets')
    snippets_df = snippets_df.sortrows(by=['Regulators','Targets','RelType',RELATIONID,'msrc'])
    return snippets_df
  

  def annotate_nodes(self,in_graph:ResnetGraph, with_prop:str):
    '''
    Annotates nodes in input graph with a new property from Neo4j database with_prop containing the count of relations from the specified source in Neo4j connected to each node in the input graph. 
    '''
    nodeids2urn = {node['NodeID'][0] : node['URN'][0] for uid,node in in_graph.nodes(data=True)}
    nodeids2props = self.postgres.nodeid2prop(list(nodeids2urn.keys()), with_prop)
    urn2props = {nodeids2urn[nodeid]:props for nodeid, props in nodeids2props.items()}
    my_graph = in_graph.copy()
    my_graph.set_node_annotation(urn2props, with_prop)
    print(f'Annotated {len(urn2props)} nodes in input graph with property {with_prop} from Postgres')
    return my_graph
  

  def import_relprops(self, rel_props_df:df, relid_col:str=RELATIONID, prop_value_col=[]):
    '''
    Imports relation properties from the input dataframe to Neo4j. The dataframe must contain a column with relation ids that match the relation ids in Postgres and a column with the property values to be imported. The relation ids must be in the format "r:{reltype} {effect} {confidence}" to match the relation ids in Postgres.
    input:
      rel_props_df: dataframe with columns [relid_col, prop_value_col]
      relid_col: name of the column containing relation ids in the format "r:{reltype} {effect} {confidence}"
      prop_value_col: name of the column containing property values to be imported
    '''
    if not prop_value_col:
      prop_value_col = [col for col in rel_props_df.columns if col != relid_col]

    cypher = '''
    UNWIND $batch AS row
    MATCH ()-[r]->()
    WHERE r.RelationID = row.relId
    '''

    set_clauses = []
    for prop_col in prop_value_col:
      set_clauses.append(f'r.{prop_col} = row.{prop_col}')

    cypher += ' SET ' + ', '.join(set_clauses)

    batch = []
    for idx in rel_props_df.index:
      rel_id = rel_props_df.at[idx, relid_col]
      prop_values = {prop_col: rel_props_df.at[idx, prop_col] for prop_col in prop_value_col}
      batch.append({'relId': rel_id, **prop_values})

    with self.session() as session:
      for result,request_name in self._unwind_tx_(cypher, batch, request_name=f'Import relation properties for {len(batch)} relations'):
        pass

    print(f'Finished importing properties for {len(batch)} relations to Postgres')
    return


  @staticmethod
  def color_sentences(snippets_df:df, outfile:str):
    '''
    Colors sentences in the input dataframe by highlighting the part of the sentence corresponding to the regulator in green and the part corresponding to the target in red.
    input:
      snippets_df: dataframe with columns ['Regulators','Targets','msrc','Effect','Confidence (%)','Citation score','RelType,ID','journal','title','doi','pmid']
      'Regulators','Targets' must be in format "Name:MedScanID" and the MedScanID must be present in the sentence in the format "ID{MedScanID=...}" for the coloring to work.
    '''
    sheet_name = getattr(snippets_df, '_name_', 'Sheet1')
    with pd.ExcelWriter(outfile, engine="xlsxwriter") as writer:
      snippets_df.to_excel(writer, sheet_name=sheet_name, index=False)
      workbook = writer.book
      worksheet = writer.sheets[sheet_name]
      for col_num, value in enumerate(snippets_df.columns):
        worksheet.write(0, col_num, value)

      normal_format = workbook.add_format({"color": "black"})      
      green_format = workbook.add_format({"color": "green", "bold": True})
      red_format = workbook.add_format({"color": "red", "bold": True})
      col_idx = snippets_df.columns.get_loc("msrc")

      def append_fragment(fragments:list[tuple], fragment_format, text:str):
        if text:
          fragments.append((fragment_format, str(text)))
      
      rownum = 1
      for idx in snippets_df.index:
        regulator_nameid = snippets_df.at[idx, 'Regulators']
        regulator_id = regulator_nameid.split(':')[1]
        target_nameid = snippets_df.at[idx, 'Targets']
        target_id = target_nameid.split(':')[1]
        sentence = snippets_df.at[idx, 'msrc']
        # 1. Capture the word inside parentheses so re.split keeps the matches in the resulting list
        # Using \b flags exact word matches, and re.IGNORECASE handles capitalized instances
        formatted_fragments = []
        previous_markup_end = 0
        markup_start = sentence.find('ID{')
        normal_frmt_str = ''
        while markup_start != -1:
          end_idpos = sentence.find('=', markup_start)
          markup_ids = sentence[markup_start+3:end_idpos].split(',')
          end_markup = sentence.find('}', end_idpos)+1
          if regulator_id in markup_ids:
            if markup_start > previous_markup_end:
              normal_frmt_str += str(sentence[previous_markup_end:markup_start])
              append_fragment(formatted_fragments, normal_format, normal_frmt_str)
              append_fragment(formatted_fragments, green_format, sentence[markup_start:end_markup])
              normal_frmt_str = ''
          elif target_id in markup_ids:
            if markup_start > previous_markup_end:
              normal_frmt_str += str(sentence[previous_markup_end:markup_start])
              append_fragment(formatted_fragments, normal_format, normal_frmt_str)
              append_fragment(formatted_fragments, red_format, sentence[markup_start:end_markup])
              normal_frmt_str = ''
          else:
            # markup does not contain regulator or target, add it with normal format
            normal_frmt_str += str(sentence[previous_markup_end:end_markup])
        
          if end_markup > previous_markup_end:
            previous_markup_end = end_markup
            markup_start = sentence.find('ID{', previous_markup_end)
          else:
            # to avoid infinite loop in case of malformed sentence with missing closing }
            break

        if previous_markup_end < len(sentence):
          append_fragment(formatted_fragments, normal_format, sentence[previous_markup_end:])
        
        try:
          if not formatted_fragments:
            worksheet.write(rownum, col_idx, sentence, normal_format)
          elif len(formatted_fragments) == 1:
            fragment_format, fragment_text = formatted_fragments[0]
            worksheet.write(rownum, col_idx, fragment_text, fragment_format)
          else:
            rich_args = []
            for fragment_format, fragment_text in formatted_fragments:
              rich_args.extend([fragment_format, fragment_text])
            worksheet.write_rich_string(rownum, col_idx, *rich_args)
        except Exception as e:
          print(f"Error writing rich string at row {rownum}, column {col_idx}: {e}")
          continue
        rownum += 1

      sentence_format = writer.book.add_format({"font_size": 9})
      sentence_format.set_text_wrap()
      worksheet.set_column(col_idx, col_idx, 100, sentence_format)
    print(f'Colored sentences and saved to {outfile}')


  def ensure_relationid_indexes(self, reltypes, await_seconds=600):
    '''
    Creates the range index on RelationID for every relation type that does not have one (CREATE INDEX IF NOT EXISTS).
    Updating relations matches them by RelationID; without the index every match scans all relations of the type.
    A user who is not allowed to create indexes gets a message and the update goes on (slowly).
    '''
    created = 0
    for reltype in reltypes:
      name = f'rel_{reltype}_RelationID'
      try:
        with self.session() as s:
          s.run(f'CREATE INDEX `{name}` IF NOT EXISTS FOR ()-[r:`{reltype}`]-() ON (r.RelationID)').consume()
        created += 1
      except Exception as e:
        print(f'Could not create the RelationID index for {reltype} relations (updates of this type will be slow): {e}',flush=True)
        break
    if created:
      print(f'RelationID indexes checked/created for {created} relation types; waiting for them to come online',flush=True)
      try:
        with self.session() as s:
          s.run(f'CALL db.awaitIndexes({int(await_seconds)})').consume()
      except Exception as e:
        print(f'Indexes are still being built, continuing: {e}',flush=True)


  def update_refcount(self, only_greater=True, update_props=True):
    '''
    updates RelationNumberOfSentences/RelationNumberOfReferences of Neo4j relations from Postgres and,
    if update_props is True, the other relation properties of POSTGRES2NEO4J_RELPROPS (see _update_relprops)
    '''
    total_retreived = 0
    total_updated = 0
    total_props_updated = 0
    self.ensure_relationid_indexes(RESNET_REL_TYPES)
    update_batch_size = 10000

    for reltype in RESNET_REL_TYPES:
      print(f"\nUpdating {reltype} relations")
      with self.session() as s:
        # relations from Reaxys have RelationNumberOfSentences = 0 but RelationNumberOfReferences > 0, so we take the max of the two
        # Merging relations in Database->Curate ('combine') turns their counts into lists, e.g. RelationNumberOfSentences = [10, 3].
        # A list is summed into one number (the merged relation holds the sentences of all the relations merged into it);
        # a missing value stays null, as before.
        cypher = f'''MATCH ()-[r:{reltype}]->()
                  WITH r,
                       CASE WHEN r.RelationNumberOfSentences IS NULL THEN null
                            ELSE reduce(total = 0, v IN coll.flatten([r.RelationNumberOfSentences]) | total + coalesce(v, 0))
                       END AS sentences,
                       CASE WHEN r.RelationNumberOfReferences IS NULL THEN null
                            ELSE reduce(total = 0, v IN coll.flatten([r.RelationNumberOfReferences]) | total + coalesce(v, 0))
                       END AS refs
                  RETURN CASE
                      WHEN r.RelationID IS NULL THEN []
                      WHEN r.RelationID IS :: INTEGER NOT NULL THEN [r.RelationID]
                      ELSE r.RelationID
                  END AS id,
                  CASE
                      WHEN sentences >= refs THEN sentences
                      ELSE refs
                  END AS sentnum'''
        
        neo4jsentnums = [(record['id'],record['sentnum']) for record in s.run(cypher)]
      total_retreived += len(neo4jsentnums)
      if not neo4jsentnums:
        continue

      # The two Postgres reads (counts, property values) are independent, so they run in parallel; the property update
      # also writes to Neo4j, and the counts are written only after it has finished, so the two never write at once.
      with ThreadPoolExecutor(max_workers=1,thread_name_prefix='RefcountSelect') as ex:
        refcounts_future = ex.submit(self.postgres.select_refcounts,neo4jsentnums,only_greater=only_greater)
        if update_props:
          total_props_updated += self._update_relprops(reltype, [relid for relid,_ in neo4jsentnums])
        relid2update = refcounts_future.result()
      if not relid2update:
        print(f'No {reltype} relations need refcount update')
        continue

      rows = []
      for relids,sentcount,refcount in relid2update:
        relid = relids if len(relids) > 1 else relids[0]
        rows.append({'id':relid,'sentences':sentcount,'refs':refcount})

      update_cypher = f'''UNWIND $rows AS row
                        MATCH ()-[r:{reltype}]->()
                        WHERE r.RelationID = row.id
                        SET r.RelationNumberOfSentences = row.sentences,
                            r.RelationNumberOfReferences = row.refs
                        RETURN count(r) AS updated'''
      type_updated = 0
      for start in range(0, len(rows), update_batch_size):
        parameters = {'rows': rows[start:start+update_batch_size], 'request_name': f'{reltype}_{start}_refcount_update'}
        records, _ = self.run_cypher(update_cypher, parameters)
        updatedCount = records[0]['updated'] if records else 0
        total_updated += updatedCount
        type_updated += updatedCount
        print(f"{reltype}: counts updated so far: {type_updated} out of {len(rows)} needed refcount update\n")

    print(f"Finished processing all relations\nTotal relations with updated reference/sentence counts: {total_updated}")
    if update_props:
      print(f"Total relations with updated properties from Postgres references: {total_props_updated}")

  def update_bibliometric_credibility(self, prop:str='Bibliometric credibility'):
    '''
    Annotates the Neo4j relations with the property "Bibliometric credibility" taken from the Postgres column scopus_data.relation_score.
    The distinct (RelationID, relation_score) pairs come from joining reference and scopus_data (reference.unique_id = scopus_data.reference_id),
    Neo4j relations are matched by RelationID = reference.id (a relation merged by Database->Curate has a list of ids: the scores of all of them are used).
    relation_score is the same for all references of one RelationID; a relation merged by Database->Curate has several RelationIDs and gets the
    maximum score of them. The value is always one number, replaced and not appended to,
    so running this again after the scores changed gives the new scores. Relations that already hold the right value are not written.
    Relations without a score in Postgres are left as they are.
    '''
    if not self.postgres.has_scopus_score():
      print(f'\033[91mThe Postgres schema {self.postgres.schema} has no table scopus_data with the column relation_score: nothing to do\033[0m',flush=True)
      return
    self.ensure_relationid_indexes(RESNET_REL_TYPES)
    total_with_score = 0
    total_updated = 0
    for reltype in RESNET_REL_TYPES:
      print(f"\nAnnotating {reltype} relations with {prop}",flush=True)
      current = {}
      with self.session() as s:
        for rec in s.run(f'MATCH ()-[r:{reltype}]->() RETURN r.RelationID AS id, r.`{prop}` AS cur'):
          rid = rec['id']
          if rid is None:
            continue
          current[tuple(rid) if isinstance(rid,list) else (rid,)] = rec['cur']
      if not current:
        continue
      scores = self.postgres.select_relation_scores([list(ids) for ids in current])
      total_with_score += len(scores)
      rows = []
      for ids,score in scores.items():
        if current.get(ids) == score: # a list left by an earlier version is not equal, so it is replaced
          continue # already up to date
        rows.append({'id': ids[0] if len(ids) == 1 else list(ids), 'val': score})
      print(f'{reltype}: {len(scores)} of {len(current)} relations have a score in Postgres, {len(scores)-len(rows)} are up to date, {len(rows)} to update',flush=True)
      del current, scores
      if not rows:
        continue
      cypher = f'''UNWIND $rows AS row
                  MATCH ()-[r:{reltype}]->()
                  WHERE r.RelationID = row.id
                  SET r.`{prop}` = row.val
                  RETURN count(r) AS updated'''
      type_updated = 0
      with ThreadPoolExecutor(max_workers=CITATION_COUNT_WORKERS, thread_name_prefix='BibCredWrite') as ex:
        futures = [ex.submit(self.write, cypher, {'rows': rows[b:b+ENRICHMENT_WRITE_CHUNK], 'request_name': f'{reltype}_{b}_bibcred'})
                   for b in range(0, len(rows), ENRICHMENT_WRITE_CHUNK)]
        for fut in as_completed(futures):
          records, _ = fut.result()
          type_updated += records[0]['updated'] if records else 0
          print(f'{reltype}: {prop} written to {type_updated} of {len(rows)} relations',flush=True)
      total_updated += type_updated
    print(f'Finished: {total_with_score} relations have a score in Postgres, {prop} written to {total_updated} relations')

  def _update_relprops(self, reltype:str, relids:list)->int:
    '''
    Copies the relation properties of POSTGRES2NEO4J_RELPROPS (except the RelationID) from the Postgres references of
    the relations of type reltype to the Neo4j relations (matched by RelationID = reference.id). All of them are string properties:
      1) no such property on the relation  -> it is set to the single string value;
      2) the property is a single value    -> it becomes a list [old value, new value];
      3) the property is a list            -> the new value is appended to the list.
    A value that the relation already has is never added again, so running this repeatedly changes nothing.
    List values are kept sorted and without duplicates (the same set of values is always the same list), also when the list
    already existed in Neo4j and nothing new is added to it.
    returns the number of relations whose properties were changed
    '''
    col2prop = {c.lower():p for c,p in POSTGRES2NEO4J_RELPROPS.items() if p != RELATIONID}
    columns = self.postgres.existing_reference_columns(list(col2prop))
    missing = [c for c in col2prop if c not in columns]
    if missing:
      print(f'Skipped properties without a column in the Postgres reference table: {missing}',flush=True)
    if not columns:
      return 0

    uniq_ids = []
    seen = set()
    for relid in relids:
      ids = tuple(relid) if isinstance(relid,list) else (relid,)
      if ids and ids not in seen:
        seen.add(ids)
        uniq_ids.append(list(ids))
    pg_props = self.postgres.select_relprops(uniq_ids, columns)
    if not pg_props:
      print(f'No {reltype} relations have property values in Postgres references')
      return 0

    # Skip the relations that are already up to date: one scan of the current values (cheap, like the sentence count read)
    # replaces a write query that MATCHes every relation by RelationID just to find that nothing changes.
    # A relation needs the update if Postgres has a value it does not hold yet, or if one of its list values has duplicates.
    prop_names = [col2prop[c] for c in columns]
    scan = f'MATCH ()-[r:{reltype}]->() RETURN r.RelationID AS id, ' + ', '.join(f'r.`{p}` AS `{p}`' for p in prop_names)
    with self.session() as s:
      current = {}
      for rec in s.run(scan):
        rid = rec['id']
        if rid is None:
          continue
        current[tuple(rid) if isinstance(rid,list) else (rid,)] = rec

    def is_up_to_date(ids:tuple, props:dict)->bool:
      rec = current.get(ids)
      if rec is None:
        return False # let the write query decide (e.g. the RelationID is stored in another form)
      for c,values in props.items():
        old = rec[col2prop[c]]
        old = [] if old is None else (old if isinstance(old,list) else [old])
        if any(v not in old for v in values) or len(set(old)) != len(old):
          return False
      return True

    rows = []
    for ids, props in pg_props.items():
      if is_up_to_date(tuple(ids), props):
        continue
      rows.append({'id': ids[0] if len(ids) == 1 else list(ids),
                   'vals': {col2prop[c]:values for c,values in props.items()}})
    print(f'{reltype}: {len(pg_props)-len(rows)} of {len(pg_props)} relations with Postgres property values are up to date, {len(rows)} to update',flush=True)
    if not rows:
      return 0
    del current

    # one WITH/SET pair per property: old value -> list, new values not yet present, single string if only one value results
    parts = []
    for prop in (col2prop[c] for c in columns):
      q = f'`{prop}`'
      parts.append(f'''WITH r, row, before, CASE WHEN r.{q} IS NULL THEN []
                                       WHEN valueType(r.{q}) STARTS WITH 'LIST' THEN r.{q}
                                       ELSE [r.{q}] END AS old
                       WITH r, row, before, old, [v IN coalesce(row.vals.{q}, []) WHERE NOT v IN old] AS fresh
                       SET r.{q} = CASE WHEN size(fresh) = 0 THEN
                                          CASE WHEN r.{q} IS NOT NULL AND valueType(r.{q}) STARTS WITH 'LIST'
                                               THEN coll.sort(coll.distinct(r.{q})) ELSE r.{q} END
                                        WHEN size(old) + size(fresh) = 1 THEN fresh[0]
                                        ELSE coll.sort(coll.distinct(old + fresh)) END''')
    body = f'''MATCH ()-[r:{reltype}]->()
                        WHERE r.RelationID = row.id
                        WITH r, row, properties(r) AS before
                        {chr(10).join(parts)}
                        WITH r, before, properties(r) AS after
                        RETURN CASE WHEN before <> after THEN 1 ELSE 0 END AS changed'''
    # the rows go to Neo4j in a few big queries; the server splits each into concurrent transactions of ENRICHMENT_WRITE_CHUNK rows
    # (CALL {} IN CONCURRENT TRANSACTIONS, Neo4j 5.21+; CALL (row) {} form from 5.23). Rows have distinct RelationIDs, so transactions do not collide.
    tail = f'IN {CITATION_COUNT_WORKERS} CONCURRENT TRANSACTIONS OF {ENRICHMENT_WRITE_CHUNK} ROWS'
    forms = [f'UNWIND $rows AS row CALL (row) {{ {body} }} {tail} RETURN sum(changed) AS updated',
             f'UNWIND $rows AS row CALL {{ WITH row {body} }} {tail} RETURN sum(changed) AS updated']
    form = getattr(self, '_concurrent_write_form', 0)
    fallback_cypher = f'''UNWIND $rows AS row {body.replace('RETURN CASE WHEN before <> after THEN 1 ELSE 0 END AS changed',
                                                          'RETURN count(CASE WHEN before <> after THEN 1 END) AS updated')}'''
    updated = 0
    for start in range(0, len(rows), RELPROPS_QUERY_ROWS):
      chunk = rows[start:start+RELPROPS_QUERY_ROWS]
      done = False
      while form < len(forms) and not done:
        try:
          records, _ = self.run_cypher(forms[form], {'rows': chunk, 'request_name': f'{reltype}_{start}_relprops_concurrent'}) # auto-commit: IN TRANSACTIONS cannot run in an explicit transaction
          updated += records[0]['updated'] if records else 0
          self._concurrent_write_form = form
          done = True
        except ClientError as e:
          if 'SyntaxError' not in str(getattr(e, 'code', '')):
            raise
          form += 1
      if not done:
        if getattr(self, '_concurrent_write_form', 0) < len(forms):
          print('\033[93mThis Neo4j server does not support CALL IN CONCURRENT TRANSACTIONS (needs 5.21+): writing in batches by threads\033[0m', flush=True)
        self._concurrent_write_form = len(forms)
        with ThreadPoolExecutor(max_workers=CITATION_COUNT_WORKERS, thread_name_prefix='RelPropWrite') as ex:
          futures = [ex.submit(self.write, fallback_cypher, {'rows': chunk[b:b+ENRICHMENT_WRITE_CHUNK], 'request_name': f'{reltype}_{start+b}_relprops_update'})
                     for b in range(0, len(chunk), ENRICHMENT_WRITE_CHUNK)]
          for fut in as_completed(futures):
            records, _ = fut.result()
            updated += records[0]['updated'] if records else 0
      print(f'{reltype}: properties of {updated} relations updated so far out of {len(rows)} with property values in Postgres',flush=True)
    return updated


  def node_citation_count(self,node_ids:list[int], rel_type:str, skip_existing:bool=False)->int:
    '''
    input:
      node_ids: NodeIDs of the seed nodes to update. If empty, all nodes that have at least one relation of rel_type are used
      skip_existing: if True, nodes that already have the Postgres attribute "Citation density (rel_type)" are left out
      rel_type: relation type (Neo4j relationship type)
    For every node counts distinct references (Postgres) of all its rel_type relations and writes the number
    to the node attribute "Citation density (rel_type)" in Postgres.
    output:
      number of nodes updated
    '''
    start = time.time()
    wanted = {int(i) for i in node_ids} if node_ids else None # NodeID is stored as text in some nodes: compare as integers
    if skip_existing and wanted:
      # nodes that already have "Citation density (rel_type)" (for example from an interrupted run) are not counted again
      existing = self.postgres.nodes_with_citation_density(wanted, rel_type)
      wanted -= existing
      print(f'{rel_type}: {len(existing):,} nodes already have "Citation density ({rel_type})" and are skipped; {len(wanted):,} nodes left to count', flush=True)
      if not wanted:
        print(f'\033[92m{rel_type}: nothing to count\033[0m', flush=True)
        return 0
    total_nodes = len(wanted) if wanted else 0 # for the progress / time-left message
    write_lock = Lock() # writes go through the single self.postgres.db connection: one writer at a time
    written = [0]
    samples = [(start, 0)] # (time, nodes written) after every written batch: used for the recent nodes/min

    abort = Event() # set at the first disk-full error: no further batches are started

    def progress_text() -> str:
      '''
      "Regulation: 3,941 of 132,898 nodes done (3.0%), estimated time left ~ 10 h 25 min". Shown in the progress box of the app, which
      displays the last log line, so it is added to the lines printed while Postgres is working. The time left is the time used so far
      divided by the share of the nodes done: batches are mixed over all nodes, so the speed so far is a fair guide to the rest.
      '''
      done = written[0]
      if not total_nodes:
        return ''
      if done <= 0:
        return f'{rel_type}: 0 of {total_nodes:,} nodes done, estimated time left: calculating...'
      elapsed = time.time() - start
      left = elapsed * (total_nodes - done) / done if done < total_nodes else 0
      hours, rest = divmod(int(left), 3600)
      text = (f'{hours} h {rest // 60} min' if hours else (f'{rest // 60} min' if rest >= 60 else f'{rest} s'))
      # speed: overall, and over the last 10 minutes (samples are added after every written batch) to see the effect of changes in workers
      now = time.time()
      overall = 60.0 * done / elapsed if elapsed > 0 else 0.0
      older = [s for s in samples if now - s[0] >= 600]
      t0, d0 = older[-1] if older else samples[0] # newest sample at least 10 min old, else the start
      if now - t0 > 60 and len(samples) > 1:
        speed = f', {overall:,.0f} nodes/min overall, {60.0 * (done - d0) / (now - t0):,.0f} nodes/min over the last {(now - t0) / 60:.0f} min'
      else:
        speed = f', {overall:,.0f} nodes/min'
      return f'{rel_type}: {done:,} of {total_nodes:,} nodes done ({100.0 * done / total_nodes:.1f}%){speed}, estimated time left ~ {text}'

    def refcounts2db(node2relids:list[tuple[int,list[int]]],batch_size:int):
      if abort.is_set():
        return 0
      try:
        return _refcounts2db(node2relids,batch_size=batch_size)
      except Exception as e: # otherwise the error stays hidden in the future until every pass is finished
        import traceback
        print(f'\033[91m{rel_type}: citation count of a batch of {len(node2relids)} nodes FAILED: {type(e).__name__}: {e}\033[0m\n{traceback.format_exc()}', flush=True)
        if type(e).__name__ in ('DiskFull','OutOfMemory') or getattr(e,'pgcode',None) in ('53100','53200'):
          abort.set()
          print(f'\033[91m{rel_type}: Postgres is out of disk space or memory - stopping the citation count. Free space on the Postgres server and run it again.\033[0m', flush=True)
        raise

    def _refcounts2db(node2relids:list[tuple[int,list[int]]],batch_size:int):
      postgres_start = time.time()
      nrels = sum(len(r) for _,r in node2relids)
      eta = progress_text()
      print(f'Counting citations for {len(node2relids)} nodes ({nrels} RelationIDs) in Postgres...' + (f' [{eta}]' if eta else ''), flush=True)
      ref_densities = dict()
      total_citations = 0
      for nodeID, refcount, relcount in self.postgres.refcount4relids(node2relids, chunk_size=batch_size):
        ref_densities[nodeID] = f'{refcount}/{relcount}'
        total_citations += refcount
      print(f'Counted {total_citations} citations for {len(ref_densities)} nodes ({nrels} RelationIDs) in {execution_time(postgres_start)}', flush=True)
      if ref_densities:
        print(f'Writing citation density for {len(ref_densities)} nodes to Postgres', flush=True)
        with write_lock:
          write_start = time.time()
          self.postgres.write_refcounts(ref_densities, reltype=rel_type)
          written[0] += len(ref_densities)
          samples.append((time.time(), written[0]))
          del samples[:-200]
          print(f'Finished writing citation densities for {len(ref_densities)} nodes to Postgres in {execution_time(write_start)} (counting and writing: {execution_time(postgres_start)})', flush=True)
          eta = progress_text()
          print(f'{rel_type}: citation count of {written[0]} nodes updated so far in {execution_time(start)}' + (f' - {eta}' if eta else ''),flush=True) # shown while Neo4j is still running
      return len(ref_densities)

    print(f'Starting citation count update for relation type: {rel_type}', flush=True)
    # RelationIDs of all nodes are collected by scanning the relationships of rel_type, NOT by looking up every node by NodeID:
    # "MATCH (s {NodeID: x})" without a label cannot use an index and scans all nodes for every seed (about 1 s per seed in a
    # database of 4 million nodes). Scanning the relationships of one type takes seconds. Types with many relationships are split into
    # several passes by abs(NodeID) % passes, so that no single pass has to hold all RelationIDs in memory
    ident = Cypher.ident(rel_type)
    records,_ = self.run_cypher(f'MATCH ()-[r:{ident}]->() RETURN count(r) AS c', {'request_name': f'{rel_type}_relcount'})
    rel_total = records[0]['c'] if records else 0
    passes = max(1, -(-rel_total // MAX_RELS_PER_PASS))
    print(f'{rel_type}: {rel_total} relations, collecting RelationIDs of nodes in {passes} pass(es)', flush=True)
    pass_cypher = (f'MATCH (s)-[r:{ident}]-() WHERE s.NodeID IS NOT NULL AND coalesce(abs(toInteger(s.NodeID)) % $passes, 0) = $pass '
                   'RETURN s.NodeID AS nodeID, collect(DISTINCT r.RelationID) AS relation_ids')
    refcount_futures = []
    # Postgres works on finished batches while the next pass is still being read from Neo4j
    postgres_batch_size = min(MAX_IDS_PER_CITATION_BATCH // CITATION_COUNT_WORKERS, 10000)
    with ThreadPoolExecutor(max_workers=CITATION_COUNT_WORKERS, thread_name_prefix='NodeCitationCountPostgres') as ex2:
      node2relids = []
      batch_cost = 0 # RelationIDs + NodeIDs of the current batch
      for pass_no in range(passes):
        if abort.is_set():
          break
        records,_ = self.run_cypher(pass_cypher, {'passes': passes, 'pass': pass_no, 'request_name': f'{rel_type}_relids_pass_{pass_no+1}_of_{passes}'})
        for record in records:
          nodeID = int(record['nodeID'])
          if wanted is not None and nodeID not in wanted:
            continue
          relation_ids = []
          for rid in record['relation_ids']: # RelationID is a list in merged relations
            relation_ids += rid if isinstance(rid,list) else [rid]
          # merged relations hold their RelationIDs as a list of TEXT: convert to int, so that '123' and 123 are one id and Postgres gets bigint
          relation_ids = list({int(i) for i in relation_ids if i is not None and str(i).lstrip('-').isdigit()})
          cost = len(relation_ids) + 1 # +1 accounts for the nodeID itself
          # a batch is closed before it would exceed the budget; a node with more RelationIDs than the budget gets a batch of its own
          if node2relids and batch_cost + cost > MAX_IDS_PER_CITATION_BATCH: #keeps temp disk space memory down
            refcount_futures.append(ex2.submit(refcounts2db, node2relids, postgres_batch_size))
            node2relids = []
            batch_cost = 0
          node2relids.append((nodeID, relation_ids))
          batch_cost += cost
   # chunk_size should be <= MAX_IDS_PER_CITATION_BATCH/2
          if len(node2relids) >= postgres_batch_size:#limit for number of NodeID batch size
            refcount_futures.append(ex2.submit(refcounts2db, node2relids, postgres_batch_size))
            node2relids = []
            batch_cost = 0
        records = None
      if node2relids and not abort.is_set(): #leftovers
        refcount_futures.append(ex2.submit(refcounts2db, node2relids, postgres_batch_size))

      first_error = None
      for f in as_completed(refcount_futures):
        try:
          f.result()
        except Exception as e:
          first_error = first_error or e
      if first_error is not None:
        raise first_error # the runner stops here: the remaining relation types would fail the same way

    print(f"\033[92m{rel_type} citation count updated for: {written[0]} nodes in {execution_time(start)}\033[0m", flush=True)
    return written[0]


  def write_relation_property(self, ident:str, prop:str, rows:list[dict], request_name:str):
    '''
    input:
      ident: relationship type, quoted for Cypher (Cypher.ident())
      prop: name of the relationship property to set
      rows: [{'eid': elementId of the relationship, 'v': value}, ...]
    Sets prop on the relationships. The rows go to Neo4j in ONE query that the server splits into concurrent transactions of
    ENRICHMENT_WRITE_CHUNK rows (CALL {} IN CONCURRENT TRANSACTIONS, Neo4j 5.21+; written as CALL (row) {} from 5.23, where the other form
    is deprecated). Older servers get the rows in explicit transactions sent by several threads. The form that works is remembered.
    '''
    if not rows:
      return
    set_cypher = f'MATCH ()-[r:{ident}]->() WHERE elementId(r) = row.eid SET r.`{prop}` = row.v'
    tail = f'IN {CITATION_COUNT_WORKERS} CONCURRENT TRANSACTIONS OF {ENRICHMENT_WRITE_CHUNK} ROWS'
    forms = [f'UNWIND $rows AS row CALL (row) {{ {set_cypher} }} {tail}', # 5.23+ (variable scope clause)
             f'UNWIND $rows AS row CALL {{ WITH row {set_cypher} }} {tail}'] # 5.21 and 5.22
    form = getattr(self, '_concurrent_write_form', 0)
    while form < len(forms):
      try:
        self.run_cypher(forms[form], {'rows': rows, 'request_name': request_name + '_concurrent'}) # auto-commit: CALL IN TRANSACTIONS cannot run inside an explicit transaction
        self._concurrent_write_form = form
        return
      except ClientError as e:
        if 'SyntaxError' not in str(getattr(e, 'code', '')):
          raise
        form += 1
    if getattr(self, '_concurrent_write_form', 0) < len(forms):
      print('\033[93mThis Neo4j server does not support CALL IN CONCURRENT TRANSACTIONS (needs 5.21+): writing in batches\033[0m', flush=True)
    self._concurrent_write_form = len(forms)
    batched_cypher = f'UNWIND $rows AS row {set_cypher}'
    with ThreadPoolExecutor(max_workers=CITATION_COUNT_WORKERS, thread_name_prefix='RelPropWrite') as ex:
      futures = [ex.submit(self.write, batched_cypher, {'rows': rows[b:b+ENRICHMENT_WRITE_CHUNK], 'request_name': request_name})
                 for b in range(0, len(rows), ENRICHMENT_WRITE_CHUNK)]
      for fut in as_completed(futures):
        fut.result()


  def relation_confidence(self, rel_type:str)->tuple[int,int]:
    '''
    input:
      rel_type: relation type (Neo4j relationship type)
    Reads CITATION_ENRICHMENT_PROP of all relations of rel_type that have it (see relation_citation_enrichment()), builds the
    distribution of the values and writes to every one of these relations the property CONFIDENCE_PROP =
    100 * empirical p-value of its score in the distribution, rounded to 2 digits. CONFIDENCE_TAIL tells which tail is meant.
    output:
      (relations updated, relations of the type without CITATION_ENRICHMENT_PROP: they get no confidence)
    '''
    from array import array
    from bisect import bisect_left
    start = time.time()
    ident = Cypher.ident(rel_type)
    prop = f'`{CITATION_ENRICHMENT_PROP}`'
    records,_ = self.run_cypher(f'MATCH ()-[r:{ident}]->() RETURN count(r) AS c, count(r.{prop}) AS scored', {'request_name': f'{rel_type}_conf_count'})
    total = records[0]['c'] if records else 0
    scored_total = records[0]['scored'] if records else 0
    print(f'{rel_type}: {scored_total} of {total} relations have {CITATION_ENRICHMENT_PROP}', flush=True)
    if not scored_total:
      print(f'\033[93m{rel_type}: no relation has {CITATION_ENRICHMENT_PROP} - run Database -> Relation Citation enrichment for {rel_type} first\033[0m', flush=True)
      return 0, total
    passes = max(1, -(-scored_total // MAX_RELS_PER_PASS))
    # the relations are split into passes by abs(NodeID of the source) % passes, like in relation_citation_enrichment()
    pass_cypher = (f'MATCH (a)-[r:{ident}]->() WHERE r.{prop} IS NOT NULL AND coalesce(abs(toInteger(a.NodeID)) % $passes, 0) = $pass '
                   f'RETURN elementId(r) AS eid, toFloat(r.{prop}) AS v')
    eids = []
    values = array('d')
    for pass_no in range(passes):
      records,_ = self.run_cypher(pass_cypher, {'passes': passes, 'pass': pass_no, 'request_name': f'{rel_type}_conf_pass_{pass_no+1}_of_{passes}'})
      for record in records:
        if record['v'] is None:
          continue
        eids.append(record['eid'])
        values.append(record['v'])
      records = None
    n = len(values)
    if not n:
      return 0, total
    distribution = sorted(values)
    print(f'{rel_type}: distribution of {n:,} {CITATION_ENRICHMENT_PROP} values: min {distribution[0]}, median {distribution[n // 2]}, max {distribution[-1]}', flush=True)

    def confidence(v:float)->float:
      if CONFIDENCE_TAIL == 'upper':
        p = (n - bisect_left(distribution, v)) / n # share of relations with a score >= v
      else:
        p = bisect_left(distribution, v) / n # share of relations with a score < v: relations tied at the bottom (many have 0) get 0, not the share of the ties
      return round(100.0 * p, 2)

    written = 0
    for begin in range(0, n, CONFIDENCE_QUERY_ROWS):
      rows = [{'eid': eids[i], 'v': confidence(values[i])} for i in range(begin, min(begin + CONFIDENCE_QUERY_ROWS, n))]
      self.write_relation_property(ident, CONFIDENCE_PROP, rows, f'{rel_type}_conf_write')
      written += len(rows)
      print(f'{rel_type}: {CONFIDENCE_PROP} written for {written:,} of {n:,} relations ({100.0 * written / n:.1f}%) in {execution_time(start)}', flush=True)
    print(f"\033[92m{rel_type} {CONFIDENCE_PROP} written for {written} of {total} relations in {execution_time(start)}\033[0m", flush=True)
    return written, total - n


  def relation_citation_enrichment(self, rel_type:str, skip_existing:bool=False)->tuple[int,int,int]:
    '''
    input:
      rel_type: relation type (Neo4j relationship type)
      skip_existing: if True, relations that already have the property CITATION_ENRICHMENT_PROP are not scored again (an interrupted run continues)
    For every relation of rel_type writes the Neo4j relationship property CITATION_ENRICHMENT_PROP =
      2 * RelationReferenceCount / (Node1CitationDensity + Node2CitationDensity), rounded to 4 digits, where
      RelationReferenceCount = number of distinct unique_ref in the Postgres reference table for the relation's RelationID(s)
      NodeCitationDensity = refcount/relcount from the Postgres node attribute "Citation density (rel_type)"
        (written by node_citation_count(): run it first)
    A relation is skipped (property not written) if one of its nodes has no density yet, if the sum of the two densities is zero, or if it has no
    Medscan reference: only relations with source 'Medscan' are scored.
    output:
      (relations updated, relations skipped for a missing node density, relations skipped for zero density sum)
    '''
    start = time.time()
    ident = Cypher.ident(rel_type)
    todo = f' AND r.`{CITATION_ENRICHMENT_PROP}` IS NULL' if skip_existing else ''
    # only relations with source Medscan are scored
    records,_ = self.run_cypher(f'MATCH ()-[r:{ident}]->() WHERE {MEDSCAN_SOURCE_CYPHER} RETURN count(r) AS c', {'request_name': f'{rel_type}_relcount'})
    all_total = records[0]['c'] if records else 0
    rel_total = all_total
    if skip_existing:
      records,_ = self.run_cypher(f'MATCH ()-[r:{ident}]->() WHERE {MEDSCAN_SOURCE_CYPHER}{todo} RETURN count(r) AS c', {'request_name': f'{rel_type}_relcount_without_score'})
      rel_total = records[0]['c'] if records else 0
      print(f'{rel_type}: {all_total - rel_total} of {all_total} relations already have {CITATION_ENRICHMENT_PROP} and are skipped (relations with Medscan in Source only)', flush=True)
      if not rel_total:
        print(f'\033[92m{rel_type}: nothing to score\033[0m', flush=True)
        return 0, 0, 0
    passes = max(1, -(-rel_total // MAX_RELS_PER_PASS))
    print(f'{rel_type}: {rel_total} relations to score in {passes} pass(es)', flush=True)
    # the relations are split into passes by abs(NodeID of the source) % passes, like in node_citation_count()
    pass_cypher = (f'MATCH (a)-[r:{ident}]->(b) WHERE {MEDSCAN_SOURCE_CYPHER} AND a.NodeID IS NOT NULL AND b.NodeID IS NOT NULL AND r.RelationID IS NOT NULL '
                   + (f'AND r.`{CITATION_ENRICHMENT_PROP}` IS NULL ' if skip_existing else '') +
                   'AND coalesce(abs(toInteger(a.NodeID)) % $passes, 0) = $pass '
                   'RETURN elementId(r) AS eid, r.RelationID AS rid, a.NodeID AS a, b.NodeID AS b')
    abort = Event()
    stats = {'updated': 0, 'no_density': 0, 'zero_sum': 0, 'no_medscan': 0, 'cleared': 0, 'done': 0}
    stats_lock = Lock()

    def progress_text() -> str:
      done = stats['done']
      elapsed = time.time() - start
      if not rel_total or done <= 0 or elapsed <= 0:
        return f'{rel_type}: {done:,} of {rel_total:,} relations done, estimated time left: calculating...'
      left = int(elapsed * max(rel_total - done, 0) / done)
      hours, rest = divmod(left, 3600)
      text = f'{hours} h {rest // 60} min' if hours else (f'{rest // 60} min' if rest >= 60 else f'{rest} s')
      return (f'{rel_type}: {done:,} of {rel_total:,} relations done ({100.0 * done / rel_total:.1f}%), '
              f'{60.0 * done / elapsed:,.0f} relations/min, estimated time left ~ {text}')

    def score_batch(batch:list[dict])->list[dict]:
      '''
      input:
        batch: list of relations with keys {'eid': elementId of the relation, 'rid': RelationID, 'a': NodeID of source, 'b': NodeID of target}
      output:
        [{'eid': ..., 'v': score}, ...] of the relations that got a score. A relation without a Medscan reference is not scored: with refresh (not skip_existing)
        it comes back with 'v': None, which removes a score (and confidence) an earlier run may have written for it
      Scores one batch of relations in Postgres (runs in a worker thread). The scores are written to Neo4j by the caller, in large concurrent transactions
      '''
      if abort.is_set():
        return []
      batch_start = time.time()
      try:
        node_ids = {n for row in batch for n in (row['a'], row['b'])}
        density = self.postgres.citation_densities(node_ids, rel_type) # {nodeID: refcount/relcount}
        relids = [(pos, row['ids']) for pos, row in enumerate(batch)] # the position in the batch identifies the relation
        relrefs = {pos: refcount for pos, refcount, _ in self.postgres.refcount4relids(relids, chunk_size=len(relids))}
      except Exception as e:
        if type(e).__name__ in ('DiskFull','OutOfMemory') or getattr(e,'pgcode',None) in ('53100','53200'):
          abort.set()
        raise
      scored = []
      no_density = zero_sum = no_medscan = 0
      for pos, row in enumerate(batch):
        d1, d2 = density.get(row['a']), density.get(row['b'])
        if d1 is None or d2 is None:
          no_density += 1
        elif d1 + d2 <= 0:
          zero_sum += 1
        elif not relrefs.get(pos, 0): # no Medscan reference (refcount4relids counts source='Medscan' only): the relation is not scored
          no_medscan += 1
          if not skip_existing:
            scored.append({'eid': row['eid'], 'v': None})
        else:
          scored.append({'eid': row['eid'], 'v': round(2.0 * relrefs.get(pos, 0) / (d1 + d2), 4)})
      with stats_lock:
        stats['no_density'] += no_density
        stats['zero_sum'] += zero_sum
        stats['no_medscan'] += no_medscan
        stats['done'] += len(batch)
      print(f'Scored {sum(1 for x in scored if x["v"] is not None)} of {len(batch)} relations in {execution_time(batch_start)} [{progress_text()}]', flush=True)
      return scored

    def flush(buffer:list[dict]):
      '''writes the scores collected so far to Neo4j (one query, concurrent transactions on the server)'''
      if not buffer:
        return
      self.write_relation_property(ident, CITATION_ENRICHMENT_PROP, buffer, f'{rel_type}_enrichment_write')
      cleared = [x for x in buffer if x['v'] is None]
      if cleared: # relations without a Medscan reference: drop the confidence that was derived from an old score too
        self.write_relation_property(ident, CONFIDENCE_PROP, cleared, f'{rel_type}_conf_clear')
      stats['cleared'] += len(cleared)
      stats['updated'] += len(buffer) - len(cleared)
      print(f'{rel_type}: {stats["updated"]:,} relations updated so far in {execution_time(start)} - {progress_text()}', flush=True)

    first_error = None
    with ThreadPoolExecutor(max_workers=CITATION_COUNT_WORKERS, thread_name_prefix='RelCitationEnrichment') as ex:
      for pass_no in range(passes):
        if abort.is_set():
          break
        records,_ = self.run_cypher(pass_cypher, {'passes': passes, 'pass': pass_no, 'request_name': f'{rel_type}_enrichment_pass_{pass_no+1}_of_{passes}'})
        batch = []
        futures = []
        for record in records:
          ids = []
          for rid in (record['rid'] if isinstance(record['rid'],list) else [record['rid']]): # RelationID is a list in merged relations
            ids += rid if isinstance(rid,list) else [rid]
          
          try: #constructing the batch entry for this relation for score_batch(batch)
            batch.append({'eid': record['eid'], 'ids': list({int(i) for i in ids}), 'a': int(record['a']), 'b': int(record['b'])})
          except (TypeError, ValueError):
            print(f'{rel_type}: failed to construct batch entry for relation with element ID {record["eid"]}', flush=True)
            continue # RelationID or NodeID is not a number
          if len(batch) >= ENRICHMENT_BATCH_RELATIONS:
            futures.append(ex.submit(score_batch, batch))
            batch = []
        if batch:
          futures.append(ex.submit(score_batch, batch))
        records = None
        buffer = []
        for f in as_completed(futures): # Neo4j is written by this thread, while the workers go on scoring the other batches in Postgres
          try:
            buffer += f.result()
          except Exception as e:
            first_error = first_error or e
            print(f'\033[91m{rel_type}: a batch of relations FAILED: {type(e).__name__}: {e}\033[0m', flush=True)
            continue
          if len(buffer) >= CONFIDENCE_QUERY_ROWS:
            flush(buffer)
            buffer = []
        flush(buffer)
    if first_error is not None:
      raise first_error
    print(f"\033[92m{rel_type} {CITATION_ENRICHMENT_PROP} written for {stats['updated']} of {rel_total} relations in {execution_time(start)}\033[0m", flush=True)
    if stats['no_density']:
      print(f"\033[93m{rel_type}: {stats['no_density']} relations skipped: a node has no 'Citation density ({rel_type})' - run Database -> Node citation count for {rel_type} first\033[0m", flush=True)
    if stats['zero_sum']:
      print(f"{rel_type}: {stats['zero_sum']} relations skipped: both nodes have citation density 0", flush=True)
    if stats['no_medscan']:
      print(f"{rel_type}: {stats['no_medscan']} relations skipped: no Medscan reference (only relations with source Medscan are scored)" + (f"; {stats['cleared']} old scores removed" if stats['cleared'] else ''), flush=True)
    return stats['updated'], stats['no_density'], stats['zero_sum']
