"""agy 岗位会话运行时：AGENTS.md 与记忆继承、上一任对话摘录、引擎对齐、agy-run 轮转与 agy-open 对话位。"""
import array
import codecs
import errno
import fcntl
import gzip
import json
import math
import os
import re
import select
import signal
import sys
import tempfile
import termios
import time
import uuid
import zlib
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

from . import agy, card, ext, paths, posts, roster

AGENTS_MAX_BYTES = 23500
RULE_MAX_BYTES = 23000
TURN_TIMEOUT = 3600
RECONCILE_HOLD_SECONDS = 5 * 60   # 写完清单后最多等对账这么多秒再接普通业务信，超时自动放行防压死
RECONCILE_GROK_RETRIES = 2
RECONCILE_GROK_TIMEOUT = 10 * 60
RECONCILE_DS_TIMEOUT_MIN = 20
RECONCILE_TIMEOUT = RECONCILE_GROK_RETRIES * RECONCILE_GROK_TIMEOUT + RECONCILE_DS_TIMEOUT_MIN * 60 + 300
RECONCILE_MIN_BYTES = 20
HANDOVER_MAX_AGE = 2 * 3600
HANDOVER_TURN_KINDS = ('handover', 'denied_followup', 'crash_notice')
_HID_RE = re.compile(r'^[A-Za-z0-9_-]{1,64}$')
RAN_ACTIVE_GRACE = 30.0
IDLE_OPEN_RELEASE_SECONDS = 120   # 闲置且非当前页的交互 agy 窗口，有新信等送时至少空闲这么久才自动退回说明屏
AUTO_RELEASE_COOLDOWN = 15.0
AUTO_RELEASE_NOTE = '后台有新信，闲置窗口已自动退回说明屏交由后台处理（按回车可随时重新进入）。'
TURN_LOG_MAX_BYTES = 20 * 1024 * 1024
TURN_LOG_TAIL_BYTES = 256 * 1024


SWITCHBACK_UNSURE = '切回 Claude 起会话结果不明，等人看'
DECIDE_DENIED = '拍板回话被拦，等人看'
SKIPPED_BACK = '没切回 Claude：'   # 轮末切回被跳过时 last_error 的开头，后面是原因和「superclaude 重连 <编号> 再试」
GRACE_BUSY_SKIP = 'Agy 上一轮刚跑完还在收尾，稍后再试'


def _lock_path(pid: str) -> Path:
    return paths.agy_state_dir(pid) / 'run.lock'


def _state_path(pid: str) -> Path:
    return paths.agy_state_dir(pid) / 'state.json'


def prev_full_file(pid: str) -> Path:
    return paths.agy_state_dir(pid) / 'prev-full.md'


def checklist_file(pid: str) -> Path:
    return paths.agy_state_dir(pid) / '接手清单.md'


def reconcile_task_file(pid: str, handover_id: Optional[str] = None) -> Path:
    name = ('交接对账任务单-%s.md' % handover_id) if handover_id else '交接对账任务单.md'
    return paths.agy_state_dir(pid) / name


def reconcile_raw_out_file(pid: str, handover_id: str) -> Path:
    return paths.agy_state_dir(pid) / ('交接对账-%s.out.md' % handover_id)


def reconcile_done_file(pid: str) -> Path:
    return paths.agy_state_dir(pid) / 'reconcile-done.json'


def reconcile_out_file(pid: str) -> Path:
    return paths.agy_state_dir(pid) / '交接对账.md'


@contextmanager
def _file_lock(lp: Path):
    lp.parent.mkdir(parents=True, exist_ok=True)
    f = open(str(lp), 'a')
    try:
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX)
                break
            except OSError as e:
                if e.errno != errno.EINTR:
                    raise
        yield
    finally:
        f.close()


def _state_lock(pid: str):
    return _file_lock(paths.agy_state_dir(pid) / 'state.lock')


def read_state(pid: str) -> dict:
    try:
        doc = json.loads(_state_path(pid).read_text(encoding='utf-8'))
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def write_state(pid: str, data: dict) -> None:
    roster._atomic_write(_state_path(pid), json.dumps(data, ensure_ascii=False, indent=2) + '\n')


def mutate_state(person_id: str, fn) -> dict:
    with _state_lock(person_id):
        st = read_state(person_id)
        fn(st)
        write_state(person_id, st)
        return st


def update_state(person_id: str, **kw) -> dict:
    return mutate_state(person_id, lambda st: st.update(kw))


def is_busy(pid: str) -> bool:
    lp = _lock_path(pid)
    if not lp.exists():
        return False
    try:
        with open(str(lp), 'a') as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(f, fcntl.LOCK_UN)
            return False
    except OSError as e:
        if e.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
            return True
        return False


def _release_quota_mails(pid: str, now: Optional[float] = None, old_reset: Optional[float] = None) -> bool:
    from . import mail
    if not paths.mail_dir(pid).is_dir():
        return True
    now_ts = time.time() if now is None else float(now)
    ok = True
    try:
        with mail.mail_lock(pid):
            for f, doc in mail._pending_unlocked(pid):
                if doc.get('quota_due') is not None or (old_reset and doc.get('due') == old_reset):
                    doc.pop('quota_due', None)
                    if float(doc.get('due') or 0) > now_ts:
                        doc['due'] = now_ts
                    try:
                        mail._atomic_json(f, doc)
                    except OSError:
                        ok = False
    except OSError:
        return False
    return ok


def clear_pause(pid: str) -> None:
    old_st = read_state(pid)
    old_rst = old_st.get('quota_reset')
    had_quota = old_st.get('last_state') == 'quota' or old_rst is not None
    if had_quota and not _release_quota_mails(pid, old_reset=old_rst):
        q_err = (old_st.get('last_error') or '额度用完') if old_st.get('last_state') == 'quota' else '额度用完'
        update_state(pid, failures=0, paused=False, last_state='quota', last_error=q_err)
        return
    update_state(pid, failures=0, paused=False, last_state='ok', last_error='', quota_reset=None, quota_bucket='')


OPEN_REFUSED = 75   # agy-open 没打开的专用退出码（EX_TEMPFAIL）；原因在 state 的 open_note


def _refuse_open(pid: str, why: str) -> int:
    """对话位没打开：原因打印给命令行，也记进 state（对话位回到说明屏会清屏，靠 take_open_note 取出来留在屏上）。"""
    print(why)
    update_state(pid, open_note=why)
    return OPEN_REFUSED


def take_open_note(pid: str) -> str:
    """取走 agy-open 留给说明屏的话（拒绝原因，或切回结果不明时的交代），取一次就清；没有就不拿锁不写，读写出错当没有。"""
    if not read_state(pid).get('open_note'):
        return ''
    got = []
    try:
        mutate_state(pid, lambda st: got.append(st.pop('open_note', '')))
    except OSError:
        return ''
    return got[0]


def mark_handoff_after_turn(pid: str) -> None:
    update_state(pid, handoff_after_turn=True)


def _utf8_cut(text: str, max_bytes: int) -> str:
    raw = text.encode('utf-8')
    if len(raw) <= max_bytes:
        return text
    cut = raw[:max_bytes].decode('utf-8', errors='ignore')
    nl = cut.rfind('\n')
    return (cut[:nl + 1] if nl > max_bytes // 4 else cut)


def _split_utf8_chunks(text: str, max_body_bytes: int) -> list:
    chunks = []
    cur, cur_bytes = [], 0
    for line in text.splitlines(True):
        lb = len(line.encode('utf-8'))
        if lb > max_body_bytes:
            if cur:
                chunks.append(''.join(cur))
                cur, cur_bytes = [], 0
            rem = line
            while rem:
                part = rem.encode('utf-8')[:max_body_bytes].decode('utf-8', errors='ignore')
                if not part:
                    break
                chunks.append(part)
                rem = rem[len(part):]
            continue
        if cur and cur_bytes + lb > max_body_bytes:
            chunks.append(''.join(cur))
            cur, cur_bytes = [], 0
        cur.append(line)
        cur_bytes += lb
    if cur:
        chunks.append(''.join(cur))
    return chunks or ['']


def write_agents_md(doc: dict, person: dict) -> Path:
    """重写 agy/<编号>/AGENTS.md：最新岗位开工卡 + MEMORY.md；超 24 KB 上限时按字节在行边界拆成若干 <=23KB 规则文件。"""
    home = paths.agy_home(person['id'])
    home.mkdir(parents=True, exist_ok=True)
    mem_dir = paths.memory_dir()
    mem_file = mem_dir / 'MEMORY.md'
    try:
        mem_text = mem_file.read_text(encoding='utf-8', errors='replace').strip()
    except OSError:
        mem_text = ''
    base = card.agy_card(doc, person).strip()
    mem_header = '\n\n## 共享记忆目录\n记忆目录路径：%s（与 Claude 共用同一份记忆文件，可直接读写其中的专题记忆）\n' % mem_dir
    rules_dir = home / '.agents' / 'rules'
    if rules_dir.is_dir():
        for old_f in rules_dir.glob('memory*.md'):
            try:
                old_f.unlink()
            except OSError:
                pass
    combined = base + mem_header + ('\n### MEMORY.md\n' + mem_text + '\n' if mem_text else '')
    if len(combined.encode('utf-8')) <= AGENTS_MAX_BYTES:
        content = combined
    else:
        rules_dir.mkdir(parents=True, exist_ok=True)
        head_budget = 160
        parts = _split_utf8_chunks(mem_text + '\n', RULE_MAX_BYTES - head_budget)
        total = len(parts)
        for idx, body in enumerate(parts, 1):
            prefix = '---\ntrigger: always_on\n---\n# 共享核心记忆（MEMORY.md 第 %d/%d 段）\n\n' % (idx, total)
            (rules_dir / ('memory-%d.md' % idx)).write_text(prefix + body, encoding='utf-8')
        pointer = ('\n（MEMORY.md 超过 24KB，已按字节在行边界拆入同目录 `.agents/rules/memory-1.md` 等共 %d 份规则文件自动加载，'
                   '原文件在 %s）\n' % (total, mem_file))
        content = _utf8_cut(pointer.lstrip() + '\n\n' + base + mem_header, AGENTS_MAX_BYTES)
    out = home / 'AGENTS.md'
    out.write_text(content, encoding='utf-8')
    return out


def _extract_claude_dialogue(sid: str, limit: int = 30) -> list:
    from . import status
    path = status._transcript(sid)
    if not path:
        return []
    turns = []
    for raw in reversed(list(status.reverse_lines(path, limit=4 * 1024 * 1024))):
        try:
            rec = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        if not isinstance(rec, dict):
            continue
        rtype = rec.get('type')
        if rtype not in ('user', 'assistant') or rec.get('isMeta'):
            continue
        content = (rec.get('message') or {}).get('content')
        texts = []
        if isinstance(content, str) and content.strip():
            texts.append(content.strip())
        elif isinstance(content, list):
            for b in content:
                if isinstance(b, dict) and b.get('type') == 'text' and str(b.get('text') or '').strip():
                    texts.append(str(b['text']).strip())
        if texts:
            who = '用户/派活' if rtype == 'user' else '上一任回答'
            body = '\n'.join(texts)
            turns.append('### %s\n%s' % (who, body[:800] + ('…' if len(body) > 800 else '')))
    return turns[-limit:]


def _tail_file_lines(path: Path, max_bytes: int) -> tuple:
    if max_bytes <= 0:
        return [], 0
    try:
        with open(str(path), 'rb') as f:
            f.seek(0, os.SEEK_END)
            end = f.tell()
            start = max(0, end - max_bytes)
            drop_first = False
            if start > 0:
                f.seek(start - 1)
                drop_first = f.read(1) != b'\n'
                raw = f.read(end - start)
            else:
                f.seek(0)
                raw = f.read(end)
    except OSError:
        return [], 0
    lines = raw.decode('utf-8', errors='replace').splitlines()
    if drop_first:
        lines = lines[1:]
    return lines, end - start


def read_turn_log_tail(pid: str, max_lines: int, max_bytes: int = TURN_LOG_TAIL_BYTES) -> list:
    if max_lines <= 0 or max_bytes <= 0:
        return []
    sdir = paths.agy_state_dir(pid)
    tlog, tlog1 = sdir / 'turns.log', sdir / 'turns.log.1'
    lines, used = _tail_file_lines(tlog, max_bytes)
    if len(lines) < max_lines and used < max_bytes and tlog1.exists():
        prev_lines, _ = _tail_file_lines(tlog1, max_bytes - used)
        lines = prev_lines + lines
    return lines[-max_lines:]


def write_prev_tail(pid: str, old_sid: Optional[str], old_engine: str = 'Claude', limit: int = 30) -> Optional[Path]:
    lines = []
    if old_engine == 'Claude' and old_sid:
        lines = _extract_claude_dialogue(old_sid, limit=limit)
    elif old_engine == 'Agy':
        lines = read_turn_log_tail(pid, limit * 4)
    if not lines:
        return None
    out = paths.agy_state_dir(pid) / 'prev-tail.md'
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text('# 上一任会话最近对话摘录（跳过大段工具原始输出）\n\n' + '\n\n'.join(lines) + '\n', encoding='utf-8')
    return out


def _find_claude_transcript(sid: Optional[str]) -> Optional[Path]:
    if not sid:
        return None
    pdir = paths.projects_dir()
    if not pdir.is_dir():
        return None
    return (next(pdir.glob('*/%s.jsonl' % sid), None)
            or next(pdir.glob('*/%s.jsonl.gz' % sid), None)
            or next(pdir.glob('*/*/%s.jsonl.gz' % sid), None))


def _transcript_continued_in(sid: str) -> Optional[str]:
    from . import moved
    path = _find_claude_transcript(sid)
    if path is None:
        return None
    if not path.name.endswith('.gz'):
        return moved._read(path, sid)
    continued = None
    try:
        with gzip.open(str(path), 'rt', encoding='utf-8', errors='replace') as gf:
            for raw in gf:
                try:
                    rec = json.loads(raw)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(rec, dict) or rec.get('sessionId') != sid:
                    continue
                if rec.get('type') in ('user', 'assistant'):
                    continued = None
                elif rec.get('type') == 'continued-in' and roster.is_sid(rec.get('continuedInSessionId')):
                    continued = rec['continuedInSessionId']
    except (OSError, EOFError, gzip.BadGzipFile, zlib.error):
        return None
    return continued


def _claude_transcript_chain(pid: str, old_sid: Optional[str]) -> list:
    if not old_sid:
        return []
    sids = [old_sid]
    try:
        p = roster.by_id(roster.load(), pid)
        old_list = [s for s in ((p or {}).get('old_sids') or ()) if isinstance(s, str) and s]
        if old_list:
            next_of = {s: _transcript_continued_in(s) for s in old_list}
            cur, seen = old_sid, {old_sid}
            while True:
                prev = next((s for s in reversed(old_list) if next_of.get(s) == cur and s not in seen), None)
                if not prev:
                    break
                seen.add(prev)
                sids.append(prev)
                cur = prev
            sids.reverse()
    except Exception:
        sids = [old_sid]
    out_paths = []
    for s in sids:
        fp = _find_claude_transcript(s)
        if fp is not None and fp not in out_paths:
            out_paths.append(fp)
    return out_paths


def _format_tool_use_line(block: dict) -> str:
    name = str(block.get('name') or 'tool').strip() or 'tool'
    inp = block.get('input')
    detail = ''
    if isinstance(inp, dict):
        keys = ('file_path', 'notebook_path', 'command', 'cmd', 'path', 'url', 'pattern', 'query', 'description', 'prompt')
        for k in keys:
            v = inp.get(k)
            if isinstance(v, str) and v.strip():
                detail = v.strip()
                if k == 'path' and isinstance(inp.get('pattern'), str) and inp['pattern'].strip():
                    detail = '%s (%s)' % (detail, inp['pattern'].strip())
                break
        if not detail and inp:
            detail = json.dumps(inp, ensure_ascii=False)
    elif isinstance(inp, str):
        detail = inp.strip()
    one_line = ' '.join(detail.splitlines())[:120]
    return ('[工具调用] %s %s' % (name, one_line)).rstrip()


def write_prev_full(pid: str, old_sid: Optional[str]) -> Optional[Path]:
    """把旧 Claude 会话（含 ← 转后台前序链）逐行流式导出为 prev-full.md（不攒全量内存、单条超长消息不截断）。"""
    out = prev_full_file(pid)
    chain_paths = _claude_transcript_chain(pid, old_sid)
    if not chain_paths:
        out.unlink(missing_ok=True)
        return None
    out.parent.mkdir(parents=True, exist_ok=True)
    header = '# 上一任会话完整对话记录（含压缩前全文与工具调用摘要，不含工具原始输出）\n'
    fd, tmp = tempfile.mkstemp(dir=str(out.parent), prefix='prev-full.')
    turn_count = 0
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as wf:
            for path in chain_paths:
                opener = ((lambda p: gzip.open(str(p), 'rt', encoding='utf-8', errors='replace'))
                          if path.name.endswith('.gz')
                          else (lambda p: open(str(p), 'r', encoding='utf-8', errors='replace')))
                with opener(path) as f:
                    for raw in f:
                        try:
                            rec = json.loads(raw)
                        except (ValueError, RecursionError):
                            continue
                        if not isinstance(rec, dict):
                            continue
                        rtype = rec.get('type')
                        if rtype not in ('user', 'assistant'):
                            continue
                        if rec.get('isApiErrorMessage'):
                            continue
                        msg = rec.get('message')
                        if not isinstance(msg, dict) or msg.get('model') == '<synthetic>':
                            continue
                        is_compact = bool(rec.get('isCompactSummary'))
                        if rec.get('isMeta') and not is_compact:
                            continue
                        content = msg.get('content')
                        items = []
                        if isinstance(content, str):
                            s = content.strip()
                            if s:
                                items.append(s)
                        elif isinstance(content, list):
                            for b in content:
                                if not isinstance(b, dict):
                                    continue
                                btype = b.get('type')
                                if btype == 'text':
                                    txt = b.get('text')
                                    s = (txt if isinstance(txt, str) else str(txt or '')).strip()
                                    if s:
                                        items.append(s)
                                elif btype == 'tool_use':
                                    items.append(_format_tool_use_line(b))
                        if not items:
                            continue
                        if turn_count == 0:
                            wf.write(header)
                        turn_count += 1
                        who = '历史压缩摘要' if is_compact else ('用户/派活' if rtype == 'user' else '上一任回答')
                        ts = str(rec.get('timestamp') or '').strip()
                        ts_tag = ('（%s）' % ts) if ts else ''
                        wf.write('\n### #%d %s%s\n' % (turn_count, who, ts_tag))
                        for idx, item in enumerate(items):
                            if idx > 0:
                                wf.write('\n')
                            wf.write(item)
                        wf.write('\n')
        if turn_count == 0:
            if os.path.exists(tmp):
                os.unlink(tmp)
            out.unlink(missing_ok=True)
            return None
        os.replace(tmp, str(out))
        return out
    except (OSError, EOFError, gzip.BadGzipFile, zlib.error):
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
        out.unlink(missing_ok=True)
        return None
    except BaseException:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
        raise


def _has_nonempty_file(path: Path) -> bool:
    try:
        return path.is_file() and bool(path.read_text(encoding='utf-8', errors='replace').strip())
    except OSError:
        return False


def launch_reconcile_worker(pid: str, handover_id: str):
    argv = [sys.executable, str(paths.repo() / 'bin' / 'superclaude'), 'agy-reconcile', pid, handover_id]
    return ext.start_detached(argv)


def _reconcile_hold() -> float:
    raw = os.environ.get('COMPANY_RECONCILE_HOLD')
    if raw is None or not str(raw).strip():
        return float(RECONCILE_HOLD_SECONDS)
    try:
        v = float(raw)
        return v if math.isfinite(v) and v >= 0 else float(RECONCILE_HOLD_SECONDS)
    except ValueError:
        return float(RECONCILE_HOLD_SECONDS)


def is_reconcile_holding(st: dict, now: float) -> bool:
    """对账阶段短压非交接业务信：最多等 RECONCILE_HOLD_SECONDS 秒，超时或时钟异常自动放行防压死。"""
    if not isinstance(st, dict) or st.get('handover_stage') != 'reconciling':
        return False
    started = _valid_ts(st.get('reconcile_started_at'))
    hold = _reconcile_hold()
    return started is not None and hold > 0 and 0 <= now - started < hold


def reconcile_main(pid: str, handover_id: str) -> int:
    """内部子命令 `superclaude agy-reconcile <pid> <handover_id>`：优先用只读 Grok 对账（重试 2 次），均失败再自动回退 DeepSeek。"""
    from . import assist
    if not _valid_handover_id(handover_id):
        return 2
    prev_sigs = {}
    for sig in (signal.SIGTERM, signal.SIGHUP):
        try:
            prev_sigs[sig] = signal.getsignal(sig)
            signal.signal(sig, lambda n, _: sys.exit(128 + n))
        except (ValueError, OSError):
            pass
    try:
        state_dir = paths.agy_state_dir(pid)
        task_f = reconcile_task_file(pid, handover_id)
        out_f = reconcile_raw_out_file(pid, handover_id)
        rc, msg, reviewer, grok_err = 1, '', 'grok', ''
        for attempt in range(1, RECONCILE_GROK_RETRIES + 1):
            out_f.unlink(missing_ok=True)
            g_rc, g_to, g_err = ext.run_reconcile_grok(task_f, state_dir, out_f, RECONCILE_GROK_TIMEOUT)
            body = ''
            if g_rc == 0 and not g_to and out_f.is_file():
                try:
                    body = out_f.read_text(encoding='utf-8', errors='replace').strip()
                except OSError:
                    body = ''
            if g_rc == 0 and not g_to and len(body.encode('utf-8')) >= RECONCILE_MIN_BYTES and not body.startswith('【没成】'):
                rc, msg, reviewer, grok_err = 0, 'grok ok (attempt %d)' % attempt, 'grok', ''
                break
            if g_to:
                grok_err = 'Grok 第 %d 次对账超时' % attempt
            elif g_rc != 0:
                grok_err = 'Grok 第 %d 次退出码 %d%s' % (attempt, g_rc, ('：' + g_err[:120]) if g_err else '')
            elif body.startswith('【没成】'):
                grok_err = 'Grok 第 %d 次报没成' % attempt
            else:
                grok_err = 'Grok 第 %d 次输出为空或过短' % attempt
        if rc != 0:
            out_f.unlink(missing_ok=True)
            reviewer = 'deepseek'
            rc, msg = assist.run('deepseek', pid, str(task_f), directory=str(state_dir),
                                 out=str(out_f), timeout=RECONCILE_DS_TIMEOUT_MIN)
        marker = {
            'rc': int(rc), 'out': str(out_f), 'handover_id': handover_id,
            'msg': str(msg or ''), 'reviewer': reviewer, 'grok_err': grok_err if reviewer == 'deepseek' else '',
        }
        with _state_lock(pid):
            if read_state(pid).get('handover_id') == handover_id:
                roster._atomic_write(reconcile_done_file(pid), json.dumps(marker, ensure_ascii=False) + '\n')
            else:
                out_f.unlink(missing_ok=True)
                task_f.unlink(missing_ok=True)
        return 0 if rc == 0 else 1
    finally:
        for sig, h in prev_sigs.items():
            try:
                signal.signal(sig, h)
            except (ValueError, OSError):
                pass


def new_handover_id() -> str:
    return uuid.uuid4().hex[:12]


def _valid_handover_id(hid) -> bool:
    return isinstance(hid, str) and bool(_HID_RE.fullmatch(hid))


def _valid_ts(val) -> Optional[float]:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return f if math.isfinite(f) and f > 0 else None


def cleanup_reconcile_temp_files(pid: str, keep_hid: str = '') -> None:
    d = paths.agy_state_dir(pid)
    if not d.is_dir():
        return
    reconcile_done_file(pid).unlink(missing_ok=True)
    for pat in ('交接对账任务单*.md', '交接对账-*.out.md'):
        for f in d.glob(pat):
            if keep_hid and keep_hid in f.name:
                continue
            try:
                f.unlink()
            except OSError:
                pass


def prepare_handover_files(pid: str) -> None:
    checklist_file(pid).unlink(missing_ok=True)
    reconcile_out_file(pid).unlink(missing_ok=True)
    cleanup_reconcile_temp_files(pid)


def handover_rules_text(person: dict, full_path: Path, checklist: Path) -> str:
    ask_who = ('搜不到问 leader（leader 或总裁办公室直接上报老板），不许凭印象做'
               if person.get('role') in ('leader', 'console') else '搜不到问 leader，不许凭印象做')
    return (
        '交接防漏三条硬规矩：\n'
        '① 碰到拿不准的细节先在 prev-full.md（%s）里按关键词搜（文件可能很大，不要整份通读），%s；\n'
        '② 一项一项事情的状态以部门的台账文件为准，对话只当参考；\n'
        '③ 第一轮先写接手清单 %s（手上在做什么、答应过谁什么、每个事项卡在哪一步、定过的数字和约定；'
        '第一轮先不要跑 superclaude answers，拍板回话会由信箱投递）；之后收到『交接对账』信要先按它补岗位文件和清单。'
        % (full_path, ask_who, checklist)
    )


_HANDOVER_STEPS = {'wait_turn': (1, '读旧对话写清单'), 'reconciling': (2, '交接对账')}
_handover_mail_cache = {}


def _has_system_handover_mail(pid: str) -> bool:
    from . import status
    d = paths.mail_dir(pid)
    d_key = status._stat_key(d)
    if d_key is None:
        return False
    doing = d / 'doing'
    key = (d, d_key, status._stat_key(doing))
    if _handover_mail_cache.get(pid, (None,))[0] == key:
        return _handover_mail_cache[pid][1]
    hit = False
    for folder in (d, doing):
        for f in folder.glob('*.json') if folder.is_dir() else ():
            try:
                m = json.loads(f.read_text(encoding='utf-8'))
                if isinstance(m, dict) and m.get('kind') == 'handover' and m.get('from') == '系统交接':
                    hit = True
                    break
            except (OSError, ValueError, RecursionError):
                pass
        if hit:
            break
    _handover_mail_cache[pid] = (key, hit)
    return hit


def handover_progress(pid: str, now: Optional[float] = None, st: Optional[dict] = None) -> Optional[tuple]:
    """只读返回 (第几步, 共3步, 步骤名, 已过秒数)；不在 Claude→Agy 交接中或超 HANDOVER_MAX_AGE 返回 None。"""
    st = read_state(pid) if st is None else st
    stage = st.get('handover_stage')
    if stage not in (None, '') and stage not in _HANDOVER_STEPS:
        return None
    h_at = _valid_ts(st.get('handover_at'))
    now_ts = time.time() if now is None else float(now)
    if h_at is None or now_ts - h_at > HANDOVER_MAX_AGE or h_at - now_ts > 60:
        return None
    elapsed = int(max(0.0, now_ts - h_at))
    if stage in _HANDOVER_STEPS:
        return _HANDOVER_STEPS[stage][0], 3, _HANDOVER_STEPS[stage][1], elapsed
    return (3, 3, '补漏', elapsed) if _has_system_handover_mail(pid) else None


def clear_handover_state(pid: str, keep_at: bool = False) -> None:
    reconcile_done_file(pid).unlink(missing_ok=True)
    update_state(pid, handover_stage='', handover_id='', reconcile_started_at=0.0,
                 **({} if keep_at else {'handover_at': 0.0}))


def _finish_reconcile_ok(pid: str, report_body: str, now_ts: float, reviewer: str = 'grok', grok_err: str = '') -> None:
    from . import mail
    has_chk = _has_nonempty_file(checklist_file(pid))
    who = 'Grok' if reviewer == 'grok' else ('DeepSeek（Grok 对账失败已自动回退）' if grok_err else 'DeepSeek')
    lead = ('%s 拿你的清单和整段旧对话对过' % who if has_chk
            else '本轮尚未找到接手清单，%s 已拿你的岗位文件和整段旧对话对过' % who)
    text = (
        '【交接对账】%s，下面是漏掉/说错的，先补进岗位文件和清单再干活：\n\n'
        '%s\n\n（对账原文保存在 %s，接手清单路径 %s）'
        % (lead, report_body, reconcile_out_file(pid), checklist_file(pid))
    )
    mail.enqueue(pid, text, sender='系统交接', kind='handover', now=now_ts, prepend=True)
    clear_handover_state(pid, keep_at=True)


def _finish_reconcile_failed(pid: str, reason: str, now_ts: float) -> None:
    from . import mail
    text = (
        '【交接对账】对账没做成，以 prev-full.md 为准自己核（原因：%s；整段旧对话：%s，岗位文件：%s，接手清单：%s）。'
        % (reason, prev_full_file(pid), paths.post_file(pid), checklist_file(pid))
    )
    mail.enqueue(pid, text, sender='系统交接', kind='handover', now=now_ts, prepend=True)
    clear_handover_state(pid, keep_at=True)


def start_reconcile(pid: str, now: Optional[float] = None) -> bool:
    """交接轮结束后，写唯一批次任务单并在后台拉起 superclaude agy-reconcile（有清单对清单，无清单对岗位文件）。"""
    now_ts = time.time() if now is None else float(now)
    st = read_state(pid)
    hid = st.get('handover_id') if _valid_handover_id(st.get('handover_id')) else new_handover_id()
    state_dir = paths.agy_state_dir(pid)
    state_dir.mkdir(parents=True, exist_ok=True)
    cleanup_reconcile_temp_files(pid)
    task_f = reconcile_task_file(pid, hid)
    has_chk = _has_nonempty_file(checklist_file(pid))
    target_line = ('1. 新一任刚写的接手清单：%s（同时可参考岗位文件 %s）' % (checklist_file(pid), paths.post_file(pid)) if has_chk
                   else '1. 当前岗位文件（新一任本轮未写出接手清单，直接拿整段旧对话核对岗位文件）：%s' % paths.post_file(pid))
    task_text = (
        '# 换引擎交接清单对账\n\n'
        '请将下面文件逐条核对：\n'
        '%s\n'
        '2. 上一任 Claude 整段旧对话全文：%s\n\n'
        '核对重点：手上在做什么、答应过谁什么、每个事项卡在哪一步、定过的数字和约定。\n'
        '注意事项：\n'
        '- 旧对话中若后文改口推翻了前文旧决定，一律以后文最新决定为准。\n'
        '- 若 prev-full.md 较大，请先查看总行数并分段读取或检索关键词核对，不要一次全文打印撑爆上下文。\n'
        '- 你是只读审查员，不要创建、修改或删除任何文件；请直接在最后一条回复中输出对账结论正文'
        '（逐条列出【漏掉的】和【说错的】；若全部吻合无遗漏无差错，明确写「未发现遗漏或错误」）。\n'
        % (target_line, prev_full_file(pid))
    )
    try:
        task_f.write_text(task_text, encoding='utf-8')
    except OSError as e:
        _finish_reconcile_failed(pid, '写入对账任务单失败：%s' % e, now_ts)
        return False
    h_at = _valid_ts(st.get('handover_at')) or now_ts
    update_state(pid, handover_stage='reconciling', handover_id=hid, handover_at=h_at, reconcile_started_at=now_ts)
    rpid = launch_reconcile_worker(pid, hid)
    if not rpid:
        task_f.unlink(missing_ok=True)
        _finish_reconcile_failed(pid, '后台启动 agy-reconcile 对账进程失败', now_ts)
        return False
    return True


def advance_handover(pid: str, now: Optional[float] = None) -> str:
    """只看完成标记文件且校验 handover_id 一致推进交接对账，异常或超 2 小时自愈清掉。"""
    from . import mail
    now_ts = time.time() if now is None else float(now)
    st = read_state(pid)
    raw_stage = st.get('handover_stage')
    if not raw_stage:
        h_at = _valid_ts(st.get('handover_at'))
        if ((raw_stage is not None and not isinstance(raw_stage, str)) or st.get('handover_id')
                or reconcile_done_file(pid).exists() or (bool(st.get('handover_at')) and h_at is None)
                or (h_at is not None and (now_ts - h_at > HANDOVER_MAX_AGE or h_at - now_ts > 60 or not _has_system_handover_mail(pid)))):
            clear_handover_state(pid)
        return ''
    if not isinstance(raw_stage, str) or raw_stage not in ('wait_turn', 'reconciling'):
        clear_handover_state(pid)
        return ''
    hid = st.get('handover_id')
    h_at = _valid_ts(st.get('handover_at'))
    if not _valid_handover_id(hid) or h_at is None or (now_ts - h_at) > HANDOVER_MAX_AGE or (h_at - now_ts) > 60:
        clear_handover_state(pid)
        return ''
    if raw_stage == 'wait_turn':
        has_turn_mail = any(m.get('kind') in HANDOVER_TURN_KINDS for _, m in mail.pending_mails(pid))
        if not is_busy(pid) and not has_turn_mail:
            start_reconcile(pid, now=now_ts)
            return read_state(pid).get('handover_stage') or ''
        return 'wait_turn'
    started_at = _valid_ts(st.get('reconcile_started_at'))
    if started_at is None or (now_ts - started_at) > HANDOVER_MAX_AGE or (started_at - now_ts) > 60:
        clear_handover_state(pid)
        return ''
    done_f = reconcile_done_file(pid)
    if done_f.is_file():
        try:
            marker = json.loads(done_f.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            marker = None
        if not isinstance(marker, dict) or marker.get('handover_id') != hid or isinstance(marker.get('rc'), bool) or not isinstance(marker.get('rc'), int):
            done_f.unlink(missing_ok=True)
        else:
            rc = int(marker['rc'])
            raw_out = str(marker.get('out') or '')
            out_p = Path(raw_out) if raw_out else None
            done_f.unlink(missing_ok=True)
            reconcile_task_file(pid, hid).unlink(missing_ok=True)
            body = ''
            if rc == 0 and out_p and out_p.is_file():
                try:
                    body = out_p.read_text(encoding='utf-8', errors='replace').strip()
                except OSError:
                    body = ''
            if out_p and out_p != reconcile_out_file(pid):
                out_p.unlink(missing_ok=True)
            if rc == 0 and body and not body.startswith('【没成】'):
                try:
                    roster._atomic_write(reconcile_out_file(pid), body + '\n')
                except OSError:
                    pass
                rev = str(marker.get('reviewer') or 'deepseek')
                g_err = str(marker.get('grok_err') or '')
                _finish_reconcile_ok(pid, body, now_ts, reviewer=rev, grok_err=g_err)
            else:
                rev = str(marker.get('reviewer') or 'deepseek')
                g_err = str(marker.get('grok_err') or '')
                who = 'Grok' if rev == 'grok' else 'DeepSeek'
                base_why = ('%s 对账退出码 %d' % (who, rc)) if rc != 0 else (body.splitlines()[0] if body else '对账输出为空')
                why = ('%s；%s' % (g_err, base_why)) if (rev == 'deepseek' and g_err) else base_why
                _finish_reconcile_failed(pid, why, now_ts)
            return ''
    if now_ts - started_at > RECONCILE_TIMEOUT:
        reconcile_task_file(pid, hid).unlink(missing_ok=True)
        _finish_reconcile_failed(pid, '超过 %d 分钟没出结果' % (RECONCILE_TIMEOUT // 60), now_ts)
        return ''
    return 'reconciling'


def tail_text(pid: str, limit: int = 30) -> tuple:
    try:
        doc = roster.load()
    except roster.LOAD_ERRORS as e:
        return 1, str(e)
    p = roster.by_id(doc, pid)
    if not p:
        return 2, '花名册里没有这个编号：%s' % pid
    if p.get('engine') == 'Agy':
        sdir = paths.agy_state_dir(pid)
        if not (sdir / 'turns.log').exists() and not (sdir / 'turns.log.1').exists():
            return 0, '「%s」还没有 Agy 轮转日志。' % roster.title(p)
        lines = read_turn_log_tail(pid, limit)
        return 0, '\n'.join(lines)
    if not p.get('sid'):
        return 0, '「%s」现在没有会话。' % roster.title(p)
    turns = _extract_claude_dialogue(p['sid'], limit=limit)
    return 0, ('\n\n'.join(turns) if turns else '「%s」还没有可读的对话正文记录。' % roster.title(p))


def pending_decision_marks_file() -> Path:
    return paths.cache_dir() / 'pending-decision-marks.json'


def _save_pending_decision_marks(entries: dict) -> None:
    p = pending_decision_marks_file()
    try:
        if not entries:
            p.unlink(missing_ok=True)
            return
        roster._atomic_write(p, json.dumps(entries, ensure_ascii=False) + '\n')
    except OSError:
        pass


def _push_decisions(pairs) -> None:
    from . import decide
    for item, path in pairs:
        try:
            decide._push(item, path)
        except Exception:
            pass


def flush_pending_decision_marks(now: Optional[float] = None) -> None:
    from . import mail
    p = pending_decision_marks_file()
    if not p.exists():
        return
    to_push = []
    try:
        with _file_lock(paths.cache_dir() / 'pending-decision-marks.lock'):
            if not p.exists():
                return
            entries = json.loads(p.read_text(encoding='utf-8'))
            if not isinstance(entries, dict) or not entries:
                _save_pending_decision_marks({})
                return
            remain = {}
            for item_id, rec in list(entries.items()):
                if not isinstance(rec, dict):
                    continue
                rt = {item_id: rec['ts']} if rec.get('ts') is not None else None
                if mark_decision_refs([item_id], delivered=bool(rec.get('delivered')),
                                      failed=bool(rec.get('failed')), ref_ts=rt, _to_push=to_push):
                    remain[item_id] = rec
            _save_pending_decision_marks(remain)
    except (OSError, ValueError) as e:
        mail._log_throttled(p, '补标待写拍板事项失败：%s' % e, time.time() if now is None else float(now))
    _push_decisions(to_push)


def mark_decision_refs(refs, delivered: bool, failed: bool = False,
                       ref_ts: Optional[dict] = None, _to_push: Optional[list] = None) -> list:
    """更新拍板事项的已送达/失败标记；单件写盘遇 OSError 只记日志并记待补标，不往外抛。"""
    from . import decide, mail
    if not isinstance(refs, (list, tuple)):
        return []
    rt = ref_ts if isinstance(ref_ts, dict) else {}
    written, missed = [], []
    for item_id in refs:
        try:
            path = decide._item_path(item_id)
            item = decide._read(path)
        except decide.InputError:
            continue
        if item_id in rt:
            try:
                if decide._ts(item.get('answer') or {}) != float(rt[item_id]):
                    continue
            except (TypeError, ValueError):
                pass
        if delivered:
            item['delivered'], item['pushed'] = True, False
        elif failed:
            if item.get('delivered'):
                continue
            item['tries'] = item.get('tries', 0) + decide.MAX_TRIES
        try:
            decide._write(path, item)
        except OSError as e:
            mail._append_failed_log('[%s] 拍板事项 %s 写送达标记失败：%s — 路径：%s\n' % (
                time.strftime('%m-%d %H:%M:%S'), item_id, e, path))
            missed.append(item_id)
            continue
        written.append((item, path))
    if missed and _to_push is None:
        try:
            with _file_lock(paths.cache_dir() / 'pending-decision-marks.lock'):
                try:
                    cur = json.loads(pending_decision_marks_file().read_text(encoding='utf-8'))
                except (OSError, ValueError):
                    cur = {}
                cur = cur if isinstance(cur, dict) else {}
                for item_id in missed:
                    cur[item_id] = {'delivered': bool(delivered), 'failed': bool(failed), 'ts': rt.get(item_id)}
                _save_pending_decision_marks(cur)
        except OSError:
            pass
    if delivered:
        if _to_push is not None:
            _to_push.extend(written)
        else:
            _push_decisions(written)
    return missed


def stop_idle_old_claude_sessions(person: dict, by_sid: dict) -> list:
    """清理 old_sids 里已下岗、当前空闲且无人连接的旧 Claude 后台会话（只停进程不删记录，停不掉仅记日志不报错）。"""
    if not isinstance(person, dict) or not isinstance(by_sid, dict):
        return []
    from . import mail, status
    cur_sid = person.get('sid')
    now_ts = time.time()
    stopped, seen = [], set()
    for old_sid in person.get('old_sids') or ():
        if not isinstance(old_sid, str) or not old_sid or old_sid == cur_sid or old_sid in seen:
            continue
        seen.add(old_sid)
        s = by_sid.get(old_sid)
        if not isinstance(s, dict):
            continue
        job = s.get('job')
        if not (s.get('alive') and s.get('kind') == 'background' and isinstance(job, str) and job):
            continue
        if s.get('busy') or s.get('waiting') or s.get('state') == 'working':
            continue
        if s.get('nostatus'):
            last = status.last_active(old_sid)
            if last is None or (now_ts - last) < 1800:
                continue
        raw_name = s.get('name') or person.get('session') or person.get('name') or ''
        sname = raw_name if isinstance(raw_name, str) else ''
        try:
            att = ext.attached(job, sname, old_sid)
            if att is not False:
                continue
            ext.stop(job)
            stopped.append(job)
        except Exception as e:
            mail._append_failed_log('[%s] %s 清理空闲旧 Claude 会话 %s 失败：%s\n' % (
                time.strftime('%m-%d %H:%M:%S', time.localtime(now_ts)),
                person.get('id') or '', job, e))
    return stopped


def claude_switch_blocker(p: dict, s: dict, force_bg: bool = False) -> Optional[str]:
    """切往 Agy 前检查旧 Claude 会话是否可以现在切换；能切返回 None，否则返回暂不切换原因。"""
    if s.get('status') in ('busy', 'waiting'):
        return '正在忙'
    if s.get('state') == 'working' and s.get('alive') and not force_bg:   # 没有进程的 working 是残留，和 status.py 一个口径
        return '挂着后台任务'
    if s.get('alive') and s.get('kind') != 'background':
        return '窗口开在别处停不掉'
    if s.get('alive') and s.get('job'):
        att = ext.attached(s['job'], s.get('name') or p.get('session') or p['name'], p.get('sid'))
        if att is None:
            return '查不到有没有人接着'
        if att:
            return '有人接着'
    return None


def align_unlocked(pid: str, force_bg: bool = False, model_override: Optional[str] = None,
                   now=None, from_run_loop: bool = False, wait_grace: bool = False) -> tuple:
    """调用方已拿好该人员派活锁时执行对齐。返回 ('aligned'|'noop'|'skip'|'fail', 说明)。"""
    from . import handoff, mail, moved, status
    now = time.time() if now is None else float(now)
    try:
        doc = roster.load()
        p = roster.by_id(doc, pid)
        if not p or p.get('role') == 'helper':
            return 'noop', '无需对齐'
        want = roster.target_engine(doc, p)
        cur_eng = p.get('engine', 'Claude')
        if want == cur_eng:   # 已对齐的不现查快照：那要抢 status.lock、卡任务栏刷新
            return 'noop', '已在 %s 上' % want
        snap0 = status.snapshot(max_age=0)
        moved.adopt(doc, snap0)
        doc = roster.load()
    except roster.LOAD_ERRORS as e:
        return 'fail', str(e)
    p = roster.by_id(doc, pid)
    if not p:
        return 'noop', '无需对齐'
    want, cur_eng = roster.target_engine(doc, p), p.get('engine', 'Claude')   # 现查快照那几秒里别处可能改过目标
    if want == cur_eng:
        return 'noop', '已在 %s 上' % want
    if want == 'Agy':
        sid = p.get('sid')
        if sid:
            if snap0.get('stale'):
                if 'error' in snap0:
                    return 'skip', '查不到 Claude 会话状态：%s' % snap0['error']
                try:
                    by_sid = status._parse(ext.agents(True))['by_sid']
                except ext.ExtError as e:
                    return 'skip', '查不到 Claude 会话状态：%s' % e
            else:
                by_sid = snap0['by_sid']
            s = by_sid.get(sid) or {}
            why = claude_switch_blocker(p, s, force_bg=force_bg)
            if why:
                return 'skip', why
            if s.get('alive') and s.get('job'):
                try:
                    ext.stop(s['job'])
                except ext.ExtError as e:
                    return 'skip', '旧后台会话停不掉：%s' % e
            stop_idle_old_claude_sessions(p, by_sid)
        elif not snap0.get('stale'):
            stop_idle_old_claude_sessions(p, snap0.get('by_sid') or {})
        tail_file = write_prev_tail(pid, sid, old_engine='Claude')
        full_file = write_prev_full(pid, sid)
        full_path = full_file or prev_full_file(pid)
        checklist = checklist_file(pid)
        has_full = full_file is not None
        hid = new_handover_id() if has_full else ''
        try:
            update_state(pid, handover_stage='wait_turn' if has_full else '', handover_id=hid,
                         handover_at=now if has_full else 0.0, reconcile_started_at=0.0)
        except OSError:
            pass
        prepare_handover_files(pid)
        explicit_model = model_override if (model_override and agy.is_agy_model(model_override)) else None
        pinned_model = explicit_model or (p.get('model') if agy.is_agy_model(p.get('model')) else None)
        use_model = agy.resolve_model(pinned_model, roster.planned_agy_model(doc, p))
        try:
            post = posts.ensure_post(p)
            greet = ('【引擎接替交接】你现在在 agy 上接手「%s」。\n1. 先读岗位文件 %s 和 %s 下最近三份汇报'
                     % (roster.title(p), post, paths.reports_dir(pid)))
            if tail_file:
                greet += '，以及上一任最近对话摘录 %s' % tail_file
            if full_file:
                greet += '；整段旧对话全文在 %s' % full_file
            else:
                greet += '；整段旧对话路径 %s（本次未找到旧对话记录）' % full_path
            greet += '。\n2. 全部记忆文件已在 AGENTS.md 和 %s 中共享继承。\n' % paths.memory_dir()
            greet += '3. ' + handover_rules_text(p, full_path, checklist)
            if p.get('role') == 'leader':
                staffs = [s for s in doc['people'] if s.get('dept') == p.get('dept') and s.get('role') == 'staff']
                if staffs:
                    items = []
                    for s in staffs:
                        rep = posts.latest_report(s['id'], with_body=False)
                        items.append('%s（%s，最新汇报：%s）' % (s['name'], s['id'], rep['path'].name if rep else '无'))
                    greet += '\n本部门在岗员工：' + '；'.join(items)
            mail.purge_residual(pid)
            h_mail = mail.enqueue(pid, greet, sender='系统交接', kind='handover', now=now, prepend=True)
        except (OSError, ValueError) as e:
            return 'fail', '写入交接信失败：%s' % e

        def to_agy(d):
            cur = roster.by_id(d, pid)
            handoff.save_claude_config(cur)
            roster.set_agy_sid(d, pid, None)
            cur['engine'] = 'Agy'
            if explicit_model:
                cur['model'] = explicit_model
            elif not agy.is_agy_model(cur.get('model')):
                cur.pop('model', None)

        try:
            roster.update(to_agy)
        except roster.LOAD_ERRORS as e:
            try:
                h_mail.unlink()
            except OSError:
                pass
            return 'fail', str(e)
        try:
            update_state(pid, align_skip='', failures=0, paused=False, last_state='ok', last_error='',
                         handover_stage='wait_turn' if has_full else '', handover_id=hid,
                         handover_at=now if has_full else 0.0,
                         reconcile_started_at=0.0, handoff_after_turn=False,
                         last_turn_at=0.0, last_turn_sid='')
            note = ''
        except OSError as e:
            note = '（agy 状态没写进：%s，任务栏可能还挂着旧的暂停）' % e
        return 'aligned', '已切到 Agy（模型 %s）%s' % (use_model, note)

    if not from_run_loop and is_busy(pid):
        return 'skip', 'Agy 正在忙，等当前这一轮跑完再换'
    st0 = read_state(pid)
    if st0.get('paused') and st0.get('last_error') == SWITCHBACK_UNSURE:
        return 'skip', '%s（superclaude 重连 %s 或按 T 再试）' % (SWITCHBACK_UNSURE, pid)
    if not from_run_loop and p.get('sid'):
        busy_state = check_agy_conversation_busy(pid, p['sid'], wait_grace=wait_grace)
        if busy_state:
            if busy_state == 'grace':
                return 'skip', GRACE_BUSY_SKIP
            why = ('这个 Agy 会话正在别处打开着，先关掉那边再换' if busy_state == 'active'
                   else '查不准这个 Agy 会话是不是在别处开着，暂不切换')
            if not st0.get('paused'):
                try:
                    update_state(pid, last_state='error', last_error=SKIPPED_BACK + '%s，superclaude 重连 %s 再试' % (why, pid))
                except OSError:
                    pass
            return 'skip', why
    rc_h, msg_h = handoff._handoff(p, snap0, None, force=True, from_run_loop=True)
    try:
        back = rc_h == 0 and (roster.by_id(roster.load(), pid) or {}).get('engine', 'Claude') == 'Claude'
    except roster.LOAD_ERRORS:
        back = False
    if not back:   # 新会话可能已经起了：不自动重做，等人看
        update_state(pid, paused=True, last_state='error', last_error=SWITCHBACK_UNSURE, switchback_note=msg_h)
        return 'fail', msg_h
    reconcile_done_file(pid).unlink(missing_ok=True)
    update_state(pid, align_skip='', handoff_after_turn=False, handover_stage='', handover_id='',
                 handover_at=0.0, reconcile_started_at=0.0)
    return 'aligned', msg_h


def align_person(pid: str, force_bg: bool = False, model_override: Optional[str] = None,
                 now=None, from_run_loop: bool = False, wait_grace: bool = False) -> tuple:
    """按花名册 target_engine 对齐单个人（拿派活锁）。返回 ('aligned'|'noop'|'skip'|'fail', 说明)。"""
    from . import call
    try:
        p0 = roster.by_id(roster.load(), pid)
    except roster.LOAD_ERRORS as e:
        return 'fail', str(e)
    if not p0 or p0.get('role') == 'helper':
        return 'noop', '无需对齐'
    try:
        lock = call._take_lock(p0.get('dept', ''), p0['name'])
    except call._CallError as e:
        return 'skip', str(e)
    try:
        return align_unlocked(pid, force_bg=force_bg, model_override=model_override,
                              now=now, from_run_loop=from_run_loop, wait_grace=wait_grace)
    finally:
        lock.close()


QUOTA_FALLBACK_HOLD = 1800
_QUOTA_ERR_RE = re.compile(
    r'\bresource_exhausted\b'
    r'|\bquota\s+(?:limit\s+)?(?:exceeded|exhausted|reached)\b'
    r'|\b(?:exceeded|exhausted|reached)\b[^\n]{0,60}\bquota\b'
    r'|\b(?:usage|spending)\s+limit\s+(?:exceeded|exhausted|reached)\b'
    r'|\bout\s+of\s+(?:quota|(?:[\w-]+\s+){0,2}credits)\b'
    r'|\bhit\s+your\b[^\n]{0,40}\blimit\b',
    re.I,
)


def _is_quota_error_text(err_text: str, result_ev: dict) -> bool:
    combined = '%s\n%s' % (err_text or '', (result_ev or {}).get('error') or '')
    return bool(_QUOTA_ERR_RE.search(combined))


def _bucket_exhausted_reset(model: str, now: float, refreshed=False, hint_quota=False) -> Optional[float]:
    """模型所在额度桶用完了就返回重置时刻（多个窗口满时取较晚）；本地缓存没到 100% 时现刷一次 agy usage 再判。"""
    from . import render
    try:
        b = agy.bucket(model)
    except agy.AgyError:
        return (now + QUOTA_FALLBACK_HOLD) if hint_quota else None
    agy_lim = render.read_helper_limits(now, with_resets=True).get('agy')
    data = agy_lim.get(b) if isinstance(agy_lim, dict) else None
    resets_map = (data or {}).get('resets') or {}
    full = [float(resets_map[label]) for label, pct in ((data or {}).get('pools') or ())
            if pct >= 100 and resets_map.get(label) and float(resets_map[label]) > now]
    if full:
        return max(full)
    if not refreshed and agy.refresh_usage(now=now):
        return _bucket_exhausted_reset(model, now, refreshed=True, hint_quota=hint_quota)
    if hint_quota:
        return now + QUOTA_FALLBACK_HOLD
    return None


def quota_hold(st: dict, now: float, pid: Optional[str] = None, person: Optional[dict] = None) -> bool:
    """上一轮撞了额度、还没到重置时刻：不起轮转，信留着；若当前要用的模型换到了另一个桶（或旧状态无 quota_bucket）则放行并清掉 quota 状态。"""
    try:
        holding = st.get('last_state') == 'quota' and now < float(st.get('quota_reset') or 0)
    except (TypeError, ValueError):
        return False
    if not holding:
        return False
    target_pid = pid or (person or {}).get('id') or st.get('quota_pid')
    missing_bucket = 'quota_bucket' not in st or st.get('quota_bucket') is None
    rec_bucket = st.get('quota_bucket')
    release = missing_bucket
    if not release and rec_bucket is not None:
        doc_q = paths.cached_json(paths.roster_file(), lambda d: d if isinstance(d, dict) and isinstance(d.get('people'), list) else None)
        if person is None and target_pid and doc_q:
            person = roster.by_id(doc_q, target_pid)
        try:
            planned_q = roster.planned_agy_model(doc_q, person) if (doc_q and person) else None
            cur_bucket = agy.bucket(agy.resolve_model((person or {}).get('model'), planned_q))
        except agy.AgyError:
            cur_bucket = ''
        release = bool(cur_bucket and cur_bucket != rec_bucket)
    if release:
        if not target_pid:
            return True
        old_rst = st.get('quota_reset')

        def _clear_q(s):
            if s.get('last_state') == 'quota':
                s.update(last_state='ok', quota_reset=None, quota_bucket='', last_error='')

        try:
            if not _release_quota_mails(target_pid, now=now, old_reset=old_rst):
                return True
            mutate_state(target_pid, _clear_q)
            st.update(last_state='ok', quota_reset=None, quota_bucket='', last_error='')
        except OSError:
            return True
        return False
    return True


def _append_turn_log(pid: str, text: str) -> None:
    p = paths.agy_state_dir(pid) / 'turns.log'
    p.parent.mkdir(parents=True, exist_ok=True)
    raw = text.encode('utf-8', errors='replace')
    try:
        size = p.stat().st_size
    except OSError:
        size = 0
    if size > 0 and size + len(raw) > TURN_LOG_MAX_BYTES:
        try:
            os.replace(str(p), str(p.with_name('turns.log.1')))
        except OSError:
            pass
    with open(str(p), 'ab') as f:
        f.write(raw)


def run_loop(pid: str, now=None) -> int:
    """superclaude agy-run <编号>：拿着运行锁逐封处理到期信，一轮一封。"""
    from . import call, handoff, mail
    lp = _lock_path(pid)
    lp.parent.mkdir(parents=True, exist_ok=True)
    run_lock = open(str(lp), 'a')
    try:
        try:
            p0 = roster.by_id(roster.load(), pid)
        except roster.LOAD_ERRORS:
            return 1
        if not p0:
            return 0
        try:
            plock = call._take_lock(p0.get('dept', ''), p0['name'])
        except call._CallError:
            return 0
        try:
            try:
                fcntl.flock(run_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return 0
            doc = roster.load()
            person = roster.by_id(doc, pid)
            if not person or person.get('role') == 'helper' or person.get('engine') != 'Agy':
                return 0
            t0 = time.time() if now is None else float(now)
            update_state(pid, holder='run', pid=os.getpid(), started_at=t0, turn_kind='')
        finally:
            plock.close()

        ran_sid, ran_at = None, None
        while True:
            t_now = time.time() if now is None else float(now)
            st = read_state(pid)
            if st.get('paused') or int(st.get('failures') or 0) >= 2:
                update_state(pid, paused=True, holder='', turn_kind='')
                break
            holding_q = quota_hold(st, t_now, pid=pid)
            due = mail.pending_mails(pid, due_before=t_now)
            if due and is_reconcile_holding(st, t_now):
                due = [(mp, md) for mp, md in due if md.get('kind') == 'handover']
            if not due or holding_q:
                update_state(pid, holder='', turn_kind='')
                break
            try:
                sid_now = (roster.by_id(roster.load(), pid) or {}).get('sid')
            except roster.LOAD_ERRORS:
                sid_now = None   # 下面挪进 doing/ 后再读花名册会按异常收拾
            in_grace = (ran_sid is not None and sid_now == ran_sid
                        and ran_at is not None and 0 <= time.monotonic() - ran_at < RAN_ACTIVE_GRACE)
            if sid_now and not in_grace:   # 自己刚跑完的会话 30 秒内免查，超过照查
                convs = ext.agy_active_conversations()
                if convs is None or sid_now.lower() in convs:   # 会话在手机/网页上开着或查不准：信不动，礼让退出
                    update_state(pid, holder='', turn_kind='')
                    break
            mpath, mdoc = due[0]
            doing_path = mail.move_mail(mpath, 'doing')
            if not doing_path:
                def inc_move_err(s):
                    f = int(s.get('failures') or 0) + 1
                    s.update(failures=f, paused=(f >= 2), last_state='error', last_error='信箱挪入 doing 失败', holder='', turn_kind='')

                mutate_state(pid, inc_move_err)
                break
            update_state(pid, turn_kind=str(mdoc.get('kind') or 'mail'))
            moved_to_done = None
            refs_delivered = False
            try:
                doc = roster.load()
                person = roster.by_id(doc, pid)
                if not person or person.get('engine') != 'Agy':
                    mail.move_mail(doing_path, '')
                    update_state(pid, holder='', turn_kind='')
                    break
                refs = mdoc.get('ref') if isinstance(mdoc.get('ref'), list) else None
                ref_ts = mdoc.get('ref_ts') if isinstance(mdoc.get('ref_ts'), dict) else None
                if refs and all(mail._ref_delivered(r) for r in refs):
                    mail.move_mail(doing_path, 'done')
                    continue
                if refs and ref_ts and any(mail._ref_stale(r, ref_ts.get(r)) for r in refs):
                    if mail._is_system_followup(mdoc):
                        mail._strip_followup_decision(mdoc)
                        refs, ref_ts = None, None
                        mail._atomic_json(doing_path, mdoc)
                    else:
                        mdoc['superseded'] = True
                        mail._atomic_json(doing_path, mdoc)
                        mail.move_mail(doing_path, 'done')
                        continue
                cwd = write_agents_md(doc, person).parent
                use_model = agy.resolve_model(person.get('model'), roster.planned_agy_model(doc, person))
                cur_sid = person.get('sid')
                stamp = time.strftime('%m-%d %H:%M:%S', time.localtime(t_now))
                _append_turn_log(pid, '\n=== [%s] 收信（来自 %s）===\n%s\n' % (stamp, mdoc.get('from', ''), mdoc.get('text', '')))
                result_ev = {}
                captured_sid = [cur_sid]
                got_text = [False]

                def record_sid(cand):
                    if roster.is_sid(cand) and cand != captured_sid[0]:
                        captured_sid[0] = cand
                        roster.update(lambda d: roster.set_agy_sid(d, pid, cand))

                def on_line(line: str):
                    s = line.strip()
                    if not s.startswith('{'):
                        return
                    try:
                        ev = json.loads(s)
                    except (ValueError, RecursionError):
                        return
                    if not isinstance(ev, dict):
                        return
                    kind = ev.get('event')
                    if kind == 'init' and ev.get('conversation_id'):
                        record_sid(ev['conversation_id'])
                    elif kind == 'step_update':
                        su = ev.get('step_update') or {}
                        delta = su.get('text_delta')
                        if isinstance(delta, str) and delta:
                            got_text[0] = True
                            _append_turn_log(pid, delta)
                    elif kind == 'result' and isinstance(ev.get('result'), dict):
                        result_ev.update(ev['result'])
                        if ev['result'].get('conversation_id'):
                            record_sid(ev['result']['conversation_id'])

                rc, timed_out, err_text = ext.agy_stream_turn(
                    str(mdoc.get('text') or ''), cwd, use_model, TURN_TIMEOUT, sid=cur_sid, on_line=on_line)
                not_found_txt = ((err_text or '') + ' ' + str(result_ev.get('error') or '')).lower()
                # 只认「conversation … not found」（真机原文 conversation "<uuid>" not found）；模型找不到、接口 404 走普通失败，不丢会话
                if rc != 0 and cur_sid and re.search(r'\bconversation\b[^\n]*\bnot found\b', not_found_txt):
                    roster.update(lambda d: roster.set_agy_sid(d, pid, None))
                    update_state(pid, handoff_after_turn=False)
                    captured_sid[0] = None
                    result_ev.clear()
                    got_text[0] = False   # 旧会话吐过的字不算新会话的：新会话只在 result 给正文时照样补进 turns.log
                    rc, timed_out, err_text = ext.agy_stream_turn(
                        '（原会话记录不存在，按新会话重开，请先读 AGENTS.md 和岗位文件）\n\n' + str(mdoc.get('text') or ''),
                        cwd, use_model, TURN_TIMEOUT, sid=None, on_line=on_line)
                ran_sid, ran_at = captured_sid[0], time.monotonic()
                t_end = time.time() if now is None else float(now)
                end_sid = captured_sid[0] or ''

                denied = result_ev.get('denied_actions') or []
                resp = result_ev.get('response') if isinstance(result_ev.get('response'), str) else ''
                if resp.strip() and not got_text[0]:   # 没收到逐字输出、只在 result 里给了正文：补进 turns.log，切回 Claude 的摘录才有内容
                    _append_turn_log(pid, resp)
                # 末步只用工具干完活、没再出字也算成功
                status_ok = rc == 0 and not timed_out and result_ev.get('status') == 'SUCCESS'
                _append_turn_log(pid, '\n--- 结果 status=%s rc=%d ---\n' % (result_ev.get('status'), rc))

                if status_ok and not denied:
                    done_path = mail.move_mail(doing_path, 'done')
                    if not done_path:
                        raise OSError('信箱挪入 done 失败')
                    moved_to_done = done_path
                    if refs:
                        mark_decision_refs(refs, delivered=True, ref_ts=ref_ts)
                    refs_delivered = True
                    st_prev = read_state(pid)
                    done_kw = ({'handover_at': 0.0} if not st_prev.get('handover_stage')
                               and mdoc.get('kind') == 'handover' and mdoc.get('from') == '系统交接' else {})
                    update_state(pid, failures=0, paused=False, last_state='ok', last_error='',
                                 quota_reset=None, quota_bucket='', last_turn_at=t_end, last_turn_sid=end_sid, turn_kind='', **done_kw)
                    if st_prev.get('handover_stage') == 'wait_turn':
                        start_reconcile(pid, now=t_now)
                elif denied:
                    names = [str(a.get('action') or a) if isinstance(a, dict) else str(a)
                             for a in (denied if isinstance(denied, list) else [denied])]

                    def inc_denied(s, te=t_end, es=end_sid):
                        f = int(s.get('failures') or 0) + 1
                        s.update(failures=f, paused=(f >= 2), last_state='denied', last_error='被拦：' + '、'.join(names),
                                 last_turn_at=te, last_turn_sid=es)

                    st_den = mutate_state(pid, inc_denied)
                    follow_up = not mdoc.get('followup') and not st_den.get('paused')   # 补信本身被拦不再补，免得一层套一层
                    # 被拦就是没落实，这里从不标送达：拍板回话不再补信时信回信箱顶层、人暂停等重连；补了信由补信送达时再标
                    hold = bool(refs) and not follow_up
                    if hold:
                        update_state(pid, paused=True, last_error=DECIDE_DENIED)
                    if follow_up:   # 先把补信落进信箱，原信再进 done/：补信写不进去时原信还在 doing/，按异常处理
                        follow = ('【系统自动补信】刚才那一轮在无头模式下因动作（%s）需要人工确认被自动拒绝并中止了本轮。'
                                  '请换不需要人工确认的做法把刚才的事收尾，或用 `superclaude ask %s <事项.json>` 上报老板拍板。'
                                  % ('、'.join(names), pid))
                        carry = mdoc.get('kind') == 'decide' or bool(refs)
                        if carry:   # 带拍板回话原文的补信本身就是拍板信：留着 ref，补信送完才算送达，清残信也不删
                            follow += '\n\n——以下为本轮需继续落实的拍板回话原文——\n' + str(mdoc.get('text') or '')
                        mail.enqueue(pid, follow, sender='系统', kind='decide' if carry else 'denied_followup',
                                     ref=refs or None, ref_ts=ref_ts, now=t_now, followup=True)
                    mail.move_mail(doing_path, '' if hold else 'done')
                else:
                    q_rst = _bucket_exhausted_reset(use_model, t_now, hint_quota=_is_quota_error_text(err_text, result_ev))
                    if q_rst:
                        try:
                            q_bucket = agy.bucket(use_model)
                        except agy.AgyError:
                            q_bucket = ''
                        mdoc['due'] = q_rst
                        mdoc['quota_due'] = q_rst
                        mail._atomic_json(doing_path, mdoc)
                        mail.move_mail(doing_path, '')
                        update_state(pid, last_state='quota', quota_reset=q_rst, quota_bucket=q_bucket,
                                     quota_pid=pid, last_error='额度用完', holder='', turn_kind='',
                                     last_turn_at=t_end, last_turn_sid=end_sid)
                        break
                    why_err = '运行超时' if timed_out else ('出错（退出码 %d）' % rc)
                    mail._log_mail_failure(person, 'agy 轮转' + why_err, mail.move_mail(doing_path, 'failed') or doing_path, t_now)
                    if refs:
                        mark_decision_refs(refs, delivered=False, failed=True, ref_ts=ref_ts)

                    def inc_err(s, why=why_err, te=t_end, es=end_sid):
                        f = int(s.get('failures') or 0) + 1
                        s.update(failures=f, paused=(f >= 2), last_state='error', last_error=why,
                                 last_turn_at=te, last_turn_sid=es)

                    mutate_state(pid, inc_err)
            except Exception as e:
                if moved_to_done is not None and moved_to_done.exists():
                    f_dst = moved_to_done
                    filed_msg = '轮转收尾异常（原信已在 done/）'
                elif doing_path.exists():
                    f_dst = mail.move_mail(doing_path, 'failed') or doing_path
                    filed_msg = '送信失败已归入 failed/'
                else:
                    f_dst = next((p for p in (
                        paths.mail_dir(pid) / 'done' / doing_path.name,
                        paths.mail_dir(pid) / 'failed' / doing_path.name,
                        paths.mail_dir(pid) / doing_path.name,
                    ) if p.exists()), None)
                    filed_msg = '轮转内部异常'
                where_txt = str(f_dst) if f_dst is not None else '（原信文件已不在）'
                mail._log_mail_failure(p0, 'agy 轮转内部异常：%s' % e, where_txt, t_now, filed=filed_msg)
                if mdoc.get('ref') and not refs_delivered:
                    try:
                        mark_decision_refs(mdoc['ref'], delivered=False, failed=True, ref_ts=mdoc.get('ref_ts'))
                    except Exception:
                        pass

                def inc_exc(s, err_msg=str(e)):
                    f = int(s.get('failures') or 0) + 1
                    s.update(failures=f, paused=(f >= 2), last_state='error', last_error=('内部异常：%s' % err_msg)[:120])

                try:
                    st_exc = mutate_state(pid, inc_exc)
                except OSError:
                    st_exc = {'paused': True}
                try:
                    _append_turn_log(pid, '\n--- 轮转异常：%s ---\n' % e)
                except OSError:
                    pass
                if mdoc.get('kind') != 'crash_notice' and not st_exc.get('paused'):
                    notice = ('【系统提醒】上一轮处理信件时发生异常（%s），原信保存在 %s 。'
                              '请先读原信并核对岗位文件、代码与汇报已做到哪一步，不要重复执行有副作用的动作。' % (e, where_txt))
                    try:
                        mail.enqueue(pid, notice, sender='系统', kind='crash_notice', now=t_now)
                    except OSError:
                        pass
                if st_exc.get('paused'):
                    try:
                        update_state(pid, holder='', turn_kind='')
                    except OSError:
                        pass
                    break
                continue

            after = read_state(pid)
            doc_after = roster.load()
            p_after = roster.by_id(doc_after, pid)
            need_align = bool(p_after and roster.target_engine(doc_after, p_after) != p_after.get('engine', 'Claude'))
            need_handoff = bool(after.get('handoff_after_turn') and p_after)
            if need_align or need_handoff or not p_after:
                update_state(pid, holder='', turn_kind='')
                if need_align:   # 对齐成功时 align_unlocked 自己清「本轮后换班」；拿不到锁跳过就留着
                    res, why = align_person(pid, now=t_now, from_run_loop=True)
                    if res == 'skip' and not read_state(pid).get('paused'):   # 送信节拍不替人切回：留一句让任务栏看得见；暂停的有自己的原因
                        update_state(pid, last_state='error', last_error=SKIPPED_BACK + '%s，superclaude 重连 %s 再试' % (why, pid))
                elif need_handoff and handoff.run(pid, force=True, from_run_loop=True)[0] == 0:
                    update_state(pid, handoff_after_turn=False)
                return 0
        return 0
    finally:
        try:
            st_fin = read_state(pid)
            if st_fin.get('holder') == 'run' and st_fin.get('pid') == os.getpid():
                update_state(pid, holder='', turn_kind='')
        except OSError:
            pass
        try:
            fcntl.flock(run_lock, fcntl.LOCK_UN)
        except OSError:
            pass
        run_lock.close()


LOCK_POLL_INTERVAL = 0.5
ACTIVE_GRACE = 20.0          # 等到后台那一轮放锁后，它的会话还会显示 active 一小会儿：最多等这么多秒再判「在别处开着」
ACTIVE_RETRY_INTERVAL = 1.0


def check_agy_conversation_busy(pid: str, sid: str, wait_grace: bool = False) -> str:
    """A3 活跃会话检查：返回 ''（空闲可操作）/ 'active'（在别处开着）/ 'uncertain'（查不准）/ 'grace'（刚跑完不阻塞跳过）。
    命中 active 且上一轮结束距今不到 30 秒时：wait_grace=False 立即返回 'grace'；wait_grace=True 隔 1s 复查最多等 20s。"""
    convs = ext.agy_active_conversations()
    if convs is None:
        return 'uncertain'
    low = sid.lower()
    if low not in convs:
        return ''
    st = read_state(pid)
    check_ts = time.time()
    last_end = _valid_ts(st.get('last_turn_at')) or _valid_ts(st.get('ended_at'))
    rec_sid = st.get('last_turn_sid')
    if last_end is not None and (not rec_sid or rec_sid == sid) and 0 <= check_ts - last_end < RAN_ACTIVE_GRACE:
        if not wait_grace:
            return 'grace'
        deadline = time.monotonic() + ACTIVE_GRACE
        while time.monotonic() < deadline:
            time.sleep(ACTIVE_RETRY_INTERVAL)
            convs = ext.agy_active_conversations()
            if convs is not None and low not in convs:
                return ''
        if convs is None:
            return 'uncertain'
    return 'active'


def _drain_wait_keypress(hint: str, pending_state: Optional[list] = None) -> bool:
    """等待后台轮转或交接期间：裸敲单次换行消费掉并提示；若有 >1 字节正文/多行粘贴则不读（保留给后续 Agy），仅按字节数变化提示一次。"""
    try:
        if not sys.stdin.isatty():
            return False
        fd = sys.stdin.fileno()
        ready, _, _ = select.select([fd], [], [], 0)
        if not ready:
            return False
        buf = array.array('i', [0])
        fcntl.ioctl(fd, termios.FIONREAD, buf)
        nbytes = int(buf[0])
        if nbytes <= 0:
            return False
        if nbytes == 1:
            chunk = os.read(fd, 1)
            if pending_state is not None:
                pending_state[0] = 0
            if not chunk:
                return False
            print('\n' + hint, flush=True)
            return True
        if pending_state is not None:
            if pending_state[0] == nbytes:
                return False
            pending_state[0] = nbytes
        print('\n' + hint, flush=True)
        return True
    except (OSError, ValueError, AttributeError, TypeError):
        return False


def _wait_for_run_lock(pid: str, person: dict, run_lock) -> None:
    print('「%s」正在后台跑这一轮，下面是实时日志；这一轮一结束就自动打开 Agy 界面（退出 Agy 后自动回到这里）。'
          % roster.title(person), flush=True)
    wait_t0 = time.time()
    pending_in = [0]
    tlog = paths.agy_state_dir(pid) / 'turns.log'
    decoder = codecs.getincrementaldecoder('utf-8')('replace')
    pos = 0
    try:
        with open(str(tlog), 'rb') as tf:
            tf.seek(0, os.SEEK_END)
            pos = tf.tell()
            start = max(0, pos - 256 * 1024)
            tf.seek(start)
            raw = tf.read(pos - start)
        lines = raw.decode('utf-8', errors='replace').splitlines(True)
        tail = (lines[-40:] if len(lines) > 40 or start == 0 else lines[1:][-40:])
        if tail:
            print(''.join(tail), end='', flush=True)
    except OSError:
        pass
    while True:
        time.sleep(LOCK_POLL_INTERVAL)
        try:
            with open(str(tlog), 'rb') as tf:
                tf.seek(0, os.SEEK_END)
                size = tf.tell()
                if size < pos:
                    pos = 0
                    decoder.reset()
                if size > pos:
                    tf.seek(pos)
                    chunk = tf.read(size - pos)
                    pos += len(chunk)
                    txt = decoder.decode(chunk)
                    if txt:
                        print(txt, end='', flush=True)
        except OSError:
            pass
        st_w = read_state(pid)
        sec_w = int(max(0, time.time() - (_valid_ts(st_w.get('started_at')) or wait_t0)))
        wait_msg = ('⏳ 另一个窗口正开着该会话（已打开 %ds），那边退出后自动进入；按 Ctrl+C 可返回说明屏。' % sec_w
                    if st_w.get('holder') == 'open'
                    else '⏳ 后台正在处理信件（已运行 %ds），这一轮跑完自动进入对话；按 Ctrl+C 可返回说明屏。' % sec_w)
        _drain_wait_keypress(wait_msg, pending_in)
        try:
            fcntl.flock(run_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError as e:
            if e.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR):
                raise
    print('\033[2J\033[H', end='', flush=True)


def _wait_for_handover(pid: str, person: dict) -> str:
    """交接中只读跟随实时进度与 turns.log，不抢 run.lock、不堵后台对账；返回 'done' 或 'interrupted'。"""
    from . import mail
    tlog = paths.agy_state_dir(pid) / 'turns.log'
    decoder = codecs.getincrementaldecoder('utf-8')('replace')
    pos = 0
    mail.maybe_start()
    last_step = None
    last_kick = time.monotonic()
    pending_in = [0]
    hp0 = handover_progress(pid)
    head = ('%d/%d %s' % (hp0[0], hp0[1], hp0[2])) if hp0 else '交接中'
    print('「%s」正在交接（%s），下面是实时进度；不会打断后台对账，按 Ctrl+C 随时回说明屏，交接完自动打开 Agy 界面。'
          % (roster.title(person), head), flush=True)
    print('（如确需强行打断交接进入对话，可在终端运行：superclaude agy-open %s --force）' % pid, flush=True)
    if hp0:
        last_step = hp0[:2]
    try:
        with open(str(tlog), 'rb') as tf:
            tf.seek(0, os.SEEK_END)
            pos = tf.tell()
            start = max(0, pos - 256 * 1024)
            tf.seek(start)
            raw = tf.read(pos - start)
        lines = raw.decode('utf-8', errors='replace').splitlines(True)
        tail = (lines[-30:] if len(lines) > 30 or start == 0 else lines[1:][-30:])
        if tail:
            print(''.join(tail), end='', flush=True)
    except OSError:
        pass
    while True:
        time.sleep(LOCK_POLL_INTERVAL)
        now_m = time.monotonic()
        if now_m - last_kick >= 2.0:
            last_kick = now_m
            mail.maybe_start()
        try:
            with open(str(tlog), 'rb') as tf:
                tf.seek(0, os.SEEK_END)
                size = tf.tell()
                if size < pos:
                    pos = 0
                    decoder.reset()
                if size > pos:
                    tf.seek(pos)
                    chunk = tf.read(size - pos)
                    pos += len(chunk)
                    txt = decoder.decode(chunk)
                    if txt:
                        print(txt, end='', flush=True)
        except OSError:
            pass
        st = read_state(pid)
        if st.get('paused') or st.get('last_state') in ('quota', 'error'):
            why = str(st.get('last_error') or st.get('last_state') or '暂停')
            print('\n交接已停在异常状态（%s），先打开 Agy 界面供你查看……' % why, flush=True)
            return 'interrupted'
        hp = handover_progress(pid, st=st)
        if hp is None:
            h_at = _valid_ts(st.get('handover_at'))
            if h_at is not None and time.time() - h_at > HANDOVER_MAX_AGE:
                print('\n交接已超过时限，正在打开 Agy 界面……', flush=True)
                return 'expired'
            print('\n交接已完成，正在打开 Agy 界面……', flush=True)
            return 'done'
        if hp[:2] != last_step:
            last_step = hp[:2]
            print('\n[交接进度 %d/%d · %s]' % (hp[0], hp[1], hp[2]), flush=True)
        _drain_wait_keypress('⏳ 正在后台交接（%d/%d %s），跑完自动进入对话；按 Ctrl+C 可返回说明屏。' % (hp[0], hp[1], hp[2]),
                             pending_in)


def _agy_transcript_idle(sid: str, now_ts: float, min_idle: float) -> bool:
    """判断交互 agy 会话记录是否已安静至少 min_idle 秒且停在已完成回答（无进行中工具调用）；读前后复核 mtime 防竞态。"""
    if not roster.is_sid(sid):
        return False
    p = paths.agy_brain_dir() / sid / '.system_generated' / 'logs' / 'transcript.jsonl'
    try:
        with open(str(p), 'rb') as f:
            st1 = os.fstat(f.fileno())
            if now_ts - st1.st_mtime < min_idle:
                return False
            end = st1.st_size
            parsed = None
            for limit in (64 * 1024, 512 * 1024):
                start = max(0, end - limit)
                drop_first = False
                if start > 0:
                    f.seek(start - 1)
                    drop_first = f.read(1) != b'\n'
                    raw = f.read(end - start)
                else:
                    f.seek(0)
                    raw = f.read(end)
                lines = raw.decode('utf-8', errors='replace').splitlines()
                if drop_first:
                    lines = lines[1:]
                non_empty = [ln.strip() for ln in lines if ln.strip()]
                if not non_empty:
                    continue
                try:
                    rec = json.loads(non_empty[-1])
                except (ValueError, RecursionError):
                    continue
                parsed = rec if isinstance(rec, dict) else False
                break
        st2 = p.stat()
    except OSError:
        return False
    if st2.st_mtime_ns != st1.st_mtime_ns or st2.st_size != st1.st_size or (now_ts - st2.st_mtime) < min_idle:
        return False
    if not isinstance(parsed, dict):
        return False
    return (parsed.get('type') == 'PLANNER_RESPONSE'
            and parsed.get('status') == 'DONE'
            and not parsed.get('tool_calls'))


def _cmd_has_conv(tokens: list, sid: str) -> bool:
    eq = '--conversation=' + sid
    for i, tok in enumerate(tokens):
        if tok == eq or (tok == '--conversation' and i + 1 < len(tokens) and tokens[i + 1] == sid):
            return True
    return False


def try_release_idle_open(person: dict, st: dict, now: Optional[float] = None,
                          tabs_cache: Optional[dict] = None, proc_cache: Optional[list] = None) -> bool:
    """后台有新信待送且该人被闲置的非当前页任务栏交互 agy 占锁时，温和退出该交互 agy 退回说明屏释锁。"""
    if not isinstance(person, dict) or not isinstance(st, dict):
        return False
    pid = person.get('id')
    sid = person.get('sid')
    if not isinstance(pid, str) or not pid or person.get('role') == 'helper' or not roster.is_sid(sid):
        return False
    if st.get('holder') != 'open':
        return False
    open_pid = st.get('pid')
    if isinstance(open_pid, bool) or not isinstance(open_pid, int) or open_pid <= 1 or open_pid == os.getpid():
        return False
    sess = st.get('zellij_session')
    if not isinstance(sess, str) or not sess.strip():
        return False
    now_ts = time.time() if now is None else float(now)
    started_at = _valid_ts(st.get('started_at'))
    if started_at is None or (now_ts - started_at) < IDLE_OPEN_RELEASE_SECONDS:
        return False
    last_rel_at = _valid_ts(st.get('auto_release_at'))
    if st.get('auto_release_pid') == open_pid and last_rel_at is not None and 0 <= (now_ts - last_rel_at) < AUTO_RELEASE_COOLDOWN:
        return False
    # 先做廉价本地对话记录静置检查，再调外部 zellij / ps，避免无谓拖慢送信主锁
    if not _agy_transcript_idle(sid, now_ts, IDLE_OPEN_RELEASE_SECONDS):
        return False
    if tabs_cache is not None and sess in tabs_cache:
        tabs = tabs_cache[sess]
    else:
        tabs = ext.tabs_in_session(sess)
        if tabs_cache is not None:
            tabs_cache[sess] = tabs
    if not tabs:
        return False
    tab_names = {name for name, _, _ in tabs}
    active_names = {name for name, active, _ in tabs if active}
    if pid not in tab_names or not active_names or pid in active_names:
        return False
    if proc_cache is not None and proc_cache:
        procs = proc_cache[0]
    else:
        procs = ext.proc_table()
        if proc_cache is not None:
            proc_cache.append(procs)
    if not procs:
        return False
    open_row = next((row for row in procs if row[0] == open_pid), None)
    if open_row is None:
        return False
    open_tokens = open_row[2].split()
    if not any(open_tokens[i:i + 2] == ['agy-open', pid] for i in range(len(open_tokens) - 1)):
        return False
    agy_children = [c_pid for c_pid, c_ppid, c_cmd in procs
                    if c_ppid == open_pid and _cmd_has_conv(c_cmd.split(), sid)]
    if len(agy_children) != 1:
        return False
    agy_pid = agy_children[0]
    if any(ppid == agy_pid for _, ppid, _ in procs):
        return False
    marked = [False]

    def _mark(cur_st):
        if cur_st.get('holder') == 'open' and cur_st.get('pid') == open_pid:
            cur_st['auto_release_pid'] = open_pid
            cur_st['auto_release_at'] = now_ts
            marked[0] = True

    mutate_state(pid, _mark)
    if not marked[0]:
        return False
    if ext.terminate_pid(agy_pid):
        return True
    mutate_state(pid, lambda cur_st: cur_st.update(auto_release_pid=0, auto_release_at=0.0)
                 if cur_st.get('auto_release_pid') == open_pid else None)
    return False


def open_interactive(pid: str, force: bool = False, wait: bool = False) -> int:
    """superclaude agy-open <编号> [--force] [--wait]：对话位拿运行锁打开交互 agy 会话，退出后放锁并触发一次送达。
    --force 跳过「会话是不是在别处开着」及交接等待（查不准或强行插话的出口）；--wait 在后台正跑一轮或交接中时跟随日志等结束后自动进入。"""
    from . import handoff, mail
    try:
        doc = roster.load()
    except roster.LOAD_ERRORS as e:
        return _refuse_open(pid, str(e))
    person = roster.by_id(doc, pid)
    if person and person.get('role') != 'helper' and roster.target_engine(doc, person) == 'Agy' and person.get('engine') != 'Agy':
        st_a, why_a = align_person(pid)
        if st_a in ('skip', 'fail'):
            return _refuse_open(pid, '暂无法切到 Agy：%s' % why_a)
        try:
            doc = roster.load()
        except roster.LOAD_ERRORS as e:
            return _refuse_open(pid, str(e))
        person = roster.by_id(doc, pid)
    if not person:   # 编号不对：不给它建状态目录
        print('花名册里没有编号「%s」。' % pid)
        return OPEN_REFUSED
    if person.get('role') == 'helper':
        return _refuse_open(pid, '这是外包 Agent，请走任务栏外包入口或 superclaude assist。')
    if person.get('engine') != 'Agy':
        return _refuse_open(pid, '这个人现在不在 Agy 上。')
    st_pre = read_state(pid)
    hp_pre = handover_progress(pid, st=st_pre)
    waited_handover = False
    if (hp_pre is not None and not force
            and not st_pre.get('paused') and st_pre.get('last_state') not in ('quota', 'error')):
        if not wait:
            return _refuse_open(pid, '「%s」正在交接（%d/%d %s），请稍等完成后进入，或加 --force 强行进入。'
                                % (roster.title(person), hp_pre[0], hp_pre[1], hp_pre[2]))
        try:
            _wait_for_handover(pid, person)
            waited_handover = True
        except KeyboardInterrupt:
            return 0
        try:
            doc = roster.load()
        except roster.LOAD_ERRORS as e:
            return _refuse_open(pid, str(e))
        person = roster.by_id(doc, pid)
        if not person:
            print('花名册里没有编号「%s」。' % pid)
            return OPEN_REFUSED
        if person.get('engine') != 'Agy':
            return _refuse_open(pid, '这个人现在不在 Agy 上。')
    lp = _lock_path(pid)
    lp.parent.mkdir(parents=True, exist_ok=True)
    with open(str(lp), 'a') as run_lock:
        waited = waited_handover
        try:
            fcntl.flock(run_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            waited = True
            if not wait:
                return _refuse_open(pid, '「%s」正在跑后台轮转，等这一轮结束再按回车进入交互。' % roster.title(person))
            try:
                _wait_for_run_lock(pid, person, run_lock)
            except KeyboardInterrupt:
                return 0
            try:
                doc = roster.load()
            except roster.LOAD_ERRORS as e:
                return _refuse_open(pid, str(e))
            person = roster.by_id(doc, pid)
            if not person:
                print('花名册里没有编号「%s」。' % pid)
                return OPEN_REFUSED
            if person.get('engine') != 'Agy':
                return _refuse_open(pid, '这个人现在不在 Agy 上。')
        if person.get('sid') and not force:
            give_up = time.monotonic() + (ACTIVE_GRACE if waited else 0)
            told = False
            try:
                while True:
                    convs = ext.agy_active_conversations()
                    if (convs is not None and person['sid'].lower() not in convs) or time.monotonic() >= give_up:
                        break
                    if not told:
                        print('这一轮跑完了，等 Agy 把会话收尾，马上打开界面……', flush=True)
                        told = True
                    time.sleep(ACTIVE_RETRY_INTERVAL)   # 刚等完后台那一轮：多半是它自己还没收尾，不是在手机/网页上开着
            except KeyboardInterrupt:
                if not waited:
                    raise
                return 0                            # 和等锁时一样：Ctrl+C 安静退出，不写拒绝原因
            if convs is None or person['sid'].lower() in convs:
                return _refuse_open(pid, '这个会话正在别处打开着，先关掉那边再按回车。' if convs is not None else
                                    '查不准这个会话是不是在别处开着，先不打开；确定没在别处开着就运行 superclaude agy-open %s --force' % pid)
        st_open = read_state(pid)
        unsure = bool(st_open.get('paused') and st_open.get('last_error') == SWITCHBACK_UNSURE)
        # 切回不明照样能进去看，但不清暂停、退出时不自动再切回；这句交代退出后留在说明屏上（拉起 TUI 前打印会被盖掉）
        # 正常打开清掉上回没取走的话
        note = '切回 Claude 结果不明，先核对花名册，再按 T 或 superclaude 重连 %s。' % pid if unsure else ''
        if note and sys.stdout.isatty():   # 终端里直接敲 agy-open 的也看得到（对话位里会被 TUI 盖掉，靠 open_note）
            print(note)
        pane_sess = (os.environ.get('ZELLIJ_SESSION_NAME') or '') if os.environ.get('COMPANY_PANE_PID') == pid else ''
        update_state(pid, holder='open', pid=os.getpid(), started_at=time.time(), open_note=note, turn_kind='',
                     zellij_session=pane_sess, auto_release_pid=0, auto_release_at=0.0)
        inter_rc = None
        try:
            cwd = write_agents_md(doc, person).parent
            use_model = agy.resolve_model(person.get('model'), roster.planned_agy_model(doc, person))
            sid = person.get('sid')
            if not sid:
                pending_first = mail.pending_mails(pid)
                h_pair = (pending_first[0] if pending_first and pending_first[0][1].get('kind') in ('handover', 'handoff')
                          else None)
                got_sid = [None]
                got_text = [False]
                init_res = {}
                if h_pair:
                    print('正在跑交接第一轮（读岗位文件、写接手清单），跑完自动打开 Agy 界面（退出 Agy 后自动回到这里）', flush=True)
                    stamp = time.strftime('%m-%d %H:%M:%S', time.localtime())
                    _append_turn_log(pid, '\n=== [%s] 收信（来自 %s）===\n%s\n' % (
                        stamp, h_pair[1].get('from', ''), h_pair[1].get('text', '')))

                def _print_summary(raw_txt: str):
                    summary = ' '.join(raw_txt.split())
                    if summary:
                        print('  ' + (summary[:100] + ('…' if len(summary) > 100 else '')), flush=True)

                def grab(line: str):
                    s = line.strip()
                    if not s.startswith('{'):
                        return
                    try:
                        ev = json.loads(s)
                    except (ValueError, RecursionError):
                        return
                    if not isinstance(ev, dict):
                        return
                    cid = ev.get('conversation_id') or (ev.get('result') or {}).get('conversation_id')
                    if roster.is_sid(cid):
                        got_sid[0] = cid
                    kind = ev.get('event')
                    if kind == 'step_update':
                        su = ev.get('step_update') or {}
                        delta = su.get('text_delta')
                        if isinstance(delta, str) and delta:
                            got_text[0] = True
                            if h_pair:
                                _append_turn_log(pid, delta)
                                _print_summary(delta)
                        elif h_pair:
                            label = str(su.get('tool_name') or su.get('summary') or '').strip()
                            if label:
                                _print_summary(label)
                    elif kind == 'result' and isinstance(ev.get('result'), dict):
                        init_res.update(ev['result'])

                init_prompt = (str(h_pair[1].get('text') or '') if h_pair
                               else '开工报到：先读 AGENTS.md 和岗位文件，用一句话确认就绪。')
                try:
                    rc_init, to_init, _ = ext.agy_stream_turn(
                        init_prompt, cwd, use_model, TURN_TIMEOUT if h_pair else 120, on_line=grab)
                except KeyboardInterrupt:
                    if h_pair:
                        if got_sid[0]:
                            roster.update(lambda d: roster.set_agy_sid(d, pid, got_sid[0]))
                        return 0
                    raise
                if h_pair:
                    resp = init_res.get('response') if isinstance(init_res.get('response'), str) else ''
                    if resp.strip() and not got_text[0]:
                        _append_turn_log(pid, resp)
                        _print_summary(resp)
                    _append_turn_log(pid, '\n--- 结果 status=%s rc=%d ---\n' % (init_res.get('status'), rc_init))
                sid = got_sid[0]
                if not sid:
                    return _refuse_open(pid, '未能初始化 Agy 会话 ID。')
                roster.update(lambda d: roster.set_agy_sid(d, pid, sid))
                if (h_pair and rc_init == 0 and not to_init
                        and init_res.get('status') == 'SUCCESS' and not (init_res.get('denied_actions') or [])):
                    if mail.move_mail(h_pair[0], 'done'):
                        if read_state(pid).get('handover_stage') == 'wait_turn':
                            start_reconcile(pid)
                        elif h_pair[1].get('from') == '系统交接':
                            update_state(pid, handover_at=0.0)
                update_state(pid, started_at=time.time())
            try:
                inter_rc = ext.agy_interactive(cwd, use_model, sid)
            except KeyboardInterrupt:
                inter_rc = 0
            if inter_rc in (-signal.SIGINT, 130):
                inter_rc = 0
            st_after_inter = read_state(pid)
            rel_at = _valid_ts(st_after_inter.get('auto_release_at'))
            was_auto_rel = (
                st_after_inter.get('auto_release_pid') == os.getpid()
                and (inter_rc in (-signal.SIGTERM, 143)
                     or (inter_rc == 0 and rel_at is not None and 0 <= (time.time() - rel_at) <= 30.0))
            )
            if was_auto_rel:
                inter_rc = 0
                rel_note = (note + '\n' + AUTO_RELEASE_NOTE) if note else AUTO_RELEASE_NOTE
                update_state(pid, open_note=rel_note)
            if inter_rc != 0:
                prev_err = str(st_open.get('last_error') or '').strip()
                why_tail = '；此前状态：%s' % prev_err if prev_err else '，可能会话已不存在或 Agy 启动异常'
                fail_note = 'Agy 交互界面异常退出（退出码 %d%s）。' % (inter_rc, why_tail)
                if note:
                    fail_note = note + '\n' + fail_note
                print(fail_note)
                update_state(pid, open_note=fail_note)
            return inter_rc
        finally:
            after = read_state(pid)
            end_kw = {'last_turn_at': time.time(), 'last_turn_sid': locals().get('sid') or ''} if inter_rc is not None else {}
            if inter_rc == 0 and not unsure:
                had_quota = after.get('last_state') == 'quota' or after.get('quota_reset') is not None
                if had_quota and not _release_quota_mails(pid, old_reset=after.get('quota_reset')):
                    q_err = (after.get('last_error') or '额度用完') if after.get('last_state') == 'quota' else '额度用完'
                    update_state(pid, holder='', turn_kind='', zellij_session='', auto_release_pid=0, auto_release_at=0.0,
                                 failures=0, paused=False, last_state='quota', last_error=q_err, **end_kw)
                else:
                    update_state(pid, holder='', turn_kind='', zellij_session='', auto_release_pid=0, auto_release_at=0.0,
                                 failures=0, paused=False, last_state='ok', last_error='',
                                 quota_reset=None, quota_bucket='', **end_kw)
            else:
                update_state(pid, holder='', turn_kind='', zellij_session='', auto_release_pid=0, auto_release_at=0.0, **end_kw)
            if inter_rc == 0:
                try:   # 和 run_loop 轮末一样：对齐成功时 align_unlocked 自己清「本轮后换班」，换班真跑了才清
                    doc_a = roster.load()
                    p_a = roster.by_id(doc_a, pid)
                    if p_a and roster.target_engine(doc_a, p_a) != p_a.get('engine', 'Claude'):
                        if not unsure:
                            align_person(pid, from_run_loop=True)
                    elif after.get('handoff_after_turn') and p_a and handoff.run(pid, force=True, from_run_loop=True)[0] == 0:
                        update_state(pid, handoff_after_turn=False)
                except Exception:
                    pass
            fcntl.flock(run_lock, fcntl.LOCK_UN)
            mail.maybe_start()


def _fmt_handover_short(hp: tuple) -> str:
    step, total, _, sec = hp
    filled = max(0, min(total, int(step)))
    bar = '▰' * filled + '▱' * max(0, int(total) - filled)
    return '%s %d/%d %s' % (bar, step, total, ('%ds' % sec) if sec < 60 else ('%dm' % (sec // 60)))


def status_of(person: dict, report) -> tuple:
    """agy 岗位人员在任务栏上的 (cat, text)。"""
    pid = person['id']
    busy = is_busy(pid)
    raw_st = paths.cached_json(_state_path(pid))
    st = dict(raw_st) if isinstance(raw_st, dict) else {}
    now_ts = time.time()
    hp = handover_progress(pid, now=now_ts, st=st)
    if busy:
        tk = str(st.get('turn_kind') or '')
        if st.get('holder') == 'run' and tk and tk not in HANDOVER_TURN_KINDS:
            return 'busy', '在忙'
        return ('busy', _fmt_handover_short(hp)) if hp else ('busy', '在忙')
    if st.get('paused') and st.get('last_error') in (SWITCHBACK_UNSURE, DECIDE_DENIED):
        return 'hot', st['last_error']
    if st.get('paused') or int(st.get('failures') or 0) >= 2:
        return 'hot', '连续失败，等人看'
    if st.get('last_state') == 'quota':
        rst = st.get('quota_reset')
        try:
            rst_f = float(rst) if rst else 0.0
            if rst and now_ts <= rst_f and quota_hold(st, min(now_ts, rst_f - 1e-6), pid=pid, person=person):
                now_tm, rst_tm = time.localtime(now_ts), time.localtime(rst_f)
                same_day = (rst_tm.tm_year, rst_tm.tm_yday) == (now_tm.tm_year, now_tm.tm_yday)
                return 'quota', '额度用完 ' + time.strftime('%H:%M' if same_day else '%m-%d %H:%M', rst_tm)
        except (TypeError, ValueError, OverflowError, OSError):
            pass
    if hp:
        return 'busy', _fmt_handover_short(hp)
    if st.get('last_state') == 'uncertain' and st.get('last_error'):   # 固定话术，整句给（窄了 render 自己截）
        return 'hot', str(st['last_error'])
    if st.get('last_state') == 'error' and str(st.get('last_error') or '').startswith(SKIPPED_BACK):
        # 顶层已是 Claude 时按 T 没用，指向重连；状态列 25 列：编号是英文，超 8 位省掉「Claude」；原因整句在点开它那一屏
        return 'hot', ('没切回Claude·重连%s' if len(pid) <= 8 else '没切回·重连%s') % pid
    if st.get('last_state') in ('denied', 'error', 'throttled') and st.get('last_error'):
        return 'hot', str(st['last_error'])[:14]
    if now_ts < float(st.get('throttled_until') or 0):   # 互发冷却期内，中间成功跑一轮也照样挂着
        return 'hot', '互发过密，等人看'
    from . import status
    return status.report_status(person, report, now_ts) or (('idle', '空闲') if person.get('sid') else ('none', '没有会话'))
