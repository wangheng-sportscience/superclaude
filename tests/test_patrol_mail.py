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

