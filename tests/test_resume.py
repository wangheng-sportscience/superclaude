import fcntl
import json
import os
import subprocess
import time
from datetime import datetime, timedelta, timezone
from unittest import mock
from zoneinfo import ZoneInfo

from company import call, org, paths, render, resume, roster
from tests.helpers import Case

T0 = '2026-11-25T10:00:00.000Z'
TS0 = datetime(2026, 11, 25, 10, 0, tzinfo=timezone.utc).timestamp()
SHANGHAI = timezone(timedelta(hours=8))
MONTHS = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')


def weekly_text(reset_ts, zone='Asia/Shanghai', with_minutes=True):
    at = datetime.fromtimestamp(reset_ts, SHANGHAI)
    clock = at.strftime('%I:%M%p' if with_minutes else '%I%p').lstrip('0').lower()
    return "You've hit your weekly limit · resets %s %d at %s (%s)" % (MONTHS[at.month - 1], at.day, clock, zone)


def wrap(u='w1'):
    return {'type': 'user', 'isMeta': True, 'usageLimitNote': 'wrap_up', 'uuid': u, 'timestamp': T0,
            'message': {'role': 'user', 'content': 'wrap up'}}


def hard(text="You've hit your 5-hour limit · resets 7:20pm (Asia/Shanghai)", u='h1'):
    return {'type': 'assistant', 'isApiErrorMessage': True, 'error': 'rate_limit', 'uuid': u, 'timestamp': T0,
            'message': {'content': [{'type': 'text', 'text': text}]}}


def net(text='API Error: Connection refused — a firewall or proxy may be blocking it (ECONNREFUSED)', u='n1'):
    # 12-07 断网那晚对话记录里的真样子：error 是 server_error，model 是 <synthetic>
    return {'type': 'assistant', 'isApiErrorMessage': True, 'error': 'server_error', 'uuid': u, 'timestamp': T0,
            'message': {'model': '<synthetic>', 'content': [{'type': 'text', 'text': text}], 'stop_reason': 'stop_sequence'}}


def tool_result():
    return {
        'parentUuid': 'p1', 'isSidechain': False, 'promptId': 'pr1', 'type': 'user',
        'message': {'role': 'user', 'content': [{'type': 'tool_result', 'content': 'ok'}]},
        'uuid': 'u-tr', 'timestamp': T0, 'toolUseResult': {'x': 1},
    }


def assistant():
    return {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'hi'}]}}


class LimitEvent(Case):
    def write(self, recs, sid='s1', tail=''):
        d = self.tmp / 'projects' / 'any'
        d.mkdir(parents=True, exist_ok=True)
        (d / (sid + '.jsonl')).write_text(''.join(json.dumps(r) + '\n' for r in recs) + tail, encoding='utf-8')

    def test_wrap_up_is_pending(self):
        self.write([wrap(), assistant(), tool_result(), assistant()])
        e = resume.limit_event('s1')
        self.assertEqual((e['kind'], e['uuid'], e['ts']), ('wrap_up', 'w1', TS0))

    def test_hard_limit_is_pending(self):
        self.write([hard()])
        self.assertEqual(resume.limit_event('s1')['kind'], 'hard')

    def test_connection_errors_are_pending(self):
        # 12-07 06:20–07:40 全机连不上模型接口，会话停在这三种报错上没人叫（原文照抄）
        for text in ('API Error: Connection refused — a firewall or proxy may be blocking it (ECONNREFUSED)',
                     "API Error: Can't reach the API server — check your internet or DNS (ENOTFOUND)",
                     'API Error: Connection lost mid-response. The response above may be incomplete.'):
            with self.subTest(text):
                self.write([assistant(), net(text)])
                e = resume.limit_event('s1')
                self.assertIsNotNone(e)
                self.assertEqual((e['kind'], e['uuid'], e['ts'], e['reset']), ('net', 'n1', TS0, None))

    def test_region_block_403_is_pending(self):
        # 12-13 22:37 App leader 停在这条上没人叫：网络出口一时不对，请求在到接口前被拦；error 是 invalid_request（原文照抄）
        rec = net("API Error: Request blocked before it reached Anthropic's API (HTTP 403) · the network this request came from "
                  "isn't allowed: usually an unsupported region, or a VPN, proxy or hosting network · signing in again won't "
                  "change this · check your VPN or network and retry · supported regions: https://anthropic.com/supported-countries")
        rec['error'] = 'invalid_request'
        self.write([assistant(), rec])
        e = resume.limit_event('s1')
        self.assertIsNotNone(e)
        self.assertEqual(e['kind'], 'net')

    def test_other_invalid_requests_are_not_pending(self):
        rec = net('API Error: 400 {"type":"error","error":{"type":"invalid_request_error","message":"prompt is too long"}}')
        rec['error'] = 'invalid_request'
        self.write([rec])
        self.assertIsNone(resume.limit_event('s1'))

    def test_connection_error_followed_by_real_reply_or_human_is_recovered(self):
        real = {'type': 'assistant', 'message': {'model': 'claude-fable-5-2', 'content': [{'type': 'text', 'text': 'ok'}]}}
        human = {'type': 'user', 'message': {'role': 'user', 'content': '继续'}}
        for after in (real, human):
            with self.subTest(after=after['type']):
                self.write([net(), after])
                self.assertIsNone(resume.limit_event('s1'))

    def test_other_server_errors_are_not_pending(self):
        # 服务端过载、别的网关拒绝：不是这台机器连不上，不归续接管
        for text in ('API Error: 529 Overloaded', 'API Error: Request rejected (429) · Budget has been exceeded!'):
            with self.subTest(text):
                self.write([net(text)])
                self.assertIsNone(resume.limit_event('s1'))

    def test_label_for_connection_error(self):
        self.write([net()])
        event = resume.limit_event('s1')
        self.assertIsNotNone(event)
        self.assertEqual(resume.limit_label(event), '连不上模型')

    def test_hard_limit_carries_reset_time_from_its_text(self):
        # T0 是上海 18:00。报错里的恢复时刻取到限之后最近的那一个
        for text, stamp, want in (
                ("You've hit your 5-hour limit · resets 7:20pm (Asia/Shanghai)", T0, TS0 + 80 * 60),
                ("You've hit your 5-hour limit · resets 7pm (Asia/Shanghai)", T0, TS0 + 3600),
                # 11-26某员工的真报错：23:18 到限，00:20 恢复（跨零点，12am 是 0 点）
                ("You've hit your 5-hour limit · resets 12:20am (Asia/Shanghai)", '2026-11-26T15:18:19.000Z',
                 datetime(2026, 11, 26, 16, 20, tzinfo=timezone.utc).timestamp())):
            with self.subTest(text):
                rec = hard(text)
                rec['timestamp'] = stamp
                self.write([rec])
                self.assertEqual(resume.limit_event('s1')['reset'], want)

    def test_model_limit_reset_beyond_five_hours_is_kept(self):
        # 12-04 真报错：上海 17:25 到限「Fable limit · resets 8am」，次日 8 点才恢复；读成 None 会被每分钟叫一次
        rec = hard("You've hit your Fable limit · resets 8am (Asia/Shanghai)")
        rec['timestamp'] = '2026-12-04T09:25:59.000Z'
        self.write([rec])
        self.assertEqual(resume.limit_event('s1')['reset'], datetime(2026, 12, 5, 0, 0, tzinfo=timezone.utc).timestamp())

    def test_limit_label_names_the_model_and_reset_clock(self):
        now = datetime(2026, 12, 4, 14, 43, 41, tzinfo=timezone.utc).timestamp()   # 上海 22:43
        fable = {'kind': 'hard', 'ts': now, 'text': "You've hit your Fable limit · resets 8am (Asia/Shanghai)",
                 'reset': datetime(2026, 12, 5, 0, 0, tzinfo=timezone.utc).timestamp()}
        self.addCleanup(time.tzset)   # 退出 patch 之后才恢复本机时区
        with mock.patch.dict(os.environ, {'TZ': 'Asia/Shanghai'}):
            time.tzset()
            self.assertEqual(resume.limit_label(fable, now), 'Fable 用完 08:00')
            five = dict(fable, text="You've hit your 5-hour limit · resets 11pm (Asia/Shanghai)", reset=now + 1000)
            self.assertTrue(resume.limit_label(five, now).startswith('额度用完 '))
            self.assertEqual(resume.limit_label({'kind': 'wrap_up', 'ts': now, 'reset': None}, now), '额度用完')
            weekly = {'kind': 'hard', 'ts': now, 'text': weekly_text(now + 2 * 86400), 'reset': None}
            self.assertRegex(resume.limit_label(weekly, now), r'^额度用完 12-06 \d\d:\d\d$')

    def test_reset_time_unreadable_or_too_far_is_none(self):
        weekly = weekly_text(time.time() + 2 * 86400)   # 带日期的周额度由 _due 单独认，不放进 event['reset']
        for text in (weekly,
                     "You've hit your 5-hour limit · resets 5:59pm (Asia/Shanghai)",        # 算出来在 5 小时开外：宁可不信
                     "You've hit your 5-hour limit · resets 7:20pm (No/Such_Zone)",
                     "You've hit your 5-hour limit"):
            with self.subTest(text):
                self.write([hard(text)])
                self.assertIsNone(resume.limit_event('s1')['reset'])

    def test_dated_weekly_reset_parses_clock_and_minutes(self):
        event = time.time()
        for minutes in (False, True):
            with self.subTest(minutes=minutes):
                at = datetime.fromtimestamp(event, SHANGHAI) + timedelta(days=2)
                reset = at.replace(hour=13, minute=30 if minutes else 0, second=0, microsecond=0).timestamp()
                text = weekly_text(reset, with_minutes=minutes)
                rec = hard(text)
                rec['timestamp'] = datetime.fromtimestamp(event, timezone.utc).isoformat()
                self.write([rec])
                found = resume.limit_event('s1')
                self.assertIsNone(found['reset'])
                self.assertEqual(resume._due(found, {'five': (None, None)}), reset)

    def test_dated_weekly_reset_crosses_year(self):
        now = datetime.fromtimestamp(time.time(), SHANGHAI)
        reset_at = datetime(now.year + 1, 1, 1, 13, 30, tzinfo=SHANGHAI)
        event = (reset_at - timedelta(days=2)).timestamp()
        self.assertEqual(resume._dated_reset_ts(weekly_text(reset_at.timestamp()), event), reset_at.timestamp())

    def test_dated_weekly_reset_rejects_other_zones_and_over_eight_days(self):
        event = time.time()
        reset = event + 2 * 86400
        for text in (weekly_text(reset, zone='UTC'), weekly_text(reset, zone=''),
                     weekly_text(event + 8 * 86400 + 60)):
            with self.subTest(text=text):
                self.assertIsNone(resume._dated_reset_ts(text, event))

    def test_real_reply_after_hard_limit_clears(self):
        # 11-26 App leader 的真事：23:24 到限，00:24 它自己设的定时（isMeta，不算人说话）触发后正常干了一轮，
        # `续接 --list` 还说它卡着——没接着窗口的话会被白白停掉再叫一次
        cron = {'type': 'user', 'isMeta': True, 'message': {'content': '每小时巡查一次'}}
        real = {'type': 'assistant', 'message': {'model': 'claude-opus-5-5', 'content': [{'type': 'tool_use'}]}}
        self.write([hard(), cron, real, tool_result(), real])
        self.assertIsNone(resume.limit_event('s1'))

    def test_synthetic_reply_after_hard_limit_does_not_clear(self):
        fake = {'type': 'assistant', 'message': {'model': '<synthetic>', 'content': [{'type': 'text', 'text': 'No response requested.'}]}}
        self.write([hard(), fake])
        self.assertEqual(resume.limit_event('s1')['uuid'], 'h1')

    def test_real_reply_after_wrap_up_is_the_wrap_up_itself(self):
        real = {'type': 'assistant', 'message': {'model': 'claude-opus-5-5', 'content': [{'type': 'text', 'text': '先收尾'}]}}
        self.write([wrap(), real])
        self.assertEqual(resume.limit_event('s1')['uuid'], 'w1')

    def test_fable_and_budget_429_ignored(self):
        for t in ("You've reached your Fable limit. /model to switch models.",
                  'API Error: Request rejected (429) · Budget has been exceeded! x'):
            self.write([hard(t)])
            self.assertIsNone(resume.limit_event('s1'))

    def test_human_prompt_after_limit_clears(self):
        for c in ('继续', [{'type': 'text', 'text': '继续'}]):
            self.write([wrap(), {'type': 'user', 'message': {'content': c}}])
            self.assertIsNone(resume.limit_event('s1'))

    def test_release_after_limit_clears(self):
        self.write([wrap(), {'type': 'user', 'isMeta': True, 'usageLimitNote': 'release', 'message': {'content': 'r'}}])
        self.assertIsNone(resume.limit_event('s1'))

    def test_tool_result_and_meta_do_not_clear(self):
        self.write([wrap(), tool_result(), {'type': 'user', 'isMeta': True, 'message': {'content': 'meta'}}])
        self.assertEqual(resume.limit_event('s1')['uuid'], 'w1')

    def test_truncated_last_line_skipped(self):
        self.write([wrap()], tail='{"type": "assis')
        self.assertEqual(resume.limit_event('s1')['kind'], 'wrap_up')

    def test_no_transcript_is_none(self):
        self.assertIsNone(resume.limit_event('nope'))


class QuotaReady(Case):
    now = 1_000_000
    ev = now - 600

    def lim(self, age=10, five=(5, now + 3000), week=(18, now + 90000)):
        return {'age': age, 'five': five, 'week': week}

    def test_fresh_and_low_is_ready(self):
        self.assertTrue(resume.quota_ready(self.ev, self.lim(), self.now))

    def test_hot_window_before_reset_not_ready(self):
        self.assertFalse(resume.quota_ready(self.ev, self.lim(five=(100, self.now + 600)), self.now))

    def test_hot_window_after_reset_is_ready(self):
        self.assertTrue(resume.quota_ready(self.ev, self.lim(age=900, five=(100, self.now - 60)), self.now))

    def test_rewake_loop_blocked(self):
        self.assertFalse(resume.quota_ready(self.ev, self.lim(age=900, five=(100, self.ev - 60)), self.now))

    def test_week_hot_blocks(self):
        self.assertFalse(resume.quota_ready(self.ev, self.lim(week=(97, self.now + 3600)), self.now))

    def test_fresh_file_without_percentages_waits_five_hours(self):
        lim = {'age': 5, 'five': (None, None), 'week': (None, None)}
        self.assertFalse(resume.quota_ready(self.now - 60, lim, self.now))
        self.assertTrue(resume.quota_ready(self.now - 5 * 3600 - 1, lim, self.now))

    def test_no_usage_data_waits_five_hours(self):
        self.assertFalse(resume.quota_ready(self.ev, {'age': None}, self.now))
        self.assertTrue(resume.quota_ready(self.now - 5 * 3600 - 1, {'age': None}, self.now))


class State(Case):
    def test_first_load_sets_since_now(self):
        self.assertEqual(resume.load_state(123.0)['since'], 123.0)
        self.assertEqual(json.loads((paths.cache_dir() / 'resume.json').read_text())['since'], 123.0)

    def test_corrupt_state_resets(self):
        paths.cache_dir().mkdir(parents=True)
        (paths.cache_dir() / 'resume.json').write_text('{')
        self.assertEqual(resume.load_state(5.0), {'since': 5.0, 'failed': {}, 'done': {}})

    def test_wrong_type_state_resets(self):
        f = paths.cache_dir() / 'resume.json'
        paths.cache_dir().mkdir(parents=True)
        for bad in ({'since': True, 'failed': {}}, {'since': 1, 'failed': {'x': 1}}, {'since': 1, 'failed': []}, []):
            f.write_text(json.dumps(bad))
            self.assertEqual(resume.load_state(9.0), {'since': 9.0, 'failed': {}, 'done': {}})
            self.assertEqual(json.loads(f.read_text()), {'since': 9.0, 'failed': {}, 'done': {}})
        f.write_text(json.dumps({'since': 1, 'failed': {}, 'done': {'x': 1}}))
        self.assertEqual(resume.load_state(9.0)['since'], 9.0)

    def test_old_state_without_done_keeps_since(self):
        paths.cache_dir().mkdir(parents=True)
        (paths.cache_dir() / 'resume.json').write_text(json.dumps({'since': 1.5, 'failed': {'a': 'b'}}))
        self.assertEqual(resume.load_state(9.0), {'since': 1.5, 'failed': {'a': 'b'}, 'done': {}})

    def test_pending_filters_since_failed_and_archived(self):
        sess = {'old': 50.0, 'bad': 150.0, 'did': 150.0, 'arch': 150.0, 'ok': 150.0}
        for sid, ts in sess.items():
            d = self.tmp / 'projects' / 'p'
            d.mkdir(parents=True, exist_ok=True)
            (d / (sid + '.jsonl')).write_text(json.dumps(wrap(sid)).replace(T0, '1970-01-01T00:%02d:%02dZ' % divmod(int(ts), 60)) + '\n')
        mk = lambda n, **k: dict({'id': n, 'name': n, 'sid': n}, **k)
        doc = {'depts': [], 'people': [mk('old'), mk('bad'), mk('did'), mk('arch', archived=True), {'id': 'nosid', 'name': 'x'}, mk('ok')]}
        state = {'since': 100.0, 'failed': {'bad': 'bad'}, 'done': {'did': 'did'}}
        self.assertEqual([p['id'] for p, _ in resume.pending(doc, state, False)], ['ok'])
        self.assertEqual([p['id'] for p, _ in resume.pending(doc, state, True)], ['bad', 'did', 'ok'])


class _WakeCase(Case):
    sid = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
    job = sid[:8]

    def setUp(self):
        super().setUp()
        for name, value in {'STOP_WAIT': 0.05, 'PID_WAIT': 0.05, 'SETTLE': 0, 'POLL': 0.001}.items():
            self.addCleanup(setattr, resume, name, getattr(resume, name))
            setattr(resume, name, value)
        self.event_ts = time.time() - 600
        self.person = {'id': 'p1', 'dept': '部门', 'name': '名字', 'role': 'staff', 'engine': 'Claude',
                       'session': '部门-名字', 'sid': self.sid}
        doc = {'version': 1, 'depts': [{'name': '部门'}], 'people': [self.person]}
        paths.roster_file().parent.mkdir(parents=True, exist_ok=True)
        paths.roster_file().write_text(json.dumps(doc), encoding='utf-8')
        resume.save_state({'since': 0, 'failed': {}})
        self.write_transcript([wrap()])
        self.set_agents([self.agent()])
        self.fake('ps.txt', '')

    def agent(self, **changes):
        row = {'kind': 'background', 'status': 'idle', 'id': self.job,
               'sessionId': self.sid, 'name': '部门-名字'}
        row.update(changes)
        return row

    def transcript_path(self):
        return paths.projects_dir() / 'p' / (self.sid + '.jsonl')

    def write_transcript(self, records):
        path = self.transcript_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        stamped = []
        for record in records:
            record = dict(record)
            if 'timestamp' in record:
                record['timestamp'] = datetime.fromtimestamp(self.event_ts, timezone.utc).isoformat()
            stamped.append(record)
        path.write_text(''.join(json.dumps(r) + '\n' for r in stamped), encoding='utf-8')

    def set_agents(self, rows):
        self.fake('agents.json', json.dumps(rows))

    def reset_calls(self):
        path = self.fakedir / 'calls.jsonl'
        if path.exists():
            path.unlink()

    def drop_fake(self, name):
        path = self.fakedir / name
        if path.exists():
            path.unlink()

    def resume_calls(self):
        return [c for c in self.calls() if '--resume' in c]

    def stop_calls(self):
        return [c for c in self.calls() if c[:1] == ['stop']]

    def assert_no_wake(self):
        self.assertEqual(self.stop_calls(), [])
        self.assertEqual(self.resume_calls(), [])

    def set_usage(self, five, reset):
        paths.usage_file().write_text(json.dumps({'rate_limits': {
            'five_hour': {'used_percentage': five, 'resets_at': reset},
            'seven_day': {'used_percentage': 0, 'resets_at': time.time() + 3600}}}), encoding='utf-8')

    def set_org(self, uuid):
        paths.claude_config().write_text(json.dumps({'oauthAccount': {
            'organizationUuid': uuid, 'organizationName': uuid, 'organizationType': 'claude_max'}}), encoding='utf-8')

    def observe_switch(self, switched_at):
        self.set_org('old')
        org.observe(switched_at - 100, {'five': (None, None), 'week': (None, None), 'mtime': switched_at - 200})
        self.set_org('new')
        return org.observe(switched_at, {'five': (None, None), 'week': (None, None), 'mtime': switched_at - 1})


class WakeOne(_WakeCase):
    def test_stopped_session_woken_directly(self):
        for rows in ([self.agent()], []):
            with self.subTest(rows=rows):
                self.set_agents(rows)
                self.reset_calls()
                result, _ = resume.wake_one(self.person)
                self.assertEqual(result, 'woke')
                self.assertEqual(self.stop_calls(), [])
                self.assertEqual(self.resume_calls(), [['--resume', self.sid, '--bg', resume.CONTINUE_TEXT]])

    def test_idle_background_session_stopped_then_woken(self):
        self.set_agents([self.agent(pid=999999)])
        self.fake('stop_clears', '')
        with mock.patch.object(resume.os, 'kill', side_effect=ProcessLookupError):
            result, _ = resume.wake_one(self.person)
        self.assertEqual(result, 'woke')
        calls = [c for c in self.calls() if c[:1] == ['stop'] or '--resume' in c]
        self.assertEqual(calls, [['stop', self.job], ['--resume', self.sid, '--bg', resume.CONTINUE_TEXT]])

    def test_working_state_idle_status_is_wakeable(self):
        self.set_agents([self.agent(pid=999999, state='working')])
        self.fake('stop_clears', '')
        with mock.patch.object(resume.os, 'kill', side_effect=ProcessLookupError):
            result, _ = resume.wake_one(self.person)
        self.assertEqual(result, 'woke')
        self.assertEqual(self.stop_calls(), [['stop', self.job]])
        self.assertEqual(len(self.resume_calls()), 1)

    def test_blocked_state_is_wakeable(self):
        # state=blocked 是一轮自然停在等人上（限额收尾就是这样），不是在等审批（那是 status=waiting）
        self.set_agents([self.agent(pid=999999, state='blocked')])
        self.fake('stop_clears', '')
        with mock.patch.object(resume.os, 'kill', side_effect=ProcessLookupError):
            result, _ = resume.wake_one(self.person)
        self.assertEqual(result, 'woke')
        self.assertEqual(self.stop_calls(), [['stop', self.job]])
        self.assertEqual(len(self.resume_calls()), 1)
        self.set_agents([self.agent(state='blocked')])
        self.reset_calls()
        result, _ = resume.wake_one(self.person)
        self.assertEqual(result, 'woke')
        self.assertEqual(self.stop_calls(), [])
        self.assertEqual(len(self.resume_calls()), 1)

    def test_busy_waiting_window_attached_skipped(self):
        cases = [
            ({'status': 'busy', 'pid': 999999}, None, None),
            ({'status': 'waiting', 'pid': 999999}, None, None),
            ({'kind': 'interactive', 'pid': 999999}, None, None),
            ({'pid': 999999}, '/x/claude attach %s\n' % self.job, None),
            ({'pid': 999999}, None, 1),
        ]
        for changes, ps, ps_rc in cases:
            with self.subTest(changes=changes, ps=ps, ps_rc=ps_rc):
                self.set_agents([self.agent(**changes)])
                self.reset_calls()
                self.drop_fake('ps.txt')
                self.drop_fake('ps_rc')
                if ps is not None:
                    self.fake('ps.txt', ps)
                if ps_rc is not None:
                    self.fake('ps_rc', str(ps_rc))
                result, _ = resume.wake_one(self.person)
                self.assertEqual(result, 'skip')
                self.assert_no_wake()

    def test_attached_session_stopped_then_woken_when_told_to(self):
        self.set_agents([self.agent(pid=999999)])
        self.fake('ps.txt', '/x/claude attach %s\n' % self.job)
        self.fake('stop_clears', '')
        with mock.patch.object(resume.os, 'kill', side_effect=ProcessLookupError):
            result, _ = resume.wake_one(self.person, even_attached=True)
        self.assertEqual(result, 'woke')
        calls = [c for c in self.calls() if c[:1] == ['stop'] or '--resume' in c]
        self.assertEqual(calls, [['stop', self.job], ['--resume', self.sid, '--bg', resume.CONTINUE_TEXT]])
        self.fake('ps_rc', '1')   # 查不到有没有人接着：说了也不叫
        self.reset_calls()
        result, _ = resume.wake_one(self.person, even_attached=True)
        self.assertEqual(result, 'skip')
        self.assert_no_wake()

    def test_dispatch_lock_held_skipped(self):
        lock = call._take_lock('部门', '名字')
        self.addCleanup(lock.close)
        result, _ = resume.wake_one(self.person)
        self.assertEqual(result, 'skip')
        self.assert_no_wake()

    def test_stop_never_settles_is_fail(self):
        self.set_agents([self.agent(pid=999999)])
        resume.STOP_WAIT = 0.3
        result, _ = resume.wake_one(self.person)
        self.assertEqual(result, 'fail')
        self.assertEqual(self.stop_calls(), [['stop', self.job]])
        self.assertEqual(self.resume_calls(), [])

    def test_original_pid_never_exits_is_fail(self):
        self.set_agents([self.agent(pid=999999)])
        self.fake('stop_clears', '')
        resume.PID_WAIT = 0.01
        with mock.patch.object(resume.os, 'kill', return_value=None):
            result, _ = resume.wake_one(self.person)
        self.assertEqual(result, 'fail')
        self.assertEqual(self.resume_calls(), [])

    def test_copy_started_repoints_roster(self):
        new_sid = 'ffff0000-0000-4000-8000-00000000ffff'
        new_agent = {'kind': 'background', 'status': 'idle', 'id': 'ffff0000',
                     'sessionId': new_sid, 'name': '部门-名字', 'pid': 12345}
        self.set_agents([self.agent(), new_agent])
        self.fake('bg_out', 'backgrounded · ffff0000')
        result, message = resume.wake_one(self.person)
        self.assertEqual(result, 'copy')
        self.assertIn('ffff0000', message)
        person = roster.by_id(roster.load(), 'p1')
        self.assertEqual(person['sid'], new_sid)
        self.assertEqual(person['old_sids'], [self.sid])

    def _change_under_lock(self, change):
        take_lock = call._take_lock

        def locked(dept, name):
            lock = take_lock(dept, name)
            roster.update(change)
            return lock

        with mock.patch.object(call, '_take_lock', side_effect=locked):
            result, message = resume.wake_one(self.person)
        self.assertEqual(result, 'skip', message)
        self.assert_no_wake()

    def test_roster_changed_while_waiting_for_lock_skipped(self):
        self._change_under_lock(lambda d: roster.set_session(d, 'p1', '部门-名字', 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'))

    def test_archived_while_waiting_for_lock_skipped(self):
        self._change_under_lock(lambda d: roster.archive(d, 'p1'))

    def test_dispatched_after_limit_skipped(self):
        self._change_under_lock(lambda d: roster.by_id(d, 'p1').update(expect_at=time.time()))

    def test_agents_query_failure_before_action_is_skip(self):
        self.fake('agents_rc', '1')
        result, _ = resume.wake_one(self.person)
        self.assertEqual(result, 'skip')
        self.assert_no_wake()
        self.drop_fake('agents_rc')   # 查询恢复：下一轮自动续接照叫，没被记成失败
        self.set_usage(0, time.time() + 3600)
        resume.run('auto')
        self.assertEqual(resume.load_state(time.time())['failed'], {})
        self.assertEqual(len(self.resume_calls()), 1)

    def test_agents_query_failure_while_polling_keeps_waiting(self):
        self.set_agents([self.agent(pid=999999)])
        self.fake('stop_clears', '')
        real = resume.ext.agents
        n = []

        def flaky(*a, **k):
            n.append(1)
            if len(n) == 2:   # 第一次是动手前查，第二次是 stop 之后第一次轮询
                raise resume.ext.ExtError('偶发')
            return real(*a, **k)

        with mock.patch.object(resume.ext, 'agents', side_effect=flaky), \
                mock.patch.object(resume.os, 'kill', side_effect=ProcessLookupError):
            result, _ = resume.wake_one(self.person)
        self.assertGreaterEqual(len(n), 2)   # 注入的 ExtError 真的触发过
        self.assertEqual(result, 'woke')
        self.assertEqual(len(self.resume_calls()), 1)

    def test_kill_permission_error_means_still_alive(self):
        self.set_agents([self.agent(pid=999999)])
        self.fake('stop_clears', '')
        resume.PID_WAIT = 0.01
        with mock.patch.object(resume.os, 'kill', side_effect=PermissionError) as kill:
            result, _ = resume.wake_one(self.person)
        self.assertGreater(kill.call_count, 1)   # 一直等到截止时间，不是立刻失败
        self.assertEqual(result, 'fail')
        self.assertEqual(self.resume_calls(), [])

    def test_copy_without_sid_keeps_name_and_retires_old_sid(self):
        self.set_agents([self.agent()])   # 新那份不在 agents 里：查不到新会话 ID
        self.fake('bg_out', 'backgrounded · ffff0000')
        result, message = resume.wake_one(self.person)
        self.assertEqual(result, 'copy')
        self.assertIn('只记了名字', message)
        person = roster.by_id(roster.load(), 'p1')
        self.assertNotIn('sid', person)
        self.assertEqual(person['session'], '部门-名字')
        self.assertEqual(person['old_sids'], [self.sid])
        code, lines = resume.run('list')
        self.assertEqual(lines, ['没有卡在额度上的会话。'])

    def test_waiting_status_message(self):
        self.set_agents([self.agent(pid=999999, status='waiting')])
        result, message = resume.wake_one(self.person)
        self.assertEqual((result, message), ('skip', '会话在等批准'))
        self.assert_no_wake()

    def test_rechecks_under_lock(self):
        take_lock = call._take_lock

        def locked(dept, name):
            lock = take_lock(dept, name)
            with open(self.transcript_path(), 'a', encoding='utf-8') as transcript:
                transcript.write(json.dumps({'type': 'user', 'message': {'content': '继续'}}) + '\n')
            return lock

        with mock.patch.object(call, '_take_lock', side_effect=locked):
            result, message = resume.wake_one(self.person)
        self.assertEqual(result, 'skip')
        self.assertIn('已经有人接着了', message)
        self.assert_no_wake()


class Run(_WakeCase):
    def test_auto_waits_until_quota_ready(self):
        self.set_usage(100, time.time() + 3600)
        code, _ = resume.run('auto')
        self.assertEqual(code, 0)
        self.assertEqual(self.resume_calls(), [])
        self.set_usage(100, time.time() - 1)
        code, _ = resume.run('auto')
        self.assertEqual(code, 0)
        self.assertEqual(len(self.resume_calls()), 1)

    def test_auto_does_not_wake_the_same_person_again_within_cooldown(self):
        # 12-04：报错写法认不出时，叫醒的新会话马上又到限，每分钟另起一份新会话
        self.set_usage(100, time.time() - 1)
        resume.run('auto')
        self.assertEqual(len(self.resume_calls()), 1)
        self.write_transcript([hard("You've hit your 5-hour limit", u='h2')])   # 又一次到限，写法读不出恢复时刻
        resume.run('auto')
        self.assertEqual(len(self.resume_calls()), 1)
        code, _ = resume.run('now')   # 手动续接照叫
        self.assertEqual(len(self.resume_calls()), 2)

    def _hard_resetting_at(self, ts):
        clock = datetime.fromtimestamp(ts, ZoneInfo('Asia/Shanghai')).strftime('%I:%M%p').lstrip('0').lower()
        return hard("You've hit your 5-hour limit · resets %s (Asia/Shanghai)" % clock)

    def test_auto_waits_for_the_reset_time_named_in_the_error(self):
        # 11-26某员工：报错写着 00:20 恢复，额度文件却显示没满，23:51 被白白停掉再叫了一次
        self.set_usage(50, time.time() + 3600)   # 文件说没满：只看文件就会放行
        self.write_transcript([self._hard_resetting_at(time.time() + 1800)])
        code, _ = resume.run('auto')
        self.assertEqual(code, 0)
        self.assert_no_wake()
        self.write_transcript([self._hard_resetting_at(time.time() - 300)])   # 到限在 10 分钟前，恢复时刻已经过了
        code, _ = resume.run('auto')
        self.assertEqual(code, 0)
        self.assertEqual(len(self.resume_calls()), 1)

    def attach(self):
        self.fake('ps.txt', '/x/claude attach %s\n' % self.job)   # 他打开过的那一页一直接着窗口

    def test_auto_wakes_attached_session_once_the_named_reset_time_passed(self):
        # 11-27：五个 leader 的页都接着窗口，卡在额度上时自动续接一个都叫不了，只能等老板自己去每页说话
        self.attach()
        self.set_usage(50, time.time() + 3600)
        self.write_transcript([self._hard_resetting_at(time.time() - 300)])
        code, _ = resume.run('auto')
        self.assertEqual(code, 0)
        self.assertEqual(len(self.resume_calls()), 1)

    def test_auto_wakes_attached_wrap_up_once_its_window_has_reset(self):
        self.attach()
        self.set_usage(50, time.time() + 3000)    # 软到限没写恢复时刻：文件里它那个 5 小时窗口还没翻篇，文件说没满也不动他开着的页
        code, _ = resume.run('auto')
        self.assertEqual(code, 0)
        self.assert_no_wake()
        self.set_usage(100, time.time() - 1)      # 窗口翻篇了
        code, _ = resume.run('auto')
        self.assertEqual(code, 0)
        self.assertEqual(len(self.resume_calls()), 1)

    def test_auto_leaves_attached_session_alone_without_a_trustworthy_time(self):
        self.attach()
        self.set_usage(5, time.time() + 6 * 3600)   # 文件里是别的窗口的数（比如换了账号）：软到限按到限后满 5 小时算，现在才 10 分钟
        code, _ = resume.run('auto')
        self.assertEqual(code, 0)
        self.assert_no_wake()

    def test_auto_wakes_attached_wrap_up_once_the_file_shows_a_later_window(self):
        # 12-01 某部门 leader：12:34 软到限，12:50 窗口翻篇后别的会话先用了额度，文件里成了 17:50 重置的新窗口；
        # 按「到限后满 5 小时」要空等到 17:34，其实新窗口开始时到限那个窗口就已经翻篇了
        self.attach()
        self.set_usage(5, time.time() + resume.FIVE_HOURS - 60)   # 新窗口 1 分钟前才开始，晚于 10 分钟前的到限
        code, _ = resume.run('auto')
        self.assertEqual(code, 0)
        self.assertEqual(len(self.resume_calls()), 1)

    def test_auto_attached_wrap_up_stays_put_while_the_later_window_is_full(self):
        self.attach()
        self.set_usage(100, time.time() + resume.FIVE_HOURS - 60)   # 新窗口又满了：叫起来也干不了，不动他开着的页
        code, _ = resume.run('auto')
        self.assertEqual(code, 0)
        self.assert_no_wake()

    def test_auto_attached_weekly_event_waits_for_future_dated_reset(self):
        self.attach()
        self.set_usage(5, time.time() + 6 * 3600)
        reset = time.time() + 2 * 86400
        self.write_transcript([hard(weekly_text(reset))])
        code, _ = resume.run('auto')
        self.assertEqual(code, 0)
        self.assert_no_wake()

    def test_auto_attached_weekly_event_wakes_after_dated_reset(self):
        self.attach()
        self.set_usage(5, time.time() + 6 * 3600)
        reset = self.event_ts + 300
        self.write_transcript([hard(weekly_text(reset))])
        code, _ = resume.run('auto')
        self.assertEqual(code, 0)
        self.assertEqual(len(self.resume_calls()), 1)

    def test_org_switch_bypasses_stale_hot_quota_and_only_wakes_once(self):
        self.set_usage(100, time.time() + 3600)
        self.write_transcript([self._hard_resetting_at(time.time() + 1800)])
        self.observe_switch(time.time() - 1)
        code, _ = resume.run('auto')
        self.assertEqual(code, 0)
        self.assertEqual(len(self.resume_calls()), 1)
        resume.run('auto')
        self.assertEqual(len(self.resume_calls()), 1)

    def test_org_switch_attached_session_waits_120_seconds_then_wakes(self):
        self.attach()
        self.set_usage(100, time.time() + 3600)
        self.observe_switch(time.time())
        code, _ = resume.run('auto')
        self.assertEqual(code, 0)
        self.assert_no_wake()
        state = org.cached()
        state['switched_at'] = time.time() - 121
        paths.org_state_file().write_text(json.dumps(state), encoding='utf-8')
        code, _ = resume.run('auto')
        self.assertEqual(code, 0)
        self.assertEqual(len(self.resume_calls()), 1)
        resume.run('auto')
        self.assertEqual(len(self.resume_calls()), 1)

    def test_event_after_org_switch_still_uses_quota_gate(self):
        self.observe_switch(time.time() - 900)
        self.event_ts = time.time() - 600
        self.write_transcript([wrap()])
        self.set_usage(100, time.time() + 3600)
        code, _ = resume.run('auto')
        self.assertEqual(code, 0)
        self.assert_no_wake()
        self.set_usage(100, time.time() - 1)
        resume.run('auto')
        self.assertEqual(len(self.resume_calls()), 1)

    def test_auto_observes_org_before_pending_empty_early_return(self):
        self.write_transcript([{'type': 'user', 'message': {'content': '继续'}}])
        self.set_org('old')
        org.observe(time.time() - 100, render.read_limits())
        self.set_org('new')
        code, lines = resume.run('auto')
        self.assertEqual((code, lines), (0, []))
        self.assertEqual(org.cached()['uuid'], 'new')
        self.assertIsNotNone(org.cached()['switched_at'])

    def test_now_wakes_attached_session(self):
        self.attach()
        code, lines = resume.run('now')
        self.assertEqual((code, lines), (0, ['「部门 · 名字」：叫醒了，接着干']))
        self.assertEqual(len(self.resume_calls()), 1)

    def test_now_ignores_quota(self):
        self.set_usage(100, time.time() + 3600)
        code, lines = resume.run('now')
        self.assertEqual(code, 0)
        self.assertEqual(lines, ['「部门 · 名字」：叫醒了，接着干'])
        self.assertEqual(len(self.resume_calls()), 1)

    def test_auto_wakes_connection_error_once_network_is_back(self):
        # 12-07：断网一个多小时，恢复后没人自动叫，某部门 leader 和卧推白停到我手动去叫
        self.write_transcript([net()])
        with mock.patch.object(resume, 'net_up', return_value=False, create=True):
            code, _ = resume.run('auto')
        self.assertEqual(code, 0)
        self.assert_no_wake()
        with mock.patch.object(resume, 'net_up', return_value=True, create=True):
            code, _ = resume.run('auto')
        self.assertEqual(code, 0)
        self.assertEqual(self.resume_calls(), [['--resume', self.sid, '--bg', resume.NET_TEXT]])

    def test_auto_rewakes_connection_error_only_after_its_short_cooldown(self):
        # 网络时通时断时，叫起来两分钟又撞上：5 分钟内不再叫，过了就叫（不等额度那个半小时）
        self.write_transcript([net()])
        with mock.patch.object(resume, 'net_up', return_value=True, create=True):
            resume.run('auto')
            self.assertEqual(len(self.resume_calls()), 1)
            self.write_transcript([net(u='n2')])
            resume.run('auto')
            self.assertEqual(len(self.resume_calls()), 1)
            state = resume.load_state(time.time())
            state['woken']['p1'] = time.time() - resume.NET_COOLDOWN - 1
            resume.save_state(state)
            resume.run('auto')
            self.assertEqual(len(self.resume_calls()), 2)

    def _age_last_wake(self, seconds):
        state = resume.load_state(time.time())
        state['woken']['p1'] = time.time() - seconds
        resume.save_state(state)

    def test_auto_backs_off_when_connection_error_keeps_coming_back(self):
        # 探测说通了、叫起来却次次又撞上（12-07 那种 IPv4 通、IPv6 一连就被拒）：间隔一次比一次长，不是没完没了每 5 分钟一叫
        with mock.patch.object(resume, 'net_up', return_value=True):
            self.write_transcript([net(u='n1')])
            resume.run('auto')
            self.assertEqual(len(self.resume_calls()), 1)
            self.write_transcript([net(u='n2')])
            self._age_last_wake(resume.NET_COOLDOWN + 1)       # 第一次重叫：等 5 分钟
            resume.run('auto')
            self.assertEqual(len(self.resume_calls()), 2)
            self.write_transcript([net(u='n3')])
            self._age_last_wake(resume.NET_COOLDOWN + 1)       # 第二次重叫：5 分钟不够
            resume.run('auto')
            self.assertEqual(len(self.resume_calls()), 2)
            self._age_last_wake(2 * resume.NET_COOLDOWN + 1)   # 要等 10 分钟
            resume.run('auto')
            self.assertEqual(len(self.resume_calls()), 3)

    def test_backoff_starts_over_after_a_long_quiet_spell(self):
        with mock.patch.object(resume, 'net_up', return_value=True):
            for u in ('n1', 'n2', 'n3'):
                self.write_transcript([net(u=u)])
                self._age_last_wake(2 * resume.NET_COOLDOWN + 1) if u != 'n1' else None
                resume.run('auto')
            self.assertEqual(len(self.resume_calls()), 3)
            self.write_transcript([net(u='n4')])
            self._age_last_wake(resume.NET_STREAK_RESET + 1)   # 半天没再断：下一次断网从头算
            resume.run('auto')
            self.assertEqual(len(self.resume_calls()), 4)
            self.write_transcript([net(u='n5')])
            self._age_last_wake(resume.NET_COOLDOWN + 1)
            resume.run('auto')
            self.assertEqual(len(self.resume_calls()), 5)

    def test_auto_wake_that_fails_still_starts_the_cooldown(self):
        # 叫醒命令报了失败、其实会话已经起来又撞上断网（记录里是新的一条报错）：下一分钟不能马上再叫，否则就是 12-04 那种每分钟一叫
        self.write_transcript([net(u='n1')])
        self.fake('bg_out', '输出变了')
        with mock.patch.object(resume, 'net_up', return_value=True):
            code, _ = resume.run('auto')
            self.assertEqual(code, 1)
            self.assertEqual(len(self.resume_calls()), 1)
            self.write_transcript([net(u='n2')])
            resume.run('auto')
            self.assertEqual(len(self.resume_calls()), 1)

    def test_quota_wake_ends_the_connection_backoff(self):
        # 中间因为额度被叫起来过：额度提示是接口回的，说明它连上过，翻倍的间隔到此为止，下一次断网从 5 分钟算
        with mock.patch.object(resume, 'net_up', return_value=True):
            for u in ('n1', 'n2', 'n3'):
                self.write_transcript([net(u=u)])
                self._age_last_wake(2 * resume.NET_COOLDOWN + 1) if u != 'n1' else None
                resume.run('auto')
            self.assertEqual(len(self.resume_calls()), 3)
            self.write_transcript([wrap(u='w2')])
            self._age_last_wake(resume.WAKE_COOLDOWN + 1)
            self.set_usage(100, time.time() - 1)
            resume.run('auto')
            self.assertEqual(len(self.resume_calls()), 4)
            self.write_transcript([net(u='n4')])
            self._age_last_wake(resume.NET_COOLDOWN + 1)
            resume.run('auto')
            self.assertEqual(len(self.resume_calls()), 5)

    def test_auto_leaves_attached_page_alone_right_after_a_connection_error(self):
        self.fake('ps.txt', '/x/claude attach %s\n' % self.job)   # 他打开过的那一页一直接着窗口
        self.event_ts = time.time() - 60
        self.write_transcript([net()])
        with mock.patch.object(resume, 'net_up', return_value=True, create=True):
            resume.run('auto')
            self.assert_no_wake()                                  # 刚断：他可能正在那页，自己会重试
            self.event_ts = time.time() - resume.NET_COOLDOWN - 60
            self.write_transcript([net()])
            resume.run('auto')
            self.assertEqual(len(self.resume_calls()), 1)

    def test_stale_connection_error_is_never_woken(self):
        # 几天前断在连接报错上、之后没人管的会话：这条规则上线时不能被一起叫起来
        self.event_ts = time.time() - resume.NET_MAX_AGE - 60
        self.write_transcript([net()])
        with mock.patch.object(resume, 'net_up', return_value=True, create=True):
            resume.run('auto')
            resume.run('now')
        self.assert_no_wake()

    def test_quota_events_never_probe_the_network(self):
        self.set_usage(100, time.time() - 1)
        with mock.patch.object(resume, 'net_up', side_effect=AssertionError('额度到限不该去探网络'), create=True):
            resume.run('auto')
        self.assertEqual(self.resume_calls(), [['--resume', self.sid, '--bg', resume.CONTINUE_TEXT]])

    def test_list_says_connection_error(self):
        self.write_transcript([net()])
        code, lines = resume.run('list')
        self.assertEqual(code, 0)
        self.assertIn('断线于', '\n'.join(lines))
        self.assertNotIn('到限于', '\n'.join(lines))
        self.assert_no_wake()

    def test_list_never_wakes(self):
        code, lines = resume.run('list')
        self.assertEqual(code, 0)
        self.assertIn('部门 · 名字', '\n'.join(lines))
        self.assertIn(time.strftime('%Y-%m-%d %H:%M', time.localtime(self.event_ts)), '\n'.join(lines))
        self.assert_no_wake()
        self.write_transcript([{'type': 'user', 'message': {'content': '继续'}}])
        code, lines = resume.run('list')
        self.assertEqual((code, lines), (0, ['没有卡在额度上的会话。']))

    def test_list_marks_long_history_and_never_treats_unknown_as_short(self):
        usage = {'type': 'assistant', 'message': {'model': 'claude', 'usage': {
            'input_tokens': 744584, 'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0}}}
        self.write_transcript([usage, wrap()])
        code, lines = resume.run('list')
        self.assertEqual(code, 0)
        self.assertIn('历史很长（约 74 万），切组织后第一次叫醒很贵，可以先换班', lines[0])
        usage['message']['usage']['input_tokens'] = call.WAKE_LIMIT
        self.write_transcript([usage, wrap()])
        _, lines = resume.run('list')
        self.assertNotIn('历史很长', lines[0])
        self.assertNotIn('历史长度读不出', lines[0])
        self.write_transcript([wrap()])
        _, lines = resume.run('list')
        self.assertIn('历史长度读不出', lines[0])

    def test_failed_event_not_retried_by_auto_but_by_now(self):
        self.set_usage(0, time.time() + 3600)
        self.fake('bg_out', '输出变了')
        code, _ = resume.run('now')
        self.assertEqual(code, 1)
        state = resume.load_state(time.time())
        self.assertEqual(state['failed'], {self.sid: 'w1'})
        self.reset_calls()
        code, _ = resume.run('auto')
        self.assertEqual(code, 0)
        self.assertEqual(self.resume_calls(), [])
        code, _ = resume.run('now')
        self.assertEqual(code, 1)
        self.assertEqual(len(self.resume_calls()), 1)

    def test_same_event_auto_woken_only_once(self):
        self.set_usage(0, time.time() + 3600)
        resume.run('auto')
        self.assertEqual(len(self.resume_calls()), 1)
        self.assertEqual(resume.load_state(time.time())['done'], {self.sid: 'w1'})
        resume.run('auto')   # 对话记录没变（假 claude 不写）：不再叫
        self.assertEqual(len(self.resume_calls()), 1)
        resume.run('now')    # 手动可以再叫
        self.assertEqual(len(self.resume_calls()), 2)

    def test_second_run_while_locked(self):
        with open(str(paths.cache_dir() / 'resume.lock'), 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            for mode in ('now', 'auto'):
                code, lines = resume.run(mode)
                self.assertEqual(code, 1)
                self.assertIn('另一个续接正在跑', '\n'.join(lines))
        self.assert_no_wake()

    def test_list_while_locked_still_lists_without_writing(self):
        # 12-01：自动续接正在叫人时 `续接 --list` 只回一句「另一个续接正在跑」，容易被当成「没有卡着的」
        before = resume._state_file().read_bytes()
        with open(str(paths.cache_dir() / 'resume.lock'), 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            code, lines = resume.run('list')
            self.assertEqual(code, 0)
            self.assertIn('名字', lines[0])
            self.assertIn('另一个续接正在跑', lines[-1])
            self.assertEqual(resume._state_file().read_bytes(), before)   # 没拿到锁：只看，不写状态
            self.assertEqual(resume.run('now')[0], 1)   # 看完那把锁还在别人手里
            resume._state_file().unlink()   # 状态文件读不了时也不替正在跑的那个重建
            code, lines = resume.run('list')
            self.assertEqual(code, 0)
            self.assertFalse(resume._state_file().exists())
        self.assert_no_wake()

    def test_log_written(self):
        code, _ = resume.run('now')
        self.assertEqual(code, 0)
        lines = (paths.cache_dir() / 'resume.log').read_text(encoding='utf-8').splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn('名字', lines[0])
        self.assertIn('叫醒', lines[0])
        self.assertRegex(lines[0], r'^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} ')

    def test_cli_resume_alias(self):
        exe = str(paths.repo() / 'bin' / 'superclaude')

        def go(*args):
            return subprocess.run([exe] + list(args), capture_output=True, text=True, env=os.environ)

        for command in ('续接', 'resume'):
            with self.subTest(command=command):
                result = go(command, '--list')
                self.assertEqual(result.returncode, 0)
                self.assertIn('部门 · 名字', result.stdout)
        self.assert_no_wake()
        result = go('续接')
        self.assertEqual(result.returncode, 0)
        self.assertIn('叫醒了', result.stdout)
        result = go('resume', '--auto')
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, '')
        result = go('续接', '--不认识')
        self.assertEqual(result.returncode, 2)
        self.assertIn('superclaude 续接 [--list]', result.stdout)

    def test_b18_broken_roster_and_unwritable_log_report_reason_without_traceback_and_save_state(self):
        exe = str(paths.repo() / 'bin' / 'superclaude')
        self.set_usage(0, time.time() + 3600)
        # 1. resume.log 写不了（例如变成目录）：前台打一行原因、不打 traceback；后台模式照样叫完并 save_state
        (paths.cache_dir() / 'resume.log').mkdir(parents=True, exist_ok=True)
        r_auto = subprocess.run([exe, '续接', '--auto'], capture_output=True, text=True, env=os.environ)
        self.assertEqual(r_auto.returncode, 0, r_auto.stderr)
        self.assertNotIn('Traceback', r_auto.stderr)
        self.assertEqual(resume.load_state(time.time())['done'], {self.sid: 'w1'})

        self.write_transcript([wrap(u='w2')])
        r_now = subprocess.run([exe, '续接'], capture_output=True, text=True, env=os.environ)
        self.assertEqual(r_now.returncode, 0, r_now.stderr)
        self.assertNotIn('Traceback', r_now.stderr)
        self.assertIn('续接日志写不了', r_now.stdout)
        self.assertEqual(resume.load_state(time.time())['done'].get(self.sid), 'w2')

        # 2. 花名册读不了：前台打一行原因、不打 traceback；后台照样 save_state
        resume._state_file().unlink()
        paths.roster_file().write_text('{坏的', encoding='utf-8')
        for args in (['续接'], ['续接', '--list'], ['续接', '--auto']):
            r_bad = subprocess.run([exe] + args, capture_output=True, text=True, env=os.environ)
            self.assertEqual(r_bad.returncode, 1)
            self.assertNotIn('Traceback', r_bad.stderr)
            if '--auto' not in args:
                self.assertEqual(len(r_bad.stdout.strip().splitlines()), 1)
                self.assertIn('花名册', r_bad.stdout)
        self.assertTrue(resume._state_file().exists())


class MaybeStart(Case):
    def setUp(self):
        super().setUp()
        os.environ['COMPANY_RESUME'] = '/bin/sh -c \'echo x >> "$FAKE_DIR/resume_ran"\''

    def test_maybe_start_spawns_once_per_interval(self):
        now = time.time()
        self.assertTrue(resume.maybe_start(now=now))
        self.assertFalse(resume.maybe_start(now=now + 30))
        self.assertTrue(resume.maybe_start(now=now + 61))
        path = self.fakedir / 'resume_ran'
        for _ in range(50):
            if path.exists() and len(path.read_text(encoding='utf-8').splitlines()) == 2:
                break
            time.sleep(0.1)
        self.assertEqual(path.read_text(encoding='utf-8').splitlines(), ['x', 'x'])

    def test_maybe_start_lock_busy_skips(self):
        path = paths.cache_dir() / 'resume-start.lock'
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(str(path), 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertFalse(resume.maybe_start(now=time.time()))
        self.assertFalse((self.fakedir / 'resume_ran').exists())

    def test_b19_future_timestamps_do_not_block_resume(self):
        now = 100000.0
        with mock.patch.object(resume.ext, 'start_detached', return_value=True) as start:
            self.assertTrue(resume.maybe_start(now=now + 3600))
            self.assertTrue(resume.maybe_start(now=now))
        self.assertEqual(start.call_count, 2)
        # resume.run 未来 woken 时间戳（时钟回拨）不应永久压住自动续接
        r_case = Run('test_log_written')
        r_case.setUp()
        self.addCleanup(r_case.tearDown)
        r_case.set_usage(0, time.time() + 3600)
        st = resume.load_state(time.time())
        st['woken'] = {'p1': time.time() + 7200}
        resume.save_state(st)
        resume.run('auto')
        self.assertEqual(len(r_case.resume_calls()), 1)
        # wake_one 未来 switched_at（时钟回拨）不应永久按「刚切组织」跳过
        r_case.reset_calls()
        r_case.write_transcript([wrap(u='w_future')])
        r_case.fake('ps.txt', '/x/claude attach %s\n' % r_case.job)
        res, _ = resume.wake_one(roster.by_id(roster.load(), 'p1'), even_attached=True, switched_at=time.time() + 7200)
        self.assertEqual(res, 'woke')
