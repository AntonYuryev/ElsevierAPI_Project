import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ResnetGraph.ElsevierAPI.api.MedscanAPI.medscan import MedScan


class MarkupTextTests(unittest.TestCase):
    def setUp(self):
        self.medscan = MedScan.__new__(MedScan)
        self.medscan.medscan_dir = 'medscan'
        self.medscan.user_dir = 'user_dict'
        self.medscan.license = 'license'
        self.medscan.organism = 'Mammal'

    def test_writes_text_for_subprocess_and_removes_file(self):
        text = 'Protein α\r\nanother line'
        paths = []

        def run(cmd, capture_output):
            self.assertTrue(capture_output)
            self.assertTrue(cmd[-1].startswith('digtext:'))
            path = cmd[-1][len('digtext:'):]
            paths.append(path)
            with open(path, 'rb') as temp_file:
                self.assertEqual(temp_file.read(), text.encode('utf-8'))
            return SimpleNamespace(returncode=0, stdout=b'markup', stderr=b'')

        with patch('ResnetGraph.ElsevierAPI.api.MedscanAPI.medscan.subprocess.run', side_effect=run):
            self.assertEqual(self.medscan.markup_text(text), 'markup')
        self.assertFalse(os.path.exists(paths[0]))

    def test_removes_file_when_command_fails(self):
        paths = []

        def run(cmd, capture_output):
            paths.append(cmd[-1][len('digtext:'):])
            self.assertTrue(os.path.isfile(paths[0]))
            return SimpleNamespace(returncode=1, stdout=b'', stderr=b'failure')

        with patch('ResnetGraph.ElsevierAPI.api.MedscanAPI.medscan.subprocess.run', side_effect=run):
            with self.assertRaisesRegex(RuntimeError, 'failure'):
                self.medscan.markup_text('input')
        self.assertFalse(os.path.exists(paths[0]))


if __name__ == '__main__':
    unittest.main()
