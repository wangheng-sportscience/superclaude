import json

from company import paths, render
from tests.helpers import Case

NOW = render._utc('2026-11-18T13:55:27Z')


class TestKimiRender(Case):
    def test_fullwidth_character_is_never_split_at_odd_width(self):
        self.assertEqual(render.clip('中a', 1), '')
        self.assertEqual(render.clip('中a', 2), '中')
        self.assertEqual(render.clip('中a', 3), '中a')

    def test_level_thresholds_are_exact(self):
        self.assertEqual([render._level(pct) for pct in (59, 60, 84, 85)],
                         ['busy', 'wait', 'wait', 'hot'])

    def test_claude_reset_at_exact_instant_is_not_yet_marked_reset(self):
        line = render.plain(render.bar_line('5h', 80, 1000, 36, 1000))
        self.assertIn('80%', line)
        self.assertNotIn('已重置', line)

    def test_helper_reset_at_exact_instant_keeps_percent(self):
        paths.cache_dir().mkdir(parents=True, exist_ok=True)
        paths.agy_usage_file().write_text(json.dumps({'fetched_at': NOW, 'usage': {
            'gemini': {'five_hour': {'percent': 80, 'reset': '2026-11-18T13:55:27Z'}}}}), encoding='utf-8')
        limits = render.read_helper_limits(NOW)['agy']['gemini']
        self.assertEqual(limits['pools'], [('5h', 80)])

    def test_null_claude_usage_document_means_no_data(self):
        paths.usage_file().write_text('null', encoding='utf-8')
        limits = render.read_limits()
        self.assertEqual((limits['five'], limits['week']), ((None, None), (None, None)))
