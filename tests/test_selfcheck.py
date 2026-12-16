import json
import os
import subprocess
import sys
import time

from company import paths, roster, selfcheck
from tests.helpers import REPO, Case


class TestSelfcheck(Case):
    def setUp(self):
        super().setUp()
        paths.usage_file().write_text('{}', encoding='utf-8')
        roster.load()

    def one(self, needle):
        p = selfcheck.run()
        self.assertEqual(len(p), 1, p)
        self.assertIn(needle, p[0])

    def test_all_good(self):
        self.assertEqual(selfcheck.run(), [])

    def test_claude_missing(self):
        os.environ['COMPANY_CLAUDE'] = '/nonexistent'
        self.one('claude 命令起不来')

    def test_help_lacks_bg(self):
        self.fake('help.txt', '--resume --name --model --effort --remote-control attach')
        self.one('--bg')

    def test_help_lacks_remote_control(self):
        self.fake('help.txt', '--bg --resume --name --model --effort attach')
        self.one('--remote-control')

    def test_agents_lacks_session_id(self):
        self.fake('agents.json', json.dumps([{'kind': 'bg', 'id': 'a'}]))
        self.one('sessionId')

    def test_zellij_other_version(self):
        self.fake('zj_version', 'zellij 0.50.1')
        self.one('zellij 换了版本（现在 zellij 0.50.1')

    def test_usage_stale(self):
        old = time.time() - 13 * 3600
        os.utime(paths.usage_file(), (old, old))
        self.one('额度数据 13 小时没更新')

    def test_c5_top_engine_agy_skips_claude_usage_staleness_check(self):
        old = time.time() - 72 * 3600
        os.utime(paths.usage_file(), (old, old))
        roster.update(lambda d: d.update(engine='Agy'))
        self.assertEqual(selfcheck.run(), [])
        roster.update(lambda d: d.update(engine='Claude'))
        self.one('额度数据 72 小时没更新')

    def test_hook_not_installed(self):
        paths.claude_settings().write_text('{}', encoding='utf-8')
        self.one('开工卡钩子没装')

    def test_roster_broken(self):
        paths.roster_file().write_text('{坏的', encoding='utf-8')
        self.one('花名册读不了')

    def test_summary_formats(self):
        self.assertEqual(selfcheck.summary(), '')
        selfcheck.save([])
        self.assertEqual(selfcheck.summary(), '')
        selfcheck.save(['甲'])
        self.assertEqual(selfcheck.summary(), '自检没过：甲 · 运行 superclaude check 看全部')
        selfcheck.save(['甲', '乙'])
        self.assertEqual(selfcheck.summary(), '自检没过：甲（共 2 条） · 运行 superclaude check 看全部')
        (paths.cache_dir() / 'selfcheck.json').write_text('坏', encoding='utf-8')
        self.assertEqual(selfcheck.summary(), '')

    def test_maybe_start_once_per_interval(self):
        now = time.time()
        self.assertTrue(selfcheck.maybe_start(now))
        self.assertFalse(selfcheck.maybe_start(now + 10))
        for _ in range(50):
            if (self.fakedir / 'selfcheck.log').exists():
                break
            time.sleep(0.1)
        self.assertEqual((self.fakedir / 'selfcheck.log').read_text().count('called'), 1)
        self.assertTrue(selfcheck.maybe_start(now + 3601))

    def test_b19_future_selfcheck_stamp_is_expired(self):
        from unittest import mock
        now = 100000.0
        with mock.patch.object(selfcheck.ext, 'start_detached', return_value=True) as start:
            self.assertTrue(selfcheck.maybe_start(now + 7200))
            self.assertTrue(selfcheck.maybe_start(now))
        self.assertEqual(start.call_count, 2)

    def test_check_command_exit_codes(self):
        def go(*a):
            return subprocess.run([sys.executable, str(REPO / 'bin' / 'superclaude'), 'check'] + list(a),
                                  capture_output=True, text=True)
        r = go()
        self.assertEqual((r.returncode, r.stdout.strip()), (0, '自检通过：claude、zellij、开工卡钩子、额度数据、花名册都正常。'))
        self.fake('zj_version', 'zellij 9')
        r = go()
        self.assertEqual(r.returncode, 1)
        self.assertIn('zellij 换了版本', r.stdout)
        self.assertIn('zellij 换了版本', selfcheck.cached()['problems'][0])
        self.assertEqual(go('--quiet').stdout, '')
