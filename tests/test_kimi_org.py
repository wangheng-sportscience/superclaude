import json

from company import org, paths
from tests.helpers import Case


class TestKimiOrg(Case):
    def config(self, uuid):
        paths.claude_config().write_text(json.dumps({'oauthAccount': {
            'organizationUuid': uuid, 'organizationName': '组织' + uuid,
            'organizationType': 'claude_max'}}), encoding='utf-8')

    def test_cached_non_object_is_blank(self):
        paths.cache_dir().mkdir(parents=True, exist_ok=True)
        paths.org_state_file().write_text('[]', encoding='utf-8')
        self.assertEqual(org.cached(), {'uuid': None, 'name': '', 'type': '', 'switched_at': None, 'orgs': {}})

    def test_malformed_limit_pair_becomes_two_empty_values(self):
        self.config('org-a')
        state = org.observe(100, {'five': '坏', 'week': [1], 'age': 10, 'mtime': 90})
        self.assertEqual(state['orgs']['org-a']['five'], [None, None])
        self.assertEqual(state['orgs']['org-a']['week'], [None, None])

    def test_usage_at_exact_switch_instant_is_not_recorded_under_new_org(self):
        self.config('org-a')
        org.observe(100, {'five': (10, 1000), 'week': (20, 2000), 'age': 10, 'mtime': 90})
        self.config('org-b')
        org.observe(200, {'five': (0, 1000), 'week': (0, 2000), 'age': 10, 'mtime': 150})
        state = org.observe(210, {'five': (99, 3000), 'week': (98, 4000), 'age': 10, 'mtime': 200})
        self.assertEqual(state['orgs']['org-b']['five'], [None, None])
        self.assertIsNone(state['orgs']['org-b']['seen_at'])
