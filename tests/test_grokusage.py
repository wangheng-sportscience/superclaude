"""Grok 额度：把界面里 /usage 那一屏抄成任务栏额度区通用的缓存文件。"""
import json
import os
import time
from datetime import datetime
from urllib.parse import quote

from company import grokusage, paths, render
from tests.helpers import REPO, Case

NOW = datetime(2026, 11, 26, 20, 40).timestamp()
# 1.0.94 实际那一屏（11-26 抄的），只留弹窗
SCREEN = '''
                     ┌────────────────────────────────────────────────────────────────────── [✗] ─┐
                     │  Context usage  Usage limit  Session info                                  │
                     │────────────────────────────────────────────────────────────────────────────│
                     │  Weekly limit (SuperGrok)                                                  │
                     │                                                                            │
                     │  █████████░░░░░░░░░░░░░░░░░░░░░  30%                                       │
                     │  Resets: December 1, 14:48                                                 │
                     │                                                                            │
                     │  Session usage: no model calls yet in this session.                        │
'''


def utc(*args):
    """本机时区的这个时刻，写成缓存文件里的 UTC 字符串。"""
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(datetime(*args).timestamp()))


class TestParse(Case):
    def test_real_screen(self):
        self.assertEqual(grokusage.parse(SCREEN, NOW), {'weekly': {'percent': 30, 'reset': utc(2026, 12, 1, 14, 48)}})

    def test_reset_without_year_rolls_into_next_year(self):
        late = datetime(2026, 12, 29, 9, 0).timestamp()
        got = grokusage.parse(SCREEN.replace('December 1, 14:48', 'January 4, 08:05'), late)
        self.assertEqual(got['weekly']['reset'], utc(2027, 1, 4, 8, 5))

    def test_unreadable_reset_keeps_percent(self):
        self.assertEqual(grokusage.parse(SCREEN.replace('December 1, 14:48', 'soon'), NOW), {'weekly': {'percent': 30}})

    def test_no_weekly_limit_means_none(self):
        for name, text in (('空屏', ''), ('只有上下文那页', 'Context usage  1.3k / 256k  1%'),
                           ('有标题没百分比', 'Weekly limit (SuperGrok)\n\nResets: December 1, 14:48')):
            with self.subTest(name):
                self.assertIsNone(grokusage.parse(text, NOW))

    def test_percent_far_below_title_is_not_taken(self):
        self.assertIsNone(grokusage.parse('Weekly limit\n' + '\n' * 6 + 'Context 55%', NOW))


class TestScreen(Case):
    def test_cursor_jumps_put_words_where_they_show(self):
        text = grokusage.screen('\x1b[2;5HWeekly\x1b[2;12Hlimit\x1b[1m\x1b[3;5H30\x1b[22m%\x1b[1;1Htop')
        self.assertEqual(text.split('\n')[:3], ['top', '    Weekly limit', '    30%'])

    def test_later_frame_overwrites_and_clear_wipes(self):
        self.assertEqual(grokusage.screen('\x1b[1;1H 0%\x1b[1;1H3').split('\n')[0], '30%')
        self.assertEqual(grokusage.screen('\x1b[4;1Htrust?\x1b[2J\x1b[1;1Hok').strip(), 'ok')
        self.assertEqual(grokusage.screen('\x1b[1;1Habcdef\x1b[1;3H\x1b[K').split('\n')[0], 'ab')

    def test_garbage_never_raises(self):
        for raw in ('', '\x1b', '\x1b[', '\x1b[999;999Hx', '\x1b[0;0Hx', '\n' * 500 + 'x', '\x1b]0;title\x07y'):
            with self.subTest(repr(raw)):
                self.assertIsInstance(grokusage.screen(raw), str)


class TestRefresh(Case):
    def setUp(self):
        super().setUp()
        self.set_env(COMPANY_GROK=REPO / 'tests' / 'fakes' / 'grok')
        self.cwd = (paths.cache_dir() / 'grok-cwd')
        self.home = self.tmp / 'grokhome'
        old = grokusage.PAUSE
        grokusage.PAUSE = 0.05
        self.addCleanup(setattr, grokusage, 'PAUSE', old)

    def set_env(self, **env):
        for k, v in env.items():
            self.addCleanup(os.environ.pop, k, None)
            os.environ[k] = str(v)

    def bucket(self, cwd):
        return self.home / 'sessions' / quote(str(cwd), safe='')

    def test_reads_usage_and_writes_file_like_kimi(self):
        self.assertTrue(grokusage.refresh(self.home, now=NOW))
        doc = json.loads(paths.grok_usage_file().read_text(encoding='utf-8'))
        self.assertEqual(doc, {'fetched_at': NOW, 'usage': {'weekly': {'percent': 30, 'reset': utc(2026, 12, 1, 14, 48)}}})
        # 任务栏照读 Kimi 的那套读
        self.assertEqual(render.read_helper_limits(NOW)['grok'], {'pools': [('Week', 30)], 'at': NOW})
        flags, cwd = (self.tmp / 'grok.log').read_text(encoding='utf-8').strip().split(' | ')
        self.assertEqual(flags, '--no-alt-screen --no-memory')
        self.assertEqual(cwd, str(self.cwd.resolve()))   # 专用空目录，不在老板干活的目录里开

    def test_trust_prompt_is_answered(self):
        self.set_env(FAKE_GROK_TRUST=1)
        self.assertTrue(grokusage.refresh(self.home, now=NOW))
        self.assertEqual(json.loads(paths.grok_usage_file().read_text(encoding='utf-8'))['usage']['weekly']['percent'], 30)

    def test_no_limit_on_screen_keeps_old_file(self):
        paths.cache_dir().mkdir(parents=True)
        paths.grok_usage_file().write_text('旧的', encoding='utf-8')
        self.set_env(FAKE_GROK_NO_LIMIT=1)
        old = grokusage.WAIT_USAGE
        grokusage.WAIT_USAGE = 0.5
        self.addCleanup(setattr, grokusage, 'WAIT_USAGE', old)
        self.assertFalse(grokusage.refresh(self.home, now=NOW))
        self.assertEqual(paths.grok_usage_file().read_text(encoding='utf-8'), '旧的')

    def test_missing_grok_is_quiet(self):
        self.set_env(COMPANY_GROK=self.tmp / '没有这个命令')
        self.assertFalse(grokusage.refresh(self.home, now=NOW))
        self.assertFalse(paths.grok_usage_file().exists())

    def test_removes_only_its_own_session_records(self):
        mine, other = self.bucket(self.cwd.resolve()), self.bucket('/Users/x/work')
        for b in (mine, other):
            (b / 'sid').mkdir(parents=True)
            (b / 'sid' / 'chat_history.jsonl').write_text('x', encoding='utf-8')
        self.assertTrue(grokusage.refresh(self.home, now=NOW))
        self.assertFalse(mine.exists())
        self.assertTrue((other / 'sid' / 'chat_history.jsonl').exists())
