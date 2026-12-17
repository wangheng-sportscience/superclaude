"""信箱与送达发动机：mail/<编号>/ 存取、superclaude tell、拍板回话投递、断轮收拾与巡查信。"""
import errno
import fcntl
import itertools
import json
import math
import os
import re
import shlex
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

from . import ext, paths, roster

DELIVER_INTERVAL = 10
PATROL_INTERVAL = 1800
URGENT_PATROL_INTERVAL = 900
CONSOLE_ALIGN_INTERVAL = 60
SELF_MIN_DELAY = 5
MAX_DELIVER_TRIES = 3
DELIVER_GIVE_UP = 6 * 3600
SKIP_BACKOFF = 60
PAIR_WINDOW = 300
PAIR_MAX_TURNS = 4
RESIDUAL_KINDS = ('handover', 'handoff', 'denied_followup', 'patrol', 'crash_notice')   # handoff 是旧版换班信的拼法
UNCERTAIN = '查不准活跃会话·暂不投递'   # 任务栏员工行状态列只有 25 列
RECHECK_AFTER = 60   # 没人有信时主动复查「查不准」：同一人距上次查不到不满这么多秒不再查
_SEQ = itertools.count(1)


def _atomic_json(path: Path, doc: dict) -> Path:
    roster._atomic_write(path, json.dumps(doc, ensure_ascii=False, indent=2) + '\n')
    return path


def _pid_from_mail_path(src: Path) -> str:
    return src.parent.parent.name if src.parent.name in ('doing', 'done', 'failed') else src.parent.name


@contextmanager
def mail_lock(pid: str):
    lp = paths.mail_dir(pid) / '.mail.lock'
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


_idx_err_at = {}


def _done_refs_file(pid: str) -> Path:
    return paths.cache_dir() / ('mail-done-refs-%s.json' % pid)


def _log_throttled(base_path: Path, text: str, now: float) -> None:
    key, stamp_p = str(base_path), base_path.with_suffix('.err')
    if 0 <= now - _idx_err_at.get(key, float('-inf')) < SKIP_BACKOFF or paths.stamp_fresh(stamp_p, now, SKIP_BACKOFF):
        return
    _idx_err_at[key] = now
    try:
        paths.touch_stamp(stamp_p, now)
    except OSError:
        pass
    _append_failed_log('[%s] %s\n' % (time.strftime('%m-%d %H:%M:%S', time.localtime(now)), text))


def _log_idx_error(idx_path: Path, pid: str, action: str, err: Exception, now: float) -> None:
    _log_throttled(idx_path, '%s 拍板去重索引%s：%s' % (pid, action, err), now)


def _collect_decision_refs(m, refs: dict, allow_unversioned: bool) -> bool:
    if not isinstance(m, dict) or m.get('superseded') or not isinstance(m.get('ref'), (list, tuple)):
        return False
    changed, rt = False, (m.get('ref_ts') if isinstance(m.get('ref_ts'), dict) else {})
    for r in m['ref']:
        try:
            t_val = float(rt[r])
        except (KeyError, TypeError, ValueError):
            if not allow_unversioned:
                continue
            t_val = float('inf')
        if t_val > refs.get(r, float('-inf')):
            refs[r], changed = t_val, True
    return changed


def _move_unlocked(src: Path, sub: str) -> Optional[Path]:
    base = src.parent.parent if src.parent.name in ('doing', 'done', 'failed') else src.parent
    dst_dir = (base / sub) if sub else base
    try:
        dst_dir.mkdir(parents=True, exist_ok=True)
        dst = dst_dir / src.name
        os.replace(str(src), str(dst))
        return dst
    except OSError:
        return None


def _pending_unlocked(pid: str, due_before: Optional[float] = None, quarantine: bool = False) -> list:
    d = paths.mail_dir(pid)
    if not d.is_dir():
        return []
    out = []
    for f in sorted(d.glob('*.json'), key=lambda p: p.name):
        try:
            raw = f.read_text(encoding='utf-8')
        except OSError:
            continue
        try:
            doc = json.loads(raw)
            if not isinstance(doc, dict):
                raise ValueError('信件 JSON 不是对象')
            due = float(doc.get('due') or 0)
            if not math.isfinite(due):
                raise ValueError('信件 due 不是有限数字')
        except (ValueError, TypeError) as e:
            if quarantine:
                dst = _move_unlocked(f, 'failed') or f
                _log_bad_mail(pid, str(e), dst)
            continue
        if due_before is None or due <= due_before:
            out.append((f, doc))
    out.sort(key=lambda pair: (float(pair[1].get('due') or 0), pair[0].name))
    return out


def pending_mails(pid: str, due_before: Optional[float] = None) -> list:
    if not paths.mail_dir(pid).is_dir():   # 只是读：没有信箱就是没信，不顺手建目录（平时模式收工、送信节拍都走这里）
        return []
    with mail_lock(pid):
        return _pending_unlocked(pid, due_before=due_before, quarantine=True)


def _new_stamp(due: float) -> str:
    return '%013d-%d-%d.json' % (max(0, int(due * 1000)), os.getpid(), next(_SEQ))


def enqueue(pid: str, text: str, sender='老板', sender_id=None, delay_min=0,
            kind='mail', ref=None, ref_ts=None, now=None, prepend=False, followup=False) -> Path:
    delay_val = float(delay_min)
    if not math.isfinite(delay_val) or delay_val < 0:
        raise ValueError('delay_min 必须是有限非负数')
    now = time.time() if now is None else float(now)
    due = now + delay_val * 60.0
    d = paths.mail_dir(pid)
    with mail_lock(pid):
        for sub in ('doing', 'done', 'failed'):
            (d / sub).mkdir(parents=True, exist_ok=True)
        if prepend:   # 单独一封、排在第一封前 1 毫秒：不碰别的信，回滚只删它
            existing = _pending_unlocked(pid)
            if existing:
                due = min(due, float(existing[0][1].get('due') or due) - 0.001)
        doc = {'from': sender, 'from_id': sender_id, 'sent_at': now, 'due': due, 'text': text, 'kind': kind}
        if ref is not None:
            doc['ref'] = ref
        if ref_ts is not None:
            doc['ref_ts'] = ref_ts
        if followup:
            doc['followup'] = True
        return _atomic_json(d / _new_stamp(due), doc)


def purge_residual(pid: str, keep: Optional[Path] = None) -> int:
    removed = 0
    with mail_lock(pid):
        for f, doc in _pending_unlocked(pid):
            if keep is not None and f.name == keep.name:
                continue
            if doc.get('kind') in RESIDUAL_KINDS:
                try:
                    f.unlink()
                    removed += 1
                except OSError:
                    pass
    return removed


def move_mail(src: Path, sub: str) -> Optional[Path]:
    pid = _pid_from_mail_path(src)
    with mail_lock(pid):
        return _move_unlocked(src, sub)


def _resolve_target(doc, spec, caller):
    spec = (spec or '').strip()
    if not spec:
        return None
    parts = re.split('[/／]', spec, 1)
    if len(parts) == 2:
        return roster.find(doc, parts[0].strip(), parts[1].strip())
    dept = (caller or {}).get('dept', '')
    return (roster.find(doc, dept, spec) if dept else None) or roster.by_id(doc, spec) or next(
        (p for p in doc['people'] if not p.get('dept') and p['name'] == spec), None)


def _check_pair_throttled(caller_id: str, target_id: str, now: float) -> bool:
    lock_p = paths.cache_dir() / 'mail-pair-rate.lock'
    data_p = paths.cache_dir() / 'mail-pair-rate.json'
    lock_p.parent.mkdir(parents=True, exist_ok=True)
    with open(str(lock_p), 'a') as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            doc = json.loads(data_p.read_text(encoding='utf-8'))
            if not isinstance(doc, dict):
                doc = {}
        except (OSError, ValueError):
            doc = {}
        key = '::'.join(sorted([caller_id, target_id]))
        hist = [float(x) for x in (doc.get(key) or ()) if isinstance(x, (int, float)) and 0 <= now - float(x) <= PAIR_WINDOW]
        hist.append(now)
        doc[key] = hist
        _atomic_json(data_p, doc)
        return len(hist) > PAIR_MAX_TURNS


def tell(spec: str, text: str, delay_min: float = 0, now=None) -> tuple:
    now = time.time() if now is None else float(now)
    if not text or not text.strip():
        return 2, '用法错：发送内容不能为空'
    try:
        delay_val = float(delay_min)
    except (TypeError, ValueError):
        return 2, '用法错：--in 分钟数格式不对'
    if not math.isfinite(delay_val) or delay_val < 0:
        return 2, '用法错：--in 分钟数必须是有限非负数'
    try:
        doc = roster.load()
    except roster.LOAD_ERRORS as e:
        return 1, str(e)
    me = roster.caller_sid()
    caller = roster.by_sid(doc, me) if me else None
    if me and not caller:   # 换班前的旧会话、收工的人的会话还开着：不能再以那人的名义发信
        gone = doc.get('archived', [])
        old = next((p for p in doc['people'] + gone if me in (p.get('old_sids') or ()) or p.get('sid') == me), None)
        if old:
            return 1, '这个会话是「%s」%s，不能再以它的名义发信。' % (
                roster.title(old), '已收工的会话' if old in gone else '换班前的旧会话')
    target = _resolve_target(doc, spec, caller)
    if not target:
        return 1, '花名册里找不到「%s」（写编号或 部门/名字）' % spec
    if target.get('role') == 'helper':
        return 1, '「%s」是外包 Agent，请用 superclaude assist' % roster.title(target)
    if caller and caller['id'] == target['id'] and delay_val < SELF_MIN_DELAY:
        return 2, '给自己发信必须带 --in <分钟> 且至少 %d 分钟（防死循环）' % SELF_MIN_DELAY
    # 只管两个 agy 会话之间互发（防两边自动来回打转）；有 Claude 的一方不计数
    throttled = bool(caller and caller['id'] != target['id'] and delay_val < SELF_MIN_DELAY
                     and caller.get('engine') == 'Agy' and target.get('engine') == 'Agy'
                     and _check_pair_throttled(caller['id'], target['id'], now))
    who = roster.title(caller) if caller else ('未知会话（%s）' % me[:8] if me else '老板')   # 只有没会话 ID（他本人在终端敲）才署老板
    stamp = time.strftime('%m-%d %H:%M', time.localtime(now))
    body = '【来自 %s · %s】\n%s' % (who, stamp, text.strip())
    enqueue(target['id'], body, sender=who, sender_id=caller['id'] if caller else None,
            delay_min=PAIR_WINDOW / 60.0 if throttled else delay_val, now=now)
    if throttled:   # 这封推后一个窗口；只记冷却时刻（不冲掉撞额度等状态），冷却期内任务栏挂着「互发过密」
        from . import agyrun
        agyrun.update_state(target['id'], throttled_until=now + PAIR_WINDOW)
        return 0, '已投进「%s」信箱（两个 agy 会话短时间互发超过 %d 次：这封推后 %d 分钟再送，已标等人看）。' % (
            roster.title(target), PAIR_MAX_TURNS, PAIR_WINDOW // 60)
    if delay_val == 0:
        maybe_start(now)
    when = '（%g 分钟后送达）' % delay_val if delay_val > 0 else '（已排队送达）'
    return 0, '已投进「%s」信箱%s。' % (roster.title(target), when)


def parse_tell_args(args) -> tuple:
    delay = 0.0
    rest = list(args)
    if '--in' in rest:
        i = rest.index('--in')
        if i + 1 >= len(rest):
            raise ValueError('缺分钟数')
        try:
            delay = float(rest[i + 1])
        except ValueError as e:
            raise ValueError('分钟数格式不对') from e
        if not math.isfinite(delay) or delay < 0:
            raise ValueError('分钟数必须是有限非负数')
        del rest[i:i + 2]
    if len(rest) != 2:
        raise ValueError('参数个数不对')
    return rest[0], rest[1], delay


def _failed_log() -> Path:
    return paths.cache_dir() / 'mail-failed.log'


def failed_notice() -> str:
    """「等你的事」里的一句：各信箱 failed/ 里现在有几封没送出去的信（挪走或删掉就不再报），原因见日志。"""
    try:
        n = sum(1 for _ in paths.mail_dir('_').parent.glob('*/failed/*.json'))
    except OSError:
        return ''
    return '有 %d 封信没送出去，见 %s' % (n, _failed_log()) if n else ''


def _append_failed_log(line: str) -> None:
    log_p = _failed_log()
    try:
        log_p.parent.mkdir(parents=True, exist_ok=True)
        with open(str(log_p), 'a', encoding='utf-8') as f:
            f.write(line)
    except OSError:
        pass


def _log_bad_mail(pid: str, reason: str, failed_path: Path) -> None:
    _append_failed_log('[%s] %s 坏信件已归入 failed/：%s — 原信：%s\n' % (
        time.strftime('%m-%d %H:%M:%S'), pid, reason, failed_path))


def _log_mail_failure(person: dict, reason: str, failed_path: Path, now: float, filed: str = '送信失败已归入 failed/') -> None:
    stamp = time.strftime('%m-%d %H:%M:%S', time.localtime(now))
    _append_failed_log('[%s] %s（%s）%s：%s — 原信：%s\n' % (
        stamp, roster.title(person), person['id'], filed, reason, failed_path))


def _reap_crashed_turns(doc, now):
    from . import agyrun
    for p in doc.get('people', ()):
        if p.get('role') == 'helper':
            continue
        doing = paths.mail_dir(p['id']) / 'doing'
        if not doing.is_dir():
            continue
        stuck = sorted(doing.glob('*.json'))
        if stuck and p.get('engine') != 'Agy':   # Claude 的人：送信进程半路断了（本拍拿着送信锁，没人在送），挪回顶层下拍再送
            for f in stuck:
                try:
                    raw = f.read_text(encoding='utf-8')
                except OSError:
                    move_mail(f, '')
                    continue
                try:   # 没有 first_try 的补上：次次断在写它之前也有 6 小时兜底
                    m = json.loads(raw)
                    if not isinstance(m, dict):
                        raise ValueError('信件 JSON 不是对象')
                    if m.get('kind') in RESIDUAL_KINDS:   # agy 专用的残信（交接、补信、巡查）：Claude 用不上，删掉
                        try:
                            f.unlink()
                        except OSError as e:   # 删不掉也别挪回信箱送给 Claude：留在原处记一行
                            _log_mail_failure(p, str(e), f, now, filed='agy 残信删不掉、留在 doing/')
                        continue
                    if 'first_try' not in m:
                        m['first_try'] = now
                        _atomic_json(f, m)
                    if now - float(m['first_try']) > DELIVER_GIVE_UP:
                        dst = move_mail(f, 'failed') or f
                        if isinstance(m.get('ref'), (list, tuple)) and m['ref']:
                            agyrun.mark_decision_refs(m['ref'], delivered=False, failed=True, ref_ts=m.get('ref_ts'))
                        _log_mail_failure(p, '超过 6 小时还没送进去：送信进程反复半路断掉', dst, now)
                        continue
                except (ValueError, TypeError) as e:
                    _log_mail_failure(p, '坏信件：%s' % e, move_mail(f, 'failed') or f, now)
                    continue
                except OSError:
                    pass
                move_mail(f, '')
            continue
        if not stuck:
            continue
        lp = agyrun._lock_path(p['id'])
        try:
            lp.parent.mkdir(parents=True, exist_ok=True)
            rf = open(str(lp), 'a')
        except OSError:
            continue
        try:
            try:
                fcntl.flock(rf, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                continue
            stuck = sorted(doing.glob('*.json'))
            if not stuck:
                continue
            non_crash_paths = []
            for f in stuck:
                try:
                    m = json.loads(f.read_text(encoding='utf-8'))
                except (OSError, ValueError):
                    m = {}
                if not isinstance(m, dict):
                    m = {}
                dst = move_mail(f, 'failed') or f
                if isinstance(m.get('ref'), (list, tuple)) and m['ref']:
                    agyrun.mark_decision_refs(m['ref'], delivered=False, failed=True, ref_ts=m.get('ref_ts'))
                _log_mail_failure(p, 'agy 上一轮异常中断', dst, now)
                if m.get('kind') != 'crash_notice':
                    non_crash_paths.append(dst)

            def inc_crash(st):
                fails = int(st.get('failures') or 0) + 1
                st.update(failures=fails, paused=(fails >= 2), last_state='error', last_error='上一轮异常中断', holder='', turn_kind='')

            st_now = agyrun.mutate_state(p['id'], inc_crash)
            has_notice = any(m.get('kind') == 'crash_notice' for _, m in pending_mails(p['id']))
            if non_crash_paths and not st_now.get('paused') and not has_notice:
                where = '、'.join(str(x) for x in non_crash_paths)
                enqueue(p['id'],
                        '【系统提醒】上一轮中途异常中断了（原信保存在 %s）。请先读原信并核对岗位文件、代码与汇报已做到哪一步，不要重复执行有副作用的动作。' % where,
                        sender='系统', kind='crash_notice', now=now)
        finally:
            try:
                fcntl.flock(rf, fcntl.LOCK_UN)
            except OSError:
                pass
            rf.close()


def _ref_stale(item_id, recorded_ts) -> bool:
    if recorded_ts is None:
        return False
    from . import decide
    try:
        item = decide._read(decide._item_path(item_id))
        if item.get('state') == 'withdrawn':
            return True
        return decide._ts(item.get('answer') or {}) > float(recorded_ts)
    except (decide.InputError, TypeError, ValueError):
        return False


FOLLOWUP_DECIDE_SEP = '——以下为本轮需继续落实的拍板回话原文——'


def _is_system_followup(m: dict) -> bool:
    return bool(isinstance(m, dict) and (
        m.get('followup') or m.get('kind') == 'denied_followup'
        or str(m.get('text') or '').lstrip().startswith('【系统自动补信】')
    ))


def _strip_followup_decision(m: dict) -> None:
    txt = str(m.get('text') or '')
    if FOLLOWUP_DECIDE_SEP in txt:
        m['text'] = txt.split(FOLLOWUP_DECIDE_SEP, 1)[0].rstrip()
    m.pop('ref', None)
    m.pop('ref_ts', None)


def _drop_stale_pending_decisions(pid: str, ts_map: dict, person: Optional[dict] = None, now: Optional[float] = None) -> None:
    if not paths.mail_dir(pid).is_dir():
        return
    now_ts = time.time() if now is None else float(now)
    who = person or {'id': pid, 'name': pid}
    with mail_lock(pid):
        for f, m in _pending_unlocked(pid):
            rt = m.get('ref_ts')
            if not isinstance(rt, dict):
                continue
            stale = False
            for r, old_t in rt.items():
                try:
                    cur_t = ts_map.get(r)
                    if (cur_t is not None and cur_t > float(old_t)) or _ref_stale(r, old_t):
                        stale = True
                        break
                except (TypeError, ValueError):
                    pass
            if stale:
                if _is_system_followup(m):
                    _strip_followup_decision(m)
                    try:
                        _atomic_json(f, m)
                    except OSError as e:
                        _log_mail_failure(who, '拍板回话已改选或撤回（写盘失败：%s）' % e,
                                          f, now_ts, filed='补信剥离过期拍板原文写盘失败，仍留信箱')
                    continue
                doc_sup = dict(m, superseded=True)
                try:
                    _atomic_json(f, doc_sup)
                except OSError as e:
                    _log_mail_failure(who, '拍板回话已改选或撤回（写 superseded 标记失败：%s）' % e,
                                      f, now_ts, filed='过期拍板信写 superseded 标记失败，仍留在信箱')
                    continue
                moved = _move_unlocked(f, 'done')
                if moved is not None and moved.parent.name == 'done':
                    _log_mail_failure(who, '拍板回话已改选或撤回', moved, now_ts, filed='过期拍板信已挪进 done/')
                else:
                    _log_mail_failure(who, '拍板回话已改选或撤回', moved or f, now_ts,
                                      filed='过期拍板信挪进 done/ 失败（已标 superseded，仍留在信箱）')


def _active_decision_refs(pid: str, now: Optional[float] = None, done_only: bool = False, pending_only: bool = False) -> dict:
    ts = time.time() if now is None else float(now)
    refs = {}
    if not done_only:
        for _, m in pending_mails(pid):
            _collect_decision_refs(m, refs, True)
        doing_d = paths.mail_dir(pid) / 'doing'
        if doing_d.is_dir():
            for f in doing_d.glob('*.json'):
                try:
                    _collect_decision_refs(json.loads(f.read_text(encoding='utf-8')), refs, False)
                except (OSError, ValueError):
                    pass
        if pending_only:
            return refs
    done_d = paths.mail_dir(pid) / 'done'
    if done_d.is_dir():
        idx_path = _done_refs_file(pid)
        try:
            cur_files = {f.name: f for f in done_d.glob('*.json')}
        except OSError as e:
            _log_idx_error(idx_path, pid, '扫描 done/ 失败', e, ts)
            cur_files = {}
        old_files = {} if not idx_path.exists() else None
        if old_files is None:
            try:
                raw_files = json.loads(idx_path.read_text(encoding='utf-8'))['files']
                old_files = {str(fn): {str(k): float(v) for k, v in mp.items()} for fn, mp in raw_files.items()}
            except (OSError, ValueError, TypeError, KeyError, AttributeError) as e:
                _log_idx_error(idx_path, pid, '读取失败', e, ts)
        dirty = old_files is None or any(fn not in cur_files for fn in old_files)
        new_files = {}
        for fn, fp in cur_files.items():
            if old_files is not None and fn in old_files:
                new_files[fn] = old_files[fn]
                continue
            f_refs = {}
            try:
                raw = fp.read_text(encoding='utf-8')
                if '"ref"' in raw:
                    _collect_decision_refs(json.loads(raw), f_refs, False)
                new_files[fn], dirty = f_refs, True
            except ValueError:
                new_files[fn], dirty = {}, True
            except OSError as e:
                if e.errno != errno.ENOENT:
                    _log_idx_error(idx_path, pid, '读 done/%s 失败' % fn, e, ts)
        if dirty and (cur_files or old_files is None or old_files):
            try:
                _atomic_json(idx_path, {'files': new_files})
            except OSError as e:
                _log_idx_error(idx_path, pid, '写入失败', e, ts)
        for f_refs in new_files.values():
            for r, t_val in f_refs.items():
                if t_val > refs.get(r, float('-inf')):
                    refs[r] = t_val
    return refs


def _queue_decision_replies(doc, now):
    """不另外联网 sync，也不调 decide.deliver（Claude 由 resume 每分钟单入口投递）；只把本机已同步下来的 Agy 人员回话入信箱。"""
    from . import decide
    by_pid, ts_map = {}, {}
    for item, path in decide._items():
        if item.get('answer'):
            ts_map[item['id']] = decide._ts(item['answer'])
        if item.get('state') == 'answered' and not item.get('delivered') and item.get('answer') and item.get('tries', 0) < decide.MAX_TRIES:
            by_pid.setdefault(item.get('pid'), []).append((item, path))
    for pid, pairs in by_pid.items():
        person = roster.by_id(doc, pid)
        if not person or person.get('archived'):
            continue
        if roster.target_engine(doc, person) == 'Agy' or person.get('engine') == 'Agy':
            _drop_stale_pending_decisions(pid, ts_map, person=person, now=now)
            if now - max(decide._ts(item['answer']) for item, _ in pairs) < decide.QUIET:
                continue
            queued_refs = _active_decision_refs(pid, now=now)
            fresh = [item for item, _ in pairs if decide._ts(item['answer']) > queued_refs.get(item['id'], float('-inf'))]
            if fresh:
                enqueue(pid, decide._delivery_text(fresh), sender='拍板页', kind='decide',
                        ref=[i['id'] for i in fresh], ref_ts={i['id']: decide._ts(i['answer']) for i in fresh}, now=now)


PATROL_RULE_FILE = '/Users/username/agent-company-data/notes/zongkong/巡查/巡查规则.md'


def _maybe_patrol_console(doc, now):
    from . import agyrun, disk
    zong = next((p for p in doc.get('people', ()) if p.get('role') == 'console'), None)
    if not zong:
        return
    want_zong = roster.target_engine(doc, zong)
    if want_zong == 'Agy' and zong.get('engine') != 'Agy':
        align_stamp = paths.cache_dir() / 'agy-console-align-at'
        if paths.stamp_fresh(align_stamp, now, CONSOLE_ALIGN_INTERVAL):
            return
        try:
            paths.touch_stamp(align_stamp, now)
        except OSError as e:
            _append_failed_log('[%s] 总裁办巡查写对齐戳失败：%s\n' % (time.strftime('%m-%d %H:%M:%S', time.localtime(now)), e))
        res_a, why_a = agyrun.align_person(zong['id'], now=now)
        skip_txt = '' if why_a == agyrun.GRACE_BUSY_SKIP else (why_a if res_a in ('skip', 'fail') else '')
        if agyrun.read_state(zong['id']).get('align_skip', '') != skip_txt:
            try:
                agyrun.update_state(zong['id'], align_skip=skip_txt)
            except OSError as e:
                _append_failed_log('[%s] 总裁办巡查写状态失败：%s\n' % (time.strftime('%m-%d %H:%M:%S', time.localtime(now)), e))
        return
    if zong.get('engine') != 'Agy' or want_zong != 'Agy' or agyrun.is_busy(zong['id']):
        return
    all_pending = pending_mails(zong['id'])
    if any(m.get('kind') == 'patrol' and '硬盘告急' in str(m.get('text') or '') for _, m in all_pending):
        return
    stamp_file = paths.cache_dir() / 'agy-patrol-at'
    urgent_file = paths.cache_dir() / 'agy-patrol-urgent.json'
    has_due = any(float(m.get('due') or 0) <= now or m.get('kind') == 'patrol' for _, m in all_pending)
    stamp_due = not paths.stamp_fresh(stamp_file, now, PATROL_INTERVAL)
    normal_due = not has_due and stamp_due
    cached = disk.read_cached(now=now)
    if (not has_due) and (not stamp_due) and bool(cached and not cached.get('stale')):
        info = cached
    else:
        try:
            info = disk.reading(max_age=300, now=now)
        except OSError:
            info = None
    valid = bool(info and not info.get('stale'))
    urgent = bool(valid and info['avail'] < disk.URGENT_BYTES)
    if valid and not urgent:
        try:
            urgent_file.unlink(missing_ok=True)
        except OSError as e:
            _append_failed_log('[%s] 总裁办巡查清告急戳失败：%s\n' % (time.strftime('%m-%d %H:%M:%S', time.localtime(now)), e))
    if urgent:
        try:
            u_doc = json.loads(urgent_file.read_text(encoding='utf-8'))
            if abs(float(u_doc.get('disk_at')) - float(info['at'])) < 1e-6:
                return
            if 0 <= now - float(u_doc.get('sent_at')) < URGENT_PATROL_INTERVAL:
                return
        except (OSError, ValueError, TypeError, AttributeError):
            pass
    elif not normal_due:
        return
    if info is None:
        disk_line = '硬盘读数：读数过期（暂无可用读数，本次测量失败）'
    elif info.get('stale'):
        hms = time.strftime('%H:%M:%S', time.localtime(float(info['at'])))
        disk_line = '硬盘读数：读数过期（上次 %s 量，超过 10 分钟未更新）' % hms
    else:
        disk_line = '硬盘读数：' + disk.format_line(info)
    head = '【定时巡查 · 硬盘告急】' if urgent else '【定时巡查】'
    enqueue(zong['id'], '%s\n%s\n照 %s 做。' % (head, disk_line, PATROL_RULE_FILE),
            sender='系统巡查', kind='patrol', now=now, prepend=urgent)
    paths.touch_stamp(stamp_file, now)
    if urgent:
        _atomic_json(urgent_file, {'disk_at': float(info['at']), 'sent_at': now})


def deliver_tick(now=None) -> list:
    """送达主循环单次节拍：收拾断轮、投拍板回话、投总裁办巡查信、对齐并派送到期信。"""
    from . import agyrun, call, org, render, resume
    now = time.time() if now is None else float(now)
    lock_path = paths.cache_dir() / 'mail-run.lock'
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(lock_path), 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            if e.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                return []
            raise
        agyrun.flush_pending_decision_marks()
        try:
            doc = roster.load()
        except roster.LOAD_ERRORS:
            return []
        _reap_crashed_turns(doc, now)
        _queue_decision_replies(doc, now)
        try:
            _maybe_patrol_console(doc, now)
        except OSError as e:
            _append_failed_log('[%s] 总裁办巡查异常：%s\n' % (time.strftime('%m-%d %H:%M:%S', time.localtime(now)), e))
        try:
            doc = roster.load()
        except roster.LOAD_ERRORS:
            return []
        convs_checked, active_convs = False, None   # 本拍最多查一次 agy 活跃会话
        zellij_tabs_cache, proc_cache = {}, []
        claude_hot = None
        actions = []
        for p in roster.people(doc):
            if p.get('role') == 'helper':
                continue
            if p.get('engine') == 'Agy':
                agyrun.advance_handover(p['id'], now=now)
                st_pre = agyrun.read_state(p['id'])
                if st_pre.get('last_state') == 'quota':
                    agyrun.quota_hold(st_pre, now, pid=p['id'], person=p)
            due = pending_mails(p['id'], due_before=now)
            if not due:
                continue
            skip_txt = ''
            did_align = False
            want_eng = roster.target_engine(doc, p)
            if want_eng == 'Agy' and p.get('engine', 'Claude') != want_eng:   # 切回 Claude 要新开会话、结果不确定，只由显式动作触发
                did_align = True
                res_a, why_a = agyrun.align_person(p['id'], now=now)
                skip_txt = '' if why_a == agyrun.GRACE_BUSY_SKIP else (why_a if res_a in ('skip', 'fail') else '')
            if agyrun.read_state(p['id']).get('align_skip', '') != skip_txt:   # 任务栏那行看得见为什么还没切；切上了、不用切了就清掉
                try:
                    agyrun.update_state(p['id'], align_skip=skip_txt)
                except OSError:
                    pass
            doc_cur = roster.load() if did_align else doc
            cur = roster.by_id(doc_cur, p['id'])
            if not cur:
                continue
            if roster.target_engine(doc_cur, cur) != cur.get('engine', 'Claude'):
                continue
            if cur.get('engine', 'Claude') == 'Agy':
                st_cur = agyrun.read_state(cur['id'])
                if agyrun.is_busy(cur['id']):
                    if (not st_cur.get('paused')
                            and not agyrun.quota_hold(st_cur, now, pid=cur['id'], person=cur)
                            and not (agyrun.is_reconcile_holding(st_cur, now)
                                     and not any(m.get('kind') == 'handover' for _, m in due))):
                        if agyrun.try_release_idle_open(cur, st_cur, now=now,
                                                        tabs_cache=zellij_tabs_cache, proc_cache=proc_cache):
                            actions.append(('agy-release-open', cur['id']))
                    continue
                if st_cur.get('paused') or agyrun.quota_hold(st_cur, now, pid=cur['id'], person=cur):
                    continue
                if agyrun.is_reconcile_holding(st_cur, now) and not any(m.get('kind') == 'handover' for _, m in due):
                    continue
                if cur.get('sid'):
                    if not convs_checked:
                        convs_checked, active_convs = True, ext.agy_active_conversations()
                    if active_convs is None:   # 查不准当作开着：不抢，信留在信箱；标出来让任务栏看得见（已标过不重写）
                        st_u = agyrun.read_state(cur['id'])
                        if (st_u.get('last_state'), st_u.get('last_error')) != ('uncertain', UNCERTAIN):
                            try:
                                agyrun.update_state(cur['id'], last_state='uncertain', last_error=UNCERTAIN, uncertain_at=now)
                            except OSError:
                                pass
                        continue
                    if cur['sid'].lower() in active_convs:
                        continue   # 它的会话正开着：不抢，信留在信箱
                argv = [sys.executable, str(paths.repo() / 'bin' / 'superclaude'), 'agy-run', cur['id']]
                if ext.start_detached(argv):
                    actions.append(('agy-run', cur['id']))
                else:
                    agyrun.update_state(cur['id'], last_state='error', last_error='后台起 agy-run 失败')
                    actions.append(('agy-run-fail', cur['id']))
            else:
                if claude_hot is None:
                    lim = org.effective_limits(render.read_limits(), org.cached(), now)
                    claude_hot = any(pct is not None and pct >= resume.HOT and not (rst and now >= rst)
                                     for pct, rst in (lim['five'], lim['week']))
                if claude_hot:
                    continue
                moved_files = []
                texts = []
                for f, m in due:
                    if m.get('kind') in RESIDUAL_KINDS:   # agy 专用的残信（人切回 Claude 前没清掉）：不送给 Claude
                        _log_mail_failure(cur, '信件类型 %s' % m['kind'], move_mail(f, 'done') or f, now, filed='agy 专用残信不送 Claude、已挪进 done/')
                        continue
                    if m.get('ref') and all(_ref_delivered(r) for r in m['ref']):
                        move_mail(f, 'done')   # 拍板页已经送到了（每分钟一次，可能抢先）：不再送一遍
                        continue
                    if isinstance(m.get('ref_ts'), dict) and any(_ref_stale(r, m['ref_ts'].get(r)) for r in (m.get('ref') or tuple(m['ref_ts']))):
                        if _is_system_followup(m):
                            _strip_followup_decision(m)
                            try:
                                _atomic_json(f, m)
                            except OSError:
                                continue
                        else:
                            m['superseded'] = True
                            _atomic_json(f, m)
                            move_mail(f, 'done')
                            continue
                    dst = move_mail(f, 'doing')
                    if dst:
                        moved_files.append((dst, m))
                        texts.append(str(m.get('text') or ''))
                if not moved_files:
                    continue
                if cur.get('sid'):
                    combined = '\n\n---\n\n'.join(texts)
                    res, detail = call.restart_idle(cur, combined)
                else:
                    res, detail = 'skip', '对方当前没有 Claude 会话 ID（不自动新建会话）'
                if res in ('woke', 'copy'):
                    for dst, _ in moved_files:
                        move_mail(dst, 'done')
                    for _, m in moved_files:
                        if m.get('ref'):   # 拍板信：标已送达，decide.deliver 不再送一遍
                            agyrun.mark_decision_refs(m['ref'], delivered=True, ref_ts=m.get('ref_ts'))
                    actions.append(('claude-deliver', cur['id']))
                else:
                    # 在忙、等批准、没会话 ID 这类晚点能送的不计次，放回并推后 60 秒再看；6 小时兜底
                    for_good = res == 'fail' or detail in call.GIVE_UP_SKIPS
                    for dst, m in moved_files:
                        m.setdefault('first_try', now)
                        if for_good:
                            m['tries'] = int(m.get('tries') or 0) + 1
                        else:
                            m['due'] = now + SKIP_BACKOFF
                        m['last_error'] = detail
                        _atomic_json(dst, m)
                        too_long = now - float(m['first_try']) > DELIVER_GIVE_UP
                        if int(m.get('tries') or 0) >= MAX_DELIVER_TRIES or too_long:
                            f_dst = move_mail(dst, 'failed') or dst
                            if m.get('ref'):
                                agyrun.mark_decision_refs(m['ref'], delivered=False, failed=True, ref_ts=m.get('ref_ts'))
                            _log_mail_failure(cur, ('超过 6 小时还没送进去：' if too_long else '') + detail, f_dst, now)
                        else:
                            move_mail(dst, '')
        stuck = {p['id']: agyrun.read_state(p['id']) for p in roster.people(doc) if p.get('engine') == 'Agy'}
        stuck = {pid: st for pid, st in stuck.items() if st.get('last_state') == 'uncertain'}
        recheck = [pid for pid, st in stuck.items() if now - float(st.get('uncertain_at') or 0) >= RECHECK_AFTER]
        if recheck and not convs_checked:   # 本拍没人有到期信、没查过：有人挂着「查不准」就主动查一次，免得永远挂着；查不到的退避
            active_convs = ext.agy_active_conversations()
            if active_convs is None:
                for pid in recheck:
                    try:
                        agyrun.update_state(pid, uncertain_at=now)
                    except OSError:
                        pass
        if active_convs is not None:   # 查准了：之前标的「查不准」都清掉，信已经被挪走的人也清
            for pid in stuck:
                try:
                    agyrun.mutate_state(pid, _clear_uncertain)
                except OSError:
                    pass
        return actions


def _clear_uncertain(st) -> None:
    if st.get('last_state') == 'uncertain':   # 锁里再看一眼：agy-run 刚写的状态不冲掉
        st.update(last_state='', last_error='')


def _ref_delivered(item_id) -> bool:
    from . import decide
    try:
        return bool(decide._read(decide._item_path(item_id)).get('delivered'))
    except decide.InputError:
        return False


def has_mail_work(now: float) -> bool:
    """平时模式（全员 Claude 且没有到期的待处理信、没有断轮信件）返回 False，做到零新增进程、零新增联网。
    只看花名册在岗、非外包的人（送信和收拾断轮也只管他们），只认读得出的信；还没到期的不算，到点自然变 True。"""
    from . import agyrun
    if agyrun.pending_decision_marks_file().exists():
        return True
    try:
        doc = roster.load()
    except roster.LOAD_ERRORS:
        return False
    if roster.uses_agy(doc):
        return True
    mroot = paths.mail_dir('_').parent
    if not mroot.is_dir():
        return False
    for p in roster.people(doc):
        if p.get('role') == 'helper':
            continue
        if _pending_unlocked(p['id'], due_before=now):
            return True
        doing = paths.mail_dir(p['id']) / 'doing'
        if doing.is_dir() and any(doing.glob('*.json')):
            return True
    return False


def maybe_start(now=None) -> bool:
    now = time.time() if now is None else float(now)
    lock = paths.cache_dir() / 'mail-start.lock'
    stamp = paths.cache_dir() / 'mail-at'
    try:
        if paths.stamp_fresh(stamp, now, DELIVER_INTERVAL):
            return False
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(str(lock), 'a') as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if paths.stamp_fresh(stamp, now, DELIVER_INTERVAL) or not has_mail_work(now):
                return False
            cmd = os.environ.get('COMPANY_MAIL_DELIVER')
            argv = shlex.split(cmd) if cmd else [sys.executable, str(paths.repo() / 'bin' / 'superclaude'), 'mail-deliver']
            paths.touch_stamp(stamp, now)
            return bool(argv and ext.start_detached(argv))
    except (OSError, ValueError):
        return False
