"""任务单 C 回归测试：覆盖第 3、5 片的 bug 修复与性能优化。"""
import json
import os
import signal
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from unittest import mock

from company import agyrun, disk, ext, mail, moved, org, pane, paths, render, resume, roster, selfcheck, status, takeover, tui
from tests.helpers import Case

SHANGHAI = timezone(timedelta(hours=8))
MONTHS = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')


def _weekly_text(reset_ts):
    at = datetime.fromtimestamp(reset_ts, SHANGHAI)
    clock = at.strftime('%I:%M%p').lstrip('0').lower()
    return "You've hit your weekly limit · resets %s %d at %s (Asia/Shanghai)" % (MONTHS[at.month - 1], at.day, clock)


def _wrap_rec(ts, uid='w1'):
    return {
        'type': 'user', 'isMeta': True, 'usageLimitNote': 'wrap_up', 'uuid': uid,
        'timestamp': datetime.fromtimestamp(ts, timezone.utc).isoformat(),
        'message': {'role': 'user', 'content': 'wrap up'},
    }


def _hard_rec(ts, text, uid='h1'):
    return {
        'type': 'assistant', 'isApiErrorMessage': True, 'error': 'rate_limit', 'uuid': uid,
        'timestamp': datetime.fromtimestamp(ts, timezone.utc).isoformat(),
        'message': {'content': [{'type': 'text', 'text': text}]},
    }


def _real_user_rec(content, uid='u1', ts=None, tool_use_result=None):
    rec = {
        'parentUuid': 'p0',
        'isSidechain': False,
        'promptId': 'pr0',
        'type': 'user',
        'message': {'role': 'user', 'content': content},
        'uuid': uid,
        'timestamp': datetime.fromtimestamp(time.time() if ts is None else ts, timezone.utc).isoformat(),
    }
    if tool_use_result is not None:
        rec['toolUseResult'] = tool_use_result
    return rec


class TestFixCBugs(Case):
    def setUp(self):
        super().setUp()
        self.fake('agents.json', '[]')
        self.fake('ps.txt', '')
        paths.usage_file().write_text('{}', encoding='utf-8')
        roster.load()

    def _write_transcript(self, sid, records):
        d = paths.projects_dir() / 'proj'
        d.mkdir(parents=True, exist_ok=True)
        (d / ('%s.jsonl' % sid)).write_text(
            ''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in records),
            encoding='utf-8',
        )

    def _set_org(self, uuid, name=None, kind='claude_max', tier=None):
        acct = {
            'organizationUuid': uuid,
            'organizationName': name or ('组织-' + uuid),
            'organizationType': kind,
        }
        if tier is not None:
            acct['userRateLimitTier'] = tier
        paths.claude_config().write_text(json.dumps({'oauthAccount': acct}, ensure_ascii=False), encoding='utf-8')

    def _set_usage(self, five_pct, five_rst, week_pct=10, week_rst=None):
        week_rst = (time.time() + 86400) if week_rst is None else week_rst
        paths.usage_file().write_text(json.dumps({'rate_limits': {
            'five_hour': {'used_percentage': five_pct, 'resets_at': five_rst},
            'seven_day': {'used_percentage': week_pct, 'resets_at': week_rst},
        }}), encoding='utf-8')

    def test_3_bug_1_wake_one_adopts_moved_session_without_forking_old_sid(self):
        old_sid = '11111111-1111-4111-8111-111111111111'
        new_sid = '22222222-2222-4222-8222-222222222222'
        roster.update(lambda d: roster.set_session(d, 'app-ios', 'App-iOS', old_sid))
        ev_ts = time.time() - 600
        self._write_transcript(old_sid, [
            _wrap_rec(ev_ts, 'w-old'),
            {'type': 'continued-in', 'sessionId': old_sid, 'continuedInSessionId': new_sid},
        ])
        self.fake('agents.json', json.dumps([
            {'kind': 'background', 'id': '22222222', 'sessionId': new_sid, 'status': 'busy', 'pid': 8888, 'name': 'App-iOS'},
        ]))
        person = roster.by_id(roster.load(), 'app-ios')
        res, detail = resume.wake_one(person)
        self.assertEqual(res, 'skip')
        self.assertEqual([c for c in self.calls() if '--resume' in c], [])
        self.assertEqual(roster.by_id(roster.load(), 'app-ios')['sid'], new_sid)

    def test_3_bug_2_unattached_dated_weekly_limit_waits_until_dated_reset(self):
        sid = '33333333-3333-4333-8333-333333333333'
        doc = {'depts': [{'name': '部门'}], 'people': [
            {'id': 'p1', 'dept': '部门', 'name': '员工', 'role': 'staff', 'engine': 'Claude', 'session': '部门-员工', 'sid': sid},
        ]}
        paths.roster_file().write_text(json.dumps(doc, ensure_ascii=False), encoding='utf-8')
        now = time.time()
        ev_ts = now - 600
        future_reset = now + 2 * 86400
        self._write_transcript(sid, [_hard_rec(ev_ts, _weekly_text(future_reset), 'h-week')])
        self._set_usage(5, now + 3600, week_pct=20, week_rst=now + 3 * 86400)
        resume.save_state({'since': 0, 'failed': {}, 'done': {}})
        code, _ = resume.run('auto')
        self.assertEqual(code, 0)
        self.assertEqual([c for c in self.calls() if '--resume' in c], [])

    def test_3_bug_3_pane_fresh_switchback_to_claude_passes_wait_grace_and_holds_screen(self):
        agy_sid = '5b140000-1111-4222-8333-000000000303'
        roster.update(lambda d: (
            d.update(engine='Claude'),
            roster.by_id(d, 'app-ios').update(engine='Agy', sid=agy_sid),
        ))
        with mock.patch.object(pane.agyrun, 'align_person', return_value=('skip', '切回 Claude 结果不明')) as al, \
                mock.patch.object(pane.agyrun, 'is_busy', return_value=False):
            _, lines, argv, up, _ = pane._screen('app-ios', fresh=True)
        al.assert_called_once_with('app-ios', wait_grace=True)
        self.assertIsNone(argv)
        self.assertFalse(up)
        self.assertIn('暂无法完成引擎对齐：切回 Claude 结果不明', '\n'.join(lines))

    def test_3_bug_4_switching_back_to_exhausted_org_does_not_bypass_quota_or_cooldown(self):
        sid = '44444444-4444-4444-8444-444444444444'
        doc = {'depts': [{'name': '部门'}], 'people': [
            {'id': 'p1', 'dept': '部门', 'name': '员工', 'role': 'staff', 'engine': 'Claude', 'session': '部门-员工', 'sid': sid},
        ]}
        paths.roster_file().write_text(json.dumps(doc, ensure_ascii=False), encoding='utf-8')
        now = time.time()
        ev_ts = now - 600
        self._write_transcript(sid, [_wrap_rec(ev_ts, 'w-org')])
        resume.save_state({'since': 0, 'failed': {}, 'done': {}})

        # 组织 A 满额未重置 -> 切去组织 B 也满额未重置 -> 再切回仍未重置的组织 A（switched_at > ev_ts）
        self._set_org('org-a', '甲组织')
        self._set_usage(100, now + 3600)
        org.observe(now - 300, render.read_limits())
        self._set_org('org-b', '乙组织')
        self._set_usage(100, now + 5000)
        org.observe(now - 200, render.read_limits())
        self._set_org('org-a', '甲组织')

        code, _ = resume.run('auto')
        self.assertEqual(code, 0)
        self.assertEqual([c for c in self.calls() if '--resume' in c], [])

    def test_3_bug_5_missing_reset_timestamp_falls_back_instead_of_blocking_forever(self):
        now = 1_000_000.0
        lim_five = {'age': 60, 'five': (100, None), 'week': (10, now + 86400)}
        self.assertFalse(resume.quota_ready(now - 600, lim_five, now))
        self.assertTrue(resume.quota_ready(now - resume.FIVE_HOURS - 1, lim_five, now))

        lim_week = {'age': 60, 'five': (10, now + 3600), 'week': (100, None)}
        self.assertFalse(resume.quota_ready(now - 86400, lim_week, now))
        self.assertTrue(resume.quota_ready(now - 7 * 86400 - 1, lim_week, now))

    def test_3_bug_6_agy_active_conversations_header_without_parsed_rows_returns_none(self):
        self.fake('agy_conv_list', (
            'ID        SIZE     MODIFIED          STATUS  TITLE\n'
            '5b140000  10.0 MB  2026-12-16 17:00  active  截断的短ID会话\n'
        ))
        self.assertIsNone(ext.agy_active_conversations())

    def test_3_bug_7_start_detached_thread_safe_cleanup_never_raises_value_error(self):
        class SlowDeadProc:
            pid = 12345

            @staticmethod
            def poll():
                time.sleep(0.01)
                return 0

        class LiveProc:
            pid = 23456

            @staticmethod
            def poll():
                return None

        old_detached = list(ext._DETACHED)
        self.addCleanup(lambda: setattr(ext, '_DETACHED', old_detached))
        ext._DETACHED[:] = [SlowDeadProc() for _ in range(12)]
        errors = []
        barrier = threading.Barrier(6)

        def worker():
            try:
                barrier.wait(2)
                ext.start_detached(['/bin/echo'])
            except Exception as e:
                errors.append(e)

        with mock.patch.object(ext.subprocess, 'Popen', return_value=LiveProc()):
            threads = [threading.Thread(target=worker) for _ in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(5)
        self.assertEqual(errors, [])

    def test_3_bug_8_stop_group_preserves_pending_termination_signal_and_cleans_helper_group(self):
        received = []
        old_handler = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, old_handler)
        signal.signal(signal.SIGTERM, lambda sig, _frame: received.append(sig))

        # 假子进程组短时存活 0.12s，在此期间当前进程收到外部 SIGTERM：_stop_group 收完组后信号必须送达而非被 SIG_IGN 吞掉
        alive_until = [time.monotonic() + 0.12]
        proc = mock.Mock()
        proc.pid = 987654
        proc.poll.return_value = None
        proc.wait.return_value = 0

        def fake_killpg(_pgid, sig):
            if sig == 0 and time.monotonic() >= alive_until[0]:
                raise ProcessLookupError

        def send_term():
            time.sleep(0.03)
            os.kill(os.getpid(), signal.SIGTERM)

        sender = threading.Thread(target=send_term)
        with mock.patch.object(ext.os, 'killpg', side_effect=fake_killpg):
            sender.start()
            ext._stop_group(proc)
            sender.join(2)
        self.assertEqual(received, [signal.SIGTERM])

        # run_helper 在 deepseek 正常退出时也调用 _stop_group 清同进程组残留
        out_file = self.tmp / 'dsh.out'
        with mock.patch.object(ext, '_stop_group') as sg:
            rc, timed_out = ext.run_helper('deepseek', '只读检查', str(self.tmp), str(out_file), 10)
        self.assertEqual((rc, timed_out), (0, False))
        sg.assert_called_once()

    def test_3_bug_9_atomic_saves_and_graceful_errors_in_selfcheck_pane_inbox_and_resume(self):
        # 1. selfcheck.save 复用 roster._atomic_write；写盘失败不毁原文件、selfcheck.main 不崩
        selfcheck.save(['原有问题'], now=100.0)
        sc_path = paths.cache_dir() / 'selfcheck.json'
        before = sc_path.read_text(encoding='utf-8')
        with mock.patch.object(roster, '_atomic_write', side_effect=OSError('磁盘已满')) as aw:
            rc = selfcheck.main(quiet=True)
        self.assertGreaterEqual(aw.call_count, 1)
        self.assertEqual(rc, 0)
        self.assertEqual(sc_path.read_text(encoding='utf-8'), before)

        # 2. 花名册损坏时 pane.inbox_lines 不崩，返回单行错误提示
        bad_roster = paths.roster_file()
        good_roster = bad_roster.read_text(encoding='utf-8')
        bad_roster.write_text('{坏的', encoding='utf-8')
        try:
            lines = pane.inbox_lines()
            self.assertEqual(len(lines), 1)
            self.assertIn('花名册', lines[0])
        finally:
            bad_roster.write_text(good_roster, encoding='utf-8')

        # 3. resume.save_state 复用 roster._atomic_write，且 resume.run 遇到写状态 OSError 不崩、不留 .tmp
        state_path = paths.cache_dir() / 'resume.json'
        if state_path.exists():
            state_path.unlink()
        state_path.mkdir(parents=True, exist_ok=True)
        for mode in ('list', 'auto', 'now'):
            code, _ = resume.run(mode)
            self.assertIn(code, (0, 1))
        self.assertEqual(list(paths.cache_dir().glob('resume.json.*')), [])
        self.assertFalse((paths.cache_dir() / 'resume.json.tmp').exists())

    def test_5_bug_1_org_switch_without_usage_refresh_observed_by_tui_and_does_not_leak_hot_limits(self):
        now = time.time()
        self._set_org('org-a', '甲组织')
        self._set_usage(98, now + 3600, week_pct=40, week_rst=now + 86400)
        st = tui.State(me='app', size=(36, 40))
        tui.refresh(st)
        self.assertEqual(org.cached()['uuid'], 'org-a')

        # 只切 ~/.claude.json 到新组织 B，不刷新 statusline-last.json
        self._set_org('org-b', '乙组织')
        os.utime(paths.claude_config(), (now + 5, now + 5))
        tui.refresh(st)
        cached = org.cached()
        self.assertEqual(cached['uuid'], 'org-b')
        self.assertIsNotNone(cached['switched_at'])

        eff = org.effective_limits(render.read_limits(), cached, now + 6)
        self.assertEqual((eff['five'], eff['week']), ((None, None), (None, None)))

    def test_5_bug_2_auto_sync_action_preserves_timed_takeover_result_notice(self):
        st = tui.State(me='app', size=(36, 40))
        tui.refresh(st)
        now = time.time()
        res_file = paths.cache_dir() / 'takeover-result.json'
        res_file.parent.mkdir(parents=True, exist_ok=True)
        msg = '这次没换的人：App 开发部 · leader（正在忙）'
        res_file.write_text(json.dumps({'at': now + 10, 'summary': msg}, ensure_ascii=False), encoding='utf-8')
        roster.update(lambda d: roster.add_staff(d, 'App 开发部', '新员工'))
        os.utime(paths.roster_file(), (now + 10, now + 10))

        actions = tui.refresh(st)
        self.assertEqual(actions, [('sync', [])])
        self.assertEqual(st.notice, msg)
        with mock.patch.object(tui.layout, 'sync_tabs'):
            for a in actions:
                tui.perform_action(st, a)
        self.assertEqual(st.notice, msg)
        self.assertGreater(st.notice_until, 0.0)

    def test_5_bug_5_switching_from_tiered_org_to_untiered_org_clears_stale_tier(self):
        now = time.time()
        self._set_org('org-a', '某公司', kind='claude_team', tier='default_claude_max_5x')
        self._set_usage(20, now + 3600)
        org.observe(now - 60, render.read_limits())
        self.assertEqual(org.cached().get('tier'), 'default_claude_max_5x')

        self._set_org('org-b', "me@example.com's Organization", kind='claude_pro', tier=None)
        org.observe(now, render.read_limits())
        cached = org.cached()
        self.assertNotIn('tier', cached)
        self.assertNotIn('tier', cached['orgs']['org-b'])
        self.assertEqual(cached['orgs']['org-a'].get('tier'), 'default_claude_max_5x')

        st = tui.State(me='app', size=(36, 40))
        self.assertEqual(tui.bottom_notice(st, now=now + 1), '已切到 Claude · 浏览器扩展要重登')

    def test_c2_2_resume_auto_logs_save_state_failure_to_resume_log(self):
        state_path = paths.cache_dir() / 'resume.json'
        if state_path.exists():
            state_path.unlink()
        state_path.mkdir(parents=True, exist_ok=True)
        code, _ = resume.run('auto')
        self.assertEqual(code, 0)
        log_file = paths.cache_dir() / 'resume.log'
        self.assertTrue(log_file.exists())
        self.assertIn('续接状态写不了', log_file.read_text(encoding='utf-8'))

    def test_c2_3_pane_inbox_lines_non_roster_error_says_list_unreadable(self):
        with mock.patch.object(pane.mail, 'failed_notice', side_effect=OSError('磁盘故障')):
            lines = pane.inbox_lines()
        self.assertEqual(lines, ['清单读不了：磁盘故障'])

    def test_c2_5_wake_one_moved_session_taken_by_other_post_returns_skip(self):
        old_sid = '66666666-6666-4666-8666-666666666666'
        new_sid = '77777777-7777-4777-8777-777777777777'
        roster.update(lambda d: roster.set_session(d, 'app-ios', 'App-iOS', old_sid))
        self._write_transcript(old_sid, [
            _wrap_rec(time.time() - 600, 'w-taken'),
            {'type': 'continued-in', 'sessionId': old_sid, 'continuedInSessionId': new_sid},
        ])
        self.fake('agents.json', json.dumps([
            {'kind': 'background', 'id': '77777777', 'sessionId': new_sid, 'status': 'idle', 'pid': 9999, 'name': 'App-iOS'},
        ]))
        person = roster.by_id(roster.load(), 'app-ios')

        orig_adopt = moved.adopt

        def occupy_then_adopt(doc0, snap):
            roster.update(lambda d: roster.set_session(d, 'app-3d', 'App-3D', new_sid))
            return orig_adopt(doc0, snap)

        with mock.patch.object(resume.moved, 'adopt', side_effect=occupy_then_adopt):
            res, detail = resume.wake_one(person)
        self.assertEqual((res, detail), ('skip', '转后台后的会话已被别的岗位占用'))

    def test_c2_9_status_snapshot_cache_hit_shallow_copies_by_sid_and_all(self):
        sid = '88888888-8888-4888-8888-888888888888'
        self.fake('agents.json', json.dumps([
            {'kind': 'background', 'id': '88888888', 'sessionId': sid, 'status': 'idle', 'pid': 1234, 'name': 'App-iOS'},
        ]))
        first = status.snapshot()
        orig_len = len(first['all'])
        first['by_sid'][sid]['busy'] = True
        second = status.snapshot()
        self.assertFalse(second['by_sid'][sid]['busy'])
        second['by_sid'][sid]['busy'] = True
        second['by_sid']['extra'] = {'sid': 'extra'}
        second['all'].append({'sid': 'extra'})
        third = status.snapshot()
        self.assertFalse(third['by_sid'][sid]['busy'])
        self.assertNotIn('extra', third['by_sid'])
        self.assertEqual(len(third['all']), orig_len)

    def test_c2_18_agy_active_conversations_header_with_multiple_short_id_rows_returns_none(self):
        rows_body = (
            'ID        SIZE     MODIFIED          STATUS  TITLE\n'
            '5b140000  10.0 MB  2026-12-16 17:00  active  短ID会话一\n'
            '6c250000   4.2 MB  2026-12-16 16:50  idle    短ID会话二\n'
        )
        for prefix in ('Saved conversations: 2\n\n', ''):
            with self.subTest(prefix=bool(prefix)):
                self.fake('agy_conv_list', prefix + rows_body)
                self.assertIsNone(ext.agy_active_conversations())

    def test_c2_19_selfcheck_quiet_save_failure_logs_to_file(self):
        with mock.patch.object(roster, '_atomic_write', side_effect=OSError('磁盘已满')):
            rc = selfcheck.main(quiet=True)
        self.assertEqual(rc, 0)
        log_file = paths.cache_dir() / 'selfcheck-save.log'
        self.assertTrue(log_file.exists())
        self.assertIn('自检结果写不进缓存：磁盘已满', log_file.read_text(encoding='utf-8'))


class TestFixCPerf(Case):
    def setUp(self):
        super().setUp()
        self.fake('agents.json', '[]')
        self.fake('ps.txt', '')
        paths.usage_file().write_text(json.dumps({'rate_limits': {
            'five_hour': {'used_percentage': 25, 'resets_at': time.time() + 3600},
            'seven_day': {'used_percentage': 40, 'resets_at': time.time() + 86400},
        }}), encoding='utf-8')
        roster.load()

    def _spy_read_text(self):
        from pathlib import Path
        counts = {}
        orig = Path.read_text

        def wrapped(path_obj, *args, **kwargs):
            counts[path_obj.name] = counts.get(path_obj.name, 0) + 1
            return orig(path_obj, *args, **kwargs)

        return counts, mock.patch.object(Path, 'read_text', autospec=True, side_effect=wrapped)

    def test_3_perf_1_status_snapshot_fresh_cache_uses_lock_free_in_memory_fast_path(self):
        first = status.snapshot()
        self.assertFalse(first['stale'])
        counts, patch_read = self._spy_read_text()
        with patch_read, mock.patch.object(status.fcntl, 'flock', wraps=status.fcntl.flock) as flock_spy:
            for _ in range(10):
                got = status.snapshot()
                self.assertEqual(got['by_sid'], first['by_sid'])
        self.assertEqual(flock_spy.call_count, 0)
        self.assertEqual(counts.get('status.json', 0), 0)

        # 快路径没命中（缓存过期）且无竞争时：_read_cache 只查 1 次，status.json 至多读 1 次
        paths._json_cache.clear()
        counts_miss, patch_miss = self._spy_read_text()
        t_exp = first['at'] + status.CACHE_TTL + 1
        with patch_miss, mock.patch.object(status, '_read_cache', wraps=status._read_cache) as rc_spy, \
                mock.patch.object(status.time, 'time', return_value=t_exp):
            refreshed = status.snapshot()
        self.assertFalse(refreshed['stale'])
        self.assertEqual(rc_spy.call_count, 1)
        self.assertEqual(counts_miss.get('status.json', 0), 1)

    def test_3_perf_2_limit_event_skips_unrelated_rows_after_real_reply_and_reverse_lines_linear(self):
        import tracemalloc
        sid = '55555555-5555-4555-8555-555555555555'
        d = paths.projects_dir() / 'proj'
        d.mkdir(parents=True, exist_ok=True)
        p = d / ('%s.jsonl' % sid)
        now = time.time()
        rows = [_real_user_rec('开始干活', uid='u0', ts=now - 120)]
        for i in range(20):
            rows.append({'type': 'assistant', 'message': {'model': 'claude-fable-5-2', 'content': [{'type': 'text', 'text': 'step %d' % i}]}})
            rows.append(_real_user_rec(
                [{'type': 'tool_result', 'tool_use_id': 'tu_%d' % i, 'content': 'x' * 4000}],
                uid='u-tr-%d' % i, ts=now - 100 + i, tool_use_result={'ok': i},
            ))
        rows.append({'type': 'assistant', 'message': {'model': 'claude-fable-5-2', 'content': [{'type': 'text', 'text': '全部完成'}]}})
        p.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows), encoding='utf-8')

        status._lim.pop(sid, None)
        with mock.patch.object(status, '_transcript', wraps=status._transcript) as tr_spy, \
                mock.patch.object(resume.json, 'loads', wraps=resume.json.loads) as loads_spy:
            self.assertIsNone(status.limit_cached(sid))
        self.assertEqual(tr_spy.call_count, 1)
        self.assertLessEqual(loads_spy.call_count, 3)

        # 真实键顺序下：wrap_up 后有真正人话（即使文本含转义 "tool_result"）与多条 tool_result，不会漏掉人话
        human_rows = [
            _wrap_rec(now - 300, 'w-human'),
            _real_user_rec('请核查 "tool_result" 预筛并继续', uid='u-human', ts=now - 200),
            _real_user_rec([{'type': 'tool_result', 'content': 'y' * 2000}], uid='u-tr-a', ts=now - 150, tool_use_result={'ok': 1}),
            {'type': 'assistant', 'message': {'model': 'claude-fable-5-2', 'content': [{'type': 'text', 'text': '已继续'}]}},
        ]
        p.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in human_rows), encoding='utf-8')
        self.assertIsNone(resume.limit_event(sid, p))

        # 真实键顺序下：wrap_up 后只有 tool_result 和收尾回话，或末尾是 hard 限额报错，均不会漏掉限额事件
        wrap_rows = [
            _wrap_rec(now - 300, 'w-keep'),
            _real_user_rec([{'type': 'tool_result', 'content': 'z' * 2000}], uid='u-tr-b', ts=now - 250, tool_use_result={'ok': 2}),
            {'type': 'assistant', 'message': {'model': 'claude-fable-5-2', 'content': [{'type': 'text', 'text': '收尾汇报完毕'}]}},
        ]
        p.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in wrap_rows), encoding='utf-8')
        self.assertEqual(resume.limit_event(sid, p)['uuid'], 'w-keep')

        hard_rows = wrap_rows + [_hard_rec(now - 60, "You've hit your 5-hour limit · resets 11pm (Asia/Shanghai)", 'h-keep')]
        p.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in hard_rows), encoding='utf-8')
        self.assertEqual(resume.limit_event(sid, p)['uuid'], 'h-keep')

        # 单行 4 MB（跨 16 个 256 KB 块）：消除每块 data + buf 的 O(K^2) ~34 MB 重复拷贝
        big = self.tmp / 'big_single_line.jsonl'
        payload = b'a' * (4 * 1024 * 1024)
        big.write_bytes(b'first\n' + payload)
        tracemalloc.start()
        try:
            snap0 = tracemalloc.take_snapshot()
            got_lines = list(status.reverse_lines(big))
            peak = tracemalloc.get_traced_memory()[1]
            del snap0
        finally:
            tracemalloc.stop()
        self.assertEqual(got_lines, [payload, b'first'])
        self.assertLess(peak, 16 * 1024 * 1024)

    def test_3_perf_3_pane_inbox_caches_unchanged_decisions_and_reports(self):
        dec_dir = paths.decisions_dir() / 'app'
        dec_dir.mkdir(parents=True, exist_ok=True)
        for i in range(1, 21):
            (dec_dir / ('%d.json' % i)).write_text(json.dumps({
                'id': 'app-%d' % i, 'pid': 'app', 'title': '事项 %d' % i,
                'state': 'open' if i == 20 else 'answered',
                'options': [{'key': 'A', 'label': '好', 'desc': ''}],
            }, ensure_ascii=False), encoding='utf-8')
        rep_dir = paths.reports_dir('app')
        rep_dir.mkdir(parents=True, exist_ok=True)
        (rep_dir / '20261201-120000.md').write_text('等回答\n请批示。\n', encoding='utf-8')

        first_lines, _, _ = pane.plan_outside()
        self.assertTrue(any('[app-20]' in x for x in first_lines))
        counts, patch_read = self._spy_read_text()
        with patch_read:
            for _ in range(5):
                again_lines, _, _ = pane.plan_outside()
                self.assertEqual(again_lines, first_lines)
        dec_reads = sum(v for k, v in counts.items() if k.endswith('.json') and k[:-5].isdigit())
        rep_reads = sum(v for k, v in counts.items() if k.endswith('.md'))
        self.assertEqual(dec_reads, 0)
        self.assertEqual(rep_reads, 0)

    def test_3_perf_4_status_of_caches_agy_state_read_by_mtime_and_size(self):
        agyrun.update_state('app-ios', align_skip='正在忙')
        doc = roster.load()
        p_ios = roster.by_id(doc, 'app-ios')
        p_3d = roster.by_id(doc, 'app-3d')
        snap = status.snapshot()
        self.assertIn('没切到Agy：正在忙', status.of(p_ios, snap, None)[1])
        status.of(p_3d, snap, None)

        counts, patch_read = self._spy_read_text()
        with patch_read, mock.patch.object(agyrun, 'read_state', wraps=agyrun.read_state) as rs_spy:
            for _ in range(20):
                self.assertIn('没切到Agy：正在忙', status.of(p_ios, snap, None)[1])
                status.of(p_3d, snap, None)
        self.assertEqual(rs_spy.call_count, 0)
        self.assertEqual(counts.get('state.json', 0), 0)

    def test_3_perf_7_pane_screen_reuses_loaded_roster_and_resume_run_reads_limits_once(self):
        with mock.patch.object(pane.roster, 'load', wraps=pane.roster.load) as load_spy:
            pane._screen('app-ios', fresh=False)
        self.assertEqual(load_spy.call_count, 1)

        now = time.time()
        people = []
        for i in range(1, 5):
            sid = '%d%d%d%d%d%d%d%d-1111-4111-8111-111111111111' % ((i,) * 8)
            people.append({'id': 'p%d' % i, 'dept': 'App 开发部', 'name': '员%d' % i,
                           'role': 'staff', 'engine': 'Claude', 'session': 's%d' % i, 'sid': sid})
            d = paths.projects_dir() / 'proj'
            d.mkdir(parents=True, exist_ok=True)
            (d / ('%s.jsonl' % sid)).write_text(json.dumps(_wrap_rec(now - 600, 'w%d' % i)) + '\n', encoding='utf-8')
        paths.roster_file().write_text(json.dumps({'depts': [{'name': 'App 开发部'}], 'people': people}, ensure_ascii=False), encoding='utf-8')
        paths.usage_file().write_text(json.dumps({'rate_limits': {
            'five_hour': {'used_percentage': 99, 'resets_at': now + 3600},
            'seven_day': {'used_percentage': 10, 'resets_at': now + 86400},
        }}), encoding='utf-8')
        resume.save_state({'since': 0, 'failed': {}, 'done': {}})

        with mock.patch.object(resume.render, 'read_limits', wraps=resume.render.read_limits) as rl_spy:
            code, _ = resume.run('auto')
        self.assertEqual(code, 0)
        self.assertEqual(rl_spy.call_count, 1)

    def test_5_perf_1_tui_cycle_and_spin_do_not_repeatedly_read_claude_orgs_json(self):
        now = time.time()
        paths.claude_config().write_text(json.dumps({'oauthAccount': {
            'organizationUuid': 'org-a', 'organizationName': '甲组织', 'organizationType': 'claude_team',
        }}), encoding='utf-8')
        st = tui.State(me='app', size=(36, 40))
        tui.refresh(st)
        tui.bottom_lines(st, 36, 40, now, st.org_state if hasattr(st, 'org_state') else None)

        counts, patch_read = self._spy_read_text()
        with patch_read:
            tui.refresh(st)
            _ = tui._vis(st)
            _ = tui.bottom_lines(st, 36, 40, now + 1, getattr(st, 'org_state', None))
            for _ in range(6):
                _ = tui.bottom_height(40, getattr(st, 'org_state', None))
        self.assertEqual(counts.get('claude-orgs.json', 0), 0)

    def test_5_perf_2_org_observe_deduplicates_across_tabs_and_caches_claude_config(self):
        now = time.time()
        paths.claude_config().write_text(json.dumps({'oauthAccount': {
            'organizationUuid': 'org-a', 'organizationName': '甲组织', 'organizationType': 'claude_team',
        }}), encoding='utf-8')
        lim = render.read_limits()
        counts, patch_read = self._spy_read_text()
        with patch_read, mock.patch.object(org.os, 'replace', wraps=org.os.replace) as rep_spy:
            for i in range(10):
                got = org.observe(now + i * 0.01, lim)
                self.assertEqual(got['uuid'], 'org-a')
        self.assertEqual(counts.get('claude.json', 0), 1)
        self.assertEqual(rep_spy.call_count, 1)

    def test_5_perf_3_read_helper_limits_reads_agy_usage_once_and_caches_by_stat(self):
        now = time.time()
        paths.cache_dir().mkdir(parents=True, exist_ok=True)
        paths.agy_usage_file().write_text(json.dumps({
            'fetched_at': now - 10,
            'usage': {
                'gemini': {'five_hour': {'percent': 20, 'reset': '2026-12-20T00:00:00Z'},
                           'weekly': {'percent': 35, 'reset': '2026-12-23T00:00:00Z'}},
                '3p': {'five_hour': {'percent': 10, 'reset': '2026-12-20T00:00:00Z'},
                       'weekly': {'percent': 15, 'reset': '2026-12-23T00:00:00Z'}},
            },
        }), encoding='utf-8')
        paths.grok_usage_file().write_text(json.dumps({
            'fetched_at': now - 20,
            'usage': {'weekly': {'percent': 30, 'reset': '2026-12-23T00:00:00Z'}},
        }), encoding='utf-8')

        counts, patch_read = self._spy_read_text()
        with patch_read:
            for _ in range(5):
                hl = render.read_helper_limits(now, with_resets=True)
                self.assertIsNotNone(hl['agy']['gemini'])
                self.assertIsNotNone(hl['agy']['3p'])
                self.assertIsNotNone(hl['grok'])
        self.assertEqual(counts.get('agy-usage.json', 0), 1)
        self.assertEqual(counts.get('grok-usage.json', 0), 1)

    def test_5_perf_4_tui_refresh_and_draw_eliminate_duplicate_reads_and_throttle_heartbeat(self):
        now = time.time()
        paths.cache_dir().mkdir(parents=True, exist_ok=True)
        disk.disk_file().write_text(json.dumps({'avail': 20 * disk.GB, 'free': 12 * disk.GB, 'at': now - 5}), encoding='utf-8')
        st = tui.State(me='app', size=(36, 40))
        tui.refresh(st)
        tui.bottom_lines(st, 36, 40, now)

        utime_targets = []
        orig_utime = os.utime

        def spy_utime(path_arg, *a, **kw):
            utime_targets.append(os.path.basename(str(path_arg)))
            return orig_utime(path_arg, *a, **kw)

        counts, patch_read = self._spy_read_text()
        with patch_read, mock.patch.object(os, 'utime', side_effect=spy_utime):
            tui.refresh(st)
            tui.bottom_lines(st, 36, 40, now + 1)
        self.assertEqual(counts.get('usage.json', 0), 0)
        self.assertEqual(counts.get('disk.json', 0), 0)
        self.assertNotIn('tui-heartbeat', utime_targets)

    def test_5_perf_5_disk_reading_throttles_repeated_osascript_failures_for_positive_max_age(self):
        t0 = 1700900000.0
        self.assertFalse(disk.disk_file().exists())
        with mock.patch.object(ext, 'osascript_js', return_value=(1, 'err', '')) as osa_spy:
            for i in range(6):
                self.assertIsNone(disk.reading(max_age=300, now=t0 + i * 10))
            self.assertEqual(osa_spy.call_count, 1)
            # 手动 superclaude 硬盘（max_age=0）不受失败退避影响，仍强制现量
            self.assertIsNone(disk.reading(max_age=0, now=t0 + 25))
            self.assertEqual(osa_spy.call_count, 2)
            # 距最近一次失败（t0 + 25）满 60 秒后下一次后台查询才重新尝试
            self.assertIsNone(disk.reading(max_age=300, now=t0 + 86))
            self.assertEqual(osa_spy.call_count, 3)

