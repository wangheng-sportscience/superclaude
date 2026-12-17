"""Claude 当前组织、组织切换观测和各组织自己的额度快照。"""
import copy, fcntl, json, os, re, time
from . import paths
LOCK_WAIT = 1.0
def _blank(): return {'uuid': None, 'name': '', 'type': '', 'switched_at': None, 'orgs': {}}
def _number(v): return v if type(v) in (int, float) else None
def _pair(v): return list(v) if isinstance(v, (list, tuple)) and len(v) == 2 else [None, None]
def _usage_before_config(lim, cfg_ns): return bool(lim.get('mtime_ns') and cfg_ns and lim['mtime_ns'] <= cfg_ns)
def current():
    def parse(doc):
        acc = (doc.get('oauthAccount') if isinstance(doc, dict) else None) or {}
        uuid, name, kind, tier = (acc.get(k) for k in ('organizationUuid', 'organizationName', 'organizationType', 'userRateLimitTier'))
        if not (isinstance(uuid, str) and uuid.strip() and isinstance(name, str) and isinstance(kind, str)): return None
        return {'uuid': uuid, 'name': name, 'type': kind, **({'tier': tier} if isinstance(tier, str) else {})}
    res = paths.cached_json(paths.claude_config(), parse); return dict(res) if res else None
def cached(): state = paths.cached_json(paths.org_state_file(), lambda d: d if isinstance(d, dict) else None); return copy.deepcopy(state) if state is not None else _blank()
def merge_pool(prev, cur, now):
    p_pct, p_rst = (_number(x) for x in _pair(prev)); c_pct, c_rst = (_number(x) for x in _pair(cur))
    if type(now) in (int, float) and p_rst is not None and now > p_rst: p_pct = p_rst = None
    if c_pct is None: return [p_pct, p_rst] if p_rst is not None else [None, None]
    if p_rst is not None and c_rst is not None and c_rst > p_rst + 60: return [c_pct, c_rst]
    if p_pct is None or p_rst is None or (type(now) in (int, float) and c_rst is not None and now > c_rst): return [c_pct, c_rst]
    return [p_pct, p_rst] if p_pct > c_pct else [c_pct, c_rst if c_rst is not None else p_rst]
def effective_limits(limits, state, now):
    base = {'five': (None, None), 'week': (None, None), 'age': None, 'mtime': None}; limits = dict(base, **limits) if isinstance(limits, dict) else base
    state = cached() if state is None else state; orgs = state.get('orgs') if isinstance(state, dict) and isinstance(state.get('uuid'), str) else None
    entry = orgs.get(state['uuid']) if isinstance(orgs, dict) else None
    if not isinstance(entry, dict): return limits
    switched, seen, mtime = _number(state.get('switched_at')), _number(entry.get('seen_at')), _number(limits.get('mtime')); prev_seen = state.get('seen')
    cfg_ns = prev_seen[1][0] if (isinstance(prev_seen, list) and len(prev_seen) >= 2 and isinstance(prev_seen[1], list) and prev_seen[1]) else None
    if switched is not None and (mtime is None or mtime <= switched or _usage_before_config(limits, cfg_ns)):
        if not any(u != state['uuid'] and isinstance(v, dict) for u, v in orgs.items()): return limits
        return dict(limits, five=tuple(merge_pool(entry.get('five'), (None, None), now)), week=tuple(merge_pool(entry.get('week'), (None, None), now)))
    if switched is not None and (seen is None or seen < switched): return limits
    return dict(limits, five=tuple(merge_pool(entry.get('five'), limits.get('five'), now)), week=tuple(merge_pool(entry.get('week'), limits.get('week'), now)))
def _write(state):
    path = paths.org_state_file(); path.parent.mkdir(parents=True, exist_ok=True); tmp = path.with_name('%s.%d.tmp' % (path.name, os.getpid()))
    try:
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8'); os.replace(str(tmp), str(path)); st = path.stat()
        paths._json_cache[str(path)] = ((st.st_mtime_ns, st.st_size, st.st_ino), copy.deepcopy(state))
    except Exception: tmp.unlink(missing_ok=True); raise
def observe(now, limits):
    try:
        lock = paths.cache_dir() / 'claude-orgs.lock'; lock.parent.mkdir(parents=True, exist_ok=True)
        with open(str(lock), 'a') as f:
            end = time.monotonic() + LOCK_WAIT
            while True:
                try: fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB); break
                except BlockingIOError:
                    if time.monotonic() >= end: return cached()
                    time.sleep(0.02)
            return _observe(now, limits)
    except Exception: return cached()
def _observe(now, limits):
    state = cached()
    try:
        try: cst = paths.claude_config().stat(); cfg_k = [cst.st_mtime_ns, cst.st_size]
        except OSError: cfg_k = None
        lim = limits if isinstance(limits, dict) else {}; lim_sig = [_number(lim.get('mtime')), _pair(lim.get('five')), _pair(lim.get('week'))]; seen = state.get('seen')
        if (cfg_k and type(now) in (int, float) and isinstance(seen, list) and len(seen) == 3
                and type(seen[0]) in (int, float) and abs(now - seen[0]) < 5.0 and seen[1] == cfg_k and seen[2] == lim_sig):
            return state
        info = current()
        if info is None: return state
        out = dict(state); out.pop('tier', None); out.update(info); old_uuid = state.get('uuid')
        out['switched_at'] = (None if not (isinstance(old_uuid, str) and old_uuid) else now if old_uuid != info['uuid']
                              else (out['switched_at'] if type(out.get('switched_at')) in (int, float) else None))
        orgs = dict(state['orgs']) if isinstance(state.get('orgs'), dict) else {}; entry = dict(orgs[info['uuid']]) if isinstance(orgs.get(info['uuid']), dict) else {}
        entry.update({'name': info['name'], 'type': info['type']})
        if info.get('tier'): entry['tier'] = info['tier']
        else: entry.pop('tier', None)
        for k, dft in (('five', [None, None]), ('week', [None, None]), ('seen_at', None)): entry.setdefault(k, dft)
        mtime, sw = _number(lim.get('mtime')), out.get('switched_at')
        if sw is None or (mtime is not None and mtime > sw and not _usage_before_config(lim, cfg_k[0] if cfg_k else None)):
            entry.update({'five': merge_pool(entry.get('five'), lim.get('five'), now), 'week': merge_pool(entry.get('week'), lim.get('week'), now), 'seen_at': now})
        orgs[info['uuid']] = entry; out['orgs'] = orgs
        if cfg_k and type(now) in (int, float): out['seen'] = [now, cfg_k, lim_sig]
        _write(out); return out
    except Exception: return locals().get('out', state)
def _name_and_tag(d):
    name = d.get('name') if isinstance(d.get('name'), str) else ''; m = re.search(r'max_(\d+)x', str(d.get('tier') or ''))
    tag = '个人' if '@' in name else '团队' if d.get('type') == 'claude_team' else ''; return ('Claude' + ('×' + m.group(1) if m else ''), tag) if (tag or m) else (name, '')
def label(info, width, other=None):
    info = info if isinstance(info, dict) else {}; orgs = info.get('orgs')
    if isinstance(orgs, dict) and isinstance(info.get('uuid'), str) and info['uuid']:
        target = dict(orgs[info['uuid']]) if isinstance(orgs.get(info['uuid']), dict) else {}
        target.update({k: info[k] for k in ('name', 'type', 'tier') if isinstance(info.get(k), str)})
        peers = [v for u, v in orgs.items() if u != info['uuid'] and isinstance(v, dict)]
    else: target, peers = info, []
    if isinstance(other, dict): peers = [v for v in other['orgs'].values() if v is not info and isinstance(v, dict)] if isinstance(other.get('orgs'), dict) else [other]
    elif isinstance(other, (list, tuple)): peers = [v for v in other if isinstance(v, dict)]
    base, tag = _name_and_tag(target); text = base + ' ' + tag if (tag and any(_name_and_tag(p)[0] == base for p in peers)) else base
    from . import render
    w = paths.try_or(lambda: max(0, int(width)), 0, (TypeError, ValueError, OverflowError)); return render.clip(text, w)
