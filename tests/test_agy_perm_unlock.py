import fcntl
import json
import os
import signal
import time
from pathlib import Path
from unittest import mock

from company import agy, agyrun, ext, mail, paths, roster
from tests.helpers import Case


class TestAgyPermAndAutoUnlock(Case):
    def setUp(self):
        super().setUp()
        self.mem = self.tmp / 'memory'
        self.mem.mkdir(parents=True, exist_ok=True)
        (self.mem / 'MEMORY.md').write_text('# 核心记忆\n', encoding='utf-8')
        self.addCleanup(self._restore, {'COMPANY_MEMORY': os.environ.get('COMPANY_MEMORY')})
        os.environ['COMPANY_MEMORY'] = str(self.mem)
        self.fake('agents.json', '[]')
        self.fake('agy_conv_list', 'Saved conversations: 0\n')
        paths.usage_file().write_text('{}', encoding='utf-8')
        roster.load()

    def _setup_agy_person(self, pid='app', sid='5b140000-7777-4888-9999-000000000a01'):
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, pid).update(engine='Agy', sid=sid),
        ))
        return roster.by_id(roster.load(), pid)

    def _write_transcript(self, sid, rec, mtime):
        p = paths.agy_brain_dir() / sid / '.system_generated' / 'logs' / 'transcript.jsonl'
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(rec, ensure_ascii=False) + '\n', encoding='utf-8')
        os.utime(str(p), (mtime, mtime))
        return p

    def test_role_agy_passes_dangerously_skip_permissions_while_helper_does_not(self):
        captured = {}

        def fake_call(argv, **kw):
            captured['interactive'] = list(argv)
            return 0

        with mock.patch.object(ext.subprocess, 'call', side_effect=fake_call):
            rc = ext.agy_interactive(self.tmp, 'gemini-4-carbon-high', '5b140000-7777-4888-9999-000000000a01')
        self.assertEqual(rc, 0)
        self.assertIn('--mode', captured['interactive'])
        self.assertIn('--dangerously-skip-permissions', captured['interactive'])
        self.assertIn('--remote-control', captured['interactive'])

        class FakeProc:
            def __init__(self, argv, **kw):
                captured['stream'] = list(argv)
                r_fd, w_fd = os.pipe()
                os.write(w_fd, b'{"event":"result","result":{"status":"SUCCESS","response":"OK"}}\n')
                os.close(w_fd)
                self.stdout = os.fdopen(r_fd, 'rb')
                self.pid = os.getpid()
                self.returncode = 0

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

        with mock.patch.object(ext.subprocess, 'Popen', side_effect=FakeProc), \
                mock.patch.object(ext, '_stop_group'):
            rc_s, to_s, _ = ext.agy_stream_turn('hi', self.tmp, 'gemini-4-neon-xhigh', 60)
        self.assertEqual((rc_s, to_s), (0, False))
        self.assertIn('--dangerously-skip-permissions', captured['stream'])
        self.assertIn('--mode', captured['stream'])

        # 外包 assist agy 保持原权限边界，不带 --dangerously-skip-permissions
        self.assertNotIn('--dangerously-skip-permissions', agy.argv('task', 'gemini-4-neon-high', 60))

    def test_try_release_idle_open_happy_path_and_all_guards(self):
        sid = '5b140000-7777-4888-9999-000000000a01'
        person = self._setup_agy_person('app', sid)
        now = 10000.0
        idle_rec = {'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'content': 'ok'}
        tpath = self._write_transcript(sid, idle_rec, now - 300.0)

        open_pid = 88001
        agy_pid = 88002
        base_st = {
            'holder': 'open', 'pid': open_pid, 'started_at': now - 300.0,
            'zellij_session': 'SuperCompany', 'auto_release_pid': 0,
        }
        agyrun.write_state('app', base_st)
        procs_idle = [
            (open_pid, 70000, '/usr/bin/python3 /repo/bin/superclaude agy-open app --wait'),
            (agy_pid, open_pid, '/bin/agy --mode auto --dangerously-skip-permissions --conversation %s' % sid),
        ]
        tabs_other = [('zongkong', True, 0), ('app', False, 1)]

        # 1. 当前就在 app 标签页 -> 不释放
        with mock.patch.object(ext, 'tabs_in_session', return_value=[('zongkong', False, 0), ('app', True, 1)]), \
                mock.patch.object(ext, 'proc_table', return_value=procs_idle), \
                mock.patch.object(ext, 'terminate_pid') as term:
            self.assertFalse(agyrun.try_release_idle_open(person, base_st, now=now))
            term.assert_not_called()

        # 2. 非 zellij 独立终端（zellij_session 为空）或查不到标签页 -> 不释放
        with mock.patch.object(ext, 'terminate_pid') as term:
            self.assertFalse(agyrun.try_release_idle_open(person, dict(base_st, zellij_session=''), now=now))
            with mock.patch.object(ext, 'tabs_in_session', return_value=None):
                self.assertFalse(agyrun.try_release_idle_open(person, base_st, now=now))
            term.assert_not_called()

        # 3. 刚打开不到 120 秒 -> 不释放
        with mock.patch.object(ext, 'tabs_in_session', return_value=tabs_other), \
                mock.patch.object(ext, 'proc_table', return_value=procs_idle), \
                mock.patch.object(ext, 'terminate_pid') as term:
            self.assertFalse(agyrun.try_release_idle_open(person, dict(base_st, started_at=now - 30.0), now=now))
            term.assert_not_called()

        # 4. 对话记录刚更新 / 正在调工具（tool_calls 非空）/ 未 DONE -> 不释放
        os.utime(str(tpath), (now - 10.0, now - 10.0))
        with mock.patch.object(ext, 'tabs_in_session', return_value=tabs_other), \
                mock.patch.object(ext, 'proc_table', return_value=procs_idle), \
                mock.patch.object(ext, 'terminate_pid') as term:
            self.assertFalse(agyrun.try_release_idle_open(person, base_st, now=now))
            tpath.write_text(json.dumps({'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'tool_calls': [{'name': 'run'}]}) + '\n', encoding='utf-8')
            os.utime(str(tpath), (now - 300.0, now - 300.0))
            self.assertFalse(agyrun.try_release_idle_open(person, base_st, now=now))
            term.assert_not_called()

        # 恢复为空闲已完成记录
        tpath.write_text(json.dumps(idle_rec) + '\n', encoding='utf-8')
        os.utime(str(tpath), (now - 300.0, now - 300.0))

        # 5. agy 有在跑子进程（后台任务 / 外包）-> 不释放
        procs_with_child = procs_idle + [(88003, agy_pid, 'superclaude assist deepseek zongkong task.md')]
        with mock.patch.object(ext, 'tabs_in_session', return_value=tabs_other), \
                mock.patch.object(ext, 'proc_table', return_value=procs_with_child), \
                mock.patch.object(ext, 'terminate_pid') as term:
            self.assertFalse(agyrun.try_release_idle_open(person, base_st, now=now))
            term.assert_not_called()

        # 6. 进程名是别的岗位（app-3d 不是 app）或标签页已被改名 -> 不释放
        procs_wrong_pid = [
            (open_pid, 70000, '/usr/bin/python3 /repo/bin/superclaude agy-open app-3d --wait'),
            (agy_pid, open_pid, '/bin/agy --mode auto --conversation %s' % sid),
        ]
        with mock.patch.object(ext, 'tabs_in_session', return_value=tabs_other), \
                mock.patch.object(ext, 'proc_table', return_value=procs_wrong_pid), \
                mock.patch.object(ext, 'terminate_pid') as term:
            self.assertFalse(agyrun.try_release_idle_open(person, base_st, now=now))
            term.assert_not_called()
        with mock.patch.object(ext, 'tabs_in_session', return_value=[('zongkong', True, 0), ('renamed', False, 1)]), \
                mock.patch.object(ext, 'proc_table', return_value=procs_idle), \
                mock.patch.object(ext, 'terminate_pid') as term:
            self.assertFalse(agyrun.try_release_idle_open(person, base_st, now=now))
            term.assert_not_called()

        # 6b. --conversation=<sid> 等号写法同样识别
        procs_eq = [
            (open_pid, 70000, '/usr/bin/python3 /repo/bin/superclaude agy-open app --wait'),
            (agy_pid, open_pid, '/bin/agy --mode auto --conversation=%s' % sid),
        ]
        with mock.patch.object(ext, 'tabs_in_session', return_value=tabs_other), \
                mock.patch.object(ext, 'proc_table', return_value=procs_eq), \
                mock.patch.object(ext, 'terminate_pid', return_value=True) as term:
            self.assertTrue(agyrun.try_release_idle_open(person, base_st, now=now))
            term.assert_called_once_with(agy_pid)
        agyrun.write_state('app', base_st)

        # 7. 全部条件满足 -> 温和发 SIGTERM 给 agy_pid 并记录 auto_release_pid；冷却期内不重复发
        with mock.patch.object(ext, 'tabs_in_session', return_value=tabs_other), \
                mock.patch.object(ext, 'proc_table', return_value=procs_idle), \
                mock.patch.object(ext, 'terminate_pid', return_value=True) as term:
            self.assertTrue(agyrun.try_release_idle_open(person, base_st, now=now))
            term.assert_called_once_with(agy_pid)
            st_after = agyrun.read_state('app')
            self.assertEqual(st_after.get('auto_release_pid'), open_pid)
            # 冷却期内不重复发
            self.assertFalse(agyrun.try_release_idle_open(person, st_after, now=now + 5.0))
            self.assertEqual(term.call_count, 1)

    def test_deliver_tick_auto_releases_idle_open_when_mail_arrives(self):
        sid = '5b140000-7777-4888-9999-000000000a01'
        self._setup_agy_person('app', sid)
        now = 20000.0
        self._write_transcript(sid, {'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'content': 'done'}, now - 240.0)
        mail.enqueue('app', '新任务通知', sender='老板', now=now - 1.0)
        open_pid, agy_pid = 91001, 91002
        agyrun.write_state('app', {
            'holder': 'open', 'pid': open_pid, 'started_at': now - 240.0,
            'zellij_session': 'SuperCompany', 'auto_release_pid': 0,
        })
        lp = agyrun._lock_path('app')
        lp.parent.mkdir(parents=True, exist_ok=True)
        procs = [
            (open_pid, 70000, '/usr/bin/python3 /repo/bin/superclaude agy-open app --wait'),
            (agy_pid, open_pid, '/bin/agy --mode auto --dangerously-skip-permissions --conversation %s' % sid),
        ]
        with open(str(lp), 'a') as fh:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with mock.patch.object(ext, 'tabs_in_session', return_value=[('zongkong', True, 0), ('app', False, 1)]), \
                    mock.patch.object(ext, 'proc_table', return_value=procs), \
                    mock.patch.object(ext, 'terminate_pid', return_value=True) as term:
                actions = mail.deliver_tick(now=now)
        self.assertIn(('agy-release-open', 'app'), actions)
        term.assert_called_once_with(agy_pid)

    def test_open_interactive_treats_auto_release_sigterm_as_clean_exit_with_note(self):
        sid = '5b140000-7777-4888-9999-000000000a01'
        self._setup_agy_person('app', sid)

        def fake_inter(cwd, model, s):
            self.assertEqual(agyrun.read_state('app').get('zellij_session'), 'SuperCompany')
            agyrun.update_state('app', auto_release_pid=os.getpid())
            return -signal.SIGTERM

        with mock.patch.dict(os.environ, {'ZELLIJ_SESSION_NAME': 'SuperCompany', 'COMPANY_PANE_PID': 'app'}), \
                mock.patch.object(ext, 'agy_active_conversations', return_value=set()), \
                mock.patch.object(ext, 'agy_interactive', side_effect=fake_inter), \
                mock.patch.object(mail, 'maybe_start') as kick:
            rc = agyrun.open_interactive('app')
        self.assertEqual(rc, 0)
        self.assertEqual(agyrun.take_open_note('app'), agyrun.AUTO_RELEASE_NOTE)
        st = agyrun.read_state('app')
        self.assertEqual(st.get('holder'), '')
        self.assertEqual(st.get('zellij_session'), '')
        self.assertEqual(st.get('auto_release_pid'), 0)
        self.assertEqual(st.get('auto_release_at'), 0.0)
        kick.assert_called()

        # 143 退出码（SIGTERM 被捕获转 128+15）同样按正常自动释锁处理
        def fake_inter_143(cwd, model, s):
            agyrun.update_state('app', auto_release_pid=os.getpid(), auto_release_at=time.time())
            return 143

        with mock.patch.dict(os.environ, {'ZELLIJ_SESSION_NAME': 'SuperCompany', 'COMPANY_PANE_PID': 'app'}), \
                mock.patch.object(ext, 'agy_active_conversations', return_value=set()), \
                mock.patch.object(ext, 'agy_interactive', side_effect=fake_inter_143), \
                mock.patch.object(mail, 'maybe_start'):
            self.assertEqual(agyrun.open_interactive('app'), 0)
        self.assertEqual(agyrun.take_open_note('app'), agyrun.AUTO_RELEASE_NOTE)

        # 非任务栏 pane 手工敲 agy-open（即使在 zellij 里）：不记 zellij_session，永不自动释放
        seen_sess = []
        with mock.patch.dict(os.environ, {'ZELLIJ_SESSION_NAME': 'SuperCompany', 'COMPANY_PANE_PID': 'zongkong'}), \
                mock.patch.object(ext, 'agy_active_conversations', return_value=set()), \
                mock.patch.object(ext, 'agy_interactive', side_effect=lambda *a: (seen_sess.append(agyrun.read_state('app').get('zellij_session')), 0)[1]), \
                mock.patch.object(mail, 'maybe_start'):
            self.assertEqual(agyrun.open_interactive('app'), 0)
        self.assertEqual(seen_sess, [''])

        # 非自动释放的真实 SIGTERM 仍按异常退出记录
        with mock.patch.dict(os.environ, {'ZELLIJ_SESSION_NAME': 'SuperCompany', 'COMPANY_PANE_PID': 'app'}), \
                mock.patch.object(ext, 'agy_active_conversations', return_value=set()), \
                mock.patch.object(ext, 'agy_interactive', return_value=-signal.SIGTERM), \
                mock.patch('builtins.print'), \
                mock.patch.object(mail, 'maybe_start'):
            rc_err = agyrun.open_interactive('app')
        self.assertEqual(rc_err, -signal.SIGTERM)
        self.assertIn('异常退出', agyrun.take_open_note('app'))

    def test_helper_rejected_in_role_agy_entries_and_ext_helpers_parse_cleanly(self):
        # 外包 Agy 编号不能从岗位入口拿 --dangerously-skip-permissions
        self.assertEqual(agyrun.open_interactive('agy'), agyrun.OPEN_REFUSED)
        self.assertIn('外包', agyrun.take_open_note('agy'))
        with mock.patch.object(ext, 'agy_stream_turn') as turn:
            self.assertEqual(agyrun.run_loop('agy'), 0)
            turn.assert_not_called()

        # ext.tabs_in_session 走真实假 zellij --session 解析
        self.fake('tabs.txt', 'zongkong\napp\n')
        self.fake('active_tab', 'zongkong\n')
        self.assertEqual(ext.tabs_in_session('SuperCompany'), [('zongkong', True, 0), ('app', False, 1)])
        self.assertIsNone(ext.tabs_in_session(''))

        # ext.proc_table 真实解析 ps 输出 + terminate_pid 守卫
        with mock.patch.object(ext, '_run', return_value=(0, '', '  123 1 /bin/foo --bar\n bad line\n 456 123 /bin/agy\n')):
            self.assertEqual(ext.proc_table(), [(123, 1, '/bin/foo --bar'), (456, 123, '/bin/agy')])
        self.assertFalse(ext.terminate_pid(1))
        self.assertFalse(ext.terminate_pid(os.getpid()))
        self.assertFalse(ext.terminate_pid(True))
