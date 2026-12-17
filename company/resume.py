"""后台会话额度恢复后自动续接：认出卡在额度上的会话、判断额度是否恢复；也认停在连接报错上的会话，网络通了就叫。"""
import errno, fcntl, json, os, re, socket, time
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo
from . import call, decide, ext, moved, org, paths, render, roster, status
FIVE_HOURS, WAKE_COOLDOWN, INTERVAL, HOT = 5 * 3600, 1800, 60, 95; STOP_WAIT, PID_WAIT, SETTLE, POLL = 60, 30, 2, 0.5
CONTINUE_TEXT = ('Your claude.ai usage limit has reset. Continue the task you were working on when the limit was reached; ' 'do not repeat work that is already complete.\n\n'
                 '（superclaude 自动续接：额度已经恢复，之前「额度用完」的提示不再适用。接着干额度用完前手上那件事，已经做完的别重做。' '之前在后台跑的命令可能还在跑，也可能已经跑完，先看它们的输出文件再决定。干完照原来的规矩汇报。' '这条是系统在额度恢复后自动发的，不是老板的新指示。）')
NET_ERRORS = ('API Error: Connection refused', "API Error: Can't reach the API server", 'API Error: Connection lost mid-response')
NET_BLOCKED = "API Error: Request blocked before it reached Anthropic's API (HTTP 403)"; NET_COOLDOWN, NET_BACKOFF, NET_STREAK_RESET, NET_MAX_AGE = 300, 5, 6 * 3600, 12 * 3600
NET_TEXT = ('（superclaude 自动续接：刚才这台机器连不上模型接口（连接被拒绝、中途断开或网络出口被拦），那一轮断在半路，现在连得上了。' '接着干断线前手上那件事，已经做完的别重做。' '之前在后台跑的命令可能还在跑，也可能已经跑完，先看它们的输出文件再决定。干完照原来的规矩汇报。'
            '这条是系统在网络恢复后自动发的，不是老板的新指示。）')
_RESET = re.compile(r'resets (\d{1,2})(?::(\d{2}))?\s*(am|pm) \(([^)]+)\)')
_DATED_RESET = re.compile(r'\bresets\s+([A-Za-z]{3})\s+(\d{1,2})\s+at\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)\s+\(([^)]+)\)', re.I)
_MONTHS = {n: i for i, n in enumerate(('jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'), 1)}; _SHANGHAI = timezone(timedelta(hours=8))
_WHO = re.compile(r'hit your (.+?) limit')
def _ts(s) -> float: return datetime.fromisoformat(s.replace('Z', '+00:00')).astimezone(timezone.utc).timestamp()
def _blocks(rec): c = (rec.get('message') or {}).get('content'); return c if isinstance(c, list) else []
def _human(rec) -> bool:
    if rec.get('isMeta') or rec.get('isCompactSummary') or rec.get('toolUseResult'): return False
    c = (rec.get('message') or {}).get('content')
    if isinstance(c, str): return bool(c)
    kinds = [b.get('type') for b in _blocks(rec) if isinstance(b, dict)]; return 'text' in kinds and 'tool_result' not in kinds
def _first_text(rec) -> str: return str(next((b for b in _blocks(rec) if isinstance(b, dict) and b.get('type') == 'text'), {}).get('text', ''))
def _kind(rec) -> Optional[str]:
    if rec.get('type') == 'user':
        note = rec.get('usageLimitNote')
        if rec.get('isMeta') and note == 'wrap_up': return 'wrap_up'
        return 'release' if note == 'release' else ('human' if _human(rec) else None)
    if rec.get('type') == 'assistant' and rec.get('isApiErrorMessage'):
        text = _first_text(rec)
        if rec.get('error') == 'rate_limit' and text.startswith("You've hit your"): return 'hard'
        if (rec.get('error') == 'server_error' and text.startswith(NET_ERRORS)) or text.startswith(NET_BLOCKED): return 'net'
    return None
def _reset_ts(text, event_ts) -> Optional[float]:
    m = _RESET.search(text)
    if not m: return None
    try:
        at = datetime.fromtimestamp(event_ts, ZoneInfo(m.group(4)))
        clock = at.replace(hour=int(m.group(1)) % 12 + (12 if m.group(3) == 'pm' else 0), minute=int(m.group(2) or 0), second=0, microsecond=0)
    except (ValueError, KeyError, OSError): return None
    if clock <= at: clock += timedelta(days=1)
    cap = FIVE_HOURS if '5-hour' in text else 24 * 3600; return clock.timestamp() if clock.timestamp() - event_ts <= cap else None
def _dated_reset_ts(text, event_ts) -> Optional[float]:
    m = _DATED_RESET.search(text or '')
    if not m or m.group(6) != 'Asia/Shanghai': return None
    try:
        hour = int(m.group(3))
        if not 1 <= hour <= 12: return None
        at = datetime.fromtimestamp(event_ts, _SHANGHAI)
        clock = at.replace(month=_MONTHS[m.group(1).lower()], day=int(m.group(2)), hour=hour % 12 + (12 if m.group(5).lower() == 'pm' else 0),
                           minute=int(m.group(4) or 0), second=0, microsecond=0)
        if clock < at: clock = clock.replace(year=clock.year + 1)
        stamp = clock.timestamp()
    except (KeyError, TypeError, ValueError, OverflowError, OSError): return None
    return stamp if stamp - event_ts <= 8 * 86400 else None
def limit_label(event, now=None) -> str:
    if event.get('kind') == 'net': return status.NET_LABEL
    text = event.get('text') or ''; m = _WHO.search(text); who = m.group(1) if m else ''
    head = who + ' 用完' if who and 'hour' not in who and who.lower() != 'weekly' else '额度用完'; at = event.get('reset') or _dated_reset_ts(text, event['ts'])
    if not at: return head
    now = time.time() if now is None else now; return head + ' ' + time.strftime('%H:%M' if at - now < 20 * 3600 else '%m-%d %H:%M', time.localtime(at))
def _real_reply(rec) -> bool:
    model = (rec.get('message') or {}).get('model'); return rec.get('type') == 'assistant' and not rec.get('isApiErrorMessage') and bool(model) and model != '<synthetic>'
def limit_event(sid, path=None) -> Optional[dict]:
    path = status._transcript(sid) if path is None else path
    if not path: return None
    ran = False
    for line in status.reverse_lines(path):
        if b'"type"' not in line: continue
        if ran and b'usageLimitNote' not in line and b'isApiErrorMessage' not in line and (b'"user"' not in line or b'"tool_result"' in line): continue
        try:
            rec = json.loads(line); kind = _kind(rec)
            if kind in ('hard', 'net') and ran: return None
            if kind in ('wrap_up', 'hard', 'net'):
                ts, text = _ts(rec['timestamp']), (_first_text(rec) if kind != 'wrap_up' else '')
                ev = {'uuid': rec['uuid'], 'ts': ts, 'kind': kind, 'reset': _reset_ts(text, ts) if kind == 'hard' else None}
                if kind != 'wrap_up': ev['text'] = text
                return ev
            ran = ran or _real_reply(rec)
        except (ValueError, RecursionError, KeyError, TypeError, AttributeError): continue
        if kind: return None
    return None
def quota_ready(event_ts, limits, now) -> bool:
    if limits.get('age') is None or (limits['five'][0] is None and limits['week'][0] is None): return now >= event_ts + FIVE_HOURS
    for (pct, reset), window in ((limits['five'], FIVE_HOURS), (limits['week'], 7 * 86400)):
        if pct is not None and pct >= HOT and now < (reset or (event_ts + window)): return False
    if now - limits['age'] > event_ts: return True
    reset = limits['five'][1]; return bool(reset and reset > event_ts and now >= reset) or now >= event_ts + FIVE_HOURS
def _state_file(): return paths.cache_dir() / 'resume.json'
def save_state(state) -> None: roster._atomic_write(_state_file(), json.dumps(state))
def load_state(now, save=True) -> dict:
    try:
        s = json.loads(_state_file().read_text(encoding='utf-8')); f, done = s.get('failed'), s.setdefault('done', {})
        if (type(s.get('since')) in (int, float) and isinstance(f, dict) and all(type(v) is str for v in f.values())
                and isinstance(done, dict) and all(type(v) is str for v in done.values())):
            return s
    except (OSError, ValueError, AttributeError): pass
    s = {'since': now, 'failed': {}, 'done': {}}
    if save: save_state(s)
    return s
def net_up() -> bool:
    try: socket.create_connection(('api.anthropic.com', 443), timeout=5).close(); return True
    except OSError: return False
def pending(doc, state, retry_failed, now=None) -> list:
    now = time.time() if now is None else now; out = []
    for p in roster.people(doc):
        if p.get('engine', 'Claude') != 'Claude' or roster.target_engine(doc, p) != 'Claude': continue
        sid = p.get('sid')
        if not sid or p.get('archived'): continue
        e = limit_event(sid)
        if not e or e['ts'] <= state['since'] or (e['kind'] == 'net' and now - e['ts'] > NET_MAX_AGE): continue
        if not retry_failed and e['uuid'] in (state['failed'].get(sid), state['done'].get(sid)): continue
        out.append((p, e))
    return out
def _agent(rows, sid, job=None):
    ms = [r for r in rows if isinstance(r, dict) and r.get('sessionId') == sid and (job is None or r.get('id') == job)]
    return next((r for r in ms if r.get('pid')), ms[0] if ms else None)
def _due(event, limits) -> Optional[float]:
    if event['kind'] == 'hard': return event.get('reset') or _dated_reset_ts(event.get('text', ''), event['ts'])
    if event['kind'] == 'net': return event['ts'] + NET_COOLDOWN
    five = limits['five'][1]
    if five and event['ts'] < five <= event['ts'] + FIVE_HOURS: return five
    return (five - FIVE_HOURS) if (five and five - FIVE_HOURS > event['ts']) else (event['ts'] + FIVE_HOURS)
def stop_background(job: str, sid: str, pid: int) -> Optional[str]:
    ext.stop(job); deadline = time.monotonic() + STOP_WAIT
    while True:
        cur = paths.try_or(lambda: _agent(ext.agents(), sid, job), {'pid': pid}, ext.ExtError)
        if not cur or not cur.get('pid'): break
        if time.monotonic() >= deadline: return 'stop 后会话的 pid 一直没清掉'
        time.sleep(POLL)
    deadline = time.monotonic() + PID_WAIT
    while True:
        try: os.kill(pid, 0)
        except ProcessLookupError: break
        except PermissionError: pass
        if time.monotonic() >= deadline: return '原进程 %s 一直没退出' % pid
        time.sleep(POLL)
    time.sleep(SETTLE); return None
def wake_one(person: dict, even_attached=False, switched_at=None) -> tuple:
    try: lock = call._take_lock(person.get('dept') or '', person['name'])
    except call._CallError as e: return 'skip', str(e)
    try:
        try: doc0 = roster.load(); cur = roster.by_id(doc0, person['id'])
        except roster.LOAD_ERRORS: return 'skip', '花名册读不了'
        sid = person.get('sid')
        if not cur or cur.get('archived') or cur.get('sid') != sid or not sid: return 'skip', '花名册已经改了'
        person = cur; event = limit_event(sid)
        if event is None: return 'skip', '已经有人接着了'
        if (cur.get('expect_at') or 0) > event['ts']: return 'skip', '到限之后派过活'
        try: rows = ext.agents()
        except ext.ExtError: return 'skip', '查不到会话状态'
        snap = status._parse(rows)
        if any(x[0] == person['id'] for x in moved.find(doc0, snap)):
            moved.adopt(doc0, snap)
            try: cur = roster.by_id(roster.load(), person['id'])
            except roster.LOAD_ERRORS: return 'skip', '花名册读不了'
            if not cur or cur.get('archived') or not cur.get('sid'): return 'skip', '花名册已经改了'
            if cur['sid'] == sid: return 'skip', '转后台后的会话已被别的岗位占用'
            person, sid = cur, cur['sid']; event = limit_event(sid)
            if event is None: return 'skip', '已经有人接着了'
            if (person.get('expect_at') or 0) > event['ts']: return 'skip', '到限之后派过活'
        agent = _agent(rows, sid) or {}
        if agent.get('status') == 'busy': return 'skip', '会话正在忙'
        if agent.get('status') == 'waiting': return 'skip', '会话在等批准'
        pid = agent.get('pid')
        if pid and agent.get('kind') != 'background': return 'skip', '在跑的不是后台会话'
        job = agent.get('id') or sid[:8]; att = ext.attached(job, agent.get('name') or person.get('session') or person['name'], sid)
        if att is None: return 'skip', '查不到有没有人接着'
        if att and switched_at is not None and 0 <= time.time() - switched_at < 120: return 'skip', '刚切组织，给接着窗口的人留两分钟'
        if att and not even_attached: return 'skip', '有人接着'
        if pid:
            if not agent.get('id'): return 'fail', '在跑的会话没有后台编号，不能安全停止'
            err = stop_background(job, sid, pid)
            if err: return 'fail', err
        ext.bg_wake(sid, NET_TEXT if event['kind'] == 'net' else CONTINUE_TEXT)
    except ext.CopyStarted as e:
        new_sid = call._find_sid(e.job)
        try: roster.update(lambda d: call._repoint(d, person['id'], person.get('session'), new_sid))
        except roster.LOAD_ERRORS as ue: return 'fail', '另起了一份新会话（后台编号 %s），但花名册没改上：%s' % (e.job, ue)
        return ('copy', '另起了一份新会话（后台编号 %s），花名册已改指它' % e.job if new_sid else '另起了一份新会话（后台编号 %s），花名册里先只记了名字，没查到新会话 ID' % e.job)
    except ext.ExtError as e: return 'fail', str(e)
    finally: lock.close()
    return 'woke', '叫醒了，接着干'
def _write_log(person, text):
    path = paths.cache_dir() / 'resume.log'; path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path), 'a', encoding='utf-8') as log:
        log.write('%s 「%s」：%s\n' % (time.strftime('%Y-%m-%d %H:%M:%S', time.localtime()), roster.title(person), ' '.join(str(text).splitlines())))
def run(mode: str) -> tuple:
    if mode not in ('now', 'list', 'auto'): raise ValueError('续接模式不认识：%s' % mode)
    path = paths.cache_dir() / 'resume.lock'
    try: path.parent.mkdir(parents=True, exist_ok=True); lock = open(str(path), 'a')
    except OSError as e: return 1, ['续接锁用不了：%s' % e]
    with lock:
        locked = True
        while True:
            try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB); break
            except OSError as e:
                if e.errno == errno.EINTR: continue
                if e.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                    if mode == 'list': locked = False; break
                    return 1, ['另一个续接正在跑，这次先不做。']
                return 1, ['续接锁用不了：%s' % e]
        raw_limits = render.read_limits() if mode == 'auto' else None; org_state = org.observe(time.time(), raw_limits) if mode == 'auto' else {}
        switched_at = org_state.get('switched_at') if type(org_state.get('switched_at')) in (int, float) else None
        if mode == 'auto':
            try:
                for person, text in decide.deliver(): _write_log(person, text)
            except Exception: pass
        def _try_save(st, out=None):
            try: save_state(st)
            except OSError as e:
                msg = '续接状态写不了：%s' % ' '.join(str(e).splitlines())
                if mode == 'auto': paths.silent(lambda: _write_log({'name': '续接'}, msg))
                elif out is not None: out.append(msg)
        now0 = time.time(); state = paths.try_or(lambda: load_state(now0, save=locked), {'since': now0, 'failed': {}, 'done': {}}, OSError)
        try: doc = roster.load()
        except (RecursionError,) + roster.LOAD_ERRORS as e:
            if locked: _try_save(state)
            raw = str(e) if isinstance(e, roster.RosterError) else ('花名册读不了：%s' % e); return 1, [' '.join(raw.splitlines())]
        items = pending(doc, state, retry_failed=(mode != 'auto'))
        if mode == 'list':
            lines = []
            for person, event in items:
                line = '「%s」：%s %s' % (roster.title(person), '断线于' if event['kind'] == 'net' else '到限于', time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(event['ts'])))
                tokens = call.history_tokens(person)
                if tokens is None: line += '；历史长度读不出'
                elif tokens > call.WAKE_LIMIT: line += '；历史很长（约 %s），切组织后第一次叫醒很贵，可以先换班' % call.wan(tokens)
                lines.append(line)
            lines = lines or ['没有卡在额度上的会话。']
            if not locked: return 0, lines + ['（另一个续接正在跑，上面是这一刻的情况，过一两分钟再看。）']
            _try_save(state, lines); return 0, lines
        if not items: lines = [] if mode == 'auto' else ['没有卡在额度上的会话。']; _try_save(state, lines); return 0, lines
        lines, failed, up = [], False, None; raw_limits = render.read_limits() if raw_limits is None else raw_limits
        for person, event in items:
            now = time.time(); limits = org.effective_limits(raw_limits, org_state, now) if mode == 'auto' else raw_limits; net = event['kind'] == 'net'
            target_hot = mode == 'auto' and any(pct is not None and pct >= HOT and bool(rst and now < rst) for pct, rst in (limits['five'], limits['week']))
            switched = not net and switched_at is not None and event['ts'] < switched_at and not target_hot
            if mode == 'auto' and net:
                up = net_up() if up is None else up
                if not up: continue
            event_rst = event.get('reset') or _dated_reset_ts(event.get('text', ''), event['ts']) or 0
            if mode == 'auto' and not net and not switched and (target_hot or event_rst > now or not quota_ready(event['ts'], limits, now)): continue
            woken = state['woken'] = state.get('woken') if isinstance(state.get('woken'), dict) else {}
            streak = state['net_streak'] = state.get('net_streak') if isinstance(state.get('net_streak'), dict) else {}; last = woken.get(person['id']) or 0
            if now - last > NET_STREAK_RESET: streak.pop(person['id'], None)
            tries = streak.get(person['id']) if type(streak.get(person['id'])) is int else 0
            cooldown = NET_COOLDOWN * 2 ** max(0, min(tries, NET_BACKOFF + 1) - 1) if net else WAKE_COOLDOWN
            if mode == 'auto' and not switched and 0 <= now - last < cooldown: continue
            due = _due(event, limits); even_attached = mode == 'now' or switched or (due is not None and due <= now)
            result, detail = wake_one(person, even_attached, switched_at if switched else None)
            if result == 'skip':
                if mode == 'now': lines.append('「%s」：没叫——%s' % (roster.title(person), detail))
                continue
            woken[person['id']] = now
            if net: streak[person['id']] = tries + 1
            else: streak.pop(person['id'], None)
            if result == 'fail': state['failed'][person['sid']] = event['uuid']; failed, detail = True, '没叫成——' + detail
            else:
                state['done'][person['sid']] = event['uuid']
                if result == 'woke': detail = '叫醒了，接着干'
            lines.append('「%s」：%s' % (roster.title(person), detail))
            try: _write_log(person, detail)
            except OSError as e: lines.append('续接日志写不了：%s' % ' '.join(str(e).splitlines()))
        _try_save(state, lines); return (1 if failed else 0), lines
def maybe_start(now=None) -> bool: return status.maybe_spawn('resume-start.lock', 'resume-at', INTERVAL, 'COMPANY_RESUME', ['续接', '--auto'], now)
