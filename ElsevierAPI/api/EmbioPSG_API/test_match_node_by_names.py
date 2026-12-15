import unittest

from ResnetGraph.ElsevierAPI.api.EmbioPSG_API.cypher import Cypher
from ResnetGraph.ElsevierAPI.api.EmbioPSG_API.PSnx2Neo4j import neo4j_nx
from ResnetGraph.ElsevierAPI.api.ResnetAPI.NetworkxObjects import CONNECTIVITY


class Node:
    def __init__(self, value):
        self.value = value
        self.properties = {}

    def update_with_value(self, key, value):
        self.properties[key] = value


class FakeNeo4j:
    def __init__(self, records):
        self.records = records

    def run_cypher(self, cypher, params):
        return self.records, params['request_name']

    def _neo4j_nx__record2psobj(self, record):
        return Node(record)


class MatchNodeByNamesTests(unittest.TestCase):
    def test_query_returns_input_name_and_node(self):
        names = ['BRCA1', 'alias']
        query, params = Cypher.match_node_by_names(names, 'Protein', 'n')
        self.assertIn('RETURN row AS matched_name, matched_node AS n', query)
        self.assertTrue(query.endswith('RETURN matched_name, n'))
        self.assertIn('WHERE size(name_matches) = 0', query)
        self.assertIn('toLower(row) IN [x IN alias_match.Alias | toLower(x)]', query)
        self.assertEqual(params, {'batch': names})

    def test_connectivity_follows_name_and_node(self):
        query, _ = Cypher.match_node_by_names(['alias'], with_connectivity=True)
        self.assertTrue(query.endswith(f'RETURN matched_name, a, COUNT{{(a)-[]-()}} AS {CONNECTIVITY}'))

    def test_node_list_caller_handles_both_record_shapes(self):
        for with_connectivity in (False, True):
            with self.subTest(with_connectivity=with_connectivity):
                record = ('alias', 'node', 7) if with_connectivity else ('alias', 'node')
                nodes = neo4j_nx.find_nodes_by_names(FakeNeo4j([record]), ['alias'], with_connectivity=with_connectivity)
                self.assertEqual([node.value for node in nodes], ['node'])
                if with_connectivity:
                    self.assertEqual(nodes[0].properties[CONNECTIVITY], 7)


if __name__ == '__main__':
    unittest.main()
