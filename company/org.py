"""Claude 当前组织、组织切换观测和各组织自己的额度快照。"""
import fcntl
import json
import re
import os
import time

from . import paths


def _blank():
    return {'uuid': None, 'name': '', 'type': '', 'switched_at': None, 'orgs': {}}


def current():
    try:
        doc = json.loads(paths.claude_config().read_text(encoding='utf-8'))
        account = doc.get('oauthAccount') or {}
        keys = ('organizationUuid', 'organizationName', 'organizationType')
        if any(key not in account for key in keys):
            return None
        uuid, name, kind = (account[key] for key in keys)
        if not isinstance(uuid, str) or not uuid.strip() or not isinstance(name, str) or not isinstance(kind, str):
            return None
        tier = account.get('userRateLimitTier')   # 如 default_claude_max_5x：额度区据此写「Max×5」
        return {'uuid': uuid, 'name': name, 'type': kind, **({'tier': tier} if isinstance(tier, str) else {})}
    except Exception:
        return None


def cached():
    try:
        state = json.loads(paths.org_state_file().read_text(encoding='utf-8'))
        return state if isinstance(state, dict) else _blank()
    except Exception:
        return _blank()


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
    if switched is not None and ((mtime is not None and mtime <= switched) or (seen is None or seen < switched)):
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
        with open(str(lock), 'w') as f:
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
        info = current()
        if info is None:
            return state
        out = dict(state)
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
        entry.setdefault('five', [None, None])
        entry.setdefault('week', [None, None])
        entry.setdefault('seen_at', None)
        limits = limits if isinstance(limits, dict) else {}
        mtime = _number(limits.get('mtime'))
        age = _number(limits.get('age'))
        if mtime is None and age is not None and type(now) in (int, float):
            mtime = now - age
        switched_at = out.get('switched_at')
        if switched_at is None or (mtime is not None and mtime > switched_at):
            entry.update({
                'five': merge_pool(entry.get('five'), limits.get('five'), now),
                'week': merge_pool(entry.get('week'), limits.get('week'), now),
                'seen_at': now,
            })
        orgs[info['uuid']] = entry
        out['orgs'] = orgs
        _write(out)
        return out
    except Exception:
        return locals().get('out', state)


def label(info, width):
    info = info if isinstance(info, dict) else {}
    name = info.get('name') if isinstance(info.get('name'), str) else ''
    kind = info.get('type')
    m = re.search(r'max_(\d+)x', str(info.get('tier') or ''))
    mult = ' Max×' + m.group(1) if m else ''   # 老板 12-17：「团队 Max×5」「个人 Max×20」，倍数取自登录信息里的额度档位
    if '@' in name:
        text = '个人' + (mult or (' Max' if kind == 'claude_max' else ' Pro' if kind == 'claude_pro' else ''))
    elif kind == 'claude_team':
        text = '团队' + mult   # ponytail: 两个同档位的团队号会同名，真有了再区分
    else:
        text = name
    from . import render
    try:
        width = max(0, int(width))
    except (TypeError, ValueError, OverflowError):
        width = 0
    return render.clip(text, width)
