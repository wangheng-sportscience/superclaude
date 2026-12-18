"""agy 岗位会话运行时：AGENTS.md 与记忆继承、上一任对话摘录、引擎对齐、agy-run 轮转与 agy-open 对话位。"""; import array, codecs, copy, errno, fcntl, gzip, json, math, os, re, select, signal, sys, tempfile, termios, time, uuid, zlib
from contextlib import contextmanager; from pathlib import Path; from typing import Optional; from . import agy, card, ext, paths, posts, roster
AGENTS_MAX_BYTES, RULE_MAX_BYTES, TURN_TIMEOUT = 23500, 23000, 6 * 3600; RECONCILE_HOLD_SECONDS, RECONCILE_GROK_RETRIES, RECONCILE_GROK_TIMEOUT, RECONCILE_DS_TIMEOUT_MIN = 300, 2, 600, 20
RECONCILE_TIMEOUT = RECONCILE_GROK_RETRIES * RECONCILE_GROK_TIMEOUT + RECONCILE_DS_TIMEOUT_MIN * 60 + 300; RECONCILE_MIN_BYTES, HANDOVER_MAX_AGE = 20, 2 * 3600
HANDOVER_TURN_KINDS = ('handover', 'denied_followup', 'crash_notice'); _HID_RE = re.compile(r'^[A-Za-z0-9_-]{1,64}$')
RAN_ACTIVE_GRACE, IDLE_OPEN_RELEASE_SECONDS, IDLE_OPEN_HIBERNATE_SECONDS, AUTO_RELEASE_COOLDOWN = 30.0, 120, 900, 15.0
AUTO_RELEASE_NOTE = '后台有新信，闲置窗口已自动退回说明屏交由后台处理（按回车可随时重新进入）。'; AUTO_HIBERNATE_NOTE = '窗口闲置超 15 分钟已自动退回说明屏省资源（按回车可随时重新进入）。'
TURN_LOG_MAX_BYTES, TURN_LOG_TAIL_BYTES = 20 * 1024 * 1024, 256 * 1024; AUTO_COMPACT_TOKENS, AUTO_COMPACT_COOLDOWN = 280000, 600; SWITCHBACK_UNSURE, DECIDE_DENIED = '切回 Claude 起会话结果不明，等人看', '拍板回话被拦，等人看'
SKIPPED_BACK, GRACE_BUSY_SKIP = '没切回 Claude：', 'Agy 上一轮刚跑完还在收尾，稍后再试'; OPEN_REFUSED, QUOTA_FALLBACK_HOLD = 75, 1800
LOCK_POLL_INTERVAL, ACTIVE_GRACE, ACTIVE_RETRY_INTERVAL = 0.5, 20.0, 1.0; _HANDOVER_STEPS = {'wait_turn': (1, '读旧对话写清单'), 'reconciling': (2, '交接对账')}; _handover_mail_cache = {}
_QUOTA_ERR_RE = re.compile( r'\bresource_exhausted\b|\bquota\s+(?:limit\s+)?(?:exceeded|exhausted|reached)\b'
    r'|\b(?:exceeded|exhausted|reached)\b[^\n]{0,60}\bquota\b|\b(?:usage|spending)\s+limit\s+(?:exceeded|exhausted|reached)\b' r'|\bout\s+of\s+(?:quota|(?:[\w-]+\s+){0,2}credits)\b|\bhit\s+your\b[^\n]{0,40}\blimit\b', re.I)
_POISONED_SID_RE = re.compile( r'\bconversation\b[^\n]*\bnot found\b|failed to rebuild agent:|corrupted thought signature', re.I)
_PHASE_MAP = ( (('run_command', 'command', 'bash', 'shell', 'exec', 'manage_task', 'managing_tasks', 'terminal'), '跑命令'), (('edit_file', 'write_file', 'create_file', 'patch', 'replace'), '改文件'),
    (('read_file', 'view_file', 'find_file', 'search_directory', 'list_directory', 'list_dir', 'grep', 'glob', 'find'), '读代码'), (('search_web', 'searching_web', 'browser', 'fetch', 'http', 'list_resources'), '查资料'),
    (('invoke_subagent', 'subagent', 'run_workflow', 'define_subagent', 'swarm', 'checking_inbox'), '派子代理'), (('generate_image', 'image'), '出图'), (('compaction', 'compact'), '压缩历史'), )
def _lock_path(pid: str) -> Path: return paths.agy_state_dir(pid) / 'run.lock'
def _state_path(pid: str) -> Path: return paths.agy_state_dir(pid) / 'state.json'
def prev_full_file(pid: str) -> Path: return paths.agy_state_dir(pid) / 'prev-full.md'
def checklist_file(pid: str) -> Path: return paths.agy_state_dir(pid) / '接手清单.md'
def reconcile_done_file(pid: str) -> Path: return paths.agy_state_dir(pid) / 'reconcile-done.json'
def reconcile_out_file(pid: str) -> Path: return paths.agy_state_dir(pid) / '交接对账.md'
def reconcile_raw_out_file(pid: str, handover_id: str) -> Path: return paths.agy_state_dir(pid) / ('交接对账-%s.out.md' % handover_id)
def reconcile_task_file(pid: str, handover_id: Optional[str] = None) -> Path: return paths.agy_state_dir(pid) / (('交接对账任务单-%s.md' % handover_id) if handover_id else '交接对账任务单.md')
_file_lock = paths.file_lock
def _state_lock(pid: str): return _file_lock(paths.agy_state_dir(pid) / 'state.lock')
def _try_flock_once(fh) -> bool:
    for _ in range(8):
        try: fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB); return True
        except OSError as e:
            if e.errno == errno.EINTR: continue
            return False
    return False
def _try_flock_ex(fh) -> bool:
    for attempt in range(4):
        try: fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB); return True
        except OSError as e:
            if e.errno == errno.EINTR: continue
            if attempt < 3 and e.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK): select.select([], [], [], 0.001); continue
            return False
    return False
def read_state(pid: str) -> dict: doc = paths.read_json(_state_path(pid)); return doc if isinstance(doc, dict) else {}
def cached_state(pid: str) -> dict: doc = paths.cached_json(_state_path(pid)); return dict(doc) if isinstance(doc, dict) else {}
def write_state(pid: str, data: dict) -> None: roster._atomic_write(_state_path(pid), json.dumps(data, ensure_ascii=False, indent=2) + '\n')
def mutate_state(person_id: str, fn) -> dict:
    with _state_lock(person_id): st = read_state(person_id); fn(st); write_state(person_id, st); return st
def update_state(person_id: str, **kw) -> dict: return mutate_state(person_id, lambda st: st.update(kw))
def _inc_fail(pid: str, lstate: str, lerr: str, **extra) -> dict:
    def _mut(s): f = int(s.get('failures') or 0) + 1; s.update(failures=f, paused=(f >= 2), last_state=lstate, last_error=lerr, live_phase='', **extra)
    return mutate_state(pid, _mut)
def _parse_ev(line: str) -> Optional[dict]:
    s = line.strip()
    if not s.startswith('{'): return None
    try: ev = json.loads(s); return ev if isinstance(ev, dict) else None
    except (ValueError, RecursionError): return None
def is_busy(pid: str) -> bool:
    lp = _lock_path(pid)
    if not lp.exists(): return False
    try:
        with open(str(lp), 'r') as f: fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB); fcntl.flock(f, fcntl.LOCK_UN); return False
    except OSError as e: return e.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK)
def set_note(pid: str, text: str, now: Optional[float] = None) -> tuple:
    try: doc = roster.load()
    except roster.LOAD_ERRORS as e: return 1, str(e)
    p = roster.by_id(doc, pid) if pid else None
    if not p and not pid: me = roster.caller_sid(); p = roster.by_sid(doc, me) if me else None
    if not p or p.get('role') == 'helper': return 1, '找不到对应岗位（用法：superclaude note [<编号>] "<简短进度>"）'
    clean = ' '.join(str(text or '').split())[:18]; ts = time.time() if now is None else float(now); update_state(p['id'], note=clean, note_at=(ts if clean else 0.0))
    return 0, ('已更新「%s」进度：%s' % (roster.title(p), clean) if clean else '已清空「%s」进度备注' % roster.title(p))
_STEP_META_KEYS = frozenset(('conversation_id', 'step_index', 'state', 'step_type', 'source', 'target', 'text_delta', 'thinking_delta', 'thinking', 'text', 'duration_seconds', 'usage', 'error_message'))
def _infer_phase(su: dict) -> str:
    if not isinstance(su, dict): return ''
    tcs = su.get('tool_calls'); tc_name = tcs[0].get('name') if (isinstance(tcs, list) and tcs and isinstance(tcs[0], dict)) else None
    cands = [tc_name, su.get('tool_name'), *[k for k in su if k not in _STEP_META_KEYS and su.get(k)], su.get('step_type')]
    for raw in cands:
        tname = str(raw or '').strip().lower()
        if not tname or tname in ('user_input', 'agent_response', 'system_message', 'finish'): continue
        for keys, label in _PHASE_MAP:
            if any(k in tname for k in keys): return label
        return '调工具'
    return ''
def _release_quota_mails(pid: str, now: Optional[float] = None, old_reset: Optional[float] = None) -> bool:
    from . import mail
    if not paths.mail_dir(pid).is_dir(): return True
    now_ts, ok = (time.time() if now is None else float(now)), True
    try:
        with mail.mail_lock(pid):
            for f, doc in mail._pending_unlocked(pid):
                if doc.get('quota_due') is not None or (old_reset and doc.get('due') == old_reset):
                    doc.pop('quota_due', None)
                    if float(doc.get('due') or 0) > now_ts: doc['due'] = now_ts
                    try: mail._atomic_json(f, doc)
                    except OSError: ok = False
    except OSError: return False
    return ok
def clear_pause(pid: str) -> None:
    old_st = read_state(pid); old_rst = old_st.get('quota_reset')
    if (old_st.get('last_state') == 'quota' or old_rst is not None) and not _release_quota_mails(pid, old_reset=old_rst):
        q_err = (old_st.get('last_error') or '额度用完') if old_st.get('last_state') == 'quota' else '额度用完'; update_state(pid, failures=0, paused=False, pause_alerted=False, last_state='quota', last_error=q_err); return
    update_state(pid, failures=0, paused=False, pause_alerted=False, last_state='ok', last_error='', quota_reset=None, quota_bucket='')
def notify_pause(person: Optional[dict], reason: str, now_ts: float) -> None:
    if not isinstance(person, dict) or not person.get('id'): return
    pid, role = person['id'], person.get('role')
    try: doc = roster.load()
    except (OSError,) + roster.LOAD_ERRORS: return
    sup = (next((x for x in doc.get('people', ()) if x.get('role') == 'leader' and x.get('dept') == person.get('dept')), None)
           if role == 'staff' else (next((x for x in doc.get('people', ()) if x.get('role') == 'console'), None) if role == 'leader' else None))
    if not sup or sup.get('engine') != 'Agy': return
    sent_flag = [False]
    def _claim(st):
        if st.get('paused') and not st.get('pause_alerted'): st['pause_alerted'] = True; sent_flag[0] = True
    try: mutate_state(pid, _claim)
    except OSError: return
    if not sent_flag[0]: return
    from . import mail; rep = posts.latest_report(pid, with_body=False); rep_txt = ('%s（%s）' % (rep['path'], rep.get('state') or '无状态')) if rep else '无'
    msg = ('【系统故障上报】「%s」（%s）连续失败已暂停（原因：%s；最新汇报：%s）。' '请核对日志 %s 与 failed/ 信箱，排除原因后运行 `superclaude 重连 %s` 恢复。' % (roster.title(person), pid, reason, rep_txt, paths.agy_state_dir(pid) / 'turns.log', pid))
    try: mail.enqueue(sup['id'], msg, sender='系统监控', now=now_ts)
    except OSError: paths.silent(lambda: update_state(pid, pause_alerted=False))
def _refuse_open(pid: str, why: str) -> int: print(why); update_state(pid, open_note=why); return OPEN_REFUSED
def take_open_note(pid: str) -> str:
    if not read_state(pid).get('open_note'): return ''
    got = []
    try: mutate_state(pid, lambda st: got.append(st.pop('open_note', '')))
    except OSError: return ''
    return got[0]
def mark_handoff_after_turn(pid: str) -> None: update_state(pid, handoff_after_turn=True)
def _utf8_cut(text: str, max_bytes: int) -> str:
    raw = text.encode('utf-8')
    if len(raw) <= max_bytes: return text
    cut = raw[:max_bytes].decode('utf-8', errors='ignore'); nl = cut.rfind('\n'); return cut[:nl + 1] if nl > max_bytes // 4 else cut
def _split_utf8_chunks(text: str, max_body_bytes: int) -> list:
    chunks, cur, cur_bytes = [], [], 0
    for line in text.splitlines(True):
        lb = len(line.encode('utf-8'))
        if lb > max_body_bytes:
            if cur: chunks.append(''.join(cur)); cur, cur_bytes = [], 0
            rem = line
            while rem:
                part = rem.encode('utf-8')[:max_body_bytes].decode('utf-8', errors='ignore')
                if not part: break
                chunks.append(part); rem = rem[len(part):]
            continue
        if cur and cur_bytes + lb > max_body_bytes: chunks.append(''.join(cur)); cur, cur_bytes = [], 0
        cur.append(line); cur_bytes += lb
    if cur: chunks.append(''.join(cur))
    return chunks or ['']
def write_agents_md(doc: dict, person: dict) -> Path:
    home = paths.agy_home(person['id']); home.mkdir(parents=True, exist_ok=True); mem_dir, mem_file = paths.memory_dir(), paths.memory_dir() / 'MEMORY.md'
    mem_text = paths.try_or(lambda: mem_file.read_text(encoding='utf-8', errors='replace').strip(), '', OSError); base = card.agy_card(doc, person).strip()
    mem_header = '\n\n## 共享记忆目录\n记忆目录路径：%s（与 Claude 共用同一份记忆文件，可直接读写其中的专题记忆）\n' % mem_dir; rules_dir = home / '.agents' / 'rules'
    if rules_dir.is_dir():
        for old_f in rules_dir.glob('memory*.md'): paths.silent(lambda f=old_f: f.unlink(missing_ok=True))
    combined = base + mem_header + ('\n### MEMORY.md\n' + mem_text + '\n' if mem_text else '')
    if len(combined.encode('utf-8')) <= AGENTS_MAX_BYTES: content = combined
    else:
        rules_dir.mkdir(parents=True, exist_ok=True); parts = _split_utf8_chunks(mem_text + '\n', RULE_MAX_BYTES - 160)
        for idx, body in enumerate(parts, 1): (rules_dir / ('memory-%d.md' % idx)).write_text( '---\ntrigger: always_on\n---\n# 共享核心记忆（MEMORY.md 第 %d/%d 段）\n\n%s' % (idx, len(parts), body), encoding='utf-8')
        ptr = ('（MEMORY.md 超过 24KB，已按字节在行边界拆入同目录 `.agents/rules/memory-1.md` 等共 %d 份规则文件自动加载，原文件在 %s）\n\n' % (len(parts), mem_file)); content = _utf8_cut(ptr + base + mem_header, AGENTS_MAX_BYTES)
    out = home / 'AGENTS.md'; out.write_text(content, encoding='utf-8'); return out
def _extract_claude_dialogue(sid: str, limit: int = 30) -> list:
    from . import status; path = status._transcript(sid)
    if not path: return []
    turns = []
    for raw in reversed(list(status.reverse_lines(path, limit=4 * 1024 * 1024))):
        try: rec = json.loads(raw)
        except (ValueError, RecursionError): continue
        if not isinstance(rec, dict) or rec.get('type') not in ('user', 'assistant') or rec.get('isMeta'): continue
        c = (rec.get('message') or {}).get('content'); texts = [c.strip()] if isinstance(c, str) and c.strip() else [ str(b['text']).strip() for b in (c if isinstance(c, list) else ())
            if isinstance(b, dict) and b.get('type') == 'text' and str(b.get('text') or '').strip()]
        if texts: body = '\n'.join(texts); turns.append('### %s\n%s' % ('用户/派活' if rec['type'] == 'user' else '上一任回答', body[:800] + ('…' if len(body) > 800 else '')))
    return turns[-limit:]
def _tail_file_lines(path: Path, max_bytes: int) -> tuple:
    if max_bytes <= 0: return [], 0
    try:
        with open(str(path), 'rb') as f: end = f.seek(0, os.SEEK_END); start = max(0, end - max_bytes); f.seek(start - 1 if start > 0 else 0); drop = (f.read(1) != b'\n') if start > 0 else False; raw = f.read(end - start)
    except OSError: return [], 0
    lines = raw.decode('utf-8', errors='replace').splitlines(); return (lines[1:] if drop else lines), end - start
def read_turn_log_tail(pid: str, max_lines: int, max_bytes: int = TURN_LOG_TAIL_BYTES) -> list:
    if max_lines <= 0 or max_bytes <= 0: return []
    sdir = paths.agy_state_dir(pid); lines, used = _tail_file_lines(sdir / 'turns.log', max_bytes)
    if len(lines) < max_lines and used < max_bytes and (sdir / 'turns.log.1').exists(): lines = _tail_file_lines(sdir / 'turns.log.1', max_bytes - used)[0] + lines
    return lines[-max_lines:]
_agy_act_cache = {}
def _clean_ui_line(s: str) -> str: s = re.sub(r'\[([^\]]+)\]\(file://[^)]+\)', r'\1', str(s or '')); return re.sub(r'file:///[^\s)]+/([^/\s)]+)', r'\1', s).replace('**', '').replace('`', '').strip()
def clean_log_lines(lines: list) -> list:
    out, in_rules = [], False
    for raw in lines:
        s = raw.strip()
        if s.startswith('=== [') and '收信' in s: in_rules = False; continue
        if s.startswith('——公司的规矩——'): in_rules = True; continue
        if in_rules:
            if s.startswith('超过十分钟的活不要派给子代理'): in_rules = False
            continue
        if not s or (s.startswith('--- ') and s.endswith(' ---')) or s.startswith('### ') or all(c in '-─=' for c in s): continue
        c = _clean_ui_line(re.sub(r'^#{1,6}\s+', '', s))
        if c: out.append(c)
    return out
def _fmt_agy_tc(tc: dict, hm: str) -> str:
    tname = str(tc.get('name') or '').strip(); args = tc.get('args') if isinstance(tc.get('args'), dict) else {}; lbl = _infer_phase({'tool_name': tname}) or '调工具'
    desc = str(args.get('toolSummary') or args.get('Role') or args.get('Path') or args.get('query') or args.get('CommandLine') or '').strip().strip('"\'')
    if '/' in desc and ' ' not in desc: desc = os.path.basename(desc.rstrip('/'))
    return '%s  ▸ [%s] %s' % (hm or '··:··', lbl, ' '.join(desc.split())[:62] or tname)
def agy_activity(pid: str, sid: Optional[str], busy: bool = True) -> dict:
    from . import status; sender, task, steps = '', '', []; doing = (paths.mail_dir(pid) / 'doing') if busy else None
    if doing and doing.is_dir():
        for mf in sorted(doing.glob('*.json'))[:1]:
            mdoc = paths.cached_json(mf)
            if isinstance(mdoc, dict):
                sender = str(mdoc.get('from') or ''); raw_t = str(mdoc.get('text') or '').split('——公司的规矩——', 1)[0]; raw_t = re.sub(r'^【来自[^】]+】\s*', '', raw_t).strip(); task = ' '.join(_clean_ui_line(raw_t).split())[:92]
    tp = paths.agy_transcript_file(sid) if roster.is_sid(sid) else None; now_m = time.monotonic()
    hit = _agy_act_cache.get(('act', str(tp))) if tp else None
    if hit and now_m - hit[3] < 0.4: t_task, steps = hit[1], list(hit[2]); tkey = None
    else: st_tp = status._stat_key(tp) if tp else None; tkey = (str(tp), st_tp) if st_tp else None
    if tp and tkey:
        if hit and hit[0] == tkey: _agy_act_cache[('act', str(tp))] = (tkey, hit[1], hit[2], now_m); t_task, steps = hit[1], list(hit[2])
        else:
            raw_lines, _ = _tail_file_lines(tp, 65536); t_task, t_steps = '', []
            for ln in raw_lines:
                try: rec = json.loads(ln)
                except (ValueError, RecursionError): continue
                if not isinstance(rec, dict): continue
                hm = time.strftime('%H:%M', time.localtime(status._parse_ts(rec.get('created_at')))) if rec.get('created_at') else ''
                if rec.get('type') == 'USER_INPUT':
                    u = re.sub(r'<ADDITIONAL_METADATA>[\s\S]*$', '', str(rec.get('content') or '')).replace('<USER_REQUEST>', '').replace('</USER_REQUEST>', ''); u = re.sub(r'^【来自[^】]+】\s*', '', u.split('——公司的规矩——', 1)[0]).strip()
                    if u: t_task = ' '.join(_clean_ui_line(u).split())[:92]
                elif rec.get('type') == 'PLANNER_RESPONSE':
                    for tc in (rec.get('tool_calls') or ()):
                        if isinstance(tc, dict) and tc.get('name'):
                            s_tc = _fmt_agy_tc(tc, hm)
                            if not t_steps or t_steps[-1] != s_tc: t_steps.append(s_tc)
                    c_txt = ' '.join(_clean_ui_line(rec.get('content') or '').split()) if not rec.get('tool_calls') else ''
                    if c_txt: t_steps.append('%s  ✓ %s' % (hm or '··:··', c_txt[:64] + ('…' if len(c_txt) > 64 else '')))
            steps = t_steps[-5:]; _agy_act_cache[('act', str(tp))] = (tkey, t_task, steps, now_m)
        if not task: task = t_task
    elif hit and not task: task = hit[1]
    if not steps:
        tl_p = paths.agy_state_dir(pid) / 'turns.log'; tl_k = ('tl', str(tl_p), status._stat_key(tl_p)); tl_hit = _agy_act_cache.get(tl_k[:2])
        if tl_hit and tl_hit[0] == tl_k: steps = list(tl_hit[1])
        else: steps = ['• ' + (x[:68] + '…' if len(x) > 68 else x) for x in clean_log_lines(read_turn_log_tail(pid, 20, max_bytes=16384))[-4:]]; _agy_act_cache[tl_k[:2]] = (tl_k, steps)
    return {'sender': sender, 'task': task, 'steps': steps[-4:]}
def agy_context_tokens(sid: Optional[str]) -> int:
    from . import status; tp = paths.agy_transcript_file(sid) if roster.is_sid(sid) else None; st_tp = status._stat_key(tp) if tp else None; tkey = (str(tp), st_tp) if st_tp else None
    if not (tp and tkey): return 0
    ck = ('tok', str(tp)); hit = _agy_act_cache.get(ck)
    if hit and hit[0] == tkey: return hit[1]
    raw_lines, _ = _tail_file_lines(tp, 65536); tok = 0
    for ln in reversed(raw_lines):
        if '"PLANNER_RESPONSE"' not in ln: continue
        try:
            rec = json.loads(ln)
            if isinstance(rec, dict) and rec.get('type') == 'PLANNER_RESPONSE':
                t = int(rec.get('input_tokens') or 0) + int(rec.get('cache_read_tokens') or 0)
                if t > 0: tok = t; break
        except (ValueError, TypeError, AttributeError, RecursionError): continue
    _agy_act_cache[ck] = (tkey, tok); return tok
def write_prev_tail(pid: str, old_sid: Optional[str], old_engine: str = 'Claude', limit: int = 30) -> Optional[Path]:
    lines = (_extract_claude_dialogue(old_sid, limit=limit) if (old_engine == 'Claude' and old_sid) else read_turn_log_tail(pid, limit * 4) if old_engine == 'Agy' else [])
    if not lines: return None
    out = paths.agy_state_dir(pid) / 'prev-tail.md'; out.parent.mkdir(parents=True, exist_ok=True); out.write_text('# 上一任会话最近对话摘录（跳过大段工具原始输出）\n\n' + '\n\n'.join(lines) + '\n', encoding='utf-8'); return out
def _find_claude_transcript(sid: Optional[str]) -> Optional[Path]:
    pdir = paths.projects_dir() if sid else None
    if not pdir or not pdir.is_dir(): return None
    return (next(pdir.glob('*/%s.jsonl' % sid), None) or next(pdir.glob('*/%s.jsonl.gz' % sid), None) or next(pdir.glob('*/*/%s.jsonl.gz' % sid), None))
def _transcript_continued_in(sid: str) -> Optional[str]:
    from . import moved; path = _find_claude_transcript(sid)
    if path is None: return None
    if not path.name.endswith('.gz'): return moved._read(path, sid)
    cont = None
    try:
        with gzip.open(str(path), 'rt', encoding='utf-8', errors='replace') as gf:
            for raw in gf:
                try: rec = json.loads(raw)
                except (ValueError, RecursionError): continue
                if isinstance(rec, dict) and rec.get('sessionId') == sid:
                    if rec.get('type') in ('user', 'assistant'): cont = None
                    elif rec.get('type') == 'continued-in' and roster.is_sid(rec.get('continuedInSessionId')): cont = rec['continuedInSessionId']
    except (OSError, EOFError, gzip.BadGzipFile, zlib.error): return None
    return cont
def _claude_transcript_chain(pid: str, old_sid: Optional[str]) -> list:
    if not old_sid: return []
    sids = [old_sid]
    try:
        old_list = [s for s in ((roster.by_id(roster.load(), pid) or {}).get('old_sids') or ()) if isinstance(s, str) and s]
        if old_list:
            next_of = {s: _transcript_continued_in(s) for s in old_list}; cur, seen = old_sid, {old_sid}
            while True:
                prev = next((s for s in reversed(old_list) if next_of.get(s) == cur and s not in seen), None)
                if not prev: break
                seen.add(prev); sids.append(prev); cur = prev
            sids.reverse()
    except Exception: sids = [old_sid]
    out_paths = []
    for s in sids:
        fp = _find_claude_transcript(s)
        if fp is not None and fp not in out_paths: out_paths.append(fp)
    return out_paths
def _format_tool_use_line(block: dict) -> str:
    name, inp, detail = (str(block.get('name') or 'tool').strip() or 'tool'), block.get('input'), ''
    if isinstance(inp, dict):
        for k in ('file_path', 'notebook_path', 'command', 'cmd', 'path', 'url', 'pattern', 'query', 'description', 'prompt'):
            v = inp.get(k)
            if isinstance(v, str) and v.strip(): detail = ('%s (%s)' % (v.strip(), inp['pattern'].strip()) if k == 'path' and isinstance(inp.get('pattern'), str) and inp['pattern'].strip() else v.strip()); break
        if not detail and inp: detail = json.dumps(inp, ensure_ascii=False)
    elif isinstance(inp, str): detail = inp.strip()
    return ('[工具调用] %s %s' % (name, ' '.join(detail.splitlines())[:120])).rstrip()
def write_prev_full(pid: str, old_sid: Optional[str]) -> Optional[Path]:
    out, chain_paths = prev_full_file(pid), _claude_transcript_chain(pid, old_sid)
    if not chain_paths: out.unlink(missing_ok=True); return None
    out.parent.mkdir(parents=True, exist_ok=True); header = '# 上一任会话完整对话记录（含压缩前全文与工具调用摘要，不含工具原始输出）\n'; fd, tmp = tempfile.mkstemp(dir=str(out.parent), prefix='prev-full.'); turn_count = 0
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as wf:
            for path in chain_paths:
                op = gzip.open if path.name.endswith('.gz') else open
                with op(str(path), 'rt', encoding='utf-8', errors='replace') as f:
                    for raw in f:
                        try: rec = json.loads(raw)
                        except (ValueError, RecursionError): continue
                        if not isinstance(rec, dict) or rec.get('type') not in ('user', 'assistant') or rec.get('isApiErrorMessage'): continue
                        msg = rec.get('message')
                        if not isinstance(msg, dict) or msg.get('model') == '<synthetic>': continue
                        is_compact = bool(rec.get('isCompactSummary'))
                        if rec.get('isMeta') and not is_compact: continue
                        c, items = msg.get('content'), []
                        if isinstance(c, str) and c.strip(): items.append(c.strip())
                        elif isinstance(c, list):
                            for b in c:
                                if isinstance(b, dict):
                                    if b.get('type') == 'text' and str(b.get('text') or '').strip(): items.append(str(b.get('text') or '').strip())
                                    elif b.get('type') == 'tool_use': items.append(_format_tool_use_line(b))
                        if not items: continue
                        if turn_count == 0: wf.write(header)
                        turn_count += 1; who = '历史压缩摘要' if is_compact else ('用户/派活' if rec['type'] == 'user' else '上一任回答'); ts = str(rec.get('timestamp') or '').strip()
                        wf.write('\n### #%d %s%s\n' % (turn_count, who, ('（%s）' % ts) if ts else ''))
                        for idx, item in enumerate(items):
                            if idx > 0: wf.write('\n')
                            wf.write(item)
                        wf.write('\n')
        if turn_count == 0:
            if os.path.exists(tmp): os.unlink(tmp)
            out.unlink(missing_ok=True); return None
        os.replace(tmp, str(out)); return out
    except (OSError, EOFError, gzip.BadGzipFile, zlib.error):
        if os.path.exists(tmp): paths.silent(lambda: os.unlink(tmp))
        out.unlink(missing_ok=True); return None
    except BaseException:
        if os.path.exists(tmp): paths.silent(lambda: os.unlink(tmp))
        raise
def _has_nonempty_file(path: Path) -> bool: return paths.try_or(lambda: path.is_file() and bool(path.read_text(encoding='utf-8', errors='replace').strip()), False, OSError)
def launch_reconcile_worker(pid: str, handover_id: str): return ext.start_detached([sys.executable, str(paths.repo() / 'bin' / 'superclaude'), 'agy-reconcile', pid, handover_id])
def _reconcile_hold() -> float:
    raw = os.environ.get('COMPANY_RECONCILE_HOLD')
    if raw is None or not str(raw).strip(): return float(RECONCILE_HOLD_SECONDS)
    try: v = float(raw); return v if math.isfinite(v) and v >= 0 else float(RECONCILE_HOLD_SECONDS)
    except ValueError: return float(RECONCILE_HOLD_SECONDS)
def new_handover_id() -> str: return uuid.uuid4().hex[:12]
def _valid_handover_id(hid) -> bool: return isinstance(hid, str) and bool(_HID_RE.fullmatch(hid))
def _valid_ts(val) -> Optional[float]:
    if isinstance(val, bool) or not isinstance(val, (int, float)): return None
    f = float(val); return f if math.isfinite(f) and f > 0 else None
def is_reconcile_holding(st: dict, now: float) -> bool:
    if not isinstance(st, dict) or st.get('handover_stage') != 'reconciling': return False
    started, hold = _valid_ts(st.get('reconcile_started_at')), _reconcile_hold(); return started is not None and hold > 0 and 0 <= now - started < hold
def reconcile_main(pid: str, handover_id: str) -> int:
    from . import assist
    if not _valid_handover_id(handover_id): return 2
    prev_sigs = {}
    for sig in (signal.SIGTERM, signal.SIGHUP):
        try: prev_sigs[sig] = signal.getsignal(sig); signal.signal(sig, lambda n, _: sys.exit(128 + n))
        except (ValueError, OSError): pass
    try:
        state_dir, task_f, out_f = paths.agy_state_dir(pid), reconcile_task_file(pid, handover_id), reconcile_raw_out_file(pid, handover_id); rc, msg, reviewer, grok_err = 1, '', 'grok', ''
        for attempt in range(1, RECONCILE_GROK_RETRIES + 1):
            out_f.unlink(missing_ok=True); g_rc, g_to, g_err = ext.run_reconcile_grok(task_f, state_dir, out_f, RECONCILE_GROK_TIMEOUT); body = ''
            if g_rc == 0 and not g_to and out_f.is_file(): body = paths.try_or(lambda: out_f.read_text(encoding='utf-8', errors='replace').strip(), '', OSError)
            if g_rc == 0 and not g_to and len(body.encode('utf-8')) >= RECONCILE_MIN_BYTES and not body.startswith('【没成】'): rc, msg, reviewer, grok_err = 0, 'grok ok (attempt %d)' % attempt, 'grok', ''; break
            grok_err = ('Grok 第 %d 次对账超时' % attempt if g_to else 'Grok 第 %d 次退出码 %d%s' % (attempt, g_rc, ('：' + g_err[:120]) if g_err else '') if g_rc != 0
                        else 'Grok 第 %d 次报没成' % attempt if body.startswith('【没成】') else 'Grok 第 %d 次输出为空或过短' % attempt)
        if rc != 0: out_f.unlink(missing_ok=True); reviewer = 'deepseek'; rc, msg = assist.run('deepseek', pid, str(task_f), directory=str(state_dir), out=str(out_f), timeout=RECONCILE_DS_TIMEOUT_MIN)
        marker = {'rc': int(rc), 'out': str(out_f), 'handover_id': handover_id, 'msg': str(msg or ''), 'reviewer': reviewer, 'grok_err': grok_err if reviewer == 'deepseek' else ''}
        with _state_lock(pid):
            if read_state(pid).get('handover_id') == handover_id: roster._atomic_write(reconcile_done_file(pid), json.dumps(marker, ensure_ascii=False) + '\n')
            else: out_f.unlink(missing_ok=True); task_f.unlink(missing_ok=True)
        return 0 if rc == 0 else 1
    finally:
        for sig, h in prev_sigs.items(): paths.silent(lambda: signal.signal(sig, h), (ValueError, OSError))
def cleanup_reconcile_temp_files(pid: str, keep_hid: str = '') -> None:
    d = paths.agy_state_dir(pid)
    if not d.is_dir(): return
    paths.silent(lambda: reconcile_done_file(pid).unlink(missing_ok=True))
    for pat in ('交接对账任务单*.md', '交接对账-*.out.md'):
        for f in d.glob(pat):
            if not (keep_hid and keep_hid in f.name): paths.silent(lambda x=f: x.unlink(missing_ok=True))
def prepare_handover_files(pid: str) -> None:
    for f in (checklist_file(pid), reconcile_out_file(pid)): paths.silent(lambda x=f: x.unlink(missing_ok=True))
    cleanup_reconcile_temp_files(pid)
def handover_rules_text(person: dict, full_path: Path, checklist: Path) -> str:
    ask_who = ('搜不到问 leader（leader 或总裁办公室直接上报老板），不许凭印象做' if person.get('role') in ('leader', 'console') else '搜不到问 leader，不许凭印象做')
    return ('交接防漏三条硬规矩：\n' '① 碰到拿不准的细节先在 prev-full.md（%s）里按关键词搜（文件可能很大，不要整份通读），%s；\n' '② 一项一项事情的状态以部门的台账文件为准，对话只当参考；\n' '③ 第一轮先写接手清单 %s（手上在做什么、答应过谁什么、每个事项卡在哪一步、定过的数字和约定；'
            '第一轮先不要跑 superclaude answers，拍板回话会由信箱投递）；之后收到『交接对账』信要先按它补岗位文件和清单。' % (full_path, ask_who, checklist))
def _has_system_handover_mail(pid: str) -> bool:
    from . import status; d = paths.mail_dir(pid); d_key = status._stat_key(d)
    if d_key is None: return False
    doing = d / 'doing'; key = (d, d_key, status._stat_key(doing))
    if _handover_mail_cache.get(pid, (None,))[0] == key: return _handover_mail_cache[pid][1]
    hit = False
    for folder in (d, doing):
        for f in folder.glob('*.json') if folder.is_dir() else ():
            try:
                m = json.loads(f.read_text(encoding='utf-8'))
                if isinstance(m, dict) and m.get('kind') == 'handover' and m.get('from') == '系统交接': hit = True; break
            except (OSError, ValueError, RecursionError): pass
        if hit: break
    _handover_mail_cache[pid] = (key, hit); return hit
def handover_progress(pid: str, now: Optional[float] = None, st: Optional[dict] = None) -> Optional[tuple]:
    st = read_state(pid) if st is None else st; stage = st.get('handover_stage')
    if stage not in (None, '') and stage not in _HANDOVER_STEPS: return None
    h_at, now_ts = _valid_ts(st.get('handover_at')), (time.time() if now is None else float(now))
    if h_at is None or now_ts - h_at > HANDOVER_MAX_AGE or h_at - now_ts > 60: return None
    elapsed = int(max(0.0, now_ts - h_at))
    if stage in _HANDOVER_STEPS: return _HANDOVER_STEPS[stage][0], 3, _HANDOVER_STEPS[stage][1], elapsed
    return (3, 3, '补漏', elapsed) if _has_system_handover_mail(pid) else None
def clear_handover_state(pid: str, keep_at: bool = False) -> None:
    reconcile_done_file(pid).unlink(missing_ok=True); update_state(pid, handover_stage='', handover_id='', reconcile_started_at=0.0, **({} if keep_at else {'handover_at': 0.0}))
def _finish_reconcile_ok(pid: str, report_body: str, now_ts: float, reviewer: str = 'grok', grok_err: str = '') -> None:
    from . import mail; who = 'Grok' if reviewer == 'grok' else ('DeepSeek（Grok 对账失败已自动回退）' if grok_err else 'DeepSeek')
    lead = ('%s 拿你的清单和整段旧对话对过' % who if _has_nonempty_file(checklist_file(pid)) else '本轮尚未找到接手清单，%s 已拿你的岗位文件和整段旧对话对过' % who)
    text = '【交接对账】%s，下面是漏掉/说错的，先补进岗位文件和清单再干活：\n\n%s\n\n（对账原文保存在 %s，接手清单路径 %s）' % ( lead, report_body, reconcile_out_file(pid), checklist_file(pid))
    mail.enqueue(pid, text, sender='系统交接', kind='handover', now=now_ts, prepend=True); clear_handover_state(pid, keep_at=True)
def _finish_reconcile_failed(pid: str, reason: str, now_ts: float) -> None:
    from . import mail; text = '【交接对账】对账没做成，以 prev-full.md 为准自己核（原因：%s；整段旧对话：%s，岗位文件：%s，接手清单：%s）。' % ( reason, prev_full_file(pid), paths.post_file(pid), checklist_file(pid))
    mail.enqueue(pid, text, sender='系统交接', kind='handover', now=now_ts, prepend=True); clear_handover_state(pid, keep_at=True)
def start_reconcile(pid: str, now: Optional[float] = None) -> bool:
    now_ts, st = (time.time() if now is None else float(now)), read_state(pid); hid = st.get('handover_id') if _valid_handover_id(st.get('handover_id')) else new_handover_id()
    paths.agy_state_dir(pid).mkdir(parents=True, exist_ok=True); cleanup_reconcile_temp_files(pid); task_f = reconcile_task_file(pid, hid)
    tline = ('1. 新一任刚写的接手清单：%s（同时可参考岗位文件 %s）' % (checklist_file(pid), paths.post_file(pid)) if _has_nonempty_file(checklist_file(pid)) else '1. 当前岗位文件（新一任本轮未写出接手清单，直接拿整段旧对话核对岗位文件）：%s' % paths.post_file(pid))
    task_text = ('# 换引擎交接清单对账\n\n请将下面文件逐条核对：\n%s\n2. 上一任 Claude 整段旧对话全文：%s\n\n' '核对重点：手上在做什么、答应过谁什么、每个事项卡在哪一步、定过的数字和约定。\n注意事项：\n' '- 旧对话中若后文改口推翻了前文旧决定，一律以后文最新决定为准。\n'
                 '- 若 prev-full.md 较大，请先查看总行数并分段读取或检索关键词核对，不要一次全文打印撑爆上下文。\n' '- 你是只读审查员，不要创建、修改或删除任何文件；请直接在最后一条回复中输出对账结论正文' '（逐条列出【漏掉的】和【说错的】；若全部吻合无遗漏无差错，明确写「未发现遗漏或错误」）。\n' % (tline, prev_full_file(pid)))
    try: task_f.write_text(task_text, encoding='utf-8')
    except OSError as e: _finish_reconcile_failed(pid, '写入对账任务单失败：%s' % e, now_ts); return False
    update_state(pid, handover_stage='reconciling', handover_id=hid, handover_at=(_valid_ts(st.get('handover_at')) or now_ts), reconcile_started_at=now_ts)
    if not launch_reconcile_worker(pid, hid): task_f.unlink(missing_ok=True); _finish_reconcile_failed(pid, '后台启动 agy-reconcile 对账进程失败', now_ts); return False
    return True
def advance_handover(pid: str, now: Optional[float] = None) -> str:
    from . import mail; now_ts, st = (time.time() if now is None else float(now)), read_state(pid); raw_stage = st.get('handover_stage')
    if not raw_stage:
        h_at = _valid_ts(st.get('handover_at'))
        if ((raw_stage is not None and not isinstance(raw_stage, str)) or st.get('handover_id') or reconcile_done_file(pid).exists() or (bool(st.get('handover_at')) and h_at is None)
                or (h_at is not None and (now_ts - h_at > HANDOVER_MAX_AGE or h_at - now_ts > 60 or not _has_system_handover_mail(pid)))): clear_handover_state(pid)
        return ''
    hid, h_at = st.get('handover_id'), _valid_ts(st.get('handover_at'))
    if not isinstance(raw_stage, str) or raw_stage not in ('wait_turn', 'reconciling') or not _valid_handover_id(hid) or h_at is None or now_ts - h_at > HANDOVER_MAX_AGE or h_at - now_ts > 60: clear_handover_state(pid); return ''
    if raw_stage == 'wait_turn':
        if not is_busy(pid) and not any(m.get('kind') in HANDOVER_TURN_KINDS for _, m in mail.pending_mails(pid)): start_reconcile(pid, now=now_ts); return read_state(pid).get('handover_stage') or ''
        return 'wait_turn'
    started_at = _valid_ts(st.get('reconcile_started_at'))
    if started_at is None or now_ts - started_at > HANDOVER_MAX_AGE or started_at - now_ts > 60: clear_handover_state(pid); return ''
    done_f = reconcile_done_file(pid)
    if done_f.is_file():
        marker = paths.try_or(lambda: json.loads(done_f.read_text(encoding='utf-8')), None, (OSError, ValueError))
        if not isinstance(marker, dict) or marker.get('handover_id') != hid or isinstance(marker.get('rc'), bool) or not isinstance(marker.get('rc'), int): done_f.unlink(missing_ok=True)
        else:
            rc, raw_out = int(marker['rc']), str(marker.get('out') or ''); out_p = Path(raw_out) if raw_out else None; done_f.unlink(missing_ok=True); reconcile_task_file(pid, hid).unlink(missing_ok=True); body = ''
            if rc == 0 and out_p and out_p.is_file(): body = paths.try_or(lambda: out_p.read_text(encoding='utf-8', errors='replace').strip(), '', OSError)
            if out_p and out_p != reconcile_out_file(pid): out_p.unlink(missing_ok=True)
            rev, g_err = str(marker.get('reviewer') or 'deepseek'), str(marker.get('grok_err') or '')
            if rc == 0 and body and not body.startswith('【没成】'): paths.silent(lambda: roster._atomic_write(reconcile_out_file(pid), body + '\n')); _finish_reconcile_ok(pid, body, now_ts, reviewer=rev, grok_err=g_err)
            else:
                who = 'Grok' if rev == 'grok' else 'DeepSeek'; base_why = ('%s 对账退出码 %d' % (who, rc)) if rc != 0 else (body.splitlines()[0] if body else '对账输出为空')
                _finish_reconcile_failed(pid, ('%s；%s' % (g_err, base_why)) if (rev == 'deepseek' and g_err) else base_why, now_ts)
            return ''
    if now_ts - started_at > RECONCILE_TIMEOUT: reconcile_task_file(pid, hid).unlink(missing_ok=True); _finish_reconcile_failed(pid, '超过 %d 分钟没出结果' % (RECONCILE_TIMEOUT // 60), now_ts); return ''
    return 'reconciling'
def tail_text(pid: str, limit: int = 30) -> tuple:
    try: doc = roster.load()
    except roster.LOAD_ERRORS as e: return 1, str(e)
    p = roster.by_id(doc, pid)
    if not p: return 2, '花名册里没有这个编号：%s' % pid
    if p.get('engine') == 'Agy':
        sdir = paths.agy_state_dir(pid)
        if not (sdir / 'turns.log').exists() and not (sdir / 'turns.log.1').exists(): return 0, '「%s」还没有 Agy 轮转日志。' % roster.title(p)
        return 0, '\n'.join(read_turn_log_tail(pid, limit))
    if not p.get('sid'): return 0, '「%s」现在没有会话。' % roster.title(p)
    turns = _extract_claude_dialogue(p['sid'], limit=limit); return 0, ('\n\n'.join(turns) if turns else '「%s」还没有可读的对话正文记录。' % roster.title(p))
def pending_decision_marks_file() -> Path: return paths.cache_dir() / 'pending-decision-marks.json'
def _save_pending_decision_marks(entries: dict) -> None:
    p = pending_decision_marks_file()
    try:
        if not entries: p.unlink(missing_ok=True)
        else: roster._atomic_write(p, json.dumps(entries, ensure_ascii=False) + '\n')
    except OSError: pass
def _push_decisions(pairs) -> None:
    from . import decide
    for item, path in pairs: paths.silent(lambda: decide._push(item, path), Exception)
def flush_pending_decision_marks(now: Optional[float] = None) -> None:
    from . import mail; p = pending_decision_marks_file()
    if not p.exists(): return
    to_push = []
    try:
        with _file_lock(paths.cache_dir() / 'pending-decision-marks.lock'):
            if not p.exists(): return
            entries = json.loads(p.read_text(encoding='utf-8'))
            if not isinstance(entries, dict) or not entries: _save_pending_decision_marks({}); return
            remain = {}
            for item_id, rec in list(entries.items()):
                if isinstance(rec, dict):
                    rt = {item_id: rec['ts']} if rec.get('ts') is not None else None
                    if mark_decision_refs([item_id], delivered=bool(rec.get('delivered')), failed=bool(rec.get('failed')), ref_ts=rt, _to_push=to_push): remain[item_id] = rec
            _save_pending_decision_marks(remain)
    except (OSError, ValueError) as e: mail._log_throttled(p, '补标待写拍板事项失败：%s' % e, time.time() if now is None else float(now))
    _push_decisions(to_push)
def mark_decision_refs(refs, delivered: bool, failed: bool = False, ref_ts: Optional[dict] = None, _to_push: Optional[list] = None) -> list:
    from . import decide, mail
    if not isinstance(refs, (list, tuple)): return []
    rt, written, missed = (ref_ts if isinstance(ref_ts, dict) else {}), [], []
    for item_id in refs:
        try: path = decide._item_path(item_id); item = decide._read(path)
        except decide.InputError: continue
        if item_id in rt:
            try:
                if decide._ts(item.get('answer') or {}) != float(rt[item_id]): continue
            except (TypeError, ValueError): pass
        if delivered: item['delivered'], item['pushed'] = True, False
        elif failed:
            if item.get('delivered'): continue
            item['tries'] = item.get('tries', 0) + decide.MAX_TRIES
        try: decide._write(path, item)
        except OSError as e: mail._append_failed_log('[%s] 拍板事项 %s 写送达标记失败：%s — 路径：%s\n' % (time.strftime('%m-%d %H:%M:%S'), item_id, e, path)); missed.append(item_id); continue
        written.append((item, path))
    if missed and _to_push is None:
        try:
            with _file_lock(paths.cache_dir() / 'pending-decision-marks.lock'):
                cur = paths.try_or(lambda: json.loads(pending_decision_marks_file().read_text(encoding='utf-8')), {}, (OSError, ValueError)); cur = cur if isinstance(cur, dict) else {}
                for item_id in missed: cur[item_id] = {'delivered': bool(delivered), 'failed': bool(failed), 'ts': rt.get(item_id)}
                _save_pending_decision_marks(cur)
        except OSError: pass
    if delivered: _to_push.extend(written) if _to_push is not None else _push_decisions(written)
    return missed
def stop_idle_old_claude_sessions(person: dict, by_sid: dict) -> list:
    if not isinstance(person, dict) or not isinstance(by_sid, dict): return []
    from . import mail, status; cur_sid, now_ts, stopped, seen = person.get('sid'), time.time(), [], set()
    for old_sid in person.get('old_sids') or ():
        if not isinstance(old_sid, str) or not old_sid or old_sid == cur_sid or old_sid in seen: continue
        seen.add(old_sid); s = by_sid.get(old_sid)
        if not isinstance(s, dict): continue
        job = s.get('job')
        if not (s.get('alive') and s.get('kind') == 'background' and isinstance(job, str) and job): continue
        if s.get('busy') or s.get('waiting') or s.get('state') == 'working': continue
        if s.get('nostatus'):
            last = status.last_active(old_sid)
            if last is None or (now_ts - last) < 1800: continue
        raw_name = s.get('name') or person.get('session') or person.get('name') or ''
        try:
            if ext.attached(job, raw_name if isinstance(raw_name, str) else '', old_sid) is False: ext.stop(job); stopped.append(job)
        except Exception as e: mail._append_failed_log('[%s] %s 清理空闲旧 Claude 会话 %s 失败：%s\n' % ( time.strftime('%m-%d %H:%M:%S', time.localtime(now_ts)), person.get('id') or '', job, e))
    return stopped
def claude_switch_blocker(p: dict, s: dict, force_bg: bool = False) -> Optional[str]:
    if s.get('status') in ('busy', 'waiting'): return '正在忙'
    if s.get('state') == 'working' and s.get('alive') and not force_bg: return '挂着后台任务'
    if s.get('alive') and s.get('kind') != 'background': return '窗口开在别处停不掉'
    if s.get('alive') and s.get('job'): att = ext.attached(s['job'], s.get('name') or p.get('session') or p['name'], p.get('sid')); return '查不到有没有人接着' if att is None else ('有人接着' if att else None)
    return None
def align_unlocked(pid: str, force_bg: bool = False, model_override: Optional[str] = None, now=None, from_run_loop: bool = False, wait_grace: bool = False) -> tuple:
    from . import handoff, mail, moved, status; now = time.time() if now is None else float(now)
    try:
        doc = roster.load(); p = roster.by_id(doc, pid)
        if not p or p.get('role') == 'helper': return 'noop', '无需对齐'
        if roster.target_engine(doc, p) == p.get('engine', 'Claude'): return 'noop', '已在 %s 上' % p.get('engine', 'Claude')
        snap0 = status.snapshot(max_age=0); moved.adopt(doc, snap0); doc = roster.load()
    except roster.LOAD_ERRORS as e: return 'fail', str(e)
    p = roster.by_id(doc, pid)
    if not p: return 'noop', '无需对齐'
    want, cur_eng = roster.target_engine(doc, p), p.get('engine', 'Claude')
    if want == cur_eng: return 'noop', '已在 %s 上' % want
    if want == 'Agy':
        sid = p.get('sid')
        if sid:
            if snap0.get('stale'):
                if 'error' in snap0: return 'skip', '查不到 Claude 会话状态：%s' % snap0['error']
                try: by_sid = status._parse(ext.agents(True))['by_sid']
                except ext.ExtError as e: return 'skip', '查不到 Claude 会话状态：%s' % e
            else: by_sid = snap0['by_sid']
            s = by_sid.get(sid) or {}; why = claude_switch_blocker(p, s, force_bg=force_bg)
            if why: return 'skip', why
            if s.get('alive') and s.get('job'):
                try: ext.stop(s['job'])
                except ext.ExtError as e: return 'skip', '旧后台会话停不掉：%s' % e
            stop_idle_old_claude_sessions(p, by_sid)
        elif not snap0.get('stale'): stop_idle_old_claude_sessions(p, snap0.get('by_sid') or {})
        tail_file, full_file = write_prev_tail(pid, sid, old_engine='Claude'), write_prev_full(pid, sid)
        full_path, checklist, has_full = (full_file or prev_full_file(pid)), checklist_file(pid), (full_file is not None); hid = new_handover_id() if has_full else ''
        try: update_state(pid, handover_stage='wait_turn' if has_full else '', handover_id=hid, handover_at=now if has_full else 0.0, reconcile_started_at=0.0)
        except OSError: pass
        prepare_handover_files(pid); explicit_model = model_override if (model_override and agy.is_agy_model(model_override)) else None
        pinned_model = explicit_model or (p.get('model') if agy.is_agy_model(p.get('model')) else None); use_model = agy.resolve_model(pinned_model, roster.planned_agy_model(doc, p))
        try:
            post = posts.ensure_post(p); greet = '【引擎接替交接】你现在在 agy 上接手「%s」。\n1. 先读岗位文件 %s 和 %s 下最近三份汇报' % (roster.title(p), post, paths.reports_dir(pid))
            if tail_file: greet += '，以及上一任最近对话摘录 %s' % tail_file
            greet += ('；整段旧对话全文在 %s' % full_file) if full_file else ('；整段旧对话路径 %s（本次未找到旧对话记录）' % full_path)
            greet += '。\n2. 全部记忆文件已在 AGENTS.md 和 %s 中共享继承。\n3. %s' % (paths.memory_dir(), handover_rules_text(p, full_path, checklist))
            if p.get('role') == 'leader':
                staffs = [s for s in doc['people'] if s.get('dept') == p.get('dept') and s.get('role') == 'staff']
                if staffs: greet += '\n本部门在岗员工：' + '；'.join( '%s（%s，最新汇报：%s）' % (s['name'], s['id'], (posts.latest_report(s['id'], with_body=False) or {}).get('path', Path('无')).name) for s in staffs)
            mail.purge_residual(pid); h_mail = mail.enqueue(pid, greet, sender='系统交接', kind='handover', now=now, prepend=True)
        except (OSError, ValueError) as e: return 'fail', '写入交接信失败：%s' % e
        def to_agy(d):
            cur = roster.by_id(d, pid); handoff.save_claude_config(cur); roster.set_agy_sid(d, pid, None); cur['engine'] = 'Agy'
            if explicit_model: cur['model'] = explicit_model
            elif not agy.is_agy_model(cur.get('model')): cur.pop('model', None)
        try: roster.update(to_agy)
        except roster.LOAD_ERRORS as e: paths.silent(lambda: h_mail.unlink(missing_ok=True)); return 'fail', str(e)
        try:
            update_state(pid, align_skip='', failures=0, paused=False, pause_alerted=False, last_state='ok', last_error='', handover_stage='wait_turn' if has_full else '', handover_id=hid, handover_at=now if has_full else 0.0,
                         reconcile_started_at=0.0, handoff_after_turn=False, last_turn_at=0.0, last_turn_sid='', live_phase='')
            note = ''
        except OSError as e: note = '（agy 状态没写进：%s，任务栏可能还挂着旧的暂停）' % e
        return 'aligned', '已切到 Agy（模型 %s）%s' % (use_model, note)
    if not from_run_loop and is_busy(pid): return 'skip', 'Agy 正在忙，等当前这一轮跑完再换'
    st0 = read_state(pid)
    if st0.get('paused') and st0.get('last_error') == SWITCHBACK_UNSURE: return 'skip', '%s（superclaude 重连 %s 或按 T 再试）' % (SWITCHBACK_UNSURE, pid)
    if not from_run_loop and p.get('sid'):
        busy_state = check_agy_conversation_busy(pid, p['sid'], wait_grace=wait_grace)
        if busy_state:
            if busy_state == 'grace': return 'skip', GRACE_BUSY_SKIP
            why = '这个 Agy 会话正在别处打开着，先关掉那边再换' if busy_state == 'active' else '查不准这个 Agy 会话是不是在别处开着，暂不切换'
            if not st0.get('paused'): paths.silent(lambda: update_state(pid, last_state='error', last_error=SKIPPED_BACK + '%s，superclaude 重连 %s 再试' % (why, pid)))
            return 'skip', why
    rc_h, msg_h = handoff._handoff(p, snap0, None, force=True, from_run_loop=True); back = paths.try_or(lambda: rc_h == 0 and (roster.by_id(roster.load(), pid) or {}).get('engine', 'Claude') == 'Claude', False, roster.LOAD_ERRORS)
    if not back: update_state(pid, paused=True, last_state='error', last_error=SWITCHBACK_UNSURE, switchback_note=msg_h); return 'fail', msg_h
    reconcile_done_file(pid).unlink(missing_ok=True); update_state(pid, align_skip='', handoff_after_turn=False, handover_stage='', handover_id='', handover_at=0.0, reconcile_started_at=0.0); return 'aligned', msg_h
def align_person(pid: str, force_bg: bool = False, model_override: Optional[str] = None, now=None, from_run_loop: bool = False, wait_grace: bool = False) -> tuple:
    from . import call
    try: p0 = roster.by_id(roster.load(), pid)
    except roster.LOAD_ERRORS as e: return 'fail', str(e)
    if not p0 or p0.get('role') == 'helper': return 'noop', '无需对齐'
    try: lock = call._take_lock(p0.get('dept', ''), p0['name'])
    except call._CallError as e: return 'skip', str(e)
    try: return align_unlocked(pid, force_bg=force_bg, model_override=model_override, now=now, from_run_loop=from_run_loop, wait_grace=wait_grace)
    finally: lock.close()
def _is_quota_error_text(err_text: str, result_ev: dict) -> bool: return bool(_QUOTA_ERR_RE.search('%s\n%s' % (err_text or '', (result_ev or {}).get('error') or '')))
def _bucket_exhausted_reset(model: str, now: float, refreshed=False, hint_quota=False) -> Optional[float]:
    from . import render
    try: b = agy.bucket(model)
    except agy.AgyError: return (now + QUOTA_FALLBACK_HOLD) if hint_quota else None
    agy_lim = render.read_helper_limits(now, with_resets=True).get('agy'); data = agy_lim.get(b) if isinstance(agy_lim, dict) else None; resets_map = (data or {}).get('resets') or {}
    full = [float(resets_map[lbl]) for lbl, pct in ((data or {}).get('pools') or ()) if pct >= 100 and resets_map.get(lbl) and float(resets_map[lbl]) > now]
    if full: return max(full)
    if not refreshed and agy.refresh_usage(now=now): return _bucket_exhausted_reset(model, now, refreshed=True, hint_quota=hint_quota)
    return (now + QUOTA_FALLBACK_HOLD) if hint_quota else None
def quota_hold(st: dict, now: float, pid: Optional[str] = None, person: Optional[dict] = None) -> bool:
    try:
        if not (st.get('last_state') == 'quota' and now < float(st.get('quota_reset') or 0)): return False
    except (TypeError, ValueError): return False
    target_pid = pid or (person or {}).get('id') or st.get('quota_pid'); rec_bucket = st.get('quota_bucket'); release = ('quota_bucket' not in st or rec_bucket is None)
    if not release and rec_bucket is not None:
        doc_q = paths.cached_json(paths.roster_file(), lambda d: d if isinstance(d, dict) and isinstance(d.get('people'), list) else None)
        if person is None and target_pid and doc_q: person = roster.by_id(doc_q, target_pid)
        cur_bucket = paths.try_or(lambda: agy.bucket(agy.resolve_model((person or {}).get('model'), roster.planned_agy_model(doc_q, person) if (doc_q and person) else None)), '', agy.AgyError)
        release = bool(cur_bucket and cur_bucket != rec_bucket)
    if release:
        if not target_pid: return True
        try:
            if not _release_quota_mails(target_pid, now=now, old_reset=st.get('quota_reset')): return True
            mutate_state(target_pid, lambda s: s.update(last_state='ok', quota_reset=None, quota_bucket='', last_error='') if s.get('last_state') == 'quota' else None)
            st.update(last_state='ok', quota_reset=None, quota_bucket='', last_error=''); return False
        except OSError: return True
    return True
def _append_turn_log(pid: str, text: str) -> None:
    p = paths.agy_state_dir(pid) / 'turns.log'; p.parent.mkdir(parents=True, exist_ok=True); raw = text.encode('utf-8', errors='replace'); size = paths.try_or(lambda: p.stat().st_size, 0, OSError)
    if size > 0 and size + len(raw) > TURN_LOG_MAX_BYTES: paths.silent(lambda: os.replace(str(p), str(p.with_name('turns.log.1'))))
    with open(str(p), 'ab') as f: f.write(raw)
def _maybe_notify_leader_settled(doc: dict, person: dict, rep: dict, wall_t0: float, now_ts: float) -> None:
    if person.get('role') != 'staff': return
    leader = next((x for x in doc.get('people', ()) if x.get('role') == 'leader' and x.get('dept') == person.get('dept')), None)
    if not leader: return
    from . import mail; pid = person['id']; ldir = paths.mail_dir(leader['id'])
    for sub in ('', 'doing', 'done'):
        sd = (ldir / sub) if sub else ldir
        for f in sd.glob('*.json') if sd.is_dir() else ():
            try:
                m = json.loads(f.read_text(encoding='utf-8'))
                if isinstance(m, dict) and m.get('from_id') == pid and float(m.get('sent_at') or 0) >= wall_t0 - 1.0: return
            except (OSError, ValueError, TypeError): pass
    summary = rep.get('summary') or rep.get('state') or '已交汇报'
    try: mail.enqueue(leader['id'], '【系统代补汇报通知】「%s」已交新汇报（%s：%s，路径：%s），请查阅验收。' % (roster.title(person), rep.get('state') or '', summary, rep['path']), sender=roster.title(person), sender_id=pid, now=now_ts)
    except OSError: pass
def run_loop(pid: str, now=None) -> int:
    from . import call, handoff, mail; lp = _lock_path(pid); lp.parent.mkdir(parents=True, exist_ok=True); run_lock = open(str(lp), 'a')
    try:
        try: p0 = roster.by_id(roster.load(), pid)
        except roster.LOAD_ERRORS: return 1
        if not p0: return 0
        try: plock = call._take_lock(p0.get('dept', ''), p0['name'])
        except call._CallError: return 0
        try:
            if not _try_flock_once(run_lock): return 0
            doc = roster.load(); person = roster.by_id(doc, pid)
            if not person or person.get('role') == 'helper' or person.get('engine') != 'Agy': return 0
            t0 = time.time() if now is None else float(now); update_state(pid, holder='run', pid=os.getpid(), started_at=t0, turn_kind='', live_phase='')
        finally: plock.close()
        ran_sid, ran_at = None, None
        while True:
            t_now = time.time() if now is None else float(now); st = read_state(pid)
            if st.get('paused') or int(st.get('failures') or 0) >= 2: update_state(pid, paused=True, holder='', turn_kind='', live_phase=''); notify_pause(p0, str(st.get('last_error') or '连续失败暂停'), t_now); break
            holding_q = quota_hold(st, t_now, pid=pid); due = mail.pending_mails(pid, due_before=t_now)
            if due and is_reconcile_holding(st, t_now): due = [(mp, md) for mp, md in due if md.get('kind') == 'handover']
            if not due or holding_q: update_state(pid, holder='', turn_kind='', live_phase=''); break
            sid_now = paths.try_or(lambda: (roster.by_id(roster.load(), pid) or {}).get('sid'), None, roster.LOAD_ERRORS)
            in_grace = (ran_sid is not None and sid_now == ran_sid and ran_at is not None and 0 <= time.monotonic() - ran_at < RAN_ACTIVE_GRACE)
            if sid_now and not in_grace:
                convs = ext.agy_active_conversations()
                if convs is None or sid_now.lower() in convs: update_state(pid, holder='', turn_kind='', live_phase=''); break
            mpath, mdoc = due[0]; doing_path = mail.move_mail(mpath, 'doing')
            if not doing_path:
                st_mv = _inc_fail(pid, 'error', '信箱挪入 doing 失败', holder='', turn_kind='')
                if st_mv.get('paused'): notify_pause(p0, '信箱挪入 doing 失败', t_now)
                break
            update_state(pid, started_at=t_now, turn_kind=str(mdoc.get('kind') or 'mail'), live_phase=''); moved_to_done, refs_delivered = None, False
            try:
                doc = roster.load(); person = roster.by_id(doc, pid)
                if not person or person.get('engine') != 'Agy': mail.move_mail(doing_path, ''); update_state(pid, holder='', turn_kind='', live_phase=''); break
                refs = mdoc.get('ref') if isinstance(mdoc.get('ref'), list) else None; ref_ts = mdoc.get('ref_ts') if isinstance(mdoc.get('ref_ts'), dict) else None
                if refs and all(mail._ref_delivered(r) for r in refs): mail.move_mail(doing_path, 'done'); continue
                if refs and ref_ts and any(mail._ref_stale(r, ref_ts.get(r)) for r in refs):
                    if mail._is_system_followup(mdoc): mail._strip_followup_decision(mdoc); refs, ref_ts = None, None; mail._atomic_json(doing_path, mdoc)
                    else: mdoc['superseded'] = True; mail._atomic_json(doing_path, mdoc); mail.move_mail(doing_path, 'done'); continue
                cwd = write_agents_md(doc, person).parent; use_model = agy.resolve_model(person.get('model'), roster.planned_agy_model(doc, person)); cur_sid = person.get('sid')
                _append_turn_log(pid, '\n=== [%s] 收信（来自 %s）===\n%s\n' % ( time.strftime('%m-%d %H:%M:%S', time.localtime(t_now)), mdoc.get('from', ''), mdoc.get('text', '')))
                result_ev, captured_sid, got_text, phase_state = {}, [cur_sid], [False], ['', 0.0]; prev_rep, wall_t0 = posts.latest_report(pid, with_body=False), time.time()
                def record_sid(cand):
                    if roster.is_sid(cand) and cand != captured_sid[0]: captured_sid[0] = cand; roster.update(lambda d: roster.set_agy_sid(d, pid, cand))
                def on_line(line: str):
                    ev = _parse_ev(line)
                    if not ev: return
                    kind = ev.get('event')
                    if kind == 'init' and ev.get('conversation_id'): record_sid(ev['conversation_id'])
                    elif kind == 'step_update':
                        su = ev.get('step_update') or {}; delta = su.get('text_delta')
                        if isinstance(delta, str) and delta: got_text[0] = True; _append_turn_log(pid, delta)
                        ph, now_m = _infer_phase(su), time.monotonic()
                        if ph and ph != phase_state[0] and now_m - phase_state[1] >= 2.5: phase_state[0], phase_state[1] = ph, now_m; paths.silent(lambda: update_state(pid, live_phase=ph))
                    elif kind == 'result' and isinstance(ev.get('result'), dict):
                        result_ev.update(ev['result'])
                        if ev['result'].get('conversation_id'): record_sid(ev['result']['conversation_id'])
                last_cmp = _valid_ts(st.get('last_compact_at')) or 0.0
                if cur_sid and mdoc.get('kind', 'mail') not in HANDOVER_TURN_KINDS and t_now - last_cmp >= AUTO_COMPACT_COOLDOWN:
                    ctok = agy_context_tokens(cur_sid)
                    if ctok >= AUTO_COMPACT_TOKENS:
                        update_state(pid, live_phase='压缩历史', last_compact_at=t_now); _append_turn_log(pid, '--- 上下文达 %dk（>=%dk），自动执行 /compact 压缩历史 ---\n' % (ctok // 1000, AUTO_COMPACT_TOKENS // 1000))
                        rc_c, to_c, _ = paths.try_or(lambda: ext.agy_stream_turn('/compact', cwd, use_model, 300, sid=cur_sid, allow_slash=True), (1, False, ''), Exception)
                        _append_turn_log(pid, '--- 自动 /compact %s ---\n' % ('已完成' if (rc_c == 0 and not to_c) else ('未生效(rc=%s)，继续处理本轮信件' % rc_c))); update_state(pid, live_phase='')
                rc, timed_out, err_text = ext.agy_stream_turn( str(mdoc.get('text') or ''), cwd, use_model, TURN_TIMEOUT, sid=cur_sid, on_line=on_line); err_combo = '%s %s' % (err_text or '', result_ev.get('error') or '')
                if rc != 0 and cur_sid and _POISONED_SID_RE.search(err_combo):
                    write_prev_tail(pid, cur_sid, old_engine='Agy'); roster.update(lambda d: roster.set_agy_sid(d, pid, None)); update_state(pid, handoff_after_turn=False)
                    captured_sid[0], got_text[0] = None, False; result_ev.clear(); rc, timed_out, err_text = ext.agy_stream_turn( '（原会话不存在或历史签名损坏，系统已自动换新会话接续；请先读 AGENTS.md、岗位文件与 prev-tail.md）\n\n' + str(mdoc.get('text') or ''),
                        cwd, use_model, TURN_TIMEOUT, sid=None, on_line=on_line)
                ran_sid, ran_at = captured_sid[0], time.monotonic(); t_end = time.time() if now is None else float(now); end_sid = captured_sid[0] or ''
                denied = result_ev.get('denied_actions') or []; resp = result_ev.get('response') if isinstance(result_ev.get('response'), str) else ''
                if resp.strip() and not got_text[0]: _append_turn_log(pid, resp)
                status_ok = rc == 0 and not timed_out and result_ev.get('status') == 'SUCCESS'; _append_turn_log(pid, '\n--- 结果 status=%s rc=%d ---\n' % (result_ev.get('status'), rc))
                cur_rep = None if (status_ok or denied or refs) else posts.latest_report(pid, with_body=False)
                settled = bool(cur_rep and cur_rep.get('ok') and cur_rep['mtime'] >= wall_t0 - 0.05 and mdoc.get('kind', 'mail') not in ('handover', 'decide')
                               and (not prev_rep or (str(cur_rep['path']), cur_rep['mtime']) != (str(prev_rep['path']), prev_rep['mtime'])))
                if (status_ok and not denied) or settled:
                    done_path = mail.move_mail(doing_path, 'done')
                    if not done_path: raise OSError('信箱挪入 done 失败')
                    moved_to_done = done_path
                    if refs: mark_decision_refs(refs, delivered=True, ref_ts=ref_ts)
                    refs_delivered = True
                    if settled: _append_turn_log(pid, '--- 已检测到本轮新交合格汇报 %s，按已交账结案 ---\n' % cur_rep['path'].name); _maybe_notify_leader_settled(doc, person, cur_rep, wall_t0, t_end)
                    st_prev = read_state(pid); done_kw = ({'handover_at': 0.0} if not st_prev.get('handover_stage') and mdoc.get('kind') == 'handover' and mdoc.get('from') == '系统交接' else {})
                    update_state(pid, failures=0, paused=False, pause_alerted=False, last_state='ok', last_error='',
                                 quota_reset=None, quota_bucket='', last_turn_at=t_end, last_turn_sid=end_sid, turn_kind='', live_phase='', **done_kw)
                    if st_prev.get('handover_stage') == 'wait_turn': start_reconcile(pid, now=t_now)
                elif denied:
                    names = [str(a.get('action') or a) if isinstance(a, dict) else str(a) for a in (denied if isinstance(denied, list) else [denied])]
                    st_den = _inc_fail(pid, 'denied', '被拦：' + '、'.join(names), last_turn_at=t_end, last_turn_sid=end_sid); follow_up = not mdoc.get('followup') and not st_den.get('paused'); hold = bool(refs) and not follow_up
                    if hold: update_state(pid, paused=True, last_error=DECIDE_DENIED)
                    if follow_up:
                        follow = ('【系统自动补信】刚才那一轮在无头模式下因动作（%s）需要人工确认被自动拒绝并中止了本轮。' '请换不需要人工确认的做法把刚才的事收尾，或用 `superclaude ask %s <事项.json>` 上报老板拍板。' % ('、'.join(names), pid)); carry = mdoc.get('kind') == 'decide' or bool(refs)
                        if carry: follow += '\n\n——以下为本轮需继续落实的拍板回话原文——\n' + str(mdoc.get('text') or '')
                        mail.enqueue(pid, follow, sender='系统', kind='decide' if carry else 'denied_followup', ref=refs or None, ref_ts=ref_ts, now=t_now, followup=True)
                    mail.move_mail(doing_path, '' if hold else 'done')
                    if st_den.get('paused') or hold: notify_pause(person, DECIDE_DENIED if hold else ('被拦：' + '、'.join(names)), t_end)
                else:
                    q_rst = _bucket_exhausted_reset(use_model, t_now, hint_quota=_is_quota_error_text(err_text, result_ev))
                    if q_rst:
                        q_bucket = paths.try_or(lambda: agy.bucket(use_model), '', agy.AgyError); mdoc['due'] = mdoc['quota_due'] = q_rst; mail._atomic_json(doing_path, mdoc)
                        mail.move_mail(doing_path, ''); update_state(pid, last_state='quota', quota_reset=q_rst, quota_bucket=q_bucket,
                                     quota_pid=pid, last_error='额度用完', holder='', turn_kind='', live_phase='', last_turn_at=t_end, last_turn_sid=end_sid)
                        break
                    is_to = bool(timed_out or rc == 3); why_err = '运行超时' if timed_out else ('出错（退出码 %d）' % rc); f_dst = mail.move_mail(doing_path, 'failed') or doing_path
                    mail._log_mail_failure(person, 'agy 轮转' + why_err, f_dst, t_now)
                    if refs: mark_decision_refs(refs, delivered=False, failed=True, ref_ts=ref_ts)
                    st_err = _inc_fail(pid, 'error', why_err, last_turn_at=t_end, last_turn_sid=end_sid)
                    if st_err.get('paused'): notify_pause(person, why_err, t_end)
                    elif is_to and not refs and mdoc.get('kind', 'mail') in ('mail', 'handover', 'handoff') and not mdoc.get('auto_resumed'):
                        cont = ('【系统断点续跑】上一轮因%s中途结束（原信保存在 %s）。' '请先核对岗位文件、代码与已生成产物，从断点接着完成剩余部分并照原规矩汇报，已完成部分绝不重做。' % (why_err, f_dst))
                        paths.silent(lambda: mail.enqueue(pid, cont, sender='系统续跑', kind=str(mdoc.get('kind') or 'mail'), delay_min=0.25, now=t_end, extra={'auto_resumed': True}), (OSError, ValueError))
            except Exception as e:
                if moved_to_done is not None and moved_to_done.exists(): f_dst, filed_msg = moved_to_done, '轮转收尾异常（原信已在 done/）'
                elif doing_path.exists(): f_dst, filed_msg = (mail.move_mail(doing_path, 'failed') or doing_path), '送信失败已归入 failed/'
                else: f_dst = next((p for p in (paths.mail_dir(pid) / 'done' / doing_path.name, paths.mail_dir(pid) / 'failed' / doing_path.name, paths.mail_dir(pid) / doing_path.name) if p.exists()), None); filed_msg = '轮转内部异常'
                where_txt = str(f_dst) if f_dst is not None else '（原信文件已不在）'; mail._log_mail_failure(p0, 'agy 轮转内部异常：%s' % e, where_txt, t_now, filed=filed_msg)
                if mdoc.get('ref') and not refs_delivered: paths.silent(lambda: mark_decision_refs(mdoc['ref'], delivered=False, failed=True, ref_ts=mdoc.get('ref_ts')), Exception)
                st_exc = paths.try_or(lambda: _inc_fail(pid, 'error', ('内部异常：%s' % e)[:120]), {'paused': True}); paths.silent(lambda: _append_turn_log(pid, '\n--- 轮转异常：%s ---\n' % e))
                if mdoc.get('kind') != 'crash_notice' and not st_exc.get('paused'):
                    try: mail.enqueue(pid, '【系统提醒】上一轮处理信件时发生异常（%s），原信保存在 %s 。请先读原信并核对岗位文件、代码与汇报已做到哪一步，不要重复执行有副作用的动作。' % (e, where_txt), sender='系统', kind='crash_notice', now=t_now)
                    except OSError: pass
                if st_exc.get('paused'): paths.silent(lambda: update_state(pid, holder='', turn_kind='', live_phase='')); notify_pause(p0, ('内部异常：%s' % e)[:120], t_now); break
                continue
            after, doc_after = read_state(pid), roster.load(); p_after = roster.by_id(doc_after, pid); need_align = bool(p_after and roster.target_engine(doc_after, p_after) != p_after.get('engine', 'Claude'))
            need_handoff = bool(after.get('handoff_after_turn') and p_after)
            if need_align or need_handoff or not p_after:
                update_state(pid, holder='', turn_kind='', live_phase='')
                if need_align:
                    res, why = align_person(pid, now=t_now, from_run_loop=True)
                    if res == 'skip' and not read_state(pid).get('paused'): update_state(pid, last_state='error', last_error=SKIPPED_BACK + '%s，superclaude 重连 %s 再试' % (why, pid))
                elif need_handoff and handoff.run(pid, force=True, from_run_loop=True)[0] == 0: update_state(pid, handoff_after_turn=False)
                return 0
            if paths.code_updated() and mail.pending_mails(pid, due_before=(time.time() if now is None else float(now))):
                update_state(pid, holder='', turn_kind='', live_phase=''); fcntl.flock(run_lock, fcntl.LOCK_UN); ext.start_detached([sys.executable, str(paths.repo() / 'bin' / 'superclaude'), 'agy-run', pid]); return 0
        return 0
    finally:
        try:
            st_fin = read_state(pid)
            if st_fin.get('holder') == 'run' and st_fin.get('pid') == os.getpid(): update_state(pid, holder='', turn_kind='', live_phase='')
        except OSError: pass
        paths.silent(lambda: fcntl.flock(run_lock, fcntl.LOCK_UN)); run_lock.close()
def check_agy_conversation_busy(pid: str, sid: str, wait_grace: bool = False) -> str:
    convs = ext.agy_active_conversations()
    if convs is None: return 'uncertain'
    low = sid.lower()
    if low not in convs: return ''
    st, check_ts = read_state(pid), time.time(); last_end = _valid_ts(st.get('last_turn_at')) or _valid_ts(st.get('ended_at'))
    if last_end is not None and (not st.get('last_turn_sid') or st.get('last_turn_sid') == sid) and 0 <= check_ts - last_end < RAN_ACTIVE_GRACE:
        if not wait_grace: return 'grace'
        deadline = time.monotonic() + ACTIVE_GRACE
        while time.monotonic() < deadline:
            time.sleep(ACTIVE_RETRY_INTERVAL); convs = ext.agy_active_conversations()
            if convs is not None and low not in convs: return ''
        if convs is None: return 'uncertain'
    return 'active'
def _drain_wait_keypress(hint: str, pending_state: Optional[list] = None) -> bool:
    try:
        if not sys.stdin.isatty(): return False
        fd = sys.stdin.fileno()
        if not select.select([fd], [], [], 0)[0]: return False
        buf = array.array('i', [0]); fcntl.ioctl(fd, termios.FIONREAD, buf); nbytes = int(buf[0])
        if nbytes <= 0: return False
        if nbytes == 1:
            chunk = os.read(fd, 1)
            if pending_state is not None: pending_state[0] = 0
            if not chunk: return False
            print('\n' + hint, flush=True); return True
        if pending_state is not None:
            if pending_state[0] == nbytes: return False
            pending_state[0] = nbytes
        print('\n' + hint, flush=True); return True
    except (OSError, ValueError, AttributeError, TypeError): return False
def _tail_init_and_pump(tlog: Path, tail_n: int):
    decoder, pos = codecs.getincrementaldecoder('utf-8')('replace'), 0
    try:
        with open(str(tlog), 'rb') as tf: pos = tf.seek(0, os.SEEK_END); start = max(0, pos - 256 * 1024); tf.seek(start); lines = tf.read(pos - start).decode('utf-8', errors='replace').splitlines(True)
        tail = lines[-tail_n:] if len(lines) > tail_n or start == 0 else lines[1:][-tail_n:]
        if tail: print(''.join(tail), end='', flush=True)
    except OSError: pass
    state = [pos]
    def pump():
        try:
            with open(str(tlog), 'rb') as tf:
                size = tf.seek(0, os.SEEK_END)
                if size < state[0]: state[0] = 0; decoder.reset()
                if size > state[0]:
                    tf.seek(state[0]); chunk = tf.read(size - state[0]); state[0] += len(chunk); txt = decoder.decode(chunk)
                    if txt: print(txt, end='', flush=True)
        except OSError: pass
    return pump
def _wait_for_run_lock(pid: str, person: dict, run_lock) -> None:
    if not sys.stdout.isatty():
        print('「%s」正在后台跑这一轮，下面是实时日志；这一轮一结束就自动打开 Agy 界面（退出 Agy 后自动回到这里）。' % roster.title(person), flush=True); wait_t0, pending_in = time.time(), [0]; pump = _tail_init_and_pump(paths.agy_state_dir(pid) / 'turns.log', 40)
        while True:
            time.sleep(LOCK_POLL_INTERVAL); pump(); st_w = read_state(pid); sec_w = int(max(0, time.time() - (_valid_ts(st_w.get('started_at')) or wait_t0)))
            _drain_wait_keypress('⏳ 另一个窗口正开着该会话（已打开 %ds），那边退出后自动进入；按 Ctrl+C 可返回说明屏。' % sec_w if st_w.get('holder') == 'open' else '⏳ 后台正在处理信件（已运行 %ds），这一轮跑完自动进入对话；按 Ctrl+C 可返回说明屏。' % sec_w, pending_in)
            try: fcntl.flock(run_lock, fcntl.LOCK_EX | fcntl.LOCK_NB); break
            except OSError as e:
                if e.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR): raise
        print('\033[2J\033[H', end='', flush=True); return
    from . import render; tty_fd, old_tc = paths.try_or(lambda: sys.stdin.fileno(), -1, (OSError, ValueError)), None
    if tty_fd >= 0:
        old_tc = paths.try_or(lambda: termios.tcgetattr(tty_fd), None, termios.error)
        if old_tc is not None: nt = list(old_tc); nt[3] &= ~termios.ECHO; paths.silent(lambda: termios.tcsetattr(tty_fd, termios.TCSANOW, nt), termios.error)
    try:
        sid = person.get('sid'); act = agy_activity(pid, sid); seen_steps = list(act.get('steps') or []); print('\033[2J\033[H\n  %s%s · 实时盯梢%s\n' % (render.BOLD, roster.title(person), render.RST), flush=True)
        print('  %s╭─ 当前阶段 ──────────────────────────────────────────────────────%s' % (render.fg('off'), render.RST)); print('  %s│%s  %s✓ 接单就绪%s ───▸ %s◉ 实时盯梢后台执行%s ───▸ %s○ 结束自动进入对话%s' % (
            render.fg('off'), render.RST, render.fg('dim'), render.RST, render.BOLD + render.fg('busy'), render.RST, render.fg('dim'), render.RST))
        if act.get('task'): print('  %s│%s  目标：%s' % (render.fg('off'), render.RST, act['task']))
        print('  %s╰─────────────────────────────────────────────────────────────────%s\n' % (render.fg('off'), render.RST))
        for s_ln in seen_steps: print('  ' + s_ln)
        wait_t0 = time.time()
        while True:
            time.sleep(LOCK_POLL_INTERVAL)
            if tty_fd >= 0 and paths.try_or(lambda: bool(select.select([tty_fd], [], [], 0)[0]), False, OSError): paths.silent(lambda: os.read(tty_fd, 64))
            cur_sid = sid or paths.try_or(lambda: (roster.by_id(roster.fast_load(), pid) or {}).get('sid'), None, roster.LOAD_ERRORS)
            cur_steps = agy_activity(pid, cur_sid).get('steps') or []; new_s = [x for x in cur_steps if x not in seen_steps]
            if new_s:
                sys.stdout.write('\r\033[K')
                for x in new_s: print('  ' + x); seen_steps.append(x)
                seen_steps = seen_steps[-20:]
            st_w = cached_state(pid); sec = int(max(0, time.time() - (_valid_ts(st_w.get('started_at')) or wait_t0))); mm, ss = sec // 60, sec % 60
            ph = str(st_w.get('note') or st_w.get('live_phase') or '执行中'); dur = ('%dm%02ds' % (mm, ss)) if mm else ('%ds' % ss)
            bar = ('⏳ 另一窗口已打开（%s），退出后自动接入 · Ctrl+C 返回' % dur if st_w.get('holder') == 'open' else '⏳ 正常干活中（已运行 %s · %s）· 结束自动切入对话 · Ctrl+C 返回说明屏' % (dur, ph))
            sys.stdout.write('\r\033[K  ' + render.fg('busy') + bar + render.RST); sys.stdout.flush()
            try: fcntl.flock(run_lock, fcntl.LOCK_EX | fcntl.LOCK_NB); break
            except OSError as e:
                if e.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR): raise
        print('\r\033[K\033[2J\033[H', end='', flush=True)
    finally:
        if tty_fd >= 0 and old_tc is not None: paths.silent(lambda: termios.tcsetattr(tty_fd, termios.TCSANOW, old_tc), termios.error)
def _wait_for_handover(pid: str, person: dict) -> str:
    from . import mail; mail.maybe_start(); last_kick, pending_in = time.monotonic(), [0]; hp0 = handover_progress(pid); last_step = hp0[:2] if hp0 else None
    print('「%s」正在交接（%s），下面是实时进度；不会打断后台对账，按 Ctrl+C 随时回说明屏，交接完自动打开 Agy 界面。' % (roster.title(person), ('%d/%d %s' % (hp0[0], hp0[1], hp0[2])) if hp0 else '交接中'), flush=True)
    print('（如确需强行打断交接进入对话，可在终端运行：superclaude agy-open %s --force）' % pid, flush=True); pump = _tail_init_and_pump(paths.agy_state_dir(pid) / 'turns.log', 30)
    while True:
        time.sleep(LOCK_POLL_INTERVAL)
        if time.monotonic() - last_kick >= 2.0: last_kick = time.monotonic(); mail.maybe_start()
        pump(); st = read_state(pid)
        if st.get('paused') or st.get('last_state') in ('quota', 'error'): print('\n交接已停在异常状态（%s），先打开 Agy 界面供你查看……' % str(st.get('last_error') or st.get('last_state') or '暂停'), flush=True); return 'interrupted'
        hp = handover_progress(pid, st=st)
        if hp is None:
            h_at = _valid_ts(st.get('handover_at'))
            if h_at is not None and time.time() - h_at > HANDOVER_MAX_AGE: print('\n交接已超过时限，正在打开 Agy 界面……', flush=True); return 'expired'
            print('\n交接已完成，正在打开 Agy 界面……', flush=True); return 'done'
        if hp[:2] != last_step: last_step = hp[:2]; print('\n[交接进度 %d/%d · %s]' % (hp[0], hp[1], hp[2]), flush=True)
        _drain_wait_keypress('⏳ 正在后台交接（%d/%d %s），跑完自动进入对话；按 Ctrl+C 可返回说明屏。' % (hp[0], hp[1], hp[2]), pending_in)
def _agy_transcript_idle(sid: str, now_ts: float, min_idle: float) -> bool:
    if not roster.is_sid(sid): return False
    p = paths.agy_brain_dir() / sid / '.system_generated' / 'logs' / 'transcript.jsonl'
    try:
        with open(str(p), 'rb') as f:
            st1 = os.fstat(f.fileno())
            if now_ts - st1.st_mtime < min_idle: return False
            end, parsed = st1.st_size, None
            for limit in (64 * 1024, 512 * 1024):
                start = max(0, end - limit); f.seek(start - 1 if start > 0 else 0); drop = (f.read(1) != b'\n') if start > 0 else False
                lines = f.read(end - start).decode('utf-8', errors='replace').splitlines(); non_empty = [ln.strip() for ln in (lines[1:] if drop else lines) if ln.strip()]
                if non_empty:
                    try: rec = json.loads(non_empty[-1]); parsed = rec if isinstance(rec, dict) else False; break
                    except (ValueError, RecursionError): pass
        st2 = p.stat()
    except OSError: return False
    return (st2.st_mtime_ns == st1.st_mtime_ns and st2.st_size == st1.st_size and (now_ts - st2.st_mtime) >= min_idle
            and isinstance(parsed, dict) and parsed.get('type') == 'PLANNER_RESPONSE' and parsed.get('status') == 'DONE' and not parsed.get('tool_calls'))
def _cmd_has_conv(tokens: list, sid: str) -> bool: eq = '--conversation=' + sid; return any(tok == eq or (tok == '--conversation' and i + 1 < len(tokens) and tokens[i + 1] == sid) for i, tok in enumerate(tokens))
def try_release_idle_open(person: dict, st: dict, now: Optional[float] = None, tabs_cache: Optional[dict] = None, proc_cache: Optional[list] = None, min_idle: float = IDLE_OPEN_RELEASE_SECONDS, reason: str = 'mail') -> bool:
    if not isinstance(person, dict) or not isinstance(st, dict): return False
    pid, sid, open_pid, sess = person.get('id'), person.get('sid'), st.get('pid'), st.get('zellij_session')
    if (not isinstance(pid, str) or not pid or person.get('role') == 'helper' or not roster.is_sid(sid) or st.get('holder') != 'open' or isinstance(open_pid, bool) or not isinstance(open_pid, int)
            or open_pid <= 1 or open_pid == os.getpid() or not isinstance(sess, str) or not sess.strip()): return False
    now_ts, started_at, last_rel = (time.time() if now is None else float(now)), _valid_ts(st.get('started_at')), _valid_ts(st.get('auto_release_at'))
    if started_at is None or (now_ts - started_at) < min_idle: return False
    if st.get('auto_release_pid') == open_pid and last_rel is not None and 0 <= (now_ts - last_rel) < AUTO_RELEASE_COOLDOWN: return False
    if not _agy_transcript_idle(sid, now_ts, min_idle): return False
    if tabs_cache is not None and sess in tabs_cache: tabs = tabs_cache[sess]
    else:
        tabs = ext.tabs_in_session(sess)
        if tabs_cache is not None: tabs_cache[sess] = tabs
    if not tabs: return False
    tab_names, active_names = {n for n, _, _ in tabs}, {n for n, act, _ in tabs if act}
    if pid not in tab_names or not active_names or pid in active_names: return False
    if proc_cache is not None and proc_cache: procs = proc_cache[0]
    else:
        procs = ext.proc_table()
        if proc_cache is not None: proc_cache.append(procs)
    if not procs: return False
    open_row = next((row for row in procs if row[0] == open_pid), None)
    if open_row is None: return False
    otoks = open_row[2].split()
    if not any(otoks[i:i + 2] == ['agy-open', pid] for i in range(len(otoks) - 1)): return False
    agy_children = [c_pid for c_pid, c_ppid, c_cmd in procs if c_ppid == open_pid and _cmd_has_conv(c_cmd.split(), sid)]
    if len(agy_children) != 1 or any(ppid == agy_children[0] for _, ppid, _ in procs): return False
    marked = [False]
    def _mark(cur_st):
        if cur_st.get('holder') == 'open' and cur_st.get('pid') == open_pid: cur_st.update(auto_release_pid=open_pid, auto_release_at=now_ts, auto_release_reason=reason); marked[0] = True
    mutate_state(pid, _mark)
    if not marked[0]: return False
    if ext.terminate_pid(agy_children[0]): return True
    mutate_state(pid, lambda s: s.update(auto_release_pid=0, auto_release_at=0.0) if s.get('auto_release_pid') == open_pid else None); return False
def _load_open_person(pid: str):
    try: doc = roster.load()
    except roster.LOAD_ERRORS as e: return None, None, _refuse_open(pid, str(e))
    person = roster.by_id(doc, pid)
    if not person: print('花名册里没有编号「%s」。' % pid); return None, None, OPEN_REFUSED
    if person.get('role') == 'helper': return None, None, _refuse_open(pid, '这是外包 Agent，请走任务栏外包入口或 superclaude assist。')
    if person.get('engine') != 'Agy': return None, None, _refuse_open(pid, '这个人现在不在 Agy 上。')
    return doc, person, None
def open_interactive(pid: str, force: bool = False, wait: bool = False) -> int:
    from . import handoff, mail
    try: doc0 = roster.load()
    except roster.LOAD_ERRORS as e: return _refuse_open(pid, str(e))
    p0 = roster.by_id(doc0, pid)
    if p0 and p0.get('role') != 'helper' and roster.target_engine(doc0, p0) == 'Agy' and p0.get('engine') != 'Agy':
        st_a, why_a = align_person(pid)
        if st_a in ('skip', 'fail'): return _refuse_open(pid, '暂无法切到 Agy：%s' % why_a)
    doc, person, err_rc = _load_open_person(pid)
    if err_rc is not None: return err_rc
    st_pre = read_state(pid); hp_pre, waited_handover = handover_progress(pid, st=st_pre), False
    if hp_pre is not None and not force and not st_pre.get('paused') and st_pre.get('last_state') not in ('quota', 'error'):
        if not wait: return _refuse_open(pid, '「%s」正在交接（%d/%d %s），请稍等完成后进入，或加 --force 强行进入。' % (roster.title(person), hp_pre[0], hp_pre[1], hp_pre[2]))
        try: _wait_for_handover(pid, person); waited_handover = True
        except KeyboardInterrupt: return 0
        doc, person, err_rc = _load_open_person(pid)
        if err_rc is not None: return err_rc
    lp = _lock_path(pid); lp.parent.mkdir(parents=True, exist_ok=True)
    with open(str(lp), 'a') as run_lock:
        waited = waited_handover
        if not _try_flock_once(run_lock):
            waited = True
            if not wait: return _refuse_open(pid, '「%s」正在跑后台轮转，等这一轮结束再按回车进入交互。' % roster.title(person))
            try: _wait_for_run_lock(pid, person, run_lock)
            except KeyboardInterrupt: return 0
            doc, person, err_rc = _load_open_person(pid)
            if err_rc is not None: return err_rc
        if person.get('sid') and not force:
            give_up, told = time.monotonic() + (ACTIVE_GRACE if waited else 0), False
            try:
                while True:
                    convs = ext.agy_active_conversations()
                    if (convs is not None and person['sid'].lower() not in convs) or time.monotonic() >= give_up: break
                    if not told: print('这一轮跑完了，等 Agy 把会话收尾，马上打开界面……', flush=True); told = True
                    time.sleep(ACTIVE_RETRY_INTERVAL)
            except KeyboardInterrupt:
                if not waited: raise
                return 0
            if convs is None or person['sid'].lower() in convs: return _refuse_open(pid, '这个会话正在别处打开着，先关掉那边再按回车。' if convs is not None else '查不准这个会话是不是在别处开着，先不打开；确定没在别处开着就运行 superclaude agy-open %s --force' % pid)
        st_open = read_state(pid); unsure = bool(st_open.get('paused') and st_open.get('last_error') == SWITCHBACK_UNSURE); note = '切回 Claude 结果不明，先核对花名册，再按 T 或 superclaude 重连 %s。' % pid if unsure else ''
        if note and not sys.stdout.isatty(): print(note)
        pane_sess = (os.environ.get('ZELLIJ_SESSION_NAME') or '') if os.environ.get('COMPANY_PANE_PID') == pid else ''
        update_state(pid, holder='open', pid=os.getpid(), started_at=time.time(), open_note=note, turn_kind='', live_phase='', zellij_session=pane_sess, auto_release_pid=0, auto_release_at=0.0, auto_release_reason='')
        inter_rc = None
        try:
            cwd = write_agents_md(doc, person).parent; use_model = agy.resolve_model(person.get('model'), roster.planned_agy_model(doc, person)); sid = person.get('sid')
            if not sid:
                pending_first = mail.pending_mails(pid); h_pair = pending_first[0] if pending_first and pending_first[0][1].get('kind') in ('handover', 'handoff') else None; got_sid, got_text, init_res = [None], [False], {}
                if h_pair: print('正在跑交接第一轮（读岗位文件、写接手清单），跑完自动打开 Agy 界面（退出 Agy 后自动回到这里）', flush=True); _append_turn_log(pid, '\n=== [%s] 收信（来自 %s）===\n%s\n' % (
                        time.strftime('%m-%d %H:%M:%S', time.localtime()), h_pair[1].get('from', ''), h_pair[1].get('text', '')))
                def _print_summary(raw_txt: str):
                    s = ' '.join(raw_txt.split())
                    if s: print('  ' + (s[:100] + ('…' if len(s) > 100 else '')), flush=True)
                def grab(line: str):
                    ev = _parse_ev(line)
                    if not ev: return
                    cid = ev.get('conversation_id') or (ev.get('result') or {}).get('conversation_id')
                    if roster.is_sid(cid): got_sid[0] = cid
                    if ev.get('event') == 'step_update':
                        su = ev.get('step_update') or {}; delta = su.get('text_delta')
                        if isinstance(delta, str) and delta:
                            got_text[0] = True
                            if h_pair: _append_turn_log(pid, delta); _print_summary(delta)
                        elif h_pair:
                            lbl = str(su.get('tool_name') or su.get('summary') or '').strip()
                            if lbl: _print_summary(lbl)
                    elif ev.get('event') == 'result' and isinstance(ev.get('result'), dict): init_res.update(ev['result'])
                init_prompt = str(h_pair[1].get('text') or '') if h_pair else '开工报到：先读 AGENTS.md 和岗位文件，用一句话确认就绪。'
                try: rc_init, to_init, _ = ext.agy_stream_turn(init_prompt, cwd, use_model, TURN_TIMEOUT if h_pair else 120, on_line=grab)
                except KeyboardInterrupt:
                    if h_pair:
                        if got_sid[0]: roster.update(lambda d: roster.set_agy_sid(d, pid, got_sid[0]))
                        return 0
                    raise
                if h_pair:
                    resp = init_res.get('response') if isinstance(init_res.get('response'), str) else ''
                    if resp.strip() and not got_text[0]: _append_turn_log(pid, resp); _print_summary(resp)
                    _append_turn_log(pid, '\n--- 结果 status=%s rc=%d ---\n' % (init_res.get('status'), rc_init))
                sid = got_sid[0]
                if not sid: return _refuse_open(pid, '未能初始化 Agy 会话 ID。')
                roster.update(lambda d: roster.set_agy_sid(d, pid, sid))
                if h_pair and rc_init == 0 and not to_init and init_res.get('status') == 'SUCCESS' and not (init_res.get('denied_actions') or []):
                    if mail.move_mail(h_pair[0], 'done'):
                        if read_state(pid).get('handover_stage') == 'wait_turn': start_reconcile(pid)
                        elif h_pair[1].get('from') == '系统交接': update_state(pid, handover_at=0.0)
                update_state(pid, started_at=time.time())
            inter_rc = paths.try_or(lambda: ext.agy_interactive(cwd, use_model, sid), 0, KeyboardInterrupt)
            if inter_rc in (-signal.SIGINT, 130): inter_rc = 0
            st_after = read_state(pid); rel_at = _valid_ts(st_after.get('auto_release_at')); was_auto_rel = (st_after.get('auto_release_pid') == os.getpid() and (inter_rc in (-signal.SIGTERM, 143)
                                 or (inter_rc == 0 and rel_at is not None and 0 <= (time.time() - rel_at) <= 30.0)))
            if was_auto_rel:
                inter_rc = 0; base_rel_note = AUTO_HIBERNATE_NOTE if st_after.get('auto_release_reason') == 'hibernate' else AUTO_RELEASE_NOTE; update_state(pid, open_note=(note + '\n' + base_rel_note) if note else base_rel_note)
            if inter_rc != 0:
                prev_err = str(st_open.get('last_error') or '').strip(); why_tail = '；此前状态：%s' % prev_err if prev_err else '，可能会话已不存在或 Agy 启动异常'
                fail_note = ((note + '\n') if note else '') + ('Agy 交互界面异常退出（退出码 %d%s）。' % (inter_rc, why_tail)); print(fail_note); update_state(pid, open_note=fail_note)
            return inter_rc
        finally:
            after = read_state(pid); end_kw = {'last_turn_at': time.time(), 'last_turn_sid': locals().get('sid') or ''} if inter_rc is not None else {}
            base_clr = dict(holder='', turn_kind='', live_phase='', zellij_session='', auto_release_pid=0, auto_release_at=0.0, auto_release_reason='')
            if inter_rc == 0 and not unsure:
                if (after.get('last_state') == 'quota' or after.get('quota_reset') is not None) and not _release_quota_mails(pid, old_reset=after.get('quota_reset')):
                    q_err = (after.get('last_error') or '额度用完') if after.get('last_state') == 'quota' else '额度用完'
                    update_state(pid, failures=0, paused=False, pause_alerted=False, last_state='quota', last_error=q_err, **base_clr, **end_kw)
                else: update_state(pid, failures=0, paused=False, pause_alerted=False, last_state='ok', last_error='', quota_reset=None, quota_bucket='', **base_clr, **end_kw)
            else: update_state(pid, **base_clr, **end_kw)
            if inter_rc == 0:
                try:
                    doc_a = roster.load(); p_a = roster.by_id(doc_a, pid)
                    if p_a and roster.target_engine(doc_a, p_a) != p_a.get('engine', 'Claude'):
                        if not unsure: align_person(pid, from_run_loop=True)
                    elif after.get('handoff_after_turn') and p_a and handoff.run(pid, force=True, from_run_loop=True)[0] == 0: update_state(pid, handoff_after_turn=False)
                except Exception: pass
            fcntl.flock(run_lock, fcntl.LOCK_UN); mail.maybe_start()
def _fmt_handover_short(hp: tuple) -> str:
    step, total, _, sec = hp; filled = max(0, min(total, int(step))); return '%s %d/%d %s' % ('▰' * filled + '▱' * max(0, int(total) - filled), step, total, ('%ds' % sec) if sec < 60 else ('%dm' % (sec // 60)))
def _busy_label(st: dict, now_ts: float) -> str:
    if st.get('holder') != 'run': return '在忙'
    started = _valid_ts(st.get('started_at')) or 0.0; note = str(st.get('note') or '').strip(); note_at = _valid_ts(st.get('note_at')) or 0.0
    tag = note if (note and note_at >= started) else str(st.get('live_phase') or '').strip()
    if not tag: return '在忙'
    mins = int((now_ts - started) // 60) if (started > 0 and now_ts - started >= 60) else 0; return ('在忙·%s %dm' % (tag, mins)) if mins > 0 else ('在忙·%s' % tag)
def status_of(person: dict, report) -> tuple:
    pid, busy = person['id'], is_busy(person['id']); raw_st = paths.cached_json(_state_path(pid)); st = dict(raw_st) if isinstance(raw_st, dict) else {}; now_ts = time.time(); hp = handover_progress(pid, now=now_ts, st=st)
    if busy:
        tk = str(st.get('turn_kind') or '')
        if st.get('holder') == 'run' and tk and tk not in HANDOVER_TURN_KINDS: return 'busy', _busy_label(st, now_ts)
        return ('busy', _fmt_handover_short(hp)) if hp else ('busy', _busy_label(st, now_ts))
    if st.get('paused') and st.get('last_error') in (SWITCHBACK_UNSURE, DECIDE_DENIED): return 'hot', st['last_error']
    if st.get('paused') or int(st.get('failures') or 0) >= 2: return 'hot', '连续失败，等人看'
    if st.get('last_state') == 'quota':
        rst = st.get('quota_reset')
        try:
            rst_f = float(rst) if rst else 0.0
            if rst and now_ts <= rst_f and quota_hold(st, min(now_ts, rst_f - 1e-6), pid=pid, person=person):
                now_tm, rst_tm = time.localtime(now_ts), time.localtime(rst_f); same_day = (rst_tm.tm_year, rst_tm.tm_yday) == (now_tm.tm_year, now_tm.tm_yday)
                return 'quota', '额度用完 ' + time.strftime('%H:%M' if same_day else '%m-%d %H:%M', rst_tm)
        except (TypeError, ValueError, OverflowError, OSError): pass
    if hp: return 'busy', _fmt_handover_short(hp)
    if st.get('last_state') == 'uncertain' and st.get('last_error'): return 'hot', str(st['last_error'])
    if st.get('last_state') == 'error' and str(st.get('last_error') or '').startswith(SKIPPED_BACK): return 'hot', ('没切回Claude·重连%s' if len(pid) <= 8 else '没切回·重连%s') % pid
    if st.get('last_state') in ('denied', 'error', 'throttled') and st.get('last_error'): return 'hot', str(st['last_error'])[:14]
    if now_ts < float(st.get('throttled_until') or 0): return 'hot', '互发过密，等人看'
    from . import status; return status.report_status(person, report, now_ts) or (('idle', '空闲') if person.get('sid') else ('none', '没有会话'))
