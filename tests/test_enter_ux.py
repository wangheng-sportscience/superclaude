import fcntl
import io
import os
import pty
import signal
import threading
import time
from unittest import mock

from company import agyrun, ext, moved, pane, paths, roster, status
from tests.helpers import Case

SYNTH_SID = '5b140000-8888-4999-aaaa-000000000e01'


class TestEnterUX(Case):
    def setUp(self):
        super().setUp()
        for sig in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))
        self.fake('agents.json', '[]')
        self.fake('agy_conv_list', 'Saved conversations: 0\n')
        paths.usage_file().write_text('{}', encoding='utf-8')
        roster.load()

    def test_pure_agy_post_skips_claude_snapshot_and_moved_adopt_while_transition_keeps_it(self):
        roster.update(lambda d: (
            d.update(engine='Agy'),
            roster.by_id(d, 'zongkong').update(engine='Agy', sid=SYNTH_SID),
        ))
        with mock.patch.object(status, 'snapshot', side_effect=AssertionError('纯 Agy 岗位不该跑 claude agents')) as snap_spy, \
                mock.patch.object(moved, 'adopt', side_effect=AssertionError('纯 Agy 岗位不该跑 moved.adopt')) as adopt_spy:
            t1, lines1, argv1, up1, sid1 = pane._screen('zongkong', fresh=False)
            t2, lines2, argv2, up2, sid2 = pane._screen('zongkong', fresh=True)
        self.assertEqual(t1, '总裁办公室')
        self.assertEqual((argv1, up1, sid1), (ext.argv_agy_open('zongkong', wait=True), False, SYNTH_SID))
        self.assertEqual((t2, argv2, up2, sid2), ('总裁办公室', ext.argv_agy_open('zongkong', wait=True), False, SYNTH_SID))
        self.assertTrue(lines1 and lines2)
        snap_spy.assert_not_called()
        adopt_spy.assert_not_called()

        # 外包角色或正切回 Claude 的岗位仍正常调 status.snapshot
        with mock.patch.object(status, 'snapshot', wraps=status.snapshot) as snap_helper:
            pane._screen('agy', fresh=False)
        self.assertEqual(snap_helper.call_count, 1)

        roster.update(lambda d: d.update(engine='Claude'))
        with mock.patch.object(status, 'snapshot', wraps=status.snapshot) as snap_back, \
                mock.patch.object(agyrun, 'align_person', return_value=('skip', '稍后再试')):
            pane._screen('zongkong', fresh=True)
        self.assertGreaterEqual(snap_back.call_count, 1)

    def test_enter_prints_immediate_feedback_before_fresh_screen_runs(self):
        out = io.StringIO()
        seen_before_fresh = []

        def fake_screen(pid, fresh=False, size=None):
            if fresh:
                seen_before_fresh.append('正在进入会话……' in out.getvalue())
                return ('t', ['说明'], ext.argv_agy_open('zongkong', wait=True), False, SYNTH_SID)
            return ('t', ['说明'], ext.argv_agy_open('zongkong', wait=True), False, SYNTH_SID)

        steps = [('\n', True), ('', False)]

        class Stdin:
            tty = True

            def readline(self):
                txt, self.tty = steps.pop(0)
                return txt

            def isatty(self):
                return self.tty

            def fileno(self):
                return 0

        with mock.patch.object(pane, '_screen', side_effect=fake_screen), \
                mock.patch.object(pane, '_attach', return_value=(0, False)), \
                mock.patch.object(pane.sys, 'stdin', Stdin()), \
                mock.patch.object(pane.sys, 'stdout', out), \
                mock.patch.object(pane.select, 'select', lambda r, w, x, t: ([r[0]], [], [])):
            pane.run('zongkong')
        self.assertEqual(seen_before_fresh, [True])

    def test_pressing_enter_during_run_lock_wait_prints_live_status_hint(self):
        roster.update(lambda d: (
            d.update(engine='Agy'),
            roster.by_id(d, 'zongkong').update(engine='Agy', sid=SYNTH_SID),
        ))
        agyrun.update_state('zongkong', holder='run', started_at=time.time() - 12.0)
        lp = agyrun._lock_path('zongkong')
        lp.parent.mkdir(parents=True, exist_ok=True)
        fh = open(str(lp), 'a')
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)

        master, slave = pty.openpty()
        self.addCleanup(lambda: None)
        stdin_f = os.fdopen(slave, 'r', encoding='utf-8')
        self.addCleanup(stdin_f.close)
        self.addCleanup(os.close, master)
        os.write(master, b'\n')

        def release_soon():
            time.sleep(0.15)
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()

        t = threading.Thread(target=release_soon)
        out = io.StringIO()
        t.start()
        try:
            with mock.patch.object(agyrun, 'LOCK_POLL_INTERVAL', 0.03), \
                    mock.patch.object(agyrun.sys, 'stdin', stdin_f), \
                    mock.patch.object(agyrun.sys, 'stdout', out):
                with open(str(lp), 'a') as waiter:
                    agyrun._wait_for_run_lock('zongkong', roster.by_id(roster.load(), 'zongkong'), waiter)
        finally:
            t.join(timeout=5)
        self.assertIn('⏳ 后台正在处理信件', out.getvalue())

    def test_pasted_multiline_text_during_wait_is_preserved_not_eaten(self):
        master, slave = pty.openpty()
        stdin_f = os.fdopen(slave, 'r', encoding='utf-8')
        self.addCleanup(stdin_f.close)
        self.addCleanup(os.close, master)
        payload = b'first line\nsecond line\n'
        os.write(master, payload)
        out = io.StringIO()
        pending = [0]
        with mock.patch.object(agyrun.sys, 'stdin', stdin_f), \
                mock.patch.object(agyrun.sys, 'stdout', out):
            # 第一次看到多字节输入：打印提示但不消费任何字节
            self.assertTrue(agyrun._drain_wait_keypress('⏳ 等待提示', pending))
            # 字节数未变时不刷屏重复打印
            self.assertFalse(agyrun._drain_wait_keypress('⏳ 等待提示', pending))
        self.assertEqual(out.getvalue().count('⏳ 等待提示'), 1)
        # 粘贴正文一个字节未丢（规范模式按行返回），后续进入 Agy 仍可完整读出两行
        got = os.read(stdin_f.fileno(), 64) + os.read(stdin_f.fileno(), 64)
        self.assertEqual(got, payload)

