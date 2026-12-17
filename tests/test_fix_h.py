"""任务单 H 回归单测：覆盖 DeepSeek 复审 G 的第 1、2、3、8 条。"""
import fcntl
import io
import json
import subprocess
import sys
import threading
import time
from contextlib import redirect_stdout
from unittest import mock

from company import agyrun, card, decide, ext, mail, pane, paths, render, roster
from tests.helpers import Case

AGY_SID = '5b140000-1111-4222-8333-000000000801'
AGY_SID_2 = '5b140000-1111-4222-8333-000000000802'
OLD_CLAUDE_SID = '11111111-1111-4111-8111-111111111111'


class TestFixH(Case):
    def setUp(self):
        super().setUp()
        self.fake('agents.json', '[]')
        self.fake('agy_conv_list', 'Saved conversations: 0\n')
        paths.usage_file().write_text('{}', encoding='utf-8')
        roster.load()

    def test_h_1_flush_pending_decision_marks_releases_lock_before_push(self):
        t0 = 1700800000.0
        for iid in ('app-91', 'app-92'):
            ip = decide._item_path(iid)
            ip.parent.mkdir(parents=True, exist_ok=True)
            decide._write(ip, {
                'id': iid, 'pid': 'app', 'state': 'answered', 'delivered': False,
                'answer': {'choice': 'A', 'ts': t0},
            })
        agyrun._save_pending_decision_marks({'app-91': {'delivered': True, 'failed': False, 'ts': t0}})

        push_entered = threading.Event()
        allow_push_finish = threading.Event()
        pushed_ids = []

        def slow_push(item, path):
            pushed_ids.append(item.get('id'))
            if item.get('id') == 'app-91':
                push_entered.set()
                allow_push_finish.wait(timeout=3.0)

        orig_write = decide._write

        def fail_92_write(path, item):
            if item.get('id') == 'app-92':
                raise OSError('app-92 写盘失败需记待补标')
            return orig_write(path, item)

        lock_path = paths.cache_dir() / 'pending-decision-marks.lock'
        with mock.patch.object(decide, '_push', side_effect=slow_push), \
                mock.patch.object(decide, '_write', side_effect=fail_92_write):
            t_flush = threading.Thread(target=agyrun.flush_pending_decision_marks)
            t_flush.start()
            try:
                self.assertTrue(push_entered.wait(timeout=2.0), 'flush 未进入 decide._push')

                # 1. 推送卡住期间，另一个进程拿 pending-decision-marks.lock 不会被阻塞
                probe = subprocess.run(
                    [sys.executable, '-c',
                     'import fcntl, sys\n'
                     'f = open(sys.argv[1], "a")\n'
                     'fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)\n'
                     'f.close()\n',
                     str(lock_path)],
                    timeout=1.0,
                )
                self.assertEqual(probe.returncode, 0, '推送期间 pending-decision-marks.lock 仍被持有')

                # 2. 另一个线程调用 mark_decision_refs 写待补标文件也不会被卡住
                writer_done = threading.Event()

                def run_writer():
                    agyrun.mark_decision_refs(['app-92'], delivered=True, ref_ts={'app-92': t0})
                    writer_done.set()

                t_writer = threading.Thread(target=run_writer)
                t_writer.start()
                self.assertTrue(writer_done.wait(timeout=0.8), '推送卡住时另一线程拿锁写待补标被阻塞')
                t_writer.join(timeout=1.0)
            finally:
                allow_push_finish.set()
                t_flush.join(timeout=3.0)

        self.assertEqual(pushed_ids, ['app-91'])
        self.assertTrue(decide._read(decide._item_path('app-91'))['delivered'])
        saved = json.loads(agyrun.pending_decision_marks_file().read_text(encoding='utf-8'))
        self.assertEqual(set(saved), {'app-92'})

    def test_h_2_flush_pending_decision_marks_logs_unexpected_error_with_rate_limit(self):
        t0 = 1700850000.0
        pf = agyrun.pending_decision_marks_file()
        pf.parent.mkdir(parents=True, exist_ok=True)
        pf.write_text('{bad json', encoding='utf-8')

        with mock.patch.object(agyrun.time, 'time', return_value=t0):
            agyrun.flush_pending_decision_marks()
        self.assertTrue(mail._failed_log().is_file(), '锁内异常未写入 failed.log')
        lines_1 = mail._failed_log().read_text(encoding='utf-8').splitlines()
        self.assertEqual(len(lines_1), 1)
        self.assertEqual(pf.read_text(encoding='utf-8'), '{bad json')

        # 60 秒限频窗口内重复触发（含清掉内存缓存模拟跨进程）：不重复追加日志
        with mock.patch.object(agyrun.time, 'time', return_value=t0 + 10.0):
            agyrun.flush_pending_decision_marks()
        mail._idx_err_at.clear()
        with mock.patch.object(agyrun.time, 'time', return_value=t0 + 15.0):
            agyrun.flush_pending_decision_marks()
        self.assertEqual(len(mail._failed_log().read_text(encoding='utf-8').splitlines()), 1)

        # 超过限频窗口后再触发（换用 OSError 场景）：再记一行
        pf.unlink()
        pf.mkdir()
        try:
            with mock.patch.object(agyrun.time, 'time', return_value=t0 + 65.0):
                agyrun.flush_pending_decision_marks()
        finally:
            pf.rmdir()
        lines_2 = mail._failed_log().read_text(encoding='utf-8').splitlines()
        self.assertEqual(len(lines_2), 2)

    def test_h_3_handover_progress_bar_draws_at_least_two_cells_at_37_and_38_columns(self):
        hp = (2, 3, 'DeepSeek 对账', 252)
        for cols in (37, 38):
            with self.subTest(cols=cols):
                first = render.plain(pane._handover_lines(hp, cols)[0])
                self.assertGreaterEqual(first.count('█') + first.count('░'), 2, first)
                self.assertEqual((first.count('█'), first.count('░')), (1, 1), first)
                self.assertLessEqual(2 + render.dw(first), cols, first)

        # 10m05s（文字宽 34 列）在 38 列也至少画 2 格且不超宽
        hp_10m = (2, 3, 'DeepSeek 对账', 605)
        first_38 = render.plain(pane._handover_lines(hp_10m, 38)[0])
        self.assertEqual(first_38.count('█') + first_38.count('░'), 2, first_38)
        self.assertLessEqual(2 + render.dw(first_38), 38, first_38)

        # 装不下 2 格的超窄窗格（<=36 列）退化为纯文字裁剪且不超宽
        for cols in (20, 28, 34, 36):
            with self.subTest(narrow=cols):
                narrow_first = render.plain(pane._handover_lines(hp, cols)[0])
                self.assertEqual(narrow_first.count('█') + narrow_first.count('░'), 0)
                self.assertLessEqual(2 + render.dw(narrow_first), cols, narrow_first)

    def test_h_8_human_facing_agy_capitalized_in_card_and_agyrun(self):
        # 1. card.py:124 下岗卡指路文案使用 Agy，命令字保持小写
        roster.update(lambda d: (
            roster.by_id(d, 'app-ios').update(engine='Agy', old_sids=[OLD_CLAUDE_SID]),
            roster.set_agy_sid(d, 'app-ios', AGY_SID),
        ))
        retired_txt = card.text_for(roster.load(), OLD_CLAUDE_SID)
        self.assertIn('按回车打开 Agy 交互界面', retired_txt)
        self.assertNotIn('打开 agy 交互界面', retired_txt)
        self.assertIn('superclaude tell app-ios', retired_txt)

        # 2. agyrun.py:1566 暂无法切到 Agy
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Claude', sid=OLD_CLAUDE_SID),
        ))
        with mock.patch.object(agyrun, 'align_person', return_value=('skip', '正在忙')), \
                mock.patch('builtins.print'):
            self.assertEqual(agyrun.open_interactive('app'), agyrun.OPEN_REFUSED)
        self.assertEqual(agyrun.take_open_note('app'), '暂无法切到 Agy：正在忙')

        # 3. agyrun.py:1509 后台等待实时日志提示使用 Agy
        roster.update(lambda d: (
            roster.by_id(d, 'app').update(engine='Agy'),
            roster.set_agy_sid(d, 'app', AGY_SID_2),
        ))
        lp = agyrun._lock_path('app')
        lp.parent.mkdir(parents=True, exist_ok=True)
        holder_fh = open(str(lp), 'a')
        fcntl.flock(holder_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        t_rel = threading.Thread(target=lambda: (time.sleep(0.08), holder_fh.close()))
        buf_wait = io.StringIO()
        t_rel.start()
        try:
            with redirect_stdout(buf_wait), \
                    mock.patch.object(agyrun, 'LOCK_POLL_INTERVAL', 0.02), \
                    mock.patch.object(ext, 'agy_interactive', return_value=0), \
                    mock.patch.object(ext, 'start_detached', return_value=4242):
                self.assertEqual(agyrun.open_interactive('app', wait=True), 0)
        finally:
            t_rel.join(timeout=2.0)
        self.assertIn('这一轮一结束就自动打开 Agy 界面（退出 Agy 后自动回到这里）。', buf_wait.getvalue())

        # 4. agyrun.py:1641 交接首轮提示 & 1699 未能初始化 Agy 会话 ID
        roster.update(lambda d: roster.set_agy_sid(d, 'app', None))
        mail.enqueue('app', '【引擎接替交接】请接手', sender='系统交接', kind='handover', now=100.0)
        self.fake('agy_stream', '')
        buf_init = io.StringIO()
        with redirect_stdout(buf_init), mock.patch.object(ext, 'start_detached', return_value=4242):
            self.assertEqual(agyrun.open_interactive('app'), agyrun.OPEN_REFUSED)
        self.assertIn('跑完自动打开 Agy 界面（退出 Agy 后自动回到这里）', buf_init.getvalue())
        self.assertEqual(agyrun.take_open_note('app'), '未能初始化 Agy 会话 ID。')

        # 5. agyrun.py:1717 Agy 交互界面异常退出（含默认无 prev_err 尾部与命令字保留小写验证）
        roster.update(lambda d: roster.set_agy_sid(d, 'app', AGY_SID_2))
        agyrun.update_state('app', last_error='')
        with mock.patch('builtins.print'), \
                mock.patch.object(ext, 'agy_interactive', return_value=2), \
                mock.patch.object(ext, 'start_detached', return_value=4242):
            self.assertEqual(agyrun.open_interactive('app'), 2)
        fail_note = agyrun.take_open_note('app')
        self.assertEqual(fail_note, 'Agy 交互界面异常退出（退出码 2，可能会话已不存在或 Agy 启动异常）。')

        with mock.patch.object(ext, 'agy_active_conversations', return_value=None), \
                mock.patch('builtins.print'):
            self.assertEqual(agyrun.open_interactive('app'), agyrun.OPEN_REFUSED)
        self.assertIn('superclaude agy-open app --force', agyrun.take_open_note('app'))
