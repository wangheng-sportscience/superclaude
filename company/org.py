"""Claude 当前组织、组织切换观测和各组织自己的额度快照。"""
import copy
import fcntl
import json
import re
import os
import time

from . import paths

def _blank():
    return {'uuid': None, 'name': '', 'type': '', 'switched_at': None, 'orgs': {}}


def current():
    def parse(doc):
        account = (doc.get('oauthAccount') if isinstance(doc, dict) else None) or {}
        uuid, name, kind = (account.get(k) for k in ('organizationUuid', 'organizationName', 'organizationType'))
        if not (isinstance(uuid, str) and uuid.strip() and isinstance(name, str) and isinstance(kind, str)):
            return None
        tier = account.get('userRateLimitTier')   # 如 default_claude_max_5x：额度区据此写「Claude×5」
        return {'uuid': uuid, 'name': name, 'type': kind, **({'tier': tier} if isinstance(tier, str) else {})}

    res = paths.cached_json(paths.claude_config(), parse)
    return dict(res) if res else None


def cached():
    state = paths.cached_json(paths.org_state_file(), lambda d: d if isinstance(d, dict) else None)
    return copy.deepcopy(state) if state is not None else _blank()


def _number(value):
    return value if type(value) in (int, float) else None


def _pair(value):
    return list(value) if isinstance(value, (list, tuple)) and len(value) == 2 else [None, None]


def merge_pool(prev, cur, now):
    p_pct, p_rst = (_number(x) for x in _pair(prev))
    c_pct, c_rst = (_number(x) for x in _pair(cur))
    if type(now) in (int, float) and p_rst is not None and now > p_rst:
        p_pct, p_rst = None, None
    if c_pct is None:
        return [p_pct, p_rst] if p_rst is not None else [None, None]
    if p_rst is not None and c_rst is not None and c_rst > p_rst + 60:   # 重置时刻明显更晚：换了新窗口（如官方提前重置），不拿旧高水位压
        return [c_pct, c_rst]
    if p_pct is None or p_rst is None or (type(now) in (int, float) and c_rst is not None and now > c_rst):
        return [c_pct, c_rst]
    if p_pct > c_pct:
        return [p_pct, p_rst]
    return [c_pct, c_rst if c_rst is not None else p_rst]


def _usage_before_config(limits, cfg_ns):
    u_ns = limits.get('mtime_ns')
    return bool(u_ns and cfg_ns and u_ns <= cfg_ns)


def effective_limits(limits, state, now):
    base = {'five': (None, None), 'week': (None, None), 'age': None, 'mtime': None}
    limits = dict(base, **limits) if isinstance(limits, dict) else base
    state = cached() if state is None else state
    if not isinstance(state, dict) or not isinstance(state.get('uuid'), str):
        return limits
    orgs = state.get('orgs')
    entry = orgs.get(state['uuid']) if isinstance(orgs, dict) else None
    if not isinstance(entry, dict):
        return limits
    switched, seen, mtime = _number(state.get('switched_at')), _number(entry.get('seen_at')), _number(limits.get('mtime'))
    has_other = any(u != state['uuid'] and isinstance(v, dict) for u, v in orgs.items())
    prev_seen = state.get('seen')
    cfg_ns = prev_seen[1][0] if (isinstance(prev_seen, list) and len(prev_seen) >= 2
                                 and isinstance(prev_seen[1], list) and prev_seen[1]) else None
    if switched is not None and (mtime is None or mtime <= switched or _usage_before_config(limits, cfg_ns)):
        if not has_other:
            return limits
        out = dict(limits)
        out['five'] = tuple(merge_pool(entry.get('five'), (None, None), now))
        out['week'] = tuple(merge_pool(entry.get('week'), (None, None), now))
        return out
    if switched is not None and (seen is None or seen < switched):
        return limits
    out = dict(limits)
    out['five'] = tuple(merge_pool(entry.get('five'), limits.get('five'), now))
    out['week'] = tuple(merge_pool(entry.get('week'), limits.get('week'), now))
    return out


def _write(state):
    path = paths.org_state_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name('%s.%d.tmp' % (path.name, os.getpid()))
    try:
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')
        os.replace(str(tmp), str(path))
        st = path.stat()
        paths._json_cache[str(path)] = ((st.st_mtime_ns, st.st_size), copy.deepcopy(state))
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


LOCK_WAIT = 1.0   # 秒：拿锁的进程卡住时最多等这么久，到点只读不写，别把任务栏刷新挂住


def observe(now, limits):
    try:
        lock = paths.cache_dir() / 'claude-orgs.lock'
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(str(lock), 'a') as f:
            end = time.monotonic() + LOCK_WAIT
            while True:   # 每个任务栏都来读改写：排队，拿到锁再读缓存，免得互相盖掉
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:   # 只有「别人占着」才等；flock 本身坏了走下面的 except，马上返回
                    if time.monotonic() >= end:
                        return cached()
                    time.sleep(0.02)
            return _observe(now, limits)
    except Exception:
        return cached()


def _observe(now, limits):
    state = cached()
    try:
        try:
            cst = paths.claude_config().stat()
            cfg_k = [cst.st_mtime_ns, cst.st_size]
        except OSError:
            cfg_k = None
        lim_dict = limits if isinstance(limits, dict) else {}
        lim_sig = [_number(lim_dict.get('mtime')), _pair(lim_dict.get('five')), _pair(lim_dict.get('week'))]
        seen = state.get('seen')
        if (cfg_k and type(now) in (int, float) and isinstance(seen, list) and len(seen) == 3
                and type(seen[0]) in (int, float) and abs(now - seen[0]) < 5.0
                and seen[1] == cfg_k and seen[2] == lim_sig):
            return state
        info = current()
        if info is None:
            return state
        out = dict(state)
        out.pop('tier', None)
        out.update(info)
        old_uuid = state.get('uuid')
        if not isinstance(old_uuid, str) or not old_uuid:
            out['switched_at'] = None
        elif old_uuid != info['uuid']:
            out['switched_at'] = now
        elif type(out.get('switched_at')) not in (int, float):
            out['switched_at'] = None
        orgs = state.get('orgs')
        orgs = dict(orgs) if isinstance(orgs, dict) else {}
        entry = orgs.get(info['uuid'])
        entry = dict(entry) if isinstance(entry, dict) else {}
        entry.update({'name': info['name'], 'type': info['type']})
        if info.get('tier'):
            entry['tier'] = info['tier']
        else:
            entry.pop('tier', None)
        entry.setdefault('five', [None, None])
        entry.setdefault('week', [None, None])
        entry.setdefault('seen_at', None)
        mtime = _number(lim_dict.get('mtime'))
        switched_at = out.get('switched_at')
        if switched_at is None or (mtime is not None and mtime > switched_at and not _usage_before_config(lim_dict, cfg_k[0] if cfg_k else None)):
            entry.update({
                'five': merge_pool(entry.get('five'), lim_dict.get('five'), now),
                'week': merge_pool(entry.get('week'), lim_dict.get('week'), now),
                'seen_at': now,
            })
        orgs[info['uuid']] = entry
        out['orgs'] = orgs
        if cfg_k and type(now) in (int, float):
            out['seen'] = [now, cfg_k, lim_sig]
        _write(out)
        return out
    except Exception:
        return locals().get('out', state)


def _name_and_tag(d):
    name = d.get('name') if isinstance(d.get('name'), str) else ''
    m = re.search(r'max_(\d+)x', str(d.get('tier') or ''))
    tag = '个人' if '@' in name else '团队' if d.get('type') == 'claude_team' else ''
    return ('Claude' + ('×' + m.group(1) if m else ''), tag) if (tag or m) else (name, '')


def label(info, width, other=None):
    info = info if isinstance(info, dict) else {}
    orgs = info.get('orgs')
    if isinstance(orgs, dict) and isinstance(info.get('uuid'), str) and info['uuid']:
        target = dict(orgs[info['uuid']]) if isinstance(orgs.get(info['uuid']), dict) else {}
        target.update({k: info[k] for k in ('name', 'type', 'tier') if isinstance(info.get(k), str)})
        peers = [v for u, v in orgs.items() if u != info['uuid'] and isinstance(v, dict)]
    else:
        target, peers = info, []
    if isinstance(other, dict):
        peers = ([v for v in other['orgs'].values() if v is not info and isinstance(v, dict)]
                 if isinstance(other.get('orgs'), dict) else [other])
    elif isinstance(other, (list, tuple)):
        peers = [v for v in other if isinstance(v, dict)]
    base, tag = _name_and_tag(target)
    text = base + ' ' + tag if (tag and any(_name_and_tag(p)[0] == base for p in peers)) else base
    from . import render
    try:
        width = max(0, int(width))
    except (TypeError, ValueError, OverflowError):
        width = 0
    return render.clip(text, width)
