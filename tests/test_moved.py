import json
from unittest import mock

from company import moved, paths, roster, status
from tests.helpers import Case

OLD = 'c7185d3a-37d4-5e96-8476-47ad7ab4e7bd'   # 种子里 美术的会话 ID
B = 'b0000000-0000-4000-8000-00000000000b'
C = 'c0000000-0000-4000-8000-00000000000c'
BG_C = {'kind': 'background', 'state': 'blocked', 'id': 'c0000000', 'sessionId': C, 'name': '示例App-美术', 'pid': 201}


def hop(old, new):
    """Claude Code 在原会话对话记录末尾追加的那一行（11-18 实测的样子）。"""
    return {'type': 'continued-in', 'timestamp': '2026-11-18T10:45:46.470Z', 'sessionId': old, 'continuedInSessionId': new}


def transcript(sid, *recs, raw=''):
    d = paths.projects_dir() / '-Users-x'
    d.mkdir(parents=True, exist_ok=True)
    f = d / (sid + '.jsonl')
    f.write_text(''.join(json.dumps(r) + '\n' for r in recs) + raw, encoding='utf-8')
    return f


class TestMoved(Case):
    def setUp(self):
        super().setUp(); roster.load()

    def snap(self, *rows):
        self.fake('agents.json', json.dumps(list(rows))); return status.snapshot(max_age=0)

    def person(self): return roster.by_id(roster.load(), 'app-3d')

    def test_adopts_once_and_keeps_session_name(self):
        transcript(OLD, {'type': 'user', 'message': {'content': '记住暗号'}}, hop(OLD, C))
        snap = self.snap(BG_C)
        self.assertEqual(moved.adopt(roster.load(), snap), [('app-3d', OLD, C)])
        p = self.person()
        self.assertEqual((p['sid'], p['old_sids'], p['session']), (C, [OLD], '示例App-美术'))
        f, bak = paths.roster_file(), paths.roster_file().with_name('roster.json.bak')
        before = (f.read_bytes(), bak.read_bytes())
        # 再调一次（比如另一个任务栏拿着旧花名册也发现了）：什么都不改，连文件和备份都不重写
        self.assertEqual(moved.adopt(roster.load(), snap), [])
        self.assertEqual(moved.adopt(roster.load(), snap), [])
        self.assertEqual((f.read_bytes(), bak.read_bytes()), before)

    def test_follows_two_hops(self):
        transcript(OLD, hop(OLD, B)); transcript(B, hop(B, C))
        self.assertEqual(moved.continued_in(OLD), C)
        self.assertEqual(moved.adopt(roster.load(), self.snap(BG_C)), [('app-3d', OLD, C)])

    def test_follows_at_most_five_hops(self):
        chain = ['%08x-0000-4000-8000-000000000000' % i for i in range(1, 8)]
        transcript(OLD, hop(OLD, chain[0]))
        for a, b in zip(chain, chain[1:]):
            transcript(a, hop(a, b))
        self.assertEqual(moved.continued_in(OLD), chain[4])

    def test_new_session_not_listed_is_not_adopted(self):
        transcript(OLD, hop(OLD, C))
        self.assertEqual(moved.adopt(roster.load(), self.snap()), [])
        self.assertEqual(self.person()['sid'], OLD)

    def test_alive_original_is_not_even_read(self):
        transcript(OLD, hop(OLD, C))
        snap = self.snap({'kind': 'interactive', 'status': 'idle', 'sessionId': OLD, 'name': '示例App-美术', 'pid': 200}, BG_C)
        doc = roster.load()
        with mock.patch.object(moved, '_read', side_effect=AssertionError('不该读')):
            self.assertEqual(moved.find(doc, snap), [])
        self.assertEqual(moved.adopt(doc, snap), [])

    def test_original_resumed_after_the_move_is_not_dragged_back(self):
        # 按 ← 之后原会话又被 --resume 接着聊过：continued-in 后面还有它自己的对话，那一行作废，不能把花名册拽回转走的那份
        for who in ('user', 'assistant'):
            with self.subTest(who):
                transcript(OLD, {'type': 'user', 'sessionId': OLD}, hop(OLD, C), {'type': who, 'sessionId': OLD, 'message': {'content': '接着聊'}})
                self.assertIsNone(moved.continued_in(OLD))
                self.assertEqual(moved.adopt(roster.load(), self.snap(BG_C)), [])
        # 后面只是别种记录、或者别的会话的对话，照样认
        transcript(OLD, hop(OLD, C), {'type': 'system', 'sessionId': OLD}, {'type': 'user', 'sessionId': B})
        self.assertEqual(moved.continued_in(OLD), C)

    def test_line_of_another_session_does_not_count(self):
        transcript(OLD, {'type': 'continued-in', 'sessionId': B, 'continuedInSessionId': C})
        self.assertEqual(moved.adopt(roster.load(), self.snap(BG_C)), [])

    def test_bad_files_are_ignored(self):
        snap = self.snap(BG_C)
        line = json.dumps(hop(OLD, C))
        cases = (('没有对话记录', None),
                 ('末尾是半截的 JSON', lambda: transcript(OLD, {'type': 'user'}, raw=line[:-12])),
                 ('continuedInSessionId 是数字', lambda: transcript(OLD, dict(hop(OLD, C), continuedInSessionId=42))),
                 ('不是会话 ID 的样子', lambda: transcript(OLD, dict(hop(OLD, C), continuedInSessionId='../../x'))),
                 ('那一行不是对象', lambda: transcript(OLD, ['continued-in', C])),
                 ('读不了', lambda: transcript(OLD, hop(OLD, C)).chmod(0)))
        for name, make in cases:
            with self.subTest(name):
                for f in paths.projects_dir().glob('*/%s.jsonl' % OLD):
                    f.unlink()
                if make:
                    make()
                self.assertEqual(moved.adopt(roster.load(), snap), [])
                self.assertEqual(self.person()['sid'], OLD)

    def test_new_session_owned_by_someone_else_is_not_adopted(self):
        roster.update(lambda d: roster.set_session(d, 'app-ios', '示例App-iOS 开发', C))
        transcript(OLD, hop(OLD, C))
        self.assertEqual(moved.adopt(roster.load(), self.snap(BG_C)), [])
        self.assertEqual(self.person()['sid'], OLD)

    def test_rechecks_inside_the_lock(self):
        # 拿着旧花名册找到之后、写之前，这个人已经被改成别的会话了：不认领，也不重写花名册
        transcript(OLD, hop(OLD, C))
        doc = roster.load()
        roster.update(lambda d: roster.set_session(d, 'app-3d', '别的', B))
        before = paths.roster_file().read_bytes()
        self.assertEqual(moved.adopt(doc, self.snap(BG_C)), [])
        self.assertEqual(paths.roster_file().read_bytes(), before)

    def test_roster_errors_return_empty(self):
        transcript(OLD, hop(OLD, C))
        snap = self.snap(BG_C)
        for err in (OSError('磁盘满了'), roster.RosterError('花名册：读不了')):
            with self.subTest(err=err), mock.patch.object(roster, 'update', side_effect=err):
                self.assertEqual(moved.adopt(roster.load(), snap), [])

    def test_helpers_are_skipped(self):
        roster.update(lambda d: roster.by_id(d, 'app-3d').pop('sid'))
        roster.update(lambda d: roster.by_id(d, 'grok').update(sid=OLD))   # 手改给外包 Agent 写了会话 ID
        transcript(OLD, hop(OLD, C))
        self.assertEqual(moved.adopt(roster.load(), self.snap(BG_C)), [])

    def test_1_3_finds_gzipped_and_two_level_transcripts(self):
        import gzip
        tdir = paths.projects_dir() / '-Users-x'
        sub = tdir / 'archive'
        sub.mkdir(parents=True, exist_ok=True)
        with gzip.open(str(tdir / (OLD + '.jsonl.gz')), 'wt', encoding='utf-8') as gf1:
            gf1.write(json.dumps({'type': 'user', 'sessionId': OLD, 'message': {'content': 'hi'}}) + '\n')
            gf1.write(json.dumps(hop(OLD, B)) + '\n')
        with gzip.open(str(sub / (B + '.jsonl.gz')), 'wt', encoding='utf-8') as gf2:
            gf2.write(json.dumps(hop(B, C)) + '\n')

        snap = self.snap(BG_C)
        self.assertEqual(moved.find(roster.load(), snap), [('app-3d', OLD, C)])
        self.assertEqual(moved.adopt(roster.load(), snap), [('app-3d', OLD, C)])

        # 转走后原会话又在 .jsonl.gz 里继续聊过：continued-in 作废
        D = 'd0000000-0000-4000-8000-00000000000d'
        BG_D = dict(BG_C, id='d0000000', sessionId=D)
        with gzip.open(str(sub / (C + '.jsonl.gz')), 'wt', encoding='utf-8') as gf3:
            gf3.write(json.dumps(hop(C, D)) + '\n')
            gf3.write(json.dumps({'type': 'assistant', 'sessionId': C, 'message': {'content': '又聊了一轮'}}) + '\n')
        self.assertEqual(moved.find(roster.load(), self.snap(BG_D)), [])

