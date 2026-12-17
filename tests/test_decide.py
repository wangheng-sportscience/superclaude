import contextlib
import datetime
import importlib.machinery
import importlib.util
import io
import json
import os
import urllib.error
from pathlib import Path
from unittest import mock

from company import call, card, decide, ext, pane, paths, resume, roster
from tests.helpers import Case

NOW = datetime.datetime(2026, 11, 27, 16, 30, tzinfo=datetime.timezone.utc).timestamp()
ANSWER_TS = datetime.datetime(2026, 11, 28, 1, 12, tzinfo=datetime.timezone.utc).timestamp()
KEY = 'ab12' * 16


class TestDecide(Case):
    def setUp(self):
        super().setUp()
        roster.load()
        paths.paiban_key_file().write_text(KEY + '\n', encoding='utf-8')
        self.requests = []
        self.online = []
        self.real_http = decide._http
        self.http_patch = mock.patch.object(decide, '_http', side_effect=self._http)
        self.http = self.http_patch.start()
        self.addCleanup(self.http_patch.stop)

    def _http(self, method, path, body=None, headers=None):
        self.requests.append({'method': method, 'path': path, 'body': body, 'headers': headers or {}})
        if method == 'GET' and path == '/api/items':
            return 200, json.dumps({'items': self.online, 'now': 300}).encode()
        return 200, b'{"ok":true}'

    def input_file(self, data, name='item.json'):
        p = self.tmp / name
        p.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
        return str(p)

    def local(self, pid, n):
        return json.loads((paths.decisions_dir() / pid / ('%d.json' % n)).read_text(encoding='utf-8'))

    def cli(self, *args, now=NOW):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = decide.main(list(args), now=now)
        return code, out.getvalue(), err.getvalue()

    def submit(self, pid='app', **data):
        spec = {'title': '发不发 1.0.9'}
        spec.update(data)
        return decide.submit(pid, spec, now=NOW)

    def answer_online(self, item, answer):
        public = {k: v for k, v in item.items() if k not in ('pushed', 'answer', 'answers')}
        for f in public.get('files', []):
            f.pop('path', None)
            f.pop('uploaded', None)
        self.online = [{'id': item['id'], 'doc': public, 'updated': answer['ts'], 'answer': answer}]

    def test_paths_follow_env_and_defaults(self):
        self.assertEqual(paths.decisions_dir(), self.tmp / 'data' / 'decisions')
        self.assertEqual(paths.paiban_key_file(), self.tmp / 'paiban-key')
        self.assertEqual(paths.paiban_url(), 'https://paiban.test')
        with mock.patch.dict(os.environ):
            os.environ.pop('COMPANY_PAIBAN_KEY_FILE')
            os.environ.pop('COMPANY_PAIBAN_URL')
            self.assertEqual(paths.paiban_key_file(), Path.home() / '.superclaude_paiban_key')
            self.assertEqual(paths.paiban_url(), 'https://paiban.example.com')

    def test_submit_writes_root_and_puts_only_online_fields(self):
        code, out, err = self.cli('ask', 'app', self.input_file({'title': '发不发 1.0.9'}))
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(out, '已上报 app-1：发不发 1.0.9\n拍板页 https://paiban.test\n')
        item = self.local('app', 1)
        self.assertEqual(item['id'], 'app-1')
        self.assertEqual(item['pid'], 'app')
        self.assertEqual(item['dept'], 'App 开发部')
        self.assertEqual(item['who'], 'leader')
        self.assertEqual(item['created'], '2026-11-28T00:30:00+08:00')
        self.assertEqual(item['state'], 'open')
        self.assertFalse(item['delivered'])
        self.assertTrue(item['pushed'])
        self.assertEqual(item['answers'], [])
        self.assertIsNone(item['answer'])
        self.assertEqual([o['label'] for o in item['options']], ['同意', '不同意'])
        put = next(r for r in self.requests if r['method'] == 'PUT' and r['path'] == '/api/items/app-1')
        self.assertNotIn('pushed', put['body'])
        self.assertNotIn('answer', put['body'])
        self.assertNotIn('answers', put['body'])
        self.assertEqual(put['body']['title'], '发不发 1.0.9')

    def test_numbers_increase_per_pid_and_explicit_number(self):
        self.assertEqual(self.submit(n=164)['id'], 'app-164')
        self.assertEqual(self.submit(title='下一件')['id'], 'app-165')
        self.assertEqual(self.submit(pid='zongkong')['id'], 'zongkong-1')
        code, out, _ = self.cli('ask', 'app', self.input_file({'title': '旧序号', 'n': 165}))
        self.assertEqual(code, 2)
        self.assertIn('n', out)
        self.assertIn('165', out)

    def test_number_collision_retries_next(self):
        real_create = decide._atomic_create
        collided = []

        def another_process_wins(path, text):
            if not collided:
                collided.append(True)
                Path(path).parent.mkdir(parents=True, exist_ok=True)
                Path(path).write_text('{}', encoding='utf-8')
            return real_create(path, text)

        with mock.patch.object(decide, '_atomic_create', side_effect=another_process_wins):
            item = self.submit()
        self.assertEqual(item['id'], 'app-2')
        self.assertEqual(self.local('app', 2)['title'], '发不发 1.0.9')

    def test_only_leader_or_console_can_submit(self):
        for pid in ('app-ios', 'grok', 'nobody'):
            with self.subTest(pid=pid):
                code, out, _ = self.cli('ask', pid, self.input_file({'title': '一件事'}))
                self.assertEqual(code, 2)
                if pid == 'app-ios':
                    self.assertIn('员工要他定的事写进汇报，由 leader 上报', out)

    def test_input_validation_rejects_bad_fields(self):
        bad = [
            ({'context': '背景'}, 'title'),
            ({'title': 'x', 'unknown': 1}, 'unknown'),
            ({'title': ''}, 'title'),
            ({'title': 3}, 'title'),
            ({'title': 'x', 'context': 3}, 'context'),
            ({'title': 'x', 'why': []}, 'why'),
            ({'title': 'x', 'waiting': False}, 'waiting'),
            ({'title': 'x', 'options': {}}, 'options'),
            ({'title': 'x', 'options': ['A']}, 'options'),
            ({'title': 'x', 'options': [{'key': 'A', 'label': '好'}]}, 'desc'),
            ({'title': 'x', 'options': [{'key': 'A', 'label': '好', 'desc': '', 'extra': 1}]}, 'extra'),
            ({'title': 'x', 'options': [{'key': 'A', 'label': '好', 'desc': ''}, {'key': 'A', 'label': '坏', 'desc': ''}]}, '重复'),
            ({'title': 'x', 'recommend': 'Z'}, 'recommend'),
            ({'title': 'x', 'recommend': 1}, 'recommend'),
            ({'title': 'x', 'files': '/tmp/a.png'}, 'files'),
            ({'title': 'x', 'files': ['relative.png']}, 'relative.png'),
            ({'title': 'x', 'n': True}, 'n'),
            ({'title': 'x', 'n': '164'}, 'n'),
            ({'title': 'x', 'n': 0}, 'n'),
        ]
        for data, field in bad:
            with self.subTest(data=data):
                code, out, _ = self.cli('ask', 'app', self.input_file(data))
                self.assertEqual(code, 2)
                self.assertIn(field, out)

    def test_missing_and_oversized_attachments_name_the_file(self):
        missing = str(self.tmp / '没有.png')
        code, out, _ = self.cli('ask', 'app', self.input_file({'title': 'x', 'files': [missing]}))
        self.assertEqual(code, 2)
        self.assertIn(missing, out)
        big = self.tmp / '太大.html'
        with big.open('wb') as f:
            f.truncate(20 * 1024 * 1024 + 1)
        code, out, _ = self.cli('ask', 'app', self.input_file({'title': 'x', 'files': [str(big)]}))
        self.assertEqual(code, 2)
        self.assertIn(str(big), out)
        self.assertIn('20MB', out)

    def test_attachments_are_renamed_and_context_links_follow(self):
        one = self.tmp / '图 1.PN!G'
        two = self.tmp / '说明'
        three = self.tmp / '页面.html'
        one.write_bytes(b'png')
        two.write_bytes(b'raw')
        three.write_bytes(b'<html></html>')
        context = '![图](图 1.PN!G)\n![说明](说明)\n![页面](页面.html)'
        item = self.submit(context=context, files=[str(one), str(two), str(three)])
        self.assertEqual([f['name'] for f in item['files']], ['f1.PNG', 'f2', 'f3.html'])
        self.assertEqual([f['type'] for f in item['files']], ['image/png', 'application/octet-stream', 'text/html'])
        self.assertEqual(item['context'], '![图](f1.PNG)\n![说明](f2)\n![页面](f3.html)')
        uploads = [r for r in self.requests if r['path'].startswith('/api/files/')]
        self.assertEqual([r['path'] for r in uploads], ['/api/files/app-1/f1.PNG', '/api/files/app-1/f2', '/api/files/app-1/f3.html'])
        self.assertEqual([r['body'] for r in uploads], [b'png', b'raw', b'<html></html>'])
        self.assertEqual(uploads[0]['headers']['Content-Type'], 'image/png')
        put = next(r for r in self.requests if r['path'] == '/api/items/app-1')
        self.assertNotIn('path', put['body']['files'][0])
        self.assertNotIn('uploaded', put['body']['files'][0])
        self.assertEqual(put['body']['files'][0]['url'], '/f/app-1/f1.PNG')

    def test_big_image_gets_a_small_preview_and_page_shows_it(self):
        big = self.tmp / '大图.png'
        big.write_bytes(b'P' * (decide.PREVIEW_OVER + 1))
        with mock.patch.object(ext, 'image_preview', return_value=b'small-jpeg') as preview:
            item = self.submit(context='![图](大图.png)', files=[str(big)])
        preview.assert_called_once_with(str(big))
        uploads = [r for r in self.requests if r['path'].startswith('/api/files/')]
        self.assertEqual([r['path'] for r in uploads], ['/api/files/app-1/f1.preview.jpg', '/api/files/app-1/f1.png'])
        self.assertEqual(uploads[0]['body'], b'small-jpeg')
        self.assertEqual(uploads[0]['headers']['Content-Type'], 'image/jpeg')
        put = next(r for r in self.requests if r['path'] == '/api/items/app-1')
        self.assertEqual(put['body']['files'][0]['preview'], '/f/app-1/f1.preview.jpg')
        self.assertEqual(put['body']['files'][0]['url'], '/f/app-1/f1.png')      # 点开还是原图
        self.assertEqual(self.local('app', 1)['files'][0]['preview'], '/f/app-1/f1.preview.jpg')
        self.assertEqual(item['context'], '![图](f1.png)')

    def test_no_preview_when_it_would_not_help(self):
        small = self.tmp / '小图.png'
        small.write_bytes(b'P' * decide.PREVIEW_OVER)                 # 不够大：不做
        page = self.tmp / '页面.html'
        page.write_bytes(b'H' * (decide.PREVIEW_OVER + 1))            # 不是图：不做
        big = self.tmp / '大图.png'
        big.write_bytes(b'P' * (decide.PREVIEW_OVER + 1))
        with mock.patch.object(ext, 'image_preview', return_value=b'x') as preview:
            self.submit(files=[str(small), str(page)])
        preview.assert_not_called()
        for made in (None, b'J' * decide.PREVIEW_OVER):               # 做不出来 / 小不了多少：照旧只传原图
            self.requests[:] = []
            with self.subTest(made=made and len(made)), mock.patch.object(ext, 'image_preview', return_value=made):
                item = self.submit(files=[str(big)])
            self.assertEqual([r['path'] for r in self.requests if r['path'].startswith('/api/files/')], ['/api/files/%s/f1.png' % item['id']])
            put = next(r for r in self.requests if r['path'] == '/api/items/' + item['id'])
            self.assertNotIn('preview', put['body']['files'][0])
            self.assertTrue(item['pushed'])

    def test_offline_submit_keeps_local_and_sync_retries(self):
        attachment = self.tmp / 'a.png'
        attachment.write_bytes(b'png')
        path = self.input_file({'title': '离线也要留', 'files': [str(attachment)]})
        with mock.patch.object(decide, '_http', side_effect=decide.Unreachable('连不上')):
            code, out, _ = self.cli('ask', 'app', path)
        self.assertEqual(code, 5)
        self.assertIn('没连上拍板页，已存本机，下次同步会补推', out)
        self.assertFalse(self.local('app', 1)['pushed'])
        decide.sync()
        item = self.local('app', 1)
        self.assertTrue(item['pushed'])
        self.assertTrue(item['files'][0]['uploaded'])
        paths_seen = [r['path'] for r in self.requests]
        self.assertLess(paths_seen.index('/api/files/app-1/f1.png'), paths_seen.index('/api/items/app-1'))

    def test_sync_retries_only_attachments_not_uploaded(self):
        attachment = self.tmp / 'a.png'
        attachment.write_bytes(b'png')

        def fail_item(method, path, body=None, headers=None):
            self._http(method, path, body, headers)
            if path.startswith('/api/items/'):
                raise decide.Unreachable('事项没传成')
            return 200, b'{"ok":true}'

        with mock.patch.object(decide, '_http', side_effect=fail_item):
            with self.assertRaises(decide.Unreachable):
                self.submit(files=[str(attachment)])
        self.assertTrue(self.local('app', 1)['files'][0]['uploaded'])
        self.requests[:] = []
        decide.sync()
        self.assertFalse(any(r['path'].startswith('/api/files/') for r in self.requests))
        self.assertTrue(any(r['path'] == '/api/items/app-1' for r in self.requests))

    def test_sync_one_attachment_timeout_does_not_block_answers(self):
        big = self.tmp / 'big.mp4'
        big.write_bytes(b'v')
        with mock.patch.object(decide, '_http', side_effect=decide.Unreachable('断网')), self.assertRaises(decide.Unreachable):
            self.submit(files=[str(big)])
        done = self.submit()
        self.answer_online(done, {'choice': 'A', 'note': '原话', 'ts': 100})
        real = decide._http

        def slow_file(method, path, body=None, headers=None):
            if path.startswith('/api/files/app-1/'):
                raise decide.Unreachable('连接拍板页超时')
            return real(method, path, body, headers)

        with mock.patch.object(decide, '_http', side_effect=slow_file):
            decide.sync()
        self.assertFalse(self.local('app', 1)['pushed'])
        self.assertEqual(self.local('app', 2)['answer']['note'], '原话')

    def test_update_and_withdraw_keep_identity_and_created(self):
        item = self.submit(n=164, context='旧背景')
        code, out, _ = self.cli('ask', '--update', 'app-164', self.input_file({'title': '改标题', 'why': '新理由'}))
        self.assertEqual(code, 0)
        self.assertIn('已更新 app-164', out)
        changed = self.local('app', 164)
        self.assertEqual(changed['created'], item['created'])
        self.assertEqual(changed['title'], '改标题')
        self.assertEqual(changed['context'], '')
        self.assertEqual(changed['why'], '新理由')
        code, out, _ = self.cli('ask', '--withdraw', 'app-164', '不需要了')
        self.assertEqual(code, 0)
        self.assertIn('已撤回 app-164', out)
        withdrawn = self.local('app', 164)
        self.assertEqual(withdrawn['state'], 'withdrawn')
        self.assertEqual(withdrawn['withdrawn_why'], '不需要了')
        self.assertEqual(withdrawn['created'], item['created'])

    def test_sync_saves_answers_history_and_changed_mind(self):
        item = self.submit()
        self.answer_online(item, {'choice': 'A', 'note': '第一次原话', 'ts': 100})
        decide.sync()
        got = self.local('app', 1)
        self.assertEqual(got['state'], 'answered')
        self.assertFalse(got['delivered'])
        self.assertEqual(got['answer']['note'], '第一次原话')
        self.assertEqual(len(got['answers']), 1)
        decide.sync()
        self.assertEqual(len(self.local('app', 1)['answers']), 1)
        item = self.local('app', 1)
        self.answer_online(item, {'choice': None, 'note': '改主意后的原话', 'ts': 200})
        decide.sync()
        got = self.local('app', 1)
        self.assertIsNone(got['answer']['choice'])
        self.assertEqual([a['note'] for a in got['answers']], ['第一次原话', '改主意后的原话'])
        self.assertFalse(got['delivered'])

    def test_sync_answer_put_failure_is_retried(self):
        item = self.submit()
        self.answer_online(item, {'choice': 'A', 'note': '原话', 'ts': 100})

        def fail_answer_put(method, path, body=None, headers=None):
            result = self._http(method, path, body, headers)
            if method == 'PUT' and path == '/api/items/app-1':
                raise decide.Unreachable('状态没推上去')
            return result

        with mock.patch.object(decide, '_http', side_effect=fail_answer_put):
            with self.assertRaises(decide.Unreachable):
                decide.sync()
        self.assertFalse(self.local('app', 1)['pushed'])
        self.requests[:] = []
        decide.sync()
        self.assertTrue(self.local('app', 1)['pushed'])
        puts = [r for r in self.requests if r['method'] == 'PUT' and r['path'] == '/api/items/app-1']
        self.assertTrue(puts)
        self.assertEqual(puts[-1]['body']['state'], 'answered')
        self.assertFalse(puts[-1]['body']['delivered'])

    def test_sync_ignores_remote_only_items(self):
        self.online = [{'id': 'other-9', 'doc': {'id': 'other-9'}, 'updated': 1, 'answer': None}]
        decide.sync()
        self.assertFalse((paths.decisions_dir() / 'other').exists())

    def test_answers_prints_exact_text_and_marks_only_own_pid(self):
        app = self.submit(options=[{'key': 'A', 'label': '发布', 'desc': '现在发'}, {'key': 'B', 'label': '等等', 'desc': '暂缓'}])
        other = self.submit(pid='zongkong', title='另一件')
        self.online = [
            {'id': app['id'], 'doc': app, 'updated': ANSWER_TS, 'answer': {'choice': 'A', 'note': '就按这个办', 'ts': ANSWER_TS}},
            {'id': other['id'], 'doc': other, 'updated': ANSWER_TS, 'answer': {'choice': None, 'note': '', 'ts': ANSWER_TS}},
        ]
        code, out, err = self.cli('answers', 'app')
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(out, '新回话 1 件：app-1（只看到一部分就跑 superclaude answers app --again 重看）\n[app-1] 发不发 1.0.9\n他选了：A（发布）\n他的原话：就按这个办\n回话时间：11-28 09:12\n')
        self.assertTrue(self.local('app', 1)['delivered'])
        self.assertFalse(self.local('zongkong', 1)['delivered'])

    def test_answers_without_choice_omits_empty_note(self):
        item = self.submit()
        self.answer_online(item, {'choice': None, 'note': '', 'ts': ANSWER_TS})
        code, out, _ = self.cli('回话', 'app')
        self.assertEqual(code, 0)
        self.assertEqual(out, '新回话 1 件：app-1（只看到一部分就跑 superclaude answers app --again 重看）\n[app-1] 发不发 1.0.9\n他没选选项\n回话时间：11-28 09:12\n')

    def test_answers_first_line_counts_and_names_every_item(self):
        # 12-12：App leader 取回话时接了 | head -4，三件只看到第一件，另两件已被标成送达，他的追问晾了一个多小时
        first = self.submit()
        second = self.submit(title='第二件')
        self.online = [
            {'id': first['id'], 'doc': first, 'updated': ANSWER_TS, 'answer': {'choice': 'A', 'note': '', 'ts': ANSWER_TS}},
            {'id': second['id'], 'doc': second, 'updated': ANSWER_TS, 'answer': {'choice': None, 'note': '为啥', 'ts': ANSWER_TS}},
        ]
        code, out, _ = self.cli('answers', 'app')
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines()[0], '新回话 2 件：app-1、app-2（只看到一部分就跑 superclaude answers app --again 重看）')

    def test_answers_again_reprints_delivered_within_a_day_and_plain_run_points_to_it(self):
        recent = self.submit()
        old = self.submit(title='前天回的')
        now = ANSWER_TS + 3600
        self.online = [
            {'id': recent['id'], 'doc': recent, 'updated': ANSWER_TS, 'answer': {'choice': 'A', 'note': '', 'ts': ANSWER_TS}},
            {'id': old['id'], 'doc': old, 'updated': ANSWER_TS, 'answer': {'choice': 'A', 'note': '', 'ts': ANSWER_TS - 2 * 86400}},
        ]
        self.assertEqual(self.cli('answers', 'app', now=now)[0], 0)
        code, out, _ = self.cli('answers', 'app', now=now)
        self.assertIn('没有新回话', out)
        self.assertIn('24 小时内送达过 1 件：app-1（重看：superclaude answers app --again）', out)
        code, out, _ = self.cli('answers', 'app', '--again', now=now)
        self.assertEqual(code, 0)
        self.assertIn('[app-1] 发不发 1.0.9', out)
        self.assertNotIn('[app-2]', out)

    def test_answers_without_new_lists_open_and_summary_does_not_deliver(self):
        first = self.submit()
        second = self.submit(title='还没回')
        self.answer_online(first, {'choice': 'A', 'note': '', 'ts': ANSWER_TS})
        self.assertEqual(self.cli('answers', 'app')[0], 0)
        code, out, _ = self.cli('answers', 'app')
        self.assertEqual(code, 0)
        self.assertIn('没有新回话', out)
        self.assertIn('[app-2] 还没回', out)
        code, out, _ = self.cli('answers')
        self.assertEqual(code, 0)
        self.assertIn('1 件没回', out)
        self.assertIn('0 件回了没送达', out)
        self.assertFalse(self.local('app', 2)['delivered'])

    def test_answers_offline_returns_five(self):
        self.submit()
        with mock.patch.object(decide, '_http', side_effect=decide.Unreachable('超时')):
            code, out, _ = self.cli('answers', 'app')
        self.assertEqual(code, 5)
        self.assertIn('没连上拍板页', out)

    def test_paiban_url_never_needs_or_prints_key(self):
        paths.paiban_key_file().unlink()
        code, out, err = self.cli('拍板', '--url')
        self.assertEqual((code, out, err), (0, 'https://paiban.test\n', ''))

    def test_paiban_open_and_copy_keep_key_off_screen(self):
        for args, target in (([], '_open'), (['--copy'], '_copy'), (['paiban'], '_open')):
            with self.subTest(args=args):
                with mock.patch.object(decide, target) as action:
                    code, out, err = self.cli(*(args if args != ['--copy'] else ['拍板'] + args))
                self.assertEqual(code, 0)
                self.assertNotIn(KEY, out + err)
                link = action.call_args.args[0]
                self.assertEqual(link, 'https://paiban.test/#k=' + KEY)
                if args == ['--copy']:
                    self.assertEqual(out, '已复制，到手机上粘贴打开\n')

    def test_os_open_and_pbcopy_use_fixed_executables_and_stdin(self):
        link = 'https://paiban.test/#k=' + KEY
        with mock.patch.object(ext, '_run', return_value=(0, '', '')) as run:
            decide._open(link)
            decide._copy(link)
        self.assertEqual(run.call_args_list[0].args[0], ['/usr/bin/open', link])
        self.assertEqual(run.call_args_list[1].args[0], ['/usr/bin/pbcopy'])   # 钥匙从标准输入给，不进命令行
        self.assertEqual(run.call_args_list[1].kwargs['text_in'], link)
        with mock.patch.object(ext, '_run', return_value=(1, '', '')):   # 命令没成功：说打不开，不带出钥匙
            code, out, err = self.cli('拍板')
        self.assertEqual(code, 5)
        self.assertNotIn(KEY, out + err)

    def test_missing_key_has_exact_message_and_exit_five(self):
        paths.paiban_key_file().unlink()
        for args in (['拍板'], ['拍板', '--copy']):
            with self.subTest(args=args), mock.patch.object(decide, '_open') as opened, mock.patch.object(decide, '_copy') as copied:
                code, out, err = self.cli(*args)
            self.assertEqual((code, out, err), (5, '还没有钥匙文件，拍板页还没装好\n', ''))
            opened.assert_not_called()
            copied.assert_not_called()

    def test_real_http_uses_browser_agent_auth_json_and_timeout(self):
        response = mock.Mock()
        response.status = 200
        response.read.return_value = b'{"ok":true}'
        response.__enter__ = lambda s: s
        response.__exit__ = lambda *a: False
        with mock.patch.object(decide.urllib.request, 'urlopen', return_value=response) as urlopen:
            status, body = self.real_http('PUT', '/api/items/app-1', {'title': 'x'})
        self.assertEqual((status, body), (200, b'{"ok":true}'))
        request = urlopen.call_args.args[0]
        self.assertEqual(urlopen.call_args.kwargs['timeout'], 30)
        with mock.patch.object(decide.urllib.request, 'urlopen', return_value=response) as urlopen:
            self.real_http('PUT', '/api/files/app-1/f1.mp4', b'video')
        self.assertEqual(urlopen.call_args.kwargs['timeout'], 120)   # 附件按总时长算，要给够
        self.assertEqual(request.full_url, 'https://paiban.test/api/items/app-1')
        self.assertEqual(request.get_header('Authorization'), 'Bearer ' + KEY)
        self.assertNotIn('Python', request.get_header('User-agent'))
        self.assertEqual(request.get_header('Content-type'), 'application/json')
        self.assertEqual(json.loads(request.data.decode()), {'title': 'x'})

    def test_real_http_errors_are_chinese_and_never_contain_key(self):
        errors = [
            urllib.error.URLError('offline'),
            TimeoutError('timeout'),
            urllib.error.HTTPError('https://paiban.test/api/items', 403, 'Forbidden', {}, io.BytesIO(b'{}')),
            ValueError('不得带出钥匙 ' + KEY),
        ]
        for error in errors:
            with self.subTest(error=type(error).__name__):
                with mock.patch.object(decide.urllib.request, 'urlopen', side_effect=error):
                    with self.assertRaises(decide.Unreachable) as caught:
                        self.real_http('GET', '/api/items')
                self.assertTrue(str(caught.exception))
                self.assertNotIn(KEY, str(caught.exception))
        with mock.patch.object(decide, '_http', side_effect=decide.Unreachable('拍板页返回错误（HTTP 500）')):
            code, out, err = self.cli('ask', 'app', self.input_file({'title': 'x'}))
        self.assertEqual(code, 5)
        self.assertNotIn(KEY, out + err)

    def test_inbox_lists_decisions_before_legacy_report_asks_without_network(self):
        report = paths.reports_dir('app') / '20261127-1200.md'
        report.parent.mkdir(parents=True)
        report.write_text('等回答\n\n## 要老板定\n- 旧写法的一件事\n', encoding='utf-8')
        self.submit(options=[{'key': 'A', 'label': '发布', 'desc': ''}, {'key': 'B', 'label': '等等', 'desc': ''}], recommend='A')
        before = len(self.requests)
        lines = pane.inbox_lines()
        self.assertEqual(len(self.requests), before)
        self.assertEqual(lines[0], '拍板页 https://paiban.test（1 件没回）')
        text = '\n'.join(lines)
        self.assertIn('    • [app-1] 发不发 1.0.9｜A 发布 / B 等等｜推荐 A', text)
        self.assertNotIn('• •', text)
        self.assertLess(text.index('[app-1]'), text.index('旧写法的一件事'))

    def legacy_report(self):
        report = paths.reports_dir('app') / '20261127-1200.md'
        report.parent.mkdir(parents=True)
        report.write_text('等回答\n\n## 要老板定\n- 发不发 1.0.9｜发 / 等 | 推荐发\n- 旧写法的一件事\n', encoding='utf-8')

    def test_inbox_skips_legacy_ask_already_filed_on_paiban(self):
        # 真事：数据组三件搬上拍板页后，旧汇报小节里那三行又各列了一遍
        self.legacy_report()
        self.submit()
        text = '\n'.join(pane.inbox_lines())
        self.assertEqual(text.count('发不发 1.0.9'), 1)
        self.assertIn('• [app-1] 发不发 1.0.9', text)
        self.assertIn('• 旧写法的一件事', text)   # 没搬上去的照旧列

    def test_inbox_answered_item_does_not_come_back_as_legacy_ask(self):
        # 他在拍板页上回了、回话还没送到 leader：旧汇报小节里同一件事不能再冒出来当成没定
        self.legacy_report()
        self.answer_online(self.submit(), {'choice': 'A', 'note': '', 'ts': ANSWER_TS})
        decide.sync()
        self.assertEqual(self.local('app', 1)['state'], 'answered')
        text = '\n'.join(pane.inbox_lines())
        self.assertNotIn('发不发 1.0.9', text)
        self.assertIn('• 旧写法的一件事', text)

    def test_inbox_zero_decisions_says_none(self):
        self.assertEqual(pane.inbox_lines()[0], '拍板页 https://paiban.test（没有等你定的）')

    def test_one_rejected_item_does_not_block_other_answers(self):
        # 一件事拍板页死活不收（比如太大）：别的事的回话照样取得回来，汇总里报数
        good = self.submit()
        bad = self.submit(title='太大的一件')
        doc = self.local('app', 2)
        doc['pushed'] = False
        (paths.decisions_dir() / 'app' / '2.json').write_text(json.dumps(doc, ensure_ascii=False), encoding='utf-8')
        self.answer_online(good, {'choice': 'A', 'note': '', 'ts': ANSWER_TS})

        def reject_second(method, path, body=None, headers=None):
            if path == '/api/items/' + bad['id']:
                raise decide.Rejected('拍板页没收下')
            return self._http(method, path, body, headers)

        with mock.patch.object(decide, '_http', side_effect=reject_second):
            decide.sync()
            code, out, _ = self.cli('answers')
        self.assertEqual(self.local('app', 1)['state'], 'answered')
        self.assertFalse(self.local('app', 2)['pushed'])
        self.assertEqual((code, out), (0, '1 件没回，1 件回了没送达，1 件没推上拍板页\n'))

    def test_lost_attachment_does_not_block_other_answers(self):
        attachment = self.tmp / 'a.png'
        attachment.write_bytes(b'png')
        with mock.patch.object(decide, '_http', side_effect=decide.Unreachable('连不上')):
            self.cli('ask', 'app', self.input_file({'title': '带图的', 'files': [str(attachment)]}))
        attachment.unlink()
        good = self.submit(title='没图的')
        self.answer_online(good, {'choice': 'B', 'note': '', 'ts': ANSWER_TS})
        decide.sync()
        self.assertEqual(self.local('app', 2)['answer']['choice'], 'B')

    def test_rejected_submit_says_why_and_how_to_fix(self):
        error = urllib.error.HTTPError('https://paiban.test/api/items/app-1', 400, 'Bad', {},
                                       io.BytesIO('{"error":"事项要是一个 JSON 对象，且不超过 1MB"}'.encode()))
        with mock.patch.object(decide.urllib.request, 'urlopen', side_effect=error), mock.patch.object(decide, '_http', self.real_http):
            code, out, err = self.cli('ask', 'app', self.input_file({'title': 'x'}))
        self.assertEqual(code, 5)
        self.assertIn('/api/items/app-1（HTTP 400）：事项要是一个 JSON 对象，且不超过 1MB', out)
        self.assertIn('ask --update', out)
        self.assertNotIn('下次同步会补推', out)
        self.assertNotIn(KEY, out + err)
        self.assertFalse(self.local('app', 1)['pushed'])

    def test_withdrawn_item_is_not_revived_by_an_earlier_answer(self):
        item = self.submit()
        self.answer_online(item, {'choice': 'A', 'note': '', 'ts': ANSWER_TS})
        decide.withdraw(item['id'], '不需要了')   # 他已经点过，leader 还没取就撤了
        decide.sync()
        local = self.local('app', 1)
        self.assertEqual(local['state'], 'withdrawn')
        self.assertEqual(local['answer']['choice'], 'A')   # 他回过什么仍然记着
        self.assertIn('没有新回话', self.cli('answers', 'app')[1])

    def test_broken_or_misnamed_local_file_is_skipped(self):
        self.submit()
        folder = paths.decisions_dir() / 'app'
        (folder / '2.json').write_text('{坏的', encoding='utf-8')
        (folder / '3.json').write_text(json.dumps({'id': 'app-9', 'title': '编号对不上'}), encoding='utf-8')
        self.assertEqual([x['id'] for x in decide.local_items()], ['app-1'])
        decide.sync()
        self.assertEqual(pane.inbox_lines()[0], '拍板页 https://paiban.test（1 件没回）')

    def test_console_item_shows_its_own_name_as_dept(self):
        console = next(p for p in roster.load()['people'] if p['role'] == 'console')
        item = decide.submit(console['id'], {'title': '系统的一件事'}, now=NOW)
        self.assertEqual(item['dept'], console['name'])

    def test_card_names_the_readers_own_id(self):
        doc = roster.load()
        text = card.text_for(doc, '2b494d3a-ecb8-56a2-b310-fc6cd3f96c66')
        pid = roster.by_sid(doc, '2b494d3a-ecb8-56a2-b310-fc6cd3f96c66')['id']
        self.assertIn('`superclaude ask %s <事项.json>`' % pid, text)
        self.assertIn('`superclaude answers %s`' % pid, text)
        self.assertNotIn('<你的编号>', text)

    def test_card_tells_leader_and_console_to_use_ask(self):
        doc = roster.load()
        for sid in ('2b494d3a-ecb8-56a2-b310-fc6cd3f96c66', 'f728e59b-68c2-50fc-8221-f1235fa5f821'):
            text = card.text_for(doc, sid)
            self.assertIn('superclaude ask', text)
            self.assertIn('superclaude answers', text)
            self.assertNotIn('claude.ai 网页让他在上面点选', text.replace('不要另发 claude.ai 网页让他在上面点选', ''))

    def test_2_5_answers_push_failure_does_not_half_persist_or_reprint(self):
        first = self.submit(title='第一件事')
        second = self.submit(title='第二件事')
        ans1 = {'choice': 'A', 'note': '', 'ts': ANSWER_TS}
        ans2 = {'choice': 'B', 'note': '', 'ts': ANSWER_TS}
        self.answer_online(first, ans1)
        online_first = list(self.online)
        self.answer_online(second, ans2)
        self.online = online_first + list(self.online)

        def fail_put_first(method, path, body=None, headers=None):
            if method == 'PUT' and path == '/api/items/' + first['id'] and isinstance(body, dict) and body.get('delivered'):
                raise decide.Unreachable('回推第一件时断网')
            return self._http(method, path, body, headers)

        with mock.patch.object(decide, '_http', side_effect=fail_put_first):
            code1, out1, _ = self.cli('answers', 'app')
        self.assertEqual(code1, 0, out1)
        self.assertIn('[app-1] 第一件事', out1)
        self.assertIn('[app-2] 第二件事', out1)
        self.assertTrue(self.local('app', 1)['delivered'])
        self.assertTrue(self.local('app', 2)['delivered'])
        self.assertFalse(self.local('app', 1)['pushed'])
        self.assertTrue(self.local('app', 2)['pushed'])

        code2, out2, _ = self.cli('answers', 'app')
        self.assertEqual(code2, 0, out2)
        self.assertIn('没有新回话', out2)
        self.assertNotIn('他选了：B', out2)



class TestDeliver(TestDecide):
    """回话自动送达：任务栏每分钟那一轮调 decide.deliver()。"""

    def setUp(self):
        super().setUp()
        self.restart_patch = mock.patch.object(call, 'restart_idle', return_value=('woke', '重连了（后台编号 ab12cd34），已带上回话'))
        self.restart = self.restart_patch.start()
        self.addCleanup(self.restart_patch.stop)
        stuck = mock.patch.object(resume, 'limit_event', return_value=None)
        self.stuck = stuck.start()
        self.addCleanup(stuck.stop)

    def he_answers(self, item, choice='A', note='就这么办', ts=ANSWER_TS):
        self.online = [row for row in self.online if row['id'] != item['id']]
        self.online.append({'id': item['id'], 'doc': {}, 'updated': ts, 'answer': {'choice': choice, 'note': note, 'ts': ts}})

    def test_nothing_pending_means_no_network_at_all(self):
        self.assertEqual(decide.deliver(now=ANSWER_TS), [])
        item = self.submit()
        decide.withdraw(item['id'])
        self.requests[:] = []
        self.assertEqual(decide.deliver(now=ANSWER_TS), [])
        self.assertEqual(self.requests, [])
        self.restart.assert_not_called()

    def test_waits_two_quiet_minutes_then_wakes_with_his_words_and_marks_delivered(self):
        item = self.submit()
        self.he_answers(item)
        self.assertEqual(decide.deliver(now=ANSWER_TS + 119), [])
        self.restart.assert_not_called()
        self.assertFalse(self.local('app', 1)['delivered'])
        out = decide.deliver(now=ANSWER_TS + 121)
        person, text = self.restart.call_args.args
        self.assertEqual(person['id'], 'app')
        self.assertIn('【拍板页回话】老板在拍板页上回了下面 1 件。这是他本人点的原话，只对这些事和这些选项有效', text)
        self.assertIn('[app-1] 发不发 1.0.9\n他选了：A（同意）\n他的原话：就这么办\n回话时间：11-28 09:12', text)
        self.assertEqual([(p['id'], t) for p, t in out], [('app', '送回话 1 件：重连了（后台编号 ab12cd34），已带上回话')])
        local = self.local('app', 1)
        self.assertTrue(local['delivered'] and local['pushed'])
        put = [r for r in self.requests if r['path'] == '/api/items/app-1'][-1]
        self.assertTrue(put['body']['delivered'])   # 网页上变成「提的人已收到」
        self.assertEqual(decide.deliver(now=ANSWER_TS + 300), [])
        self.assertEqual(self.restart.call_count, 1)   # 送过的不再送
        self.assertIn('没有新回话', self.cli('answers', 'app')[1])

    def test_several_items_of_one_dept_go_in_one_wake_after_the_last_click(self):
        first, second = self.submit(), self.submit(title='第二件')
        self.he_answers(first, ts=ANSWER_TS)
        self.he_answers(second, 'B', '', ts=ANSWER_TS + 100)
        self.assertEqual(decide.deliver(now=ANSWER_TS + 130), [])   # 第二件才点了 30 秒：一起等
        decide.deliver(now=ANSWER_TS + 221)
        self.assertEqual(self.restart.call_count, 1)
        text = self.restart.call_args.args[1]
        self.assertIn('下面 2 件', text); self.assertIn('[app-1]', text); self.assertIn('[app-2] 第二件\n他选了：B（不同意）', text)

    def test_session_past_the_handoff_line_is_not_poked(self):
        self.he_answers(self.submit())
        with mock.patch.object(call, 'history_tokens', return_value=card.HANDOFF_AT + 1):
            self.assertEqual(decide.deliver(now=ANSWER_TS + 200), [])
        self.restart.assert_not_called()
        local = self.local('app', 1)
        self.assertFalse(local['delivered']); self.assertNotIn('tries', local)
        with mock.patch.object(call, 'history_tokens', return_value=card.HANDOFF_AT):   # 换班后（或压缩后）短了：照送
            self.assertEqual(len(decide.deliver(now=ANSWER_TS + 260)), 1)

    def test_busy_session_is_left_alone_and_gets_it_once_idle(self):
        self.he_answers(self.submit())
        self.restart.return_value = ('skip', '会话在忙')
        self.assertEqual(decide.deliver(now=ANSWER_TS + 200), [])
        local = self.local('app', 1)
        self.assertFalse(local['delivered']); self.assertNotIn('tries', local)
        self.restart.return_value = ('woke', '重连了')
        self.assertEqual(len(decide.deliver(now=ANSWER_TS + 260)), 1)
        self.assertTrue(self.local('app', 1)['delivered'])

    def test_session_stuck_on_quota_is_left_to_resume(self):
        self.he_answers(self.submit())
        self.stuck.return_value = {'uuid': 'u', 'ts': 1, 'kind': 'hard', 'reset': None}
        self.assertEqual(decide.deliver(now=ANSWER_TS + 200), [])
        self.restart.assert_not_called()

    def test_gives_up_after_three_failures_but_answers_still_fetches_it(self):
        self.he_answers(self.submit())
        self.restart.return_value = ('fail', '原进程一直没退出')
        for i in range(5):
            decide.deliver(now=ANSWER_TS + 200 + 60 * i)
        self.assertEqual(self.restart.call_count, 3)
        self.assertEqual(self.local('app', 1)['tries'], 3)
        code, out, _ = self.cli('answers', 'app')
        self.assertIn('他选了：A（同意）', out)

    def test_changed_mind_after_delivery_is_delivered_again(self):
        item = self.submit()
        self.he_answers(item)
        decide.deliver(now=ANSWER_TS + 200)
        self.he_answers(item, 'B', '还是等等', ts=ANSWER_TS + 500)
        decide.deliver(now=ANSWER_TS + 700)
        self.assertEqual(self.restart.call_count, 2)
        self.assertIn('他选了：B（不同意）\n他的原话：还是等等', self.restart.call_args.args[1])

    def test_offline_or_archived_owner_does_nothing(self):
        self.he_answers(self.submit())
        with mock.patch.object(decide, '_http', side_effect=decide.Unreachable('断网')):
            self.assertEqual(decide.deliver(now=ANSWER_TS + 200), [])
        roster.update(lambda d: roster.by_id(d, 'app').update(archived=True))
        self.assertEqual(decide.deliver(now=ANSWER_TS + 200), [])
        self.restart.assert_not_called()

    def test_resume_tick_runs_delivery_logs_it_and_survives_its_errors(self):
        person = roster.by_id(roster.load(), 'app')
        with mock.patch.object(decide, 'deliver', return_value=[(person, '送回话 1 件：重连了')]) as deliver:
            self.assertEqual(resume.run('auto')[0], 0)
            deliver.assert_called_once_with()
        self.assertIn('送回话 1 件：重连了', (paths.cache_dir() / 'resume.log').read_text(encoding='utf-8'))
        with mock.patch.object(decide, 'deliver', side_effect=RuntimeError('炸了')):
            self.assertEqual(resume.run('auto')[0], 0)
        with mock.patch.object(decide, 'deliver') as deliver:
            resume.run('list')
            deliver.assert_not_called()   # 只看不叫的时候不送


class TestDecideBin(Case):
    def setUp(self):
        super().setUp()
        loader = importlib.machinery.SourceFileLoader('superclaude_decide_test', str(paths.repo() / 'bin' / 'superclaude'))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        self.sc = importlib.util.module_from_spec(spec)
        loader.exec_module(self.sc)

    def test_three_commands_and_aliases_reach_decide(self):
        for args in (['ask', 'app', 'x.json'], ['上报', 'app', 'x.json'], ['answers', 'app'], ['回话', 'app'], ['拍板'], ['paiban', '--copy']):
            with self.subTest(args=args), mock.patch.object(self.sc.decide, 'main', return_value=7) as command:
                self.assertEqual(self.sc.main(args), 7)
                command.assert_called_once_with(args)

    def test_bin_runs_ask_and_summary_with_fake_http(self):
        roster.load()
        paths.paiban_key_file().write_text(KEY, encoding='utf-8')
        source = self.tmp / 'item.json'
        source.write_text(json.dumps({'title': '从入口上报'}), encoding='utf-8')

        def http(method, path, body=None, headers=None):
            if method == 'GET':
                return 200, b'{"items":[],"now":1}'
            return 200, b'{"ok":true}'

        with mock.patch.object(self.sc.decide, '_http', side_effect=http):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(self.sc.main(['ask', 'app', str(source)]), 0)
                self.assertEqual(self.sc.main(['answers']), 0)
                self.assertEqual(self.sc.main(['拍板', '--url']), 0)
        self.assertIn('已上报 app-1：从入口上报', out.getvalue())
        self.assertIn('1 件没回，0 件回了没送达', out.getvalue())
        self.assertIn('https://paiban.test\n', out.getvalue())
        self.assertNotIn(KEY, out.getvalue())
        self.assertTrue((paths.decisions_dir() / 'app' / '1.json').is_file())

    def test_inbox_sync_failure_is_only_a_tail_note(self):
        with mock.patch.object(self.sc.decide, 'sync', side_effect=self.sc.decide.Unreachable('连不上')), \
                mock.patch.object(self.sc.pane, 'inbox_lines', return_value=['本机清单']):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = self.sc.main(['inbox'])
        self.assertEqual(code, 0)
        self.assertEqual(out.getvalue(), '本机清单\n（没连上拍板页，以上是本机记录）\n')


for _name in [n for n in dir(TestDecide) if n.startswith('test_')]:   # TestDeliver 只借父类的搭台和小工具，父类的用例不重跑一遍
    setattr(TestDeliver, _name, None)
