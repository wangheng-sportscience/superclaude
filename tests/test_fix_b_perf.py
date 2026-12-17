"""任务单 B 性能回归测试：热路径去重与按需/增量读取。"""
import builtins
import json
import os
from pathlib import Path
from unittest import mock

from company import agy, agyrun, assist, call, decide, disk, ext, mail, moved, pane, paths, posts, resume, roster, tui
from tests.helpers import Case


class TestFixBPerf(Case):
    def test_1_perf1_align_unlocked_queries_claude_agents_only_once(self):
        app_sid = roster.by_id(roster.load(), 'app')['sid']
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'))

        # 1. 旧 Claude 会话正忙返回 skip：一次对齐只跑 1 次 ext.agents(True)（不重复跑第 2 次）
        self.fake('agents.json', json.dumps([
            {'kind': 'background', 'id': 'jobapp01', 'sessionId': app_sid, 'status': 'busy', 'pid': 501},
        ]))
        with mock.patch.object(ext, 'agents', wraps=ext.agents) as spy_agents:
            res, why = agyrun.align_person('app', now=100.0)
        self.assertEqual((res, why), ('skip', '正在忙'))
        self.assertEqual(spy_agents.call_count, 1)

        # 2. 查失败（ExtError）也只跑 1 次，且报错文案保持不变
        with mock.patch.object(ext, 'agents', side_effect=ext.ExtError('claude agents 超时')) as spy_err:
            res_e, why_e = agyrun.align_person('app', now=110.0)
        self.assertEqual((res_e, why_e), ('skip', '查不到 Claude 会话状态：claude agents 超时'))
        self.assertEqual(spy_err.call_count, 1)

        # 3. 空闲后台会话无人接着、停旧会话并切到 Agy：同样只跑 1 次 ext.agents(True)
        self.fake('agents.json', json.dumps([
            {'kind': 'background', 'id': 'jobapp01', 'sessionId': app_sid, 'status': 'idle', 'state': 'done', 'pid': 501},
        ]))
        with mock.patch.object(ext, 'agents', wraps=ext.agents) as spy_ok, \
                mock.patch.object(ext, 'attached', return_value=False), \
                mock.patch.object(ext, 'stop') as spy_stop:
            res_ok, _ = agyrun.align_person('app', now=120.0)
        self.assertEqual(res_ok, 'aligned')
        self.assertEqual(spy_ok.call_count, 1)
        spy_stop.assert_called_once_with('jobapp01')

    def test_1_perf2_moved_find_caches_missing_transcript_short_ttl(self):
        doc = roster.load()
        snap = {'all': [], 'by_sid': {}}
        pdir = paths.projects_dir() / '-Users-x'
        pdir.mkdir(parents=True, exist_ok=True)
        now = [100.0]
        with mock.patch('time.monotonic', side_effect=lambda: now[0]), \
                mock.patch.object(moved, '_find_transcript', wraps=moved._find_transcript) as spy_find:
            self.assertEqual(moved.find(doc, snap), [])
            first_scans = spy_find.call_count
            self.assertGreater(first_scans, 0)
            for dt in (1.0, 2.0, 3.0, 4.0):
                now[0] = 100.0 + dt
                self.assertEqual(moved.find(doc, snap), [])
            self.assertEqual(spy_find.call_count, first_scans)

            # 超过短缓存 TTL 后出现的新对话记录能正常认领
            old_sid = roster.by_id(doc, 'app-3d')['sid']
            new_sid = 'c0000000-0000-4000-8000-000000000022'
            (pdir / (old_sid + '.jsonl')).write_text(json.dumps({
                'type': 'continued-in', 'sessionId': old_sid, 'continuedInSessionId': new_sid,
            }) + '\n', encoding='utf-8')
            now[0] = 110.0
            snap_new = {'all': [{'sid': new_sid}], 'by_sid': {new_sid: {'alive': True}}}
            self.assertEqual(moved.find(doc, snap_new), [('app-3d', old_sid, new_sid)])

    def test_1_perf3_agy_default_model_caches_by_mtime_and_size(self):
        settings = paths.agy_settings_file()
        settings.write_text(json.dumps({'model': 'Gemini 4 Neon (XHigh)'}), encoding='utf-8')
        orig_read_text = Path.read_text
        reads = []

        def spy_read(self_path, *a, **kw):
            if self_path == settings:
                reads.append(self_path)
            return orig_read_text(self_path, *a, **kw)

        with mock.patch.object(Path, 'read_text', spy_read):
            for _ in range(10):
                self.assertEqual(agy.default_model(), 'gemini-4-neon-xhigh')
            self.assertEqual(len(reads), 1)

            # 文件内容变化（mtime/size 改变）立刻重读生效
            settings.write_text(json.dumps({'model': 'Gemini 4 Carbon (High)'}), encoding='utf-8')
            self.assertEqual(agy.default_model(), 'gemini-4-carbon-high')
            self.assertEqual(len(reads), 2)

    def test_2_7_patrol_console_checks_30min_stamp_before_disk_reading(self):
        t0 = 1700500000.0
        roster.update(lambda d: (
            d.update(engine='Agy'),
            roster.by_id(d, 'zongkong').update(engine='Agy', sid='5b140000-1111-4222-8333-000000000207'),
        ))
        self.fake('agy_conv_list', 'Saved conversations: 0\n')
        stamp = paths.cache_dir() / 'agy-patrol-at'
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.touch(exist_ok=True)
        os.utime(str(stamp), (t0, t0))
        disk._atomic_write_disk(12 * disk.GB, 8 * disk.GB, t0)

        # 30 分钟巡查戳未到期且已有不过期 disk.json 时：每 10 秒一拍绝不调 disk.reading / disk.measure 碰硬盘
        with mock.patch.object(disk, 'reading', wraps=disk.reading) as spy_reading, \
                mock.patch.object(disk, 'measure', return_value=None) as spy_measure, \
                mock.patch.object(ext, 'start_detached', return_value=4242):
            mail.deliver_tick(now=t0 + 10)
            mail.deliver_tick(now=t0 + 20)
            self.assertEqual(spy_reading.call_count, 0)
            self.assertEqual(spy_measure.call_count, 0)

            # 满 30 分钟后正常调 disk.reading(max_age=300) 并投出巡查信
            mail.deliver_tick(now=t0 + mail.PATROL_INTERVAL + 1)
            self.assertEqual(spy_reading.call_count, 1)
        self.assertEqual(len(mail.pending_mails('zongkong')), 1)

    def test_2_8_mail_maybe_start_checks_10s_stamp_before_has_mail_work(self):
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'))
        with mock.patch.object(ext, 'start_detached', return_value=4242):
            self.assertTrue(mail.maybe_start(now=1000.0))

        with mock.patch.object(mail, 'has_mail_work', wraps=mail.has_mail_work) as spy_work, \
                mock.patch.object(roster, 'load', wraps=roster.load) as spy_load, \
                mock.patch.object(ext, 'start_detached', return_value=4242):
            for dt in (1.0, 3.0, 7.0, 9.9):
                self.assertFalse(mail.maybe_start(now=1000.0 + dt))
            self.assertEqual(spy_work.call_count, 0)
            self.assertEqual(spy_load.call_count, 0)

            self.assertTrue(mail.maybe_start(now=1010.0))
            self.assertEqual(spy_work.call_count, 1)

    def test_2_9_active_decision_refs_skips_historical_done_scan_and_never_redelivers(self):
        sid1 = '5b140000-1111-4222-8333-000000000209'
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid=sid1),
        ))

        def put_item(item_id, choice, ts, delivered):
            ip = decide._item_path(item_id)
            ip.parent.mkdir(parents=True, exist_ok=True)
            decide._write(ip, {
                'id': item_id, 'pid': 'app', 'who': 'leader', 'title': '事项 ' + item_id, 'state': 'answered',
                'options': [{'key': 'A', 'label': '方案A'}, {'key': 'B', 'label': '方案B'}],
                'answer': {'choice': choice, 'note': '', 'ts': ts},
                'delivered': delivered, 'pushed': True, 'tries': 0,
            })
            return ip

        put_item('app-1', 'A', 100.0, delivered=True)
        ip2 = put_item('app-2', 'B', 100.0, delivered=False)
        put_item('app-3', 'A', 200.0, delivered=False)

        # 制造 30 封已归入 done/ 的历史信（含 app-1 与尚未落盘 delivered=True 的 app-2）
        for i in range(28):
            m = mail.enqueue('app', '历史工作信 %d' % i, sender='老板', now=10.0 + i)
            mail.move_mail(m, 'done')
        m1 = mail.enqueue('app', '历史回话 1', sender='拍板页', kind='decide',
                          ref=['app-1'], ref_ts={'app-1': 100.0}, now=90.0)
        mail.move_mail(m1, 'done')
        m2 = mail.enqueue('app', '历史回话 2', sender='拍板页', kind='decide',
                          ref=['app-2'], ref_ts={'app-2': 100.0}, now=95.0)
        mail.move_mail(m2, 'done')
        mail._active_decision_refs('app', now=100.0)   # 读时自愈索引已完成首次历史建表

        done_dir = paths.mail_dir('app') / 'done'
        orig_read_text = Path.read_text
        done_reads = []

        def spy_done_read(self_path, *a, **kw):
            if self_path.parent == done_dir:
                done_reads.append(self_path.name)
            return orig_read_text(self_path, *a, **kw)

        with mock.patch.object(Path, 'read_text', spy_done_read):
            mail._queue_decision_replies(roster.load(), 250.0)   # app-3 还在静默期
            mail._queue_decision_replies(roster.load(), 400.0)   # app-3 过静默期入箱
            mail._queue_decision_replies(roster.load(), 410.0)   # 已在信箱不重复入箱
        self.assertEqual(done_reads, [])
        pending = mail.pending_mails('app')
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0][1]['ref'], ['app-3'])

        # 送达 app-3 后（再把 ip2 仍保持 delivered=False），后续节拍既不扫 done/，也绝不把已送达回话再送第二次
        self.fake('agy_stream', json.dumps({'event': 'result', 'result': {
            'conversation_id': sid1, 'status': 'SUCCESS', 'response': '已落实', 'denied_actions': []}}) + '\n')
        with mock.patch.object(decide, '_push'):
            self.assertEqual(agyrun.run_loop('app', now=420.0), 0)
        self.assertTrue(decide._read(decide._item_path('app-3'))['delivered'])
        self.assertFalse(decide._read(ip2)['delivered'])

        done_reads.clear()
        with mock.patch.object(Path, 'read_text', spy_done_read):
            mail._queue_decision_replies(roster.load(), 600.0)   # 只增量读刚送进 done/ 的 app-3 那 1 封，不重扫 30 封历史
            self.assertEqual(len(done_reads), 1)
            done_reads.clear()
            mail._queue_decision_replies(roster.load(), 610.0)
        self.assertEqual(done_reads, [])
        self.assertEqual(mail.pending_mails('app'), [])

    def test_2_10_decide_sync_and_deliver_reuse_items_in_single_pass(self):
        roster.load()
        paths.paiban_key_file().write_text('secret-key', encoding='utf-8')
        ts = 1700600000.0
        for idx, pid in ((1, 'app'), (2, 'app'), (1, 'zongkong')):
            p = roster.by_id(roster.load(), pid)
            item = decide._new_item(p, decide._validate({'title': '事项 %s-%d' % (pid, idx)}), idx, '2026-12-16T10:00:00+08:00')
            ip = decide._item_path(item['id'])
            ip.parent.mkdir(parents=True, exist_ok=True)
            decide._write(ip, item)

        remote_items = [
            {'id': 'app-1', 'answer': {'choice': 'A', 'note': '好', 'ts': ts}},
            {'id': 'app-2', 'answer': {'choice': 'B', 'note': '', 'ts': ts}},
            {'id': 'zongkong-1', 'answer': {'choice': 'A', 'note': '', 'ts': ts}},
        ]

        def fake_http(method, path, body=None, headers=None):
            if method == 'GET' and path == '/api/items':
                return 200, json.dumps({'items': remote_items}).encode('utf-8')
            return 200, b'{"ok":true}'

        with mock.patch.object(decide, '_http', side_effect=fake_http), \
                mock.patch.object(call, 'restart_idle', return_value=('woke', '重连了')), \
                mock.patch.object(resume, 'limit_event', return_value=None), \
                mock.patch.object(call, 'history_tokens', return_value=0), \
                mock.patch.object(decide, '_read', wraps=decide._read) as spy_read:
            out = decide.deliver(now=ts + decide.QUIET + 10)
            self.assertEqual(len(out), 2)
            self.assertEqual(spy_read.call_count, 3)

            spy_read.reset_mock()
            decide.sync()
            self.assertEqual(spy_read.call_count, 3)

    def test_2_11_deliver_tick_skips_align_person_when_already_on_target_engine(self):
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid='5b140000-1111-4222-8333-000000000211'),
        ))
        self.fake('agy_conv_list', 'Saved conversations: 0\n')
        mail.enqueue('app', '给已在 Agy 上的 leader', sender='老板', now=100.0)

        with mock.patch.object(agyrun, 'align_person', wraps=agyrun.align_person) as spy_align, \
                mock.patch.object(ext, 'start_detached', return_value=4242):
            acts = mail.deliver_tick(now=110.0)
            self.assertIn(('agy-run', 'app'), acts)
            self.assertEqual(spy_align.call_count, 0)

            # 尚未对齐到 Agy 的员工仍有到期信时，照常调 align_person
            mail.enqueue('app-ios', '给还在 Claude 上的员工', sender='leader', now=115.0)
            mail.deliver_tick(now=120.0)
            self.assertEqual([c.args[0] for c in spy_align.call_args_list], ['app-ios'])

    def test_2_12_taskbar_refresh_does_not_read_full_report_body(self):
        roster.load()
        self.fake('agents.json', '[]')
        paths.usage_file().write_text('{}', encoding='utf-8')
        big_body = '详细输出行 0123456789abcdef\n' * 4000
        for pid, st_word in (('app', '等验收'), ('app-ios', '做完了')):
            rd = paths.reports_dir(pid)
            rd.mkdir(parents=True, exist_ok=True)
            (rd / '20261216-120000.md').write_text('%s\n\n## 要老板定\n- 选哪个｜A / B\n\n%s' % (st_word, big_body), encoding='utf-8')

        reports_root = paths.reports_dir('_').parent
        orig_read_text = Path.read_text
        full_reads = []

        def spy_read_text(self_path, *a, **kw):
            if reports_root in self_path.parents:
                full_reads.append(self_path)
            return orig_read_text(self_path, *a, **kw)

        st = tui.State('app')
        with mock.patch.object(Path, 'read_text', spy_read_text):
            tui.refresh(st)
            tui.refresh(st)
        self.assertEqual(full_reads, [])
        by_pid = {r.get('pid'): r for r in st.rows if r['kind'] == 'person'}
        self.assertIn('等验收', by_pid['app']['right'])
        self.assertIn('做完了', by_pid['app-ios']['right'])

        # pane 真要用正文的地方（个人说明屏、等你的事清单里在等的 leader）仍能读出完整正文，其余员工不读正文
        with mock.patch.object(Path, 'read_text', spy_read_text):
            inbox = pane.inbox_lines()
            _, lines, _, _, _ = pane._screen('app')
        self.assertTrue(any('选哪个' in ln for ln in inbox))
        self.assertTrue(any('选哪个' in ln for ln in lines))
        self.assertTrue(all('app-ios' not in str(p) for p in full_reads))

    def test_4_14_assist_recent_reads_only_tail_bytes_of_large_log(self):
        import io
        log_f = paths.assist_log()
        log_f.parent.mkdir(parents=True, exist_ok=True)
        filler = 'x' * 300
        chunks = [json.dumps({'engine': 'Grok', 'task': '旧任务-%d' % i, 'pad': filler}, ensure_ascii=False) + '\n'
                  for i in range(1500)]
        for idx in range(6):
            chunks.append(json.dumps({'engine': 'Agy', 'task': '新任务-%d' % idx, 'pad': filler}, ensure_ascii=False) + '\n')
        log_f.write_text(''.join(chunks), encoding='utf-8')
        self.assertGreater(log_f.stat().st_size, 450 * 1024)

        orig_io_open = io.open
        bytes_read = [0]

        class CountingReader:
            def __init__(self, raw_f):
                self._f = raw_f

            def read(self, n=-1):
                data = self._f.read(n)
                bytes_read[0] += len(data.encode('utf-8') if isinstance(data, str) else data)
                return data

            def readline(self, *a):
                data = self._f.readline(*a)
                bytes_read[0] += len(data.encode('utf-8') if isinstance(data, str) else data)
                return data

            def __iter__(self):
                for line in self._f:
                    bytes_read[0] += len(line.encode('utf-8') if isinstance(line, str) else line)
                    yield line

            def __getattr__(self, name):
                return getattr(self._f, name)

            def __enter__(self):
                self._f.__enter__()
                return self

            def __exit__(self, *a):
                return self._f.__exit__(*a)

        def spy_open(file, *a, **kw):
            f = orig_io_open(file, *a, **kw)
            if str(file) == str(log_f):
                return CountingReader(f)
            return f

        with mock.patch.object(io, 'open', side_effect=spy_open), \
                mock.patch.object(builtins, 'open', side_effect=spy_open):
            got = assist.recent('Agy', limit=5)
        self.assertEqual([r['task'] for r in got], ['新任务-5', '新任务-4', '新任务-3', '新任务-2', '新任务-1'])
        self.assertLessEqual(bytes_read[0], 256 * 1024)

    def test_a2_5_taskbar_refresh_caches_missing_transcript_glob_in_status(self):
        from company import status
        pdir = paths.projects_dir() / '-Users-x'
        pdir.mkdir(parents=True, exist_ok=True)
        self.fake('agents.json', '[]')
        st = tui.State(me='zongkong')
        now = [200.0]
        with mock.patch('time.monotonic', side_effect=lambda: now[0]), \
                mock.patch.object(moved, '_find_transcript', wraps=moved._find_transcript) as spy_moved, \
                mock.patch.object(status, '_transcript', wraps=status._transcript) as spy_status:
            tui.refresh(st)
            first_moved = spy_moved.call_count
            first_status = spy_status.call_count
            # 同一轮内每个无记录的 sid 在 status._file_cached（limit_cached + ctx_cached）最多扫 1 次
            claude_people = [p for p in roster.people(roster.load()) if p.get('role') != 'helper' and p.get('sid')]
            self.assertLessEqual(first_status, len(claude_people))

            # 5 秒短缓存窗口内连续每秒刷新：moved 和 status 均不再重复 glob
            for dt in (1.0, 2.0, 3.0, 4.0):
                now[0] = 200.0 + dt
                tui.refresh(st)
            self.assertEqual(spy_moved.call_count, first_moved)
            self.assertEqual(spy_status.call_count, first_status)

            # 超过 TTL 后写入长历史记录，下一次刷新立即识别「该换班」
            ios_sid = roster.by_id(roster.load(), 'app-ios')['sid']
            (pdir / (ios_sid + '.jsonl')).write_text(json.dumps({
                'type': 'assistant',
                'message': {'usage': {'input_tokens': 250000, 'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0}},
            }) + '\n', encoding='utf-8')
            now[0] = 210.0
            tui.refresh(st)
            ios_row = next(r for r in st.rows if r.get('pid') == 'app-ios')
            self.assertIn('该换班', ios_row['right'])

    def test_b2_1_urgent_disk_alert_sent_in_one_tick_when_taskbar_closed_and_throttles_failures(self):
        t0 = 1700700000.0
        roster.update(lambda d: (
            d.update(engine='Agy'),
            roster.by_id(d, 'zongkong').update(engine='Agy', sid='5b140000-1111-4222-8333-00000000b201'),
        ))
        self.fake('agy_conv_list', 'Saved conversations: 0\n')
        stamp = paths.cache_dir() / 'agy-patrol-at'
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.touch(exist_ok=True)
        os.utime(str(stamp), (t0, t0))

        # 1. 任务栏关着、巡查戳未到、disk.json 已过期（>600s 且旧值 12 GB），真实硬盘跌至 3.8 GB：一拍内现量并发出告急信
        disk._atomic_write_disk(12 * disk.GB, 8 * disk.GB, t0 - 700)
        with mock.patch.object(disk, 'measure', return_value=(int(3.8 * disk.GB), int(1.5 * disk.GB))) as spy_m1, \
                mock.patch.object(ext, 'start_detached', return_value=4242):
            mail.deliver_tick(now=t0 + 10)
        self.assertEqual(spy_m1.call_count, 1)
        urgent_pending = mail.pending_mails('zongkong')
        self.assertEqual(len(urgent_pending), 1)
        self.assertEqual(urgent_pending[0][1]['text'].splitlines()[0], '【定时巡查 · 硬盘告急】')
        self.assertIn('3.8 GB', urgent_pending[0][1]['text'])
        mail.move_mail(urgent_pending[0][0], 'done')

        # 2. 缓存缺失且量盘失败：首拍尝试 1 次后复用 60 秒失败退避节流，不会每 10 秒重试
        disk.disk_file().unlink(missing_ok=True)
        (paths.cache_dir() / 'agy-patrol-urgent.json').unlink(missing_ok=True)
        os.utime(str(stamp), (t0 + 100, t0 + 100))
        with mock.patch.object(disk, 'measure', return_value=None) as spy_fail, \
                mock.patch.object(ext, 'start_detached', return_value=4242):
            mail.deliver_tick(now=t0 + 110)
            self.assertEqual(spy_fail.call_count, 1)
            for dt in (120, 130, 150, 169):
                mail.deliver_tick(now=t0 + dt)
            self.assertEqual(spy_fail.call_count, 1)
            mail.deliver_tick(now=t0 + 171)
            self.assertEqual(spy_fail.call_count, 2)
        self.assertEqual(mail.pending_mails('zongkong'), [])

        # 3. 总裁办信箱已有到期信（不符合「没有到期信」跳过前提）且缓存超 300s：仍走 disk.reading(max_age=300) 把告急信插到最前
        (paths.cache_dir() / 'disk-refresh-at').unlink(missing_ok=True)
        disk._atomic_write_disk(12 * disk.GB, 8 * disk.GB, t0 - 150)
        os.utime(str(stamp), (t0 + 200, t0 + 200))
        mail.enqueue('zongkong', '普通到期工作信', sender='老板', now=t0 + 205)
        with mock.patch.object(disk, 'measure', return_value=(int(4.1 * disk.GB), int(1.2 * disk.GB))) as spy_m3, \
                mock.patch.object(ext, 'start_detached', return_value=4242):
            mail.deliver_tick(now=t0 + 210)
        self.assertEqual(spy_m3.call_count, 1)
        queued = [m for _, m in mail.pending_mails('zongkong')]
        self.assertEqual(len(queued), 2)
        self.assertEqual(queued[0]['text'].splitlines()[0], '【定时巡查 · 硬盘告急】')
        self.assertEqual(queued[1]['text'], '普通到期工作信')

    def test_b2_2_and_3_self_healing_done_refs_index_drops_deleted_files_and_logs_throttled_errors(self):
        # 1. 删掉写盘侧 hook：move_mail(..., 'done') 不建索引文件
        w = mail.enqueue('app', '普通工作信', sender='老板', now=10.0)
        mail.move_mail(w, 'done')
        m1 = mail.enqueue('app', '回话 1', sender='拍板页', kind='decide',
                          ref=['app-1'], ref_ts={'app-1': 100.0}, now=20.0)
        d1 = mail.move_mail(m1, 'done')
        self.assertFalse(mail._done_refs_file('app').exists())

        # 2. 读时建自愈索引；新增 done/ 文件只增量读新增那封；删掉 done/ 文件后引用立即自愈丢弃
        self.assertEqual(mail._active_decision_refs('app', now=200.0), {'app-1': 100.0})
        self.assertTrue(mail._done_refs_file('app').exists())

        done_dir = paths.mail_dir('app') / 'done'
        m2 = mail.enqueue('app', '回话 2', sender='拍板页', kind='decide',
                          ref=['app-2'], ref_ts={'app-2': 150.0}, now=30.0)
        d2 = mail.move_mail(m2, 'done')

        orig_read_text = Path.read_text
        done_reads = []

        def spy_done_read(self_path, *a, **kw):
            if self_path.parent == done_dir:
                done_reads.append(self_path.name)
            return orig_read_text(self_path, *a, **kw)

        with mock.patch.object(Path, 'read_text', spy_done_read):
            refs_after_add = mail._active_decision_refs('app', now=210.0)
            self.assertEqual(done_reads, [d2.name])
            done_reads.clear()
            self.assertEqual(mail._active_decision_refs('app', now=215.0), {'app-1': 100.0, 'app-2': 150.0})
            self.assertEqual(done_reads, [])

        d1.unlink()
        with mock.patch.object(Path, 'read_text', spy_done_read):
            refs_after_del = mail._active_decision_refs('app', now=220.0)
        self.assertEqual(refs_after_del, {'app-2': 150.0})
        self.assertEqual(done_reads, [])
        self.assertEqual((refs_after_add, refs_after_del), ({'app-1': 100.0, 'app-2': 150.0}, {'app-2': 150.0}))

        # 3. 索引损坏或写盘失败：不吞异常，通过 _append_failed_log 记限频日志，且去重结果仍正确
        mail._done_refs_file('app').write_text('{坏索引', encoding='utf-8')
        self.assertEqual(mail._active_decision_refs('app', now=300.0), {'app-2': 150.0})
        log1 = mail._failed_log().read_text(encoding='utf-8')
        self.assertEqual(log1.count('拍板去重索引'), 1)

        m3 = mail.enqueue('app', '回话 3', sender='拍板页', kind='decide',
                          ref=['app-3'], ref_ts={'app-3': 180.0}, now=40.0)
        mail.move_mail(m3, 'done')
        with mock.patch.object(mail, '_atomic_json', side_effect=OSError('磁盘已满写索引失败')):
            for ts in (400.0, 410.0, 425.0):
                self.assertEqual(mail._active_decision_refs('app', now=ts), {'app-2': 150.0, 'app-3': 180.0})
            log2 = mail._failed_log().read_text(encoding='utf-8')
            self.assertEqual(log2.count('磁盘已满写索引失败'), 1)
            self.assertEqual(mail._active_decision_refs('app', now=470.0), {'app-2': 150.0, 'app-3': 180.0})
            log3 = mail._failed_log().read_text(encoding='utf-8')
            self.assertEqual(log3.count('磁盘已满写索引失败'), 2)

    def test_b2_8_assist_recent_256kb_tail_keeps_infrequent_engine_history(self):
        log_f = paths.assist_log()
        log_f.parent.mkdir(parents=True, exist_ok=True)
        filler = 'y' * 350
        rows = [json.dumps({'engine': 'DeepSeek', 'task': '审查-%d' % i, 'pad': filler}, ensure_ascii=False) + '\n'
                for i in range(5)]
        # 追加超过 120 KB 的其它外包日志（超旧 64 KB 上限，仍在 256 KB 尾读范围内）
        rows += [json.dumps({'engine': 'Grok', 'task': '外包-%d' % i, 'pad': filler}, ensure_ascii=False) + '\n'
                 for i in range(320)]
        log_f.write_text(''.join(rows), encoding='utf-8')
        self.assertGreater(log_f.stat().st_size, 120 * 1024)
        self.assertEqual([r['task'] for r in assist.recent('DeepSeek', limit=5)],
                         ['审查-4', '审查-3', '审查-2', '审查-1', '审查-0'])

    def test_b2_9_takeover_plan_parses_status_rows_once_outside_loop(self):
        from company import status, takeover
        self.fake_home()
        self.fake('agents.json', '[]')
        hb = paths.cache_dir() / 'tui-heartbeat'
        hb.parent.mkdir(parents=True, exist_ok=True)
        hb.touch()
        with mock.patch.object(status, '_parse', wraps=status._parse) as spy_parse:
            rc, out = takeover.run(['agy', '--dry-run'])
        self.assertEqual(rc, 0, out)
        self.assertEqual(spy_parse.call_count, 1)

