"""花名册：读、校验、加人、改会话。写入加文件锁，原子替换，写前留 .bak。"""
import fcntl
import itertools
import json
import math
import os
import re
import tempfile
import time
from contextlib import contextmanager
from typing import Optional

from . import paths

ROLES = ('console', 'leader', 'staff', 'helper')
STAFF_ENGINES = ('Claude', 'Agy')
PLAN_ROLES = ('console', 'leader', 'staff')
CLAUDE_EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max')
DEFAULT_MODEL = {'console': 'claude-fable-5-2', 'leader': 'claude-fable-5-2', 'staff': 'sonnet'}


def _validate_claude_spec(spec, where: str) -> None:
    if isinstance(spec, str):
        if not spec.strip():
            raise RosterError('花名册：%s 的 Claude 模型不能为空' % where)
        return
    if not isinstance(spec, dict):
        raise RosterError('花名册：%s 的 Claude 模型配置格式不对' % where)
    bad = [k for k in spec if k not in ('model', 'effort')]
    if bad:
        raise RosterError('花名册：%s 的 Claude 模型配置有未知字段：%s' % (where, '、'.join(str(x) for x in bad)))
    if 'model' in spec and (not isinstance(spec['model'], str) or not spec['model'].strip()):
        raise RosterError('花名册：%s 的 Claude model 要写成非空文字' % where)
    if 'effort' in spec and spec['effort'] not in ('', None) and spec['effort'] not in CLAUDE_EFFORTS:
        raise RosterError('花名册：%s 的 Claude effort 只认 %s：%r' % (where, '/'.join(CLAUDE_EFFORTS), spec['effort']))


def _validate_models(models, where: str, is_person: bool = False) -> None:
    if models is None:
        return
    if not isinstance(models, dict):
        raise RosterError('花名册：%s 的 models 要写成对象' % where)
    for eng, val in models.items():
        if eng not in STAFF_ENGINES:
            raise RosterError('花名册：%s 的 models 引擎只认 Claude 或 Agy：%r' % (where, eng))
        if is_person:
            if eng == 'Agy':
                if not isinstance(val, str) or not val.strip():
                    raise RosterError('花名册：%s 的 Agy 模型要写成非空文字' % where)
            else:
                _validate_claude_spec(val, where)
        else:
            if not isinstance(val, dict):
                raise RosterError('花名册：%s 的 models.%s 要写成按角色映射的对象' % (where, eng))
            for role, spec in val.items():
                if role not in PLAN_ROLES:
                    raise RosterError('花名册：%s 的 models.%s 角色只认 console/leader/staff：%r' % (where, eng, role))
                if eng == 'Agy':
                    if not isinstance(spec, str) or not spec.strip():
                        raise RosterError('花名册：%s 的 models.Agy.%s 要写成非空文字' % (where, role))
                else:
                    _validate_claude_spec(spec, '%s.%s' % (where, role))


def _dept_entry(doc, dept_name: str) -> Optional[dict]:
    if not isinstance(doc, dict) or not dept_name:
        return None
    return next((x for x in doc.get('depts', ()) if isinstance(x, dict) and x.get('name') == dept_name), None)


def planned_agy_model(doc, person) -> Optional[str]:
    """按规划返回此人在 Agy 上的目标模型：单人 models.Agy > 部门 models.Agy[role] > 顶层 models.Agy[role]。"""
    if not isinstance(person, dict) or person.get('role') == 'helper':
        return None
    pm = (person.get('models') or {}).get('Agy') if isinstance(person.get('models'), dict) else None
    if isinstance(pm, str) and pm.strip():
        return pm.strip()
    role = person.get('role') or ''
    if role not in PLAN_ROLES:
        return None
    d = _dept_entry(doc, person.get('dept') or '')
    dm = ((d.get('models') or {}).get('Agy') or {}).get(role) if isinstance(d, dict) and isinstance(d.get('models'), dict) else None
    if isinstance(dm, str) and dm.strip():
        return dm.strip()
    tm = ((doc.get('models') or {}).get('Agy') or {}).get(role) if isinstance(doc, dict) and isinstance(doc.get('models'), dict) else None
    return tm.strip() if isinstance(tm, str) and tm.strip() else None


def _parse_claude_spec(spec) -> tuple:
    if isinstance(spec, str) and spec.strip():
        return spec.strip(), None
    if isinstance(spec, dict):
        m = spec.get('model')
        e = spec.get('effort')
        return (m.strip() if isinstance(m, str) and m.strip() else None,
                e.strip() if isinstance(e, str) and e.strip() else None)
    return None, None


def planned_claude_config(doc, person) -> tuple:
    """按规划返回此人在 Claude 上的 (model, effort)：顶层 → 部门 → 单人逐层覆盖。"""
    if not isinstance(person, dict) or person.get('role') == 'helper':
        return None, None
    role = person.get('role') or ''
    m, e = None, None
    layers = []
    if role in PLAN_ROLES and isinstance(doc, dict) and isinstance(doc.get('models'), dict):
        layers.append(((doc['models'].get('Claude') or {}).get(role)) if isinstance(doc['models'].get('Claude'), dict) else None)
    d = _dept_entry(doc, person.get('dept') or '')
    if role in PLAN_ROLES and isinstance(d, dict) and isinstance(d.get('models'), dict):
        layers.append(((d['models'].get('Claude') or {}).get(role)) if isinstance(d['models'].get('Claude'), dict) else None)
    if isinstance(person.get('models'), dict):
        layers.append(person['models'].get('Claude'))
    for spec in layers:
        sm, se = _parse_claude_spec(spec)
        if sm is not None:
            m = sm
        if se is not None:
            e = se
    return m, e


def caller_sid() -> Optional[str]:
    return os.environ.get('CLAUDE_CODE_SESSION_ID') or os.environ.get('ANTIGRAVITY_CONVERSATION_ID')


def caller_is_agy() -> bool:
    return bool(os.environ.get('ANTIGRAVITY_CONVERSATION_ID') and not os.environ.get('CLAUDE_CODE_SESSION_ID'))
_SID = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')


def is_sid(x) -> bool:
    """是不是会话 ID 的样子（花名册校验和认领转到后台的会话共用）。"""
    return isinstance(x, str) and bool(_SID.fullmatch(x))   # match 配 $ 会放过末尾多一个换行的


class RosterError(Exception):
    """消息是中文，以「花名册」开头。"""


# 手改花名册写错时，validate 没想到的写法还可能冒出别的异常：读花名册的常驻进程（任务栏、对话位）一律当「读不了」
LOAD_ERRORS = (RosterError, OSError, TypeError, KeyError, AttributeError, ValueError)


def _sync_file(fd):
    if hasattr(fcntl, 'F_FULLFSYNC'):
        fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
    else:
        os.fsync(fd)


def _sync_dir(path) -> None:
    try:
        dir_fd = os.open(str(path), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass   # replace 已成功；目录同步失败不能让调用方误以为没写上而重复执行修改


def _atomic_write(path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + '.')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(text)
            f.flush()
            _sync_file(f.fileno())
        os.replace(tmp, str(path))
        _sync_dir(path.parent)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def validate(doc) -> None:
    if not isinstance(doc, dict) or not isinstance(doc.get('depts'), list) or not isinstance(doc.get('people'), list):
        raise RosterError('花名册：格式不对，需要 depts 和 people 两个列表')
    if 'engine' in doc and doc['engine'] not in STAFF_ENGINES:
        raise RosterError('花名册：顶层 engine 只认 Claude 或 Agy：%r' % (doc['engine'],))
    if 'models' in doc:
        _validate_models(doc['models'], '顶层', is_person=False)
    depts = []
    for d in doc['depts']:
        if not isinstance(d, dict) or not d.get('name'):
            raise RosterError('花名册：部门缺名字')
        if 'engine' in d and d['engine'] not in STAFF_ENGINES:
            raise RosterError('花名册：部门 %s 的 engine 只认 Claude 或 Agy：%r' % (d['name'], d['engine']))
        if 'models' in d:
            _validate_models(d['models'], '部门 %s' % d['name'], is_person=False)
        depts.append(d['name'])
    ids, names, sids = set(), set(), set()
    for p in doc['people']:
        if not isinstance(p, dict):
            raise RosterError('花名册：人员条目格式不对')
        bad = [k for k in ('id', 'name', 'dept', 'role', 'engine', 'engine_pin') if k in p and not isinstance(p[k], str)]
        if bad:
            raise RosterError('花名册：%s 的 %s 要写成文字' % (p['id'] if isinstance(p.get('id'), str) else '有人', '、'.join(bad)))
        pid, dept, name = p.get('id'), p.get('dept', ''), p.get('name')
        if not pid or not name:
            raise RosterError('花名册：有人缺编号或名字')
        if pid in ids:
            raise RosterError('花名册：编号重复：%s' % pid)
        ids.add(pid)
        if p.get('role') not in ROLES:
            raise RosterError('花名册：%s 的角色不认识：%s' % (pid, p.get('role')))
        if dept and dept not in depts:
            raise RosterError('花名册：%s 的部门没登记：%s' % (pid, dept))
        if (dept, name) in names:
            raise RosterError('花名册：同部门重名：%s · %s' % (dept, name))
        names.add((dept, name))
        if 'sid' in p and not is_sid(p['sid']):
            raise RosterError('花名册：%s 的会话 ID 格式不对' % pid)
        if p.get('sid'):
            if p['sid'] in sids:
                raise RosterError('花名册：会话 ID 重复：%s' % p['sid'])
            sids.add(p['sid'])
        if p['role'] == 'helper' and p.get('engine') == 'Claude':
            raise RosterError('花名册：外包 Agent 不能是 Claude：%s' % pid)
        if 'engine_pin' in p and p['engine_pin'] not in STAFF_ENGINES:
            raise RosterError('花名册：%s 的 engine_pin 只认 Claude 或 Agy：%r' % (pid, p['engine_pin']))
        if 'old_sids' in p and (not isinstance(p['old_sids'], list) or any(not isinstance(x, str) for x in p['old_sids'])):
            raise RosterError('花名册：%s 的 old_sids 要是字符串列表' % pid)
        if 'expect_at' in p and (type(p['expect_at']) not in (int, float) or not math.isfinite(p['expect_at'])):
            raise RosterError('花名册：%s 的 expect_at 要是数字' % pid)
        if 'models' in p:
            _validate_models(p['models'], pid, is_person=True)
    if 'archived' in doc and not isinstance(doc['archived'], list):
        raise RosterError('花名册：archived 要是列表')
    for a in doc.get('archived', []):   # 收工的人：条目和 people 一样，编号不能和在岗的重复
        if not isinstance(a, dict) or not isinstance(a.get('id'), str) or not a['id']:
            raise RosterError('花名册：archived 里的条目要有编号')
        if a['id'] in ids:
            raise RosterError('花名册：收工的人和在岗的编号重复：%s' % a['id'])
        if 'old_sids' in a and (not isinstance(a['old_sids'], list) or any(not isinstance(x, str) for x in a['old_sids'])):
            raise RosterError('花名册：%s 的 old_sids 要是字符串列表' % a['id'])
        if 'expect_at' in a and (type(a['expect_at']) not in (int, float) or not math.isfinite(a['expect_at'])):
            raise RosterError('花名册：%s 的 expect_at 要是数字' % a['id'])
        if 'engine_pin' in a and a['engine_pin'] not in STAFF_ENGINES:
            raise RosterError('花名册：%s 的 engine_pin 只认 Claude 或 Agy：%r' % (a['id'], a['engine_pin']))
        if 'models' in a:
            _validate_models(a['models'], a['id'], is_person=True)
        ids.add(a['id'])


@contextmanager
def _locked():
    f = paths.roster_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    with open(str(f.parent / 'roster.lock'), 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _seed_if_missing():
    """花名册不在时：备份还在就停下等人确认（多半是误删、改名），不能用种子把他的花名册悄悄换掉；
    连备份都没有（第一次用）才从种子建。调用方要拿着花名册的锁。"""
    f = paths.roster_file()
    if f.exists():
        return
    bak = f.with_name('roster.json.bak')
    if bak.exists():
        raise RosterError('花名册：%s 不见了。上一份备份在 %s ，确认没问题后把它复制回 %s' % (f, bak, f))
    _atomic_write(f, (paths.repo() / 'seed' / 'roster.json').read_text(encoding='utf-8'))


def _read():
    f = paths.roster_file()
    try:
        doc = json.loads(f.read_text(encoding='utf-8'))
    except OSError as e:
        raise RosterError('花名册：读不了（%s）：%s' % (f, e))
    except ValueError as e:
        raise RosterError('花名册：文件不是合法 JSON（%s）：%s' % (f, e))
    validate(doc)
    return doc


def load() -> dict:
    if not paths.roster_file().exists():
        with _locked():
            _seed_if_missing()
    return _read()


def update(fn) -> dict:
    f = paths.roster_file()
    with _locked():
        _seed_if_missing()
        doc = _read()
        fn(doc)
        validate(doc)
        _atomic_write(f.with_name('roster.json.bak'), f.read_text(encoding='utf-8'))
        _atomic_write(f, json.dumps(doc, ensure_ascii=False, indent=2) + '\n')
        return doc


def people(doc) -> list:
    order = [d['name'] for d in doc['depts']]
    key = lambda p: -1 if not p.get('dept') else order.index(p['dept'])
    return sorted(doc['people'], key=key)   # sorted 稳定：同部门保持文件顺序


def by_sid(doc, sid) -> Optional[dict]:
    return next((p for p in doc['people'] if p.get('sid') == sid), None)


def by_id(doc, pid) -> Optional[dict]:
    return next((p for p in doc['people'] if p['id'] == pid), None)


def find(doc, dept, name) -> Optional[dict]:
    return next((p for p in doc['people'] if p.get('dept', '') == dept and p['name'] == name), None)


def title(p) -> str:
    return '%s · %s' % (p['dept'], p['name']) if p.get('dept') else p['name']


def target_engine(doc, person) -> str:
    """这个人现在该用哪家：外包不归它管；本人有 engine_pin 听本人的；所在部门有 engine 听部门的，否则听顶层 engine，都没有就是 Claude。"""
    if person.get('role') == 'helper':
        return person.get('engine', '')
    if person.get('engine_pin') in STAFF_ENGINES:   # 单人钉死（如总裁办公室先留 Claude），接替不动它，删掉这个字段才跟回部门/顶层
        return person['engine_pin']
    dept = person.get('dept') or ''
    if dept:
        d = next((x for x in doc.get('depts', ()) if isinstance(x, dict) and x.get('name') == dept), None)
        if d and d.get('engine') in STAFF_ENGINES:
            return d['engine']
    top = doc.get('engine') if isinstance(doc, dict) else None
    return top if top in STAFF_ENGINES else 'Claude'


def add_staff(doc, dept, name) -> dict:
    if dept not in [d['name'] for d in doc['depts']]:
        raise RosterError('花名册：没有这个部门：%s' % dept)
    if find(doc, dept, name):
        raise RosterError('花名册：%s 里已经有叫「%s」的人' % (dept, name))
    leader = next((p for p in doc['people'] if p.get('dept') == dept and p['role'] == 'leader'), None)
    if not leader:
        raise RosterError('花名册：%s 没有 leader，没法编号' % dept)
    back = next((a for a in doc.get('archived', []) if a.get('dept', '') == dept and a.get('name') == name), None)
    if back:   # 收工的同名人：编号、岗位文件、汇报接着用
        doc['archived'].remove(back)
        back.pop('archived_at', None)
        doc['people'].append(back)
        return back
    used = {p['id'] for p in doc['people']} | {a['id'] for a in doc.get('archived', [])}
    # 删掉的人留下的岗位文件、汇报目录还在：那个编号也算用过，免得新人读到老人的岗位文件、任务栏显示老人的汇报
    taken = lambda pid: pid in used or paths.post_file(pid).exists() or paths.reports_dir(pid).exists()
    n = next(i for i in itertools.count(2) if not taken('%s-%d' % (leader['id'], i)))
    eng = target_engine(doc, {'role': 'staff', 'dept': dept})
    p = {'id': '%s-%d' % (leader['id'], n), 'dept': dept, 'name': name, 'role': 'staff', 'engine': eng}
    if eng == 'Claude':
        pm, pe = planned_claude_config(doc, p)
        p.update({'model': pm or DEFAULT_MODEL['staff'], 'effort': pe or 'high'})
    doc['people'].append(p)
    return p


def archive(doc, pid, now=None) -> dict:
    """收工：从 people 挪到 archived。会话 ID 记进 old_sids（开工卡还认得），当前会话清空，再叫同名人时开新会话。"""
    p = by_id(doc, pid)
    if not p or p['role'] != 'staff':
        raise RosterError('花名册：只有员工能收工：%s' % pid)
    doc['people'].remove(p)
    if p.get('sid'):
        p.setdefault('old_sids', []).append(p['sid'])
    p.pop('sid', None)
    p.pop('session', None)
    p['archived_at'] = time.time() if now is None else now
    doc.setdefault('archived', []).append(p)
    return p


def set_session(doc, pid, session, sid) -> None:
    p = by_id(doc, pid)
    if not p:
        raise RosterError('花名册：没有这个编号：%s' % pid)
    if p.get('sid') and p['sid'] != sid:
        p.setdefault('old_sids', []).append(p['sid'])
    p['session'], p['sid'] = session, sid


def uses_agy(doc) -> bool:
    """顶层、任一部门或任一非外包人员用着（或钉在）Agy。"""
    return (doc.get('engine') == 'Agy' or any(isinstance(d, dict) and d.get('engine') == 'Agy' for d in doc.get('depts', ()))
            or any(p.get('role') != 'helper' and (p.get('engine') == 'Agy' or p.get('engine_pin') == 'Agy')
                   for p in doc.get('people', ())))


def set_agy_sid(doc, pid, sid: Optional[str]) -> None:
    p = by_id(doc, pid)
    if not p:
        raise RosterError('花名册：没有这个编号：%s' % pid)
    if p.get('sid') and p['sid'] != sid:
        p.setdefault('old_sids', []).append(p['sid'])
    p.pop('session', None)
    if sid:
        p['sid'] = sid
    else:
        p.pop('sid', None)
