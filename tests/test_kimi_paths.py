import os
from unittest import mock

from company import paths
from tests.helpers import REPO, Case


class TestKimiPaths(Case):
    def test_repo_comes_from_module_location(self):
        self.assertEqual(paths.repo(), REPO)

    def test_paiban_url_removes_all_trailing_slashes(self):
        with mock.patch.dict(os.environ, {'COMPANY_PAIBAN_URL': 'https://paiban.test///'}):
            self.assertEqual(paths.paiban_url(), 'https://paiban.test')

    def test_starting_file_is_deterministic_and_distinguishes_fullwidth_slash(self):
        first = paths.starting_file('部门/甲')
        self.assertEqual(first, paths.starting_file('部门/甲'))
        self.assertNotEqual(first, paths.starting_file('部门／甲'))
        self.assertEqual(first.parent, paths.cache_dir() / 'starting')
        self.assertEqual(first.suffix, '.json')
