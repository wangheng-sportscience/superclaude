"""会话状态：取 `claude agents` 快照并缓存，合成每个人在任务栏上的状态，读会话历史长度。"""
import fcntl
import json
import os
import re
import shlex
import sys
import time
from datetime import datetime
from typing import Optional

from . import assist, card, ext, paths

CACHE_TTL = 4  # 状态缓存有效期（秒）
REPORT_GRACE = 60  # 派活之后这么多秒还没有新汇报、又不在忙，就算「没交汇报」
HANDOFF_AT = card.HANDOFF_AT  # 历史超过这么多 token、又没事等着他时，任务栏这一行提示该换班
AGY_REFRESH_INTERVAL = 600
GROK_REFRESH_INTERVAL = 1800   # 抄一次要开一回 Grok 界面（十几秒），周额度也走得慢，半小时一次够了
NET_LABEL = '连不上模型'   # 停在连接报错上的会话，任务栏那一格写这个（resume.limit_label 用；render 靠它不把这种算进「额度用完」）


def _grace():
    """派活后多少秒算「没交汇报」。COMPANY_REPORT_GRACE 只给试验脚本调短用，写坏了照默认。"""
    try:
        return float(os.environ.get('COMPANY_REPORT_GRACE') or REPORT_GRACE)
    except ValueError:
        return REPORT_GRACE


def _cache_file():
    return paths.cache_dir() / 'status.json'


def _parse(rows) -> dict:
    """把 claude agents 的原始行换算成 S；同一个 sid 多行时有 pid 的优先。"""
    all_, by_sid = [], {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        s = {
            'sid': r.get('sessionId'), 'name': r.get('name'), 'kind': r.get('kind'),
            'job': r.get('id') or None, 'alive': bool(r.get('pid')),
            'status': r.get('status'), 'state': r.get('state'),
            # 12-04：App leader 进程没了，state 还停在 working，被当成在忙，拍板回话一直不送。没有进程的不算在忙
            # 12-11：数据组 leader 进程在、status=idle，state 却停在 working，照样被当成在忙。status 有值就只信它，没值才退回看 state
            'busy': r.get('status') == 'busy' or (r.get('status') is None and r.get('state') == 'working' and bool(r.get('pid'))),
            'nostatus': r.get('status') is None,   # 这时的「在忙」是按 state 猜的，换班要再看它多久没动静
            'waiting': r.get('status') == 'waiting' or r.get('state') == 'blocked',
            'failed': r.get('state') == 'failed',
        }
        all_.append(s)
        old = by_sid.get(s['sid'])
        if s['sid'] and (old is None or (s['alive'] and not old['alive'])):
            by_sid[s['sid']] = s
    return {'by_sid': by_sid, 'all': all_}


def _read_cache() -> Optional[dict]:
    """坏的、半截的缓存当作没有。failed：这份是上一次查失败时留下的旧状态。"""
    try:
        c = json.loads(_cache_file().read_text(encoding='utf-8'))
        if not isinstance(c.get('by_sid'), dict) or not isinstance(c.get('all'), list):
            return None
        by_sid = {k: v for k, v in c['by_sid'].items() if isinstance(k, str) and isinstance(v, dict)}
        all_ = [x for x in c['all'] if isinstance(x, dict)]
        return {'at': float(c['at']), 'by_sid': by_sid, 'all': all_, 'failed': bool(c.get('failed')),
                'helpers': list(c.get('helpers') or []), 'assists': list(c.get('assists') or [])}   # 旧版缓存没有这两项
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return None


def _write_cache(snap: dict) -> None:
    f = _cache_file()
    tmp = f.with_name('%s.%d.tmp' % (f.name, os.getpid()))  # 多个进程同时写，临时名要各不相同
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(snap, ensure_ascii=False), encoding='utf-8')
        os.replace(tmp, f)
    except OSError:
        pass  # 缓存写不了不影响本次结果


def snapshot(max_age=CACHE_TTL) -> dict:
    # 十几个任务栏常在同一秒发现缓存过期：加锁排队，只有第一个去查，后面的用它刚查到的。
    # 查失败也记一笔（留着旧状态、标过期），有效期内别人不再一个接一个去查
    try:
        lock = paths.cache_dir() / 'status.lock'
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(str(lock), 'w') as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            cached = _read_cache()
            if cached and 0 <= time.time() - cached['at'] < max_age:
                return dict(cached, stale=cached['failed'])
            try:
                snap = dict(_parse(ext.agents(True)), at=time.time(), failed=False, helpers=ext.helpers_busy())
            except ext.ExtError:
                snap = dict(cached or {'by_sid': {}, 'all': []}, at=time.time(), failed=True)
            snap['assists'] = assist.active()
            _write_cache(snap)
            return dict(snap, stale=snap['failed'])
    except OSError:
        cached = _read_cache()
        snap = dict(cached or {'at': time.time(), 'by_sid': {}, 'all': [], 'helpers': []})
        snap.setdefault('assists', [])
        snap['failed'] = True
        return dict(snap, stale=True)


def _maybe_refresh(name, interval, argv, now) -> bool:
    """到间隔就在后台起一次 argv；十几个任务栏共用一个时间戳，只起一次。拿不到锁、文件或命令有问题都静默跳过。"""
    now = time.time() if now is None else now
    lock = paths.cache_dir() / (name + '-refresh.lock')
    stamp = paths.cache_dir() / (name + '-refresh-at')
    try:
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(str(lock), 'a') as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                if 0 <= now - stamp.stat().st_mtime < interval:
                    return False
            except OSError:
                pass
            argv = [os.path.expanduser(x) for x in argv()]
            stamp.touch(exist_ok=True)
            os.utime(str(stamp), (now, now))
            return bool(argv and ext.start_detached(argv))
    except (OSError, ValueError):
        return False


def maybe_refresh_agy(now=None) -> bool:
    """到 600 秒就在后台调一次 superclaude agy-usage 刷新 agy 额度缓存。"""
    command = os.environ.get('COMPANY_AGY_USAGE_REFRESH')
    return _maybe_refresh('agy', AGY_REFRESH_INTERVAL, lambda: shlex.split(command) if command
                          else [sys.executable, str(paths.repo() / 'bin' / 'superclaude'), 'agy-usage'], now)


def maybe_refresh_grok(now=None) -> bool:
    """到半小时就去 Grok 界面里抄一次额度（company/grokusage.py）。"""
    command = os.environ.get('COMPANY_GROK_REFRESH')
    return _maybe_refresh('grok', GROK_REFRESH_INTERVAL, lambda: shlex.split(command) if command
                          else [sys.executable, str(paths.repo() / 'bin' / 'superclaude'), 'grok-usage'], now)


def of(person, snap, report) -> tuple:
    """（类别，文字）。历史太长、又不在忙也没事等他的，文字后加「该换班」，类别不变。"""
    if person.get('role') != 'helper' and person.get('engine') == 'Agy':
        from . import agyrun
        return agyrun.status_of(person, report)
    cat, text = _of(person, snap, report)
    if cat not in ('busy', 'wait', 'hot', 'quota', 'none', 'ext') and (ctx_cached(person['sid']) or 0) > HANDOFF_AT:
        text += ' · 该换班'
    if person.get('role') != 'helper' and person.get('id'):
        from . import agyrun
        skip = str(agyrun.read_state(person['id']).get('align_skip') or '')
        if skip:   # 部门已换 agy、这人还没切过去：关键字放最前（状态列只有 25 列），原因整句在点开它那一屏
            text = '没切到agy：%s · %s' % (re.split('[：（(，]', skip)[0].strip(), text)
    return cat, text


def _of(person, snap, report) -> tuple:
    """外包读 assists / helpers；其他人读会话的 busy/waiting/failed/alive 和汇报。"""
    if person.get('role') == 'helper':
        rows = [r for r in snap.get('assists', ()) if isinstance(r, dict) and r.get('engine') == person.get('engine')
                and isinstance(r.get('dept'), str)]
        if rows:
            depts = {r.get('dept') for r in rows}
            return ('busy', '帮 %d 个部门' % len(depts)) if len(depts) > 1 else ('busy', '帮 %s' % rows[0].get('dept', ''))
        return ('busy', '在忙') if person.get('engine') in snap.get('helpers', ()) else ('ext', '')
    sid = person.get('sid')
    if not sid:
        return 'none', '没有会话'
    s = snap['by_sid'].get(sid)
    if s:
        if s.get('busy'):
            return 'busy', '在忙'
    limit = limit_cached(sid)   # 卡在额度上的会话也是 blocked，别显示成「等回话」让他以为在等他
    if limit:
        from . import resume
        return 'quota', resume.limit_label(limit)
    if s:
        if s.get('waiting'):
            return 'wait', '等回话'
        if s.get('failed'):
            return 'hot', '出错'
    # 派过活（call 记下了派出时刻）却没有比它新的汇报：停了没写、额度用完、中途出错都走到这里，不能显示上一件事的汇报
    at = person.get('expect_at')
    if isinstance(at, (int, float)) and (not report or report['mtime'] < at) and time.time() - at > _grace():
        return 'hot', '没交汇报'
    if report:
        if not report.get('ok'):
            return 'hot', '汇报格式不对'
        state = report.get('state')
        if state == '卡住了':
            return 'hot', state
        if state in ('等回答', '等验收'):
            return 'wait', state
        if state == '做完了':
            return 'report', state
    if s and s.get('alive'):
        return 'idle', '空闲'
    return 'off', '没开'


def outside_waiting(snap, doc) -> int:
    """花名册以外（当前和下岗的会话都不算）、在等人回话的会话数。"""
    everyone = doc['people'] + doc.get('archived', [])   # 收工的人也不算
    mine = {p.get('sid') for p in everyone} | {x for p in everyone for x in p.get('old_sids') or ()}   # 换班下岗的旧会话不算
    return sum(1 for sid, s in snap['by_sid'].items() if s.get('waiting') and sid not in mine)


def has_transcript(sid) -> bool:
    return _transcript(sid) is not None


def session_exists(sid, snap) -> bool:
    """叫得回来的会话：有对话记录，或者登记在后台会话列表里（有后台编号）。
    刚转到后台、一句话没说就被停掉的还没有自己的对话记录，照样叫得回来、记得之前的事（11-18 实测），不能当成没有会话。"""
    s = snap['by_sid'].get(sid) or {}
    return bool(s.get('kind') == 'background' and s.get('job')) or has_transcript(sid)


def _transcript(sid):
    return next(paths.projects_dir().glob('*/%s.jsonl' % sid), None)


def _stat_key(path):
    try:
        st = path.stat()
        return st.st_mtime_ns, st.st_size
    except OSError:
        return None


# 会话 ID -> (对话记录文件, (修改时间, 大小), 历史长度)。和 moved._seen 同一个做法。
# ponytail: 没有对话记录的会话每次都重找一遍（同 moved）；这种人多了再记「没找到」
_ctx = {}
_lim = {}


def ctx_cached(sid) -> Optional[int]:
    """context_tokens 加进程内缓存：对话记录的路径、修改时间、大小都没变就不重读。十几个任务栏每秒都在算，不能每次读文件尾。"""
    return _file_cached(_ctx, sid, _tokens)


def limit_cached(sid) -> Optional[dict]:
    """卡在额度上的那一次（resume.limit_event），同样只在对话记录变了才重读。"""
    from . import resume   # resume 引用了 status：放这里免得循环引用
    return _file_cached(_lim, sid, lambda path: resume.limit_event(sid))


def _file_cached(store, sid, read):
    hit = store.get(sid)
    path = hit and hit[0]
    key = path and _stat_key(path)
    if not key:   # 第一次看，或者文件不在原处了：重新找
        path = _transcript(sid)
        key = path and _stat_key(path)
        if not key:
            return None
    if hit and hit[:2] == (path, key):
        return hit[2]
    n = read(path)   # 先取修改时间再读：读的时候又写了，下次时间对不上会重读，不会把旧数记成新的
    store[sid] = (path, key, n)
    return n


def last_active(sid) -> Optional[float]:
    """这个会话最后一次有动静的时间：对话记录里最后一条带时间的记录。找不到回 None。
    不看文件修改时间：会话停着时文件也会被改写（11-30 某部门 leader 停在 15:25，文件 17:15 还被动过）。"""
    path = _transcript(sid)
    for line in reverse_lines(path) if path else ():
        try:
            return datetime.fromisoformat(json.loads(line)['timestamp'].replace('Z', '+00:00')).timestamp()
        except (ValueError, RecursionError, KeyError, TypeError, AttributeError):
            continue   # 不带时间的、半截的
    return None


def context_tokens(sid) -> Optional[int]:
    path = _transcript(sid)
    return _tokens(path) if path else None


def reverse_lines(path, limit=8 * 1024 * 1024):
    """从文件末尾往前，一行一行给出完整行（bytes，不含换行符）。文件可能几百 MB，所以最多只读尾部 limit 字节；读不了就什么也不给。"""
    chunk = 256 * 1024
    try:
        with open(path, 'rb') as f:
            pos = f.seek(0, os.SEEK_END)
            end, buf = pos, b''
            while pos > 0 and end - pos < limit:
                n = min(chunk, pos)
                pos -= n
                f.seek(pos)
                lines = (f.read(n) + buf).split(b'\n')
                buf, lines = (lines[0], lines[1:]) if pos > 0 else (b'', lines)  # 最前面一行可能不完整，留到下一轮
                yield from reversed(lines)
    except OSError:
        return


def _tokens(path) -> Optional[int]:
    """从会话记录文件末尾往前找最后一条带 usage 的 assistant 记录。"""
    for line in reverse_lines(path):
        if b'"usage"' not in line:
            continue
        try:
            rec = json.loads(line)
            u = rec['message']['usage']
            if rec.get('type') == 'assistant':
                return sum(int(u.get(k) or 0) for k in ('input_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens'))
        except (ValueError, RecursionError, KeyError, TypeError, AttributeError):
            continue  # 半截的或别种记录，跳过
    return None
