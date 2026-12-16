from datetime import datetime

from company import grokusage
from tests.helpers import Case

NOW = datetime(2026, 11, 26, 20, 40).timestamp()


class TestKimiGrokUsage(Case):
    def test_full_quota_without_reset_keeps_percent(self):
        text = 'Weekly limit (SuperGrok)\n████████████████████ 100%\nResets: soon\n'
        self.assertEqual(grokusage.parse(text, NOW), {'weekly': {'percent': 100}})

    def test_screen_clear_to_eol_beyond_width_does_not_raise(self):
        raw = '\x1b[999;999Hx\x1b[K\x1b[1;1Hok'
        self.assertEqual(grokusage.screen(raw).split('\n')[0], 'ok')
