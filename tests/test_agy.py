import json
import os
import subprocess
from pathlib import Path

from company import agy, paths
from tests.helpers import Case


def touch(p, text='x'):
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding='utf-8')
    return p


class FakeAgyTest(Case):
    def test_fake_records_argv_and_env(self):
        r = subprocess.run([os.environ['COMPANY_AGY'], '-p', 'hi'], env={'PATH': '/usr/bin:/bin'}, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        row = json.loads((self.fakedir / 'agy-calls.jsonl').read_text(encoding='utf-8').splitlines()[0])
        self.assertEqual(row['argv'], ['-p', 'hi'])
        self.assertIn('cwd', row)
        self.assertEqual(row['env_keys'], sorted(row['env_keys']))
        self.assertNotIn('COMPANY_DATA', row['env_keys'])   # 测试的环境变量没漏进去；FAKE_DIR 是包装脚本自己写死的
        self.assertEqual(json.loads(r.stdout)['status'], 'SUCCESS')


class AgyModelTest(Case):
    def setUp(self):
        super().setUp()
        self.home = self.fake_home()

    def test_agy_paths(self):
        d = paths.data()
        self.assertEqual(paths.agy_usage_file(), d / 'cache' / 'agy-usage.json')
        self.assertEqual(paths.agy_settings_file(), Path(os.environ['COMPANY_AGY_SETTINGS']))
        del os.environ['COMPANY_AGY_SETTINGS']
        self.assertEqual(paths.agy_settings_file(), self.home / '.gemini' / 'antigravity-cli' / 'settings.json')
        for dead in ('agy_dir', 'agy_cache'):
            self.assertFalse(hasattr(paths, dead), dead)

    def test_sandbox_symbols_removed(self):
        for dead in ('BASE', 'TOOLS', 'AGENT', 'MAX_RULES', 'deny_list', 'check_dir',
                     'protect_items', 'secret_files', 'settings', 'autoload_scan'):
            self.assertFalse(hasattr(agy, dead), dead)

    def test_binary_env_or_missing(self):
        self.assertEqual(agy.binary(), os.environ['COMPANY_AGY'])
        os.environ['COMPANY_AGY'] = str(self.tmp / 'nope')
        with self.assertRaises(agy.AgyError):
            agy.binary()
        del os.environ['COMPANY_AGY']
        with self.assertRaises(agy.AgyError):
            agy.binary()
        exe = touch(self.home / '.local' / 'bin' / 'agy', '#!/bin/sh\n')
        exe.chmod(0o755)
        self.assertEqual(agy.binary(), str(exe))

    def test_bucket_known_and_unknown(self):
        for m in ('gemini-4-neon-low', 'gemini-4-neon-xhigh', 'gemini-4-carbon-high', 'gemini-4-hydrogen-xhigh',
                  'gemini-pro-orchestrator', 'gemini-pro-orchestrator-neon', 'gemini-pro-orchestrator-argon'):
            self.assertEqual(agy.bucket(m), 'gemini', m)
        for m in ('claude-opus-5-5-high', 'claude-sonnet-5-5-medium', 'gpt-5'):
            self.assertEqual(agy.bucket(m), '3p', m)
        for m in ('gemini-4-carbon-xhigh', 'gemini-5-neon-low', 'Gemini 4 Neon (XHigh)', 'Orchestrator (Neon)', '', 'opus', None):
            with self.subTest(m), self.assertRaises(agy.AgyError):
                agy.bucket(m)

    def test_default_model_from_display_name(self):
        self.assertEqual(agy.default_model(), 'gemini-4-neon-xhigh')
        f = Path(os.environ['COMPANY_AGY_SETTINGS'])
        cases = (
            ('gemini-4-carbon-medium', 'gemini-4-carbon-medium'),
            ('Orchestrator (Neon)', 'gemini-pro-orchestrator-neon'),
            ('Orchestrator (Carbon)', 'gemini-pro-orchestrator'),
            ('Orchestrator (Argon)', 'gemini-pro-orchestrator-argon'),
            ('Gemini Pro Orchestrator  Argon', 'gemini-pro-orchestrator-argon'),
            ('Claude Opus 5.5 (High)', 'claude-opus-5-5-high'),
            ('claude-sonnet-5-5-low', 'claude-sonnet-5-5-low'),
        )
        for raw, want in cases:
            with self.subTest(raw):
                f.write_text(json.dumps({'model': raw}), encoding='utf-8')
                self.assertEqual(agy.default_model(), want)
        del os.environ['COMPANY_AGY_SETTINGS']
        touch(self.home / '.gemini' / 'antigravity-cli' / 'settings.json', json.dumps({'model': 'Gemini 4 Hydrogen (Low)'}))
        self.assertEqual(agy.default_model(), 'gemini-4-hydrogen-low')

    def test_default_model_unreadable(self):
        f = Path(os.environ['COMPANY_AGY_SETTINGS'])
        for text in (None, 'not json', '[]', '{"model": 3}', '{"model": "Gemini 9 Ultra"}'):   # 没有 model 键的见 test_h52
            if text is None:
                f.unlink()
            else:
                f.write_text(text, encoding='utf-8')
            with self.subTest(text), self.assertRaises(agy.AgyError):
                agy.default_model()

    def test_b11_default_model_deeply_nested_json_raises_agy_error(self):
        from company import render
        f = Path(os.environ['COMPANY_AGY_SETTINGS'])
        f.write_text('[' * 100000, encoding='utf-8')
        with self.assertRaises(agy.AgyError):
            agy.default_model()
        lines = render.agy_lines(None, 36, 1000.0)
        self.assertEqual(len(lines), 3)

    def test_argv_and_env(self):
        got = agy.argv('任务正文', 'gemini-4-carbon-high', 120)
        self.assertEqual(got, [
            agy.binary(), '-p', '任务正文', '--mode', 'auto', '--remote-control',
            '--output-format', 'json', '--model', 'gemini-4-carbon-high',
            '--print-timeout', '120s', '--settings', '{"allowNonWorkspaceAccess":true}',
        ])
        self.assertNotIn('--sandbox', got)
        self.assertNotIn('--dangerously-skip-permissions', got)
        old = {k: os.environ.get(k) for k in ('CLAUDE_CODE_SESSION_ID', 'ANTIGRAVITY_CONVERSATION_ID', 'SC_KEEP_ME')}
        self.addCleanup(self._restore, old)
        os.environ['CLAUDE_CODE_SESSION_ID'] = 'claude-1'
        os.environ['ANTIGRAVITY_CONVERSATION_ID'] = 'agy-1'
        os.environ['SC_KEEP_ME'] = 'yes'
        e = agy.env()
        self.assertNotIn('CLAUDE_CODE_SESSION_ID', e)
        self.assertNotIn('ANTIGRAVITY_CONVERSATION_ID', e)
        self.assertEqual(e.get('SC_KEEP_ME'), 'yes')

    def test_parse_result_variants(self):
        ok_raw = ('{"conversation_id":"db76274e-76b6-4b7c-9849-3acf8c009a39","status":"SUCCESS","response":"OK\\n",'
                  '"duration_seconds":1.766227,"num_turns":1,"usage":{"input_tokens":7100,"output_tokens":4}}\n')
        self.assertEqual(agy.parse_result('提示行\n' + ok_raw, '', 0), (True, 'OK\n'))

        # 第十三轮真机原文：被拒前未输出文字
        denied_empty = ('{"conversation_id":"db76274e-76b6-4b7c-9849-3acf8c009a39","status":"SUCCESS","response":"",'
                        '"denied_actions":[{"action":"write_file","display_name":"Edit"}]}\n')
        ok, text = agy.parse_result(denied_empty, 'jetski: no output produced', 0)
        self.assertFalse(ok)
        self.assertTrue(text.startswith('【没成】'), text)
        self.assertIn('write_file', text)

        # 第十四轮真机原文（agy轮-1.json）：被拒前已输出中间文字，stderr 为空
        denied_partial = ('{"conversation_id":"290fd57f-dcd9-4119-81d9-f9e677d3fdf6","status":"SUCCESS",'
                          '"response":"已读完交接说明，准备下一步。\\n",'
                          '"denied_actions":[{"action":"command","display_name":"Bash"}]}\n')
        ok, text = agy.parse_result(denied_partial, '', 0)
        self.assertFalse(ok)
        self.assertIn('command', text)
        self.assertIn('已读完交接说明', text)

        # 非 0 退出码、ERROR 状态、空回答、乱码输出
        for name, raw, err, rc, word in (
            ('rc_nonzero', ok_raw, 'boom', 2, '退出码 2'),
            ('error_status', '{"status":"ERROR","response":"","error":"invalid model"}\n', '', 1, 'invalid model'),
            ('blank_resp', '{"status":"SUCCESS","response":"  \\n"}\n', '', 0, '回答为空'),
            ('garbage', 'not json at all\n', 'fatal crash\n', 0, 'fatal crash'),
            ('not_dict', '[1, 2, 3]\n', '', 0, 'JSON'),
        ):
            with self.subTest(name):
                ok, text = agy.parse_result(raw, err, rc)
                self.assertFalse(ok)
                self.assertTrue(text.startswith('【没成】'), text)
                self.assertIn(word, text)

    def test_denied_action_that_is_not_text_does_not_crash(self):
        for action in (5, {'name': 'x'}):
            with self.subTest(action):
                ok, text = agy.parse_result(json.dumps({'status': 'SUCCESS', 'denied_actions': [{'action': action}]}) + '\n', '', 0)
                self.assertFalse(ok)
                self.assertIn('【没成】', text)

    def test_refresh_usage_from_real_sample(self):
        self.assertTrue(agy.refresh_usage(now=1797400000.0))
        doc = json.loads(paths.agy_usage_file().read_text(encoding='utf-8'))
        self.assertEqual(doc['fetched_at'], 1797400000.0)
        self.assertEqual(doc['usage'], {
            'gemini': {
                'five_hour': {'percent': 0, 'reset': '2026-12-15T21:59:38Z'},
                'weekly': {'percent': 0, 'reset': '2026-12-22T02:24:48Z'},
            },
            '3p': {
                'five_hour': {'percent': 0, 'reset': '2026-12-15T22:02:25Z'},
                'weekly': {'percent': 0, 'reset': '2026-12-22T17:02:25Z'},
            },
        })

    def test_usage_zero_left_is_100_and_tiny_left_is_99(self):
        sample = {'command': {'data': {'groups': [
            {'name': 'Gemini Models', 'buckets': [
                {'id': 'gemini-5h', 'window': '5h', 'remaining_fraction': 0.0, 'reset_time': '2026-12-16T20:00:00Z'},
                {'id': 'gemini-weekly', 'window': 'weekly', 'remaining_fraction': 0.0001, 'reset_time': '2026-12-22T20:00:00Z'},
            ]},
            {'name': 'Claude and GPT models', 'buckets': [
                {'id': '3p-5h', 'window': '5h', 'remaining_fraction': -0.05, 'reset_time': '2026-12-16T21:00:00Z'},
                {'id': '3p-weekly', 'window': 'weekly', 'remaining_fraction': 0.25, 'reset_time': '2026-12-22T21:00:00Z'},
            ]},
        ]}}}
        self.fake('agy_usage', json.dumps(sample))
        self.assertTrue(agy.refresh_usage(now=1000.0))
        u = json.loads(paths.agy_usage_file().read_text(encoding='utf-8'))['usage']
        self.assertEqual(u['gemini']['five_hour']['percent'], 100)
        self.assertEqual(u['gemini']['weekly']['percent'], 99)
        self.assertEqual(u['3p']['five_hour']['percent'], 100)
        self.assertEqual(u['3p']['weekly']['percent'], 75)

    def test_refresh_failure_keeps_old_cache(self):
        paths.agy_usage_file().parent.mkdir(parents=True, exist_ok=True)
        paths.agy_usage_file().write_text('{"old": true}', encoding='utf-8')
        for bad in ('not json', '{}', '{"command":{"data":{"groups":[]}}}', None):
            with self.subTest(bad):
                if bad is None:
                    old_bin = os.environ['COMPANY_AGY']
                    os.environ['COMPANY_AGY'] = str(self.tmp / 'missing-agy')
                    try:
                        self.assertFalse(agy.refresh_usage(now=2000.0))
                    finally:
                        os.environ['COMPANY_AGY'] = old_bin
                else:
                    self.fake('agy_usage', bad)
                    self.assertFalse(agy.refresh_usage(now=2000.0))
                self.assertEqual(paths.agy_usage_file().read_text(encoding='utf-8'), '{"old": true}')

    def test_refresh_odd_numbers_or_shapes_return_false_and_keep_old_cache(self):
        paths.agy_usage_file().parent.mkdir(parents=True, exist_ok=True)
        paths.agy_usage_file().write_text('{"old": true}', encoding='utf-8')
        wrap = '{"command":{"data":{"groups":[%s]}}}'
        for name, group in (('超大整数', '{"buckets":[{"id":"gemini-5h","remaining_fraction":1%s}]}' % ('0' * 400)),
                            ('1e308', '{"buckets":[{"id":"gemini-5h","remaining_fraction":1e308}]}'),
                            ('buckets 是数字', '{"buckets":5}')):
            with self.subTest(name):
                self.fake('agy_usage', wrap % group)
                self.assertFalse(agy.refresh_usage(now=2000.0))
                self.assertEqual(paths.agy_usage_file().read_text(encoding='utf-8'), '{"old": true}')

    def test_1_6_gpt_models_unified_across_is_agy_model_bucket_default_and_resolve(self):
        for m in ('gpt-5', 'gpt-5-high', 'gpt-5.2-high'):
            with self.subTest(m):
                self.assertTrue(agy.is_agy_model(m))
                self.assertEqual(agy.bucket(m), '3p')
                self.assertEqual(agy.resolve_model(m), m)
                self.assertEqual(agy.bucket(agy.resolve_model(m)), '3p')
        f = Path(os.environ['COMPANY_AGY_SETTINGS'])
        f.write_text(json.dumps({'model': 'GPT-5 (High)'}), encoding='utf-8')
        d = agy.default_model()
        r = agy.resolve_model()
        self.assertEqual(d, 'gpt-5-high')
        self.assertEqual(r, 'gpt-5-high')
        self.assertEqual(agy.bucket(d), '3p')
        self.assertEqual(agy.bucket(r), '3p')
        self.assertFalse(agy.is_agy_model('claude-fable-5-2'))
        with self.assertRaises(agy.AgyError):
            agy.bucket('claude-fable-5-2')


