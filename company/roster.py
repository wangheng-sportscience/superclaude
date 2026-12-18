"""花名册：读、校验、加人、改会话。写入加文件锁，原子替换，写前留 .bak，附 mtime 验证缓存。"""; import copy, fcntl, itertools, json, math, os, re, tempfile, time; from contextlib import contextmanager; from typing import Optional
from . import paths; ROLES = ('console', 'leader', 'staff', 'helper'); STAFF_ENGINES = ('Claude', 'Agy'); PLAN_ROLES = ('console', 'leader', 'staff')
CLAUDE_EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max'); DEFAULT_MODEL = {'console': 'claude-fable-5-2', 'leader': 'claude-fable-5-2', 'staff': 'sonnet'}
_SID = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'); _valid_cache = {}
class RosterError(Exception): pass
LOAD_ERRORS = (RosterError, OSError, TypeError, KeyError, AttributeError, ValueError, RecursionError)
def is_sid(x) -> bool: return isinstance(x, str) and bool(_SID.fullmatch(x))
def caller_sid() -> Optional[str]: return os.environ.get('CLAUDE_CODE_SESSION_ID') or os.environ.get('ANTIGRAVITY_CONVERSATION_ID')
def caller_is_agy() -> bool: return bool(os.environ.get('ANTIGRAVITY_CONVERSATION_ID') and not os.environ.get('CLAUDE_CODE_SESSION_ID'))
def _validate_claude_spec(spec, where: str) -> None:
    if isinstance(spec, str):
        if not spec.strip(): raise RosterError('花名册：%s 的 Claude 模型不能为空' % where)
        return
    if not isinstance(spec, dict): raise RosterError('花名册：%s 的 Claude 模型配置格式不对' % where)
    bad = [k for k in spec if k not in ('model', 'effort')]
    if bad: raise RosterError('花名册：%s 的 Claude 模型配置有未知字段：%s' % (where, '、'.join(str(x) for x in bad)))
    if 'model' in spec and (not isinstance(spec['model'], str) or not spec['model'].strip()): raise RosterError('花名册：%s 的 Claude model 要写成非空文字' % where)
    if 'effort' in spec and spec['effort'] not in ('', None) and spec['effort'] not in CLAUDE_EFFORTS: raise RosterError('花名册：%s 的 Claude effort 只认 %s：%r' % (where, '/'.join(CLAUDE_EFFORTS), spec['effort']))
def _validate_models(models, where: str, is_person: bool = False) -> None:
    if models is None: return
    if not isinstance(models, dict): raise RosterError('花名册：%s 的 models 要写成对象' % where)
    for eng, val in models.items():
        if eng not in STAFF_ENGINES: raise RosterError('花名册：%s 的 models 引擎只认 Claude 或 Agy：%r' % (where, eng))
        if is_person:
            if eng == 'Agy':
                if not isinstance(val, str) or not val.strip(): raise RosterError('花名册：%s 的 Agy 模型要写成非空文字' % where)
            else: _validate_claude_spec(val, where)
        else:
            if not isinstance(val, dict): raise RosterError('花名册：%s 的 models.%s 要写成按角色映射的对象' % (where, eng))
            for role, spec in val.items():
                if role not in PLAN_ROLES: raise RosterError('花名册：%s 的 models.%s 角色只认 console/leader/staff：%r' % (where, eng, role))
                if eng == 'Agy':
                    if not isinstance(spec, str) or not spec.strip(): raise RosterError('花名册：%s 的 models.Agy.%s 要写成非空文字' % (where, role))
                else: _validate_claude_spec(spec, '%s.%s' % (where, role))
def _dept_entry(doc, dept_name: str) -> Optional[dict]: return next((x for x in doc.get('depts', ()) if isinstance(x, dict) and x.get('name') == dept_name), None) if isinstance(doc, dict) and dept_name else None
def planned_agy_model(doc, person) -> Optional[str]:
    if not isinstance(person, dict) or person.get('role') == 'helper': return None
    pm = (person.get('models') or {}).get('Agy') if isinstance(person.get('models'), dict) else None
    if isinstance(pm, str) and pm.strip(): return pm.strip()
    role = person.get('role') or ''
    if role not in PLAN_ROLES: return None
    d = _dept_entry(doc, person.get('dept') or '')
    for src in (d, doc):
        val = ((src.get('models') or {}).get('Agy') or {}).get(role) if isinstance(src, dict) and isinstance(src.get('models'), dict) else None
        if isinstance(val, str) and val.strip(): return val.strip()
    return None
def _parse_claude_spec(spec) -> tuple:
    if isinstance(spec, str) and spec.strip(): return spec.strip(), None
    if isinstance(spec, dict): m, e = spec.get('model'), spec.get('effort'); return (m.strip() if isinstance(m, str) and m.strip() else None, e.strip() if isinstance(e, str) and e.strip() else None)
    return None, None
def planned_claude_config(doc, person) -> tuple:
    if not isinstance(person, dict) or person.get('role') == 'helper': return None, None
    role, m, e, d = person.get('role') or '', None, None, _dept_entry(doc, person.get('dept') or ''); layers = [((src['models'].get('Claude') or {}).get(role)) if (role in PLAN_ROLES and isinstance(src, dict)
              and isinstance(src.get('models'), dict) and isinstance(src['models'].get('Claude'), dict)) else None for src in (doc, d)]
    if isinstance(person.get('models'), dict): layers.append(person['models'].get('Claude'))
    for spec in layers: sm, se = _parse_claude_spec(spec); m, e = (sm if sm is not None else m), (se if se is not None else e)
    return m, e
def _sync_file(fd): fcntl.fcntl(fd, fcntl.F_FULLFSYNC) if hasattr(fcntl, 'F_FULLFSYNC') else os.fsync(fd)
def _sync_dir(path) -> None:
    try:
        dfd = os.open(str(path), os.O_RDONLY)
        try: os.fsync(dfd)
        finally: os.close(dfd)
    except OSError: pass
def _atomic_write(path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True); fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + '.')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f: f.write(text); f.flush(); _sync_file(f.fileno())
        os.replace(tmp, str(path)); _sync_dir(path.parent)
    except BaseException:
        if os.path.exists(tmp): os.unlink(tmp)
        raise
def _check_entry_common(entry: dict, pid: str) -> None:
    if 'engine_pin' in entry and entry['engine_pin'] not in STAFF_ENGINES: raise RosterError('花名册：%s 的 engine_pin 只认 Claude 或 Agy：%r' % (pid, entry['engine_pin']))
    if 'old_sids' in entry and (not isinstance(entry['old_sids'], list) or any(not isinstance(x, str) for x in entry['old_sids'])): raise RosterError('花名册：%s 的 old_sids 要是字符串列表' % pid)
    if 'expect_at' in entry and (type(entry['expect_at']) not in (int, float) or not math.isfinite(entry['expect_at'])): raise RosterError('花名册：%s 的 expect_at 要是数字' % pid)
    if 'models' in entry: _validate_models(entry['models'], pid, is_person=True)
def validate(doc) -> None:
    if not isinstance(doc, dict) or not isinstance(doc.get('depts'), list) or not isinstance(doc.get('people'), list): raise RosterError('花名册：格式不对，需要 depts 和 people 两个列表')
    if 'engine' in doc and doc['engine'] not in STAFF_ENGINES: raise RosterError('花名册：顶层 engine 只认 Claude 或 Agy：%r' % (doc['engine'],))
    if 'models' in doc: _validate_models(doc['models'], '顶层', is_person=False)
    depts = []
    for d in doc['depts']:
        if not isinstance(d, dict) or not d.get('name'): raise RosterError('花名册：部门缺名字')
        if 'engine' in d and d['engine'] not in STAFF_ENGINES: raise RosterError('花名册：部门 %s 的 engine 只认 Claude 或 Agy：%r' % (d['name'], d['engine']))
        if 'models' in d: _validate_models(d['models'], '部门 %s' % d['name'], is_person=False)
        depts.append(d['name'])
    ids, names, sids = set(), set(), set()
    for p in doc['people']:
        if not isinstance(p, dict): raise RosterError('花名册：人员条目格式不对')
        bad = [k for k in ('id', 'name', 'dept', 'role', 'engine', 'engine_pin') if k in p and not isinstance(p[k], str)]
        if bad: raise RosterError('花名册：%s 的 %s 要写成文字' % (p['id'] if isinstance(p.get('id'), str) else '有人', '、'.join(bad)))
        pid, dept, name = p.get('id'), p.get('dept', ''), p.get('name')
        if not pid or not name: raise RosterError('花名册：有人缺编号或名字')
        if pid in ids: raise RosterError('花名册：编号重复：%s' % pid)
        ids.add(pid)
        if p.get('role') not in ROLES: raise RosterError('花名册：%s 的角色不认识：%s' % (pid, p.get('role')))
        if dept and dept not in depts: raise RosterError('花名册：%s 的部门没登记：%s' % (pid, dept))
        if (dept, name) in names: raise RosterError('花名册：同部门重名：%s · %s' % (dept, name))
        names.add((dept, name))
        if 'sid' in p and not is_sid(p['sid']): raise RosterError('花名册：%s 的会话 ID 格式不对' % pid)
        if p.get('sid'):
            if p['sid'] in sids: raise RosterError('花名册：会话 ID 重复：%s' % p['sid'])
            sids.add(p['sid'])
        if p['role'] == 'helper' and p.get('engine') == 'Claude': raise RosterError('花名册：外包 Agent 不能是 Claude：%s' % pid)
        _check_entry_common(p, pid)
    if 'archived' in doc and not isinstance(doc['archived'], list): raise RosterError('花名册：archived 要是列表')
    for a in doc.get('archived', []):
        if not isinstance(a, dict) or not isinstance(a.get('id'), str) or not a['id']: raise RosterError('花名册：archived 里的条目要有编号')
        if a['id'] in ids: raise RosterError('花名册：收工的人和在岗的编号重复：%s' % a['id'])
        _check_entry_common(a, a['id']); ids.add(a['id'])
@contextmanager
def _locked():
    f = paths.roster_file(); f.parent.mkdir(parents=True, exist_ok=True)
    with open(str(f.parent / 'roster.lock'), 'w') as lock: fcntl.flock(lock, fcntl.LOCK_EX); yield
def _seed_if_missing():
    f = paths.roster_file()
    if f.exists(): return
    bak = f.with_name('roster.json.bak')
    if bak.exists(): raise RosterError('花名册：%s 不见了。上一份备份在 %s ，确认没问题后把它复制回 %s' % (f, bak, f))
    _atomic_write(f, (paths.repo() / 'seed' / 'roster.json').read_text(encoding='utf-8'))
def _read(readonly: bool = False):
    f = paths.roster_file()
    try:
        st = f.stat(); key, k = (st.st_mtime_ns, st.st_size, st.st_ino), str(f); hit = _valid_cache.get(k)
        if hit and hit[0] == key: return hit[2] if readonly else json.loads(hit[1])
        raw = f.read_text(encoding='utf-8')
    except OSError as e: raise RosterError('花名册：读不了（%s）：%s' % (f, e))
    try: doc = json.loads(raw)
    except (ValueError, RecursionError) as e: raise RosterError('花名册：文件不是合法 JSON（%s）：%s' % (f, e))
    validate(doc); _valid_cache[k] = (key, raw, doc); return doc if readonly else json.loads(raw)
def load() -> dict:
    if not paths.roster_file().exists():
        with _locked(): _seed_if_missing()
    return _read(readonly=False)
_ORIG_LOAD = load
def load_readonly() -> dict:
    if not paths.roster_file().exists():
        with _locked(): _seed_if_missing()
    return _read(readonly=True)
def fast_load() -> dict: return load_readonly() if load is _ORIG_LOAD else load()
def update(fn) -> dict:
    f = paths.roster_file()
    with _locked():
        _seed_if_missing(); doc = _read(readonly=False); fn(doc); validate(doc); _atomic_write(f.with_name('roster.json.bak'), f.read_text(encoding='utf-8'))
        raw = json.dumps(doc, ensure_ascii=False, indent=2) + '\n'; _atomic_write(f, raw)
        try: st = f.stat(); _valid_cache[str(f)] = ((st.st_mtime_ns, st.st_size, st.st_ino), raw, json.loads(raw))
        except OSError: _valid_cache.pop(str(f), None)
        return doc
def people(doc) -> list: order = {d['name']: i for i, d in enumerate(doc['depts'])}; return sorted(doc['people'], key=lambda p: -1 if not p.get('dept') else order[p['dept']])
def by_sid(doc, sid) -> Optional[dict]: return next((p for p in doc['people'] if p.get('sid') == sid), None)
def by_id(doc, pid) -> Optional[dict]: return next((p for p in doc['people'] if p['id'] == pid), None)
def find(doc, dept, name) -> Optional[dict]: return next((p for p in doc['people'] if p.get('dept', '') == dept and p['name'] == name), None)
def title(p) -> str: return '%s · %s' % (p['dept'], p['name']) if p.get('dept') else p['name']
def target_engine(doc, person) -> str:
    if person.get('role') == 'helper': return person.get('engine', '')
    if person.get('engine_pin') in STAFF_ENGINES: return person['engine_pin']
    d = _dept_entry(doc, person.get('dept') or '')
    if d and d.get('engine') in STAFF_ENGINES: return d['engine']
    top = doc.get('engine') if isinstance(doc, dict) else None; return top if top in STAFF_ENGINES else 'Claude'
def add_staff(doc, dept, name) -> dict:
    if dept not in {d['name'] for d in doc['depts']}: raise RosterError('花名册：没有这个部门：%s' % dept)
    if find(doc, dept, name): raise RosterError('花名册：%s 里已经有叫「%s」的人' % (dept, name))
    leader = next((p for p in doc['people'] if p.get('dept') == dept and p['role'] == 'leader'), None)
    if not leader: raise RosterError('花名册：%s 没有 leader，没法编号' % dept)
    back = next((a for a in doc.get('archived', []) if a.get('dept', '') == dept and a.get('name') == name), None)
    if back:
        doc['archived'].remove(back); back.pop('archived_at', None); back.pop('sid', None); back.pop('session', None); want = target_engine(doc, back)
        if back.get('engine', 'Claude') != want:
            from . import agy, handoff
            if want == 'Agy':
                handoff.save_claude_config(back); back['engine'] = 'Agy'
                if not agy.is_agy_model(back.get('model')): back.pop('model', None)
            else: handoff.apply_restored_claude_config(back, *handoff.restored_claude_config(back, doc))
        doc['people'].append(back); return back
    used = {p['id'] for p in doc['people']} | {a['id'] for a in doc.get('archived', [])}; n = next(i for i in itertools.count(2) if ('%s-%d' % (leader['id'], i)) not in used
             and not paths.post_file('%s-%d' % (leader['id'], i)).exists() and not paths.reports_dir('%s-%d' % (leader['id'], i)).exists())
    eng = target_engine(doc, {'role': 'staff', 'dept': dept}); p = {'id': '%s-%d' % (leader['id'], n), 'dept': dept, 'name': name, 'role': 'staff', 'engine': eng}
    if eng == 'Claude': pm, pe = planned_claude_config(doc, p); p.update({'model': pm or DEFAULT_MODEL['staff'], 'effort': pe or 'high'})
    doc['people'].append(p); return p
def archive(doc, pid, now=None) -> dict:
    p = by_id(doc, pid)
    if not p or p['role'] != 'staff': raise RosterError('花名册：只有员工能收工：%s' % pid)
    doc['people'].remove(p)
    if p.get('sid'): p.setdefault('old_sids', []).append(p['sid'])
    p.pop('sid', None); p.pop('session', None); p['archived_at'] = time.time() if now is None else now; doc.setdefault('archived', []).append(p); return p
def set_session(doc, pid, session, sid) -> None:
    p = by_id(doc, pid)
    if not p: raise RosterError('花名册：没有这个编号：%s' % pid)
    if p.get('sid') and p['sid'] != sid: p.setdefault('old_sids', []).append(p['sid'])
    p['session'], p['sid'] = session, sid
def uses_agy(doc) -> bool: return (doc.get('engine') == 'Agy' or any(isinstance(d, dict) and d.get('engine') == 'Agy' for d in doc.get('depts', ()))
            or any(p.get('role') != 'helper' and (p.get('engine') == 'Agy' or p.get('engine_pin') == 'Agy') for p in doc.get('people', ())))
def set_agy_sid(doc, pid, sid: Optional[str]) -> None:
    p = by_id(doc, pid)
    if not p: raise RosterError('花名册：没有这个编号：%s' % pid)
    if p.get('sid') and p['sid'] != sid: p.setdefault('old_sids', []).append(p['sid'])
    p.pop('session', None)
    if sid: p['sid'] = sid
    else: p.pop('sid', None)
