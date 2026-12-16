import json
import time
from datetime import datetime, timedelta, timezone
from unittest import mock

from company import paths, resume, roster
from tests.helpers import Case

T0 = '2026-11-25T10:00:00.000Z'
TS0 = datetime(2026, 11, 25, 10, 0, tzinfo=timezone.utc).timestamp()
SHANGHAI = timezone(timedelta(hours=8))


def wrap(uuid='w1'):
    return {'type': 'user', 'isMeta': True, 'usageLimitNote': 'wrap_up', 'uuid': uuid, 'timestamp': T0,
            'message': {'role': 'user', 'content': 'wrap up'}}


def hard(uuid='h1', text="You've hit your 5-hour limit · resets 7:20pm (Asia/Shanghai)"):
    return {'type': 'assistant', 'isApiErrorMessage': True, 'error': 'rate_limit', 'uuid': uuid, 'timestamp': T0,
            'message': {'content': [{'type': 'text', 'text': text}]}}


def net(uuid='n1'):
    return {'type': 'assistant', 'isApiErrorMessage': True, 'error': 'server_error', 'uuid': uuid, 'timestamp': T0,
            'message': {'model': '<synthetic>', 'content': [{'type': 'text',
                        'text': 'API Error: Connection refused — a firewall or proxy may be blocking it (ECONNREFUSED)'}],
                        'stop_reason': 'stop_sequence'}}


def real_reply():
    return {'type': 'assistant', 'message': {'model': 'claude-fable-5-2',
            'content': [{'type': 'text', 'text': 'ok'}]}}


class TestKimiResumeEvents(Case):
    def write(self, records, raw_tail=''):
        directory = self.tmp / 'projects' / 'any'
        directory.mkdir(parents=True, exist_ok=True)
        (directory / 's1.jsonl').write_text(
            ''.join(json.dumps(record) + '\n' for record in records) + raw_tail, encoding='utf-8')

    def test_empty_transcript_has_no_pending_event(self):
        self.write([])
        self.assertIsNone(resume.limit_event('s1'))

    def test_malformed_record_does_not_hide_earlier_connection_error(self):
        self.write([net()], raw_tail='{"type":"assistant","message":[]}\n')
        self.assertEqual(resume.limit_event('s1')['uuid'], 'n1')

    def test_connection_error_after_quota_event_becomes_pending_event(self):
        self.write([hard(), net()])
        event = resume.limit_event('s1')
        self.assertEqual((event['kind'], event['uuid']), ('net', 'n1'))

    def test_quota_event_after_connection_error_becomes_pending_event(self):
        self.write([net(), hard()])
        event = resume.limit_event('s1')
        self.assertEqual((event['kind'], event['uuid']), ('hard', 'h1'))

    def test_real_reply_before_latest_connection_error_does_not_clear_it(self):
        self.write([hard(), real_reply(), net()])
        self.assertEqual(resume.limit_event('s1')['uuid'], 'n1')

    def test_real_reply_before_latest_quota_event_does_not_clear_it(self):
        self.write([net(), real_reply(), hard()])
        self.assertEqual(resume.limit_event('s1')['uuid'], 'h1')

    def test_real_reply_after_mixed_events_clears_them(self):
        self.write([hard(), net(), real_reply()])
        self.assertIsNone(resume.limit_event('s1'))

    def test_wrap_up_after_connection_error_is_the_pending_event(self):
        self.write([net(), wrap()])
        self.assertEqual(resume.limit_event('s1')['kind'], 'wrap_up')

    def test_pending_includes_connection_error_at_exact_max_age(self):
        event = {'uuid': 'n1', 'ts': 1000.0, 'kind': 'net', 'reset': None}
        doc = {'depts': [], 'people': [{'id': 'p1', 'name': '名字', 'sid': 's1'}]}
        state = {'since': 0, 'failed': {}, 'done': {}}
        with mock.patch.object(resume, 'limit_event', return_value=event):
            items = resume.pending(doc, state, False, now=1000.0 + resume.NET_MAX_AGE)
        self.assertEqual([person['id'] for person, _ in items], ['p1'])

    def test_reset_at_exact_five_hour_limit_is_accepted(self):
        text = "You've hit your 5-hour limit · resets 11pm (Asia/Shanghai)"
        self.assertEqual(resume._reset_ts(text, TS0), TS0 + resume.FIVE_HOURS)

    def test_dated_reset_at_exact_eight_day_limit_is_accepted(self):
        event = datetime(2026, 12, 1, 0, 0, tzinfo=SHANGHAI).timestamp()
        reset = datetime.fromtimestamp(event + 8 * 86400, SHANGHAI)
        text = "You've hit your weekly limit · resets %s at %s (Asia/Shanghai)" % (
            reset.strftime('%b %-d'), reset.strftime('%I:%M%p').lstrip('0').lower())
        self.assertEqual(resume._dated_reset_ts(text, event), reset.timestamp())

    def test_hot_percentage_at_exact_threshold_blocks_quota(self):
        now = 1_000_000.0
        limits = {'age': now - 1, 'five': (resume.HOT, now + 60), 'week': (0, now + 3600)}
        self.assertFalse(resume.quota_ready(now - 600, limits, now))

    def test_missing_quota_at_exact_five_hours_is_ready(self):
        now = 1_000_000.0
        self.assertTrue(resume.quota_ready(now - resume.FIVE_HOURS, {'age': None}, now))

    def test_successful_network_probe_closes_socket(self):
        connection = mock.Mock()
        with mock.patch.object(resume.socket, 'create_connection', return_value=connection) as connect:
            self.assertTrue(resume.net_up())
        connect.assert_called_once_with(('api.anthropic.com', 443), timeout=5)
        connection.close.assert_called_once_with()

    def test_failed_network_probe_returns_false(self):
        with mock.patch.object(resume.socket, 'create_connection', side_effect=OSError('offline')):
            self.assertFalse(resume.net_up())


class TestKimiResumeRun(Case):
    def setUp(self):
        super().setUp()
        self.now = 1_800_000_000.0
        self.people = [
            {'id': 'p1', 'dept': '部门', 'name': '甲', 'role': 'leader', 'engine': 'Claude',
             'session': '部门-甲', 'sid': 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'},
            {'id': 'p2', 'dept': '部门', 'name': '乙', 'role': 'staff', 'engine': 'Claude',
             'session': '部门-乙', 'sid': 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'},
        ]
        paths.roster_file().parent.mkdir(parents=True, exist_ok=True)
        paths.roster_file().write_text(json.dumps(
            {'version': 1, 'depts': [{'name': '部门'}], 'people': self.people}), encoding='utf-8')
        resume.save_state({'since': 0, 'failed': {}, 'done': {}})
        self.limits = {'age': 1, 'five': (0, self.now + 3600),
                       'week': (0, self.now + 86400)}

    def event(self, kind, uuid):
        event = {'uuid': uuid, 'ts': self.now - 600, 'kind': kind, 'reset': None}
        if kind == 'hard':
            event['text'] = "You've hit your 5-hour limit"
        return event

    def run_auto(self, items, network=True):
        pairs = [(self.people[index], event) for index, event in items]
        with mock.patch.object(resume, 'pending', return_value=pairs), \
                mock.patch.object(resume.org, 'observe', return_value={}), \
                mock.patch.object(resume.decide, 'deliver', return_value=[]), \
                mock.patch.object(resume.render, 'read_limits', return_value=self.limits), \
                mock.patch.object(resume, 'net_up', return_value=network) as probe, \
                mock.patch.object(resume, 'wake_one', return_value=('woke', '叫醒了')) as wake, \
                mock.patch.object(resume.time, 'time', return_value=self.now):
            code, lines = resume.run('auto')
        return code, lines, probe, wake

    def test_network_outage_does_not_block_ready_quota_event(self):
        code, _, probe, wake = self.run_auto([
            (0, self.event('net', 'n1')), (1, self.event('hard', 'h1'))], network=False)
        self.assertEqual(code, 0)
        probe.assert_called_once_with()
        self.assertEqual([call.args[0]['id'] for call in wake.call_args_list], ['p2'])

    def test_connection_event_ignores_full_quota(self):
        self.limits['five'] = (100, self.now + 3600)
        code, _, _, wake = self.run_auto([(0, self.event('net', 'n1'))])
        self.assertEqual(code, 0)
        wake.assert_called_once()

    def test_multiple_connection_events_share_one_network_probe(self):
        code, _, probe, wake = self.run_auto([
            (0, self.event('net', 'n1')), (1, self.event('net', 'n2'))])
        self.assertEqual(code, 0)
        self.assertEqual(probe.call_count, 1)
        self.assertEqual(wake.call_count, 2)

    def test_connection_event_at_exact_attached_delay_allows_stop_and_wake(self):
        event = self.event('net', 'n1')
        event['ts'] = self.now - resume.NET_COOLDOWN
        code, _, _, wake = self.run_auto([(0, event)])
        self.assertEqual(code, 0)
        self.assertIs(wake.call_args.args[1], True)

    def test_unknown_mode_is_rejected_before_touching_lock(self):
        with self.assertRaisesRegex(ValueError, '续接模式不认识'):
            resume.run('unknown')
