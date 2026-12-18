"""信箱与送达发动机：mail/<编号>/ 存取、superclaude tell、拍板回话投递、断轮收拾与巡查信。"""; import errno, fcntl, itertools, json, math, os, re, shlex, sys, time; from contextlib import contextmanager; from pathlib import Path
from typing import Optional; from . import ext, paths, roster; DELIVER_INTERVAL, PATROL_INTERVAL, URGENT_PATROL_INTERVAL, CONSOLE_ALIGN_INTERVAL = 10, 1800, 900, 60
SELF_MIN_DELAY, MAX_DELIVER_TRIES, DELIVER_GIVE_UP, SKIP_BACKOFF = 5, 3, 6 * 3600, 60; PAIR_WINDOW, PAIR_MAX_TURNS, RECHECK_AFTER = 300, 4, 60
RESIDUAL_KINDS = ('handover', 'handoff', 'denied_followup', 'patrol', 'crash_notice'); UNCERTAIN = '查不准活跃会话·暂不投递'; FOLLOWUP_DECIDE_SEP = '——以下为本轮需继续落实的拍板回话原文——'
PATROL_RULE_FILE = '/Users/username/agent-company-data/notes/zongkong/巡查/巡查规则.md'; _SEQ = itertools.count(1); _idx_err_at, _fail_cache = {}, [None, 0.0, 0, '']
def _atomic_json(path: Path, doc: dict) -> Path: roster._atomic_write(path, json.dumps(doc, ensure_ascii=False, indent=2) + '\n'); return path
def _pid_from_mail_path(src: Path) -> str: return src.parent.parent.name if src.parent.name in ('doing', 'done', 'failed') else src.parent.name
def mail_lock(pid: str): return paths.file_lock(paths.mail_dir(pid) / '.mail.lock')
def _done_refs_file(pid: str) -> Path: return paths.cache_dir() / ('mail-done-refs-%s.json' % pid)
def _failed_log() -> Path: return paths.cache_dir() / 'mail-failed.log'
def _append_failed_log(line: str) -> None:
    log_p = _failed_log()
    try:
        log_p.parent.mkdir(parents=True, exist_ok=True)
        with open(str(log_p), 'a', encoding='utf-8') as f: f.write(line)
    except OSError: pass
def _log_throttled(base_path: Path, text: str, now: float) -> None:
    key, stamp_p = str(base_path), base_path.with_suffix('.err')
    if 0 <= now - _idx_err_at.get(key, float('-inf')) < SKIP_BACKOFF or paths.stamp_fresh(stamp_p, now, SKIP_BACKOFF): return
    _idx_err_at[key] = now; paths.silent(lambda: paths.touch_stamp(stamp_p, now)); _append_failed_log('[%s] %s\n' % (time.strftime('%m-%d %H:%M:%S', time.localtime(now)), text))
def _log_idx_error(idx_path: Path, pid: str, action: str, err: Exception, now: float) -> None: _log_throttled(idx_path, '%s 拍板去重索引%s：%s' % (pid, action, err), now)
def _log_bad_mail(pid: str, reason: str, failed_path: Path) -> None: _append_failed_log('[%s] %s 坏信件已归入 failed/：%s — 原信：%s\n' % (time.strftime('%m-%d %H:%M:%S'), pid, reason, failed_path))
def _log_mail_failure(person: dict, reason: str, failed_path, now: float, filed: str = '送信失败已归入 failed/') -> None:
    _append_failed_log('[%s] %s（%s）%s：%s — 原信：%s\n' % ( time.strftime('%m-%d %H:%M:%S', time.localtime(now)), roster.title(person), person['id'], filed, reason, failed_path))
def failed_notice() -> str:
    root, now_m = paths.mail_dir('_').parent, time.monotonic()
    try:
        r_st = root.stat(); f_log_mt = paths.try_or(lambda: _failed_log().stat().st_mtime_ns, 0, OSError); fast_k = (str(root), r_st.st_mtime_ns, f_log_mt)
        if _fail_cache[0] and _fail_cache[0][:3] == fast_k and _fail_cache[2] > 8 and 0 <= now_m - _fail_cache[1] < 0.5: return _fail_cache[3]
        f_dirs, n_sub = [], 0
        with os.scandir(str(root)) as it:
            for e in it:
                if e.is_dir(follow_symlinks=False):
                    n_sub += 1; fp = os.path.join(e.path, 'failed')
                    try: fst = os.stat(fp); f_dirs.append((fp, fst.st_mtime_ns))
                    except OSError: pass
        f_dirs.sort(); sig = (*fast_k, tuple(f_dirs))
        if _fail_cache[0] == sig: _fail_cache[1], _fail_cache[2] = now_m, n_sub; return _fail_cache[3]
        n = sum(1 for fp, _ in f_dirs for de in os.scandir(fp) if de.name.endswith('.json') and de.is_file())
    except OSError: return ''
    msg = '有 %d 封信没送出去，见 %s' % (n, _failed_log()) if n else ''; _fail_cache[:] = [sig, now_m, n_sub, msg]; return msg
def _collect_decision_refs(m, refs: dict, allow_unversioned: bool) -> bool:
    if not isinstance(m, dict) or m.get('superseded') or not isinstance(m.get('ref'), (list, tuple)): return False
    changed, rt = False, (m.get('ref_ts') if isinstance(m.get('ref_ts'), dict) else {})
    for r in m['ref']:
        try: t_val = float(rt[r])
        except (KeyError, TypeError, ValueError):
            if not allow_unversioned: continue
            t_val = float('inf')
        if t_val > refs.get(r, float('-inf')): refs[r], changed = t_val, True
    return changed
def _move_unlocked(src: Path, sub: str) -> Optional[Path]:
    base = src.parent.parent if src.parent.name in ('doing', 'done', 'failed') else src.parent; dst_dir = (base / sub) if sub else base
    try: dst_dir.mkdir(parents=True, exist_ok=True); dst = dst_dir / src.name; os.replace(str(src), str(dst)); return dst
    except OSError: return None
def _pending_unlocked(pid: str, due_before: Optional[float] = None, quarantine: bool = False) -> list:
    d = paths.mail_dir(pid)
    if not d.is_dir(): return []
    out = []
    for f in sorted(d.glob('*.json'), key=lambda p: p.name):
        try: raw = f.read_text(encoding='utf-8')
        except OSError: continue
        try:
            doc = json.loads(raw)
            if not isinstance(doc, dict): raise ValueError('信件 JSON 不是对象')
            due = float(doc.get('due') or 0)
            if not math.isfinite(due): raise ValueError('信件 due 不是有限数字')
        except (ValueError, TypeError) as e:
            if quarantine: _log_bad_mail(pid, str(e), _move_unlocked(f, 'failed') or f)
            continue
        if due_before is None or due <= due_before: out.append((f, doc))
    out.sort(key=lambda pair: (float(pair[1].get('due') or 0), pair[0].name)); return out
def pending_mails(pid: str, due_before: Optional[float] = None) -> list:
    if not paths.mail_dir(pid).is_dir(): return []
    with mail_lock(pid): return _pending_unlocked(pid, due_before=due_before, quarantine=True)
def _new_stamp(due: float) -> str: return '%013d-%d-%d.json' % (max(0, int(due * 1000)), os.getpid(), next(_SEQ))
def enqueue(pid: str, text: str, sender='老板', sender_id=None, delay_min=0, kind='mail', ref=None, ref_ts=None, now=None, prepend=False, followup=False, extra=None) -> Path:
    delay_val = float(delay_min)
    if not math.isfinite(delay_val) or delay_val < 0: raise ValueError('delay_min 必须是有限非负数')
    now = time.time() if now is None else float(now); due, d = now + delay_val * 60.0, paths.mail_dir(pid)
    with mail_lock(pid):
        for sub in ('doing', 'done', 'failed'): (d / sub).mkdir(parents=True, exist_ok=True)
        if prepend:
            existing = _pending_unlocked(pid)
            if existing: due = min(due, float(existing[0][1].get('due') or due) - 0.001)
        doc = {'from': sender, 'from_id': sender_id, 'sent_at': now, 'due': due, 'text': text, 'kind': kind}
        if ref is not None: doc['ref'] = ref
        if ref_ts is not None: doc['ref_ts'] = ref_ts
        if followup: doc['followup'] = True
        if isinstance(extra, dict): doc.update(extra)
        return _atomic_json(d / _new_stamp(due), doc)
def purge_residual(pid: str, keep: Optional[Path] = None) -> int:
    removed = 0
    with mail_lock(pid):
        for f, doc in _pending_unlocked(pid):
            if (keep is None or f.name != keep.name) and doc.get('kind') in RESIDUAL_KINDS:
                try: f.unlink(); removed += 1
                except OSError: pass
    return removed
def move_mail(src: Path, sub: str) -> Optional[Path]:
    with mail_lock(_pid_from_mail_path(src)): return _move_unlocked(src, sub)
def _resolve_target(doc, spec, caller):
    spec = (spec or '').strip()
    if not spec: return None
    parts = re.split('[/／]', spec, 1)
    if len(parts) == 2: return roster.find(doc, parts[0].strip(), parts[1].strip())
    dept = (caller or {}).get('dept', ''); return (roster.find(doc, dept, spec) if dept else None) or roster.by_id(doc, spec) or next( (p for p in doc['people'] if not p.get('dept') and p['name'] == spec), None)
def _check_pair_throttled(caller_id: str, target_id: str, now: float) -> bool:
    lock_p, data_p = paths.cache_dir() / 'mail-pair-rate.lock', paths.cache_dir() / 'mail-pair-rate.json'; lock_p.parent.mkdir(parents=True, exist_ok=True)
    with open(str(lock_p), 'a') as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try: doc = json.loads(data_p.read_text(encoding='utf-8')); doc = doc if isinstance(doc, dict) else {}
        except (OSError, ValueError): doc = {}
        key = '::'.join(sorted([caller_id, target_id])); hist = [float(x) for x in (doc.get(key) or ()) if isinstance(x, (int, float)) and 0 <= now - float(x) <= PAIR_WINDOW]
        hist.append(now); doc[key] = hist; _atomic_json(data_p, doc); return len(hist) > PAIR_MAX_TURNS
def tell(spec: str, text: str, delay_min: float = 0, now=None) -> tuple:
    now = time.time() if now is None else float(now)
    if not text or not text.strip(): return 2, '用法错：发送内容不能为空'
    try: delay_val = float(delay_min)
    except (TypeError, ValueError): return 2, '用法错：--in 分钟数格式不对'
    if not math.isfinite(delay_val) or delay_val < 0: return 2, '用法错：--in 分钟数必须是有限非负数'
    try: doc = roster.load()
    except roster.LOAD_ERRORS as e: return 1, str(e)
    me = roster.caller_sid(); caller = roster.by_sid(doc, me) if me else None
    if me and not caller:
        gone = doc.get('archived', []); old = next((p for p in doc['people'] + gone if me in (p.get('old_sids') or ()) or p.get('sid') == me), None)
        if old: return 1, '这个会话是「%s」%s，不能再以它的名义发信。' % (roster.title(old), '已收工的会话' if old in gone else '换班前的旧会话')
    target = _resolve_target(doc, spec, caller)
    if not target: return 1, '花名册里找不到「%s」（写编号或 部门/名字）' % spec
    if target.get('role') == 'helper': return 1, '「%s」是外包 Agent，请用 superclaude assist' % roster.title(target)
    if caller and caller['id'] == target['id'] and delay_val < SELF_MIN_DELAY: return 2, '给自己发信必须带 --in <分钟> 且至少 %d 分钟（防死循环）' % SELF_MIN_DELAY
    throttled = bool(caller and caller['id'] != target['id'] and delay_val < SELF_MIN_DELAY and caller.get('engine') == 'Agy' and target.get('engine') == 'Agy' and _check_pair_throttled(caller['id'], target['id'], now))
    who = roster.title(caller) if caller else ('未知会话（%s）' % me[:8] if me else '老板'); body = '【来自 %s · %s】\n%s' % (who, time.strftime('%m-%d %H:%M', time.localtime(now)), text.strip())
    enqueue(target['id'], body, sender=who, sender_id=caller['id'] if caller else None, delay_min=PAIR_WINDOW / 60.0 if throttled else delay_val, now=now)
    if throttled:
        from . import agyrun; agyrun.update_state(target['id'], throttled_until=now + PAIR_WINDOW); return 0, '已投进「%s」信箱（两个 agy 会话短时间互发超过 %d 次：这封推后 %d 分钟再送，已标等人看）。' % ( roster.title(target), PAIR_MAX_TURNS, PAIR_WINDOW // 60)
    if delay_val == 0: maybe_start(now)
    return 0, '已投进「%s」信箱%s。' % (roster.title(target), '（%g 分钟后送达）' % delay_val if delay_val > 0 else '（已排队送达）')
def parse_tell_args(args) -> tuple:
    delay, rest = 0.0, list(args)
    if '--in' in rest:
        i = rest.index('--in')
        if i + 1 >= len(rest): raise ValueError('缺分钟数')
        try: delay = float(rest[i + 1])
        except ValueError as e: raise ValueError('分钟数格式不对') from e
        if not math.isfinite(delay) or delay < 0: raise ValueError('分钟数必须是有限非负数')
        del rest[i:i + 2]
    if len(rest) != 2: raise ValueError('参数个数不对')
    return rest[0], rest[1], delay
def _reap_crashed_turns(doc, now):
    from . import agyrun
    for p in doc.get('people', ()):
        if p.get('role') == 'helper': continue
        doing = paths.mail_dir(p['id']) / 'doing'
        if not doing.is_dir(): continue
        stuck = sorted(doing.glob('*.json'))
        if stuck and p.get('engine') != 'Agy':
            for f in stuck:
                try: raw = f.read_text(encoding='utf-8')
                except OSError: move_mail(f, ''); continue
                try:
                    m = json.loads(raw)
                    if not isinstance(m, dict): raise ValueError('信件 JSON 不是对象')
                    if m.get('kind') in RESIDUAL_KINDS:
                        try: f.unlink()
                        except OSError as e: _log_mail_failure(p, str(e), f, now, filed='agy 残信删不掉、留在 doing/')
                        continue
                    if 'first_try' not in m: m['first_try'] = now; _atomic_json(f, m)
                    if now - float(m['first_try']) > DELIVER_GIVE_UP:
                        dst = move_mail(f, 'failed') or f
                        if isinstance(m.get('ref'), (list, tuple)) and m['ref']: agyrun.mark_decision_refs(m['ref'], delivered=False, failed=True, ref_ts=m.get('ref_ts'))
                        _log_mail_failure(p, '超过 6 小时还没送进去：送信进程反复半路断掉', dst, now); continue
                except (ValueError, TypeError) as e: _log_mail_failure(p, '坏信件：%s' % e, move_mail(f, 'failed') or f, now); continue
                except OSError: pass
                move_mail(f, '')
            continue
        if not stuck: continue
        lp = agyrun._lock_path(p['id'])
        try: lp.parent.mkdir(parents=True, exist_ok=True); rf = open(str(lp), 'a')
        except OSError: continue
        try:
            try: fcntl.flock(rf, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError: continue
            stuck = sorted(doing.glob('*.json'))
            if not stuck: continue
            non_crash_paths = []
            for f in stuck:
                m = paths.try_or(lambda: json.loads(f.read_text(encoding='utf-8')), {}, (OSError, ValueError)); m = m if isinstance(m, dict) else {}; dst = move_mail(f, 'failed') or f
                if isinstance(m.get('ref'), (list, tuple)) and m['ref']: agyrun.mark_decision_refs(m['ref'], delivered=False, failed=True, ref_ts=m.get('ref_ts'))
                _log_mail_failure(p, 'agy 上一轮异常中断', dst, now)
                if m.get('kind') != 'crash_notice': non_crash_paths.append(dst)
            def inc_crash(st): fails = int(st.get('failures') or 0) + 1; st.update(failures=fails, paused=(fails >= 2), last_state='error', last_error='上一轮异常中断', holder='', turn_kind='', live_phase='')
            st_now = agyrun.mutate_state(p['id'], inc_crash)
            if st_now.get('paused'): agyrun.notify_pause(p, '上一轮异常中断', now)
            elif non_crash_paths and not any(m.get('kind') == 'crash_notice' for _, m in pending_mails(p['id'])): enqueue(p['id'], '【系统提醒】上一轮中途异常中断了（原信保存在 %s）。请先读原信并核对岗位文件、代码与汇报已做到哪一步，不要重复执行有副作用的动作。'
                        % '、'.join(str(x) for x in non_crash_paths), sender='系统', kind='crash_notice', now=now)
        finally: paths.silent(lambda: fcntl.flock(rf, fcntl.LOCK_UN)); rf.close()
def _ref_stale(item_id, recorded_ts) -> bool:
    if recorded_ts is None: return False
    from . import decide
    try: item = decide._read(decide._item_path(item_id)); return True if item.get('state') == 'withdrawn' else (decide._ts(item.get('answer') or {}) > float(recorded_ts))
    except (decide.InputError, TypeError, ValueError): return False
def _ref_delivered(item_id) -> bool: from . import decide; return paths.try_or(lambda: bool(decide._read(decide._item_path(item_id)).get('delivered')), False, decide.InputError)
def _is_system_followup(m: dict) -> bool: return bool(isinstance(m, dict) and (m.get('followup') or m.get('kind') == 'denied_followup' or str(m.get('text') or '').lstrip().startswith('【系统自动补信】')))
def _strip_followup_decision(m: dict) -> None:
    txt = str(m.get('text') or '')
    if FOLLOWUP_DECIDE_SEP in txt: m['text'] = txt.split(FOLLOWUP_DECIDE_SEP, 1)[0].rstrip()
    m.pop('ref', None); m.pop('ref_ts', None)
def _drop_stale_pending_decisions(pid: str, ts_map: dict, person: Optional[dict] = None, now: Optional[float] = None) -> None:
    if not paths.mail_dir(pid).is_dir(): return
    now_ts, who = (time.time() if now is None else float(now)), (person or {'id': pid, 'name': pid})
    with mail_lock(pid):
        for f, m in _pending_unlocked(pid):
            rt = m.get('ref_ts')
            if not isinstance(rt, dict): continue
            stale = False
            for r, old_t in rt.items():
                try:
                    cur_t = ts_map.get(r)
                    if (cur_t is not None and cur_t > float(old_t)) or _ref_stale(r, old_t): stale = True; break
                except (TypeError, ValueError): pass
            if not stale: continue
            if _is_system_followup(m):
                _strip_followup_decision(m)
                try: _atomic_json(f, m)
                except OSError as e: _log_mail_failure(who, '拍板回话已改选或撤回（写盘失败：%s）' % e, f, now_ts, filed='补信剥离过期拍板原文写盘失败，仍留信箱')
                continue
            try: _atomic_json(f, dict(m, superseded=True))
            except OSError as e: _log_mail_failure(who, '拍板回话已改选或撤回（写 superseded 标记失败：%s）' % e, f, now_ts, filed='过期拍板信写 superseded 标记失败，仍留在信箱'); continue
            moved = _move_unlocked(f, 'done'); _log_mail_failure(who, '拍板回话已改选或撤回', moved or f, now_ts, filed='过期拍板信已挪进 done/' if (moved is not None and moved.parent.name == 'done') else '过期拍板信挪进 done/ 失败（已标 superseded，仍留在信箱）')
def _active_decision_refs(pid: str, now: Optional[float] = None, done_only: bool = False, pending_only: bool = False) -> dict:
    ts, refs = (time.time() if now is None else float(now)), {}
    if not done_only:
        for _, m in pending_mails(pid): _collect_decision_refs(m, refs, True)
        doing_d = paths.mail_dir(pid) / 'doing'
        for f in doing_d.glob('*.json') if doing_d.is_dir() else (): paths.silent(lambda: _collect_decision_refs(json.loads(f.read_text(encoding='utf-8')), refs, False), (OSError, ValueError))
        if pending_only: return refs
    done_d = paths.mail_dir(pid) / 'done'
    if done_d.is_dir():
        idx_path = _done_refs_file(pid)
        try: cur_files = {f.name: f for f in done_d.glob('*.json')}
        except OSError as e: _log_idx_error(idx_path, pid, '扫描 done/ 失败', e, ts); cur_files = {}
        old_files = {} if not idx_path.exists() else None
        if old_files is None:
            try: raw_files = json.loads(idx_path.read_text(encoding='utf-8'))['files']; old_files = {str(fn): {str(k): float(v) for k, v in mp.items()} for fn, mp in raw_files.items()}
            except (OSError, ValueError, TypeError, KeyError, AttributeError) as e: _log_idx_error(idx_path, pid, '读取失败', e, ts)
        dirty, new_files = (old_files is None or any(fn not in cur_files for fn in old_files)), {}
        for fn, fp in cur_files.items():
            if old_files is not None and fn in old_files: new_files[fn] = old_files[fn]; continue
            f_refs = {}
            try:
                raw = fp.read_text(encoding='utf-8')
                if '"ref"' in raw: _collect_decision_refs(json.loads(raw), f_refs, False)
                new_files[fn], dirty = f_refs, True
            except ValueError: new_files[fn], dirty = {}, True
            except OSError as e:
                if e.errno != errno.ENOENT: _log_idx_error(idx_path, pid, '读 done/%s 失败' % fn, e, ts)
        if dirty and (cur_files or old_files is None or old_files):
            try: _atomic_json(idx_path, {'files': new_files})
            except OSError as e: _log_idx_error(idx_path, pid, '写入失败', e, ts)
        for f_refs in new_files.values():
            for r, t_val in f_refs.items():
                if t_val > refs.get(r, float('-inf')): refs[r] = t_val
    return refs
def _queue_decision_replies(doc, now):
    from . import decide; by_pid, ts_map = {}, {}
    for item, path in decide._items(readonly=True):
        if item.get('answer'): ts_map[item['id']] = decide._ts(item['answer'])
        if item.get('state') == 'answered' and not item.get('delivered') and item.get('answer') and item.get('tries', 0) < decide.MAX_TRIES: by_pid.setdefault(item.get('pid'), []).append((item, path))
    for pid, pairs in by_pid.items():
        person = roster.by_id(doc, pid)
        if not person or person.get('archived'): continue
        if roster.target_engine(doc, person) == 'Agy' or person.get('engine') == 'Agy':
            _drop_stale_pending_decisions(pid, ts_map, person=person, now=now)
            if now - max(decide._ts(it['answer']) for it, _ in pairs) < decide.QUIET: continue
            queued_refs = _active_decision_refs(pid, now=now); fresh = [it for it, _ in pairs if decide._ts(it['answer']) > queued_refs.get(it['id'], float('-inf'))]
            if fresh: enqueue(pid, decide._delivery_text(fresh), sender='拍板页', kind='decide', ref=[i['id'] for i in fresh], ref_ts={i['id']: decide._ts(i['answer']) for i in fresh}, now=now)
def _maybe_patrol_console(doc, now):
    from . import agyrun, disk; zong = next((p for p in doc.get('people', ()) if p.get('role') == 'console'), None)
    if not zong: return
    want_zong = roster.target_engine(doc, zong)
    if want_zong == 'Agy' and zong.get('engine') != 'Agy':
        align_stamp = paths.cache_dir() / 'agy-console-align-at'
        if paths.stamp_fresh(align_stamp, now, CONSOLE_ALIGN_INTERVAL): return
        try: paths.touch_stamp(align_stamp, now)
        except OSError as e: _append_failed_log('[%s] 总裁办巡查写对齐戳失败：%s\n' % (time.strftime('%m-%d %H:%M:%S', time.localtime(now)), e))
        res_a, why_a = agyrun.align_person(zong['id'], now=now); skip_txt = '' if why_a == agyrun.GRACE_BUSY_SKIP else (why_a if res_a in ('skip', 'fail') else '')
        if agyrun.read_state(zong['id']).get('align_skip', '') != skip_txt:
            try: agyrun.update_state(zong['id'], align_skip=skip_txt)
            except OSError as e: _append_failed_log('[%s] 总裁办巡查写状态失败：%s\n' % (time.strftime('%m-%d %H:%M:%S', time.localtime(now)), e))
        return
    if zong.get('engine') != 'Agy' or want_zong != 'Agy' or agyrun.is_busy(zong['id']): return
    all_pending = pending_mails(zong['id'])
    if any(m.get('kind') == 'patrol' and '硬盘告急' in str(m.get('text') or '') for _, m in all_pending): return
    stamp_file, urgent_file = paths.cache_dir() / 'agy-patrol-at', paths.cache_dir() / 'agy-patrol-urgent.json'
    has_due = any(float(m.get('due') or 0) <= now or m.get('kind') == 'patrol' for _, m in all_pending); stamp_due = not paths.stamp_fresh(stamp_file, now, PATROL_INTERVAL)
    normal_due, cached = (not has_due and stamp_due), disk.read_cached(now=now)
    if not has_due and not stamp_due and bool(cached and not cached.get('stale')): info = cached
    else: info = paths.try_or(lambda: disk.reading(max_age=300, now=now), None, OSError)
    valid = bool(info and not info.get('stale')); urgent = bool(valid and info['avail'] < disk.URGENT_BYTES)
    if valid and not urgent:
        try: urgent_file.unlink(missing_ok=True)
        except OSError as e: _append_failed_log('[%s] 总裁办巡查清告急戳失败：%s\n' % (time.strftime('%m-%d %H:%M:%S', time.localtime(now)), e))
    if urgent:
        try:
            u_doc = json.loads(urgent_file.read_text(encoding='utf-8'))
            if abs(float(u_doc.get('disk_at')) - float(info['at'])) < 1e-6 or 0 <= now - float(u_doc.get('sent_at')) < URGENT_PATROL_INTERVAL: return
        except (OSError, ValueError, TypeError, AttributeError): pass
    elif not normal_due: return
    disk_line = ('硬盘读数：读数过期（暂无可用读数，本次测量失败）' if info is None else '硬盘读数：读数过期（上次 %s 量，超过 10 分钟未更新）' % time.strftime('%H:%M:%S', time.localtime(float(info['at']))) if info.get('stale') else '硬盘读数：' + disk.format_line(info))
    enqueue(zong['id'], '%s\n%s\n照 %s 做。' % ('【定时巡查 · 硬盘告急】' if urgent else '【定时巡查】', disk_line, PATROL_RULE_FILE), sender='系统巡查', kind='patrol', now=now, prepend=urgent); paths.touch_stamp(stamp_file, now)
    if urgent: _atomic_json(urgent_file, {'disk_at': float(info['at']), 'sent_at': now})
def deliver_tick(now=None) -> list:
    from . import agyrun, call, org, render, resume; now = time.time() if now is None else float(now); lock_path = paths.cache_dir() / 'mail-run.lock'; lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(lock_path), 'a') as lock:
        try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            if e.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK): return []
            raise
        agyrun.flush_pending_decision_marks()
        try: doc = roster.load()
        except roster.LOAD_ERRORS: return []
        _reap_crashed_turns(doc, now); _queue_decision_replies(doc, now)
        try: _maybe_patrol_console(doc, now)
        except OSError as e: _append_failed_log('[%s] 总裁办巡查异常：%s\n' % (time.strftime('%m-%d %H:%M:%S', time.localtime(now)), e))
        try: doc = roster.load()
        except roster.LOAD_ERRORS: return []
        convs_checked, active_convs, zellij_tabs_cache, proc_cache, claude_hot, actions = False, None, {}, [], None, []
        for p in roster.people(doc):
            if p.get('role') == 'helper': continue
            st_pre = {}
            if p.get('engine') == 'Agy':
                agyrun.advance_handover(p['id'], now=now); st_pre = agyrun.read_state(p['id'])
                if st_pre.get('last_state') == 'quota': agyrun.quota_hold(st_pre, now, pid=p['id'], person=p)
            due = pending_mails(p['id'], due_before=now)
            if not due:
                if p.get('engine') == 'Agy' and st_pre.get('holder') == 'open':
                    if agyrun.try_release_idle_open(p, st_pre, now=now, tabs_cache=zellij_tabs_cache, proc_cache=proc_cache, min_idle=agyrun.IDLE_OPEN_HIBERNATE_SECONDS, reason='hibernate'):
                        actions.append(('agy-hibernate-open', p['id']))
                continue
            skip_txt, did_align, want_eng = '', False, roster.target_engine(doc, p)
            if want_eng == 'Agy' and p.get('engine', 'Claude') != want_eng:
                did_align = True; res_a, why_a = agyrun.align_person(p['id'], now=now); skip_txt = '' if why_a == agyrun.GRACE_BUSY_SKIP else (why_a if res_a in ('skip', 'fail') else '')
            if agyrun.read_state(p['id']).get('align_skip', '') != skip_txt: paths.silent(lambda: agyrun.update_state(p['id'], align_skip=skip_txt))
            doc_cur = roster.load() if did_align else doc; cur = roster.by_id(doc_cur, p['id'])
            if not cur or roster.target_engine(doc_cur, cur) != cur.get('engine', 'Claude'): continue
            if cur.get('engine', 'Claude') == 'Agy':
                st_cur = agyrun.read_state(cur['id'])
                if agyrun.is_busy(cur['id']):
                    if (not st_cur.get('paused') and not agyrun.quota_hold(st_cur, now, pid=cur['id'], person=cur) and not (agyrun.is_reconcile_holding(st_cur, now) and not any(m.get('kind') == 'handover' for _, m in due))):
                        if agyrun.try_release_idle_open(cur, st_cur, now=now, tabs_cache=zellij_tabs_cache, proc_cache=proc_cache): actions.append(('agy-release-open', cur['id']))
                    continue
                if st_cur.get('paused') or agyrun.quota_hold(st_cur, now, pid=cur['id'], person=cur): continue
                if agyrun.is_reconcile_holding(st_cur, now) and not any(m.get('kind') == 'handover' for _, m in due): continue
                if cur.get('sid'):
                    if not convs_checked: convs_checked, active_convs = True, ext.agy_active_conversations()
                    if active_convs is None:
                        st_u = agyrun.read_state(cur['id'])
                        if (st_u.get('last_state'), st_u.get('last_error')) != ('uncertain', UNCERTAIN): paths.silent(lambda: agyrun.update_state(cur['id'], last_state='uncertain', last_error=UNCERTAIN, uncertain_at=now))
                        continue
                    if cur['sid'].lower() in active_convs: continue
                if ext.start_detached([sys.executable, str(paths.repo() / 'bin' / 'superclaude'), 'agy-run', cur['id']]): actions.append(('agy-run', cur['id']))
                else: agyrun.update_state(cur['id'], last_state='error', last_error='后台起 agy-run 失败'); actions.append(('agy-run-fail', cur['id']))
            else:
                if claude_hot is None:
                    lim = org.effective_limits(render.read_limits(), org.cached(), now); claude_hot = any(pct is not None and pct >= resume.HOT and not (rst and now >= rst) for pct, rst in (lim['five'], lim['week']))
                if claude_hot: continue
                moved_files, texts = [], []
                for f, m in due:
                    if m.get('kind') in RESIDUAL_KINDS: _log_mail_failure(cur, '信件类型 %s' % m['kind'], move_mail(f, 'done') or f, now, filed='agy 专用残信不送 Claude、已挪进 done/'); continue
                    if m.get('ref') and all(_ref_delivered(r) for r in m['ref']): move_mail(f, 'done'); continue
                    if isinstance(m.get('ref_ts'), dict) and any(_ref_stale(r, m['ref_ts'].get(r)) for r in (m.get('ref') or tuple(m['ref_ts']))):
                        if _is_system_followup(m):
                            _strip_followup_decision(m)
                            try: _atomic_json(f, m)
                            except OSError: continue
                        else: m['superseded'] = True; _atomic_json(f, m); move_mail(f, 'done'); continue
                    dst = move_mail(f, 'doing')
                    if dst: moved_files.append((dst, m)); texts.append(str(m.get('text') or ''))
                if not moved_files: continue
                res, detail = (call.restart_idle(cur, '\n\n---\n\n'.join(texts)) if cur.get('sid') else ('skip', '对方当前没有 Claude 会话 ID（不自动新建会话）'))
                if res in ('woke', 'copy'):
                    for dst, m in moved_files:
                        move_mail(dst, 'done')
                        if m.get('ref'): agyrun.mark_decision_refs(m['ref'], delivered=True, ref_ts=m.get('ref_ts'))
                    actions.append(('claude-deliver', cur['id']))
                else:
                    for_good = res == 'fail' or detail in call.GIVE_UP_SKIPS
                    for dst, m in moved_files:
                        m.setdefault('first_try', now)
                        if for_good: m['tries'] = int(m.get('tries') or 0) + 1
                        else: m['due'] = now + SKIP_BACKOFF
                        m['last_error'] = detail; _atomic_json(dst, m); too_long = now - float(m['first_try']) > DELIVER_GIVE_UP
                        if int(m.get('tries') or 0) >= MAX_DELIVER_TRIES or too_long:
                            f_dst = move_mail(dst, 'failed') or dst
                            if m.get('ref'): agyrun.mark_decision_refs(m['ref'], delivered=False, failed=True, ref_ts=m.get('ref_ts'))
                            _log_mail_failure(cur, ('超过 6 小时还没送进去：' if too_long else '') + detail, f_dst, now)
                        else: move_mail(dst, '')
        stuck = {p['id']: agyrun.read_state(p['id']) for p in roster.people(doc) if p.get('engine') == 'Agy'}; stuck = {pid: st for pid, st in stuck.items() if st.get('last_state') == 'uncertain'}
        recheck = [pid for pid, st in stuck.items() if now - float(st.get('uncertain_at') or 0) >= RECHECK_AFTER]
        if recheck and not convs_checked:
            active_convs = ext.agy_active_conversations()
            if active_convs is None:
                for pid in recheck: paths.silent(lambda: agyrun.update_state(pid, uncertain_at=now))
        if active_convs is not None:
            for pid in stuck: paths.silent(lambda: agyrun.mutate_state(pid, lambda st: st.update(last_state='', last_error='') if st.get('last_state') == 'uncertain' else None))
        return actions
def has_mail_work(now: float) -> bool:
    from . import agyrun
    if agyrun.pending_decision_marks_file().exists(): return True
    try: doc = roster.load()
    except roster.LOAD_ERRORS: return False
    if roster.uses_agy(doc): return True
    if not paths.mail_dir('_').parent.is_dir(): return False
    for p in roster.people(doc):
        if p.get('role') != 'helper':
            if _pending_unlocked(p['id'], due_before=now): return True
            doing = paths.mail_dir(p['id']) / 'doing'
            if doing.is_dir() and any(doing.glob('*.json')): return True
    return False
def maybe_start(now=None) -> bool:
    now = time.time() if now is None else float(now); lock, stamp = paths.cache_dir() / 'mail-start.lock', paths.cache_dir() / 'mail-at'
    try:
        if paths.stamp_fresh(stamp, now, DELIVER_INTERVAL): return False
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(str(lock), 'a') as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if paths.stamp_fresh(stamp, now, DELIVER_INTERVAL) or not has_mail_work(now): return False
            cmd = os.environ.get('COMPANY_MAIL_DELIVER'); argv = shlex.split(cmd) if cmd else [sys.executable, str(paths.repo() / 'bin' / 'superclaude'), 'mail-deliver']
            paths.touch_stamp(stamp, now); return bool(argv and ext.start_detached(argv))
    except (OSError, ValueError): return False
