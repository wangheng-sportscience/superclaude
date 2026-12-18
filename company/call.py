"""leader 叫员工：先判断怎么叫（decide），再执行（call）。外部命令一律经 ext。"""; import copy, errno, fcntl, hashlib, re, time; from contextlib import contextmanager; from . import agy, card, ext, moved, paths, posts, roster, status
WAKE_LIMIT, RETRY_GAP, LOOKUP_DEADLINE = 150000, 1.5, 20; RULES = '——公司的规矩——'; ROSTER_CHANGED, SESSION_FAILED = '花名册已经改了', '会话出错了'
NOT_BACKGROUND, NO_JOB_ID = '在跑的不是后台会话（窗口开着送不进）', '会话没有后台编号'; GIVE_UP_SKIPS = (ROSTER_CHANGED, SESSION_FAILED, NO_JOB_ID)
class _CallError(Exception): pass
class _SwitchedToAgy(_CallError): pass
def wan(n) -> str: return '%d 万' % (n // 10000) if n >= 10000 else '不到 1 万'
def brief(task, target, caller, report_path, post_path) -> str:
    lines = [task, '', RULES, '这件事是「%s」派给你的，你的岗位是「%s」。' % (roster.title(caller) if caller else '老板', roster.title(target)), '开工前先读你的岗位文件：%s' % post_path, '做完或做不下去时：',
             '1. 把汇报写进文件 %s 。第一行只写四种状态之一：做完了 / 等回答 / 等验收 / 卡住了。' '下面写结论、证据（改了哪些文件、跑了什么检查、结果如何）、还没做的。' '证据要贴实际跑的命令和输出原文：任务里写了验收命令就跑它，没写就说明你是怎么验的；只写「测过了」不算。' % report_path, '2. 更新岗位文件里的「现状」「下一步」「踩过的坑」，没写过的栏目补上。']
    if caller:
        if target.get('engine') == 'Agy' or caller.get('engine') == 'Agy' or roster.caller_is_agy(): lines.append('3. 写完汇报后运行 `superclaude tell %s "<状态、一句结论、汇报文件的路径>"` 给「%s」发一条通知。只发一条。' % (caller['id'], roster.title(caller)))
        else: lines.append('3. 运行 `superclaude find %s` 查到「%s」现在的会话，用跨会话消息给它发一条：状态、一句结论、汇报文件的路径。只发一条。' % (caller['id'], roster.title(caller)))
    if target.get('role') == 'leader': lines.append('要老板拍板的事用 `superclaude ask %s <事项.json>` 上报（写法见开工卡），不写进汇报；其余照开工卡上 leader 的规矩办。' % target['id'])
    else: lines += ['只改这件事需要的文件；要动别的，先写进汇报问 leader。', '不要直接去问老板；需要他拍板的事写进汇报，由 leader 上报。']
    lines.append('超过十分钟的活不要派给子代理。'); return '\n'.join(lines)
def history_tokens(person, ctx_of=status.context_tokens):
    ctx = ctx_of(person['sid'])
    if ctx is None:
        for old in reversed(person.get('old_sids') or []):
            if moved.continued_in(old) == person['sid']:
                ctx = ctx_of(old)
                if ctx is not None: break
    return ctx
def decide(spec, caller, doc, snap, ctx_of, wake=False, target=None) -> dict:
    err = lambda msg: {'how': 'error', 'msg': msg}; parts = re.split('[/／]', spec, 1)
    if target is not None: dept, name = target
    elif len(parts) == 2: dept, name = parts
    elif caller and caller.get('dept'): dept, name = caller['dept'], spec
    else: return err('认不出你是哪个部门的，请写成 部门/名字')
    dept, name = dept.strip(), name.strip()
    if not dept or not name: return err('部门和名字都要写')
    if dept not in [d['name'] for d in doc['depts']]: return err('没有「%s」这个部门。加部门请跟总裁办公室说' % dept)
    if any(p['role'] == 'helper' and p['name'] == name for p in doc['people']): return err('「%s」是外包 Agent，请用 `superclaude assist <agy|grok|deepseek> <你的编号> <任务单文件> --dir <目录>`（放后台跑）。' % name)
    p = roster.find(doc, dept, name)
    if p and caller and p['id'] == caller['id']: return err('不能叫自己')
    if snap.get('stale'): return err('现在查不到会话状态，没有派。稍后再试')
    plan = {'person': p, 'dept': dept, 'name': name}
    if p and not p.get('sid') and p.get('session'): return err('「%s」上次已经派出，但花名册里只有会话名、没有会话 ID。为避免重复，没有派。请核对花名册。' % roster.title(p))
    if not p or not p.get('sid'): return dict(plan, how='new')
    s = snap['by_sid'].get(p['sid'])
    if s and s.get('alive'): return dict(plan, how='online', session=s.get('name') or p.get('session'), state=status.of(p, snap, posts.latest_report(p['id'], with_body=False))[1])
    if not status.session_exists(p['sid'], snap): return dict(plan, how='new', lost=True)
    ctx = history_tokens(p, ctx_of) or 0
    if wake or ctx <= WAKE_LIMIT: return dict(plan, how='wake', ctx=ctx)
    post = paths.post_file(p['id']); return dict(plan, how='fresh' if (post.exists() and not posts.missing_sections(post.read_text(encoding='utf-8'))) else 'refuse', ctx=ctx)
def _find_sid(job):
    start = time.monotonic()
    for i in range(8):
        if i:
            if time.monotonic() - start >= LOOKUP_DEADLINE: break
            time.sleep(RETRY_GAP)
        sid = next((s['sid'] for s in status.snapshot(max_age=0)['all'] if s['job'] == job and s['sid']), None)
        if sid: return sid
    return None
def _record(doc, pid, report, sent, session=None, sid=None):
    p = roster.by_id(doc, pid)
    if not p: raise roster.RosterError('花名册：没有这个编号：%s' % pid)
    p['expect_report'], p['expect_at'] = str(report), sent
    if session is not None: _repoint(doc, pid, session, sid)
def _repoint(doc, pid, session, sid):
    p = roster.by_id(doc, pid)
    if not p: raise roster.RosterError('花名册：没有这个编号：%s' % pid)
    if sid: return roster.set_session(doc, pid, session, sid)
    if p.get('sid'): p.setdefault('old_sids', []).append(p.pop('sid'))
    p['session'] = session
def _take_lock(dept, name, resolving=False):
    h = hashlib.sha256((dept + '\0' + name).encode('utf-8')).hexdigest(); path = paths.cache_dir() / (('call-resolve-%s.lock' if resolving else 'call-%s.lock') % h); title = name if resolving else ('%s · %s' % (dept, name))
    try: path.parent.mkdir(parents=True, exist_ok=True); f = open(str(path), 'a')
    except OSError as e: raise _CallError('没法给「%s」加派活锁（%s）。为避免开出两份会话，这次没派；请检查缓存目录 %s 。' % (title, e, path.parent)) from e
    while True:
        try: fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB); return f
        except OSError as e:
            if e.errno == errno.EINTR: continue
            paths.silent(lambda: f.close())
            if e.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK): raise _CallError('「%s」正在被另一个会话派活，这次没派。过一两分钟看它是不是已经在忙，别马上再叫。' % title) from e
            raise _CallError('没法给「%s」加派活锁（%s）。为避免开出两份会话，这次没派；请检查缓存目录 %s 。' % (title, e, path.parent)) from e
@contextmanager
def _dispatch_lock(spec):
    parts = re.split('[/／]', spec, 1); dept, name = (parts[0].strip() if len(parts) == 2 else None), parts[-1].strip(); resolve = target = None; me = roster.caller_sid()
    try:
        if dept is None:
            resolve = _take_lock(me or '', name, resolving=True); doc = roster.load()
            caller = (roster.by_sid(doc, me) or next((p for p in doc['people'] if p.get('sid') and moved.continued_in(p['sid']) == me), None)) if me else None
            if not caller and me: moved.adopt(doc, status.snapshot(max_age=0)); caller = roster.by_sid(roster.load(), me)
            if not caller or not caller.get('dept'): raise _CallError('认不出你是哪个部门的，请写成 部门/名字')
            dept = caller['dept']
        target = _take_lock(dept, name)
        if resolve: resolve.close(); resolve = None
        yield dept, name
    finally:
        if target: target.close()
        if resolve: resolve.close()
def open_bg(pid) -> str:
    try:
        p = roster.by_id(roster.load(), pid)
        if not p: raise _CallError('这个人已经不在花名册上了。')
        lock = _take_lock(p.get('dept', ''), p['name'])
        try: return _open_bg(pid)
        finally: lock.close()
    except roster.LOAD_ERRORS as e: raise _CallError('花名册读不了，没有开：%s' % e) from e
def _open_bg(pid) -> str:
    doc0 = roster.load(); p0 = roster.by_id(doc0, pid)
    if not p0: raise _CallError('这个人已经不在花名册上了。')
    if p0.get('role') != 'helper' and (p0.get('engine') == 'Agy' or roster.target_engine(doc0, p0) == 'Agy'): raise _SwitchedToAgy('「%s」已切到 agy，未在后台起 Claude 会话。' % roster.title(p0))
    snap = status.snapshot(max_age=0)
    if snap.get('stale'): raise _CallError('现在查不到 Claude 会话状态，没有接进、恢复或新开。请稍后再试。')
    moved.adopt(roster.load(), snap); doc = roster.load(); p = roster.by_id(doc, pid)
    if not p: raise _CallError('这个人已经不在花名册上了。')
    if p.get('role') != 'helper' and (p.get('engine') == 'Agy' or roster.target_engine(doc, p) == 'Agy'): raise _SwitchedToAgy('「%s」已切到 agy，未在后台起 Claude 会话。' % roster.title(p))
    title, sid = roster.title(p), p.get('sid'); s = snap['by_sid'].get(sid) if sid else None
    if s and s.get('kind') == 'background' and s.get('job'): return s['job']
    if s and s.get('alive'): raise _CallError('它开在别的窗口里，没有在后台另起一份。想接进任务栏：到那个窗口，在空的输入框按 ←，几秒后再回这里按回车。')
    if not sid and p.get('session'): raise _CallError('「%s」上次已经派出，但花名册里只有会话名、没有会话 ID。为避免重复，没有开；请让总裁办公室核对花名册。' % title)
    session = title.replace(' · ', '-')
    try:
        if sid and status.has_transcript(sid):
            try: return ext.bg_wake(sid)
            except ext.CopyStarted as e: job, session = e.job, p.get('session') or session
        else: card.mark_starting(session, pid); pm, pe = roster.planned_claude_config(doc, p); job = ext.bg_new(session, None, p.get('model') or pm, p.get('effort') or pe, remote=p.get('role') in ext.REMOTE_ROLES)
    except ext.ExtError as e: raise _CallError('没能在后台起「%s」：%s' % (title, e)) from e
    try: new_sid = _find_sid(job); roster.update(lambda d: _repoint(d, pid, session, new_sid))
    except Exception as e: raise _CallError('已在后台起了「%s」（后台编号 %s），但花名册没记上（%s）。别再按回车，免得再开一份；请让总裁办公室核对花名册。' % (title, job, e)) from e
    return job
def restart_idle(person, prompt=None) -> tuple:
    try: lock = _take_lock(person.get('dept') or '', person['name'])
    except (_CallError, KeyError) as e: return 'skip', str(e)
    try:
        try: doc0 = roster.load(); cur = roster.by_id(doc0, person['id'])
        except roster.LOAD_ERRORS as e: return 'skip', '花名册读不了：%s' % e
        if cur and cur.get('engine') == 'Agy':
            if prompt is None: return 'skip', 'agy 会话无需重连后台进程'
            from . import mail; mail.enqueue(cur['id'], prompt, sender='系统'); mail.maybe_start(); return 'woke', '已投进 agy 信箱排队送达'
        if cur and roster.target_engine(doc0, cur) != cur.get('engine', 'Claude'): return 'skip', '正等待切换引擎'
        sid = person.get('sid')
        if not cur or cur.get('archived') or cur.get('sid') != sid or not sid: return 'skip', ROSTER_CHANGED
        person = cur; from . import resume
        try: rows = ext.agents()
        except ext.ExtError as e: return 'skip', '查不到会话状态：%s' % e
        snap = status._parse(rows)
        if any(x[0] == person['id'] for x in moved.find(doc0, snap)):
            moved.adopt(doc0, snap)
            try: sid = (roster.by_id(roster.load(), person['id']) or {}).get('sid')
            except roster.LOAD_ERRORS as e: return 'fail', '会话已转到后台，花名册读不了：%s' % e
            if not sid: return 'skip', ROSTER_CHANGED
            if sid == person['sid']: return 'fail', '会话已转到后台但花名册没改上'
            person = dict(person, sid=sid)
        agent = resume._agent(rows, sid) or {}; pid = agent.get('pid')
        if pid and agent.get('kind') != 'background': return 'skip', NOT_BACKGROUND
        if pid and not agent.get('id'): return 'skip', NO_JOB_ID
        job = agent.get('id') or sid[:8]
        if agent.get('status') == 'busy' or agent.get('state') == 'working': return 'skip', '会话在忙'
        if agent.get('status') == 'waiting': return 'skip', '会话在等批准'
        if agent.get('state') == 'failed': return 'skip', SESSION_FAILED
        if pid:
            att = ext.attached(job, agent.get('name') or person.get('session') or person['name'], sid)
            if att is None: return 'skip', '查不到有没有人接着'
            if att: return 'skip', '有人接着'
            err = resume.stop_background(job, sid, pid)
            if err: return 'fail', err
        ext.bg_wake(sid, prompt)
    except ext.CopyStarted as e:
        new_sid = _find_sid(e.job)
        try: roster.update(lambda d: _repoint(d, person['id'], person.get('session'), new_sid))
        except roster.LOAD_ERRORS as ue: return 'fail', '另起了一份新会话（后台编号 %s），但花名册没改上：%s' % (e.job, ue)
        return 'copy', '重连时另起了一份新会话（后台编号 %s），花名册已改指它' % e.job
    except ext.ExtError as e: return 'fail', str(e)
    finally: lock.close()
    return 'woke', '重连了（后台编号 %s）%s' % (job, '，没有发新任务' if prompt is None else '，已带上回话')
def _enqueue_agy_call(person, caller, text, report, msg_head, model=None):
    from . import mail; mail.enqueue(person['id'], text, sender=roster.title(caller) if caller else '老板', sender_id=caller['id'] if caller else None); sent = time.time(); msg = '%s\n汇报写在 %s 。' % (msg_head, report)
    def note(d):
        _record(d, person['id'], report, sent)
        if model and agy.is_agy_model(model): (roster.by_id(d, person['id']) or {})['model'] = model
    try: roster.update(note)
    except (roster.RosterError, OSError, AttributeError) as e: msg += '\n注意：信已投进信箱，但花名册没记上（%s）。别再叫一次。' % e
    mail.maybe_start(); return 0, msg
def call(spec, task, model=None, wake=False) -> tuple:
    try:
        with _dispatch_lock(spec) as target: return _call(spec, task, model, wake, target)
    except (_CallError, roster.RosterError) as e: return 1, str(e)
def _call(spec, task, model=None, wake=False, target=None) -> tuple:
    me, snap = roster.caller_sid(), status.snapshot(max_age=0)
    try: moved.adopt(roster.load(), snap); doc = roster.load()
    except roster.RosterError as e: return 1, str(e)
    caller, just_aligned = (roster.by_sid(doc, me) if me else None), False
    if target is not None:
        p_pre = roster.find(doc, target[0].strip(), target[1].strip())
        if p_pre and p_pre.get('role') != 'helper' and roster.target_engine(doc, p_pre) != p_pre.get('engine', 'Claude'):
            if roster.target_engine(doc, p_pre) == 'Agy' and model and not agy.is_agy_model(model): return 1, '不认识的 agy 模型：%s（已在 agy 的人请在 agy 界面 /model 换）' % model
            from . import agyrun; st_align, why_align = agyrun.align_unlocked(p_pre['id'], model_override=model, wait_grace=True)
            if st_align in ('skip', 'fail'): return 1, '「%s」暂无法对齐到目标引擎：%s' % (roster.title(p_pre), why_align)
            just_aligned = st_align == 'aligned'
            if just_aligned: snap = status.snapshot(max_age=0); moved.adopt(roster.load(), snap)
            doc = roster.load(); caller = roster.by_sid(doc, me) if me else None
    p_ex = roster.find(doc, target[0].strip(), target[1].strip()) if target is not None else None
    if p_ex and p_ex.get('role') != 'helper' and p_ex.get('engine') == 'Agy':
        if caller and p_ex['id'] == caller['id']: return 1, '不能叫自己'
        if model and not just_aligned: return 1, '已在 agy 的人不能临时换模型，请在 agy 界面 /model 换'
        post, report = posts.ensure_post(p_ex), posts.new_report_path(p_ex['id']); return _enqueue_agy_call(p_ex, caller, brief(task, p_ex, caller, report, post), report, '已投进「%s」的 agy 信箱。' % roster.title(p_ex))
    plan = decide(spec, caller, doc, snap, status.context_tokens, wake, target); how, p = plan['how'], plan.get('person')
    if just_aligned and p_ex and (how in ('new', 'fresh') or (how == 'error' and not p_ex.get('sid'))): how, p = 'online', p_ex
    if how == 'error': return 1, plan['msg']
    if how == 'refuse': return 4, ('没有派。「%s」原来的会话带着 %s的历史，叫醒它第一轮很贵；它还没有写好的岗位文件，新会话接不了手。\n' '两个办法：加 --wake 叫醒它（贵这一次，让它顺手把岗位文件写好）；或者换个名字叫一个新人，在任务里写清要读哪些文件。' % (roster.title(p), wan(plan['ctx'])))
    added = not p; arch_back = copy.deepcopy(next((x for x in doc.get('archived', []) if x.get('dept', '') == plan['dept'] and x.get('name') == plan['name']), None)) if added else None; restored = arch_back is not None
    want_add = roster.target_engine(doc, arch_back or {'role': 'staff', 'dept': plan['dept']}) if added else ''
    if arch_back and arch_back.get('engine') == 'Agy' and want_add == 'Agy' and model: return 1, '已在 agy 的人不能临时换模型，请在 agy 界面 /model 换'
    if added and want_add == 'Agy' and model and not agy.is_agy_model(model): return 1, '不认识的 agy 模型：%s（已在 agy 的人请在 agy 界面 /model 换）' % model
    if added:
        try: p = roster.find(roster.update(lambda d: roster.add_staff(d, plan['dept'], plan['name'])), plan['dept'], plan['name'])
        except (roster.RosterError, OSError) as e: return 1, str(e)
    title = roster.title(p); cs = caller and snap['by_sid'].get(caller.get('sid')); caller_back = caller and ((cs or {}).get('name') or caller.get('session'))
    post_existed = paths.post_file(p['id']).exists(); post, report = posts.ensure_post(p), posts.new_report_path(p['id']); text = brief(task, p, caller, report, post)
    def _scrub_restored():
        if restored and (p.get('engine') == 'Agy' or (paths.agy_state_dir(p['id']) / 'state.json').exists()):
            from . import agyrun; paths.silent(lambda: agyrun.update_state(p['id'], align_skip='', failures=0, paused=False, pause_alerted=False, last_state='ok', last_error='', handover_stage='', handover_id='', handover_at=0.0, reconcile_started_at=0.0, handoff_after_turn=False, last_turn_at=0.0, last_turn_sid='', live_phase=''))
    if p.get('engine') == 'Agy': _scrub_restored(); return _enqueue_agy_call(p, caller, text, report, ('已恢复归档岗位「%s」到 agy 并投进信箱。' if restored else '已新建 agy 岗位「%s」并投进信箱。') % title, model=model)
    if how == 'online':
        if just_aligned or roster.caller_is_agy() or (caller and caller.get('engine') == 'Agy'):
            sess = p.get('session'); head = ('「%s」%s已投进信箱，等刚起的后台会话交接完再送。' % (title, ('（%s）' % sess) if sess else '') if just_aligned else '「%s」的窗口正开着，已代 agy 会话投进对方信箱等待送达。' % title)
            return _enqueue_agy_call(p, caller, text, report, head)
        return 3, ('没派出去：「%s」的窗口正开着（%s）。请直接用跨会话消息把任务发给会话「%s」，并把下面这段原样附在后面：\n\n%s\n\n' '没派出去：上面这件要你用跨会话消息发给会话「%s」才算派了。' % (title, plan['state'], plan['session'], text[text.index(RULES):], plan['session']))
    session = '%s-%s' % (p['dept'], p['name']); pm, pe = roster.planned_claude_config(doc, p); use_model, use_effort = (model or p.get('model') or pm or 'sonnet'), (p.get('effort') or pe)
    try:
        if how == 'wake': job = ext.bg_wake(p['sid'], text)
        else: card.mark_starting(session, p['id']); job = ext.bg_new(session, text, use_model, use_effort, remote=p.get('role') in ext.REMOTE_ROLES)
    except ext.CopyStarted as e: job, how, session = e.job, 'copy', p.get('session') or session
    except ext.ExtError as e:
        msg = '没能在后台叫起「%s」：\n%s' % (title, e)
        if added:
            try: roster.update((lambda d: (d.update(people=[x for x in d['people'] if x['id'] != p['id']]), d.setdefault('archived', []).append(arch_back))) if restored else (lambda d: d.update(people=[x for x in d['people'] if x['id'] != p['id']])))
            except (roster.RosterError, OSError): msg += '\n另外，花名册里刚加的「%s」没能删掉，请手动删。' % title
            if not post_existed: post.unlink(missing_ok=True)
            paths.silent(lambda: report.parent.rmdir())
        return 1, msg
    _scrub_restored(); sent = time.time()
    if how == 'wake': n = wan(plan['ctx']); msg = ('注意：这次比较贵，它带着 %s的历史。\n' % n if plan['ctx'] > WAKE_LIMIT else '') + ( '已把「%s」原来的会话在后台叫起来接着干（后台编号 %s）。它带着 %s的历史。\n汇报写在 %s 。' % (title, job, n, report)); session = None
    elif how == 'copy': msg = '注意：没有接着「%s」原来的会话，claude 另起了一份新会话在干这件事（后台编号 %s）。别再叫一次。\n汇报写在 %s 。' % (title, job, report)
    elif how == 'new':
        done = ('它做完会用跨会话消息向你汇报，汇报写在 %s 。' if caller_back else '它做完会把汇报写进文件 %s 。') % report; head = ('「%s」原来那个会话的对话记录找不到了，新开了一个会话接手（后台编号 %s，模型 %s）。%s' % (title, job, use_model, '\n--wake 用不上：没有可以接着的对话记录。' if wake else '')
                if plan.get('lost') else '已在后台新开「%s」并派了活（后台编号 %s，模型 %s）。' % (title, job, use_model))
        msg = '%s\n%s\n老板在任务栏上能看到它在忙。' % (head, done)
    else: msg = ('「%s」原来的会话有 %s的历史，没有叫醒它，新开了一个会话读岗位文件接手（后台编号 %s，模型 %s）。\n要接着老会话干，加 --wake 。\n汇报写在 %s 。' % (title, wan(plan['ctx']), job, use_model, report))
    try:
        sid = None if session is None else _find_sid(job)
        if session is not None and not sid: msg += '\n没查到它的会话 ID，花名册里先只记了名字'
        def note(d):
            _record(d, p['id'], report, sent, session, sid)
            if model and how not in ('wake', 'copy'): roster.by_id(d, p['id'])['model'] = model
        roster.update(note)
    except Exception as e: msg += '\n注意：活已派出，但花名册没记上（%s）。别再叫一次。' % e
    if '验收' not in task: msg += '\n提醒：这次任务里没写怎么验收。下次写清「跑哪条命令、看到什么算过」，它交活时照着贴输出。'
    return 0, msg
