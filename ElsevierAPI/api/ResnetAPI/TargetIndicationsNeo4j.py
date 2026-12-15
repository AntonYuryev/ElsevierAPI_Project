from .SemanticSearchNeo4j import SemanticSearch,df,pd,TOTAL_REFCOUNT,RELEVANT_CONCEPTS,run_parallel
from .ResnetGraph import REFCOUNT, PSObject, ResnetGraph, OBJECT_TYPE, EFFECT
from .NetworkxObjects import PROTEIN_TYPES,CHILDS
from  .references import PS_SENTENCE_PROPS,PS_BIBLIO_PROPS,PS_REFIID_TYPES
from ..EmbioPSG_API.cypher import Cypher
from ...utils.utils import ThreadPoolExecutor,as_completed,execution_time,DEFAULT_CONFIG_DIR
import time,os,json
from collections import defaultdict


RANK_SUGGESTED_INDICATIONS = True 
# in RANK_SUGGESTED_INDICATIONS mode only indications suggested in the lietarure are ranked by amount of supporting evidence
PREDICT_RANK_INDICATIONS = False
# mode also predicts and ranks indications from diseases having input target as biomarker

RAWDF4ANTAGONISTS = 'antagonistInd'
RAWDF4AGONISTS = 'agonistInd'

ANTAGONISTSDF = 'indications4antagonists'
AGONISTSDF = 'indications4agonists'
UNKEFFECTDF = 'possibilities'
TOXICITIES = 'TargetToxicities'

ANTAGONIST = -1 # drug inhibits its targets
AGONIST = 1 # drug activates its targets
ANY_MOA = 0


class Indications4targets(SemanticSearch):
  pass
  max_threads4ontology = 50
  max_cell_indications = 1000 # to limit number indications for popular ligands like TNF

  def __init__(self, *args, **kwargs):
      '''
      input:
        APIconfig - args[0], if empty uses default APIconfig
      '''
      my_kwargs = {
                'partner_names':[],# if not partner_names script attempts to find Ligands for Receptor targets and Receptors for Ligand targets in database
                'partner_class':'', # use it only if partner_names not empty
                'indication_types': ['Disease','Virus','Pathogen'], #['Disease','Virus','CellProcess']
                'target_names':[],
                'target_types':PROTEIN_TYPES, # object types searched for the target names
                'pathway_name_must_include_target':True, # if 'pathway_name_must_include_target' True only pathways depicting target signaling are considered for regulome construction
  # if 'pathway_name_must_include_target' False all pathways containing both Targets and Partners will be considered
                'strict_mode':RANK_SUGGESTED_INDICATIONS,
  # if strict mode algorithm only ranks indications suggetsed in the literarure without predicting new indications
  # if not in strict mode algorithm also predicts and rank additional indications based on target expression or genetic profiles in disease
                'add_bibliography' : True,
                'mode_of_action':ANY_MOA,
                'max_ontology_parent': 10,
                'add_biomarker_indications': True,
                'add_modulators_indications': True,
                'add_cells_indications': True,
                'max_number_partners': 5
              }
      my_kwargs.update(kwargs)
      # the Ranking dialog / targets_config.json call the list of target names "targets"
      if my_kwargs.get('targets') and not my_kwargs.get('target_names'):
        my_kwargs['target_names'] = list(my_kwargs['targets'])

      super().__init__(*args,**my_kwargs)
      self.relProps = ['URN',EFFECT]+PS_REFIID_TYPES+list(PS_BIBLIO_PROPS)
      self.columns2drop += [self.__resnet_name__,self.__mapped_by__]
      # 4 threads perform a bit faster than 8 threads 
      # 288 disease parents out of 288 were processed in 0:19:51.732684 by 8 threads
      # 288 disease parents out of 288 were processed in 0:18:52.715937 by 4 threads

      # sets of PSObject:
      self.__targets__ = set()
      self.__partners__ = set()
      self.__targets__secretingCells = set()
      self.__GVs__ = list()

      self.__indications4antagonists__ = set()
      self.__indications4agonists__ = set()
      self.__unknown_effect_indications__ = set()
      # relations (target/partner -> indication) found while searching for indications: resolve_conflict_indications() needs them,
      # self.Graph does not hold them at that time
      self._indication_relsG = ResnetGraph()

      self.__IndirectAgonists = set() # name reflects action on target
      self.__DirectAgonists = set() # activate input targets
      self.__IndirectAntagonists = set() # inhibit input targets
      self.__DirectAntagonists = set()

      self.targets_have_weights = False
      self.__coocG__ = ResnetGraph() # to add coocurence count
      self.ws_prefix = ''

############################## UTILITIES ############################ UTILITIES #############################   
  def input_target_names_str(self):
    name_str = ','.join(self.params['target_names'][:2])
    if len(self.params['target_names']) > 2:
        name_str += '...'         
    return name_str
  

  def target_names(self):
    """
    output:
      list of target names as they appear in the database.
    """
    return [x['Name'][0] for x in self.__targets__]


  def target_names_str(self):
      """
      output:
          comma-separated string with self.target names as they appear in database.
          return may be different from self.params['target_names']
      """
      return ','.join([t.name() for t in self.__targets__]) if len(self.__targets__) < 3 else 'targets'
  
  def ws_names(self):
    '''
    output:
      Indication_ws = 'ind4'+ self.ws_prefix[0:21]+antag/agon
      Toxicities_ws = 'tox4'+ self.ws_prefix[0:21]+antag/agon
    '''
    ind_prefix = 'ind4'
    tox_prefix = 'tox4'
    if self.ws_prefix:
      trunc_name = self.ws_prefix[0:21]
      sep = '-' if trunc_name[-1].isalnum() else ''
    else:
      trunc_name = ''
      sep = ''
        
    suffix = 'antag' if self.__moa() == ANTAGONIST else 'agon'
    return ind_prefix + trunc_name+sep+suffix, tox_prefix +trunc_name+sep+suffix
      

  def __known_effect_indications(self):
      known_effect_indication = self.__indications4agonists__ | self.__indications4antagonists__
      return known_effect_indication
  

  def __moa(self):
      return self.params['mode_of_action']


  def input_concepts(self):
    return list(self.__targets__) + list(self.__GVs__)+list(self.__partners__)
  
  def clear_indications(self):
    self.__targets__.clear()
    self.__indications4agonists__.clear()
    self.__indications4antagonists__.clear()
    self.__unknown_effect_indications__.clear()
    return


  def _my_indications(self):
      """
      output:
        set of indications combining self.__indications4antagonists__ and self.__indications4agonists__
      """
      return self.__indications4antagonists__ | self.__indications4agonists__


  def number_of_indications(self):
      return len(self._my_indications())


  def __set_targets(self):
    '''
    input:
      self.params['target_names'] can be a list of target names or a dictionary with target names as keys and weights as values
    output:
      self.__targets__ is set with the corresponding target nodes
      self.targets_have_weights is set to True if weights are provided, False otherwise
    '''
    if isinstance(self.params['target_names'], dict): # "target have weights in weight dictionary format"
      targets_names = list(self.params['target_names'].keys())
      names2nodes = self.neo4j.find_nodes_by_names(targets_names,self.params['target_types'])
      [self.__targets__.update(n) for n in names2nodes.values()]
      for t in self.__targets__:
        t['target weight'] = self.params['target_names'][t.name()]
      self.targets_have_weights = True
    else:
      targets_names = list(self.params['target_names'])
      names2nodes = self.neo4j.find_nodes_by_names(targets_names,self.params['target_types'])
      [self.__targets__.update(n) for n in names2nodes.values()]
      self.targets_have_weights = False

    if self.__targets__:
      self.__targets__ = set(self.neo4j._load_children_(list(self.__targets__)))
      self.__targets__.update(ResnetGraph.childs(list(self.__targets__)))
    else:
      print(f'No targets were found for {self.params["target_names"]}')


  def find_partners(self,_4targets:list[PSObject])->tuple[set[PSObject],ResnetGraph]:
    """
    Finds
    -----
    Ligands if targets are Receptor, Receptors if targets are Ligand linked to target(s) with Effect=positive\n
    dose not work for any other target class
    output:
        self.partners
    """
    t_n = ", ".join(ResnetGraph.names(_4targets))
    print(f'Finding partners for targets: {t_n}')

    allowed_target_clases = ['Ligand','Receptor']
    def matching_partner_class(target_class:str):
        if target_class == 'Ligand': return ['Protein'],["Receptor"]
        elif target_class == 'Receptor': return ['Protein', 'SmallMol'], ["Ligand","Endogenous compound"]
        else: return [], []

    partners_graph = ResnetGraph()
    partner_classes = set()
    partners = set()
    def _add_graph(g):
      # ResnetGraph.compose() returns a NEW graph: its result must be kept (it was discarded before, so no partner was ever found)
      nonlocal partners_graph
      if isinstance(g,ResnetGraph) and g:
        partners_graph = partners_graph.compose(g)

    for target_class in allowed_target_clases:
      if [o for o in _4targets if o.get_prop('Class') == target_class]:
        partner_types, _partner_classes_  = matching_partner_class(target_class)
        partner_classes.update(_partner_classes_)
        neighborsG = self.neo4j.neighborhood(_4targets,partner_types,
                      {OBJECT_TYPE:['DirectRegulation'],EFFECT:['positive']})
        # cypher returns all neighbors. Ned to filter by partnet class
        _add_graph(neighborsG)
        _partners_ = {n for n in neighborsG._get_nodes() if n.get_prop('Class') in _partner_classes_}
        partners.update(_partners_)

        if 'Ligand' in _partner_classes_: # include secreted ligands as partners
          neighborsG = self.neo4j.neighborhood(_4targets,partner_types,
              {OBJECT_TYPE:['DirectRegulation'],EFFECT:['positive']})
          _add_graph(neighborsG)
          _partners_ = {n for n in neighborsG._get_nodes() if n.get_prop('Cell Localization') in ['Secreted']}
          partners.update(_partners_)
         
    partners = partners.difference(_4targets)
    print(f'Found partners: {", ".join(ResnetGraph.names(partners))}')
    print(f'Partner classes: {", ".join(partner_classes)}')

    partners_graph = partners_graph.neighborhood(partners)
    max_partners_count = self.params.get('max_number_partners', 5)
    if len(partners) > max_partners_count:
      target2partner_rels = sorted(partners_graph._psrels(), key=lambda r: r.get_prop(REFCOUNT, if_missing_return=0), reverse=True)
      top_partners = set()
      rels4t2p = []
      for r in target2partner_rels:
        r_partners = set(r.regulators()+r.targets()).difference(_4targets)
        top_partners.update(r_partners)
        rels4t2p.append(r)
        if len(top_partners) >= max_partners_count:
          break

      partners = top_partners
      partners_graph = ResnetGraph.from_rels(rels4t2p)
      partners_names = ','.join(ResnetGraph.names(partners))
      print(f'Selected top {max_partners_count}: {partners_names} {", ".join(partner_classes)}s as partners for {t_n}')
  
    return partners, partners_graph
  

  def params2partners(self, partner_params:dict,_4targets:list[PSObject])->tuple[set[PSObject],ResnetGraph]:
    '''
    case when self.params has 'partner_names' and 'partner_class' explicitly\n
    use it when receptor partners are metabolites and therefore cannot be found by select_partners()\n
    input:
        partner_params - {target_name:partner_class:[partner_names]}
    '''
    if not _4targets: return set(),ResnetGraph()
    _4target_names = {n.name():n for n in _4targets}
    partner_names = dict() #{name:(class,weight)}
    t2pG = ResnetGraph()
    for target_name, c2p in partner_params.items():
      if target_name in _4target_names:
        assert(isinstance(c2p,dict))
        for p_class, p_names in c2p.items():
            for p_name in p_names:
              partner_weight = _4target_names[target_name].get_prop('target weight',if_missing_return=0)
              partner_names[str(p_name).lower()] = (p_class,partner_weight)
              names2targets = self.neo4j.find_nodes_by_names([target_name])
              names2partner = self.neo4j.find_nodes_by_names([p_name])
              targets = set()
              [targets.update(ns) for ns in names2targets.values()]
              partners = set()
              [partners.update(ns) for ns in names2partner.values()]
              _t2pG_ = self.neo4j.connect_objs(targets, partners)
              t2pG =  t2pG.compose(_t2pG_)

    nodes = t2pG._get_nodes()
    partners = set()
    for p in nodes:
        try:
          p_class, p_weight = partner_names[p.name().lower()]
          p['Class'] = [p_class]
          p['target weight'] = [p_weight]
          p['regulator weight'] = [p_weight]
          partners.add(p)
        except KeyError:
            continue

    t2pG = t2pG.curate()
    return partners,t2pG


  def set_partners(self,_4targets:list[PSObject]):
    """
    input:
        self.params['partners'] = {target_name:{partner_class:[partner_names]}}
        Assumes partners are linked to Targets with Effect=positive
    output:
        self.__partners__
        self.find_partners_oql
    """
    # supports old style targets_config.json which gives 'partner_names' (list) and 'partner_class' (str) for all targets: same as 'partners'
    if not self.params.get('partners'):
      if self.params.get('partner_names'):
        partner_class = self.params.get('partner_class','target_partner')
        self.params['partners'] = {t.name():{partner_class:list(self.params['partner_names'])} for t in _4targets}
      
    try:
      partner_params = dict(self.params['partners'])
      # assumes self.params['partners'] = {target_name: {partner_class: [partner_names]}}
      self.__partners__,t2pG = self.params2partners(partner_params,_4targets)
    except KeyError:
        self.__partners__,t2pG = self.find_partners(_4targets)
    self._partnersG = t2pG if isinstance(t2pG,ResnetGraph) else ResnetGraph() # target-partner relations: part of the support graph
    return t2pG


  def __find_cells_secreting(self,ligands:list[PSObject])->list[PSObject]:
    t_n = ','.join(ResnetGraph.names(ligands))
    secreting_cellsG = self.neo4j.neighborhood(ligands,['Cell','CellType'],{OBJECT_TYPE: ['CellExpression','MolTransport']})
    if isinstance(secreting_cellsG,ResnetGraph):
      return secreting_cellsG._psobjs_with('CellType','ObjTypeName')
    else:
      print(f'No secreting cells found for {t_n}')
      return []
  

  def find_modulators(self,of_types:list[str],with_effect:str,on_targets:list[PSObject],linked_by:list[str],
                      with_min_refcount=1,drugs_only=False)->list[PSObject]:
    t_n = ','.join(ResnetGraph.names(on_targets))
    modulator_types =  ','.join(of_types)
    reltypes = ','.join(linked_by)
    if drugs_only:
      cypher, params = Cypher.select_drug_targets(on_targets,[],relProps={EFFECT:[with_effect],REFCOUNT:[f'>={with_min_refcount}']})
      request_name = f'Find drugs {with_effect}ly regulating {t_n} by {reltypes}'
      TargetModulatorsNetwork = self.neo4j.fetch_graph(cypher,params,request_name=request_name)
    else:
      TargetModulatorsNetwork = self.neo4j.neighborhood(on_targets,of_types,
              {OBJECT_TYPE: linked_by, EFFECT:[with_effect], REFCOUNT:[f'>={with_min_refcount}']})
          
    modulators = list()
    if isinstance(TargetModulatorsNetwork,ResnetGraph):
      if self.targets_have_weights:
          TargetModulatorsNetwork.add_weights2neighbors(on_targets,'target weight','regulator weight','<')
      modulators = TargetModulatorsNetwork.psobjs_with([OBJECT_TYPE], of_types)
      print(f'Found {len(modulators)} {modulator_types}(s) {with_effect}ly regulating {t_n} by {reltypes} with minimum reference count = {with_min_refcount}')
    else:
      print(f'No modulators found {with_effect}ly regulating {t_n} by {reltypes} with minimum reference count = {with_min_refcount}')

    return set(modulators)

  
  def modulators_effects(self):
    '''
    output:
        self.__DirectAgonists
        self.__DirectAntagonists
        self.__IndirectAgonists
        self.__IndirectAntagonists
    updates:
        self.__indications4antagonists__
        self.__indications4agonists__
    '''
    kwargs2findmodulators = {
                    'of_types':['SmallMol'],
                    'with_effect' : 'negative',
                    'on_targets' : self.__targets__
                  }

    #if self.__moa() in [ANTAGONIST,ANY_MOA]:
    kwargs2findmodulators['linked_by'] = ['DirectRegulation']
    kwargs2findmodulators['drugs_only'] = False # drugs_only ignores linked_by: it would return all drug-target relations
    self.__DirectAntagonists = self.find_modulators(**kwargs2findmodulators)

    kwargs2findmodulators['linked_by'] = ['Regulation','Expression','MolTransport']
    kwargs2findmodulators['drugs_only'] = True
    self.__IndirectAntagonists = self.find_modulators(**kwargs2findmodulators)
      
    #if self.__moa() in [AGONIST,ANY_MOA]:
    kwargs2findmodulators['with_effect'] = 'positive'
    kwargs2findmodulators['linked_by'] = ['DirectRegulation']
    kwargs2findmodulators['drugs_only'] = False # (it stayed True after the indirect antagonists, so direct agonists were the same drugs as indirect agonists)
    self.__DirectAgonists = self.find_modulators(**kwargs2findmodulators)

    kwargs2findmodulators['linked_by'] = ['Regulation','Expression','MolTransport']
    kwargs2findmodulators['drugs_only'] = True
    self.__IndirectAgonists = self.find_modulators(**kwargs2findmodulators)

    exist_indication_count = self.number_of_indications()
    if exist_indication_count < 1000 and self.params.get('add_modulators_indications',False):
      if self.__DirectAntagonists:
        self.__indications4antagonists__.update(self.find_indications4(self.__DirectAntagonists))
        self.__indications4agonists__.update(self.find_toxicities4(self.__DirectAntagonists))
      if self.__DirectAgonists:
        self.__indications4agonists__.update(self.find_indications4(self.__DirectAgonists))
        self.__indications4antagonists__.update(self.find_toxicities4(self.__DirectAgonists))

    new_indication_count = self.number_of_indications() - exist_indication_count
    print(f'Added {new_indication_count} indications predicted from chemical modulators effects ')
    return


  def pathway_oql4(self,targets:list[PSObject])->dict[tuple[str,str,int],str]:
      '''
      Return
      ------
      {(target_name,partner_name(),partner_dbid):pathway_oql}
      '''
      #set pathway_name_must_include_target to True if targets have a lot of large curated pathways
      target_oqls = dict()
      pct = '%'
      merged_pathways = 'SELECT Relation WHERE objectType = (DirectRegulation,Binding,ProtModification,PromoterBinding,ChemicalReaction) AND MemberOf ({select_networks})'

      for target in targets:
          target_id = target['Id'][0]
          target_name = target['Name'][0]
          SELECTpathways = 'SELECT Network WHERE ParentOf (SELECT Entity WHERE id = ({i}))'.format(i=str(target_id))
          if self.params['pathway_name_must_include_target']:
              SELECTpathways = SELECTpathways + ' AND Name LIKE (\''+pct+target_name+pct+'\')' #additional refinement for popular targets

          target_oqls[target_name] = SELECTpathways

      oqls = dict() # {tuple[target_name,partner_name,partner_dbid]:str}
      if self.__partners__:
          for partner in self.__partners__:
              for target_name, oql_query in target_oqls.items():
                  find_pathways_query = oql_query + ' AND ParentOf (SELECT Entity WHERE id = ({i}))'.format(i=str(partner.dbid()))
                  oqls[(target_name,partner.name(),partner.dbid())] = merged_pathways.format(select_networks=find_pathways_query)
                  # some ligands have duplicate names - must include dbid into tuple
      else:
          for target_name, oql_query in target_oqls.items():
              oqls[(target_name, '',0)] = merged_pathways.format(select_networks=oql_query)

      return oqls
  

  def load_pathways4(self,targets:list[PSObject]):
      #finding downstream pathway components
      oql_queries = self.pathway_oql4(targets) # separate oql_query for each target
      merged_pathway = ResnetGraph()
      futures = list()
      with ThreadPoolExecutor(max_workers=len(oql_queries), thread_name_prefix='Find curated pathways') as e: 
        for components_tuple, oql_query in oql_queries.items():
          target_name = components_tuple[0]
          partner_name = components_tuple[1]
          request_name = f'Find curated pathways containing {target_name}'
          if partner_name:
            request_name = request_name + ' and ' + partner_name

          futures.append(e.submit(self.process_oql,oql_query,request_name))
        
        for f in as_completed(futures):
            merged_pathway = merged_pathway.compose(f.result())

      if merged_pathway:
          print (f'Found pathway for {self.target_names_str()} with {len(merged_pathway)} components')
          return merged_pathway
      else: 
          print('No curated pathways were found for %s' % self.target_names_str())
          return ResnetGraph()

########################### FIND INDICATIONS ########################## FIND INDICATIONS ###################
  def _indications4(self,targets:list[PSObject],with_effect_on_indications:str)->list[PSObject]:
    '''
    output:
      indications, indications_strict
    '''
    t_n = ResnetGraph.names(targets)
    assert(with_effect_on_indications in ['positive','negative'])
    if not targets: 
      print('No targets are known for the drug')
      return []

    my_relprops = self.relProps
    ModulatedByTargetNetwork = self.neo4j.neighborhood(targets,self.params['indication_types'],
                                  {OBJECT_TYPE: ['Regulation'], EFFECT:[with_effect_on_indications]})

    indications = set()
    if isinstance(ModulatedByTargetNetwork,ResnetGraph) and ModulatedByTargetNetwork:
        self._indication_relsG = self._indication_relsG.compose(ModulatedByTargetNetwork)
        indications = set(ModulatedByTargetNetwork.psobjs_with(only_with_values=self.params['indication_types']))
        print(f'Found {len(indications)} diseases {with_effect_on_indications}ly regulated by {t_n}')
    
    if len(indications) < 1000 and self.params.get('add_biomarker_indications',True):
      ActivatedInDiseaseNetwork = self.neo4j.neighborhood(targets,self.params['indication_types'],
                              {OBJECT_TYPE: ['QuantitativeChange'], EFFECT:[with_effect_on_indications]})
      if with_effect_on_indications == 'positive':
        BiomarkerG = self.neo4j.neighborhood(targets,self.params['indication_types'],{OBJECT_TYPE: ['Biomarker']})
        ActivatedInDiseaseNetwork = ActivatedInDiseaseNetwork.compose(BiomarkerG)
          
      if isinstance(ActivatedInDiseaseNetwork,ResnetGraph) and ActivatedInDiseaseNetwork:
        self._indication_relsG = self._indication_relsG.compose(ActivatedInDiseaseNetwork)
        add2indications = ActivatedInDiseaseNetwork.psobjs_with(only_with_values=self.params['indication_types'])
        indications.update(add2indications)
        print('Running ranking in non-strict mode')
        print(f'Found {len(add2indications)} diseases where {t_n} is {with_effect_on_indications}ly modulated')

    self.relProps = my_relprops
    return indications


  def _indications4targets(self):
    '''
    input:
        if _4targets is empty will use target names from self.__targets__
    output:
        self.__indications4antagonists__
        self.__indications4agonists__
        self.__unknown_effect_indications__
    '''
    self.__indications4antagonists__ = self._indications4(self.__targets__,'positive')
    self.__indications4agonists__ = self._indications4(self.__targets__,'negative')
    self.___unknown_effect_indications__(self.__known_effect_indications())
    return


  def _indications4partners(self,targets:list[PSObject],partners:list[PSObject],effect_on_indications:str)->list[PSObject]:
    '''
    input:
        targets: list of target PSObjects - used only to get names for messaging
        partners: list of partner PSObjects
        effect_on_indications: str, either 'positive' or 'negative'
    output:
        list of partner indications as PSObjects
    '''
    t_n = ','.join(ResnetGraph.names(targets))
    p_c = ','.join(ResnetGraph.classes(partners))
    my_relprops = self.relProps

    PartnerIndicationNetwork = self.neo4j.neighborhood(partners,self.params['indication_types'],
                  {OBJECT_TYPE: ['Regulation','QuantitativeChange'], EFFECT:[effect_on_indications]})

    if isinstance(PartnerIndicationNetwork,ResnetGraph) and PartnerIndicationNetwork:
      self._indication_relsG = self._indication_relsG.compose(PartnerIndicationNetwork)
    partners_indications = PartnerIndicationNetwork.psobjs_with(only_with_values=self.params['indication_types'])
    print(f'Found {len(partners_indications)} indications for {len(partners)} {t_n} {p_c}')

    self.relProps = my_relprops
    return partners_indications


  def __indications4partners(self):
      """
      input:
          self.__partners__
      Assumes partners are linked to Target with Effect=positive
      """
      t_n = self.target_names_str()
      exist_indication_count = len(self._my_indications())
      self.__indications4antagonists__.update(self._indications4partners(self.__targets__,self.__partners__,'positive'))
      self.__indications4agonists__.update(self._indications4partners(self.__targets__,self.__partners__,'negative'))

      new_indication_count = len(self._my_indications()) - exist_indication_count
      print('%d indications for %d %s partnerss were not found by previous searches' %  
              (new_indication_count, len(self.__partners__),t_n))
      return
  

  def find_indications4(self,modulators:list[PSObject])->set[PSObject]:
    if modulators:
      assert(len(modulators) < 1000), 'Too many modulators provided'
      # no need to retreive refrences here, set with_references=False for speed
      InhibitorsIndicationNetwork = self.neo4j.neighborhood(modulators,self.params['indication_types'],
                                {OBJECT_TYPE: ['Regulation'], EFFECT:['negative']}, with_references=False)
      ct_g = self.neo4j.neighborhood(modulators,self.params['indication_types'],
                                     {OBJECT_TYPE: ['ClinicalTrial']}, with_references=False)

      indications = set()
      if isinstance(InhibitorsIndicationNetwork,ResnetGraph):
        indications = set(InhibitorsIndicationNetwork.psobjs_with(only_with_values=self.params['indication_types']))
        print(f'Found {len(indications)} indications for {len(modulators)} substances')

      if isinstance(ct_g,ResnetGraph):
        ct_indications = ct_g.psobjs_with(only_with_values=self.params['indication_types'])
        indications.update(ct_indications)

      if ct_indications:
        print(f'Found {len(ct_indications)} indications on clinical trials with {len(modulators)} substances')
      else:
        print(f'No indications on clinical trials found for {len(modulators)} substances')
      return indications
    else: 
      print('No modulators provided')
      return []


  def find_toxicities4(self,modulators:list[PSObject])->set[PSObject]:
    if modulators:
      assert(len(modulators) < 1000)
      # no need to retreive refrences here, set with_references=False for speed
      InhibitorsIndicationNetwork = self.neo4j.neighborhood(modulators,self.params['indication_types'],
                              {OBJECT_TYPE: ['Regulation'], EFFECT:['positive']}, with_references=False)

      if isinstance(InhibitorsIndicationNetwork,ResnetGraph):
        toxicities = set(InhibitorsIndicationNetwork.psobjs_with(only_with_values=self.params['indication_types']))
        if toxicities:
          print(f'Found {len(toxicities)} toxicities for {len(modulators)} substances')
          return toxicities
        else:
          print(f'No toxicities found for {len(modulators)} substances')
          return set()
    else:
      print(f'No modulators to find toxicities provided')
      return set()


  def __indications4cells(self,secreting:list[PSObject],targets:list[PSObject],with_effect_on_indication:str)->list[PSObject]:
    '''
        effect_on_indication in ['positive','negative']
    '''
    assert(with_effect_on_indication in ['positive','negative'])
    t_n = ResnetGraph.names(targets)
    def best_cell_indications(max_indication_count:int, cell2disease:ResnetGraph):
        '''
        output:
          Indications that belong to cells having most # of indications (>max_indication_count)\n
          These are the most popular indications for cells producing input targets above max_indication_count threashold
        '''
        disease_uid2indigree = {uid:cell2disease.in_degree(uid) for uid,o in cell2disease.nodes(data=True) if o['ObjTypeName'][0] in self.params['indication_types']}
        disease_uid2indigree = sorted(disease_uid2indigree.items(), key=lambda x: x[1],reverse=True)
        min_indication_indegree = disease_uid2indigree[max_indication_count][1]
        best_indications_uids = [uid for uid,v in disease_uid2indigree if v >= min_indication_indegree]
        return cell2disease._get_nodes(best_indications_uids)

    CellDiseaseNetwork = self.neo4j.neighborhood(secreting,self.params['indication_types'],
                                {EFFECT:[with_effect_on_indication]})

    indications = []
    if isinstance(CellDiseaseNetwork,ResnetGraph) and CellDiseaseNetwork:
      if self.targets_have_weights:
          CellDiseaseNetwork.add_weights2neighbors(targets,'target weight','regulator weight')

      indications = CellDiseaseNetwork.psobjs_with(only_with_values=self.params['indication_types'])
      if len(indications) > self.max_cell_indications:
          indications = best_cell_indications(self.max_cell_indications,CellDiseaseNetwork)
    return indications


  def _indications4cells(self,secreting:set[PSObject],targets:list[PSObject],effect_on_indications:str)->list[PSObject]:
    '''
    input:
      "secreting" - list of cells secreting "targets"
    ouput:
      indications,
      if "secreting" is empty adds cells to "secreting"
    '''
    if targets:
      assert(effect_on_indications in ['positive','negative'])
      if self.params.get('include_indications4cells_expressing_targets',False):
        my_targets = targets
      else:
        my_targets = [o for o in targets if o.get_prop('Class') == 'Ligand']
      
      if my_targets:
        t_n = ResnetGraph.names(my_targets)
        if not secreting:
          secreting.update(self.__find_cells_secreting(my_targets))

        if secreting:
          my_relProps = self.relProps
          self.add_rel_props(PS_SENTENCE_PROPS)
          indications = self.__indications4cells(secreting,my_targets,effect_on_indications)
          print(f'Found {len(indications)} indications for {len(secreting)} cells producing {t_n}')
          self.relProps = my_relProps
          return indications
        else:
          print(f'No cells producing {t_n} were found')
          return []
      else:
          print('Target list contains no ligands. No producing cell can be found')
          return []
    else:
        print(f'Target list for {effect_on_indications} effect on indications is empty')
        return []
      

  def indications4secreting_cells(self):
    print('Script runs in strict mode.  No indications for cells secreting targets will be used')
    self.__targets__secretingCells = self.__find_cells_secreting(self.__targets__)
    print('Found %d cell types producing %s' % (len(self.__targets__secretingCells), self.target_names()))
    # loaded here self.__targets__secretingCells is used for target ranking

    exist_indication_count = self.number_of_indications()
    if exist_indication_count < 1000 and self.params.get('add_cells_indications',True):  
      if self.__moa() in [ANTAGONIST,ANY_MOA]:
          indications,secreting_cells = self._indications4cells(self.__targets__secretingCells,self.__targets__,ANTAGONIST)
          self.__targets__secretingCells.update(secreting_cells)
          self.__indications4antagonists__.update(indications)

      if self.__moa() in [AGONIST,ANY_MOA]:
          indications, secreting_cells = self._indications4cells(self.__targets__secretingCells,self.__targets__,AGONIST)
          self.__targets__secretingCells.update(secreting_cells)
          self.__indications4agonists__.update(indications)
            
      new_indication_count = self.number_of_indications() - exist_indication_count
      print('%d indications for %d cells producing %s were not found by previous searches' %  
              (new_indication_count, len(self.__targets__secretingCells),self.target_names()))
      return


  def resolve_conflict_indications(self):
    def __resolve(conflict:PSObject, all_rels:list, using_rel_type:str):
      only_rels_with_type = [r for r in all_rels if r.objtype() == using_rel_type]
      if only_rels_with_type:
        only_rels_with_type.sort(key=lambda x: x.count_refs(), reverse=True)
        effects = only_rels_with_type[0]['Effect']
        best_effect = effects[0] if effects else ''
        if best_effect == 'positive':
          self.__indications4agonists__.discard(conflict)
          return True
        elif best_effect == 'negative':
          self.__indications4antagonists__.discard(conflict)
          return True
        else:
          return False
      return False

    conflict_indications = self.__indications4antagonists__.intersection(self.__indications4agonists__)
    unique_indications = len(self.__indications4antagonists__)+len(self.__indications4agonists__)-len(conflict_indications)
    print(f'Found so far {len(self.__indications4antagonists__)} indications for antagonist and {len(self.__indications4agonists__)} indications for agonist')
    print(f'Total unique indications: {unique_indications}, Conflicting indications: {len(conflict_indications)}')
    number_of_conflicts = len(conflict_indications)
    if conflict_indications:
      print(f'Resolving {number_of_conflicts} conflicting out of total {unique_indications} indications')
      unresolved_uids = set()
      target_uids = ResnetGraph.uids(self.__targets__)
      partner_uids = ResnetGraph.uids(self.__partners__)
      for conflict in conflict_indications:
        # a relation can point either way (e.g. QuantitativeChange of the disease marker): any_direction
        target_rels = list(self._indication_relsG.find_relations(target_uids,[conflict.uid()],any_direction=True))
        if not __resolve(conflict,target_rels,'Regulation'):
          if not __resolve(conflict,target_rels,'QuantitativeChange'):
            partner_rels = list(self._indication_relsG.find_relations(partner_uids,[conflict.uid()],any_direction=True))
            if not __resolve(conflict,partner_rels,'Regulation'):
              if not __resolve(conflict,partner_rels,'QuantitativeChange'):
                unresolved_uids.add(conflict.uid())
      
      print(f'Resolved {number_of_conflicts - len(unresolved_uids)} out of {number_of_conflicts} conflicts')
      if unresolved_uids:
        print(f'{len(unresolved_uids)} indications cannot be resolved.\nThey will appear in both worksheets for agonists and antagonist:')
        # the indication objects themselves carry the names; self.Graph may not contain these nodes at all
        # (Graph._psobj returns an empty PSObject for an unknown uid, whose name is '')
        for conflict in sorted(conflict_indications, key=lambda o: o.name()):
          if conflict.uid() in unresolved_uids and conflict.name():
            print(conflict.name())

    if 'include_indications4ontology_groups' in self.params:
      if not hasattr(self,'mustbe_indications'):
        ontology_group_names = self.params['include_indications4ontology_groups']
        print(f'Loading indications from {ontology_group_names} ontology group')
        names2ontology_groups = self.neo4j.find_nodes_by_names(ontology_group_names)
        ontology_groups = set()
        [ontology_groups.update(ns) for ns in names2ontology_groups.values()]
        self.mustbe_indications = self.neo4j.retrieve_childs(list(ontology_groups),self.max_ontology_parent)
                
      if self.__moa() == ANTAGONIST:
        if self.params.get('add_abstcooccur',False) or self.__coocG__:
          self.__indications4antagonists__.update(self.mustbe_indications)
        len_before = len(self.__indications4agonists__)
        self.__indications4agonists__ = self.__indications4agonists__.difference(self.mustbe_indications)
        print(f'Deleted {len_before-len(self.__indications4agonists__)} toxicities belonging to {ontology_group_names}')
      elif self.__moa() == AGONIST:
        if self.params.get('add_abstcooccur',False) or self.__coocG__:
          self.__indications4agonists__.update(self.mustbe_indications)
        len_before = len(self.__indications4antagonists__)
        self.__indications4antagonists__ = self.__indications4antagonists__.difference(self.mustbe_indications)
        print(f'Deleted {len_before-len(self.__indications4antagonists__)} toxicities belonging to {self.params['include_indications4ontology_groups']}')

    if 'include_toxicity4ontology_groups' in self.params:
      if not hasattr(self,'mustbe_toxicities'):
        ontology_group_names = self.params['include_toxicity4ontology_groups']
        print(f'Loading toxicities from {ontology_group_names} ontology group')
        names2ontology_groups = self.neo4j.find_nodes_by_names(ontology_group_names)
        ontology_groups = set()
        [ontology_groups.update(ns) for ns in names2ontology_groups.values()]
        self.mustbe_toxicities = self.neo4j.retrieve_childs(list(ontology_groups),self.max_ontology_parent)
          
      if self.__moa() == ANTAGONIST:
        len_before = len(self.__indications4antagonists__)
        self.__indications4antagonists__ = self.__indications4antagonists__.difference(self.mustbe_toxicities)
        print(f'Deleted {len_before-len(self.__indications4antagonists__)} toxicities belonging to {ontology_group_names}')
      elif self.__moa() == AGONIST:
        len_before = len(self.__indications4agonists__)
        self.__indications4agonists__ = self.__indications4agonists__.difference(self.mustbe_toxicities)
        print(f'Deleted {len_before-len(self.__indications4agonists__)} toxicities belonging to {ontology_group_names}')
      
    if 'exclude_ontology_groups' in self.params:
      if not hasattr(self,'mustnotbe'):
        ontology_group_names = self.params['exclude_ontology_groups']
        print(f'Loading excluded indications from {ontology_group_names} ontology group')  
        names2ontology_groups = self.neo4j.find_nodes_by_names(ontology_group_names)
        ontology_groups = set()
        [ontology_groups.update(ns) for ns in names2ontology_groups.values()]
        self.mustnotbe = self.neo4j.retrieve_childs(list(ontology_groups),self.max_ontology_parent)

      len_before = len(self.__indications4antagonists__)
      self.__indications4antagonists__ = self.__indications4antagonists__.difference(self.mustnotbe)
      print(f'Deleted {len_before-len(self.__indications4antagonists__)} indications belonging to {ontology_group_names}')
      len_before = len(self.__indications4agonists__)
      self.__indications4agonists__ = self.__indications4agonists__.difference(self.mustnotbe)
      print(f'Deleted {len_before-len(self.__indications4agonists__)} indications belonging to {ontology_group_names}')
    return

  def find_indications(self):
    '''
    Input:
      self.params['target_names']: list of target names
      self.params['moa']: mode of action, must be in [ANTAGONIST, AGONIST, ANY_MOA]
    '''
    start_time = time.time()
    self.__set_targets()
    self.set_partners(self.__targets__)
    self._indications4targets()
    self.__indications4partners()

    self.resolve_conflict_indications()
    print("%d indications for %s were found in %s" % 
    (len(self._my_indications()), self.target_names_str(), execution_time(start_time)))

    return self._my_indications()

############### UNKNOWN EFFECT INDICATIONS ######################### UNKNOWN EFFECT INDICATIONS ####################
  def _GVindicationsG(self,_4targets:list[PSObject])->ResnetGraph:
    '''
    output:
      GVsInDiseaseNetwork where GVs are annoated with target weights if self.targets_have_weights
    '''
    GV2targetsG = self.neo4j.neighborhood(_4targets,['GeneticVariant'],{OBJECT_TYPE:['GeneticChange']})
    allGVs = GV2targetsG._psobjs_with('GeneticVariant',OBJECT_TYPE)
    if not allGVs: return ResnetGraph()

    GVsInDiseaseNetwork = self.neo4j.neighborhood(allGVs,self.params['indication_types'])
    if isinstance(GVsInDiseaseNetwork,ResnetGraph) and GVsInDiseaseNetwork:
      if self.targets_have_weights:
        # need to do it in both directions because GV-Disease link is non-directional
        GVsInDiseaseNetwork = GVsInDiseaseNetwork.compose(GV2targetsG)
        GVsInDiseaseNetwork.add_weights2neighbors(_4targets,'target weight','regulator weight','<')
        #GVsInDiseaseNetwork.add_weights2neighbors(_4targets,'regulator weight','target weight','>')
      return GVsInDiseaseNetwork
    else:
      return ResnetGraph()
      

  def GVindications(self)->list[PSObject]:
      self.GVs2DiseaseGraph = self._GVindicationsG(self.__targets__)
      if isinstance(self.GVs2DiseaseGraph,ResnetGraph):
          indications = self.GVs2DiseaseGraph.psobjs_with(only_with_values=self.params['indication_types'])
          self.__GVs__ = set(self.GVs2DiseaseGraph._psobjs_with('GeneticVariant',OBJECT_TYPE))

          t_n = self.target_names_str()
          print('Found %d indications genetically linked to %d Genetic Variants in %s' % 
              (len(indications), len(self.__GVs__), t_n))
          return indications
      else:
          return list()


  def _biomarker_indicationsG(self,_4targets:list[PSObject]):
    indication_types = self.params['indication_types']
    BiomarkerInDiseaseNetwork = self.neo4j.neighborhood(_4targets,indication_types,{OBJECT_TYPE:['Biomarker']})
    if isinstance(BiomarkerInDiseaseNetwork,ResnetGraph):
        return BiomarkerInDiseaseNetwork
    else:
        return ResnetGraph()
        

  def ___unknown_effect_indications__(self,known_indications:list[PSObject]=[]):
      t_n = self.target_names_str()
      gv_indications = set(self.GVindications())
      print(f'{len(gv_indications)} indications linked to {t_n} genetic variations')

      BiomarkerInDiseaseNetwork = self._biomarker_indicationsG(self.__targets__)
      biomarker_indications = set(BiomarkerInDiseaseNetwork.psobjs_with(only_with_values=self.params['indication_types']))
      print('Found %d indications where target %s is claimed as biomarker' %  (len(biomarker_indications),t_n))
      
      indications = gv_indications|biomarker_indications
      indications = indications.difference(known_indications)
      print(f'Found {len(indications)} indications linked with unknown effect to targets')
      self.__unknown_effect_indications__ = indications
      return indications

      
##################  SCORING SCORE SCORING ######################### SCORING SCORE SCORING ####################
  def score_GVs(self, df2score:df, support:dict=None):
    if not self.__GVs__: 
        return
    t_n = self.target_names_str()
    concept_name = ' genetic variants'
    self.__colname4GV__ = t_n+concept_name
    refcount_column = self._refcount_colname(concept_name)
    weighted_refcount_column = self._weighted_refcount_colname(concept_name) 
    linked_count_column = self._linkedconcepts_colname(concept_name)
    concept_size_column = self._concept_size_colname(concept_name)

    gvlinkcounter = 0
    if hasattr(self,'GVs2DiseaseGraph'):
        if self.targets_have_weights:
          regurn2weight = {gv.urn():gv.get_prop('regulator weight') for gv in self.__GVs__}
        
        totalGVcount = len(self.__GVs__)
        df2score.insert(len(df2score.columns),weighted_refcount_column,[float(0)]*len(df2score))
        df2score.insert(len(df2score.columns),refcount_column,[0]*len(df2score))
        df2score.insert(len(df2score.columns),linked_count_column,[0]*len(df2score))
        df2score.insert(len(df2score.columns),concept_size_column,[totalGVcount]*len(df2score))
        
        for i in df2score.index:
          row_indication_dbids = set(df2score.at[i,self.__temp_id_col__])
          row_indications = set(self.Graph.psobj_with_ids(row_indication_dbids))
          GVscore = 0.0
          rowGVs_count = 0
          refcount = 0
          if isinstance(self.GVs2DiseaseGraph,ResnetGraph):
            rowGVs = list(self.GVs2DiseaseGraph.get_neighbors(row_indications,self.__GVs__))
            rowGVs_count = len(rowGVs)
            if len(rowGVs) > 0:
              GVnames = [g.name() for g in rowGVs]
              df2score.at[i,self.__colname4GV__] = ';'.join(GVnames)
              gvlinkcounter += 1
              gv_disease_subgraph = self.GVs2DiseaseGraph.get_subgraph(list(row_indications),rowGVs)
              if self.targets_have_weights:
                # GV-disease associations are non-directional, therfore GV may be a target or regulator in gv_disease_subgraph
                gv_disease_subgraph.add_node_weight2ref(regurn2weight,regurn2weight)
                subgraph_refs = gv_disease_subgraph.load_references()
                ref_weights = [r.get_weight('nodeweight') for r in subgraph_refs]
                GVscore = float(sum(ref_weights))
                refcount =  len(subgraph_refs)
              else:
                subgraph_refs = gv_disease_subgraph.load_references()
                GVscore = len(subgraph_refs)
                refcount =  len(subgraph_refs)
      
              df2score.at[i,weighted_refcount_column] = GVscore
              df2score.at[i,refcount_column] = refcount
              if support is not None and refcount > 0:
                self._add_support_cell(support,refcount_column,[g.name() for g in self.__GVs__],df2score.at[i,'URN'],gv_disease_subgraph)
              df2score.at[i,linked_count_column] = rowGVs_count
        
        df2score.set_rank(weighted_refcount_column)
        print('Found %d indications linked to %d GVs in %s worksheet with %d indications' 
              % (gvlinkcounter, len(self.__GVs__), df2score._name_, len(df2score)))


  def _drug_connect_params(self,direct_modulators:bool,score_antagonists:bool):
      '''
      Return
      ------
      how2connect parameters to score substances having desired drug affect on the targets 
      '''
      if score_antagonists:
      # most common case when targets must be inhibited
          if direct_modulators:
              effect_on_indication = 'negative'
              drug_class = 'direct antagonists'         
              concepts = self.__DirectAntagonists
          else:
              effect_on_indication = 'negative'
              drug_class = 'indirect antagonists'             
              concepts = self.__IndirectAntagonists
      else:
      # case if drug are agonists
          if direct_modulators:
              effect_on_indication = 'positive'
              drug_class = 'direct agonists'
              concepts = self.__DirectAgonists
          else:
              effect_on_indication = 'positive'
              drug_class = 'indirect agonists'
              concepts = self.__IndirectAgonists

      return effect_on_indication, drug_class, concepts


  def _drug_tox_params(self,direct_modulators:bool,score_antagonists:bool):
      '''
      Return
      ------
      how2connect parameters to score substances synergizing with target action on indication\n
      i.e. molecules having effect opposite to desired drug affect on targets
      '''
      if score_antagonists:
      # most common case when targets must be inhibited
          if direct_modulators:
              effect_on_indication = 'positive'
              drug_class = 'direct agonists'
              concepts = self.__DirectAgonists
          else:
              effect_on_indication = 'positive'
              drug_class = 'indirect agonists'
              concepts = self.__IndirectAgonists
      else:
      # case if drug are agonists
          if direct_modulators:
              effect_on_indication = 'negative'
              drug_class = 'direct antagonists'             
              concepts = self.__DirectAntagonists
          else:
              effect_on_indication = 'negative'
              drug_class = 'indirect antagonists'             
              concepts = self.__IndirectAntagonists

      return effect_on_indication, drug_class, concepts


  def _link_task(self,concept:str,concepts:list[PSObject],kwargs:dict,base_df:df,keep_graph:bool=True,want_support:bool=False,row_uids=()):
    '''
    ONE link of the rows of base_df to a concept, run by a worker thread of semscore4.
    Reads self and base_df, writes nothing that is shared: it works in its own task session (own connection settings,
    no writes to self.Graph) and returns (held, {column name: pd.Series}, support, linked row count) for the caller to merge.
    The connection graph of a big concept (hundreds of thousands of relations with references) is not kept until all links are done:
    what the caller needs from it is taken here - the supporting relations of the cells (support, in a dict of its own,
    merged by the caller in the order of the steps), the number of linked rows and, if the relations are not added to self.Graph
    (keep_graph False), only the (regulator, target, relation URN) of its edges for the annotation. held is the graph itself if keep_graph.
    '''
    session = self._task_session()
    how2connect = session.set_how2connect(**kwargs)
    connectionG, cols = session.link2concept_cols(concept,concepts,base_df,how2connect)
    local_support = {}
    if want_support:
      self._collect_support(local_support,concept,concepts,connectionG,cols,base_df)
    linked_row_count = len(connectionG._get_nodes(row_uids))
    if keep_graph:
      held = connectionG
    else:
      held = [(ruid,tuid,rel.urn()) for ruid,tuid,rel in connectionG.edges.data('relation')]
    return held,cols,local_support,linked_row_count


  @staticmethod
  def _merge_support(support:dict,local:dict):
    '''adds the support of one link (collected into its own dict) to support, with the effect of calling _add_support_cell in the order of the links'''
    for col,names in local.get('concepts',{}).items():
      mine = support.setdefault('concepts',{}).setdefault(col,[])
      known = set(mine)
      for n in names:
        if n not in known:
          known.add(n)
          mine.append(n)
    for urn,v in local.get('rels',{}).items():
      support.setdefault('rels',{}).setdefault(urn,v)
    for uid,o in local.get('nodes',{}).items():
      support.setdefault('nodes',{}).setdefault(uid,o)
    for col,rows in local.get('cells',{}).items():
      support.setdefault('cells',{}).setdefault(col,{}).update(rows)


  def semscore4(self,targets:list[PSObject],with_effect_on_indication:str,with_partners:list[PSObject],in_df:df,
                graph_updates:list=None,support:dict=None):
    """
    input:
      with_effect_on_indication: required Effect sign between target and Indication
      with_effect_on_indication = 'positive' to score antagonists
      with_effect_on_indication = 'negative' to score agonists
      graph_updates: None - relations found are added to self.Graph (and annotated) here, at the end;
        a list - [(connection graph, concept name, add to self.Graph)] is appended to it and self.Graph is NOT touched,
        so that the caller can run several semscore4 in parallel and apply the updates in a fixed order
      support: None or a dict that receives, for every RefCount column, the concepts it was calculated for and, for every
        row (by URN), the relations supporting the cell (see _collect_support)

    output:
      adds Refcount score columns "in_worksheet" from self.raw_data

    The links of the rows to the concepts do not depend on each other: they run in parallel (self.max_workers threads) and
    return pd.Series. The Series are added to the dataframe afterwards, in the order of the steps below, together with
    their ranks, so that the result is the same as when the steps run one after another.
    """
    my_df = in_df.dfcopy()
    booster_reltypes = ['Regulation','Biomarker','GeneticChange','QuantitativeChange','StateChange','FunctionalAssociation']

    t_n = self.target_names_str()
    target_in_header = t_n if len(t_n) < 45 else 'targets'
    if target_in_header == 'targets':
          concept = 'Regulated by ' + target_in_header
    elif with_effect_on_indication == 'positive':
        concept = 'Activated by '+target_in_header
    else:
        concept = 'Inhibited by '+target_in_header

    my_df_uids = ResnetGraph.uids(my_df.Entities4df['Name'])
    score4antagonists = True if with_effect_on_indication == 'positive' else False

    def weights(prop:str)->dict:
      return {'nodeweight_prop': prop} if self.targets_have_weights else {}

    # ---- the steps, in the order in which they used to run one after another ----
    # link step: {'concept','concepts','kwargs','adds2graph','after'}; 'after'(linked_row_count) runs when the step is merged
    # {'gv':True} step: self.score_GVs(my_df) between the links
    steps = []

    def link_step(concept:str,concepts:list[PSObject],kwargs:dict,adds2graph:bool,after):
      steps.append({'concept':concept,'concepts':concepts,'kwargs':kwargs,'adds2graph':adds2graph,'after':after})

    def rank_and_print(concept:str,message):
      def after(linked_row_count:int):
        if linked_row_count:
          self.set_rank4(concept,my_df)
        print(message(linked_row_count))
      return after

    kwargs = {'connect_by_rels' : ['Regulation'],
              'with_effects' : [with_effect_on_indication],
              'boost_by_reltypes' : booster_reltypes
              }
    kwargs.update(weights('regulator weight'))
    def after_regulated(linked_row_count:int):
      if linked_row_count:
        self.set_rank4(concept_regulated,my_df)
      print(f'{linked_row_count} indications are {with_effect_on_indication}ly regulated by {t_n}')
      self.nodeweight_prop = ''
    concept_regulated = concept
    link_step(concept,targets,kwargs,True,after_regulated)
    steps.append({'gv':True})

    link_effect, drug_class, direct_drug_concepts = self._drug_connect_params(direct_modulators=True,score_antagonists=score4antagonists)
    concept = target_in_header+' '+drug_class
    if direct_drug_concepts:
      # references suggesting that known drugs for the target as treatments for indication
      # (the concept name of the clinical trial link is the same as of the Regulation link below: the second link
      # only overwrites the rows it links, see SemanticSearch.add_cols)
      
      link_step(concept,direct_drug_concepts,{'connect_by_rels':['ClinicalTrial'],**weights('regulator weight')},True,
                rank_and_print(concept,lambda n,t_n=t_n,drug_class=drug_class: f'Linked {n} clinical trial indictions for {t_n} {drug_class}'))
      kwargs = {'connect_by_rels':['Regulation'],
            'with_effects' : [link_effect],
            'boost_by_reltypes' :['Regulation','FunctionalAssociation']
            }
      link_step(concept,direct_drug_concepts,kwargs,True,
                rank_and_print(concept,lambda n,t_n=t_n,drug_class=drug_class: f'Linked {n} indications for {t_n} {drug_class}'))
    else:
      print(f'No {concept} were found')

    #references reporting target agonists exacerbating indication or causing indication as adverse events
    link_effect, drug_class, tox_concepts = self._drug_tox_params(direct_modulators=True,score_antagonists=score4antagonists)
    concept = target_in_header+' '+drug_class
    if tox_concepts:  
      kwargs = {'connect_by_rels':['Regulation'],
            'with_effects' : [link_effect],
            'boost_by_reltypes' :['Regulation','FunctionalAssociation']
            }
      def after_tox(linked_row_count:int,concept=concept,t_n=t_n,drug_class=drug_class,had_drug_concepts=bool(direct_drug_concepts)):
        if linked_row_count:
          max_rank = my_df.max_colrank()
          if not had_drug_concepts:
            max_rank += 1 # advancing max_rank only if drug_connect_concepts were empty, otherwise they have the same max_rank
          self.set_rank4(concept,my_df,max_rank)
        print(f'Linked {linked_row_count} indications as toxicities for {t_n} {drug_class}')
      link_step(concept,tox_concepts,kwargs,True,after_tox)
    else:
      print(f'No {concept} were found')

    #references where target expression or activity changes in the indication
    if target_in_header == 'targets':
        indication_types = ','.join(self.params['indication_types'])
        concept = target_in_header + f' changes in {indication_types}'
    elif with_effect_on_indication == 'positive':
      concept = target_in_header+' is upregulated'
    else:
      concept = target_in_header+' is downregulated'

    # indications that could not be connected in "Regulated by" are considered here
    kwargs = {'connect_by_rels':['QuantitativeChange'],
              'with_effects' : [with_effect_on_indication],
              'boost_by_reltypes' : ['Biomarker','StateChange','FunctionalAssociation'],
              }
    kwargs.update(weights('target weight'))
    def after_changes(linked_row_count:int,concept=concept):
      if linked_row_count:
        self.set_rank4(concept,my_df)
      print(f'{linked_row_count} indications {with_effect_on_indication}ly regulate {t_n}')
      self.nodeweight_prop = ''
    link_step(concept,targets,kwargs,True,after_changes)

    #references suggesting target partners as targets for indication
    if with_partners:
      concept = f'{target_in_header} partners'
      kwargs = {'connect_by_rels':['Regulation'],
            'with_effects' : [with_effect_on_indication],
            'boost_by_reltypes' : ['Regulation','FunctionalAssociation']
            }
      kwargs.update(weights('regulator weight'))
      def after_partners(linked_row_count:int,concept=concept,n_partners=len(with_partners)):
        if linked_row_count:
          self.set_rank4(concept,my_df)
        print('Linked %d indications for %d %s partners' % (linked_row_count,n_partners,t_n))
        self.nodeweight_prop = ''
      link_step(concept,with_partners,kwargs,True,after_partners)

    # references reporting that cells producing the target linked to indication
    # only used if taregts are secretred ligands
    if hasattr(self, '__targets__secretingCells'):
      concept = f'{target_in_header} secreting cells'
      kwargs = {'connect_by_rels':['Regulation'],
            'with_effects' : [with_effect_on_indication],
            'boost_by_reltypes' : ['Regulation','FunctionalAssociation']
            }
      kwargs.update(weights('regulator weight'))
      cells = self.__targets__secretingCells
      link_step(concept,cells,kwargs,True,
                rank_and_print(concept,lambda n,t_n=t_n,cells=cells: f'Liked {n} indications linked {len(cells)} cells producing {t_n}'))

    # references suggesting that known drugs for the target as treatments for indication
    # (the links below are done in sessions that do not add their relations to self.Graph)
    link_effect, drug_class, drug_connect_concepts = self._drug_connect_params(direct_modulators=False,
                                                                  score_antagonists=score4antagonists)
    if drug_connect_concepts:
      concept = target_in_header+' '+drug_class+' clin. trials'
      kwargs = {'connect_by_rels':['ClinicalTrial'],**weights('regulator weight')}
      link_step(concept,drug_connect_concepts,kwargs,False,
                rank_and_print(concept,lambda n,t_n=t_n,drug_class=drug_class: f'Linked {n} clinical trial indications for {t_n} {drug_class}'))

      concept = target_in_header+' '+drug_class
      kwargs = {'connect_by_rels':['Regulation'],
            'with_effects' : [link_effect],
            'boost_by_reltypes' : ['Regulation'] # boosting with unknown effect Regulation
            }
      kwargs.update(weights('regulator weight'))
      link_step(concept,drug_connect_concepts,kwargs,False,
                rank_and_print(concept,lambda n,t_n=t_n,drug_class=drug_class: 'Linked %d indications for %s %s' % (n,t_n,drug_class)))

    #references reporting target agonists exacerbating indication or causing indication as adverse events
    link_effect, drug_class, concepts = self._drug_tox_params(direct_modulators=False,
                                                                score_antagonists=score4antagonists)
    if concepts:
      concept = target_in_header+' '+drug_class
      kwargs = {'connect_by_rels':['Regulation'],
            'with_effects' : [link_effect],
            'boost_by_reltypes' : ['Regulation'] # boosting with unknown effect Regulation
            }
      kwargs.update(weights('regulator weight'))
      def after_indirect_tox(linked_row_count:int,concept=concept,drug_class=drug_class,had_drug_concepts=bool(drug_connect_concepts)):
        if linked_row_count:
          max_colrank = my_df.max_colrank()
          if not had_drug_concepts:
            max_colrank += 1 # advancing max_rank only if drug_connect_concepts were empty, otherwise they have the same max_rank
          self.set_rank4(concept,my_df,max_colrank)
        print('Linked %d indications as toxicities for %s %s' % (linked_row_count,t_n,drug_class))
      link_step(concept,concepts,kwargs,False,after_indirect_tox)

    #references linking target pathways to indication
    if hasattr(self, 'PathwayComponents'):
      concept = target_in_header + ' pathway components'
      kwargs = {'connect_by_rels':['Regulation'],
            'with_effects' : [with_effect_on_indication],
            'boost_by_reltypes' : ['Regulation'],  # boosting with unknown effect Regulation
            'step' : 50
            }
      link_step(concept,list(self.PathwayComponents),kwargs,False,
                rank_and_print(concept,lambda n,t_n=t_n: 'Linked %d indications to %s pathway components' % (n,t_n)))

    # ---- 1. the links run in parallel, each returns its own connection graph and Series ----
    # (they all read the same input rows: a link never used the columns added by the previous links)
    link_steps = [s for s in steps if 'gv' not in s]
    base_df = my_df.dfcopy()
    results = run_parallel([(lambda s=s: self._link_task(s['concept'],s['concepts'],s['kwargs'],base_df,s['adds2graph'],support is not None,my_df_uids))
                            for s in link_steps],self.max_workers,'link2concept')
    result_of = {id(s):r for s,r in zip(link_steps,results)}
    del results

    # ---- 2. merged one after another, in the original order ----
    for step in steps:
      if 'gv' in step:
        self.score_GVs(my_df,support)
        continue
      connectionG, cols, local_support, linked_row_count = result_of.pop(id(step))   # popped: its memory is freed as soon as it is merged
      self.add_cols(my_df,cols)
      if support is not None:
        self._merge_support(support,local_support)
      if graph_updates is None:
        if step['adds2graph']:
          self._add2graph(connectionG)
        self._annotate_held(connectionG,step['concept'])
      else:
        graph_updates.append((connectionG,step['concept'],step['adds2graph']))
      del connectionG
      step['after'](linked_row_count)

    return my_df


  def __semscore4(self,with_effect_on_indication:str,graph_updates:list=None,support:dict=None):
    '''
    Computes semantic scores for indications based on the effect on the target.
    Does not write to self (it can run in parallel with its twin): the caller stores the result in self.raw_data
    Args:
        with_effect_on_indication (str): 'positive' for antagonists, 'negative' for agonists.
        graph_updates, support: see semscore4

    Returns:
        (name of the raw_data worksheet, DataFrame with semantic scores) or (name, None) if there is nothing to score
    '''
    assert with_effect_on_indication in ['positive','negative'], 'with_effect_on_indication must be "positive" or "negative"'
    targets = self.__targets__
    with_partners = self.__partners__
    df_name = RAWDF4ANTAGONISTS if with_effect_on_indication == 'positive' else RAWDF4AGONISTS
    my_df = self.raw_data.get(df_name)
    if my_df is None:
      return df_name,None
    return df_name,self.semscore4(targets,with_effect_on_indication,with_partners,my_df,graph_updates,support)



################ REPORT MAKING REPORT ######################### REPORT MAKING REPORT ##################
  def init_semantic_search(self):
      '''
      Loads:
          RAWDF4ANTAGONISTS and/or RAWDF4AGONISTS worksheets to raw_data
      The children of the antagonist and agonist indications are fetched in parallel (database work),
      the dataframes are made one after another in the main thread
      '''
      print('\n\nInitializing semantic search')
      t_n = self.target_names_str()

      jobs = [] # (raw_data name, indications, what is scored)
      if self.__indications4antagonists__:
        jobs.append((RAWDF4ANTAGONISTS,list(self.__indications4antagonists__),'antagonists'))
      if self.__indications4agonists__:
        jobs.append((RAWDF4AGONISTS,list(self.__indications4agonists__),'agonists'))

      def load_children(indications:list[PSObject],copy_objects:bool):
        # the same indication can be in both lists: the tasks work on their own copies of the objects
        # because loading children writes the CHILDS property into them
        objs = [PSObject(o) for o in indications] if copy_objects else indications
        return self.neo4j._load_children_(objs,max_childs=self.max_ontology_parent)

      loaded = run_parallel([(lambda ind=ind,i=i: load_children(ind,i > 0)) for i,(_,ind,_) in enumerate(jobs)],
                            self.max_workers,'load children')
      for (df_name,indications,scored),entities in zip(jobs,loaded):
        indication_df = self.loaded2df(entities,len(indications),max_childs=self.max_ontology_parent)
        indication_df._name_ = df_name
        self.add2raw(indication_df)
        print(f'Will score {len(indication_df)} indications for {t_n} {scored}')

      if jobs:
          return True
      else:
          print (f'No indications found for {t_n}')
          print('Try ranking predicted indications')
          return False


  def raw2report(self):
    '''
    output:
      normalized copies of worksheets from raw_data are moved to report_pandas
      raw_data[ws4ind],raw_data[ws4tox], report_pandas[ws4ind],report_pandas[ws4tox]
    '''
    empty_cols2drop = list(self.params.get('drop_empty_columns_from_report',[]))
    # at this point raw_data has RAWDF4ANTAGONISTS and RAWDF4AGONISTS worksheets
    # we need to know which worksheet is for indications and which for toxicities based on self.params['mode_of_action']
    ws4ind, ws4tox = self.ws_names()
    if self.__moa() == ANTAGONIST:
      df4ind = self.raw_data.get(RAWDF4ANTAGONISTS,df())
      df4tox = self.raw_data.get(RAWDF4AGONISTS,df())
    else:
      df4ind = self.raw_data.get(RAWDF4AGONISTS,df())
      df4tox = self.raw_data.get(RAWDF4ANTAGONISTS,df())
        
    if not df4ind.empty:
      count_df = self.make_count_df(df4ind,ws4ind)
      self.add2raw(count_df)
      add_pvalue = True if len(count_df) > 100 else False
      self.normalize(ws4ind,ws4ind,drop_empty_columns=empty_cols2drop,add_pvalue=add_pvalue)
      self.report_pandas[ws4ind].tab_format['tab_color'] = 'blue'

    if not df4tox.empty:
      count_df = self.make_count_df(df4tox,ws4tox)
      self.add2raw(count_df)
      add_pvalue = True if len(count_df) > 100 else False
      self.normalize(ws4tox,ws4tox,drop_empty_columns=empty_cols2drop,add_pvalue=add_pvalue)
      self.report_pandas[ws4tox].tab_format['tab_color'] = 'red'
    return


  def perform_semantic_search(self):
    '''
    output:
      raw_data[ws4ind],raw_data[ws4tox], report_pandas[ws4ind],report_pandas[ws4tox]
    Antagonists and agonists are scored in parallel (self.max_workers threads). The two runs write nothing shared:
    their results and the relations they found are put into self.raw_data and self.Graph here, antagonists first
    '''
    start = time.time()
    effects = ('positive','negative') # positive: scores antagonists, negative: scores agonists
    graph_updates = {effect:[] for effect in effects}
    supports = {effect:{} for effect in effects}
    results = run_parallel([(lambda effect=effect: self.__semscore4(effect,graph_updates[effect],supports[effect])) for effect in effects],
                           self.max_workers,'semscore')
    self.support = {}  # {raw_data worksheet name: support dict of semscore4}
    for effect,(df_name,scored_df) in zip(effects,results):
      if scored_df is not None:
        self.raw_data[df_name] = scored_df
        self.support[df_name] = supports[effect]
    for effect in effects:
      for connectionG,concept,adds2graph in graph_updates[effect]:
        if adds2graph:
          self._add2graph(connectionG)
        self._annotate_held(connectionG,concept)
    self.raw2report()
    self.add_target_columns()
    print(f'TargetIndications semantic search is finished in {execution_time(start)}')
    return
  


  def other_effects(self)->ResnetGraph:
    # need to be called after ranking to subtract self.all_entity_ids
    print('Finding indication linked with unknown effect to %s' % self.target_names_str())
    indication_types = self.params['indication_types']

    # Find indications linked to the target with Effect property
    to_return = self.neo4j.neighborhood(self.__targets__, indication_types, {OBJECT_TYPE:['Regulation', 'QuantitativeChange'], EFFECT:['unknown','_','']})
    to_return = to_return.compose(self.neo4j.neighborhood(self.__targets__, indication_types, {OBJECT_TYPE:['Biomarker','StateChange','GeneticChange']}))
    to_return = to_return.compose(self.neo4j.neighborhood(self.__GVs__, indication_types, {OBJECT_TYPE:['FunctionalAssociation']}))

    if to_return:
      ranked_indication_ids = ResnetGraph.uids(self._my_indications())
      to_return.remove_nodes_from(ranked_indication_ids) # now delete indications with known effect
      indications = to_return.psobjs_with(only_with_values=self.params['indication_types'])
      print('Found %d new indications linked to %s with unknown effect' % (len(indications),self.target_names_str()))
      
    return to_return


  def support_df_names(self)->dict[str,str]:
    '''
    output:
      {report worksheet name: name of the raw_data worksheet it was made from} - the same assignment as in raw2report
    '''
    ws4ind, ws4tox = self.ws_names()
    if self.__moa() == ANTAGONIST:
      return {ws4ind:RAWDF4ANTAGONISTS, ws4tox:RAWDF4AGONISTS}
    return {ws4ind:RAWDF4AGONISTS, ws4tox:RAWDF4ANTAGONISTS}


  def _add_support_cell(self,support:dict,refcount_col:str,concept_names:list[str],row_urn:str,row_subgraph:ResnetGraph):
    '''
    support = {'concepts':{RefCount column: [names of the concepts the column was calculated for]},
               'cells':{RefCount column: {URN of the row entity: [URNs of the relations supporting the cell]}},
               'rels':{relation URN: (regulator uid, target uid, PSRelation)},
               'nodes':{node uid: PSObject}}
    A later link to the same column (same concept name) adds its concepts and replaces the cells it has relations for,
    the same as SemanticSearch.add_cols does with the numbers.
    '''
    names = support.setdefault('concepts',{}).setdefault(refcount_col,[])
    known = set(names)
    for n in concept_names:
      if n not in known:
        known.add(n)
        names.append(n)
    cell_rels = []
    for ruid,tuid,rel in row_subgraph.edges.data('relation'):
      urn = rel.urn()
      if not urn:
        continue
      cell_rels.append(urn)
      if urn not in support.setdefault('rels',{}):
        support['rels'][urn] = (ruid,tuid,rel)
        nodes = support.setdefault('nodes',{})
        nodes.setdefault(ruid,row_subgraph._psobj(ruid))
        nodes.setdefault(tuid,row_subgraph._psobj(tuid))
    if cell_rels and row_urn:
      support.setdefault('cells',{}).setdefault(refcount_col,{})[str(row_urn)] = sorted(set(cell_rels))


  def _collect_support(self,support:dict,concept:str,concepts:list[PSObject],connectionG:ResnetGraph,cols:dict,base_df:df):
    '''
    Records, for the "RefCount to {concept}" column just calculated by link2concept_cols, which concepts it used
    and which relations support each of its non-zero cells (the relations between the row entity with its
    children and the concepts, i.e. the ones whose references were counted)
    '''
    refcount_col = self._refcount_colname(concept)
    concept_names = [c.name() for c in concepts]
    self._add_support_cell(support,refcount_col,concept_names,'',ResnetGraph()) # registers the column and its concepts
    refcounts = cols.get(refcount_col)
    if refcounts is None or connectionG.number_of_edges() == 0:
      return
    for idx in base_df.index:
      if refcounts.at[idx] <= 0:
        continue
      row_ids = set(base_df.at[idx,self.__temp_id_col__])
      row_entities = connectionG.psobj_with_ids(row_ids,'URN')
      if not row_entities:
        continue
      row_subgraph = connectionG.get_subgraph(row_entities,concepts)
      self._add_support_cell(support,refcount_col,[],base_df.at[idx,'URN'],row_subgraph)


  @staticmethod
  def _support_graph(support:dict)->ResnetGraph:
    '''ResnetGraph with all relations of the support dict (None if there are none)'''
    rels = [r for _,_,r in support.get('rels',{}).values()] if support else []
    return ResnetGraph.from_rels(rels) if rels else None


  ID_PROPS = ('RelationID','RelationIDs','NodeID') # always written as text, see _json_props; same list as ID_PROPS in public/lib/graph-format.js (THE graph format)

  @staticmethod
  def _json_props(obj:dict,skip:tuple=())->dict:
    '''properties of a PSObject/PSRelation for the JSON of the app: scalars for single values, short lists otherwise'''
    props = {}
    for k,v in obj.items():
      if k in skip or not isinstance(k,str):
        continue
      vals = v if isinstance(v,(list,tuple,set)) else [v]
      vals = [x[:2000] if isinstance(x,str) else x for x in vals if isinstance(x,(str,int,float,bool)) and x == x]
      # RelationID and NodeID are 64-bit integers: always text, JavaScript numbers lose their last digits
      vals = [str(x) if (k in Indications4targets.ID_PROPS and isinstance(x,int)) or (isinstance(x,int) and abs(x) > 9007199254740991) else x for x in vals]
      if not vals:
        continue
      props[k] = vals[0] if len(vals) == 1 else vals[:200]
    return props


  def export_support(self,path:str)->dict:
    '''
    Writes the graph of all relations that support the RefCount cells of the report, together with the cell index:
      {"sheets":{report worksheet: {"snippets": snippets worksheet, "concepts":{RefCount column:[concept names]},
                                    "cells":{RefCount column:{row URN:[indexes in "edges"]}}}},
       "input":[ids of the nodes the ranking started from: targets, genetic variants, partners],
       "nodes":[{id,labels,properties}], "edges":[{id,type,startNodeId,endNodeId,properties}]}
    nodes and edges have the format of the graph of the App, so that a cell can be opened as a graph
    '''
    sheets,nodes_out,edges_out,node_ix,edge_ix = {},[],[],{},{}
    nodes_by_uid = {}
    for ws,df_name in self.support_df_names().items():
      support = getattr(self,'support',{}).get(df_name)
      if not support or ws not in self.report_pandas:
        continue
      for uid,node in support.get('nodes',{}).items():
        nodes_by_uid.setdefault(uid,node)
      cells_out = {}
      for col,row2rels in support.get('cells',{}).items():
        col_cells = {}
        for row_urn,rel_urns in row2rels.items():
          ixs = []
          for urn in rel_urns:
            if urn not in edge_ix:
              ruid,tuid,rel = support['rels'][urn]
              props = self._json_props(rel,skip=('Nodes',))
              props['URN'] = urn
              props[EFFECT] = rel.effect()
              edge_ix[urn] = len(edges_out)
              edges_out.append({'id':'e'+str(len(edges_out)),'type':rel.objtype(),'startNodeId':'n'+str(ruid),'endNodeId':'n'+str(tuid),
                                'properties':props})
            ixs.append(edge_ix[urn])
          col_cells[row_urn] = ixs
        cells_out[col] = col_cells
      sheets[ws] = {'snippets':ws[0:22]+'_snippets','concepts':support.get('concepts',{}),'cells':cells_out}
    input_ids = []   # the nodes the ranking started from (targets, their genetic variants, partners): "Show as graph" adds them to every cell
    for node in self.input_concepts():
      nodes_by_uid.setdefault(node.uid(),node)
      input_ids.append('n'+str(node.uid()))
    for uid,node in nodes_by_uid.items():
      props = self._json_props(node,skip=(OBJECT_TYPE,CHILDS))
      node_ix[uid] = len(nodes_out)
      nodes_out.append({'id':'n'+str(uid),'labels':[str(x) for x in node.get(OBJECT_TYPE,[]) if isinstance(x,str)] or ['Unknown'],'properties':props})
    export = {'sheets':sheets,'input':input_ids,'nodes':nodes_out,'edges':edges_out}
    with open(path,'w',encoding='utf-8') as f:
      json.dump(export,f,ensure_ascii=False,default=str,indent=2)
    print(f'Exported {len(nodes_out)} nodes and {len(edges_out)} relations supporting the RefCount cells to {os.path.basename(path)}')
    return export


  def _keep_indication_relations(self):
    '''
    puts the relations found by the indication search (targets, partners, biomarkers, GVs -> indications)
    into self.Graph, so that snippets4df and add_graph_bibliography see them even if link2concept does not re-fetch them
    '''
    self._add2graph(self._indication_relsG)
    gv_g = getattr(self,'GVs2DiseaseGraph',None)
    if isinstance(gv_g,ResnetGraph) and gv_g:
      self._add2graph(gv_g)
    self._indication_relsG = ResnetGraph() # now held by self.Graph; conflicts are already resolved


  def add_graph_bibliography(self,suffix=''):
    """
    adds:
      df with PS_BIBLIOGRAPHY-suffix name to self.report_pandas
    """
    focus_concepts = self.input_concepts()
    antagonistsG = self.Graph.get_subgraph(focus_concepts,self.__indications4antagonists__)
    agonistsG = self.Graph.get_subgraph(focus_concepts,self.__indications4agonists__)
    # relations from the indication search come from Neo4j with references still queued in Postgres
    pg = self.postgres()
    antagonistsG.load_references(postgres=pg)
    agonistsG.load_references(postgres=pg)
    ws_ind, ws_tox = self.ws_names()
    ind_refs = f'EBKGrefs4{ws_ind[:22]}'
    tox_refs = f'EBKGrefs4{ws_tox[:22]}'

    if self.__moa() == ANTAGONIST:
      refs4antagonist_df = antagonistsG.bibliography(ind_refs+suffix)
      refs4agonist_df = agonistsG.bibliography(tox_refs+suffix)
    else:
      refs4antagonist_df = antagonistsG.bibliography(tox_refs+suffix)
      refs4agonist_df = agonistsG.bibliography(ind_refs+suffix)
    
    self.add2report(refs4antagonist_df)
    self.add2report(refs4agonist_df)
    return


  def other_effects2df(self):
    '''
    Adds:
    __unknown_effect_indications__ worksheet to self.report_data with snippets for unknown effect indications
    '''
    other_effects_graph = self.other_effects()
    # the graph comes straight from Neo4j: its references are still queued in Postgres and must be attached to the relations
    other_effects_graph.load_references(postgres=self.postgres())
    print(f'other_effects graph: {other_effects_graph.number_of_nodes()} nodes, {other_effects_graph.number_of_edges()} edges')
    other_indications = other_effects_graph.snippets2df(df_name=UNKEFFECTDF)
    print(f'"{UNKEFFECTDF}" worksheet has {len(other_indications)} rows')
    self.add2report(other_indications)


  def __target_concepts(self):
    '''
      Returns list of all target concepts: targets, their GVs and partners.
    '''
    return list(self.__targets__) + list(self.__GVs__)+list(self.__partners__)


  def add_target_column(self,_2df:df,indication_col='Name'):
    '''
    Adds a column for target concepts to the given DataFrame.

    Args:
        _2df (df): DataFrame containing indication names.
        indication_col (str): Column name for indication names.

    Returns:
        pd.DataFrame: Updated DataFrame with columns:
          RELEVANT_CONCEPTS - List of relevant target concepts (targets, GVs, partners) names for each indication.
          TOTAL_REFCOUNT - Total number of references associated with the relevant target concepts for each indication.
    '''
    my_copy = _2df.dfcopy()
    my_copy[TOTAL_REFCOUNT] = pd.Series(dtype='int')
    my_copy[RELEVANT_CONCEPTS] = pd.Series(dtype='str')
    t2iG = ResnetGraph()
    for idx in my_copy.index:
      ind_name = str(_2df.at[idx,indication_col])
      indications = self.Graph._psobjs_with(ind_name)
      if indications:
        row_indications = list(indications)
        for i in indications:
          row_indications += i.childs()

        target_ref = list()
        all_refs = set()
        for target in self.__target_concepts():
          sub_graph = self.Graph.get_subgraph(row_indications,[target])
          t2i_refs = sub_graph.load_references()
          t2iG = t2iG.compose(sub_graph)
          if t2i_refs:
            target_ref.append(f'{target.name()} ({str(len(t2i_refs))})')
            all_refs.update(t2i_refs)
        if target_ref:
          my_copy.loc[idx,TOTAL_REFCOUNT] = len(all_refs)
          my_copy.loc[idx,RELEVANT_CONCEPTS] = ','.join(target_ref)
      else:
        assert(ind_name == 'WEIGHTS:'), 'Only WEIGHTS can be missing from the self.Graph'
    
    return my_copy,t2iG
  

  def snippets4df(self,_4df:df,g:ResnetGraph,dfname:str):
    '''
    input:
      _4df: df with column "Name" containing indication names
      uses self.Graph to map indications to their children in "Concept" or "Entity"
    output:
      df with columns: "Indication","Target","Concept","Entity",'Concept','Concept Type','Entity','Entity Type'},add_rel_props,add_ref_props,PS_CITATION_INDEX,"PMID","DOI",PUBYEAR,TITLE,"Snippets",\n
      where "Concept" contains graph regulators, "Entity" contains graph targets
    '''
    indication_names = _4df['Name'].to_list()
    if not g:
      g = self.Graph.neighborhood(self.Graph._psobjs_with(indication_names),self.__target_concepts())
  
    # must get indications from self.Graph here because only self.Graph nodes have children:
    name2indications,_ = self.Graph.get_prop2obj_dic('Name',indication_names)

    child2indication = defaultdict(set)
    for indications in name2indications.values():
      for indication in indications:
        for child in indication.childs():
          if child: # child can be empty PSObject for large ontology groups
            child_name = child.name()
            if child_name not in name2indications:
              child2indication[child_name].add(indication)

    name2indications.update({k:list(v) for k,v in child2indication.items()})

    g = g.curate()
    snippets_df = g.snippets2df(dfname)
    # finding indication in Concept and Entity columns:
    missed_count = 0
    for idx in snippets_df.index:
      concept = snippets_df.at[idx,'Concept']
      entity = snippets_df.at[idx,'Entity']

      if concept in name2indications:
        disease_name = concept 
        target_name = entity
      elif entity in name2indications:
        disease_name = entity
        target_name = concept
      else:
        #print(f'Neither "{concept}" nor "{entity}" found in self.Graph for {dfname}')
        missed_count += 1
        continue # skip if neither concept nor entity is in name2indications. This can be if cooccurence is not in the self.Graph
        
      snippets_df.at[idx,'Target'] = target_name
      indications = name2indications[disease_name]
      #must use .at here because .loc assigns list aligned with selected columns
      if indications:
        snippets_df.at[idx,'Indication'] = ','.join(set(ResnetGraph.names(indications)))
      else:
        snippets_df.at[idx,'Indication'] = disease_name
        print(f'No indication objects found in input for {disease_name}')
    if missed_count:
      print(f'Missed {missed_count} rows in {dfname} where neither Concept nor Entity was found in self.Graph')

    exploded_snippets_pd = snippets_df.explode('Indication',ignore_index=True)
    exploded_snippets_df = df.from_pd(exploded_snippets_pd,snippets_df._name_)
    exploded_snippets_df.copy_format(snippets_df)
    column_count = len(exploded_snippets_df.columns)
    exploded_snippets_df = exploded_snippets_df.move_cols(
        {'Indication':0,'Target':1,'Concept':column_count-2,'Entity':column_count-1})
    return exploded_snippets_df


  def add_target_columns(self):
    ''' 
      Adds columns to all report worksheets:
      RELEVANT_CONCEPTS - List of relevant target concepts (targets, GVs, partners) names for each indication.
      TOTAL_REFCOUNT - Total number of references associated with the relevant target concepts for each indication.
    '''
    df_of_ws = self.support_df_names()
    partnersG = getattr(self,'_partnersG',None)
    if partnersG: # relations come from Neo4j: attach their references (queued in Postgres)
      partnersG.load_references(postgres=self.postgres())
    for ws in self.ws_names():
      if ws in self.report_pandas.keys():
        self.report_pandas[ws],_t2iG = self.add_target_column(self.report_pandas[ws])
        # the snippets of every RefCount cell: the relations behind all columns, not only target-indication relations
        support_graph = self._support_graph(self.support.get(df_of_ws[ws],{})) if hasattr(self,'support') else None
        if support_graph:
          _t2iG = _t2iG.compose(support_graph)
        if partnersG:
          _t2iG = _t2iG.compose(partnersG)
        if _t2iG:
          snippets_ws = ws[0:22]+'_snippets'
          snippets_df = self.snippets4df(self.report_pandas[ws],_t2iG,snippets_ws)
          self.add2report(snippets_df)
    return


  def make_report(self):
    start_time = time.time()
    self.find_indications()
    if not self.params.get('debug', False):
      self.modulators_effects()
      #self.get_pathway_components(self.activated_targets|self.inhibited_targets,self.activated_partners|self.inhibited_partners)
    self.resolve_conflict_indications()
    self._keep_indication_relations()
    
    if self.init_semantic_search():
      ex = ThreadPoolExecutor(thread_name_prefix='ETMother')
      other_effects_future = ex.submit(self.other_effects2df)
      
      self.perform_semantic_search()
      if self.params.get('add_bibliography',True): # the dialog's "Add bibliography" checkbox
        self.add_graph_bibliography()
      other_effects_future.result()
      print(f'{self.target_names()} repurposing is done in {execution_time(start_time)}')
    else:
        print('Failed to initialize semantic search for Indications4targets')
    return self.report_pandas


def runIndications4targets(APIconfig: dict, targets_config: dict, support_file:str='')->dict[str,df]:
    '''
    support_file: if given, the graph of the relations behind the RefCount cells is written there (see export_support)
    '''
    ti = Indications4targets(APIconfig, **targets_config)
    report = ti.make_report()
    if support_file:
        try:
            ti.export_support(support_file)
        except Exception as e:
            print(f'The graph supporting the results was not exported: {type(e).__name__}: {e}')
    return report
