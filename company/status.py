"""会话状态：取 `claude agents` 快照并缓存，合成每个人在任务栏上的状态，读会话历史长度。"""; import fcntl, json, os, re, shlex, sys, threading, time; from datetime import datetime; from typing import Optional
from . import assist, card, ext, paths; CACHE_TTL, AGENTS_REFRESH_INTERVAL = 4, 3; REPORT_GRACE, HANDOFF_AT = 60, card.HANDOFF_AT; AGY_REFRESH_INTERVAL, GROK_REFRESH_INTERVAL = 600, 1800; NET_LABEL = '连不上模型'
MISS_TTL = 5.0; _ctx, _lim, _act, _miss = {}, {}, {}, {}; _CLAUDE_PHASE = ((('bash',), '跑命令'), (('edit', 'write'), '改文件'), (('read', 'grep', 'glob', 'ls'), '读代码'),
                 (('web', 'fetch', 'search', 'browser'), '查资料'), (('task', 'agent'), '派子代理'))
def _grace(): return paths.try_or(lambda: float(os.environ.get('COMPANY_REPORT_GRACE') or REPORT_GRACE), REPORT_GRACE, ValueError)
def _cache_file(): return paths.cache_dir() / 'status.json'
def _parse(rows) -> dict:
    all_, by_sid = [], {}
    for r in rows:
        if not isinstance(r, dict): continue
        s = { 'sid': r.get('sessionId'), 'name': r.get('name'), 'kind': r.get('kind'), 'job': r.get('id') or None, 'alive': bool(r.get('pid')), 'status': r.get('status'), 'state': r.get('state'),
            'busy': r.get('status') == 'busy' or (r.get('status') is None and r.get('state') == 'working' and bool(r.get('pid'))), 'nostatus': r.get('status') is None,
            'waiting': r.get('status') == 'waiting' or r.get('state') == 'blocked', 'failed': r.get('state') == 'failed', }
        all_.append(s); old = by_sid.get(s['sid'])
        if s['sid'] and (old is None or (s['alive'] and not old['alive'])): by_sid[s['sid']] = s
    return {'by_sid': by_sid, 'all': all_}
def _parse_cache_doc(c):
    if not isinstance(c, dict) or not isinstance(c.get('by_sid'), dict) or not isinstance(c.get('all'), list): return None
    return {'at': float(c['at']), 'failed': bool(c.get('failed')), 'by_sid': {k: v for k, v in c['by_sid'].items() if isinstance(k, str) and isinstance(v, dict)},
            'all': [x for x in c['all'] if isinstance(x, dict)], 'helpers': list(c.get('helpers') or []), 'assists': list(c.get('assists') or [])}
def _read_cache(readonly: bool = False) -> Optional[dict]:
    res = paths.cached_json(_cache_file(), _parse_cache_doc)
    if not res or readonly: return res
    return dict(res, by_sid={k: dict(v) for k, v in res['by_sid'].items()}, all=[dict(x) for x in res['all']])
def _write_cache(snap: dict) -> None:
    f = _cache_file(); tmp = f.with_name('%s.%d.tmp' % (f.name, os.getpid()))
    try:
        f.parent.mkdir(parents=True, exist_ok=True); tmp.write_text(json.dumps(snap, ensure_ascii=False), encoding='utf-8'); os.replace(tmp, f); st = f.stat()
        paths._json_cache[str(f)] = ((st.st_mtime_ns, st.st_size, st.st_ino), { 'at': float(snap['at']), 'failed': bool(snap.get('failed')),
            'by_sid': {k: dict(v) for k, v in (snap.get('by_sid') or {}).items()}, 'all': [dict(x) for x in (snap.get('all') or [])], 'helpers': list(snap.get('helpers') or []), 'assists': list(snap.get('assists') or []), })
    except OSError: pass
def snapshot(max_age=CACHE_TTL, readonly: bool = False, async_refresh: bool = False) -> dict:
    now = time.time(); cached = _read_cache(readonly=readonly) if max_age > 0 else None
    if cached and 0 <= now - cached['at'] < max_age: return dict(cached, stale=cached['failed'])
    if async_refresh and cached is not None: maybe_refresh_agents(now); return dict(cached, stale=cached['failed'])
    lock = paths.cache_dir() / 'status.lock'
    try:
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(str(lock), 'a') as f:
            try: fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                fcntl.flock(f, fcntl.LOCK_EX); cached = _read_cache(readonly=readonly) if max_age > 0 else None
                if cached and 0 <= time.time() - cached['at'] < max_age: return dict(cached, stale=cached['failed'])
            err, hlps = None, []; th = threading.Thread(target=lambda: hlps.extend(ext.helpers_busy()), daemon=True); th.start()
            try: parsed = _parse(ext.agents(True)); th.join(timeout=3.5); snap = dict(parsed, at=time.time(), failed=False, helpers=list(hlps))
            except ext.ExtError as e:
                th.join(timeout=1.0); err = str(e)
                if max_age <= 0: cached = _read_cache()
                snap = dict(cached or {'by_sid': {}, 'all': []}, at=time.time(), failed=True)
            snap['assists'] = assist.active(); _write_cache(snap); out = dict(snap, stale=snap['failed'])
            if err is not None: out['error'] = err
            return out
    except OSError:
        if max_age <= 0: cached = _read_cache()
        snap = dict(cached or {'at': time.time(), 'by_sid': {}, 'all': [], 'helpers': []}, failed=True); snap.setdefault('assists', []); return dict(snap, stale=True)
def maybe_spawn(lock_name, stamp_name, interval, env_key, default_args, now=None, expand=False) -> bool:
    now = time.time() if now is None else now; lock, stamp = paths.cache_dir() / lock_name, paths.cache_dir() / stamp_name
    try:
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(str(lock), 'a') as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if paths.stamp_fresh(stamp, now, interval): return False
            cmd = os.environ.get(env_key); argv = shlex.split(cmd) if cmd else [sys.executable, str(paths.repo() / 'bin' / 'superclaude')] + list(default_args)
            if expand: argv = [os.path.expanduser(x) for x in argv]
            paths.touch_stamp(stamp, now); return bool(argv and ext.start_detached(argv))
    except (OSError, ValueError): return False
def maybe_refresh_agents(now=None) -> bool: return maybe_spawn('agents-refresh.lock', 'agents-refresh-at', AGENTS_REFRESH_INTERVAL, 'COMPANY_AGENTS_REFRESH', ['status-refresh'], now, expand=True)
def maybe_refresh_agy(now=None) -> bool: return maybe_spawn('agy-refresh.lock', 'agy-refresh-at', AGY_REFRESH_INTERVAL, 'COMPANY_AGY_USAGE_REFRESH', ['agy-usage'], now, expand=True)
def maybe_refresh_grok(now=None) -> bool: return maybe_spawn('grok-refresh.lock', 'grok-refresh-at', GROK_REFRESH_INTERVAL, 'COMPANY_GROK_REFRESH', ['grok-usage'], now, expand=True)
def of(person, snap, report) -> tuple:
    if person.get('role') != 'helper' and person.get('engine') == 'Agy': from . import agyrun; return agyrun.status_of(person, report)
    cat, text = _of(person, snap, report)
    if cat not in ('busy', 'wait', 'hot', 'quota', 'none', 'ext') and (ctx_cached(person['sid']) or 0) > HANDOFF_AT: text += ' · 该换班'
    if person.get('role') != 'helper' and person.get('id'):
        st_doc = paths.cached_json(paths.agy_state_dir(person['id']) / 'state.json'); skip = str(st_doc.get('align_skip') or '') if isinstance(st_doc, dict) else ''
        if skip: text = '没切到Agy：%s · %s' % (re.split('[：（(，]', skip)[0].strip(), text)
    return cat, text
def _of(person, snap, report) -> tuple:
    if person.get('role') == 'helper':
        rows = [r for r in snap.get('assists', ()) if isinstance(r, dict) and r.get('engine') == person.get('engine') and isinstance(r.get('dept'), str)]
        if rows: depts = {r.get('dept') for r in rows}; return ('busy', '帮 %d 个部门' % len(depts)) if len(depts) > 1 else ('busy', '帮 %s' % rows[0].get('dept', ''))
        return ('busy', '在忙') if person.get('engine') in snap.get('helpers', ()) else ('ext', '')
    sid = person.get('sid')
    if not sid: return 'none', '没有会话'
    s = snap['by_sid'].get(sid)
    if s and s.get('busy'):
        st_doc = paths.cached_json(paths.agy_state_dir(person['id']) / 'state.json') if person.get('id') else None
        note = str(st_doc.get('note') or '').strip() if isinstance(st_doc, dict) else ''; note_at = paths.try_or(lambda: float(st_doc.get('note_at') or 0), 0.0, (TypeError, ValueError)) if isinstance(st_doc, dict) else 0.0
        act = claude_activity(sid) or {}; started = paths.try_or(lambda: float(act.get('started') or 0.0), 0.0, (TypeError, ValueError)); now_ts = time.time()
        tag = note if (note and (note_at >= started or (not started and 0 <= now_ts - note_at < 7200))) else str(act.get('phase') or '')
        if not tag: return 'busy', '在忙'
        mins = int((now_ts - started) // 60) if (started > 0 and now_ts - started >= 60) else 0; return 'busy', ('在忙·%s %dm' % (tag, mins) if mins > 0 else '在忙·%s' % tag)
    limit = limit_cached(sid)
    if limit: from . import resume; return 'quota', resume.limit_label(limit)
    if s:
        if s.get('waiting'): return 'wait', '等回话'
        if s.get('failed'): return 'hot', '出错'
    return report_status(person, report) or (('idle', '空闲') if s and s.get('alive') else ('off', '没开'))
def report_status(person, report, now=None) -> Optional[tuple]:
    at = person.get('expect_at')
    if isinstance(at, (int, float)) and (not report or report['mtime'] < at) and (time.time() if now is None else now) - at > _grace(): return 'hot', '没交汇报'
    if report:
        if not report.get('ok'): return 'hot', '汇报格式不对'
        state = report.get('state')
        if state == '卡住了': return 'hot', state
        if state in ('等回答', '等验收'): return 'wait', state
        if state == '做完了': return 'report', state
    return None
def outside_waiting(snap, doc) -> int:
    everyone = doc['people'] + doc.get('archived', []); mine = {p.get('sid') for p in everyone} | {x for p in everyone for x in p.get('old_sids') or ()}
    return sum(1 for sid, s in snap['by_sid'].items() if s.get('waiting') and sid not in mine)
def has_transcript(sid) -> bool: return _transcript(sid) is not None
def session_exists(sid, snap) -> bool: s = snap['by_sid'].get(sid) or {}; return bool(s.get('kind') == 'background' and s.get('job')) or has_transcript(sid)
def _transcript(sid): return next(paths.projects_dir().glob('*/%s.jsonl' % sid), None)
def _stat_key(path):
    try: st = path.stat(); return st.st_mtime_ns, st.st_size
    except OSError: return None
def ctx_cached(sid) -> Optional[int]: return _file_cached(_ctx, sid, _tokens)
def limit_cached(sid) -> Optional[dict]: from . import resume; return _file_cached(_lim, sid, lambda path: resume.limit_event(sid, path))
def _clean_text(s: str) -> str: s = re.sub(r'\[([^\]]+)\]\(file://[^)]+\)', r'\1', str(s or '').split('——公司的规矩——', 1)[0]); return re.sub(r'file:///[^\s)]+/([^/\s)]+)', r'\1', s).strip()
def _parse_ts(raw) -> float: return paths.try_or(lambda: datetime.fromisoformat(str(raw).replace('Z', '+00:00')).timestamp(), 0.0, (ValueError, TypeError, AttributeError))
def _read_claude_act(path) -> dict:
    phase, started, task, steps = '', 0.0, '', []
    for line in reverse_lines(path, limit=131072):
        try: rec = json.loads(line)
        except (ValueError, RecursionError): continue
        if not isinstance(rec, dict) or rec.get('isMeta'): continue
        msg = rec.get('message'); ts, rtype, c = _parse_ts(rec.get('timestamp')), rec.get('type'), (msg.get('content') if isinstance(msg, dict) else None); hm = time.strftime('%H:%M', time.localtime(ts)) if ts > 0 else ''
        if rtype == 'assistant' and isinstance(c, list):
            for b in reversed(c):
                if not isinstance(b, dict): continue
                if b.get('type') == 'tool_use':
                    tname, inp = str(b.get('name') or '').lower(), (b.get('input') if isinstance(b.get('input'), dict) else {}); lbl = next((v for ks, v in _CLAUDE_PHASE if any(k in tname for k in ks)), '调工具' if tname else '')
                    if lbl and not phase: phase = lbl
                    if len(steps) < 6 and lbl:
                        desc = str(inp.get('description') or inp.get('file_path') or inp.get('path') or inp.get('pattern') or inp.get('command') or '').strip().strip('"\'')
                        if '/' in desc and ' ' not in desc: desc = os.path.basename(desc.rstrip('/'))
                        s_item = '%s  ▸ [%s] %s' % (hm or '··:··', lbl, ' '.join(desc.split())[:62] or b.get('name', ''))
                        if not steps or steps[-1] != s_item: steps.append(s_item)
                elif b.get('type') == 'text' and len(steps) < 6:
                    txt = ' '.join(_clean_text(b.get('text') or '').replace('**', '').split())
                    if txt: steps.append('%s  • %s' % (hm or '··:··', txt[:66] + ('…' if len(txt) > 66 else '')))
        elif rtype == 'user':
            utxt = c if isinstance(c, str) else '\n'.join(str(b.get('text') or '') for b in (c if isinstance(c, list) else ()) if isinstance(b, dict) and b.get('type') == 'text')
            if '<task-notification>' in utxt:
                if not started and ts: started = ts
                m_sum = re.search(r'<summary>([\s\S]*?)</summary>', utxt)
                if m_sum and not task: task = '后台任务回执：' + ' '.join(_clean_text(m_sum.group(1)).split())[:76]
                continue
            utxt = _clean_text(utxt)
            if utxt:
                if not started: started = ts
                if not task or task.startswith('后台任务回执：'): task = ' '.join(utxt.split())[:88]
        if started and task and not task.startswith('后台任务回执：') and phase and len(steps) >= 4: break
    steps.reverse(); return {'phase': phase, 'started': started, 'task': task, 'steps': steps[-4:]}
def claude_activity(sid) -> Optional[dict]: return _file_cached(_act, sid, _read_claude_act) if sid else None
def _file_cached(store, sid, read):
    pdir = paths.projects_dir(); skey = (pdir, sid); hit = store.get(skey); path = hit and hit[0]; key = path and _stat_key(path)
    if not key:
        if hit: store.pop(skey, None)
        pdir_key, now = _stat_key(pdir), time.monotonic(); miss = _miss.get(skey)
        if miss is not None and miss[1] == pdir_key and now < miss[0]: return None
        path = _transcript(sid); key = path and _stat_key(path)
        if not key: _miss[skey] = (now + MISS_TTL, pdir_key); return None
        _miss.pop(skey, None)
    if hit and hit[:2] == (path, key): return hit[2]
    n = read(path); store[skey] = (path, key, n); return n
def last_active(sid) -> Optional[float]:
    path = _transcript(sid)
    for line in reverse_lines(path) if path else ():
        try: return datetime.fromisoformat(json.loads(line)['timestamp'].replace('Z', '+00:00')).timestamp()
        except (ValueError, RecursionError, KeyError, TypeError, AttributeError): continue
    return None
def context_tokens(sid) -> Optional[int]: path = _transcript(sid); return _tokens(path) if path else None
def reverse_lines(path, limit=8 * 1024 * 1024):
    chunk = 256 * 1024
    try:
        with open(path, 'rb') as f:
            pos = f.seek(0, os.SEEK_END); end, carry = pos, []
            while pos > 0 and end - pos < limit:
                n = min(chunk, pos); pos -= n; f.seek(pos); data = f.read(n)
                if b'\n' not in data and pos > 0: carry.append(data); continue
                if carry: carry.append(data); data = b''.join(reversed(carry)); carry.clear()
                lines = data.split(b'\n')
                if pos > 0: carry.append(lines[0]); lines = lines[1:]
                yield from reversed(lines)
    except OSError: return
def _tokens(path) -> Optional[int]:
    for line in reverse_lines(path):
        if b'"usage"' not in line: continue
        try:
            rec = json.loads(line); u = rec['message']['usage']
            if rec.get('type') == 'assistant': return sum(int(u.get(k) or 0) for k in ('input_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens'))
        except (ValueError, RecursionError, KeyError, TypeError, AttributeError): continue
    return None
