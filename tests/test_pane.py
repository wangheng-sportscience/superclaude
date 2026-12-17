import io
import json
import os
import pathlib
import shutil
import signal
import tempfile
import time
from unittest import mock

from company import pane, paths, render, roster
from tests.helpers import Case


def transcript(sid):
    """在临时的 projects 目录里造一份对话记录：有它，停着的会话才能恢复（I4）。"""
    d = paths.projects_dir() / '-Users-x'; d.mkdir(parents=True, exist_ok=True)
    (d / (sid + '.jsonl')).write_text('{}\n', encoding='utf-8')


class TestPane(Case):
    def setUp(self):
        super().setUp(); self.doc = roster.load()
        self.snap = {'stale': False, 'all': [], 'by_sid': {
            'fef073ee-474b-5605-9d56-a3951a6df728': {'alive': True, 'busy': False, 'waiting': False, 'failed': False, 'kind': 'interactive', 'job': None},
            'bbbb2222-0000-4000-8000-000000000002': {'alive': True, 'busy': True, 'waiting': False, 'failed': False, 'kind': 'background', 'job': 'bbbb2222'}}}

    def p(self, pid, **kw): return dict(roster.by_id(self.doc, pid), **kw)

    def test_background_attaches(self):
        lines, argv, up = pane.plan(self.p('app-3d', sid='bbbb2222-0000-4000-8000-000000000002'), self.snap, None)
        self.assertEqual(argv[-2:], ['attach', 'bbbb2222']); self.assertFalse(up); self.assertIn('这是一个后台会话', '\n'.join(lines))

    def test_listed_background_always_attaches(self):
        # 登记在后台会话列表里的一律接进来：已停的 attach 会把它叫醒（实测）；刚转到后台、一句话没说就停掉的
        # 还没有自己的对话记录，照样叫得回来（11-18 实测），不能当成没有会话开个新的顶掉它
        sid = 'cccc3333-0000-4000-8000-000000000003'
        self.snap['by_sid'][sid] = {'alive': False, 'busy': False, 'waiting': False, 'failed': False, 'kind': 'background', 'job': 'cccc3333'}
        for has in (False, True):
            if has:
                transcript(sid)
            lines, argv, up = pane.plan(self.p('app-3d', sid=sid), self.snap, None)
            self.assertEqual(argv[-2:], ['attach', 'cccc3333'], has); self.assertFalse(up)
            self.assertEqual(lines[0], '这是一个后台会话，现在的状态：没开。')

    def test_enter_adopts_a_just_moved_session_first(self):
        # 刚在别的窗口按了 ←、任务栏还没来得及认领：按回车那一刻先认领，接进后台那份，不拿旧 ID 去恢复出一份分叉
        old, new = 'c7185d3a-37d4-5e96-8476-47ad7ab4e7bd', 'c0000000-0000-4000-8000-00000000000c'
        d = paths.projects_dir() / '-Users-x'; d.mkdir(parents=True, exist_ok=True)
        (d / (old + '.jsonl')).write_text(json.dumps({'type': 'continued-in', 'sessionId': old, 'continuedInSessionId': new}) + '\n', encoding='utf-8')
        self.fake('agents.json', json.dumps([{'kind': 'background', 'state': 'blocked', 'id': 'c0000000', 'sessionId': new,
                                              'name': '示例App-美术', 'pid': 201}]))
        self.assertEqual(pane._screen('app-3d')[2:4], (None, True))             # 平时重画不认领：还当它是没开的原会话
        self.assertEqual(roster.by_id(roster.load(), 'app-3d')['sid'], old)
        argv = pane._screen('app-3d', fresh=True)[2]
        self.assertEqual(argv[-2:], ['attach', 'c0000000'])
        self.assertEqual(roster.by_id(roster.load(), 'app-3d')['sid'], new)

    def test_enter_rereads_roster_even_when_someone_else_adopted_first(self):
        # 任务栏正好在对话位读花名册之后、拿到锁之前抢先认领了：adopt 返回空，磁盘上的花名册已经是新的。
        # 按回车仍要接新的那份，不能拿手里的旧 ID 去 --resume 出一份分叉
        old, new = 'c7185d3a-37d4-5e96-8476-47ad7ab4e7bd', 'c0000000-0000-4000-8000-00000000000c'
        transcript(old)
        self.fake('agents.json', json.dumps([{'kind': 'background', 'state': 'blocked', 'id': 'c0000000', 'sessionId': new,
                                              'name': '示例App-美术', 'pid': 201}]))

        def taskbar_got_there_first(doc, snap):
            roster.update(lambda d: roster.set_session(d, 'app-3d', '示例App-美术', new))
            return []
        with mock.patch.object(pane.moved, 'adopt', side_effect=taskbar_got_there_first):
            argv = pane._screen('app-3d', fresh=True)[2]
        self.assertEqual(argv[-2:], ['attach', 'c0000000'])

    def test_open_elsewhere_has_no_command(self):
        lines, argv, up = pane.plan(self.p('app-ios'), self.snap, None)
        self.assertIsNone(argv); self.assertFalse(up)
        self.assertEqual(lines, ['这个会话开在别的窗口里，现在的状态：空闲。', '', '想把它接进任务栏：',
                                 '  1. 等它空闲，到那个窗口，在空的输入框按 ←（它会转到后台接着跑）',
                                 '  2. 那个窗口会变成会话列表，可以关掉',
                                 '  3. 几秒后这里会自动认出它，再按回车接进来'])
        self.snap['by_sid']['fef073ee-474b-5605-9d56-a3951a6df728']['busy'] = True
        lines = pane.plan(self.p('app-ios'), self.snap, None)[0]
        self.assertEqual(lines[0], '这个会话开在别的窗口里，现在的状态：在忙。')
        self.assertEqual(lines[-2:], ['', '它现在在忙，建议等它空闲了再做，免得打断手里的活。'])

    def test_off_session_plans_bring_up(self):
        # 有会话 ID、有对话记录、不在跑：按回车先在后台把它叫起来（call.open_bg），再接进来；这里不给命令
        transcript('c7185d3a-37d4-5e96-8476-47ad7ab4e7bd')
        lines, argv, up = pane.plan(self.p('app-3d'), self.snap, None)
        self.assertTrue(up); self.assertIsNone(argv)
        self.assertEqual(lines, ['这个会话现在没开。', '', '按回车，在后台把它叫起来（不发任何话，不花额度），再接到这里。'])

    def test_no_session_plans_bring_up(self):
        new = {'id': 'app-2', 'dept': 'App 开发部', 'name': '文案', 'role': 'staff', 'engine': 'Claude', 'model': 'sonnet'}
        lines, argv, up = pane.plan(new, self.snap, None)
        self.assertTrue(up); self.assertIsNone(argv)
        self.assertEqual(lines, ['这个人现在还没有会话。', '', '按回车，在后台开一个新会话「App 开发部-文案」，再接到这里。'])

    def test_name_only_record_does_not_start_another_session(self):
        p = self.p('app-3d')
        old = p.pop('sid')
        p['old_sids'] = [old]
        lines, argv, up = pane.plan(p, self.snap, None)
        self.assertIsNone(argv)
        self.assertFalse(up)
        self.assertIn('已经派出', '\n'.join(lines))
        self.assertIn('不会重新开', '\n'.join(lines))

    def test_helpers(self):
        from company import agy
        want_agy = [agy.binary(), '--mode', 'auto', '--remote-control', '--settings', agy.ALLOW_OUTSIDE]
        self.assertEqual(pane.plan(self.p('grok'), self.snap, None)[1:], (['grok'], False))
        self.assertEqual(pane.plan(self.p('agy'), self.snap, None)[1:], (want_agy, False))
        lines, argv, up = pane.plan(self.p('deepseek'), self.snap, None)
        self.assertIsNone(argv); self.assertFalse(up); self.assertIn('它没有对话界面', '\n'.join(lines))

    def test_b8_engine_cmd_agy_uses_absolute_binary_and_allow_outside(self):
        from company import agy
        want = [agy.binary(), '--mode', 'auto', '--remote-control', '--settings', agy.ALLOW_OUTSIDE]
        self.assertTrue(os.path.isabs(pane.ENGINE_CMD['Agy'][0]))
        self.assertEqual(pane.ENGINE_CMD['Agy'], want)
        self.assertEqual(pane.plan(self.p('agy'), self.snap, None)[1], want)

    def test_helper_screen_appends_current_assist_without_changing_enter(self):
        person = self.p('agy')
        original, argv, up = pane.plan(person, self.snap, None)
        started = time.time() - 300
        snap = dict(self.snap, assists=[{'engine': 'Agy', 'pid': os.getpid(), 'dept': 'App 开发部',
                                        'task': '写初稿', 'started': started}])
        with mock.patch.object(pane.time, 'time', return_value=started + 300):
            lines, new_argv, new_up = pane.plan(person, snap, None)
        self.assertEqual(lines[:len(original)], original)
        self.assertIn('现在在帮：App 开发部 · 写初稿（已 5 分钟）', lines[len(original):])
        self.assertNotIn('最近帮过：', lines)
        self.assertEqual((new_argv, new_up), (argv, up))

    def test_helper_screen_lists_latest_five_logs_newest_first(self):
        started = time.mktime((2026, 11, 30, 10, 40, 0, 0, 0, -1))
        states = ('ok', 'fail', 'timeout', 'empty', 'ok', 'fail')
        original = pane.plan(self.p('grok'), self.snap, None)[0]
        with paths.assist_log().open('w', encoding='utf-8') as f:
            f.write('坏行\n')
            for i, state in enumerate(states):
                f.write(json.dumps({'engine': 'Grok', 'dept': '部门%d' % i, 'task': '任务%d' % i,
                                    'started': started + i * 60, 'seconds': 720, 'state': state}, ensure_ascii=False) + '\n')
            f.write(json.dumps({'engine': 'Agy', 'dept': '别家', 'task': '不列', 'started': started + 999,
                                'seconds': 1, 'state': 'ok'}, ensure_ascii=False) + '\n')
        lines, argv, up = pane.plan(self.p('grok'), self.snap, None)
        self.assertEqual(lines[:len(original)], original)
        added = lines[len(original):]
        self.assertIn('最近帮过：', added)
        stamp = time.strftime('%m-%d %H:%M', time.localtime(started + 4 * 60))
        self.assertIn('%s 部门4 · 任务4（12 分钟，成）' % stamp, added)
        for text in ('没成', '超时', '结果太短'):
            self.assertTrue(any(text in line for line in added), text)
        recent = added[added.index('最近帮过：') + 1:]
        self.assertEqual(len(recent), 5)
        self.assertIn('任务5', recent[0])
        self.assertFalse(any('任务0' in line or '别家' in line for line in recent))
        self.assertNotIn('现在在帮：', added)
        self.assertEqual((argv, up), (['grok'], False))

    def test_helper_without_assist_records_has_original_screen_only(self):
        lines = pane.plan(self.p('grok'), self.snap, None)[0]
        self.assertEqual(lines, ['这是外包 Agent：Grok。', '', '按回车，在这里打开 Grok 的界面，你可以直接用它。'])

    def test_report_is_shown_and_truncated(self):
        rep = {'ok': True, 'state': '做完了', 'mtime': time.mktime((2026, 11, 18, 14, 5, 0, 0, 0, -1)), 'path': None,
               'body': '\n'.join('第 %d 行' % i for i in range(1, 31))}
        text = '\n'.join(render.plain(x) for x in pane.plan(self.p('app-ios'), self.snap, rep)[0])
        self.assertIn('最近一次汇报（11-18 14:05）：', text); self.assertIn('    做完了', text)
        self.assertIn('    第 23 行', text); self.assertNotIn('第 24 行', text); self.assertIn('……（共 31 行）', text)

    def test_report_md_lite_cleans_markup(self):
        rep = {'state': '做完了', 'mtime': 0,
               'body': '# 标题\n## 一句话\n**粗**和`代码`\n| 步骤 | 状态 |\n|---|---|\n| ① 做A | 完成 |\n├──┼──┤\n- 项目'}
        lines = [render.plain(x) for x in pane._report_lines(rep, size=(80, 40), budget=40)]
        for expected in ('标题', '一句话', '粗和代码', '步骤 · 状态', '① 做A · 完成', '• 项目'):
            self.assertIn('    ' + expected, lines)
        for markup in ('#', '**', '`', '|---', '├', '| '):
            self.assertFalse(any(markup in x for x in lines), (markup, lines))

    def test_report_wraps_to_width(self):
        body = '汉' * 150
        rep = {'state': '做完了', 'mtime': 0, 'body': body}
        lines = [render.plain(x) for x in pane._report_lines(rep, size=(60, 40), budget=40)]
        report_lines = [x for x in lines if x.startswith('    ')]
        self.assertTrue(report_lines)
        for line in report_lines:
            self.assertLessEqual(render.dw(line) + 2, 60, line)
        self.assertEqual(''.join(x[4:] for x in report_lines[1:]), body)

    def test_wrap_no_leading_punct(self):
        rep = {'state': '做完了', 'mtime': 0, 'body': '一二三四五，六七八九、十甲乙丙）丁'}
        lines = [render.plain(x) for x in pane._report_lines(rep, size=(16, 40), budget=40)][3:]
        forbidden = set('，。、；：？！）」』》】〉,.;:?!)]}…')
        self.assertGreater(len(lines), 1)
        for line in lines:
            part = line[4:]
            self.assertTrue(part)
            self.assertNotIn(part[0], forbidden, line)
            self.assertLessEqual(render.dw(line) + 2, 16, line)

    def test_wrap_keeps_short_ascii_word(self):
        rep = {'state': '做完了', 'mtime': 0, 'body': '前中文base.glb后中文'}
        lines = [render.plain(x) for x in pane._report_lines(rep, size=(16, 40), budget=40)][3:]
        self.assertTrue(any('base.glb' in line for line in lines), lines)
        for line in lines:
            self.assertLessEqual(render.dw(line) + 2, 16, line)

        long_word = 'a' * 40
        rep['body'] = long_word
        lines = [render.plain(x) for x in pane._report_lines(rep, size=(16, 40), budget=40)][3:]
        self.assertGreater(len(lines), 1)
        self.assertEqual(''.join(line[4:] for line in lines), long_word)
        for line in lines:
            self.assertLessEqual(render.dw(line) + 2, 16, line)

    def test_wrap_strips_leading_space(self):
        rep = {'state': '做完了', 'mtime': 0, 'body': '一二三四五 六七八九'}
        lines = [render.plain(x) for x in pane._report_lines(rep, size=(16, 40), budget=40)][3:]
        self.assertGreater(len(lines), 1)
        for line in lines[1:]:
            self.assertFalse(line[4:].startswith(' '), line)

        rep['body'] = '- 项目内容需要折行继续测试'
        lines = [render.plain(x) for x in pane._report_lines(rep, size=(16, 40), budget=40)][3:]
        self.assertGreater(len(lines), 1)
        self.assertTrue(lines[0][4:].startswith('• '), lines[0])
        for line in lines[1:]:
            part = line[4:]
            self.assertEqual(part[:2], '  ', line)
            self.assertEqual(render.dw(part[:2]), render.dw('• '))
            self.assertFalse(part[2:].startswith(' '), line)

    def test_md_lite_expands_tabs(self):
        text, style = pane._md_lite('\t- 项目')
        self.assertEqual(text, '    • 项目')
        self.assertIsNone(style)
        self.assertNotIn('\t', text)
        self.assertEqual(render.dw(text), 10)

    def test_report_fits_height(self):
        rep = {'state': '做完了', 'mtime': 0, 'body': '\n'.join('第 %d 行' % i for i in range(1, 101))}
        person = self.p('app-3d', sid='bbbb2222-0000-4000-8000-000000000002')
        lines = pane.plan(person, self.snap, rep, size=(80, 20))[0]
        self.assertLessEqual(len(lines), 20 - 7)
        self.assertIn('……（共 101 行）', lines[-1])
        self.assertTrue(lines[0].startswith('这是一个后台会话'), lines[0])

    def test_report_state_colors(self):
        for state, color in (('做完了', 'busy'), ('卡住了', 'hot'), ('等回答', 'wait'), ('等验收', 'wait'), (None, 'dim')):
            with self.subTest(state=state):
                rep = {'state': state, 'mtime': 0, 'body': ''}
                lines = pane._report_lines(rep, size=(80, 40), budget=40)
                self.assertIn(render.fg(color), lines[2])
                self.assertEqual(render.plain(lines[2]), '    ' + (state or '（汇报第一行格式不对）'))

    def test_console_no_append_system_prompt(self):
        # 规矩改由开工卡钩子按会话附上（任务 1）：对话位不管哪种情况，命令行里都不带角色说明
        people = [self.p('zongkong'), self.p('zongkong', sid=None, session=None), self.p('app-3d'),
                  self.p('zongkong', sid='bbbb2222-0000-4000-8000-000000000002')]
        for has in (False, True):
            if has:
                transcript('f728e59b-68c2-50fc-8221-f1235fa5f821'); transcript('c7185d3a-37d4-5e96-8476-47ad7ab4e7bd')
            for p in people:
                self.assertNotIn('--append-system-prompt', pane.plan(p, self.snap, None)[1] or [], (has, p.get('sid')))

    def test_outside(self):
        self.assertEqual(pane.plan_outside()[1][-1], 'agents')

    def test_outside_first_line(self):
        self.fake('agents.json', '[]')
        with mock.patch.object(pane.status, 'outside_waiting', return_value=0):
            self.assertEqual(pane.plan_outside()[0][1], '现在没有人在等你。')
        with mock.patch.object(pane.status, 'outside_waiting', return_value=2):
            self.assertEqual(pane.plan_outside()[0][1], '任务栏以外还有 2 个会话在等你（不在花名册上，这里不列名字）。')

    def test_child_disables_terminal_title(self):
        out = pathlib.Path(tempfile.mkdtemp()) / 'e'
        self.addCleanup(shutil.rmtree, str(out.parent))
        pane._run_child(['/bin/sh', '-c', 'echo "$CLAUDE_CODE_DISABLE_TERMINAL_TITLE" > %s' % out])
        self.assertEqual(out.read_text().strip(), '1')

    def test_stopped_without_transcript_starts_new(self):
        # I4：有会话 ID、没在跑、对话记录又不在了：按「没有会话」开新的，先说明原来的找不到了
        lines, argv, up = pane.plan(self.p('app-3d'), self.snap, None)
        self.assertEqual(lines, ['这个人原来的会话找不到对话记录了。', '', '按回车，在后台开一个新会话「App 开发部-美术」，再接到这里。'])
        self.assertTrue(up); self.assertIsNone(argv)
        # 总裁办公室也一样；还没有会话时首行说明这是总裁办公室
        lines, argv, up = pane.plan(self.p('zongkong'), self.snap, None)
        self.assertEqual(lines[:3], ['这个人原来的会话找不到对话记录了。', '', '按回车，在后台开一个新会话「总裁办公室」，再接到这里。'])
        self.assertTrue(up)
        lines, argv, up = pane.plan(self.p('zongkong', sid=None, session=None), self.snap, None)
        self.assertEqual(lines[0], '这里是总裁办公室，你的决策对话。'); self.assertTrue(up)

    def test_run_child_gets_default_ctrl_c(self):
        # I1：对话位自己不理 Ctrl+C，但它起的 claude 要照常收得到
        self.addCleanup(signal.signal, signal.SIGINT, signal.getsignal(signal.SIGINT))
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        check = 'import signal, sys; sys.exit(0 if signal.getsignal(signal.SIGINT) is signal.default_int_handler else 5)'
        self.assertEqual(pane._run_child(['/usr/bin/python3', '-c', check]), (0, False))

    def test_watch_true_terms_child(self):
        # 换班：watch 为真，子进程被 SIGTERM，返回「因 watch 结束」
        t = time.time()
        with mock.patch.object(pane, 'WATCH_EVERY', 0.05), mock.patch.object(pane, 'KILL_AFTER', 0.5):
            code, by_watch = pane._run_child(['/bin/sleep', '3'], lambda: True)
        self.assertTrue(by_watch); self.assertLess(time.time() - t, 2)

    def test_watch_error_does_not_kill(self):
        # 花名册读不了：当没变，子进程自然退出
        def bad():
            raise OSError('读不了')
        with mock.patch.object(pane.os, 'kill') as k, mock.patch.object(pane, 'WATCH_EVERY', 0.05):
            r = pane._run_child(['/bin/sleep', '0.3'], bad)
        self.assertEqual(r, (0, False)); k.assert_not_called()

    def test_watch_false_child_exits_naturally(self):
        with mock.patch.object(pane, 'WATCH_EVERY', 0.05):
            self.assertEqual(pane._run_child(['/bin/sleep', '0.2'], lambda: False), (0, False))

    def test_watch_kills_with_sigkill_if_term_ignored(self):
        t = time.time()
        with mock.patch.object(pane, 'WATCH_EVERY', 0.05), mock.patch.object(pane, 'KILL_AFTER', 0.3):
            code, by_watch = pane._run_child(['/bin/sh', '-c', 'trap "" TERM; while :; do sleep 0.1; done'], lambda: True)
        self.assertTrue(by_watch); self.assertLess(time.time() - t, 3)

    def set_sid(self, sid):
        def f(doc):
            (roster.by_id(doc, 'app-ios').__setitem__('sid', sid) if sid else roster.by_id(doc, 'app-ios').pop('sid', None))
        roster.update(f)

    def test_sid_watch(self):
        A, B = 'aaaa1111-0000-4000-8000-000000000001', 'bbbb1111-0000-4000-8000-000000000002'
        self.set_sid(A)
        w = pane._sid_watch('app-ios', A)
        self.assertFalse(w())
        self.set_sid(B); self.assertTrue(w())
        with mock.patch.object(pane.roster, 'load', side_effect=OSError('x')):
            self.assertRaises(OSError, w)   # 读不了照实抛，_run_child 把它当没变
        self.assertTrue(pane._sid_watch('nobody', A)())
        # sid0 为 None：第一个非空 sid 当起点，不算换班；之后再变才算
        self.set_sid(None); w = pane._sid_watch('app-ios', None)
        self.assertFalse(w()); self.set_sid(A); self.assertFalse(w()); self.set_sid(B); self.assertTrue(w())

    def test_stale_fresh_status_never_resumes_or_starts(self):
        old = 'c7185d3a-37d4-5e96-8476-47ad7ab4e7bd'
        transcript(old)
        self.fake('agents_rc', '1')
        title, lines, argv, up, _ = pane._screen('app-3d', fresh=True)
        self.assertIsNone(argv)
        self.assertFalse(up)
        self.assertIn('状态未知', '\n'.join([title] + lines))
        self.assertNotIn('--resume', argv or [])
        self.assertEqual(pane._screen('grok', fresh=True)[2], ['grok'])

    def test_redraw_uses_cache_and_enter_asks_fresh(self):
        # 十几个对话位每 4 秒各重画一次：平时用 4 秒的状态缓存，不然每秒要起三个 claude agents；按回车那一下现查
        pane._screen('app-ios')
        self.assertEqual(self.calls_after(lambda: pane._screen('app-ios')), [])
        self.assertEqual(len(self.calls_after(lambda: pane._screen('app-ios', fresh=True))), 1)

    def test_b7_fresh_screen_shows_align_skip_or_fail_reason_without_auto_align_prompt(self):
        self.fake('agents.json', '[]')
        roster.update(lambda d: d.update(engine='Agy'))
        for res, detail in (('skip', '旧后台会话停不掉：超时'), ('fail', '写入交接信失败：磁盘已满')):
            with self.subTest(res=res):
                with mock.patch.object(pane.agyrun, 'align_person', return_value=(res, detail)) as al:
                    title, lines, argv, up, _ = pane._screen('app-ios', fresh=True)
                al.assert_called_once_with('app-ios', wait_grace=True)
                text = '\n'.join(lines)
                self.assertIn(detail, text)
                self.assertNotIn('按回车，自动完成引擎对齐', text)
                self.assertIsNone(argv)
                self.assertFalse(up)
        # 在 pane.run 中按回车后，屏上同样显示该原因且不再起 agy-open 重跑一遍对齐
        out = io.StringIO()
        ran = []
        for sig in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))
        with mock.patch.object(pane.agyrun, 'align_person', return_value=('fail', '写入交接信失败：磁盘已满')) as al2, \
                mock.patch.object(pane, '_run_child', side_effect=lambda a, watch=None: ran.append(a) or (0, False)), \
                mock.patch.object(pane.sys, 'stdin', FakeStdin([('\n', True), ('', False)])), \
                mock.patch.object(pane.sys, 'stdout', out), \
                mock.patch.object(pane.select, 'select', lambda r, w, x, t: ([r[0]], [], [])):
            pane.run('app-ios')
        self.assertEqual(al2.call_count, 1)
        self.assertEqual(ran, [])
        last = out.getvalue().split('\x1b[2J')[-1]
        self.assertIn('写入交接信失败：磁盘已满', last)
        self.assertNotIn('按回车，自动完成引擎对齐', last)

    def test_c7_unaligned_claude_waiting_or_working_keeps_claude_attach(self):
        from company import status
        roster.update(lambda d: d.update(engine='Agy'))
        app = roster.by_id(roster.load(), 'app')
        sid = app['sid']
        for job, row in (
            ('job_wait', {'kind': 'background', 'id': 'job_wait', 'state': 'blocked', 'status': 'waiting', 'sessionId': sid, 'pid': 302}),
            ('job_work', {'kind': 'background', 'id': 'job_work', 'state': 'working', 'status': 'idle', 'sessionId': sid, 'pid': 301}),
        ):
            with self.subTest(job=job):
                self.fake('agents.json', json.dumps([row]))
                snap = status.snapshot(max_age=0)
                lines, argv, up = pane.plan(app, snap, None)
                self.assertEqual(argv, pane.ext.argv_attach(job))
                self.assertFalse(up)
                self.assertNotIn('自动完成引擎对齐', '\n'.join(lines))
                _, _, argv_fresh, up_fresh, _ = pane._screen('app', fresh=True)
                self.assertEqual(argv_fresh, pane.ext.argv_attach(job))
                self.assertFalse(up_fresh)
                self.assertEqual(roster.by_id(roster.load(), 'app')['engine'], 'Claude')

        # 普通空闲（state=blocked, status=idle）或进程已死的残留 working：照常走 agy-open
        for tag, row in (
            ('idle_blocked', {'kind': 'background', 'id': 'job_idle', 'state': 'blocked', 'status': 'idle', 'sessionId': sid, 'pid': 303}),
            ('dead_working', {'kind': 'background', 'id': 'job_dead', 'state': 'working', 'sessionId': sid}),
        ):
            with self.subTest(tag=tag):
                snap = status._parse([row])
                _, argv, up = pane.plan(app, snap, None)
                self.assertIn('agy-open', argv)
                self.assertFalse(up)

    def test_c8_pane_plan_always_passes_wait_for_agy_posts(self):
        from company import ext, status
        snap = status._parse([])
        # 1. 已在 Agy 上且当前空闲：也带 --wait（防对齐后到打开前被 mail-deliver 抢先起轮转）
        p_agy = dict(self.p('app'), engine='Agy', sid='5b140000-1111-4222-8333-0000000000c8')
        _, argv_idle, up_idle = pane.plan(p_agy, snap, None)
        self.assertEqual(argv_idle, ext.argv_agy_open('app', wait=True))
        self.assertFalse(up_idle)
        # 2. 还在 Claude 上、目标已切到 Agy 的待对齐岗位：也带 --wait
        roster.update(lambda d: d.update(engine='Agy'))
        _, argv_pending, up_pending = pane.plan(self.p('app-ios'), snap, None)
        self.assertEqual(argv_pending, ext.argv_agy_open('app-ios', wait=True))
        self.assertFalse(up_pending)


class FakeStdin:
    """对话位的标准输入：按顺序给出每次 readline 的结果；isatty 跟着每一步变。"""

    def __init__(self, steps):
        self.steps = list(steps)   # [(readline 的结果, 是不是终端)]
        self.tty = True

    def readline(self):
        text, self.tty = self.steps.pop(0)
        return text

    def isatty(self):
        return self.tty

    def fileno(self):
        return 0


class TestRun(Case):
    """pane.run 主循环：用假的标准输入和 select 驱动，不起真终端。"""

    def setUp(self):
        super().setUp(); roster.load()
        for sig in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):   # pane.run 改了这三个：还原，别让后面的测试被 TERM 时悄悄退 0
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))
        self.out, self.sleeps = io.StringIO(), []

    def run_pane(self, stdin, on_select=lambda n: True):
        n = []

        def select(r, w, x, t):
            n.append(1)
            return ([r[0]] if on_select(len(n)) else [], [], [])
        with mock.patch.object(pane.sys, 'stdin', stdin), mock.patch.object(pane.sys, 'stdout', self.out), \
                mock.patch.object(pane.select, 'select', select), mock.patch.object(pane.time, 'sleep', self.sleeps.append):
            pane.run('app-ios')

    def test_run_passes_terminal_size_to_regular_and_fresh_screens(self):
        self.out = mock.Mock()
        self.out.fileno.return_value = 1
        seen = []

        def screen(pid, fresh=False, size=None):
            seen.append((fresh, size))
            return ('t', [], None, False, None)
        with mock.patch.object(pane, '_screen', side_effect=screen), \
                mock.patch.object(pane.os, 'get_terminal_size', return_value=(60, 20)):
            self.run_pane(FakeStdin([('\n', True), ('', False)]))
        self.assertEqual(seen[:2], [(False, (60, 20)), (True, (60, 20))])

    def test_ignores_ctrl_c_and_survives_eof_on_terminal(self):
        # I1：Ctrl+C 不能把对话位打死；终端上按 Ctrl+D（读到空串）接着等，不睡一小时；标准输入不是终端了才退出
        self.run_pane(FakeStdin([('', True), ('', True), ('', False)]))
        self.assertIs(signal.getsignal(signal.SIGINT), signal.SIG_IGN)
        self.assertEqual(len(self.sleeps), 2); self.assertTrue(all(0 < s <= 1 for s in self.sleeps), self.sleeps)

    def test_exits_when_pty_master_closes_after_ctrl_d(self):
        import pty
        m, s = pty.openpty()
        stdin = os.fdopen(s, 'r', encoding='utf-8')
        self.addCleanup(stdin.close)
        os.write(m, b'\x04')   # 先发一次真 Ctrl+D：主端还开着，对话位不能退

        def on_sleep(sec):
            self.sleeps.append(sec)
            if len(self.sleeps) == 1:
                os.close(m)    # 关掉主端（zellij 删会话）：macOS 上 stdin.isatty() 仍为真，但 POLLHUP 置位，对话位必须退出
            elif len(self.sleeps) > 3:
                raise AssertionError('PTY 主端关闭后对话位仍在空转')

        with mock.patch.object(pane, '_screen', return_value=('t', [], None, False, None)), \
                mock.patch.object(pane.sys, 'stdin', stdin), mock.patch.object(pane.sys, 'stdout', self.out), \
                mock.patch.object(pane.time, 'sleep', on_sleep):
            pane.run('app-ios')
        self.assertEqual(len(self.sleeps), 1)

    def test_enter_brings_up_in_background_then_attaches(self):
        # 按回车：先在屏上打一行「正在后台起会话」（新开最长要等十几秒），再 call.open_bg 在后台起会话，再 attach 它；
        # 起不来时把原因留在说明屏上，什么命令都不运行
        ran, seen = [], []
        results = [pane.call._CallError('「App 开发部 · iOS」正在被另一个会话派活'), 'ab12cd34']

        def open_bg(pid):
            seen.append(self.out.getvalue().endswith('正在后台起会话，几秒后接进来……'))
            r = results.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        with mock.patch.object(pane, '_run_child', side_effect=lambda argv, watch=None: ran.append(argv) or (0, False)), \
                mock.patch.object(pane.call, 'open_bg', side_effect=open_bg):
            self.run_pane(FakeStdin([('\n', True), ('\n', True), ('', False)]))
        self.assertEqual(seen, [True, True])
        self.assertIn('「App 开发部 · iOS」正在被另一个会话派活', self.out.getvalue())
        self.assertEqual(ran, [pane.ext.argv_attach('ab12cd34')])

    def test_b6_pane_run_switches_to_agy_or_shows_note_when_open_bg_sees_agy(self):
        # 算好 up=True 后、open_bg 拿锁发现人已切到 agy：对话位直接改按 agy-open 打开；若暂不能打开则提示在说明屏上
        ran = []
        agy_argv = pane.ext.argv_agy_open('app-ios', wait=True)
        fresh_screens = [
            ('t', ['旧 Claude 说明'], None, True, None),
            ('t', ['新 agy 说明'], agy_argv, False, '5b140000-1111-4222-8333-0000000000b6'),
        ]
        err_cls = getattr(pane.call, '_SwitchedToAgy', pane.call._CallError)
        with mock.patch.object(pane, '_run_child', side_effect=lambda argv, watch=None: ran.append(argv) or (0, False)), \
                mock.patch.object(pane.call, 'open_bg', side_effect=err_cls('「App 开发部 · iOS」已切到 agy，未在后台起 Claude 会话。')), \
                mock.patch.object(pane, '_screen', side_effect=lambda pid, fresh=False, size=None: fresh_screens.pop(0) if fresh else ('t', ['屏'])):
            self.run_pane(FakeStdin([('\n', True), ('', False)]))
        self.assertEqual(ran, [agy_argv])

        self.out = io.StringIO()
        ran2 = []
        fresh_screens2 = [
            ('t', ['旧 Claude 说明'], None, True, None),
            ('t', ['暂无法对齐'], None, False, None),
        ]
        err_cls2 = getattr(pane.call, '_SwitchedToAgy', pane.call._CallError)
        with mock.patch.object(pane, '_run_child', side_effect=lambda argv, watch=None: ran2.append(argv) or (0, False)), \
                mock.patch.object(pane.call, 'open_bg', side_effect=err_cls2('「App 开发部 · iOS」已切到 agy，未在后台起 Claude 会话。')), \
                mock.patch.object(pane, '_screen', side_effect=lambda pid, fresh=False, size=None: fresh_screens2.pop(0) if fresh else ('t', ['屏'])):
            self.run_pane(FakeStdin([('\n', True), ('', False)]))
        self.assertEqual(ran2, [])
        self.assertIn('已切到 agy', self.out.getvalue())

    def test_handoff_reattaches_without_enter(self):
        # 因 watch 结束：不等回车，现算说明屏，能接就直接接新会话
        ran = []
        screens = [('t', [], pane.ext.argv_attach('old'), False, 'sid-old'), ('t', [], pane.ext.argv_attach('new'), False, 'sid-new')]

        def child(argv, watch=None):
            ran.append((argv, watch is not None))
            return (0, len(ran) == 1)
        with mock.patch.object(pane, '_run_child', side_effect=child), \
                mock.patch.object(pane, '_screen', side_effect=lambda pid, fresh=False, size=None: screens.pop(0) if fresh else ('t', [])):
            self.run_pane(FakeStdin([('\n', True), ('', False)]))
        self.assertEqual([a for a, _ in ran], [pane.ext.argv_attach('old'), pane.ext.argv_attach('new')])
        self.assertTrue(all(w for _, w in ran))
        self.assertNotIn('岗位换给了新会话', self.out.getvalue().split('\x1b[2J')[-1])   # 自动接上后，之后的说明屏不挂旧提示

    def test_is_claude_attach(self):
        for argv in list(pane.ENGINE_CMD.values()) + [pane.ext.argv_sessions()]:
            self.assertFalse(pane._is_claude_attach(argv), argv)
        self.assertTrue(pane._is_claude_attach(pane.ext.argv_attach('ab12cd34')))

    def test_handoff_without_new_sid_shows_note(self):
        screens = [('t', [], pane.ext.argv_attach('old'), False, 'sid-old'), ('t', ['x'], None, True, None)]
        with mock.patch.object(pane, '_run_child', return_value=(0, True)), \
                mock.patch.object(pane, '_screen', side_effect=lambda pid, fresh=False, size=None: screens.pop(0) if fresh else ('t', ['x'])):
            self.run_pane(FakeStdin([('\n', True), ('', False)]))
        self.assertIn('岗位换给了新会话，等它起来后按回车接进来', self.out.getvalue())

    def test_handoff_note_only_when_enter_will_help(self):
        # 收工/删人、花名册只有会话名没 sid（up=False）：不说「按回车接进来」，让说明屏正文自己说
        for last in (('（已移除）', ['这个人已经不在花名册上了。'], None, False, None), ('t', ['请核对花名册'], None, False, None)):
            self.out.seek(0); self.out.truncate()
            screens = [('t', [], pane.ext.argv_attach('old'), False, 'sid-old'), last]
            with mock.patch.object(pane, '_run_child', return_value=(0, True)), \
                    mock.patch.object(pane, '_screen', side_effect=lambda pid, fresh=False, size=None: screens.pop(0) if fresh else ('t', ['x'])):
                self.run_pane(FakeStdin([('\n', True), ('', False)]))
            self.assertNotIn('岗位换给了新会话', self.out.getvalue())

    def test_attach_watches_the_sid_screen_used(self):
        # M4：_attach 拿到的是 _screen 算 argv 时用的 sid，不是之后另读的
        seen = []
        screens = [('t', [], pane.ext.argv_attach('old'), False, 'sid-old')]
        with mock.patch.object(pane, '_attach', side_effect=lambda pid, argv, sid=None: seen.append(sid) or (0, False)), \
                mock.patch.object(pane, '_screen', side_effect=lambda pid, fresh=False, size=None: screens.pop(0) if fresh else ('t', [])):
            self.run_pane(FakeStdin([('\n', True), ('', False)]))
        self.assertEqual(seen, ['sid-old'])

    def test_screen_returns_the_sid_it_used(self):
        self.assertEqual(pane._screen('app-3d')[4], roster.by_id(roster.load(), 'app-3d').get('sid'))

    def test_tty_restored_after_child_pty(self):
        # M3：子进程把终端弄成 raw 再被杀，回来要恢复，并写退出备用屏/鼠标上报的序列
        import os, pty, termios, tty
        master, slave = pty.openpty()
        self.addCleanup(os.close, master); self.addCleanup(os.close, slave)
        before = termios.tcgetattr(slave)
        stdin = os.fdopen(os.dup(slave), 'r'); self.addCleanup(stdin.close)
        os.write(master, b'\n')
        calls = []

        def child(argv, watch=None):
            tty.setraw(slave, termios.TCSANOW); calls.append(1)
            return (0, False)

        def select(r, w, x, t):
            if len(calls) >= 1:
                raise KeyboardInterrupt   # 子进程回来之后停下，不再进下一轮
            return ([r[0]], [], [])
        screens = [('t', [], pane.ext.argv_attach('old'), False, 'sid-old')]
        with mock.patch.object(pane.sys, 'stdin', stdin), mock.patch.object(pane.sys, 'stdout', self.out), \
                mock.patch.object(pane.select, 'select', select), mock.patch.object(pane, '_run_child', child), \
                mock.patch.object(pane, '_screen', side_effect=lambda pid, fresh=False, size=None: screens.pop(0) if fresh else ('t', [])):
            with self.assertRaises(KeyboardInterrupt):
                pane.run('app-ios')
        m = termios.ICANON | termios.ECHO | termios.ISIG   # 别的位（macOS 内核自己管的）不比
        self.assertEqual(termios.tcgetattr(slave)[3] & m, before[3] & m)
        self.assertTrue(before[3] & termios.ICANON)
        self.assertIn(pane.TTY_RESET, self.out.getvalue())

    def test_non_tty_stdin_does_not_touch_termios(self):
        with mock.patch.object(pane.termios, 'tcsetattr') as ts:
            self.run_pane(FakeStdin([('', False)]))
        ts.assert_not_called()

    def test_bad_roster_shows_a_note_and_recovers(self):
        # M4：手改把编号写成列表，对话位不退出，说明屏上提示；改好以后自己恢复
        f = paths.roster_file(); good = f.read_text(encoding='utf-8')
        doc = json.loads(good); doc['people'][3]['id'] = ['app-ios']
        f.write_text(json.dumps(doc, ensure_ascii=False), encoding='utf-8')

        def on_select(n):
            if n == 1:
                self.assertIn('花名册读不了，先等它改好', self.out.getvalue())
                f.write_text(good, encoding='utf-8')
                return False    # 4 秒到了、没按键：重画
            self.assertIn('App 开发部 · iOS', self.out.getvalue())
            return True         # 然后标准输入关了：退出
        self.run_pane(FakeStdin([('', False)]), on_select)

    def screen_when(self, target, err):
        """target 抛 err 时，对话位说明屏的标题。"""
        with mock.patch.object(*target, side_effect=err):
            self.run_pane(FakeStdin([('', False)]))
        return self.out.getvalue()

    def test_roster_errors_of_any_kind_say_roster(self):
        # 花名册那一步出的错，不管是不是 RosterError（比如锁文件建不了），都说花名册
        text = self.screen_when((pane.roster, 'load'), OSError('磁盘满了'))
        self.assertIn('花名册读不了，先等它改好', text); self.assertNotIn('读不了状态或汇报', text)

    def test_other_read_errors_say_status_or_report(self):
        # 状态缓存、汇报读不了：不能说成花名册的问题
        for target in ((pane.status, 'snapshot'), (pane.posts, 'latest_report')):
            self.out = io.StringIO()
            text = self.screen_when(target, OSError('权限不够'))
            self.assertIn('读不了状态或汇报，稍后会自己重试', text, target); self.assertNotIn('花名册读不了', text)


class TestInbox(Case):
    """「等你的事」：花名册上在等老板的人，各自要他定什么，汇成一张单子。只读。"""

    def setUp(self):
        super().setUp(); roster.load(); self.fake('agents.json', '[]')

    def report(self, pid, text, name='20261126-202500.md'):
        d = paths.reports_dir(pid); d.mkdir(parents=True, exist_ok=True)
        (d / name).write_text(text, encoding='utf-8')

    def lines(self, outside=0, width=None):
        with mock.patch.object(pane.status, 'outside_waiting', return_value=outside):
            return pane.inbox_lines(width)

    def test_nobody_waiting(self):
        self.report('app', '做完了\n都好了。\n')
        self.assertEqual(self.lines(), ['拍板页 https://paiban.test（没有等你定的）', '现在没有人在等你。'])
        with mock.patch.object(pane.status, 'outside_waiting', return_value=0):
            lines, argv, up = pane.plan_outside()
        self.assertEqual(lines[1], '现在没有人在等你。')
        self.assertIn('按回车，在这里看全部会话（claude agents）。', lines)
        self.assertEqual((argv[-1], up), ('agents', False))

    def test_leader_asks_are_listed(self):
        self.report('app', '等回答\n做了三件事。\n\n## 要老板定\n- 发不发 1.0.9｜发 / 等｜推荐发\n- 买不买域名｜买 / 不买｜推荐买\n\n## 证据\n- 略\n')
        self.report('food', '等验收\n\n重同步跑完了，一共 10504 条。\n## 结论\n第二行。\n第三行不显示。\n', name='20261126-1820.md')
        text = '\n'.join(self.lines())
        self.assertIn('App 开发部 · leader　等回答（', text)
        self.assertIn('    • 发不发 1.0.9｜发 / 等｜推荐发\n    • 买不买域名｜买 / 不买｜推荐买', text)
        self.assertNotIn('略', text); self.assertNotIn('做了三件事', text)
        # 没写「要老板定」小节的：给汇报开头两行
        self.assertIn('数据专项组 · leader　等验收', text)
        self.assertIn('    重同步跑完了，一共 10504 条。\n    第二行。', text)
        self.assertNotIn('第三行', text); self.assertNotIn('结论', text)
        self.assertLess(text.index('App 开发部'), text.index('数据专项组'))

    def test_long_opening_line_is_cut_short(self):
        self.report('food', '等验收\n' + '长' * 200 + '\n')
        line = next(x for x in self.lines() if '长' in x)
        self.assertEqual(line, '    ' + '长' * 59 + '…')

    def test_console_first_staff_last_in_one_line(self):
        self.report('app-3d', '等回答\n样片出了，看不看？\n')
        self.report('app-ios', '等验收\n包打好了。\n')
        self.report('tob', '等回答\n\n## 要老板定\n- 报价给不给\n')
        self.report('zongkong', '等验收\n\n## 要老板定\n- 重开一次任务栏\n')
        lines = self.lines()
        text = '\n'.join(lines)
        self.assertLess(text.index('总裁办公室　等验收'), text.index('ToB 业务部 · leader'))
        self.assertEqual(lines[-1], '员工里在等的（先归各自的 leader）：App 开发部 · iOS（等验收）、App 开发部 · 美术（等回答）')
        self.assertNotIn('样片出了', text)

    def test_outside_only_by_count(self):
        self.assertEqual(self.lines(outside=3), ['拍板页 https://paiban.test（没有等你定的）', '任务栏以外还有 3 个会话在等你（不在花名册上，这里不列名字）。'])
        self.report('tob', '等回答\n\n## 要老板定\n- 报价给不给\n')
        lines = self.lines(outside=3)
        self.assertIn('ToB 业务部 · leader　等回答', lines[1])
        self.assertEqual(lines[-1], '任务栏以外还有 3 个会话在等你（不在花名册上，这里不列名字）。')

    def test_session_waiting_without_report(self):
        self.fake('agents.json', json.dumps([{'sessionId': 'db451524-4011-5023-a6ad-42babac9f3de', 'pid': 1, 'state': 'blocked', 'kind': 'background', 'id': 'aaaa1111'}]))
        text = '\n'.join(self.lines())
        self.assertIn('ToB 业务部 · leader　等回话', text)
        self.assertIn('    （没有新汇报，点左边它那一行看它在问什么）', text)

    def test_too_many_asks_are_capped(self):
        self.report('app', '等回答\n\n## 要老板定\n' + ''.join('- 第 %d 件\n' % i for i in range(1, 10)))
        text = '\n'.join(self.lines())
        self.assertIn('• 第 6 件', text); self.assertNotIn('第 7 件', text); self.assertIn('    ……还有 3 件，点左边它那一行看全', text)

    def test_long_ask_wraps_to_width_and_page_fits_height(self):
        self.report('app', '等回答\n\n## 要老板定\n- ' + '很长的一件事' * 12 + '\n' + ''.join('- 第 %d 件\n' % i for i in range(2, 6)))
        for line in self.lines(width=40):
            self.assertLessEqual(render.dw(line), 40, line)
        self.assertGreater(len(self.lines(width=40)), len(self.lines()))
        with mock.patch.object(pane.status, 'outside_waiting', return_value=0):
            lines = pane.plan_outside(size=(44, 16))[0]
        self.assertLessEqual(len(lines), 16 - 7)
        self.assertIn('按回车，在这里看全部会话（claude agents）。', lines)   # 压行也不能把怎么操作挤掉
        self.assertTrue(any('没显示完' in x for x in lines), lines)

    def test_broken_roster_does_not_raise(self):
        paths.roster_file().write_text('{坏的', encoding='utf-8')
        lines, argv, up = pane.plan_outside()
        self.assertEqual(argv[-1], 'agents')
        self.assertIn('花名册读不了', '\n'.join(lines))


class TestAgyOpenWait(Case):
    """第 1 项：agy 正在后台跑一轮时按回车跟随实时日志，轮末一放锁就清屏进入 agy 交互界面。"""

    SID = '5b140000-1111-4222-8333-000000000901'

    def setUp(self):
        super().setUp()
        for sig in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))
        self.fake('agents.json', '[]')
        self.fake('agy_conv_list', 'Saved conversations: 0\n')

        def to_agy(d):
            next(x for x in d['depts'] if x['name'] == 'App 开发部')['engine'] = 'Agy'
            roster.by_id(d, 'app').update(engine='Agy', sid=self.SID, model='gemini-4-neon-xhigh')

        roster.update(to_agy)

    def _hold_run_lock(self, pid='app'):
        import fcntl
        from company import agyrun
        lp = agyrun._lock_path(pid)
        lp.parent.mkdir(parents=True, exist_ok=True)
        fh = open(str(lp), 'a')
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.addCleanup(fh.close)
        return fh

    def test_argv_agy_open_and_superclaude_cli_flags(self):
        import importlib.machinery
        import importlib.util
        from company import agyrun, ext
        base = ext.argv_agy_open('app')
        self.assertEqual(base[-2:], ['agy-open', 'app'])
        self.assertEqual(ext.argv_agy_open('app', True), base + ['--wait'])
        self.assertEqual(ext.argv_agy_open('app', wait=False), base)

        loader = importlib.machinery.SourceFileLoader('superclaude_wait_cli', str(paths.repo() / 'bin' / 'superclaude'))
        sc = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(sc)
        seen = []
        with mock.patch.object(agyrun, 'open_interactive', side_effect=lambda pid, force=False, wait=False: seen.append((pid, force, wait)) or 0):
            self.assertEqual(sc.main(['agy-open', 'app']), 0)
            self.assertEqual(sc.main(['agy-open', 'app', '--wait']), 0)
            self.assertEqual(sc.main(['agy-open', 'app', '--force']), 0)
            self.assertEqual(sc.main(['agy-open', 'app', '--force', '--wait']), 0)
            self.assertEqual(sc.main(['agy-open', 'app', '--wait', '--force']), 0)
            self.assertEqual(sc.main(['agy-open', '--wait', 'app', '--force']), 0)
        self.assertEqual(seen, [
            ('app', False, False),
            ('app', False, True),
            ('app', True, False),
            ('app', True, True),
            ('app', True, True),
            ('app', True, True),
        ])

    def test_pane_busy_screen_uses_wait_command_with_or_without_turns_log(self):
        from company import ext, status
        fh = self._hold_run_lock('app')
        try:
            snap = status.snapshot(max_age=0)
            person = roster.by_id(roster.load(), 'app')
            # turns.log 不存在时回车命令照样是 agy-open --wait，不再是 None
            lines, argv, up = pane.plan(person, snap, None)
            self.assertFalse(up)
            self.assertEqual(argv, ext.argv_agy_open('app', wait=True))
            self.assertEqual(lines[:3], [
                '这是一个 Agy 会话，正在后台跑一轮（在忙）。',
                '',
                '按回车：先看这一轮的实时日志，这一轮一结束自动打开 Agy 界面（退出 Agy 后自动回到这里）。',
            ])
            # turns.log 存在时保留最近进展，命令同样带 --wait
            tlog = paths.agy_state_dir('app') / 'turns.log'
            tlog.write_text('第1步：检查接口\n第2步：跑单测\n', encoding='utf-8')
            lines2, argv2, _ = pane.plan(person, snap, None)
            self.assertEqual(argv2, ext.argv_agy_open('app', wait=True))
            self.assertIn('最近进展：', lines2)
            self.assertIn('  第2步：跑单测', lines2)
        finally:
            fh.close()

    def test_open_interactive_wait_false_still_refuses_when_locked(self):
        from company import agyrun
        fh = self._hold_run_lock('app')
        try:
            out = io.StringIO()
            with mock.patch.object(agyrun.sys, 'stdout', out):
                rc = agyrun.open_interactive('app', wait=False)
            self.assertEqual(rc, agyrun.OPEN_REFUSED)
            self.assertIn('正在跑后台轮转', agyrun.take_open_note('app'))
        finally:
            fh.close()

    def test_open_interactive_wait_true_tails_follows_clears_and_opens(self):
        import fcntl
        import threading
        from company import agyrun, ext
        tlog = paths.agy_state_dir('app') / 'turns.log'
        tlog.parent.mkdir(parents=True, exist_ok=True)
        tlog.write_text(''.join('旧日志第 %d 行\n' % i for i in range(1, 51)), encoding='utf-8')
        # 模拟首轮尚未登记 sid、后台轮转期间才写入新 sid
        new_sid = '5b140000-1111-4222-8333-000000000999'
        roster.update(lambda d: roster.set_agy_sid(d, 'app', None))
        fh = self._hold_run_lock('app')

        def bg_turn():
            time.sleep(0.15)
            with open(str(tlog), 'a', encoding='utf-8') as tf:
                tf.write('实时追加：本轮收尾完成\n')
            roster.update(lambda d: roster.set_agy_sid(d, 'app', new_sid))
            time.sleep(0.15)
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()

        t = threading.Thread(target=bg_turn)
        out = io.StringIO()
        opened = []

        def fake_inter(cwd, model, sid):
            # 交互期间仍然拿着 run.lock，且 state.holder == 'open'
            self.assertTrue(agyrun.is_busy('app'))
            self.assertEqual(agyrun.read_state('app').get('holder'), 'open')
            opened.append((model, sid))
            return 0

        t.start()
        try:
            with mock.patch.object(agyrun.sys, 'stdout', out), \
                    mock.patch.object(ext, 'agy_interactive', side_effect=fake_inter), \
                    mock.patch.object(ext, 'start_detached', return_value=4242):
                rc = agyrun.open_interactive('app', wait=True)
        finally:
            t.join(timeout=5)

        self.assertEqual(rc, 0)
        self.assertEqual(opened, [('gemini-4-neon-xhigh', new_sid)])
        self.assertFalse(agyrun.is_busy('app'))
        self.assertEqual(agyrun.read_state('app').get('holder'), '')
        printed = out.getvalue()
        self.assertIn('「App 开发部 · leader」正在后台跑这一轮，下面是实时日志；这一轮一结束就自动打开 Agy 界面（退出 Agy 后自动回到这里）。', printed)
        self.assertNotIn('旧日志第 10 行\n', printed)
        self.assertIn('旧日志第 11 行\n', printed)
        self.assertIn('旧日志第 50 行\n', printed)
        self.assertIn('实时追加：本轮收尾完成\n', printed)
        self.assertIn('\033[2J\033[H', printed)
        self.assertLess(printed.index('实时追加：本轮收尾完成'), printed.index('\033[2J\033[H'))

    def _wait_open_with_active(self, active_seq):
        """后台占着锁 0.2 秒后放开；放锁后 agy conversations list 依次返回 active_seq 里的结果。"""
        import fcntl
        import threading
        from company import agyrun, ext
        fh = self._hold_run_lock('app')

        def bg_turn():
            time.sleep(0.2)
            fcntl.flock(fh, fcntl.LOCK_UN)

        t = threading.Thread(target=bg_turn)
        seq = list(active_seq)

        def nxt():
            got = seq.pop(0) if len(seq) > 1 else seq[0]
            if isinstance(got, BaseException):
                raise got
            return got
        t.start()
        try:
            with mock.patch.object(agyrun.sys, 'stdout', io.StringIO()), \
                    mock.patch.object(agyrun, 'ACTIVE_RETRY_INTERVAL', 0.01), \
                    mock.patch.object(agyrun, 'ACTIVE_GRACE', 0.3), \
                    mock.patch.object(ext, 'agy_active_conversations', side_effect=lambda: nxt()), \
                    mock.patch.object(ext, 'agy_interactive', return_value=0) as inter, \
                    mock.patch.object(ext, 'start_detached', return_value=4242):
                rc = agyrun.open_interactive('app', wait=True)
        finally:
            t.join(timeout=5)
        return rc, inter.call_count

    def test_wait_tolerates_own_turn_still_showing_active_briefly(self):
        # 后台刚跑完的那一轮，会话还会显示 active 一小会儿：等过了就打开，不当成「在别处开着」拒掉
        sid = self.SID.lower()
        rc, opened = self._wait_open_with_active([{sid}, {sid}, None, set()])
        self.assertEqual((rc, opened), (0, 1))

    def test_wait_still_refuses_when_active_past_grace(self):
        from company import agyrun
        rc, opened = self._wait_open_with_active([{self.SID.lower()}])
        self.assertEqual((rc, opened), (agyrun.OPEN_REFUSED, 0))
        self.assertIn('正在别处打开着', agyrun.read_state('app').get('open_note', ''))

    def test_wait_ctrl_c_while_waiting_for_conversation_to_settle_returns_zero(self):
        from company import agyrun
        rc, opened = self._wait_open_with_active([{self.SID.lower()}, KeyboardInterrupt()])
        self.assertEqual((rc, opened), (0, 0))
        self.assertEqual(agyrun.read_state('app').get('open_note', ''), '')

    def test_no_wait_ctrl_c_during_active_check_still_raises(self):
        from company import agyrun, ext
        with mock.patch.object(ext, 'agy_active_conversations', side_effect=KeyboardInterrupt()), \
                mock.patch.object(ext, 'agy_interactive', return_value=0) as inter:
            with self.assertRaises(KeyboardInterrupt):
                agyrun.open_interactive('app')
        self.assertEqual(inter.call_count, 0)

    def test_open_interactive_wait_keyboard_interrupt_returns_zero_cleanly(self):
        from company import agyrun, ext
        fh = self._hold_run_lock('app')
        try:
            out = io.StringIO()
            with mock.patch.object(agyrun.sys, 'stdout', out), \
                    mock.patch.object(agyrun.time, 'sleep', side_effect=KeyboardInterrupt), \
                    mock.patch.object(ext, 'agy_interactive', return_value=0) as inter:
                rc = agyrun.open_interactive('app', wait=True)
            self.assertEqual(rc, 0)
            self.assertEqual(inter.call_count, 0)
            st = agyrun.read_state('app')
            self.assertNotIn('holder', st)
            self.assertNotIn('open_note', st)
        finally:
            fh.close()

    def test_pane_run_takes_open_note_even_when_argv_has_wait_flag(self):
        from company import agyrun, ext
        fh = self._hold_run_lock('app')

        def child(pid, argv, sid=None):
            self.assertEqual(argv, ext.argv_agy_open('app', wait=True))
            agyrun.update_state('app', open_note='等完锁发现会话正在别处打开着')
            fh.close()
            return agyrun.OPEN_REFUSED, False

        out = io.StringIO()
        with mock.patch.object(pane, '_attach', side_effect=child), \
                mock.patch.object(pane.sys, 'stdin', FakeStdin([('\n', True), ('', False)])), \
                mock.patch.object(pane.sys, 'stdout', out), \
                mock.patch.object(pane.select, 'select', lambda r, w, x, t: ([r[0]], [], [])):
            pane.run('app')
        last = out.getvalue().split('\x1b[2J')[-1]
        self.assertIn('等完锁发现会话正在别处打开着', last)
        self.assertEqual(agyrun.take_open_note('app'), '')
