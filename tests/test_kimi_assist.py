import json
from unittest import mock

from company import assist, ext, paths, roster
from tests.helpers import Case


class TestKimiAssist(Case):
    def test_parse_rejects_repeated_option(self):
        with self.assertRaisesRegex(ValueError, '选项不对'):
            assist.parse(['agy', 'app', '任务.md', '--dir', '/a', '--dir', '/b'])

    def test_recent_returns_empty_when_log_is_missing(self):
        self.assertEqual(assist.recent('Agy'), [])

    def test_recent_skips_bad_lines_and_other_engines(self):
        paths.assist_log().parent.mkdir(parents=True, exist_ok=True)
        paths.assist_log().write_text('\n'.join([
            '{坏的',
            json.dumps({'engine': 'Grok', 'task': '别家'}),
            json.dumps({'engine': 'Agy', 'task': '旧'}),
            json.dumps(['不是对象']),
            json.dumps({'engine': 'Agy', 'task': '新'}),
        ]) + '\n', encoding='utf-8')
        self.assertEqual([row['task'] for row in assist.recent('Agy')], ['新', '旧'])

    def test_recent_limit_returns_newest_rows(self):
        paths.assist_log().parent.mkdir(parents=True, exist_ok=True)
        paths.assist_log().write_text(''.join(
            json.dumps({'engine': 'Agy', 'task': str(i)}) + '\n' for i in range(4)), encoding='utf-8')
        self.assertEqual([row['task'] for row in assist.recent('Agy', limit=2)], ['3', '2'])

    def test_registration_at_exact_deadline_is_still_active(self):
        paths.assist_dir().mkdir(parents=True, exist_ok=True)
        record = {'engine': 'Agy', 'dept': 'App 开发部', 'pid': 123, 'until': 1000.0}
        (paths.assist_dir() / 'agy-123.json').write_text(json.dumps(record), encoding='utf-8')
        with mock.patch.object(assist.time, 'time', return_value=1000.0), \
                mock.patch.object(assist.os, 'kill', return_value=None):
            self.assertEqual(assist.active(), [record])

    def test_non_utf8_registration_is_skipped(self):
        paths.assist_dir().mkdir(parents=True, exist_ok=True)
        (paths.assist_dir() / 'agy-bad.json').write_bytes(b'\xff')
        with mock.patch.object(assist.os, 'kill', return_value=None):
            self.assertEqual(assist.active(), [])

    def test_execution_error_after_start_is_logged_as_failure(self):
        roster.load()
        work = self.tmp / 'work'
        work.mkdir()
        task = self.tmp / '任务.md'
        task.write_text('# 第一件事\n', encoding='utf-8')
        out = self.tmp / '结果.out'

        def start_then_fail(**kwargs):
            kwargs['on_start'](12345)
            raise ext.ExtError('等待失败')

        with mock.patch.object(ext, 'git_branch', return_value='agy-1216'), \
                mock.patch.object(ext, 'run_helper', side_effect=start_then_fail):
            code, message = assist.run('agy', 'app', str(task), str(work), str(out))
        self.assertEqual(code, 1)
        self.assertIn('运行中断：等待失败', message)
        row = json.loads(paths.assist_log().read_text(encoding='utf-8').splitlines()[0])
        self.assertEqual((row['rc'], row['state'], row['bytes']), (1, 'fail', 0))
        self.assertFalse((paths.assist_dir() / 'agy-12345.json').exists())
