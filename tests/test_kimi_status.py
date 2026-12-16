import json
from datetime import datetime, timezone
from unittest import mock

from company import paths, status
from tests.helpers import Case

SID = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
T0 = '2026-11-25T10:00:00.000Z'
TS0 = datetime(2026, 11, 25, 10, 0, tzinfo=timezone.utc).timestamp()


class TestKimiStatus(Case):
    def test_parse_ignores_non_object_rows(self):
        snap = status._parse([None, [], 'row', {'sessionId': SID, 'kind': 'background'}])
        self.assertEqual(len(snap['all']), 1)
        self.assertEqual(list(snap['by_sid']), [SID])

    def test_parse_prefers_live_row_when_dead_duplicate_comes_later(self):
        rows = [
            {'sessionId': SID, 'id': 'live', 'pid': 123, 'kind': 'background'},
            {'sessionId': SID, 'id': 'dead', 'kind': 'background'},
        ]
        self.assertEqual(status._parse(rows)['by_sid'][SID]['job'], 'live')

    def test_report_at_exact_grace_threshold_is_not_late(self):
        person = {'sid': SID, 'expect_at': 100.0}
        snap = {'by_sid': {}, 'helpers': [], 'assists': []}
        with mock.patch.object(status.time, 'time', return_value=100.0 + status.REPORT_GRACE), \
                mock.patch.object(status, 'limit_cached', return_value=None):
            self.assertEqual(status.of(person, snap, None), ('off', '没开'))

    def test_report_with_mtime_equal_to_dispatch_is_current(self):
        person = {'sid': SID, 'expect_at': 100.0}
        report = {'state': '做完了', 'ok': True, 'body': '', 'mtime': 100.0, 'path': None}
        snap = {'by_sid': {}, 'helpers': [], 'assists': []}
        with mock.patch.object(status.time, 'time', return_value=100.0 + status.REPORT_GRACE + 1), \
                mock.patch.object(status, 'limit_cached', return_value=None):
            self.assertEqual(status.of(person, snap, report), ('report', '做完了'))

    def test_handoff_hint_is_not_added_at_exact_token_threshold(self):
        person = {'sid': SID}
        snap = {'by_sid': {SID: {'alive': True}}, 'helpers': [], 'assists': []}
        with mock.patch.object(status, 'limit_cached', return_value=None), \
                mock.patch.object(status, 'ctx_cached', return_value=status.HANDOFF_AT):
            self.assertEqual(status.of(person, snap, None), ('idle', '空闲'))

    def test_context_cache_forgets_file_that_disappears(self):
        directory = paths.projects_dir() / '-Users-someone'
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / (SID + '.jsonl')
        path.write_text(json.dumps({'type': 'assistant', 'message': {'usage': {
            'input_tokens': 1, 'cache_read_input_tokens': 2, 'cache_creation_input_tokens': 3}}}) + '\n', encoding='utf-8')
        self.addCleanup(status._ctx.pop, SID, None)
        self.assertEqual(status.ctx_cached(SID), 6)
        path.unlink()
        self.assertIsNone(status.ctx_cached(SID))

    def test_last_active_skips_malformed_latest_record(self):
        directory = paths.projects_dir() / '-Users-someone'
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / (SID + '.jsonl')
        path.write_text(json.dumps({'timestamp': T0}) + '\n' + json.dumps({'timestamp': []}) + '\n', encoding='utf-8')
        self.assertEqual(status.last_active(SID), TS0)
