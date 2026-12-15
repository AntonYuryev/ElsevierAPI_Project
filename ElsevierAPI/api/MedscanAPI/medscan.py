from concurrent.futures import ThreadPoolExecutor
import subprocess,os, re, tempfile
from textblob.blob import TextBlob
from collections import defaultdict
from ..ResnetAPI.NetworkxObjects import PSObject
from ..ResnetAPI.references import Reference, SENTENCE


#MEDSCANDIR = 'D:\\MEDSCAN\\DevStandard10.bin\\Standard.bin\\'
#DEFAULT_USERDIR = os.path.join(MEDSCANDIR, 'user_dict')

PROTEIN = 0
SMALLMOL = 1000000
CELLOBJ = 2000000
COMPLEX = 3000000
CELLPROCESS = 4000000
VIRUS = 5000000
TISSUE = 6000000
ORGANISM = 7000000
ORGAN = 8000000
DISEASE = 9000000
CELLTYPE = 10000000
CELLLINENAME = 11000000
TREATMENT = 13000000
CLINPARAM = 15000000
MEDPROCEDURE = 16000000
GENETICVARIANT = 17000000
PATHOGEN = 18000000
FUNCTIONALCLASS = 12000000
UNCLASSIFIED = 31000000
DOMAIN = 45000000

MEDSCAN_ID = 'MedScan ID'

class MedScan:
# uses local MedScan installation to markup text and extract relations
  license = str()
  organism = 'Mammal'
  sentence_maxlen = 3500
  def __init__(self,license,medscan_dir:str,org_name = 'Mammal',cartridge='Standard'):
    self.medscan_dir = os.path.join(medscan_dir, cartridge+ '.bin')
    path2userdict = os.path.join(medscan_dir, 'user_dict')
    self.user_dir = path2userdict if os.path.exists(path2userdict) else ''
    self.organism = org_name
    self.license = license
    self.objnames = self.load_objnames() # {msid:(name,urn)}
    self.tokalias2msid = dict()

  def __cmd1(self):
    locscan = os.path.join(self.medscan_dir, 'locscan')
    if self.user_dir:
      return [locscan, "-t"+self.license, "-W", self.user_dir, "-Q"+self.organism]
    return [locscan, "-t"+self.license, "-Q"+self.organism]
  
  @staticmethod
  def __run(cmd:list)->str:
    completed_process = subprocess.run(cmd, capture_output=True)
    if completed_process.returncode != 0:
      raise RuntimeError(f"Command failed with return code {completed_process.returncode}\nMedscan error:{completed_process.stderr.decode('utf-8')}")
    return completed_process.stdout.decode('utf-8').strip()


  def markup_sentence(self,text:str)->str:
      sections = []
      for i in range (0, len(text), self.sentence_maxlen):
        sections.append(text[i:i+self.sentence_maxlen].strip())

      if len(sections) > 1:
        print(f'Input is too long and was split into {len(sections)} chunks for MedScan processing:\n{text}')

      markup = str()
      cmd1 = self.__cmd1()
      for s in sections:
        cmd = cmd1 + ["sentence:"+s]
        complete_markup = self.__run(cmd)
        sentence_start = complete_markup.find('msrc\t', 20)
        sentence_start = 0 if sentence_start < 0 else sentence_start + 5
        concept_scan_markup_pos = complete_markup.find('\r\n<\t#', len(s)+25)
        if concept_scan_markup_pos < 0:
            concept_scan_markup_pos = len(complete_markup)
        markup += complete_markup[sentence_start:concept_scan_markup_pos]+ ' '
      return markup.strip()


  def markup_text(self,text:str)->str:
    with tempfile.TemporaryDirectory() as temp_dir:
      temp_path = os.path.join(temp_dir, 'text.txt')
      with open(temp_path, 'w', encoding='utf-8', newline='') as temp_file:
        temp_file.write(text)
      cmd = self.__cmd1() + ["digtext:"+temp_path]
      complete_markup = self.__run(cmd)

    sentence_start = complete_markup.find('msrc\t', 20)
    sentence_start = 0 if sentence_start < 0 else sentence_start + 5
    concept_scan_markup_pos = complete_markup.find('\r\n<\t#', len(text)+25)
    if concept_scan_markup_pos < 0:
        concept_scan_markup_pos = len(complete_markup)
    return complete_markup[sentence_start:concept_scan_markup_pos].strip()


  def load_objnames(self)->dict[str,tuple[str,str]]:
    """
    output:
      {msid:(name,urn)}
    """
    def process_row(line:str):
        dic_row = line.split('\t')
        msid = dic_row[0]
        name = dic_row[1]
        urn = dic_row[2].strip()
        return msid, name, urn
    
    msid2name_urn = dict()
    with open(os.path.join(self.medscan_dir, 'xfdata', f'{self.organism}.ObjectNames.tab'), 'r', encoding='utf-8') as f:
      line = f.readline()
      while line:
        msid, name, urn = process_row(line)
        msid2name_urn[msid] = (name,urn)
        line = f.readline()

    
    user_names_path = os.path.join(self.user_dir, f'{self.organism}.UserNames.tab')
    if os.path.exists(user_names_path):
      with open(user_names_path, 'r', encoding='utf-8') as f:
        line = f.readline()
        while line:
          msid, name, urn = process_row(line)
          msid2name_urn[msid] = (name,urn)
          line = f.readline()

    return msid2name_urn

  @staticmethod
  def read_xwords(xword_path:str)->list[str]:
    xwords = []
    if os.path.exists(xword_path):
      with open(xword_path, 'r', encoding='utf-8') as f:
        for l in f.readlines():
          l = l.strip()
          tab_pos = l.find('\t')
          if tab_pos >= 0:
            l = l[:tab_pos]
          xwords.append(l)
    return xwords
  

  @staticmethod
  def tokenize_alias(alias:str, xwords:list[str]=[], match='')->str:
    if match == 'Literal':
      return alias
    if match == 'Exact':
      return alias.lower()

    assert(xwords), "xwords list cannot be empty"
    punctuation = []
    _xwords_ = []
    [(_xwords_,punctuation)[len(x) == 1].append(x) for x in xwords]
    punctuation.append(' ')
    tokenized = re.split(f"[{re.escape(''.join(punctuation))}]", alias.lower())
    tokenized = [t for t in tokenized if t not in _xwords_]
    return ' '.join(tokenized)


  def load_dicts(self)->dict[str,tuple[str,str]]:
      """
      output:
        {tokenized_alias:msid}
      """
      def process_row(line:str,xwords:list[str], match:str):
        dic_row = line.split('\t')
        msid = dic_row[0]
        alias = dic_row[1]
        return msid, self.tokenize_alias(alias, xwords=xwords, match=match)

      def load_dic(dic_path:str, xwords_path:str, match:str)->dict[str,str]:
        _alias2msid = dict()
        xwords = self.read_xwords(xwords_path)
        with open(dic_path, 'r', encoding='utf-8') as f:
          line = f.readline()
          while line:
            msid, alias = process_row(line, xwords=xwords, match=match)
            _alias2msid[alias] = msid
            line = f.readline()
        return _alias2msid

      
      dic_path = os.path.join(self.medscan_dir, 'msdata', f'{self.organism}.curNames.tab.e')
      xword_path = os.path.join(self.medscan_dir, 'msdata', 'xwords.tab')
      alias2msid = load_dic(dic_path, xword_path, match='')

      dic_path = os.path.join(self.medscan_dir, 'msdata', f'{self.organism}.cellDictionary.tab.e')
      xword_path = os.path.join(self.medscan_dir, 'msdata', 'xwords_cells.tab')
      a2m = load_dic(dic_path, xword_path, match='')
      alias2msid.update(a2m)

      dic_path = os.path.join(self.medscan_dir, 'msdata', f'{self.organism}.CASDictionary.tab.e')
      xword_path = os.path.join(self.medscan_dir, 'msdata', 'xwords_cas.tab')
      a2m = load_dic(dic_path, xword_path, match='')
      alias2msid.update(a2m)

      dic_path = os.path.join(self.medscan_dir, 'msdata', f'{self.organism}.ExactLiteral.tab.e')
      a2m = load_dic(dic_path, '', match='Literal')
      alias2msid.update(a2m)
      a2m = load_dic(dic_path, '', match='Literal')
      alias2msid.update(a2m)

      return alias2msid


  def find_concepts(self,paragraph:str) -> dict: 
      blob = TextBlob(paragraph)
      sentences = list(blob.sentences)
      to_return = dict()
      for sentence in sentences:
        medscan_markup = self.markup_sentence(str(sentence))
        range2dict = defaultdict(dict) #{id_range:{id:obj_name}}
        markup_pos = medscan_markup.find('ID{')
        while markup_pos >= 0:
          markup_start = markup_pos + 3
          id_end = medscan_markup.find('=',markup_start)
          msids = list(medscan_markup[markup_start:id_end].split(','))
          id_range =  (int(msids[0]) // 1000000) * 1000000
          first_msid = 0 if len(msids) == 1 else 1
          markup_end = medscan_markup.find('}',markup_start+5)
          if markup_end < 0: break #hack for broken markup
          for i in range(first_msid, len(msids)):
              msid = msids[i]
              if msid in self.objnames:
                obj_name = self.objnames[msid][0]
              else:
                obj_name = medscan_markup[id_end+1:markup_end]
                print('"%s" with MedScan ID %s doesn\'t have object name' % (obj_name,msid)) 

              range2dict[id_range][msid] = obj_name

          markup_pos = medscan_markup.find('ID{',markup_end+1)
        to_return[medscan_markup] = dict(range2dict)
      
      return to_return # {medscan_markup:{id_range:{id:obj_name}}}, str


  @staticmethod
  def get_drugs(range2dict:dict):
    '''
    input:
      range2dict: {id_range:{id:obj_name}}
    '''
    drugs = []
    for r in [PROTEIN,SMALLMOL,COMPLEX,FUNCTIONALCLASS]: # protein concepts are included for biologics
        try:
            msid_drugs = list(range2dict[r].keys())
            drugs += [x[1] for x in msid_drugs]
        except KeyError: continue
    return drugs if drugs else ['']


  @staticmethod
  def get_diseases(range2dict:dict):
    '''
    input:
      range2dict: {id_range:{id:obj_name}}
    '''
    try:
        msid_diseases = list(range2dict[DISEASE].keys())
        return [x[1] for x in msid_diseases]
    except KeyError: return ['']


  @staticmethod
  def get_concept_type(id_range:int):
      range2type = {PROTEIN:'Protein', SMALLMOL:'Compound',COMPLEX:'Protein',CELLPROCESS:'Cell process',DISEASE:'Disease',FUNCTIONALCLASS:'Protein',
              MEDPROCEDURE:'Medical procedure', CELLTYPE:'Cell type', CLINPARAM:'Clinical parameter', CELLOBJ:'Cell object', ORGANISM:'Organism',
              TREATMENT:'Treatment', UNCLASSIFIED:'Unclassified', DOMAIN:'Domain', VIRUS:'Virus', CELLLINENAME:'CellLineName', TISSUE:'Tissue', 
              GENETICVARIANT:'GeneticVariant', ORGAN:'Organ',PATHOGEN:'Pathogen'
              }
      try:
          return range2type[id_range]
      except KeyError:
          print('Name for %d range is not implemented' % id_range)
          return NotImplemented


  @staticmethod
  def id2objtype(id:int):
    range2type = {PROTEIN:'Protein', SMALLMOL:'SmallMol',COMPLEX:'Complex',CELLPROCESS:'CellProcess',DISEASE:'Disease',FUNCTIONALCLASS:'FunctionalClass',
              MEDPROCEDURE:'MedicalProcedure', CELLTYPE:'CellType', CLINPARAM:'ClinicalParameter', CELLOBJ:'CellObject', ORGANISM:'Organism',
              TREATMENT:'Treatment', UNCLASSIFIED:'Unclassified', DOMAIN:'Domain', VIRUS:'Virus', CELLLINENAME:'CellLineName', TISSUE:'Tissue', 
              GENETICVARIANT:'GeneticVariant', ORGAN:'Organ',PATHOGEN:'Pathogen'
              }
    id_range = (id // 1000000) * 1000000
    if id_range in range2type:
        return range2type[id_range] 
    else:
        print('Name for %d range is not implemented' % id_range)
        return NotImplemented
    

  def map_names(self, terms:list[str], fout='terms2map.txt',work_dir='')->list[tuple[str,str,str,str]]:
    '''
    Runs MedScan dict mapping for the given list of terms.
    output:
      list of tuples: (term, msid, ms_name, ms_urn)
    '''
    temp_file = os.path.join(work_dir, fout) if work_dir else fout
    with open(temp_file, 'w', encoding='utf-8') as f:
      [f.write(t+'\n') for t in terms]

    cmd = self.__cmd1() +['-O0m', '-k0', 'dict:'+temp_file]
    complete_markup = MedScan.__run(cmd)
    output_lines = complete_markup.splitlines()
    markups = [l[4:].strip() for l in output_lines]

    mapped_fout = "mapped_"+fout
    mapped_fout = os.path.join(work_dir, mapped_fout) if work_dir else mapped_fout
    with open(mapped_fout, 'w', encoding='utf-8') as f:
      [f.write(l+'\n') for l in markups]

    def iscomplete(markup:str):
      if markup.startswith('ID{') and markup.endswith('}'):
        if markup.find('{', 4) == -1:
          return True
      return False

    mapped_terms = []
    for markup in markups:
      map_tuple = (markup, '','','')
      if iscomplete(markup):
        equal_pos = markup.find('=',4)
        ids = markup[3:equal_pos].split(',')
        id = ids[0] if len(ids) == 1 else ids[1]
        term = markup[equal_pos+1:-1]
        ms_name,ms_urn =  self.objnames.get(id, ('',''))
        map_tuple = (term, id, ms_name, ms_urn)
      mapped_terms.append(map_tuple)
    return mapped_terms
    

  def map(self, objs:list['PSObject'], work_dir='')->dict[str,tuple[str,str]]:
    '''
    output:
      [PSObject with added attributes: 'MedScan ID', 'MedScan name', 'MedScan URN']
    '''
    with ThreadPoolExecutor() as ex:
      alias2msidfut = ex.submit(self.load_dicts)

    obj_names = [o.name() for o in objs]
    mapped_tuples = self.map_names(obj_names, work_dir=work_dir)
    unmapped_objs = []
    for i, o in enumerate(objs):
      msid = mapped_tuples[i][1]
      if msid: # if msid is not empty
        o[MEDSCAN_ID] = [msid]
        o['MedScan name'] = [mapped_tuples[i][2]]
        o['MedScan URN'] = [mapped_tuples[i][3]]
        o['MedScan objtype'] = [MedScan.id2objtype(int(msid))]
      else:
        unmapped_objs.append(o)

    # attempting to map remaining unmapped objects by their names are inverted
    def normalize_term(term:str)->str:
      """
        Converts an inverted index term (e.g., "Gain, Weight") into a natural language term (e.g., "Weight Gain").
      """
      if ',' in term:
        parts = [p.strip() for p in term.split(',', 1)]
        return " ".join(parts[::-1]) # Reverse the list and join with a space
      return ''
    
    norm2obj = dict()
    for o in unmapped_objs:
      normalized_name = normalize_term(o.name())
      if normalized_name:
        norm2obj[normalized_name] = o

    mapped_tuples = self.map_names(list(norm2obj.keys()),fout='inverted_terms.txt', work_dir=work_dir)
    for i, normalized_name in enumerate(norm2obj.keys()):
      msid = mapped_tuples[i][1]
      if msid: # if msid is not empty
        mapped_obj = norm2obj[normalized_name]
        mapped_obj[MEDSCAN_ID] = [msid]
        mapped_obj['MedScan name'] = [mapped_tuples[i][2]]
        mapped_obj['MedScan URN'] = [mapped_tuples[i][3]]
        mapped_obj['MedScan objtype'] = [MedScan.id2objtype(int(msid))]


    xword_path = os.path.join(self.medscan_dir, 'msdata', 'xwords.tab')
    xwords = self.read_xwords(xword_path)
    xword_path = os.path.join(self.medscan_dir, 'msdata', 'xwords_cells.tab')
    xwords_cells = self.read_xwords(xword_path)
    xword_path = os.path.join(self.medscan_dir, 'msdata', 'xwords_cas.tab')
    xwords_cas = self.read_xwords(xword_path)
    alias2msid = alias2msidfut.result()

    def maptok(o:PSObject):
      alias = o.name()
      try:
        return alias2msid[self.tokenize_alias(alias, [], 'Exact')]
      except KeyError:
        try:
          return alias2msid[self.tokenize_alias(alias, [], 'Literal')]
        except KeyError:
          try:
            return alias2msid[self.tokenize_alias(alias, xwords)]
          except KeyError:
            try:
              return alias2msid[self.tokenize_alias(alias, xwords_cells)]
            except KeyError:
              try:
                return alias2msid[self.tokenize_alias(alias, xwords_cas)]
              except KeyError:
                return None

    for o in objs:
      if MEDSCAN_ID not in o:
        msid = maptok(o)
        if msid:
          o[MEDSCAN_ID] = [msid]
          if msid in self.objnames:
            o['MedScan name'],o['MedScan URN'] = self.objnames[msid]
          else:
            print(f"MSID {msid} not found in objnames")
          o['MedScan objtype'] = [MedScan.id2objtype(int(msid))]
  
    return objs
  

  def annotate(self,ref:Reference):
    base_text_ref = ref._make_textref()
    for secname, paragraphs in ref.sections.items():
      textref_suf = Reference._textref_suffix(secname)
      sentence_idx = 1
      for paragraph in paragraphs:
        paragraph_annotation = self.find_concepts(paragraph) # paragraph_annotation = {snippet:{id_range:{id:obj_name}}}
        for sentence_markup, range2dict in paragraph_annotation.items():
          if range2dict:
            text_ref = base_text_ref+'#'+textref_suf+':'+str(sentence_idx)
            ref.add_sentence_prop(text_ref,SENTENCE,sentence_markup)
            for msid_range, concept_dict in range2dict.items():
              prop_name = self.get_concept_type(msid_range)
              ref.add_sentence_props(text_ref,prop_name,list(concept_dict.values()))
          sentence_idx +=1
