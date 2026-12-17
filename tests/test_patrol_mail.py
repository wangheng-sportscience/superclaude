"""第 2 项单测：总裁办公室定时巡查信（仅总裁办公室自身在 Agy 时投递、附硬盘读数与过期状态、低于 5 GB 硬盘告急突破 30 分钟限制且同读数时刻防刷屏）。"""
import json
import time
from unittest import mock

from company import agyrun, disk, ext, mail, paths, roster
from tests.helpers import Case

RULE_PATH = '/Users/username/agent-company-data/notes/zongkong/巡查/巡查规则.md'


class TestPatrolConsoleMail(Case):
    def setUp(self):
        super().setUp()
        self.fake('agents.json', '[]')
        paths.usage_file().write_text('{}', encoding='utf-8')
        roster.load()

    def write_disk(self, avail_gb: float, free_gb: float, at_ts: float):
        paths.cache_dir().mkdir(parents=True, exist_ok=True)
        disk.disk_file().write_text(json.dumps({
            'avail': int(avail_gb * disk.GB),
            'free': int(free_gb * disk.GB),
            'at': at_ts,
        }), encoding='utf-8')

    def test_only_patrols_when_console_own_engine_is_agy(self):
        t0 = 1700010000.0
        self.write_disk(15.0, 10.0, t0 - 20)
        zong_sid = roster.by_id(roster.load(), 'zongkong')['sid']
        # 1. 顶层 engine=Agy，但总裁办公室正忙暂未对齐、仍在 Claude 上：绝不往 Claude 信箱塞巡查信，但记下 align_skip
        roster.update(lambda d: d.update(engine='Agy'))
        self.fake('agents.json', json.dumps([
            {'kind': 'background', 'id': 'zk000001', 'sessionId': zong_sid, 'status': 'busy', 'pid': 501},
        ]))
        self.assertEqual(roster.by_id(roster.load(), 'zongkong')['engine'], 'Claude')
        with mock.patch.object(ext, 'start_detached', return_value=4242):
            mail.deliver_tick(now=t0)
        self.assertEqual(mail.pending_mails('zongkong'), [])
        self.assertIn('正在忙', agyrun.read_state('zongkong').get('align_skip', ''))

        # 2. 总裁办公室在 Claude 上忙完闲下来后：deliver_tick 自动补做对齐切到 Agy（不会因无人 call 而永远留在 Claude）
        import os as _os
        self.mem = self.tmp / 'memory'
        self.mem.mkdir(parents=True, exist_ok=True)
        (self.mem / 'MEMORY.md').write_text('# 核心记忆\n', encoding='utf-8')
        self.addCleanup(self._restore, {'COMPANY_MEMORY': _os.environ.get('COMPANY_MEMORY')})
        _os.environ['COMPANY_MEMORY'] = str(self.mem)
        self.fake('agents.json', '[]')
        self.fake('agy_conv_list', 'Saved conversations: 0\n')
        with mock.patch.object(ext, 'start_detached', return_value=4242):
            acts_align = mail.deliver_tick(now=t0 + 60)
        self.assertEqual(roster.by_id(roster.load(), 'zongkong')['engine'], 'Agy')
        self.assertIn(('agy-run', 'zongkong'), acts_align)
        for f_h, _ in mail.pending_mails('zongkong'):
            mail.move_mail(f_h, 'done')

        # 3. 总裁办公室已在 Agy 且目标也是 Agy：正常投出巡查信
        roster.update(lambda d: roster.by_id(d, 'zongkong').update(
            engine='Agy', sid='5b140000-1111-4222-8333-000000000901', model='gemini-4-neon-xhigh'))
        with mock.patch.object(ext, 'start_detached', return_value=4242):
            mail.deliver_tick(now=t0 + 70)
        pending = mail.pending_mails('zongkong')
        self.assertEqual(len(pending), 1)
        m = pending[0][1]
        self.assertEqual(m['kind'], 'patrol')
        self.assertIn('【定时巡查】', m['text'])
        self.assertNotIn('硬盘告急', m['text'])
        hms = time.strftime('%H:%M:%S', time.localtime(t0 - 20))
        self.assertIn('系统口径可用 15.0 GB，真正空着 10.0 GB（%s 量）' % hms, m['text'])
        self.assertIn('照 %s 做' % RULE_PATH, m['text'])
        for f_p, _ in pending:
            mail.move_mail(f_p, 'done')

        # 4. 顶层已切回 Claude（target_engine=Claude）而总裁办因忙暂留 engine=Agy：不再误塞新的巡查信
        roster.update(lambda d: d.update(engine='Claude'))
        with mock.patch.object(ext, 'start_detached', return_value=4242):
            mail.deliver_tick(now=t0 + 4000)
        self.assertEqual(mail.pending_mails('zongkong'), [])

    def test_pinned_claude_console_is_not_auto_aligned_to_agy(self):
        roster.update(lambda d: (d.update(engine='Agy'), roster.by_id(d, 'zongkong').update(engine_pin='Claude')))
        with mock.patch('company.agyrun.align_person') as al, \
                mock.patch.object(ext, 'start_detached', return_value=4242):
            mail.deliver_tick(now=1700030000.0)
        al.assert_not_called()
        self.assertEqual(roster.by_id(roster.load(), 'zongkong').get('engine', 'Claude'), 'Claude')
        self.assertEqual(mail.pending_mails('zongkong'), [])

    def test_patrol_calls_disk_reading_max_age_300_and_reports_stale_honestly(self):
        t0 = 1700020000.0
        roster.update(lambda d: (
            d.update(engine='Agy'),
            roster.by_id(d, 'zongkong').update(engine='Agy', sid='5b140000-1111-4222-8333-000000000902'),
        ))
        self.fake('agy_conv_list', 'Saved conversations: 0\n')

        # 确认调了 disk.reading(max_age=300)；当旧读数已超 10 分钟且本次量失败时，照实写过期，不拿旧的 3.2 GB 冒充当前值或误报硬盘告急
        self.write_disk(3.2, 1.5, t0 - 800)
        seen_max_ages = []
        orig_reading = disk.reading

        def spy_reading(max_age=disk.REFRESH_INTERVAL, now=None):
            seen_max_ages.append(max_age)
            return orig_reading(max_age=max_age, now=now)

        with mock.patch.object(disk, 'reading', side_effect=spy_reading), \
                mock.patch.object(disk, 'measure', return_value=None), \
                mock.patch.object(ext, 'start_detached', return_value=4242):
            mail.deliver_tick(now=t0)

        self.assertEqual(seen_max_ages, [300])
        pending = mail.pending_mails('zongkong')
        self.assertEqual(len(pending), 1)
        txt = pending[0][1]['text']
        self.assertIn('读数过期', txt)
        self.assertNotIn('3.2 GB', txt)
        self.assertNotIn('硬盘告急', txt)
        self.assertIn('照 %s 做' % RULE_PATH, txt)

    def test_urgent_under_5gb_enforces_15min_cooldown_diff_reading_clears_on_recovery_and_first_line_text(self):
        t0 = 1700030000.0
        roster.update(lambda d: (
            d.update(engine='Agy'),
            roster.by_id(d, 'zongkong').update(engine='Agy', sid='5b140000-1111-4222-8333-000000000903'),
        ))
        self.fake('agy_conv_list', 'Saved conversations: 0\n')

        # 1. t0 先发一封正常（>= 5 GB）的巡查信
        self.write_disk(9.0, 5.0, t0 - 10)
        with mock.patch.object(ext, 'start_detached', return_value=4242):
            mail.deliver_tick(now=t0)
        first = mail.pending_mails('zongkong')
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0][1]['text'].splitlines()[0], '【定时巡查】')
        self.assertNotIn('title', first[0][1])
        mail.move_mail(first[0][0], 'done')

        # 2. 仅过 2 分钟（远不到 30 分钟），硬盘在 6.0 GB（>= 5 GB）：受 30 分钟限制，不重发
        self.write_disk(6.0, 3.0, t0 + 100)
        with mock.patch.object(ext, 'start_detached', return_value=4242):
            mail.deliver_tick(now=t0 + 120)
        self.assertEqual(mail.pending_mails('zongkong'), [])

        # 3. 仅过 3 分钟（不到 30 分钟），首次跌破 5 GB（4.3 GB）：突破 30 分钟限制立刻发告急信，且「硬盘告急」在 text 首行、无 title JSON 字段
        t_urgent_1 = t0 + 170
        self.write_disk(4.3, 1.9, t_urgent_1)
        with mock.patch.object(ext, 'start_detached', return_value=4242):
            mail.deliver_tick(now=t0 + 180)
        u1 = mail.pending_mails('zongkong')
        self.assertEqual(len(u1), 1)
        self.assertEqual(u1[0][1]['text'].splitlines()[0], '【定时巡查 · 硬盘告急】')
        self.assertNotIn('title', u1[0][1])
        self.assertIn('4.3 GB', u1[0][1]['text'])
        self.assertIn('照 %s 做' % RULE_PATH, u1[0][1]['text'])
        mail.move_mail(u1[0][0], 'done')

        # 4. 持续 < 5 GB 期间，就算任务栏每 60s 刷新或总裁办跑 `superclaude 硬盘` 产生新 at，未满 15 分钟（900s）绝不刷第二封！
        for dt in (10, 60, 300, 899):
            self.write_disk(4.1, 1.8, t0 + 180 + dt - 1)
            with mock.patch.object(ext, 'start_detached', return_value=4242):
                mail.deliver_tick(now=t0 + 180 + dt)
            self.assertEqual(mail.pending_mails('zongkong'), [], 'dt=%d 不应提前重发告急信' % dt)

        # 5. 满 15 分钟后，若读数时刻还是上次发告急信那个 t_urgent_1（未产生新读数）：仍不重发
        self.write_disk(4.3, 1.9, t_urgent_1)
        with mock.patch.object(ext, 'start_detached', return_value=4242):
            mail.deliver_tick(now=t0 + 180 + 905)
        self.assertEqual(mail.pending_mails('zongkong'), [])

        # 6. 满 15 分钟且有了新的 < 5 GB 读数时刻：允许发下一封告急巡查信
        t_urgent_2 = t0 + 180 + 910
        self.write_disk(3.8, 1.2, t_urgent_2)
        with mock.patch.object(ext, 'start_detached', return_value=4242):
            mail.deliver_tick(now=t0 + 180 + 915)
        u2 = mail.pending_mails('zongkong')
        self.assertEqual(len(u2), 1)
        self.assertEqual(u2[0][1]['text'].splitlines()[0], '【定时巡查 · 硬盘告急】')
        self.assertIn('3.8 GB', u2[0][1]['text'])
        mail.move_mail(u2[0][0], 'done')

        # 7. 硬盘回升到 >= 5 GB（如清理后回到 8.5 GB）：清掉告急冷却；2 分钟后若再次跌破 < 5 GB，无需等满 15 分钟立刻告急
        self.write_disk(8.5, 5.0, t0 + 180 + 960)
        with mock.patch.object(ext, 'start_detached', return_value=4242):
            mail.deliver_tick(now=t0 + 180 + 965)
        self.assertEqual(mail.pending_mails('zongkong'), [])   # 普通巡查未满 30 分钟，不发普通巡查，但已清掉告急冷却

        self.write_disk(4.6, 2.0, t0 + 180 + 1020)
        with mock.patch.object(ext, 'start_detached', return_value=4242):
            mail.deliver_tick(now=t0 + 180 + 1025)
        u3 = mail.pending_mails('zongkong')
        self.assertEqual(len(u3), 1)
        self.assertEqual(u3[0][1]['text'].splitlines()[0], '【定时巡查 · 硬盘告急】')
        self.assertIn('4.6 GB', u3[0][1]['text'])

    def test_future_delayed_self_reminder_does_not_block_normal_or_urgent_patrol(self):
        t0 = 1700090000.0
        roster.update(lambda d: (
            d.update(engine='Agy'),
            roster.by_id(d, 'zongkong').update(engine='Agy', sid='5b140000-1111-4222-8333-000000000909'),
        ))
        self.fake('agy_conv_list', 'Saved conversations: 0\n')

        # 总裁办给自己投了一封 60 分钟后才到期的 --in 60 提醒信
        mail.enqueue('zongkong', '1 小时后复查构建', sender='总裁办公室', delay_min=60, now=t0)
        self.assertEqual(len(mail.pending_mails('zongkong')), 1)
        self.assertEqual(mail.pending_mails('zongkong', due_before=t0 + 10), [])

        # 1. 未到期的延时信不挡普通 30 分钟巡查
        self.write_disk(12.0, 8.0, t0 + 5)
        with mock.patch.object(ext, 'start_detached', return_value=4242) as sp1:
            acts1 = mail.deliver_tick(now=t0 + 10)
        self.assertIn(('agy-run', 'zongkong'), acts1)
        self.assertEqual(sp1.call_count, 1)
        due1 = mail.pending_mails('zongkong', due_before=t0 + 10)
        self.assertEqual(len(due1), 1)
        self.assertEqual(due1[0][1]['kind'], 'patrol')
        mail.move_mail(due1[0][0], 'done')

        # 2. 未到期的延时信（甚至普通待办信）也不挡 < 5 GB 告急巡查，且告急信排到最前
        self.write_disk(3.9, 1.1, t0 + 50)
        with mock.patch.object(ext, 'start_detached', return_value=4243):
            acts2 = mail.deliver_tick(now=t0 + 60)
        self.assertIn(('agy-run', 'zongkong'), acts2)
        all2 = [m for _, m in mail.pending_mails('zongkong')]
        self.assertEqual(len(all2), 2)
        self.assertEqual(all2[0]['text'].splitlines()[0], '【定时巡查 · 硬盘告急】')
        self.assertEqual(all2[1]['text'], '1 小时后复查构建')

    def test_r1_3_console_align_throttled_to_once_per_60s_with_rollback_guard(self):
        t0 = 1700100000.0
        zong_sid = roster.by_id(roster.load(), 'zongkong')['sid']
        roster.update(lambda d: d.update(engine='Agy'))
        self.fake('agents.json', json.dumps([
            {'kind': 'interactive', 'id': 'zkfg0001', 'sessionId': zong_sid, 'status': 'idle', 'pid': 601},
        ]))
        with mock.patch.object(agyrun, 'align_person', wraps=agyrun.align_person) as spy_align, \
                mock.patch.object(ext, 'start_detached', return_value=4242):
            mail.deliver_tick(now=t0)
            self.assertEqual(spy_align.call_count, 1)
            self.assertIn('窗口开在别处', agyrun.read_state('zongkong').get('align_skip', ''))

            # 60 秒内每 10 秒一拍不再重复调 align_person
            for dt in (10.0, 20.0, 45.0, 59.9):
                mail.deliver_tick(now=t0 + dt)
            self.assertEqual(spy_align.call_count, 1)

            # 满 60 秒才再试一次
            mail.deliver_tick(now=t0 + 60.0)
            self.assertEqual(spy_align.call_count, 2)

            # 时钟回拨（now < 时间戳）：0 <= now - t < 60 为假，不卡死
            mail.deliver_tick(now=t0 - 100.0)
            self.assertEqual(spy_align.call_count, 3)

    def test_1_5_and_2_2_mark_decision_refs_oserror_logged_without_aborting_deliver_tick(self):
        from company import call, decide
        t0 = 1700200000.0
        item_path = decide._item_path('app-1')
        item_path.parent.mkdir(parents=True, exist_ok=True)
        decide._write(item_path, {
            'id': 'app-1', 'pid': 'app', 'state': 'answered', 'delivered': False,
            'answer': {'choice': 'A', 'ts': t0 - 120},
        })
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == '数据专项组').update(engine='Agy'),
            roster.by_id(d, 'food').update(engine='Agy', sid='5b140000-1111-4222-8333-000000000904'),
        ))
        self.fake('agy_conv_list', 'Saved conversations: 0\n')
        mail.enqueue('app', '拍板回话一', sender='拍板页', kind='decide',
                     ref=['app-1'], ref_ts={'app-1': t0 - 120}, now=t0 - 20)
        mail.enqueue('app', '第二封普通信', sender='老板', now=t0 - 10)
        mail.enqueue('food', '给数据组的信', sender='老板', now=t0 - 5)

        with mock.patch.object(call, 'restart_idle', return_value=('woke', '重连了')), \
                mock.patch.object(decide, '_write', side_effect=OSError('decisions 目录写满了')), \
                mock.patch.object(ext, 'start_detached', return_value=4242):
            acts = mail.deliver_tick(now=t0)

        self.assertIn(('claude-deliver', 'app'), acts)
        self.assertIn(('agy-run', 'food'), acts)
        self.assertEqual(list((paths.mail_dir('app') / 'doing').glob('*.json')), [])
        self.assertEqual(len(list((paths.mail_dir('app') / 'done').glob('*.json'))), 2)
        self.assertIn('decisions 目录写满了', mail._failed_log().read_text(encoding='utf-8'))

    def test_2_4_patrol_oserror_does_not_block_mail_delivery(self):
        t0 = 1700300000.0
        self.write_disk(12.0, 8.0, t0 - 10)
        roster.update(lambda d: (
            d.update(engine='Agy'),
            roster.by_id(d, 'zongkong').update(engine='Agy', sid='5b140000-1111-4222-8333-000000000905'),
            roster.by_id(d, 'app').update(engine='Agy', sid='5b140000-1111-4222-8333-000000000906'),
        ))
        self.fake('agy_conv_list', 'Saved conversations: 0\n')
        mail.enqueue('app', '紧要工作信', sender='老板', now=t0 - 5)

        with mock.patch.object(mail.os, 'utime', side_effect=OSError('缓存目录只读')), \
                mock.patch.object(ext, 'start_detached', return_value=4242):
            acts = mail.deliver_tick(now=t0)
        self.assertIn(('agy-run', 'app'), acts)

        mail.enqueue('app', '第二封工作信', sender='老板', now=t0 + 1)
        with mock.patch.object(mail, '_maybe_patrol_console', side_effect=OSError('巡查异常')), \
                mock.patch.object(ext, 'start_detached', return_value=4242):
            acts2 = mail.deliver_tick(now=t0 + 20)
        self.assertIn(('agy-run', 'app'), acts2)

    def test_a2_3_mark_decision_refs_retry_prevents_duplicate_delivery_and_marks_delivered(self):
        from company import call, decide
        t0 = 1700400000.0
        paths.usage_file().write_text('{}', encoding='utf-8')
        item_path = decide._item_path('app-23')
        item_path.parent.mkdir(parents=True, exist_ok=True)
        item = {
            'id': 'app-23', 'pid': 'app', 'title': '拍板事项',
            'options': [{'key': 'A', 'label': '方案A'}],
            'state': 'answered', 'delivered': False,
            'answer': {'choice': 'A', 'ts': t0 - 120},
        }
        decide._write(item_path, item)
        mail.enqueue('app', decide._delivery_text([item]), sender='拍板页', kind='decide',
                     ref=['app-23'], ref_ts={'app-23': t0 - 120}, now=t0 - 20)

        # 第一拍：已送进 Claude 会话，但 mark_decision_refs 写盘失败一次
        with mock.patch.object(call, 'restart_idle', return_value=('woke', '重连了')) as spy_wake, \
                mock.patch.object(decide, '_push'):
            with mock.patch.object(decide, '_write', side_effect=OSError('decisions 写盘失败一次')):
                acts = mail.deliver_tick(now=t0)
            self.assertIn(('claude-deliver', 'app'), acts)
            self.assertEqual(spy_wake.call_count, 1)
            self.assertFalse(decide._read(item_path)['delivered'])

            # 盘恢复后：即使 decide.deliver 先跑，也不能再送第二遍，且最终标上 delivered=True
            with mock.patch.object(decide, 'sync', side_effect=lambda *a: decide._items()), \
                    mock.patch.object(call, 'history_tokens', return_value=1000):
                out_d = decide.deliver(now=t0 + 10)
            self.assertEqual(out_d, [])
            self.assertEqual(spy_wake.call_count, 1)
            self.assertTrue(decide._read(item_path)['delivered'])

        # 另一顺序：失败一次后下一拍 deliver_tick 先跑，也自动完成补标
        item_path2 = decide._item_path('app-24')
        item2 = dict(item, id='app-24')
        decide._write(item_path2, item2)
        mail.enqueue('app', decide._delivery_text([item2]), sender='拍板页', kind='decide',
                     ref=['app-24'], ref_ts={'app-24': t0 - 120}, now=t0 + 15)
        with mock.patch.object(call, 'restart_idle', return_value=('woke', '重连了')) as spy_wake2, \
                mock.patch.object(decide, '_push'):
            with mock.patch.object(decide, '_write', side_effect=OSError('第二次写盘失败')):
                mail.deliver_tick(now=t0 + 20)
            self.assertFalse(decide._read(item_path2)['delivered'])
            self.assertTrue(mail.has_mail_work(t0 + 30))
            mail.deliver_tick(now=t0 + 30)
            self.assertTrue(decide._read(item_path2)['delivered'])
            self.assertEqual(spy_wake2.call_count, 1)

    def test_a2_14_patrol_oserror_logged_once_outer_and_stamp_after_enqueue(self):
        t0 = 1700450000.0
        self.write_disk(12.0, 8.0, t0 - 10)
        roster.update(lambda d: (
            d.update(engine='Agy'),
            roster.by_id(d, 'zongkong').update(engine='Agy', sid='5b140000-1111-4222-8333-00000000a214'),
        ))
        self.fake('agy_conv_list', 'Saved conversations: 0\n')
        stamp = paths.cache_dir() / 'agy-patrol-at'

        # 1. enqueue 抛 OSError：外层记一行到 mail-failed.log，且巡查戳未提前刷新
        with mock.patch.object(mail, 'enqueue', side_effect=OSError('信箱盘满入队失败')), \
                mock.patch.object(ext, 'start_detached', return_value=4242):
            mail.deliver_tick(now=t0)
        self.assertFalse(stamp.exists())
        log_txt = mail._failed_log().read_text(encoding='utf-8')
        self.assertEqual(log_txt.count('信箱盘满入队失败'), 1)

        # 2. 下一拍盘恢复（仅过 10 秒，不必等 30 分钟）：立即补投巡查信并刷巡查戳
        with mock.patch.object(ext, 'start_detached', return_value=4242):
            mail.deliver_tick(now=t0 + 10)
        self.assertEqual(len(mail.pending_mails('zongkong')), 1)
        self.assertTrue(stamp.exists())

        # 3. pending_mails 抛 OSError：同样由外层兜住并记入 mail-failed.log
        real_pending = mail.pending_mails

        def fail_zong_once(pid, *a, **kw):
            if pid == 'zongkong' and not getattr(fail_zong_once, 'done', False):
                fail_zong_once.done = True
                raise OSError('总裁办信箱暂时不可读')
            return real_pending(pid, *a, **kw)

        with mock.patch.object(mail, 'pending_mails', side_effect=fail_zong_once), \
                mock.patch.object(ext, 'start_detached', return_value=4242):
            mail.deliver_tick(now=t0 + 20)
        self.assertIn('总裁办信箱暂时不可读', mail._failed_log().read_text(encoding='utf-8'))

    def test_a2_15_deliver_tick_handles_roster_load_error_after_patrol(self):
        t0 = 1700460000.0
        mail.enqueue('app', '待送任务', sender='老板', now=t0 - 5)
        real_load = roster.load
        calls = [0]

        def flaky_load():
            calls[0] += 1
            if calls[0] == 2:
                raise roster.RosterError('巡查后花名册损坏')
            return real_load()

        with mock.patch.object(roster, 'load', side_effect=flaky_load):
            acts = mail.deliver_tick(now=t0)
        self.assertEqual(acts, [])
        self.assertEqual(len(mail.pending_mails('app')), 1)



