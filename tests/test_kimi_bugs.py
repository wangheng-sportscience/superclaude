import datetime
import json
from unittest import mock

from company import call, decide, paths, resume, roster
from tests.helpers import Case

ANSWER_TS = datetime.datetime(2026, 11, 28, 1, 12, tzinfo=datetime.timezone.utc).timestamp()


class TestKimiSuspectedBugs(Case):
    # company/decide.py:461-471：输入一件已到静默期的回话，call.restart_idle 返回 ('fail', '原进程一直没退出')。
    # 现在：本地 delivered=False、tries=1，但 deliver 仍返回「送回话 1 件」，resume.run 会把它写进日志。
    # 应该：失败照样记一笔（日志里看得到），但写成「送回话没送成」，不能和送到了的写成一样。
    def test_failed_delivery_is_not_reported_as_sent(self):
        roster.load()
        person = roster.by_id(roster.load(), 'app')
        spec = decide._validate({'title': '发不发 1.0.9'})
        item = decide._new_item(person, spec, 1, '2026-11-28T00:30:00+08:00')
        item.update(state='answered', delivered=False, pushed=True,
                    answer={'choice': 'A', 'note': '就这么办', 'ts': ANSWER_TS})
        item['answers'] = [item['answer']]
        path = paths.decisions_dir() / 'app' / '1.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(item, ensure_ascii=False), encoding='utf-8')
        with mock.patch.object(decide, 'sync'), \
                mock.patch.object(resume, 'limit_event', return_value=None), \
                mock.patch.object(call, 'history_tokens', return_value=0), \
                mock.patch.object(call, 'restart_idle', return_value=('fail', '原进程一直没退出')):
            out = decide.deliver(now=ANSWER_TS + decide.QUIET)
        saved = json.loads(path.read_text(encoding='utf-8'))
        self.assertFalse(saved['delivered'])
        self.assertEqual(saved['tries'], 1)
        self.assertEqual([text for _, text in out], ['送回话没送成（1 件，第 1 次）：原进程一直没退出'])

    # company/roster.py:16-21：把花名册中 app 的合法 sid 末尾加上 '\n' 后调用 validate。
    # 现在：_SID 用 $ 收尾，Python 允许它匹配最后一个换行之前，validate 不报错。
    # 应该：带换行的 sid 不是合法会话 ID，validate 抛出 RosterError，避免错误 ID 进入花名册。
    def test_session_id_with_trailing_newline_is_rejected(self):
        doc = roster.load()
        doc['people'][1]['sid'] += '\n'
        with self.assertRaisesRegex(roster.RosterError, '会话 ID 格式不对'):
            roster.validate(doc)
