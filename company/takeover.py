"""第三期：一键接替（superclaude 接替 agy|claude [--model <id>] [--only <部门>…] [--all] [--dry-run]）。"""
import fcntl
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Optional

from . import agy, agyrun, ext, mail, paths, render, resume, roster, status

HEARTBEAT_MAX_AGE = 120
RUNNING_MAX_AGE = 120   # 后台接替超过这么久没结果，任务栏不再等它；进程还活着时要再两步确认才起第二个


def result_file() -> Path:
    return paths.cache_dir() / 'takeover-result.json'


def summarize_for_notice(code: int, msg: str) -> str:
    lines = [x.strip().lstrip('•').strip() for x in (msg or '').splitlines() if x.strip()]
    if not lines:
        return '接替完成' if code == 0 else '接替失败'
    if code == 0:
        tail = lines[-1]
        if any('agy 额度查不准' in x for x in lines[:-1]):
            tail += '（agy 额度查不准）'
        return tail
    details = [x for x in lines if not x.startswith('接替预检未通过')]
    return '接替未过：' + '；'.join(details or lines)


def write_result(target: str, code: int, msg: str, now: Optional[float] = None) -> None:
    now = time.time() if now is None else float(now)
    doc = {'at': now, 'target': target, 'rc': code, 'summary': summarize_for_notice(code, msg), 'message': msg}
    roster._atomic_write(result_file(), json.dumps(doc, ensure_ascii=False) + '\n')


def read_result() -> Optional[dict]:
    try:
        doc = json.loads(result_file().read_text(encoding='utf-8'))
        return doc if isinstance(doc, dict) and isinstance(doc.get('at'), (int, float)) else None
    except (OSError, ValueError):
        return None


def running_file() -> Path:
    return paths.cache_dir() / 'takeover-running.json'


def running_state(now: float) -> str:
    """上一次后台接替：'' 没在跑（没标记、pid 不在、或已写出比标记新的结果）；'running' 还在跑、没超过 RUNNING_MAX_AGE；
    'maybe' 超过了还没结果、pid 还活着。标记时间在未来（时钟回拨）当没在跑；只读不删，start_async 在锁里换掉它。"""
    try:
        mark = json.loads(running_file().read_text(encoding='utf-8'))
        at = float(mark['at'])
        if now < at:
            return ''
        res = read_result()
        if res and float(res['at']) >= at:
            return ''
        os.kill(int(mark['pid']), 0)
    except (OSError, ValueError, KeyError, TypeError):
        return ''
    return 'running' if now - at <= RUNNING_MAX_AGE else 'maybe'


def start_async(target: str, force: bool = False) -> str:
    """任务栏按 T 起后台接替。返回 'started' / 'running'（上一次还在跑，或别处正在起：不起第二个）/
    'maybe'（上一次超时没结果、进程还活着：force=True 才再起）/ 'fail'。判活、写标记、起进程在一把非阻塞锁里。"""
    now = time.time()
    mark = running_file()
    try:
        mark.parent.mkdir(parents=True, exist_ok=True)
        with open(str(paths.cache_dir() / 'takeover-running.lock'), 'a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return 'running'
            st = running_state(now)
            if st == 'running' or (st == 'maybe' and not force):
                return st
            # 起之前先写标记（写不进就不起）；at 取起进程之前的时刻：进程跑得再快，它写的结果也比标记新
            mark.write_text(json.dumps({'at': now, 'pid': os.getpid()}), encoding='utf-8')
            pid = ext.start_detached([sys.executable, str(paths.repo() / 'bin' / 'superclaude'), '接替', target, '--notify-tui'])
            if not pid:
                try:
                    mark.unlink()
                except OSError:   # 删不掉就截成空文件：读不出当没在跑
                    mark.write_text('', encoding='utf-8')
                return 'fail'
            try:
                mark.write_text(json.dumps({'at': now, 'pid': pid}), encoding='utf-8')
            except OSError:
                pass   # 标记里留的是任务栏自己的 pid：只会更保守地当「还在跑」
            return 'started'
    except OSError:
        return 'fail'


def parse_args(args: list) -> dict:
    if not args or args[0].lower() not in ('agy', 'claude'):
        raise ValueError('目标引擎只认 agy 或 claude')
    target = 'Agy' if args[0].lower() == 'agy' else 'Claude'
    model = None
    only = []
    force_bg = False
    dry_run = False
    i = 1
    while i < len(args):
        a = args[i]
        if a == '--all':
            force_bg = True
            i += 1
        elif a == '--dry-run':
            dry_run = True
            i += 1
        elif a == '--notify-tui':
            i += 1
        elif a == '--model':
            if i + 1 >= len(args) or not args[i + 1].strip():
                raise ValueError('--model 缺模型编号')
            model = args[i + 1].strip()
            i += 2
        elif a == '--only':
            i += 1
            start = i
            while i < len(args) and not args[i].startswith('--'):
                only.append(args[i].strip())
                i += 1
            if i == start:
                raise ValueError('--only 缺部门名')
        else:
            raise ValueError('不认识的参数：%s' % a)
    return {'target': target, 'model': model, 'only': only, 'force_bg': force_bg, 'dry_run': dry_run}


def taskbar_alive(now: Optional[float] = None) -> bool:
    now = time.time() if now is None else float(now)
    hb = paths.cache_dir() / 'tui-heartbeat'
    try:
        return 0 <= now - hb.stat().st_mtime <= HEARTBEAT_MAX_AGE
    except OSError:
        return False


def agy_model_quota(model_override: Optional[str], now: float) -> tuple:
    """接替预检和任务栏「按 T」提示共用的模型与额度判定：(模型, 问题列表, 有没有这个桶的额度数据)。只读本机文件。"""
    try:
        use_model = model_override or agy.default_model()
        if not agy.is_agy_model(use_model):
            raise agy.AgyError('不认识的 agy 模型：%r（不能把 Claude 专用模型名拿去跑 agy）' % (use_model,))
        b = agy.bucket(use_model)
    except agy.AgyError as e:
        return model_override or '', [str(e)], False
    agy_lim = render.read_helper_limits(now, with_resets=True).get('agy')
    bdata = agy_lim.get(b) if isinstance(agy_lim, dict) else None
    full = ['agy 的 %s 桶 %s 额度已用完（%d%%）' % (b, label, pct) for label, pct in (bdata or {}).get('pools') or () if pct >= 100]
    return use_model, full, bool(bdata)


def _preflight_agy(model_override: Optional[str], now: float, dry_run: bool = False) -> tuple:
    problems, hints = [], []
    use_model = model_override
    try:
        rc, _, _ = ext.agy_out(['--version'])
        if rc != 0:
            problems.append('agy 命令退出码 %d' % rc)
    except ext.ExtError as e:
        problems.append('agy 还没装好或起不来：%s' % e)
        return False, problems, hints, use_model or ''

    try:
        rc_login, out_login, _ = ext.agy_out(['login', '--status'])
        if rc_login != 0:
            problems.append('agy 尚未登录：%s' % (out_login.strip() or ('退出码 %d' % rc_login)))
    except ext.ExtError as e:
        problems.append('查不到 agy 登录状态：%s' % e)

    use_model, mq_problems, has_data = agy_model_quota(model_override, now)
    refreshed = False
    if not dry_run and not mq_problems and not has_data:
        if agy.refresh_usage(now=now):
            refreshed = True
            use_model, mq_problems, has_data = agy_model_quota(model_override, now)
    problems += mq_problems
    if not mq_problems and not has_data:
        hints.append('提示：agy 额度查不准（未读到 %s 所在桶额度数据，已放行；可运行 `superclaude agy-usage` 核对）' % (use_model or 'agy',))
    if not model_override:
        try:
            doc_p = roster.load()
            planned_set = []
            for p in doc_p.get('people', ()):
                pm = roster.planned_agy_model(doc_p, p)
                if pm and pm != use_model and pm not in planned_set:
                    planned_set.append(pm)
            for pm in planned_set:
                _, pm_probs, pm_has = agy_model_quota(pm, now)
                if not dry_run and not pm_probs and not pm_has and not refreshed:
                    if agy.refresh_usage(now=now):
                        refreshed = True
                        _, pm_probs, pm_has = agy_model_quota(pm, now)
                for pr in pm_probs:
                    if pr not in problems:
                        problems.append(pr)
                if not pm_probs and not pm_has:
                    h = '提示：agy 额度查不准（未读到 %s 所在桶额度数据，已放行；可运行 `superclaude agy-usage` 核对）' % pm
                    if h not in hints:
                        hints.append(h)
        except roster.LOAD_ERRORS:
            pass

    if not taskbar_alive(now):
        problems.append('任务栏没开着（最近两分钟无刷新心跳；接替期间轮转靠任务栏驱动，请先打开 superclaude）')

    try:
        rc_txt = ext.agy_out(['remote-control', 'status'])[1]
        if 'not running' in rc_txt.lower():
            hints.append('提示：手机网页接续空闲会话需运行 `agy remote-control start`（不影响本机接替）')
    except ext.ExtError:
        pass
    return not problems, problems, hints, use_model or ''


def _plan_person(p: dict, target: str, by_sid, force_bg: bool, doc: dict) -> tuple:
    want = roster.target_engine(doc, p)
    if want != target:
        return 'pinned', '固定在 %s 上' % want
    if p.get('engine', 'Claude') == want:
        return 'already', '已在 %s 上' % want
    if want == 'Agy':
        sid = p.get('sid')
        if not sid:
            return 'switch', '还没有会话（直接按 Agy 建交接信）'
        s_map = by_sid if isinstance(by_sid, dict) else status._parse(by_sid)['by_sid']
        why = agyrun.claude_switch_blocker(p, s_map.get(sid) or {}, force_bg=force_bg)
        return ('defer', why) if why else ('switch', '可立即切换')
    if agyrun.is_busy(p['id']):
        return 'defer', '正在忙'
    return 'switch', '可立即切回 Claude'


def _idle_claude_bg(s: Optional[dict], rows: list, doc: dict) -> Optional[dict]:
    if not s or s.get('engine', 'Claude') != 'Claude' or not s.get('sid'):
        return None
    if roster.target_engine(doc, s) != 'Agy':
        return None
    agent = resume._agent(rows, s['sid']) or {}
    if agent.get('status') in ('busy', 'waiting') or agent.get('state') == 'working':
        return None
    if agent.get('pid') and agent.get('kind') == 'background' and agent.get('id'):
        return agent
    return None


def _plan_idle_claude_staff(staff_list: list, rows: list, doc: dict) -> list:
    return [s['id'] for s in staff_list if _idle_claude_bg(s, rows, doc)]


def _stop_idle_claude_staff(staff_list: list, rows: list, doc: dict, force_bg: bool = False) -> list:
    """开头那份快照里就不该停的人直接跳过；真要停的人才拿锁现查一次（不走 status.lock）。"""
    from . import call, moved
    planned = set(_plan_idle_claude_staff(staff_list, rows, doc))
    stopped = []
    for s in staff_list:
        if s['id'] not in planned:
            continue
        try:
            lock = call._take_lock(s.get('dept', ''), s['name'])
        except call._CallError:
            continue
        try:
            try:
                rows_now = ext.agents(True)
                moved.adopt(roster.load(), status._parse(rows_now))
                doc_now = roster.load()
                cur = roster.by_id(doc_now, s['id'])
            except (ext.ExtError,) + roster.LOAD_ERRORS:
                continue
            agent = _idle_claude_bg(cur, rows_now, doc_now)
            if agent:
                if not force_bg:
                    name = agent.get('name') or cur.get('session') or cur['name']
                    if ext.attached(agent['id'], name, cur['sid']) is not False:
                        continue
                try:
                    ext.stop(agent['id'])
                    stopped.append(cur['id'])
                except ext.ExtError:
                    pass
        finally:
            lock.close()
    return stopped


def run(args: list, now: Optional[float] = None) -> tuple:
    now = time.time() if now is None else float(now)
    notify = '--notify-tui' in (args or ())
    target_hint = args[0] if args else ''
    try:
        code, msg = _run_inner(args, now)
    except Exception as e:
        code, msg = 1, '接替异常：%s' % e
    if notify:
        try:
            write_result(target_hint, code, msg, now=time.time())
        except OSError:
            pass
    return code, msg


def _run_inner(args: list, now: float) -> tuple:
    try:
        opts = parse_args(args)
    except ValueError as e:
        return 2, '用法错：%s' % e
    if not opts['dry_run'] and roster.caller_sid():   # 任务栏起的后台进程已剥掉身份变量
        return 1, '接替只能由老板在任务栏按 T 或在自己的终端跑'
    try:
        doc = roster.load()
    except roster.LOAD_ERRORS as e:
        return 1, str(e)

    known_depts = [d['name'] for d in doc.get('depts', ()) if d.get('name') != '外包 Agent']
    bad_depts = [d for d in opts['only'] if d not in known_depts]
    if bad_depts:
        return 1, '花名册里没有这些业务部门：%s' % '、'.join(bad_depts)

    target = opts['target']
    explicit_model = opts['model']
    lines = []
    if target == 'Agy':
        ok, problems, hints, _ = _preflight_agy(explicit_model, now, dry_run=opts['dry_run'])
        if not ok:
            return 1, '接替预检未通过，整个不动：\n' + '\n'.join('• ' + x for x in problems)
        lines.extend(hints)

    if not opts['dry_run']:
        from . import moved
        try:
            moved.adopt(roster.load(), status.snapshot(max_age=0))
            doc = roster.load()
        except roster.LOAD_ERRORS as e:
            return 1, str(e)

    try:
        rows = ext.agents(True)
    except ext.ExtError:
        rows = []

    scope_depts = set(opts['only']) if opts['only'] else set(known_depts)
    include_console = not opts['only']
    primary = [p for p in roster.people(doc)
               if (p.get('role') == 'console' and include_console)
               or (p.get('role') == 'leader' and p.get('dept') in scope_depts)]
    staffs = [p for p in roster.people(doc) if p.get('role') == 'staff' and p.get('dept') in scope_depts]

    def update_scope(d):
        if opts['only']:
            for dept in d.get('depts', ()):
                if dept.get('name') in scope_depts:
                    dept['engine'] = target
        else:
            d['engine'] = target
            for dept in d.get('depts', ()):
                dept.pop('engine', None)

    planned_doc = json.loads(json.dumps(doc))
    update_scope(planned_doc)

    by_sid = status._parse(rows)['by_sid']
    planned_skip = []
    for p in primary:
        act, why = _plan_person(p, target, by_sid, opts['force_bg'], planned_doc)
        if act == 'pinned':
            continue
        tag = '切换' if act == 'switch' else '已就位' if act == 'already' else '暂不换'
        lines.append('• %s（%s）：%s — %s' % (roster.title(p), p['id'], tag, why))
        if act == 'defer':
            planned_skip.append((p, why))

    if opts['dry_run']:
        if target == 'Agy':
            would_stop = _plan_idle_claude_staff(staffs, rows, planned_doc)
            lines.append('演练将停闲置员工旧 Claude 后台会话：%s' % ('、'.join(would_stop) if would_stop else '无'))
        lines.append('（--dry-run 演练，未改花名册、未停任何会话）')
        pinned = [(p, roster.target_engine(planned_doc, p)) for p in primary + staffs if roster.target_engine(planned_doc, p) != target]
        pin_tail = ('；钉住没动：' + '、'.join('%s（%s）' % (roster.title(p), eng) for p, eng in pinned)) if pinned else ''
        tail = (('这次没换的人：' + '、'.join('%s（%s：%s）' % (roster.title(p), p['id'], w) for p, w in planned_skip)) if planned_skip else '全部换完') + pin_tail
        lines.append(tail)
        return 0, '\n'.join(lines)

    doc = roster.update(update_scope)
    for p in primary + staffs:   # 目标改了：上一回「没切到 agy」的说明作废，还切不上的送信节拍会重写
        if roster.target_engine(doc, p) == target and agyrun.read_state(p['id']).get('align_skip'):
            agyrun.update_state(p['id'], align_skip='')

    if target == 'Agy':
        for p in primary + staffs:   # 换回 Agy 就是放弃切回：「切回结果不明」的暂停、「没切回 Claude」的说明一起清掉
            if roster.target_engine(doc, p) != 'Agy':
                continue
            why = str(agyrun.read_state(p['id']).get('last_error') or '') if p.get('engine') == 'Agy' else ''
            if why == agyrun.SWITCHBACK_UNSURE:   # 清之前留一行：那次切回可能已起了新的 Claude 后台会话
                job = re.search(r'后台编号 ([^\s，,（）()]+)', str(agyrun.read_state(p['id']).get('switchback_note') or ''))
                try:
                    with open(str(paths.cache_dir() / 'takeover.log'), 'a', encoding='utf-8') as f:
                        f.write('[%s] %s 切回结果不明的暂停被接替清掉，若有多出的 Claude 后台会话请核对%s\n' % (
                            time.strftime('%Y-%m-%d %H:%M:%S'), p['id'], '（后台编号 %s）' % job.group(1) if job else ''))
                except OSError:
                    pass
                agyrun.clear_pause(p['id'])
            elif why.startswith(agyrun.SKIPPED_BACK):
                agyrun.update_state(p['id'], last_state='ok', last_error='')
        stopped_staff = _stop_idle_claude_staff(staffs, rows, force_bg=opts['force_bg'], doc=doc)
        if stopped_staff:
            lines.append('已停闲置员工旧 Claude 后台会话：%s（等 leader call 时自动对齐）' % '、'.join(stopped_staff))

    not_switched = []
    targets_to_align = list(primary) + (staffs if target == 'Claude' else [])
    for p in targets_to_align:
        want_p = roster.target_engine(doc, p)
        if want_p != target:
            continue
        try:
            if want_p == 'Claude' and p.get('engine') == 'Agy':
                agyrun.clear_pause(p['id'])   # 再按 T 就是人看过了：清掉「切回结果不明」的暂停再试
            res, detail = agyrun.align_person(p['id'], force_bg=opts['force_bg'], model_override=explicit_model,
                                              now=now, wait_grace=True)
            if 'agy 状态没写进' in detail:
                lines.append('• %s（%s）：%s' % (roster.title(p), p['id'], detail))
            doc_cur = roster.load()
            cur = roster.by_id(doc_cur, p['id'])
            if cur and cur.get('engine', 'Claude') != roster.target_engine(doc_cur, cur):
                not_switched.append((cur, detail))
        except Exception as e:
            not_switched.append((p, '对齐异常：%s' % e))

    mail.maybe_start(now)
    pinned_now = [(p, roster.target_engine(doc, p)) for p in primary + staffs if roster.target_engine(doc, p) != target]
    pin_now_tail = ('；钉住没动：' + '、'.join('%s（%s）' % (roster.title(p), eng) for p, eng in pinned_now)) if pinned_now else ''
    tail = (('这次没换的人：' + '、'.join('%s（%s：%s）' % (roster.title(p), p['id'], w) for p, w in not_switched)) if not_switched else '全部换完') + pin_now_tail
    lines.append(tail)
    return 0, '\n'.join(lines)
