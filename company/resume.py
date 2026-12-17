"""后台会话额度恢复后自动续接：认出卡在额度上的会话、判断额度是否恢复。12-07 起也认停在连接报错上的会话，网络通了就叫。"""
import errno
import fcntl
import json
import os
import re
import socket
import time
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from . import call, decide, ext, moved, org, paths, render, roster, status

FIVE_HOURS = 5 * 3600
WAKE_COOLDOWN = 1800   # 同一个人自动续接的最短间隔
INTERVAL = 60
HOT = 95   # 百分比到这个数就算满着
STOP_WAIT = 60
PID_WAIT = 30
SETTLE = 2
POLL = 0.5
CONTINUE_TEXT = ('Your claude.ai usage limit has reset. Continue the task you were working on when the limit was reached; '
                 'do not repeat work that is already complete.\n\n'
                 '（superclaude 自动续接：额度已经恢复，之前「额度用完」的提示不再适用。接着干额度用完前手上那件事，已经做完的别重做。'
                 '之前在后台跑的命令可能还在跑，也可能已经跑完，先看它们的输出文件再决定。干完照原来的规矩汇报。'
                 '这条是系统在额度恢复后自动发的，不是老板的新指示。）')
# 12-07：全机连不上模型接口一个多小时，会话停在连接报错上，恢复后没人叫。下面三种是那晚对话记录里的原文开头
NET_ERRORS = ('API Error: Connection refused', "API Error: Can't reach the API server", 'API Error: Connection lost mid-response')
# 12-13：网络出口一时不对（代理掉了一下），请求在到接口前被拦，error 记成 invalid_request
NET_BLOCKED = "API Error: Request blocked before it reached Anthropic's API (HTTP 403)"
NET_COOLDOWN = 300        # 停在连接报错上的：自动重叫的最短间隔；接着窗口的页也是断了这么久才先停后叫
NET_BACKOFF = 5           # 叫起来又撞上的：两次叫之间隔 5、10、20…分钟，每次翻倍，最多翻这么多次（160 分钟一次）
NET_STREAK_RESET = 6 * 3600   # 这么久没再因为连接报错叫过它：下一次断网从 5 分钟重新算
NET_MAX_AGE = 12 * 3600   # 断了更久还没人管的不叫：多半是早就没人用的旧会话
NET_TEXT = ('（superclaude 自动续接：刚才这台机器连不上模型接口（连接被拒绝、中途断开或网络出口被拦），那一轮断在半路，现在连得上了。'
            '接着干断线前手上那件事，已经做完的别重做。'
            '之前在后台跑的命令可能还在跑，也可能已经跑完，先看它们的输出文件再决定。干完照原来的规矩汇报。'
            '这条是系统在网络恢复后自动发的，不是老板的新指示。）')


def _ts(s) -> float:
    return datetime.fromisoformat(s.replace('Z', '+00:00')).astimezone(timezone.utc).timestamp()


def _blocks(rec):
    c = (rec.get('message') or {}).get('content')
    return c if isinstance(c, list) else []


def _human(rec) -> bool:
    if rec.get('isMeta') or rec.get('isCompactSummary') or rec.get('toolUseResult'):
        return False
    c = (rec.get('message') or {}).get('content')
    if isinstance(c, str):
        return bool(c)
    kinds = [b.get('type') for b in _blocks(rec) if isinstance(b, dict)]
    return 'text' in kinds and 'tool_result' not in kinds


def _kind(rec) -> Optional[str]:
    """limit 事件的种类（wrap_up / hard / net）；release 返回 'release'；人说话返回 'human'；其余 None。"""
    if rec.get('type') == 'user':
        note = rec.get('usageLimitNote')
        if rec.get('isMeta') and note == 'wrap_up':
            return 'wrap_up'
        if note == 'release':
            return 'release'
        return 'human' if _human(rec) else None
    if rec.get('type') == 'assistant' and rec.get('isApiErrorMessage'):
        text = _first_text(rec)
        if rec.get('error') == 'rate_limit' and text.startswith("You've hit your"):
            return 'hard'
        if rec.get('error') == 'server_error' and text.startswith(NET_ERRORS) or text.startswith(NET_BLOCKED):
            return 'net'   # 这台机器连不上模型接口或出口被拦；服务端过载（529）之类不算
    return None


def _first_text(rec) -> str:
    first = next((b for b in _blocks(rec) if isinstance(b, dict) and b.get('type') == 'text'), {})
    return str(first.get('text', ''))


_RESET = re.compile(r'resets (\d{1,2})(?::(\d{2}))?\s*(am|pm) \(([^)]+)\)')


def _reset_ts(text, event_ts) -> Optional[float]:
    """硬到限报错里写的恢复时刻（「resets 12:20am (Asia/Shanghai)」）：取到限之后最近的那一个；读不出、或在 5 小时开外，返回 None。
    # ponytail: 这里只认「时刻 + 时区」（5 小时额度）；带日期的周额度由 _dated_reset_ts 在 _due 里单独认。"""
    m = _RESET.search(text)
    if not m:
        return None
    try:
        at = datetime.fromtimestamp(event_ts, ZoneInfo(m.group(4)))
        clock = at.replace(hour=int(m.group(1)) % 12 + (12 if m.group(3) == 'pm' else 0), minute=int(m.group(2) or 0),
                           second=0, microsecond=0)
    except (ValueError, KeyError, OSError):   # 时区名不认识、时刻不像话
        return None
    if clock <= at:
        clock += timedelta(days=1)
    # 5 小时额度算出来在 5 小时开外是读错了，宁可不信；按模型的额度（「hit your Fable limit · resets 8am」）一等就是大半天，
    # 12-04 读成 None 被当成已恢复，每分钟另起一份新会话、一天堆了 600 多份记录把硬盘吃掉 3 GB
    cap = FIVE_HOURS if '5-hour' in text else 24 * 3600
    return clock.timestamp() if clock.timestamp() - event_ts <= cap else None


_DATED_RESET = re.compile(
    r'\bresets\s+([A-Za-z]{3})\s+(\d{1,2})\s+at\s+'
    r'(\d{1,2})(?::(\d{2}))?\s*(am|pm)\s+\(([^)]+)\)', re.IGNORECASE)
_MONTHS = {name: i for i, name in enumerate(
    ('jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'), 1)}
_SHANGHAI = timezone(timedelta(hours=8))


def _dated_reset_ts(text, event_ts) -> Optional[float]:
    m = _DATED_RESET.search(text or '')
    if not m or m.group(6) != 'Asia/Shanghai':
        return None
    try:
        month = _MONTHS[m.group(1).lower()]
        hour = int(m.group(3))
        if not 1 <= hour <= 12:
            return None
        at = datetime.fromtimestamp(event_ts, _SHANGHAI)
        values = {'month': month, 'day': int(m.group(2)),
                  'hour': hour % 12 + (12 if m.group(5).lower() == 'pm' else 0),
                  'minute': int(m.group(4) or 0), 'second': 0, 'microsecond': 0}
        clock = at.replace(**values)
        if clock < at:
            clock = clock.replace(year=clock.year + 1)
        stamp = clock.timestamp()
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return None
    return stamp if stamp - event_ts <= 8 * 86400 else None


_WHO = re.compile(r'hit your (.+?) limit')


def limit_label(event, now=None) -> str:
    """任务栏那一格：「Fable 用完 08:00」「额度用完 19:20」「额度用完 12-06 13:30」；读不出恢复时刻就只写「额度用完」。"""
    if event.get('kind') == 'net':
        return status.NET_LABEL
    text = event.get('text') or ''
    m = _WHO.search(text)
    who = m.group(1) if m else ''
    head = who + ' 用完' if who and 'hour' not in who and who.lower() != 'weekly' else '额度用完'
    at = event.get('reset') or _dated_reset_ts(text, event['ts'])
    if not at:
        return head
    now = time.time() if now is None else now
    return head + ' ' + time.strftime('%H:%M' if at - now < 20 * 3600 else '%m-%d %H:%M', time.localtime(at))


def limit_event(sid, path=None) -> Optional[dict]:
    """从对话记录末尾往前，第一个「到限 / 恢复 / 人说话」决定结果。卡着返回 {uuid, ts, kind}，否则 None。
    # ponytail: 只认 Claude Code 2.1.330 的两种到限写法，claude 改了写法就认不出，自检查不出来；真遇到再在自检里加样本校验。"""
    path = status._transcript(sid) if path is None else path
    if not path:
        return None
    ran = False   # 往前扫时见过真模型的回话
    for line in status.reverse_lines(path):
        if b'"type"' not in line:
            continue
        if ran and b'usageLimitNote' not in line and b'isApiErrorMessage' not in line and (b'"user"' not in line or b'"tool_result"' in line):
            continue
        try:
            rec = json.loads(line)
            kind = _kind(rec)
            if kind in ('hard', 'net') and ran:
                return None   # 硬到限、连接报错之后模型又真回过话（定时任务、跨会话消息触发的那几轮）：已经恢复，别再叫
            if kind in ('wrap_up', 'hard', 'net'):   # wrap_up 之后的回话就是收尾本身，不算恢复
                ts = _ts(rec['timestamp'])
                text = _first_text(rec) if kind != 'wrap_up' else ''
                event = {'uuid': rec['uuid'], 'ts': ts, 'kind': kind,
                         'reset': _reset_ts(text, ts) if kind == 'hard' else None}
                if kind != 'wrap_up':
                    event['text'] = text
                return event
            ran = ran or _real_reply(rec)
        except (ValueError, RecursionError, KeyError, TypeError, AttributeError):
            continue   # 半截的或别种记录
        if kind:       # release / human：已经恢复
            return None
    return None


def _real_reply(rec) -> bool:
    """真模型回的话：到限的报错和 Claude Code 自己垫的那种（model 是 <synthetic>）都不算。"""
    model = (rec.get('message') or {}).get('model')
    return rec.get('type') == 'assistant' and not rec.get('isApiErrorMessage') and bool(model) and model != '<synthetic>'


def quota_ready(event_ts, limits, now) -> bool:
    if limits.get('age') is None or (limits['five'][0] is None and limits['week'][0] is None):                       # 没有额度数据：按 5 小时窗口估
        return now >= event_ts + FIVE_HOURS
    for (pct, reset), window in ((limits['five'], FIVE_HOURS), (limits['week'], 7 * 86400)):
        due = reset if reset else event_ts + window
        if pct is not None and pct >= HOT and now < due:
            return False                                # 有一档满着、还没到重置时刻
    if now - limits['age'] > event_ts:                  # 文件在到限之后更新过，又没有满的档：已经恢复
        return True
    reset = limits['five'][1]                           # 数据早于到限：等到限时所在那个 5 小时窗口翻篇
    return bool(reset and reset > event_ts and now >= reset) or now >= event_ts + FIVE_HOURS


def _state_file():
    return paths.cache_dir() / 'resume.json'


def save_state(state) -> None:
    roster._atomic_write(_state_file(), json.dumps(state))


def load_state(now, save=True) -> dict:
    try:
        s = json.loads(_state_file().read_text(encoding='utf-8'))
        f = s.get('failed')
        done = s.setdefault('done', {})   # 老文件没有 done：补上，不重置 since
        if (type(s.get('since')) in (int, float) and isinstance(f, dict) and all(type(v) is str for v in f.values())
                and isinstance(done, dict) and all(type(v) is str for v in done.values())):
            return s
    except (OSError, ValueError, AttributeError):
        pass
    s = {'since': now, 'failed': {}, 'done': {}}
    if save:
        save_state(s)
    return s


def net_up() -> bool:
    """这台机器现在连不连得上模型接口（只握手，不发请求）。
    # ponytail: 有一种地址连得上就算通；12-07 那种 IPv4 通、IPv6 一连就被拒的时通时断探不出来，叫起来又撞上的靠 run 里翻倍的间隔兜着。"""
    try:
        socket.create_connection(('api.anthropic.com', 443), timeout=5).close()
        return True
    except OSError:
        return False


def pending(doc, state, retry_failed, now=None) -> list:
    now = time.time() if now is None else now
    out = []
    for p in roster.people(doc):
        if p.get('engine', 'Claude') != 'Claude' or roster.target_engine(doc, p) != 'Claude':
            continue
        sid = p.get('sid')
        if not sid or p.get('archived'):
            continue
        e = limit_event(sid)
        if not e or e['ts'] <= state['since']:
            continue
        if e['kind'] == 'net' and now - e['ts'] > NET_MAX_AGE:
            continue   # 断了半天以上还没人管：不自动叫，手动续接也不叫，要用就去那页说话
        if not retry_failed and e['uuid'] in (state['failed'].get(sid), state['done'].get(sid)):
            continue   # 同一次到限自动只处理一次（叫过、没叫成都算）；手动续接可以再叫
        out.append((p, e))
    return out


def _agent(rows, sid, job=None):
    matches = [r for r in rows if isinstance(r, dict) and r.get('sessionId') == sid
               and (job is None or r.get('id') == job)]
    return next((r for r in matches if r.get('pid')), matches[0] if matches else None)


def _due(event, limits) -> Optional[float]:
    """接着窗口的会话，什么时候才敢先停后叫（他那一页会断开）：只认说得出时刻的。硬到限用报错里写的恢复时刻，读不出就是 None（不动它）；
    软到限没写时刻，用额度文件里它那个 5 小时窗口的重置时刻；文件里已是之后才开始的新窗口，就用新窗口的开始时刻；再不然（旧的数）按到限后满 5 小时算。
    # ponytail: 带日期的周额度只在这里解析，别放进 _reset_ts（那会写进 event['reset']，拦住换组织后的自动续接）。"""
    if event['kind'] == 'hard':
        return event.get('reset') or _dated_reset_ts(event.get('text', ''), event['ts'])
    if event['kind'] == 'net':
        return event['ts'] + NET_COOLDOWN   # 刚断时他可能正在那页、自己会重试；断了五分钟还没人理再动
    five = limits['five'][1]
    if five and event['ts'] < five <= event['ts'] + FIVE_HOURS:
        return five
    if five and five - FIVE_HOURS > event['ts']:
        return five - FIVE_HOURS   # 文件里已是到限之后才开始的新窗口：到限那个窗口最晚在新窗口开始时翻篇（满没满由 quota_ready 管）
    return event['ts'] + FIVE_HOURS


def stop_background(job: str, sid: str, pid: int) -> Optional[str]:
    """停后台会话并等它退干净；成功返回 None，超时返回失败原因（ExtError 由调用方接）。"""
    ext.stop(job)
    deadline = time.monotonic() + STOP_WAIT
    while True:
        try:
            current = _agent(ext.agents(), sid, job)
        except ext.ExtError:
            current = {'pid': pid}   # 偶发查不到：接着等到截止时间
        if not current or not current.get('pid'):
            break
        if time.monotonic() >= deadline:
            return 'stop 后会话的 pid 一直没清掉'
        time.sleep(POLL)
    deadline = time.monotonic() + PID_WAIT
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        except PermissionError:
            pass   # 还在（别的用户的进程）：接着等
        if time.monotonic() >= deadline:
            return '原进程 %s 一直没退出' % pid
        time.sleep(POLL)
    time.sleep(SETTLE)
    return None


def wake_one(person: dict, even_attached=False, switched_at=None) -> tuple:
    """even_attached：有人接着这个会话（他打开过的 leader 页一直接着窗口）也先停后叫，那一页会回到说明屏、按回车接回去。
    # ponytail: 不看他是不是正在那页打字；卡在额度上时他多半不在，碰上了丢的是没发出去的那句话。要防就看那个终端最近的输入时间。"""
    try:
        lock = call._take_lock(person.get('dept') or '', person['name'])
    except call._CallError as e:
        return 'skip', str(e)
    try:
        # 拿到锁之后现查：等锁之前别人可能刚换过班、收工、派过活（同 handoff.run）
        try:
            doc0 = roster.load()
            cur = roster.by_id(doc0, person['id'])
        except roster.LOAD_ERRORS:
            return 'skip', '花名册读不了'
        sid = person.get('sid')
        if not cur or cur.get('archived') or cur.get('sid') != sid or not sid:
            return 'skip', '花名册已经改了'
        person = cur
        event = limit_event(sid)
        if event is None:
            return 'skip', '已经有人接着了'
        if (cur.get('expect_at') or 0) > event['ts']:
            return 'skip', '到限之后派过活'
        try:
            rows = ext.agents()
        except ext.ExtError:
            return 'skip', '查不到会话状态'
        snap = status._parse(rows)
        if any(x[0] == person['id'] for x in moved.find(doc0, snap)):
            moved.adopt(doc0, snap)
            try:
                cur = roster.by_id(roster.load(), person['id'])
            except roster.LOAD_ERRORS:
                return 'skip', '花名册读不了'
            if not cur or cur.get('archived') or not cur.get('sid'):
                return 'skip', '花名册已经改了'
            if cur['sid'] == sid:
                return 'skip', '转后台后的会话已被别的岗位占用'
            person, sid = cur, cur['sid']
            event = limit_event(sid)
            if event is None:
                return 'skip', '已经有人接着了'
            if (person.get('expect_at') or 0) > event['ts']:
                return 'skip', '到限之后派过活'
        agent = _agent(rows, sid) or {}
        if agent.get('status') == 'busy':
            return 'skip', '会话正在忙'
        if agent.get('status') == 'waiting':   # state=blocked 只是一轮停在等人上（限额收尾就这样），照叫
            return 'skip', '会话在等批准'
        pid = agent.get('pid')
        if pid and agent.get('kind') != 'background':
            return 'skip', '在跑的不是后台会话'
        job = agent.get('id') or sid[:8]
        name = agent.get('name') or person.get('session') or person['name']
        attached = ext.attached(job, name, sid)
        if attached is None:
            return 'skip', '查不到有没有人接着'
        if attached and switched_at is not None and 0 <= time.time() - switched_at < 120:
            return 'skip', '刚切组织，给接着窗口的人留两分钟'
        if attached and not even_attached:
            return 'skip', '有人接着'
        if pid:
            if not agent.get('id'):
                return 'fail', '在跑的会话没有后台编号，不能安全停止'
            err = stop_background(job, sid, pid)
            if err:
                return 'fail', err
        ext.bg_wake(sid, NET_TEXT if event['kind'] == 'net' else CONTINUE_TEXT)
    except ext.CopyStarted as e:
        new_sid = call._find_sid(e.job)
        try:   # 同 call：没查到新会话 ID 也要把旧的挪进 old_sids，免得 --list 还列它、被再叫一次
            roster.update(lambda d: call._repoint(d, person['id'], person.get('session'), new_sid))
        except roster.LOAD_ERRORS as update_error:
            return 'fail', '另起了一份新会话（后台编号 %s），但花名册没改上：%s' % (e.job, update_error)
        if not new_sid:
            return 'copy', '另起了一份新会话（后台编号 %s），花名册里先只记了名字，没查到新会话 ID' % e.job
        return 'copy', '另起了一份新会话（后台编号 %s），花名册已改指它' % e.job
    except ext.ExtError as e:
        return 'fail', str(e)
    finally:
        lock.close()
    return 'woke', '叫醒了，接着干'


def _write_log(person, text):
    path = paths.cache_dir() / 'resume.log'
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime())
    text = ' '.join(str(text).splitlines())
    with open(str(path), 'a', encoding='utf-8') as log:
        log.write('%s 「%s」：%s\n' % (stamp, roster.title(person), text))


def run(mode: str) -> tuple:
    if mode not in ('now', 'list', 'auto'):
        raise ValueError('续接模式不认识：%s' % mode)
    path = paths.cache_dir() / 'resume.lock'
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        lock = open(str(path), 'a')
    except OSError as e:
        return 1, ['续接锁用不了：%s' % e]
    with lock:
        locked = True
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as e:
                if e.errno == errno.EINTR:
                    continue
                if e.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                    if mode == 'list':   # 只看不叫：不用等锁，照样列；没拿到锁就不写状态
                        locked = False
                        break
                    return 1, ['另一个续接正在跑，这次先不做。']
                return 1, ['续接锁用不了：%s' % e]
        raw_limits = render.read_limits() if mode == 'auto' else None
        org_state = org.observe(time.time(), raw_limits) if mode == 'auto' else {}
        switched_at = org_state.get('switched_at')
        if type(switched_at) not in (int, float):
            switched_at = None
        if mode == 'auto':   # 顺这一分钟一次的节拍，把他在拍板页上的新回话送给提的人
            try:
                for person, text in decide.deliver():
                    _write_log(person, text)
            except Exception:   # 送回话出什么事都不能连累续接
                pass
        def _try_save(st, out=None):
            try:
                save_state(st)
            except OSError as e:
                msg = '续接状态写不了：%s' % ' '.join(str(e).splitlines())
                if mode == 'auto':
                    try:
                        _write_log({'name': '续接'}, msg)
                    except OSError:
                        pass
                elif out is not None:
                    out.append(msg)

        now0 = time.time()
        try:
            state = load_state(now0, save=locked)
        except OSError:
            state = {'since': now0, 'failed': {}, 'done': {}}
        try:
            doc = roster.load()
        except (RecursionError,) + roster.LOAD_ERRORS as e:
            if locked:
                _try_save(state)
            raw = str(e) if isinstance(e, roster.RosterError) else ('花名册读不了：%s' % e)
            return 1, [' '.join(raw.splitlines())]
        items = pending(doc, state, retry_failed=(mode != 'auto'))
        if mode == 'list':
            lines = []
            for person, event in items:
                line = '「%s」：%s %s' % (roster.title(person), '断线于' if event['kind'] == 'net' else '到限于',
                                        time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(event['ts'])))
                tokens = call.history_tokens(person)
                if tokens is None:
                    line += '；历史长度读不出'
                elif tokens > call.WAKE_LIMIT:
                    line += '；历史很长（约 %s），切组织后第一次叫醒很贵，可以先换班' % call.wan(tokens)
                lines.append(line)
            lines = lines or ['没有卡在额度上的会话。']
            if not locked:
                return 0, lines + ['（另一个续接正在跑，上面是这一刻的情况，过一两分钟再看。）']
            _try_save(state, lines)
            return 0, lines
        if not items:
            lines = [] if mode == 'auto' else ['没有卡在额度上的会话。']
            _try_save(state, lines)
            return 0, lines
        lines = []
        failed = False
        up = None   # 这一轮只探一次网络
        raw_limits = render.read_limits() if raw_limits is None else raw_limits
        for person, event in items:
            now = time.time()   # 报错里写了恢复时刻的，到点之前不叫：额度文件会被界面重画刷新，里面的数可能还是老的
            limits = org.effective_limits(raw_limits, org_state, now) if mode == 'auto' else raw_limits
            net = event['kind'] == 'net'   # 停在连接报错上的不看额度、不看切没切组织，只看现在连不连得上
            target_hot = mode == 'auto' and any(
                pct is not None and pct >= HOT and bool(rst and now < rst)
                for pct, rst in (limits['five'], limits['week'])
            )
            switched = not net and switched_at is not None and event['ts'] < switched_at and not target_hot
            if mode == 'auto' and net:
                up = net_up() if up is None else up
                if not up:
                    continue
            event_rst = event.get('reset') or _dated_reset_ts(event.get('text', ''), event['ts']) or 0
            if mode == 'auto' and not net and not switched and (target_hot or event_rst > now or not quota_ready(event['ts'], limits, now)):
                continue
            woken = state.get('woken') if isinstance(state.get('woken'), dict) else {}
            state['woken'] = woken
            streak = state.get('net_streak') if isinstance(state.get('net_streak'), dict) else {}
            state['net_streak'] = streak   # 人 → 连着因为连接报错自动叫过几次
            last = woken.get(person['id']) or 0
            if now - last > NET_STREAK_RESET:
                streak.pop(person['id'], None)
            tries = streak.get(person['id']) if type(streak.get(person['id'])) is int else 0
            # 探测说通了、叫起来却次次又撞上（一种地址通一种不通）：间隔翻倍，别没完没了每五分钟停一次叫一次
            cooldown = NET_COOLDOWN * 2 ** max(0, min(tries, NET_BACKOFF + 1) - 1) if net else WAKE_COOLDOWN
            if mode == 'auto' and not switched and 0 <= now - last < cooldown:
                continue   # 自动叫过不到半小时又到限：多半是报错写法认不出，别每分钟另起一份新会话；连接报错从五分钟起
            due = _due(event, limits)
            even_attached = mode == 'now' or switched or (due is not None and due <= now)
            result, detail = wake_one(person, even_attached, switched_at if switched else None)   # 手动续接是明说要叫，接着窗口的也叫
            if result == 'skip':
                if mode == 'now':
                    lines.append('「%s」：没叫——%s' % (roster.title(person), detail))
                continue
            woken[person['id']] = now   # 没叫成也算：命令报了失败、会话其实已经起来的，下一分钟不能接着叫
            if net:
                streak[person['id']] = tries + 1
            else:
                streak.pop(person['id'], None)   # 因为额度叫的：额度提示是接口回的，说明它连上过，翻倍到此为止
            if result == 'fail':
                state['failed'][person['sid']] = event['uuid']
                failed = True
                detail = '没叫成——' + detail
            else:
                state['done'][person['sid']] = event['uuid']
                if result == 'woke':
                    detail = '叫醒了，接着干'
            lines.append('「%s」：%s' % (roster.title(person), detail))
            try:
                _write_log(person, detail)
            except OSError as e:
                lines.append('续接日志写不了：%s' % ' '.join(str(e).splitlines()))
        _try_save(state, lines)
        return (1 if failed else 0), lines


def maybe_start(now=None) -> bool:
    """到 60 秒就在后台跑一次 `superclaude 续接 --auto`；拿不到锁、文件或命令有问题都静默跳过。"""
    return status.maybe_spawn('resume-start.lock', 'resume-at', INTERVAL, 'COMPANY_RESUME', ['续接', '--auto'], now)
