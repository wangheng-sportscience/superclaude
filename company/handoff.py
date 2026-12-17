"""换班：一个人背后的会话换成新开的。新会话先读岗位文件接手，旧会话留着、下岗。外部命令一律经 ext。"""
import re
import time
from typing import Optional

from . import call, card, ext, moved, paths, posts, roster, status

POST_FRESH = 7200   # 岗位文件比会话最后一次动静早不超过这么多秒才算最新
QUIET_OK = 1800     # 状态报不上来（status 为空）的会话，这么多秒没动静就不算在忙

BRIEF = (
    '这是一次换班：你接替会话「{old}」做「{title}」。旧会话还留着，但已经不在岗位上。\n'
    '1. 先读岗位文件 {post}，再读 {reports} 下最近三份汇报。{leader_extra}别的文件用到再读，不要一开始就通读。\n'
    '2. 把「我理解的现状和下一步」写进 {report}：第一行只写「等验收」，下面分「现状」「下一步」「我拿不准的」三段，每段几行。'
    '上一份汇报的「## 要老板定」小节里还有没定的事时，把那几行原样抄到这份的末尾，小节名照旧（「等你的事」清单只看最新一份汇报）。\n'
    '3. 写完接着做岗位文件「下一步」里不用等老板点头的第一件，照常汇报。要他点头的事照旧等他。\n'
    '岗位文件里缺东西、又非问不可时，可以用跨会话消息问旧会话「{old}」；它的历史很长，问一次很贵，能不问就不问。')
LEADER_EXTRA = ('你是 leader：再看花名册 {roster} 里本部门员工的 expect_report（派出去还没交的活），和岗位文件里写的待拍板页上还没回的事；'
                '验收完、没有下一件的员工用 `superclaude archive <编号>` 收工。')
_POST_HINT = '先把岗位文件更新到最新（现状、下一步、踩过的坑），再换班。'


def _resolve(spec, doc, caller, verb='换'):
    """认人，返回（人，''）或（None，为什么）。不写 → 调用者自己；部门/名字；调用者有部门 → 本部门的这个名字；
    都不是 → 部门为空（如总裁办公室）。按名字找不到再按编号找：开工卡上写的是 `<编号>`。"""
    spec = (spec or '').strip()
    if not spec:
        if not caller:
            return None, '认不出你是谁（花名册里没有这个会话）。请写明%s谁：部门/名字，或者编号。' % verb
        p = caller
    else:
        parts = re.split('[/／]', spec, 1)
        dept, name = (parts[0].strip(), parts[1].strip()) if len(parts) == 2 else ((caller or {}).get('dept', ''), spec)
        p = roster.find(doc, dept, name) or roster.by_id(doc, spec)
        if not p:
            return None, '花名册里没有「%s」。请写成 部门/名字，或者写编号。' % spec
    if p['role'] == 'helper':
        return None, '「%s」是外包 Agent，没有会话可%s。' % (roster.title(p), verb)
    return p, ''


def _fresh():
    """现查状态，先认领刚转到后台的会话再读花名册（同 call._call）。"""
    snap = status.snapshot(max_age=0)
    moved.adopt(roster.load(), snap)
    return roster.load(), snap


def restored_claude_config(p: dict, doc: Optional[dict] = None) -> tuple:
    """从 Agy 换回 Claude 时优先按花名册 models 规划配置，未配字段回退切走前保存的 Claude model / effort；原本就在 Claude 上则保持现值、缺项再走规划。"""
    from . import agy
    plan_m, plan_e = roster.planned_claude_config(doc, p)
    if p.get('engine', 'Claude') == 'Claude' and 'claude_model' not in p:
        m = p.get('model')
        if m and agy.is_agy_model(m):
            m = None
        m = m or plan_m or roster.DEFAULT_MODEL.get(p.get('role'), 'sonnet')
        e = p.get('effort') or plan_e
        return m, e
    cm = plan_m or p.get('claude_model')
    if not cm or agy.is_agy_model(cm):
        cm = roster.DEFAULT_MODEL.get(p.get('role'), 'sonnet')
    if plan_e is not None:
        ce = plan_e
    elif 'claude_effort' in p:
        ce = p.get('claude_effort') or None
    else:
        ce = 'high' if p.get('role') == 'staff' else None
    return cm, ce


def save_claude_config(cur: dict) -> None:
    if cur.get('engine', 'Claude') == 'Claude' and 'claude_model' not in cur:
        cur['claude_model'] = cur.get('model') or ''
        cur['claude_effort'] = cur.get('effort') or ''
    cur.pop('effort', None)


def apply_restored_claude_config(cur: dict, c_model: Optional[str], c_effort: Optional[str]) -> None:
    cur['engine'] = 'Claude'
    if c_model:
        cur['model'] = c_model
    else:
        cur.pop('model', None)
    if c_effort:
        cur['effort'] = c_effort
    else:
        cur.pop('effort', None)
    cur.pop('claude_model', None)
    cur.pop('claude_effort', None)


def run(spec: Optional[str], force: bool = False, from_run_loop: bool = False) -> tuple:
    """（退出码，话）。0 已换（含新会话已起、花名册没改上）；1 没换。"""
    me = roster.caller_sid()
    try:
        doc, _ = _fresh()
        p, msg = _resolve(spec, doc, roster.by_sid(doc, me) if me else None)
        if not p:
            return 1, msg
        lock = call._take_lock(p.get('dept', ''), p['name'])   # 和 call、对话位同一把锁：同一个人只起一份新会话
        try:
            doc, snap = _fresh()   # 拿到锁之后再现查：等锁之前别人可能刚派过活、换过会话
            return _handoff(roster.by_id(doc, p['id']), snap, me, force=force, from_run_loop=from_run_loop)
        finally:
            lock.close()
    except (call._CallError,) + roster.LOAD_ERRORS as e:   # 都在新会话起来之前；起来之后的错 _handoff 自己兜住
        return 1, str(e)


def _handoff(p, snap, me, force: bool = False, from_run_loop: bool = False) -> tuple:
    if not p:
        return 1, '这个人已经不在花名册上了。'
    title, sid = roster.title(p), p.get('sid')
    cur_eng = p.get('engine', 'Claude')
    doc_now = roster.load()
    want_eng = roster.target_engine(doc_now, p)
    if cur_eng == 'Agy' and not from_run_loop:
        from . import agyrun
        if agyrun.is_busy(p['id']):
            if me and sid and me == sid:
                agyrun.mark_handoff_after_turn(p['id'])
                return 0, '已登记本轮后换班：「%s」当前这一轮一结束立刻换新会话接手。' % title
            return 1, '「%s」没有换：它在忙，等它空闲再换。' % title
        if sid and not (me and me == sid):
            busy_state = agyrun.check_agy_conversation_busy(p['id'], sid, wait_grace=True)
            if busy_state == 'uncertain':
                return 1, '「%s」没有换：查不准这个 agy 会话是不是正在别处打开着，稍后再试。' % title
            if busy_state == 'active':
                return 1, '「%s」没有换：这个 Agy 会话正在别处打开着，先关掉那边再换。' % title
    if not sid and cur_eng != 'Agy':
        return 1, '「%s」花名册里没有会话 ID，没有可换的会话。还没开过的，在任务栏点它按回车新开；只记了会话名的，请总裁办公室核对花名册。' % title
    if snap.get('stale') and cur_eng == 'Claude':
        return 1, '现在查不到会话状态，没有换班。稍后再试。'
    post = paths.post_file(p['id'])
    now = time.time()
    if force:
        post = posts.ensure_post(p)
    else:
        try:
            mtime = post.stat().st_mtime
            miss = posts.missing_sections(post.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return 1, '没有换班：岗位文件 %s 不在或读不了。%s' % (post, _POST_HINT)
        if miss:
            return 1, '没有换班：岗位文件 %s 缺这几栏：%s。%s' % (post, '、'.join(miss), _POST_HINT)
        if cur_eng == 'Claude' and min(now, status.last_active(sid) or now) - mtime > POST_FRESH:
            return 1, '没有换班：岗位文件 %s 已经 %d 分钟没改过了。%s' % (post, (now - mtime) // 60, _POST_HINT)
    s = (snap['by_sid'].get(sid) or {}) if sid else {}
    quiet = s.get('nostatus') and sid and now - (status.last_active(sid) or now) > QUIET_OK
    if cur_eng == 'Claude' and s.get('busy') and not quiet and me != sid:
        return 1, '「%s」没有换：它在忙，等它空闲再换。' % title

    if want_eng == 'Agy':
        from . import agy, agyrun, mail
        if cur_eng == 'Claude' and s.get('alive'):
            if s.get('kind') != 'background' or not s.get('job'):
                if not (me and sid and me == sid):
                    return 1, '「%s」没有换：原 Claude 会话开在别的窗口里，请先退出那个窗口。' % title
            elif not (me and sid and me == sid):
                att = ext.attached(s['job'], s.get('name') or p.get('session') or p['name'], sid)
                if att is None:
                    return 1, '「%s」没有换：查不到有没有人接着，稍后再试。' % title
                if att:
                    return 1, '「%s」没有换：有人接着这个后台会话，请先在那个窗口退出再换。' % title
                try:
                    ext.stop(s['job'])
                except ext.ExtError as e:
                    return 1, '「%s」没有换：旧后台会话停不掉：%s' % (title, e)
        tail_file = agyrun.write_prev_tail(p['id'], sid, old_engine=cur_eng)
        full_file = agyrun.write_prev_full(p['id'], sid) if cur_eng == 'Claude' else None
        sent = time.time()
        has_full = cur_eng == 'Claude' and full_file is not None
        hid = agyrun.new_handover_id() if has_full else ''
        report = posts.new_report_path(p['id'])
        pinned_model = p.get('model') if agy.is_agy_model(p.get('model')) else None
        use_model = agy.resolve_model(pinned_model, roster.planned_agy_model(doc_now, p))
        extra = LEADER_EXTRA.format(roster=paths.roster_file()) if p['role'] == 'leader' else ''
        notes = []
        if tail_file:
            notes.append('上一任最近对话摘录 %s' % tail_file)
        if full_file:
            notes.append('整段旧对话全文 %s' % full_file)
        tail_note = ('同时读' + '、'.join(notes) + '。') if notes else ''
        text = ('这是一次 agy 换班：你接替「%s」做「%s」。\n'
                '1. 先读岗位文件 %s，再读 %s 下最近三份汇报。%s%s\n'
                '2. 把「我理解的现状和下一步」写进 %s（首行写「等验收」），接着做下一步第一件事。'
                % (sid[:8] if sid else title, title, post, paths.reports_dir(p['id']), tail_note, extra, report))
        if cur_eng == 'Claude' and full_file:
            text += '\n3. ' + agyrun.handover_rules_text(p, full_file, agyrun.checklist_file(p['id']))
        # 交接类残信，排在已有信前面：新会话第一轮先读岗位文件和上一任摘录；没轮转就切回 Claude 时清残信会删掉它
        h_mail = mail.enqueue(p['id'], text, sender='系统换班', kind='handover', now=sent, prepend=True)

        def set_agy_handoff(d):
            cur = roster.by_id(d, p['id'])
            save_claude_config(cur)
            roster.set_agy_sid(d, p['id'], None)
            cur['engine'] = 'Agy'
            if pinned_model:
                cur['model'] = pinned_model
            else:
                cur.pop('model', None)
            cur['expect_report'], cur['expect_at'] = str(report), sent

        try:
            roster.update(set_agy_handoff)
        except BaseException:
            try:
                h_mail.unlink()
            except OSError:
                pass
            raise
        try:
            mail.purge_residual(p['id'], keep=h_mail)
        except OSError as e:
            mail._append_failed_log('[%s] %s 换班清残信失败：%s\n' % (time.strftime('%m-%d %H:%M:%S'), p['id'], e))
        msg = '已换班：「%s」已在 agy 上开新会话接手（模型 %s），交接信已投进信箱，汇报将写进 %s。' % (title, use_model, report)
        try:
            agyrun.update_state(p['id'], align_skip='', failures=0, paused=False, last_state='ok', last_error='',
                                handover_stage='wait_turn' if has_full else '', handover_id=hid,
                                handover_at=sent if has_full else 0.0,
                                reconcile_started_at=0.0, handoff_after_turn=False,
                                last_turn_at=0.0, last_turn_sid='')   # 旧的暂停和换班标记不带进新会话
        except OSError as e:
            msg += 'agy 状态没写进（%s），任务栏可能还挂着旧的暂停。' % e
        try:
            if cur_eng == 'Claude':
                agyrun.prepare_handover_files(p['id'])
            else:
                agyrun.cleanup_reconcile_temp_files(p['id'])
        except OSError as e:
            mail._append_failed_log('[%s] %s 换班准备交接文件失败：%s\n' % (time.strftime('%m-%d %H:%M:%S'), p['id'], e))
        if cur_eng == 'Claude' and not snap.get('stale'):
            agyrun.stop_idle_old_claude_sessions(p, snap.get('by_sid') or {})
        mail.maybe_start()
        if me and sid and me == sid:
            msg += '你这一轮说完就停下，别再派活或改文件。'
        return 0, msg

    old = s.get('name') or p.get('session') or (sid[:8] if sid else 'agy')
    c_model, c_effort = restored_claude_config(p, doc=doc_now)
    tail_note_c = ''
    if cur_eng == 'Agy':
        from . import agyrun, mail
        tail_file_c = agyrun.write_prev_tail(p['id'], sid, old_engine='Agy')
        if tail_file_c:
            tail_note_c = '同时先读上一任 agy 会话最近对话摘录 %s。' % tail_file_c
    name = '%s-%s' % (title.replace(' · ', '-'), time.strftime('%m%d-%H%M'))
    report = posts.new_report_path(p['id'])
    extra = (tail_note_c + (LEADER_EXTRA.format(roster=paths.roster_file()) if p['role'] == 'leader' else ''))
    text = BRIEF.format(old=old, title=title, post=post, reports=paths.reports_dir(p['id']), leader_extra=extra, report=report)
    card.mark_starting(name, p['id'])   # 新会话还没有 ID，开工卡靠名字认人
    try:
        job = ext.bg_new(name, text, c_model, c_effort, remote=p.get('role') in ext.REMOTE_ROLES)
    except ext.ExtError as e:
        if str(e).startswith('命令起不来：'):
            return 1, '没能在后台起新会话，没有换班：%s' % e
        return 1, '没拿到新会话后台编号（可能已起，先核对 claude agents 里有没有「%s」再决定是否重试）：%s' % (name, e)
    sent = time.time()
    # 新会话已经起来了：后面出任何错都不能报没换，否则会再换一次、多开一份
    try:
        from . import agyrun, mail
        new_sid = call._find_sid(job)
        if cur_eng == 'Agy':
            def finish_to_claude(d):
                cur = roster.by_id(d, p['id'])
                apply_restored_claude_config(cur, c_model, c_effort)
                call._record(d, p['id'], report, sent, name, new_sid)

            roster.update(finish_to_claude)
        else:
            if not new_sid:
                raise LookupError('没查到它的会话 ID')
            roster.update(lambda d: call._record(d, p['id'], report, sent, name, new_sid))   # 旧 ID 进 old_sids
        try:
            mail.purge_residual(p['id'])
        except OSError as e:
            mail._append_failed_log('[%s] %s 换班清残信失败：%s\n' % (time.strftime('%m-%d %H:%M:%S'), p['id'], e))
        try:
            agyrun.clear_handover_state(p['id'])
            if cur_eng == 'Agy':
                agyrun.update_state(p['id'], align_skip='', failures=0, paused=False,
                                    last_state='ok', last_error='', handoff_after_turn=False)
            else:
                agyrun.update_state(p['id'], handoff_after_turn=False)
        except OSError as e:
            mail._append_failed_log('[%s] %s 换班清交接状态失败：%s\n' % (time.strftime('%m-%d %H:%M:%S'), p['id'], e))
        if not snap.get('stale'):
            agyrun.stop_idle_old_claude_sessions(p, snap.get('by_sid') or {})
        if cur_eng == 'Agy' and not new_sid:
            return 0, '已切回 Claude 并起新会话（后台编号 %s，模型 %s），暂未查到会话 ID，请总裁办公室核对。' % (job, c_model or '默认')
    except Exception as e:
        return 0, '新会话已起（后台编号 %s），花名册没改上，请总裁办公室核对；别再换一次。\n新会话名「%s」；原因：%s' % (job, name, e)
    msg = ('已换班：「%s」现在由新会话「%s」负责（后台编号 %s，模型 %s）。它先读岗位文件，把「我理解的现状和下一步」写进 %s'
           '（任务栏上这一行会显示等验收）。旧会话「%s」留着没停，已经下岗。' % (title, name, job, c_model or '默认', report, old))
    if me and sid and me == sid:
        msg += '你这一轮说完就停下，别再派活或改文件。'
    return 0, msg


def archive_cmd(spec: Optional[str]) -> tuple:
    """收工（退出码，话）。0 已收工；1 没收工。在忙、开在别的窗口里的不收；后台会话停掉（不删），停不掉照样收工。"""
    me = roster.caller_sid()
    try:
        doc, _ = _fresh()
        p, msg = _resolve(spec, doc, roster.by_sid(doc, me) if me else None, '收工')
        if not p:
            return 1, msg
        lock = call._take_lock(p.get('dept', ''), p['name'])
        try:
            doc, snap = _fresh()   # 拿到锁之后再现查：同 run
            return _archive(roster.by_id(doc, p['id']), snap)
        finally:
            lock.close()
    except (call._CallError,) + roster.LOAD_ERRORS as e:
        return 1, str(e)


def _archive(p, snap) -> tuple:
    if not p:
        return 1, '这个人已经不在花名册上了。'
    title = roster.title(p)
    if p['role'] != 'staff':
        return 1, '「%s」没有收工：leader 和总裁办公室不能收工，要换人用 superclaude handoff。' % title
    from . import mail
    if p.get('engine') == 'Agy':
        from . import agyrun
        if agyrun.is_busy(p['id']):
            return 1, '「%s」没有收工：它在忙，等它停下再收工。' % title
        for f, _ in mail.pending_mails(p['id']):
            mail._log_mail_failure(p, '收工时还没送', mail.move_mail(f, 'failed') or f, time.time())
        try:
            agyrun.clear_handover_state(p['id'])
        except OSError:
            pass
        roster.update(lambda d: roster.archive(d, p['id']))
        return 0, ('已收工：「%s」不再显示在任务栏。岗位文件 %s 和汇报 %s/ 都留着；未送信件已归入 failed/。'
                   % (title, paths.post_file(p['id']), paths.reports_dir(p['id'])))
    if snap.get('stale'):
        return 1, '现在查不到会话状态，没有收工。稍后再试。'
    s = snap['by_sid'].get(p.get('sid')) or {}
    if s.get('busy'):
        return 1, '「%s」没有收工：它在忙，等它停下再收工。' % title
    job = None
    if s.get('alive'):
        if s.get('kind') != 'background' or not s.get('job'):
            return 1, '「%s」没有收工：它开在别的窗口里，先在那个窗口退出再收工。' % title
        att = ext.attached(s['job'], s.get('name') or p.get('session') or p['name'], p.get('sid'))
        if att is None:
            return 1, '「%s」没有收工：查不到有没有人接着，稍后再试。' % title
        if att:
            return 1, '「%s」没有收工：有人接着这个后台会话，先在那个窗口退出再收工。' % title
        job = s['job']
    warn = ''
    if job:
        try:
            ext.stop(job)
        except ext.ExtError as e:
            warn = '后台会话没停掉：%s。请自己停（claude stop %s）。\n' % (e, job)
    for f, _ in mail.pending_mails(p['id']):   # 不分引擎：收工后没人送，留着只会让平时模式一直起进程
        mail._log_mail_failure(p, '收工时还没送', mail.move_mail(f, 'failed') or f, time.time())
    roster.update(lambda d: roster.archive(d, p['id']))
    ended = '后台会话已停（没删）' if job and not warn else '后台会话还在跑' if job else '没有在跑的会话'
    return 0, warn + ('已收工：「%s」不再显示在任务栏。岗位文件 %s 和汇报 %s/ 都留着；%s。'
                      '以后 superclaude call 同一个名字，会接着用这个编号和岗位文件，开新会话。'
                      % (title, paths.post_file(p['id']), paths.reports_dir(p['id']), ended))
