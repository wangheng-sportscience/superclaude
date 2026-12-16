import json

from company import moved, paths, roster
from tests.helpers import Case

OLD_A = 'c7185d3a-37d4-5e96-8476-47ad7ab4e7bd'
OLD_B = 'fef073ee-474b-5605-9d56-a3951a6df728'
NEW = 'c0000000-0000-4000-8000-00000000000c'


def hop(old, new):
    return {'type': 'continued-in', 'timestamp': '2026-11-18T10:45:46.470Z',
            'sessionId': old, 'continuedInSessionId': new}


class TestKimiMoved(Case):
    def transcript(self, sid, record):
        directory = paths.projects_dir() / '-Users-x'
        directory.mkdir(parents=True, exist_ok=True)
        (directory / (sid + '.jsonl')).write_text(json.dumps(record) + '\n', encoding='utf-8')

    def test_two_old_sessions_cannot_claim_same_new_session(self):
        roster.load()
        self.transcript(OLD_A, hop(OLD_A, NEW))
        self.transcript(OLD_B, hop(OLD_B, NEW))
        snap = {'all': [{'sid': NEW}], 'by_sid': {NEW: {'alive': True}}}
        found = moved.find(roster.load(), snap)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0][2], NEW)

    def test_cached_move_is_forgettable_when_transcript_disappears(self):
        self.transcript(OLD_A, hop(OLD_A, NEW))
        self.addCleanup(moved._seen.pop, OLD_A, None)
        self.assertEqual(moved._next(OLD_A), NEW)
        next(paths.projects_dir().glob('*/%s.jsonl' % OLD_A)).unlink()
        self.assertIsNone(moved._next(OLD_A))
