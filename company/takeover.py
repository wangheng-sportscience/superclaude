"""第三期：一键接替（superclaude 接替 agy|claude [--model <id>] [--only <部门>…] [--all] [--dry-run]）。"""
import fcntl, json, os, re, sys, time
from pathlib import Path
from typing import Optional
from . import agy, agyrun, ext, mail, paths, render, resume, roster, status
HEARTBEAT_MAX_AGE, RUNNING_MAX_AGE = 120, 120
def result_file() -> Path: return paths.cache_dir() / 'takeover-result.json'
def running_file() -> Path: return paths.cache_dir() / 'takeover-running.json'
def summarize_for_notice(code: int, msg: str) -> str:
    lines = [x.strip().lstrip('•').strip() for x in (msg or '').splitlines() if x.strip()]
    if not lines: return '接替完成' if code == 0 else '接替失败'
    if code == 0: return lines[-1] + ('（agy 额度查不准）' if any('agy 额度查不准' in x for x in lines[:-1]) else '')
    details = [x for x in lines if not x.startswith('接替预检未通过')]; return '接替未过：' + '；'.join(details or lines)
def write_result(target: str, code: int, msg: str, now: Optional[float] = None) -> None:
    now = time.time() if now is None else float(now); doc = {'at': now, 'target': target, 'rc': code, 'summary': summarize_for_notice(code, msg), 'message': msg}
    roster._atomic_write(result_file(), json.dumps(doc, ensure_ascii=False) + '\n')
def read_result() -> Optional[dict]:
    try: doc = json.loads(result_file().read_text(encoding='utf-8')); return doc if isinstance(doc, dict) and isinstance(doc.get('at'), (int, float)) else None
    except (OSError, ValueError): return None
def running_state(now: float) -> str:
    try:
        mark = json.loads(running_file().read_text(encoding='utf-8')); at = float(mark['at']); res = read_result()
        if now < at or (res and float(res['at']) >= at): return ''
        os.kill(int(mark['pid']), 0)
    except (OSError, ValueError, KeyError, TypeError): return ''
    return 'running' if now - at <= RUNNING_MAX_AGE else 'maybe'
def start_async(target: str, force: bool = False) -> str:
    now, mark = time.time(), running_file()
    try:
        mark.parent.mkdir(parents=True, exist_ok=True)
        with open(str(paths.cache_dir() / 'takeover-running.lock'), 'a') as lock:
            try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError: return 'running'
            st = running_state(now)
            if st == 'running' or (st == 'maybe' and not force): return st
            mark.write_text(json.dumps({'at': now, 'pid': os.getpid()}), encoding='utf-8')
            pid = ext.start_detached([sys.executable, str(paths.repo() / 'bin' / 'superclaude'), '接替', target, '--notify-tui'])
            if not pid:
                try: mark.unlink()
                except OSError: mark.write_text('', encoding='utf-8')
                return 'fail'
            paths.silent(lambda: mark.write_text(json.dumps({'at': now, 'pid': pid}), encoding='utf-8')); return 'started'
    except OSError: return 'fail'
def parse_args(args: list) -> dict:
    if not args or args[0].lower() not in ('agy', 'claude'): raise ValueError('目标引擎只认 agy 或 claude')
    target = 'Agy' if args[0].lower() == 'agy' else 'Claude'; model, only, force_bg, dry_run, i = None, [], False, False, 1
    while i < len(args):
        a = args[i]
        if a == '--all': force_bg, i = True, i + 1
        elif a == '--dry-run': dry_run, i = True, i + 1
        elif a == '--notify-tui': i += 1
        elif a == '--model':
            if i + 1 >= len(args) or not args[i + 1].strip(): raise ValueError('--model 缺模型编号')
            model, i = args[i + 1].strip(), i + 2
        elif a == '--only':
            i += 1; start = i
            while i < len(args) and not args[i].startswith('--'): only.append(args[i].strip()); i += 1
            if i == start: raise ValueError('--only 缺部门名')
        else: raise ValueError('不认识的参数：%s' % a)
    return {'target': target, 'model': model, 'only': only, 'force_bg': force_bg, 'dry_run': dry_run}
def taskbar_alive(now: Optional[float] = None) -> bool:
    now = time.time() if now is None else float(now)
    return paths.try_or(lambda: 0 <= now - (paths.cache_dir() / 'tui-heartbeat').stat().st_mtime <= HEARTBEAT_MAX_AGE, False, OSError)
def agy_model_quota(model_override: Optional[str], now: float) -> tuple:
    try:
        use_model = model_override or agy.default_model()
        if not agy.is_agy_model(use_model): raise agy.AgyError('不认识的 agy 模型：%r（不能把 Claude 专用模型名拿去跑 agy）' % (use_model,))
        b = agy.bucket(use_model)
    except agy.AgyError as e: return model_override or '', [str(e)], False
    agy_lim = render.read_helper_limits(now, with_resets=True).get('agy'); bdata = agy_lim.get(b) if isinstance(agy_lim, dict) else None
    full = ['agy 的 %s 桶 %s 额度已用完（%d%%）' % (b, lbl, pct) for lbl, pct in (bdata or {}).get('pools') or () if pct >= 100]; return use_model, full, bool(bdata)
def _preflight_agy(model_override: Optional[str], now: float, dry_run: bool = False) -> tuple:
    problems, hints, use_model = [], [], model_override
    try:
        rc, _, _ = ext.agy_out(['--version'])
        if rc != 0: problems.append('agy 命令退出码 %d' % rc)
    except ext.ExtError as e: return False, ['agy 还没装好或起不来：%s' % e], hints, use_model or ''
    try:
        rc_l, out_l, _ = ext.agy_out(['login', '--status'])
        if rc_l != 0: problems.append('agy 尚未登录：%s' % (out_l.strip() or ('退出码 %d' % rc_l)))
    except ext.ExtError as e: problems.append('查不到 agy 登录状态：%s' % e)
    use_model, mq_probs, has_data = agy_model_quota(model_override, now); refreshed = False
    if not dry_run and not mq_probs and not has_data and agy.refresh_usage(now=now): refreshed = True; use_model, mq_probs, has_data = agy_model_quota(model_override, now)
    problems += mq_probs
    if not mq_probs and not has_data: hints.append('提示：agy 额度查不准（未读到 %s 所在桶额度数据，已放行；可运行 `superclaude agy-usage` 核对）' % (use_model or 'agy',))
    if not model_override:
        try:
            doc_p = roster.load(); planned_set = []
            for p in doc_p.get('people', ()):
                pm = roster.planned_agy_model(doc_p, p)
                if pm and pm != use_model and pm not in planned_set: planned_set.append(pm)
            for pm in planned_set:
                _, pm_probs, pm_has = agy_model_quota(pm, now)
                if not dry_run and not pm_probs and not pm_has and not refreshed and agy.refresh_usage(now=now):
                    refreshed = True; _, pm_probs, pm_has = agy_model_quota(pm, now)
                for pr in pm_probs:
                    if pr not in problems: problems.append(pr)
                if not pm_probs and not pm_has:
                    h = '提示：agy 额度查不准（未读到 %s 所在桶额度数据，已放行；可运行 `superclaude agy-usage` 核对）' % pm
                    if h not in hints: hints.append(h)
        except roster.LOAD_ERRORS: pass
    if not taskbar_alive(now): problems.append('任务栏没开着（最近两分钟无刷新心跳；接替期间轮转靠任务栏驱动，请先打开 superclaude）')
    try:
        if 'not running' in ext.agy_out(['remote-control', 'status'])[1].lower(): hints.append('提示：手机网页接续空闲会话需运行 `agy remote-control start`（不影响本机接替）')
    except ext.ExtError: pass
    return not problems, problems, hints, use_model or ''
def _plan_person(p: dict, target: str, by_sid, force_bg: bool, doc: dict) -> tuple:
    want = roster.target_engine(doc, p)
    if want != target: return 'pinned', '固定在 %s 上' % want
    if p.get('engine', 'Claude') == want: return 'already', '已在 %s 上' % want
    if want == 'Agy':
        sid = p.get('sid')
        if not sid: return 'switch', '还没有会话（直接按 Agy 建交接信）'
        s_map = by_sid if isinstance(by_sid, dict) else status._parse(by_sid)['by_sid']; why = agyrun.claude_switch_blocker(p, s_map.get(sid) or {}, force_bg=force_bg)
        return ('defer', why) if why else ('switch', '可立即切换')
    return ('defer', '正在忙') if agyrun.is_busy(p['id']) else ('switch', '可立即切回 Claude')
def _idle_claude_bg(s: Optional[dict], rows: list, doc: dict) -> Optional[dict]:
    if not s or s.get('engine', 'Claude') != 'Claude' or not s.get('sid') or roster.target_engine(doc, s) != 'Agy': return None
    agent = resume._agent(rows, s['sid']) or {}
    if agent.get('status') in ('busy', 'waiting') or agent.get('state') == 'working': return None
    return agent if (agent.get('pid') and agent.get('kind') == 'background' and agent.get('id')) else None
def _plan_idle_claude_staff(staff_list: list, rows: list, doc: dict) -> list: return [s['id'] for s in staff_list if _idle_claude_bg(s, rows, doc)]
def _stop_idle_claude_staff(staff_list: list, rows: list, doc: dict, force_bg: bool = False) -> list:
    from . import call, moved
    planned, stopped = set(_plan_idle_claude_staff(staff_list, rows, doc)), []
    for s in staff_list:
        if s['id'] not in planned: continue
        try: lock = call._take_lock(s.get('dept', ''), s['name'])
        except call._CallError: continue
        try:
            try: rows_now = ext.agents(True); moved.adopt(roster.load(), status._parse(rows_now)); doc_now = roster.load(); cur = roster.by_id(doc_now, s['id'])
            except (ext.ExtError,) + roster.LOAD_ERRORS: continue
            agent = _idle_claude_bg(cur, rows_now, doc_now)
            if agent and (force_bg or ext.attached(agent['id'], agent.get('name') or cur.get('session') or cur['name'], cur['sid']) is False):
                try: ext.stop(agent['id']); stopped.append(cur['id'])
                except ext.ExtError: pass
        finally: lock.close()
    return stopped
def run(args: list, now: Optional[float] = None) -> tuple:
    now = time.time() if now is None else float(now); notify = '--notify-tui' in (args or ())
    try: code, msg = _run_inner(args, now)
    except Exception as e: code, msg = 1, '接替异常：%s' % e
    if notify: paths.silent(lambda: write_result(args[0] if args else '', code, msg, now=time.time()))
    return code, msg
def _tail_line(all_people, doc, target, skipped):
    pinned = [(p, roster.target_engine(doc, p)) for p in all_people if roster.target_engine(doc, p) != target]
    pin_tail = ('；钉住没动：' + '、'.join('%s（%s）' % (roster.title(p), eng) for p, eng in pinned)) if pinned else ''
    return (('这次没换的人：' + '、'.join('%s（%s：%s）' % (roster.title(p), p['id'], w) for p, w in skipped)) if skipped else '全部换完') + pin_tail
def _run_inner(args: list, now: float) -> tuple:
    try: opts = parse_args(args)
    except ValueError as e: return 2, '用法错：%s' % e
    if not opts['dry_run'] and roster.caller_sid(): return 1, '接替只能由老板在任务栏按 T 或在自己的终端跑'
    try: doc = roster.load()
    except roster.LOAD_ERRORS as e: return 1, str(e)
    known_depts = [d['name'] for d in doc.get('depts', ()) if d.get('name') != '外包 Agent']; bad = [d for d in opts['only'] if d not in known_depts]
    if bad: return 1, '花名册里没有这些业务部门：%s' % '、'.join(bad)
    target, explicit_model, lines = opts['target'], opts['model'], []
    if target == 'Agy':
        ok, problems, hints, _ = _preflight_agy(explicit_model, now, dry_run=opts['dry_run'])
        if not ok: return 1, '接替预检未通过，整个不动：\n' + '\n'.join('• ' + x for x in problems)
        lines.extend(hints)
    if not opts['dry_run']:
        from . import moved
        try: moved.adopt(roster.load(), status.snapshot(max_age=0)); doc = roster.load()
        except roster.LOAD_ERRORS as e: return 1, str(e)
    rows = paths.try_or(lambda: ext.agents(True), [], ext.ExtError); scope_depts = set(opts['only']) if opts['only'] else set(known_depts)
    primary = [p for p in roster.people(doc) if (p.get('role') == 'console' and not opts['only']) or (p.get('role') == 'leader' and p.get('dept') in scope_depts)]
    staffs = [p for p in roster.people(doc) if p.get('role') == 'staff' and p.get('dept') in scope_depts]
    def update_scope(d):
        if opts['only']:
            for dept in d.get('depts', ()):
                if dept.get('name') in scope_depts: dept['engine'] = target
        else:
            d['engine'] = target
            for dept in d.get('depts', ()): dept.pop('engine', None)
    planned_doc = json.loads(json.dumps(doc)); update_scope(planned_doc); by_sid, planned_skip = status._parse(rows)['by_sid'], []
    for p in primary:
        act, why = _plan_person(p, target, by_sid, opts['force_bg'], planned_doc)
        if act != 'pinned':
            lines.append('• %s（%s）：%s — %s' % (roster.title(p), p['id'], '切换' if act == 'switch' else '已就位' if act == 'already' else '暂不换', why))
            if act == 'defer': planned_skip.append((p, why))
    if opts['dry_run']:
        if target == 'Agy': ws = _plan_idle_claude_staff(staffs, rows, planned_doc); lines.append('演练将停闲置员工旧 Claude 后台会话：%s' % ('、'.join(ws) if ws else '无'))
        lines.append('（--dry-run 演练，未改花名册、未停任何会话）'); lines.append(_tail_line(primary + staffs, planned_doc, target, planned_skip)); return 0, '\n'.join(lines)
    doc = roster.update(update_scope)
    for p in primary + staffs:
        if roster.target_engine(doc, p) == target and agyrun.read_state(p['id']).get('align_skip'): agyrun.update_state(p['id'], align_skip='')
    if target == 'Agy':
        for p in primary + staffs:
            if roster.target_engine(doc, p) != 'Agy': continue
            why = str(agyrun.read_state(p['id']).get('last_error') or '') if p.get('engine') == 'Agy' else ''
            if why == agyrun.SWITCHBACK_UNSURE:
                job = re.search(r'后台编号 ([^\s，,（）()]+)', str(agyrun.read_state(p['id']).get('switchback_note') or ''))
                try:
                    with open(str(paths.cache_dir() / 'takeover.log'), 'a', encoding='utf-8') as f:
                        f.write('[%s] %s 切回结果不明的暂停被接替清掉，若有多出的 Claude 后台会话请核对%s\n' % ( time.strftime('%Y-%m-%d %H:%M:%S'), p['id'], '（后台编号 %s）' % job.group(1) if job else ''))
                except OSError: pass
                agyrun.clear_pause(p['id'])
            elif why.startswith(agyrun.SKIPPED_BACK): agyrun.update_state(p['id'], last_state='ok', last_error='')
        stopped_staff = _stop_idle_claude_staff(staffs, rows, force_bg=opts['force_bg'], doc=doc)
        if stopped_staff: lines.append('已停闲置员工旧 Claude 后台会话：%s（等 leader call 时自动对齐）' % '、'.join(stopped_staff))
    not_switched = []
    for p in list(primary) + (staffs if target == 'Claude' else []):
        want_p = roster.target_engine(doc, p)
        if want_p != target: continue
        try:
            if want_p == 'Claude' and p.get('engine') == 'Agy': agyrun.clear_pause(p['id'])
            _, detail = agyrun.align_person(p['id'], force_bg=opts['force_bg'], model_override=explicit_model, now=now, wait_grace=True)
            if 'agy 状态没写进' in detail: lines.append('• %s（%s）：%s' % (roster.title(p), p['id'], detail))
            doc_cur = roster.load(); cur = roster.by_id(doc_cur, p['id'])
            if cur and cur.get('engine', 'Claude') != roster.target_engine(doc_cur, cur): not_switched.append((cur, detail))
        except Exception as e: not_switched.append((p, '对齐异常：%s' % e))
    mail.maybe_start(now); lines.append(_tail_line(primary + staffs, doc, target, not_switched)); return 0, '\n'.join(lines)
