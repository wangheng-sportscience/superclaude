import json
import os
import subprocess
import time

from company import call, handoff, paths, posts, roster
from tests.helpers import Case

CONSOLE = 'f728e59b-68c2-50fc-8221-f1235fa5f821'
LEADER = '2b494d3a-ecb8-56a2-b310-fc6cd3f96c66'
OLD3D = 'c7185d3a-37d4-5e96-8476-47ad7ab4e7bd'
NEWSID = 'ab12cd34-0000-4000-8000-00000000abcd'
NEWROW = {"kind": "background", "state": "working", "id": "ab12cd34", "sessionId": NEWSID, "name": "新开的会话", "pid": 103}


class TestHandoff(Case):
    def setUp(self):
        super().setUp()
        self.addCleanup(setattr, call, 'RETRY_GAP', call.RETRY_GAP)
        call.RETRY_GAP = 0
        self.addCleanup(self._restore, {'CLAUDE_CODE_SESSION_ID': os.environ.get('CLAUDE_CODE_SESSION_ID')})
        os.environ['CLAUDE_CODE_SESSION_ID'] = LEADER
        self.agents()
        roster.load()
        for pid in ('app', 'app-3d', 'zongkong'):
            self.post(pid)

    def agents(self, leader='idle', new=True, row=None):
        rows = [{"kind": "interactive", "status": leader, "sessionId": LEADER, "name": "示例App", "pid": 101}]
        self.fake('agents.json', json.dumps(rows + ([NEWROW] if new and row is None else []) + ([row] if row else [])))

    def post(self, pid, skip=(), age=0):
        f = paths.post_file(pid)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(''.join('## %s\n有内容\n' % s for s in posts.SECTIONS if s not in skip), encoding='utf-8')
        if age:
            t = time.time() - age
            os.utime(str(f), (t, t))

    def bg(self):
        return [c for c in self.calls() if '--bg' in c]

    def run_named(self, spec, prefix):
        """跑一次换班，返回（退出码，话，新会话名可能的两个值）：跨分钟时名字里的时间可能是前一分钟。"""
        before = time.strftime('%m%d-%H%M')
        code, msg = handoff.run(spec)
        return code, msg, (prefix + before, prefix + time.strftime('%m%d-%H%M'))

    def test_self_handoff_records_new_sid_and_brief(self):
        code, msg, names = self.run_named(None, 'App 开发部-leader-')
        self.assertEqual(code, 0, msg)
        argv = self.bg()[-1]
        self.assertEqual(argv[:2], ['--bg', '--name'])
        self.assertIn(argv[2], names)
        self.assertEqual(argv[3:5], ['--model', 'claude-fable-5-2'])
        p = roster.by_id(roster.load(), 'app')
        self.assertEqual((p['sid'], p['session'], p['old_sids']), (NEWSID, argv[2], [LEADER]))
        report = p['expect_report']
        self.assertEqual(os.path.dirname(report), str(paths.reports_dir('app')))
        self.assertEqual(argv[5], '--remote-control=' + argv[2])   # leader 也连手机：推送能到、老板能在手机上直接回
        self.assertEqual(argv[6], (
            '这是一次换班：你接替会话「示例App」做「App 开发部 · leader」。旧会话还留着，但已经不在岗位上。\n'
            '1. 先读岗位文件 %s，再读 %s 下最近三份汇报。你是 leader：再看花名册 %s 里本部门员工的 expect_report（派出去还没交的活），'
            '和岗位文件里写的待拍板页上还没回的事；验收完、没有下一件的员工用 `superclaude archive <编号>` 收工。别的文件用到再读，不要一开始就通读。\n'
            '2. 把「我理解的现状和下一步」写进 %s：第一行只写「等验收」，下面分「现状」「下一步」「我拿不准的」三段，每段几行。'
            # 11-26 某部门 leader 换班后，上一份汇报里等老板定的 5 件从「等你的事」清单里掉了：清单只看最新一份汇报
            '上一份汇报的「## 要老板定」小节里还有没定的事时，把那几行原样抄到这份的末尾，小节名照旧（「等你的事」清单只看最新一份汇报）。\n'
            '3. 写完接着做岗位文件「下一步」里不用等老板点头的第一件，照常汇报。要他点头的事照旧等他。\n'
            '岗位文件里缺东西、又非问不可时，可以用跨会话消息问旧会话「示例App」；它的历史很长，问一次很贵，能不问就不问。'
        ) % (paths.post_file('app'), paths.reports_dir('app'), paths.roster_file(), report))
        self.assertEqual(json.loads(paths.starting_file(argv[2]).read_text(encoding='utf-8'))['pid'], 'app')
        self.assertEqual(msg, (
            '已换班：「App 开发部 · leader」现在由新会话「%s」负责（后台编号 ab12cd34，模型 claude-fable-5-2）。'
            '它先读岗位文件，把「我理解的现状和下一步」写进 %s（任务栏上这一行会显示等验收）。旧会话「示例App」留着没停，已经下岗。'
            '你这一轮说完就停下，别再派活或改文件。') % (argv[2], report))

    def test_staff_brief_has_no_leader_extra(self):
        code, msg, names = self.run_named('美术', 'App 开发部-美术-')
        self.assertEqual(code, 0, msg)
        argv = self.bg()[-1]
        self.assertIn(argv[2], names)
        self.assertEqual(argv[3:7], ['--model', 'sonnet', '--effort', 'high'])
        self.assertEqual(argv[7], '--remote-control=' + argv[2])   # 员工也连手机（12-04 老板定）
        text = argv[8]
        self.assertEqual(len(argv), 9)
        self.assertIn('你接替会话「示例App-美术」做「App 开发部 · 美术」', text)
        self.assertIn('再读 %s 下最近三份汇报。别的文件用到再读，不要一开始就通读。' % paths.reports_dir('app-3d'), text)
        self.assertNotIn('你是 leader', text)
        self.assertNotIn('superclaude archive', text)
        p = roster.by_id(roster.load(), 'app-3d')
        self.assertEqual((p['sid'], p['old_sids']), (NEWSID, [OLD3D]))
        self.assertNotIn('你这一轮说完就停下', msg)
        self.assertIn('模型 sonnet', msg)

    def assertRefused(self, code, msg, *words):
        self.assertEqual(code, 1, msg)
        for w in words:
            self.assertIn(w, msg)
        self.assertEqual(self.bg(), [])

    def test_refuses_stale_post(self):
        self.post('app', age=3 * 3600)
        before = paths.roster_file().read_bytes()
        self.assertRefused(*handoff.run(None), '先把岗位文件更新到最新（现状、下一步、踩过的坑），再换班', str(paths.post_file('app')))
        self.assertEqual(paths.roster_file().read_bytes(), before)

    def transcript(self, sid, age):
        """一份对话记录：最后一条带时间的在 age 秒前，后面还跟着不带时间的（文件修改时间是现在，不能拿它当最后动静）。"""
        d = paths.projects_dir() / '-Users-x'
        d.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime(time.time() - age))
        recs = [{'type': 'assistant', 'timestamp': stamp}, {'type': 'mode', 'mode': 'normal'}]
        (d / (sid + '.jsonl')).write_text(''.join(json.dumps(r) + '\n' for r in recs), encoding='utf-8')

    def test_old_post_is_fine_when_session_did_nothing_since(self):
        """11-30 某部门 leader：写完岗位文件就停下等老板，等了两个多小时，历史又超线不能戳——照换。"""
        os.environ['CLAUDE_CODE_SESSION_ID'] = CONSOLE
        self.post('app', age=3 * 3600)
        self.transcript(LEADER, 3 * 3600 - 20)
        code, msg = handoff.run('App 开发部/leader')
        self.assertEqual(code, 0, msg)
        self.assertEqual(roster.by_id(roster.load(), 'app')['sid'], NEWSID)

    def test_refuses_post_older_than_the_work_done_since(self):
        os.environ['CLAUDE_CODE_SESSION_ID'] = CONSOLE
        self.post('app', age=5 * 3600)
        self.transcript(LEADER, 1800)   # 写完岗位文件后又干了四个半小时
        self.assertRefused(*handoff.run('App 开发部/leader'), '先把岗位文件更新到最新')

    def test_refuses_missing_sections(self):
        self.post('app', skip=('踩过的坑',))
        self.assertRefused(*handoff.run(None), '踩过的坑', '先把岗位文件更新到最新')

    def test_refuses_busy_other(self):
        os.environ['CLAUDE_CODE_SESSION_ID'] = CONSOLE
        self.agents(leader='busy')
        self.assertRefused(*handoff.run('App 开发部/leader'), '它在忙，等它空闲再换')

    def test_allows_busy_self(self):
        self.agents(leader='busy')
        code, msg = handoff.run(None)
        self.assertEqual(code, 0, msg)
        self.assertEqual(roster.by_id(roster.load(), 'app')['sid'], NEWSID)

    def _unknown_status_leader(self, quiet_for):
        """12-12：Claude Code 自动升级把 leader 的进程换掉后，status 一直为空、state 停在 working。"""
        os.environ['CLAUDE_CODE_SESSION_ID'] = CONSOLE
        self.fake('agents.json', json.dumps([
            {"kind": "background", "state": "working", "sessionId": LEADER, "name": "示例App", "pid": 101}, NEWROW]))
        self.transcript(LEADER, quiet_for)

    def test_allows_other_with_unknown_status_and_long_silence(self):
        # 一个多小时没动静、员工的消息也送不进去，却被当成在忙换不了班
        self._unknown_status_leader(3600)
        code, msg = handoff.run('App 开发部/leader')
        self.assertEqual(code, 0, msg)
        self.assertEqual(roster.by_id(roster.load(), 'app')['sid'], NEWSID)

    def test_refuses_other_with_unknown_status_but_recent_activity(self):
        self._unknown_status_leader(60)   # 刚起来、状态还没报上来的：照旧当在忙
        self.assertRefused(*handoff.run('App 开发部/leader'), '它在忙，等它空闲再换')

    def test_handoff_refuses_when_lock_held(self):
        lock = call._take_lock('App 开发部', 'leader')
        self.addCleanup(lock.close)
        before = paths.roster_file().read_bytes()
        self.assertRefused(*handoff.run(None), '正在被另一个会话派活')
        self.assertEqual(paths.roster_file().read_bytes(), before)

    def test_sid_not_found_returns_0_with_warning(self):
        self.agents(new=False)
        code, msg = handoff.run(None)
        self.assertEqual(code, 0, msg)
        self.assertIn('新会话已起（后台编号 ab12cd34），花名册没改上，请总裁办公室核对；别再换一次', msg)
        p = roster.by_id(roster.load(), 'app')
        self.assertEqual(p['sid'], LEADER)
        self.assertNotIn('old_sids', p)

    def test_console_by_name(self):
        del os.environ['CLAUDE_CODE_SESSION_ID']     # 老板自己在终端里敲
        code, msg, names = self.run_named('总裁办公室', '总裁办公室-')
        self.assertEqual(code, 0, msg)
        self.assertIn(self.bg()[-1][2], names)
        self.assertNotIn('你是 leader', self.bg()[-1][-1])
        self.assertEqual(self.bg()[-1][-2], '--remote-control=' + self.bg()[-1][2])   # 新的总裁办公室启动就连手机，不用再敲 /rc
        p = roster.by_id(roster.load(), 'zongkong')
        self.assertEqual((p['sid'], p['old_sids']), (NEWSID, [CONSOLE]))
        self.assertNotIn('你这一轮说完就停下', msg)

    # —— 以下是简报之外补的 ——

    def test_by_id_as_cards_say(self):
        # 总裁办公室的开工卡写的是 `superclaude handoff <编号>`
        os.environ['CLAUDE_CODE_SESSION_ID'] = CONSOLE
        code, msg = handoff.run('app-3d')
        self.assertEqual(code, 0, msg)
        self.assertEqual(roster.by_id(roster.load(), 'app-3d')['sid'], NEWSID)

    def test_other_refusals(self):
        cases = [
            ('不认识的人', lambda: None, 'App 开发部/没这人', '没有「App 开发部/没这人」'),
            ('外包 Agent', lambda: None, '外包 Agent/Grok build', '外包 Agent'),
            ('认不出调用者', lambda: os.environ.__setitem__('CLAUDE_CODE_SESSION_ID', '99999999-0000-4000-8000-000000000000'), None, '部门/名字'),
            ('没有会话 ID', lambda: roster.update(lambda d: roster.by_id(d, 'app-3d').pop('sid')), '美术', '没有会话 ID'),
            ('快照过期', lambda: self.fake('agents_rc', '1'), None, '查不到会话状态'),
            ('岗位文件不在', lambda: paths.post_file('app').unlink(), None, '先把岗位文件更新到最新'),
        ]
        for name, setup, spec, word in cases:
            with self.subTest(name):
                self.setUp()
                setup()
                self.assertRefused(*handoff.run(spec), word)

    def test_cli(self):
        exe = str(paths.repo() / 'bin' / 'superclaude')
        env = dict(os.environ)
        env.pop('CLAUDE_CODE_SESSION_ID')
        r = subprocess.run([exe, '换班', '总裁办公室'], capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('已换班：「总裁办公室」', r.stdout)
        r = subprocess.run([exe, 'handoff', '甲', '乙'], capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 2)
        self.assertIn('换班', r.stdout)


    # —— 收工 ——
    BG = {"kind": "background", "state": "idle", "id": "bb11cc22", "sessionId": OLD3D, "name": "示例App-美术", "pid": 105}

    def stops(self):
        return [c for c in self.calls() if c[:1] == ['stop']]

    def test_archive_idle_bg_stops_then_archives(self):
        self.agents(row=self.BG)
        code, msg = handoff.archive_cmd('美术')
        self.assertEqual(code, 0, msg)
        self.assertEqual(self.stops(), [['stop', 'bb11cc22']])
        doc = roster.load()
        self.assertIsNone(roster.by_id(doc, 'app-3d'))
        self.assertEqual([x['id'] for x in doc['archived']], ['app-3d'])
        self.assertEqual(msg, '已收工：「App 开发部 · 美术」不再显示在任务栏。岗位文件 %s 和汇报 %s/ 都留着；后台会话已停（没删）。'
                              '以后 superclaude call 同一个名字，会接着用这个编号和岗位文件，开新会话。' % (paths.post_file('app-3d'), paths.reports_dir('app-3d')))

    def test_archive_refuses_busy(self):
        self.agents(row=dict(self.BG, state='working'))
        before = paths.roster_file().read_bytes()
        code, msg = handoff.archive_cmd('美术')
        self.assertEqual(code, 1)
        self.assertIn('它在忙，等它停下再收工', msg)
        self.assertEqual(self.stops(), [])
        self.assertEqual(paths.roster_file().read_bytes(), before)

    def test_archive_refuses_foreground_alive(self):
        self.agents(row=dict(self.BG, kind='interactive', status='idle'))
        before = paths.roster_file().read_bytes()
        code, msg = handoff.archive_cmd('美术')
        self.assertEqual(code, 1)
        self.assertIn('它开在别的窗口里，先在那个窗口退出再收工', msg)
        self.assertEqual(self.stops(), [])
        self.assertEqual(paths.roster_file().read_bytes(), before)

    def test_archive_refuses_leader(self):
        for spec in ('App 开发部/leader', 'app', 'zongkong'):
            code, msg = handoff.archive_cmd(spec)
            self.assertEqual(code, 1)
            self.assertIn('leader 和总裁办公室不能收工，要换人用 superclaude handoff', msg)
        self.assertEqual(self.stops(), [])

    def test_archive_refuses_helper_and_unknown(self):
        self.assertEqual(handoff.archive_cmd('Grok build')[0], 1)
        self.assertEqual(handoff.archive_cmd('没有这人')[0], 1)

    def test_archive_stop_fails_still_archives(self):
        self.agents(row=self.BG)
        self.fake('stop_rc', '1')
        code, msg = handoff.archive_cmd('美术')
        self.assertEqual(code, 0, msg)
        self.assertIn('后台会话没停掉', msg)
        self.assertIsNone(roster.by_id(roster.load(), 'app-3d'))

    def test_archive_off_session_no_stop(self):
        self.agents()
        code, msg = handoff.archive_cmd('美术')
        self.assertEqual(code, 0, msg)
        self.assertEqual(self.stops(), [])
        self.assertIsNone(roster.by_id(roster.load(), 'app-3d'))

    def test_call_same_name_after_archive_reuses_id(self):
        self.agents(row=self.BG)
        self.assertEqual(handoff.archive_cmd('美术')[0], 0)
        post = paths.post_file('app-3d')
        text = post.read_text(encoding='utf-8')
        self.agents(row=NEWROW)
        code, msg = call._call('App 开发部/美术', '接着干')
        self.assertEqual(code, 0, msg)
        doc = roster.load()
        p = roster.by_id(doc, 'app-3d')
        self.assertEqual((p['name'], doc['archived']), ('美术', []))
        self.assertTrue(self.bg())
        self.assertEqual(post.read_text(encoding='utf-8'), text)

    def test_call_restored_then_bg_fails_goes_back_to_archived(self):
        self.agents(row=self.BG)
        self.assertEqual(handoff.archive_cmd('美术')[0], 0)
        before = roster.load()['archived'][0]
        self.fake('bg_out', 'boom')
        code, msg = call._call('App 开发部/美术', '接着干')
        self.assertEqual(code, 1, msg)
        doc = roster.load()
        self.assertIsNone(roster.by_id(doc, 'app-3d'))
        (a,) = doc['archived']
        self.assertEqual((a['id'], a['old_sids'], a['model'], a['effort']), ('app-3d', before['old_sids'], before['model'], before['effort']))

    def test_4_7_handoff_purges_residual_and_clears_handover_only_after_success(self):
        from unittest import mock
        from company import agyrun, mail
        self.fake_home()
        self.fake('agy_conv_list', 'Saved conversations: 0\n')

        # 1. Claude 分支（Agy -> Claude）：bg_new 失败时不提前删残信、不清交接状态；成功后再清
        roster.update(lambda d: roster.by_id(d, 'app-3d').update(
            engine='Agy', sid='5b140000-1111-4222-8333-000000000471'))
        mail.enqueue('app-3d', '上一轮断轮提醒', sender='系统', kind='crash_notice', now=100.0)
        agyrun.update_state('app-3d', handover_stage='wait_turn', handover_id='hid-471', handover_at=100.0)
        self.fake('bg_out', 'boom')
        code_fail, _ = handoff.run('美术', force=True)
        self.assertEqual(code_fail, 1)
        self.assertEqual([m['kind'] for _, m in mail.pending_mails('app-3d')], ['crash_notice'])
        self.assertEqual(agyrun.read_state('app-3d').get('handover_stage'), 'wait_turn')

        self.unfake('bg_out')
        self.agents(row=NEWROW)
        code_ok, _ = handoff.run('美术', force=True)
        self.assertEqual(code_ok, 0)
        self.assertEqual(mail.pending_mails('app-3d'), [])
        self.assertEqual(agyrun.read_state('app-3d').get('handover_stage', ''), '')

        # 2. Agy 分支：roster.update 失败时不提前删原有残信、不篡改交接状态；成功后再清旧残信并保留新交接信
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app-3d').update(engine='Agy', sid='5b140000-1111-4222-8333-000000000472'),
        ))
        mail.enqueue('app-3d', '保留的断轮提醒', sender='系统', kind='crash_notice', now=200.0)
        agyrun.update_state('app-3d', handover_stage='reconciling', handover_id='hid-472', handover_at=200.0)
        with mock.patch.object(roster, 'update', side_effect=roster.RosterError('花名册：写盘失败')):
            code_af, _ = handoff.run('美术', force=True)
        self.assertEqual(code_af, 1)
        self.assertEqual([m['kind'] for _, m in mail.pending_mails('app-3d')], ['crash_notice'])
        self.assertEqual(agyrun.read_state('app-3d').get('handover_stage'), 'reconciling')

        code_aok, _ = handoff.run('美术', force=True)
        self.assertEqual(code_aok, 0)
        self.assertEqual([m['kind'] for _, m in mail.pending_mails('app-3d')], ['handover'])

    def test_4_8_handoff_bg_new_uncertain_error_warns_may_have_started(self):
        self.fake_home()
        self.fake('bg_out', 'unexpected cli output without job id')
        code, msg = handoff.run('美术')
        self.assertEqual(code, 1)
        self.assertNotIn('没有换班', msg)
        self.assertIn('可能已起，先核对 claude agents 里有没有', msg)
        self.assertIn('App 开发部-美术-', msg)
        self.assertIn('再决定是否重试', msg)

    def test_a2_2_claude_to_claude_handoff_purges_residual_and_clears_handover_state(self):
        from company import agyrun, mail
        self.fake_home()
        # Claude 人员身上留着上次切回或中断的残信与交接状态
        mail.enqueue('app-3d', '残留交接信', sender='系统交接', kind='handover', now=100.0)
        mail.enqueue('app-3d', '残留断轮信', sender='系统', kind='crash_notice', now=101.0)
        mail.enqueue('app-3d', '真实待办任务', sender='老板', now=102.0)
        agyrun.update_state('app-3d', handover_stage='wait_turn', handover_id='hid-c2c', handover_at=100.0)
        (paths.agy_state_dir('app-3d') / 'reconcile-done.json').write_text('{"ok": true}', encoding='utf-8')

        # 新会话起失败时不提前清理
        self.fake('bg_out', 'boom')
        code_fail, _ = handoff.run('美术', force=True)
        self.assertEqual(code_fail, 1)
        self.assertEqual(len(mail.pending_mails('app-3d')), 3)
        self.assertEqual(agyrun.read_state('app-3d').get('handover_stage'), 'wait_turn')

        # Claude -> Claude 换班确认新会话起来之后，残信和交接状态均被清掉，真活保留
        self.unfake('bg_out')
        self.agents(row=NEWROW)
        code_ok, msg_ok = handoff.run('美术', force=True)
        self.assertEqual(code_ok, 0, msg_ok)
        self.assertEqual([m['text'] for _, m in mail.pending_mails('app-3d')], ['真实待办任务'])
        self.assertEqual(agyrun.read_state('app-3d').get('handover_stage', ''), '')
        self.assertFalse(agyrun.reconcile_done_file('app-3d').exists())

    def test_a2_7_handoff_oserrors_logged_to_mail_failed_log(self):
        from unittest import mock
        from company import agyrun, mail
        self.fake_home()
        self.fake('agy_conv_list', 'Saved conversations: 0\n')

        # 1. Claude 分支换班：purge_residual 与 clear_handover_state 抛 OSError 均记入 mail-failed.log
        self.agents(row=NEWROW)
        with mock.patch.object(mail, 'purge_residual', side_effect=OSError('清残信失败C')), \
                mock.patch.object(agyrun, 'clear_handover_state', side_effect=OSError('清交接状态失败C')):
            rc_c, msg_c = handoff.run('美术', force=True)
        self.assertEqual(rc_c, 0, msg_c)
        log_c = mail._failed_log().read_text(encoding='utf-8') if mail._failed_log().exists() else ''
        self.assertIn('清残信失败C', log_c)
        self.assertIn('清交接状态失败C', log_c)

        # 2. Agy 分支换班：purge_residual 与 prepare_handover_files 抛 OSError 均记入 mail-failed.log
        self.agents(new=False)
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'))
        with mock.patch.object(mail, 'purge_residual', side_effect=OSError('清残信失败A')), \
                mock.patch.object(agyrun, 'prepare_handover_files', side_effect=OSError('准备交接清单失败A')):
            rc_a, msg_a = handoff.run('美术', force=True)
        self.assertEqual(rc_a, 0, msg_a)
        log_a = mail._failed_log().read_text(encoding='utf-8') if mail._failed_log().exists() else ''
        self.assertIn('清残信失败A', log_a)
        self.assertIn('准备交接清单失败A', log_a)



