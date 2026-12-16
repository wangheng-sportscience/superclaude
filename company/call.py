"""leader 叫员工：先判断怎么叫（decide），再执行（call）。外部命令一律经 ext。"""
import errno
import fcntl
import hashlib
import os
import re
import time
from contextlib import contextmanager

from . import agy, card, ext, moved, paths, posts, roster, status

WAKE_LIMIT = 150000  # 老会话的历史超过这么多 token，默认不叫醒
RETRY_GAP = 1.5      # 新开会话后查会话 ID 的间隔（秒），测试里设成 0
LOOKUP_DEADLINE = 20  # 查会话 ID 的总时长上限（秒），免得整条命令超过 leader 那边工具的时限
RULES = '——公司的规矩——'


def wan(n) -> str:
    return '%d 万' % (n // 10000) if n >= 10000 else '不到 1 万'


def brief(task, target, caller, back, report_path, post_path) -> str:
    """派给员工的完整任务：任务本身 + 公司的规矩。没有 caller 时去掉第 3 条。"""
    lines = [task, '', RULES,
             '这件事是「%s」派给你的，你的岗位是「%s」。' % (roster.title(caller) if caller else '老板', roster.title(target)),
             '开工前先读你的岗位文件：%s' % post_path,
             '做完或做不下去时：',
             '1. 把汇报写进文件 %s 。第一行只写四种状态之一：做完了 / 等回答 / 等验收 / 卡住了。'
             '下面写结论、证据（改了哪些文件、跑了什么检查、结果如何）、还没做的。'
             '证据要贴实际跑的命令和输出原文：任务里写了验收命令就跑它，没写就说明你是怎么验的；只写「测过了」不算。' % report_path,
             '2. 更新岗位文件里的「现状」「下一步」「踩过的坑」，没写过的栏目补上。']
    if caller:
        use_tell = target.get('engine') == 'Agy' or caller.get('engine') == 'Agy' or roster.caller_is_agy()
        if use_tell:
            lines.append('3. 写完汇报后运行 `superclaude tell %s "<状态、一句结论、汇报文件的路径>"` 给「%s」发一条通知。只发一条。'
                         % (caller['id'], roster.title(caller)))
        else:
            lines.append('3. 运行 `superclaude find %s` 查到「%s」现在的会话，用跨会话消息给它发一条：状态、一句结论、汇报文件的路径。只发一条。'
                         % (caller['id'], roster.title(caller)))
    if target.get('role') == 'leader':   # 被叫的是 leader（比如总裁办公室叫起新部门的 leader）：它直接对老板，不套员工那两条
        lines.append('要老板拍板的事用 `superclaude ask %s <事项.json>` 上报（写法见开工卡），不写进汇报；其余照开工卡上 leader 的规矩办。' % target['id'])
    else:
        lines += ['只改这件事需要的文件；要动别的，先写进汇报问 leader。',
                  '不要直接去问老板；需要他拍板的事写进汇报，由 leader 上报。']
    lines.append('超过十分钟的活不要派给子代理。')
    return '\n'.join(lines)


def history_tokens(person, ctx_of=status.context_tokens):
    ctx = ctx_of(person['sid'])
    if ctx is None:
        for old in reversed(person.get('old_sids') or []):
            if moved.continued_in(old) == person['sid']:
                ctx = ctx_of(old)
                if ctx is not None:
                    break
    return ctx


def decide(spec, caller, doc, snap, ctx_of, wake=False, target=None) -> dict:
    """只做判断，不执行。how：error / new / online / wake / fresh / refuse。"""
    def error(msg):
        return {'how': 'error', 'msg': msg}
    parts = re.split('[/／]', spec, 1)
    if target is not None:
        dept, name = target
    elif len(parts) == 2:
        dept, name = parts
    elif caller and caller.get('dept'):
        dept, name = caller['dept'], spec
    else:
        return error('认不出你是哪个部门的，请写成 部门/名字')
    dept, name = dept.strip(), name.strip()
    if not dept or not name:
        return error('部门和名字都要写')
    if dept not in [d['name'] for d in doc['depts']]:
        return error('没有「%s」这个部门。加部门请跟总裁办公室说' % dept)
    # 和外包 Agent 同名也拦下：不写部门时会被当成本部门的新人，误开一个员工
    if any(p['role'] == 'helper' and p['name'] == name for p in doc['people']):
        return error('「%s」是外包 Agent，请用 `superclaude assist <agy|grok|deepseek> <你的编号> <任务单文件> --dir <目录>`（放后台跑）。' % name)
    p = roster.find(doc, dept, name)
    if p and caller and p['id'] == caller['id']:
        return error('不能叫自己')
    if snap.get('stale'):
        return error('现在查不到会话状态，没有派。稍后再试')
    plan = {'person': p, 'dept': dept, 'name': name}
    if p and not p.get('sid') and p.get('session'):
        return error('「%s」上次已经派出，但花名册里只有会话名、没有会话 ID。为避免重复，没有派。请核对花名册。' % roster.title(p))
    if not p or not p.get('sid'):
        return dict(plan, how='new')
    s = snap['by_sid'].get(p['sid'])
    if s and s.get('alive'):
        return dict(plan, how='online', session=s.get('name') or p.get('session'), state=status.of(p, snap, posts.latest_report(p['id']))[1])
    # 对话记录被清理了（30 天不活动）或者从没留下、也不在后台会话列表里：当作没有会话，新开
    if not status.session_exists(p['sid'], snap):
        return dict(plan, how='new', lost=True)
    # 刚转到后台、自己还没写过记录：历史在一路接过来的旧会话里，按离它最近、读得出长度的那个算门槛
    ctx = history_tokens(p, ctx_of)
    if ctx is None:   # 记录在，但读不出历史长度：当它很短，叫醒
        ctx = 0
    if wake or ctx <= WAKE_LIMIT:
        return dict(plan, how='wake', ctx=ctx)
    post = paths.post_file(p['id'])
    if post.exists() and not posts.missing_sections(post.read_text(encoding='utf-8')):
        return dict(plan, how='fresh', ctx=ctx)
    return dict(plan, how='refuse', ctx=ctx)


def _find_sid(job):
    """后台编号 -> 会话 ID。刚开的会话可能还没登记，最多查 8 次，从开始查起超过 LOOKUP_DEADLINE 秒就不再试。"""
    start = time.monotonic()
    for i in range(8):
        if i:
            if time.monotonic() - start >= LOOKUP_DEADLINE:
                break
            time.sleep(RETRY_GAP)
        sid = next((s['sid'] for s in status.snapshot(max_age=0)['all'] if s['job'] == job and s['sid']), None)
        if sid:
            return sid
    return None


def _record(doc, pid, report, sent, session=None, sid=None):
    """派出成功后记进花名册：这次该写的汇报和派出时刻（任务栏靠它看出没交汇报）。换了会话的（session 不是 None）再记新会话。"""
    p = roster.by_id(doc, pid)
    if not p:
        raise roster.RosterError('花名册：没有这个编号：%s' % pid)
    p['expect_report'], p['expect_at'] = str(report), sent
    p.pop('hand_report', None); p.pop('hand_at', None)   # 这回是系统亲自派出的：之前那单「要 leader 亲手送」不用再核
    if session is not None:   # None 是叫醒：还是原来那个会话
        _repoint(doc, pid, session, sid)


HAND_CHECK = (10 * 60, 24 * 3600)   # 「要 leader 亲手送」的单子：派出 10 分钟后开始核，超过一天不再提


def undelivered(doc, now=None) -> list:
    """退出码 3 之后该由 leader 用跨会话消息送去的活，对方没收到的：[(人, 过了几分钟)]。
    收到 = 对方对话记录尾部出现了这次的汇报路径（规矩那段里带着），或者汇报已经写出来了。"""
    now = time.time() if now is None else now
    out = []
    for p in doc.get('people', []):
        report, at = p.get('hand_report'), p.get('hand_at')
        if not report or not isinstance(at, (int, float)) or not HAND_CHECK[0] <= now - at <= HAND_CHECK[1]:
            continue
        if os.path.exists(report):
            continue
        path = p.get('sid') and status._transcript(p['sid'])
        key = os.path.join(os.path.basename(os.path.dirname(report)), os.path.basename(report)).encode()
        if path and _mentions(path, key):
            continue
        out.append((p, int((now - at) // 60)))
    return out


def _mentions(path, key, chunk=1 << 20):
    """整份对话记录分块从头扫：UI 设计那份 547 MB，送到的那条十几分钟后就不在尾部了。只占一块的内存。"""
    # ponytail: 每次巡查都整份重读，几百 MB 一秒左右；单子多了再按 hand_at 记下读到的位置
    try:
        with open(path, 'rb') as f:
            prev = b''
            for block in iter(lambda: f.read(chunk), b''):
                if key in prev + block:
                    return True
                prev = block[-len(key):]
    except OSError:
        pass
    return False


def _repoint(doc, pid, session, sid):
    """花名册改指新会话；没查到会话 ID 时只记会话名，原来的 ID 挪进 old_sids。"""
    p = roster.by_id(doc, pid)
    if not p:
        raise roster.RosterError('花名册：没有这个编号：%s' % pid)
    if sid:
        return roster.set_session(doc, pid, session, sid)
    if p.get('sid'):
        p.setdefault('old_sids', []).append(p.pop('sid'))
    p['session'] = session


class _CallError(Exception):
    pass


class _SwitchedToAgy(_CallError):
    pass


def _lock_file(dept, name):
    key = (dept + '\0' + name).encode('utf-8')
    return paths.cache_dir() / ('call-%s.lock' % hashlib.sha256(key).hexdigest())


def _take_lock(dept, name, resolving=False):
    if resolving:
        key = (dept + '\0' + name).encode('utf-8')
        path = paths.cache_dir() / ('call-resolve-%s.lock' % hashlib.sha256(key).hexdigest())
        title = name
    else:
        path = _lock_file(dept, name)
        title = '%s · %s' % (dept, name)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        f = open(str(path), 'a')
    except OSError as e:
        raise _CallError('没法给「%s」加派活锁（%s）。为避免开出两份会话，这次没派；请检查缓存目录 %s 。' % (title, e, path.parent)) from e
    while True:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return f
        except OSError as e:
            if e.errno == errno.EINTR:
                continue
            try:
                f.close()
            except OSError:
                pass
            if e.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                raise _CallError('「%s」正在被另一个会话派活，这次没派。过一两分钟看它是不是已经在忙，别马上再叫。' % title) from e
            raise _CallError('没法给「%s」加派活锁（%s）。为避免开出两份会话，这次没派；请检查缓存目录 %s 。' % (title, e, path.parent)) from e


@contextmanager
def _dispatch_lock(spec):
    """正式查状态前拿好被叫人的锁；不带部门时，解析锁只保护认部门所需的读取和认领。"""
    parts = re.split('[/／]', spec, 1)
    dept = parts[0].strip() if len(parts) == 2 else None
    name = parts[-1].strip()
    resolve = target = None
    me = roster.caller_sid()
    try:
        if dept is None:
            resolve = _take_lock(me or '', name, resolving=True)
            doc = roster.load()
            caller = roster.by_sid(doc, me) if me else None
            if not caller and me:
                caller = next((p for p in doc['people'] if p.get('sid') and moved.continued_in(p['sid']) == me), None)
            if not caller and me:
                snap = status.snapshot(max_age=0)
                moved.adopt(doc, snap)
                doc = roster.load()
                caller = roster.by_sid(doc, me)
            if not caller or not caller.get('dept'):
                raise _CallError('认不出你是哪个部门的，请写成 部门/名字')
            dept = caller['dept']
        if dept is not None:
            target = _take_lock(dept, name)
            if resolve:
                resolve.close()
                resolve = None
        yield dept, name
    finally:
        if target:
            target.close()
        if resolve:
            resolve.close()


def open_bg(pid) -> str:
    """对话位按回车：在后台把这个人的会话叫起来或新开（不发任何话，不花额度），返回要 attach 的后台编号。
    出错抛 _CallError，话是给老板看的。和 call 拿同一把派活锁，免得两边同时各开一份。"""
    try:
        p = roster.by_id(roster.load(), pid)
        if not p:
            raise _CallError('这个人已经不在花名册上了。')
        lock = _take_lock(p.get('dept', ''), p['name'])   # 校验允许不写 dept（总裁办公室）
        try:
            return _open_bg(pid)
        finally:
            lock.close()
    except roster.LOAD_ERRORS as e:   # 会话起来之后的错 _open_bg 自己转好了；到这里的都还没起，对话位只接 _CallError
        raise _CallError('花名册读不了，没有开：%s' % e) from e


def _open_bg(pid) -> str:
    doc0 = roster.load()
    p0 = roster.by_id(doc0, pid)
    if not p0:
        raise _CallError('这个人已经不在花名册上了。')
    if p0.get('role') != 'helper' and (p0.get('engine') == 'Agy' or roster.target_engine(doc0, p0) == 'Agy'):
        raise _SwitchedToAgy('「%s」已切到 agy，未在后台起 Claude 会话。' % roster.title(p0))
    snap = status.snapshot(max_age=0)
    if snap.get('stale'):
        raise _CallError('现在查不到 Claude 会话状态，没有接进、恢复或新开。请稍后再试。')
    # 拿到锁之后现查、先认领再认人：刚在别的窗口按了 ← 的不能拿旧 ID 叫出一份分叉；认没认到都按磁盘上最新的花名册定
    moved.adopt(roster.load(), snap)
    doc = roster.load()
    p = roster.by_id(doc, pid)
    if not p:
        raise _CallError('这个人已经不在花名册上了。')
    if p.get('role') != 'helper' and (p.get('engine') == 'Agy' or roster.target_engine(doc, p) == 'Agy'):
        raise _SwitchedToAgy('「%s」已切到 agy，未在后台起 Claude 会话。' % roster.title(p))
    title, sid = roster.title(p), p.get('sid')
    s = snap['by_sid'].get(sid) if sid else None
    if s and s.get('kind') == 'background' and s.get('job'):
        return s['job']   # 已经在后台会话列表里（可能是别人刚叫起来的）：直接接
    if s and s.get('alive'):
        raise _CallError('它开在别的窗口里，没有在后台另起一份。想接进任务栏：到那个窗口，在空的输入框按 ←，几秒后再回这里按回车。')
    if not sid and p.get('session'):   # 可能是 call 刚派出去、没查到会话 ID：再开就重复了
        raise _CallError('「%s」上次已经派出，但花名册里只有会话名、没有会话 ID。为避免重复，没有开；请让总裁办公室核对花名册。' % title)
    session = roster.title(p).replace(' · ', '-')
    try:
        if sid and status.has_transcript(sid):
            try:
                return ext.bg_wake(sid)   # 还是原来那个会话，花名册不用改
            except ext.CopyStarted as e:   # 另起了一份：花名册改指它（同 _call 的 copy 分支）
                job, session = e.job, p.get('session') or session
        else:
            card.mark_starting(session, pid)   # 会话还没有 ID，开工卡靠名字认人
            job = ext.bg_new(session, None, p.get('model'), p.get('effort'), remote=p.get('role') in ext.REMOTE_ROLES)
    except ext.ExtError as e:
        raise _CallError('没能在后台起「%s」：%s' % (title, e)) from e
    # 会话已经起来了：后面出错也要说清楚，免得他再按一次回车又开一份
    try:
        new_sid = _find_sid(job)   # 查不到就只记名字，说明屏会提示核对花名册
        roster.update(lambda d: _repoint(d, pid, session, new_sid))
    except Exception as e:
        raise _CallError('已在后台起了「%s」（后台编号 %s），但花名册没记上（%s）。别再按回车，免得再开一份；请让总裁办公室核对花名册。'
                         % (title, job, e)) from e
    return job


ROSTER_CHANGED = '花名册已经改了'
SESSION_FAILED = '会话出错了'
NOT_BACKGROUND = '在跑的不是后台会话（窗口开着送不进）'
NO_JOB_ID = '会话没有后台编号'
# restart_idle 里等多久也送不进的 skip，送信按失败计次；别的 skip（在忙、等批准、窗口开着、查不到状态、花名册读不了）晚点能送
GIVE_UP_SKIPS = (ROSTER_CHANGED, SESSION_FAILED, NO_JOB_ID)


def restart_idle(person, prompt=None) -> tuple:
    """手动重连一个空闲后台会话；prompt=None 时只接回会话，不发新任务。"""
    try:
        lock = _take_lock(person.get('dept') or '', person['name'])
    except (_CallError, KeyError) as e:
        return 'skip', str(e)
    try:
        try:
            doc0 = roster.load()
            current = roster.by_id(doc0, person['id'])
        except roster.LOAD_ERRORS as e:
            return 'skip', '花名册读不了：%s' % e
        if current and current.get('engine') == 'Agy':
            if prompt is None:
                return 'skip', 'agy 会话无需重连后台进程'
            from . import mail
            mail.enqueue(current['id'], prompt, sender='系统')
            mail.maybe_start()
            return 'woke', '已投进 agy 信箱排队送达'
        if current and roster.target_engine(doc0, current) != current.get('engine', 'Claude'):
            return 'skip', '正等待切换引擎'
        sid = person.get('sid')
        if not current or current.get('archived') or current.get('sid') != sid or not sid:
            return 'skip', ROSTER_CHANGED
        person = current
        from . import resume
        try:
            rows = ext.agents()
        except ext.ExtError as e:
            return 'skip', '查不到会话状态：%s' % e
        # 刚在窗口里按 ← 转到后台、花名册还指旧 sid：先认领（复用这次查到的状态），别用旧 sid --resume 分叉出一份
        snap = status._parse(rows)
        if any(x[0] == person['id'] for x in moved.find(doc0, snap)):
            moved.adopt(doc0, snap)
            try:   # 别的进程抢先认领了也算；花名册还是旧 sid 就是没认领上
                sid = (roster.by_id(roster.load(), person['id']) or {}).get('sid')
            except roster.LOAD_ERRORS as e:
                return 'fail', '会话已转到后台，花名册读不了：%s' % e
            if not sid:
                return 'skip', ROSTER_CHANGED
            if sid == person['sid']:
                return 'fail', '会话已转到后台但花名册没改上'
            person = dict(person, sid=sid)
        # 列表里没有 = 已经停了：停着的会话只有 state=blocked 的还列出来，done / stopped 的要带 --all 才有（空闲一小时被停掉的就是这样）。
        # 这种直接叫回，和续接 wake_one 的判法一致。
        agent = resume._agent(rows, sid) or {}
        pid = agent.get('pid')
        if pid and agent.get('kind') != 'background':
            return 'skip', NOT_BACKGROUND
        if pid and not agent.get('id'):
            return 'skip', NO_JOB_ID
        job = agent.get('id') or sid[:8]
        # 实测的组合（claude agents --json）：干活中 working/busy；一轮结束但还挂着活（等员工、等后台命令）working/idle；
        # 停在等他回话 blocked/idle；做完 done/idle。挂着活的不能停（后台命令会一起没），等他回话的正是要送的。
        if agent.get('status') == 'busy' or agent.get('state') == 'working':
            return 'skip', '会话在忙'
        if agent.get('status') == 'waiting':   # 等批准弹窗。state=blocked 只是一轮停在等人上，照叫（续接也是这么判的）
            return 'skip', '会话在等批准'
        if agent.get('state') == 'failed':
            return 'skip', SESSION_FAILED
        if pid:
            name = agent.get('name') or person.get('session') or person['name']
            att = ext.attached(job, name, sid)
            if att is None:
                return 'skip', '查不到有没有人接着'
            if att:
                return 'skip', '有人接着'
            ext.stop(job)
            deadline = time.monotonic() + resume.STOP_WAIT
            while True:
                try:
                    agent_now = resume._agent(ext.agents(), sid, job)
                except ext.ExtError:
                    agent_now = {'pid': pid}
                if not agent_now or not agent_now.get('pid'):
                    break
                if time.monotonic() >= deadline:
                    return 'fail', 'stop 后会话的 pid 一直没清掉'
                time.sleep(resume.POLL)
            deadline = time.monotonic() + resume.PID_WAIT
            while True:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                except PermissionError:
                    pass
                if time.monotonic() >= deadline:
                    return 'fail', '原进程 %s 一直没退出' % pid
                time.sleep(resume.POLL)
            time.sleep(resume.SETTLE)
        ext.bg_wake(sid, prompt)
    except ext.CopyStarted as e:
        new_sid = _find_sid(e.job)
        try:
            roster.update(lambda d: _repoint(d, person['id'], person.get('session'), new_sid))
        except roster.LOAD_ERRORS as update_error:
            return 'fail', '另起了一份新会话（后台编号 %s），但花名册没改上：%s' % (e.job, update_error)
        return 'copy', '重连时另起了一份新会话（后台编号 %s），花名册已改指它' % e.job
    except ext.ExtError as e:
        return 'fail', str(e)
    finally:
        lock.close()
    return 'woke', '重连了（后台编号 %s）%s' % (job, '，没有发新任务' if prompt is None else '，已带上回话')


def call(spec, task, model=None, wake=False) -> tuple:
    try:
        with _dispatch_lock(spec) as target:
            return _call(spec, task, model, wake, target)
    except (_CallError, roster.RosterError) as e:
        return 1, str(e)


def _call(spec, task, model=None, wake=False, target=None) -> tuple:
    """返回（退出码，给 leader 看的话）。0 已派出；3 对方窗口开着；4 老会话太长没派；1 出错。"""
    me = roster.caller_sid()
    snap = status.snapshot(max_age=0)  # 叫人是一次性的动作，现查，不用缓存
    # 叫人的 leader 自己、被叫的人都可能刚在窗口里按 ← 转到后台、换了会话 ID：现查状态之后先认领、再认人（任务栏不一定开着）。
    # 认没认到都重读：任务栏可能正好抢先认领了（这边返回空），要按磁盘上最新的花名册认人
    try:
        moved.adopt(roster.load(), snap)
        doc = roster.load()
    except roster.RosterError as e:
        return 1, str(e)
    caller = roster.by_sid(doc, me) if me else None
    just_aligned = False
    if target is not None:
        p_pre = roster.find(doc, target[0].strip(), target[1].strip())
        if p_pre and p_pre.get('role') != 'helper' and roster.target_engine(doc, p_pre) != p_pre.get('engine', 'Claude'):
            if roster.target_engine(doc, p_pre) == 'Agy' and model and not agy.is_agy_model(model):
                return 1, '不认识的 agy 模型：%s（已在 agy 的人请在 agy 界面 /model 换）' % model
            from . import agyrun
            st_align, why_align = agyrun.align_unlocked(p_pre['id'], model_override=model, wait_grace=True)
            if st_align in ('skip', 'fail'):
                return 1, '「%s」暂无法对齐到目标引擎：%s' % (roster.title(p_pre), why_align)
            just_aligned = st_align == 'aligned'
            doc = roster.load()
    p_existing = roster.find(doc, target[0].strip(), target[1].strip()) if target is not None else None
    if p_existing and p_existing.get('role') != 'helper' and p_existing.get('engine') == 'Agy':
        if caller and p_existing['id'] == caller['id']:
            return 1, '不能叫自己'
        if model and not just_aligned:
            return 1, '已在 agy 的人不能临时换模型，请在 agy 界面 /model 换'
        from . import mail
        post = posts.ensure_post(p_existing)
        report = posts.new_report_path(p_existing['id'])
        text = brief(task, p_existing, caller, None, report, post)
        who = roster.title(caller) if caller else '老板'
        # 单独一封，不合进交接信：人又切回 Claude 时清残信只删 agy 专用的交接信，真活留着
        mail.enqueue(p_existing['id'], text, sender=who, sender_id=caller['id'] if caller else None)
        sent = time.time()
        roster.update(lambda d: _record(d, p_existing['id'], report, sent))
        mail.maybe_start()
        return 0, '已投进「%s」的 agy 信箱。\n汇报写在 %s 。' % (roster.title(p_existing), report)
    plan = decide(spec, caller, doc, snap, status.context_tokens, wake, target)
    how, p = plan['how'], plan.get('person')
    if how == 'error':
        return 1, plan['msg']
    if how == 'refuse':
        return 4, ('没有派。「%s」原来的会话带着 %s的历史，叫醒它第一轮很贵；它还没有写好的岗位文件，新会话接不了手。\n'
                   '两个办法：加 --wake 叫醒它（贵这一次，让它顺手把岗位文件写好）；或者换个名字叫一个新人，在任务里写清要读哪些文件。'
                   % (roster.title(p), wan(plan['ctx'])))
    added = not p
    back = (next((x for x in doc.get('archived', []) if x.get('dept', '') == plan['dept'] and x.get('name') == plan['name']), None)
            if added else None)
    restored = back is not None
    if back and back.get('engine') == 'Agy' and model:
        return 1, '已在 agy 的人不能临时换模型，请在 agy 界面 /model 换'
    if added and not restored and model and roster.target_engine(doc, {'role': 'staff', 'dept': plan['dept']}) == 'Agy':
        if not agy.is_agy_model(model):
            return 1, '不认识的 agy 模型：%s（已在 agy 的人请在 agy 界面 /model 换）' % model
    if added:  # 没有这个人：先加进花名册才有编号；后面外部命令失败要删掉
        try:
            p = roster.find(roster.update(lambda d: roster.add_staff(d, plan['dept'], plan['name'])), plan['dept'], plan['name'])
        except roster.RosterError as e:
            return 1, str(e)
    title = roster.title(p)
    s = caller and snap['by_sid'].get(caller.get('sid'))
    back = caller and ((s or {}).get('name') or caller.get('session'))
    post_existed = paths.post_file(p['id']).exists()
    post = posts.ensure_post(p)
    report = posts.new_report_path(p['id'])
    text = brief(task, p, caller, back, report, post)

    if p.get('engine') == 'Agy':
        from . import mail
        who = roster.title(caller) if caller else '老板'
        mail.enqueue(p['id'], text, sender=who, sender_id=caller['id'] if caller else None)
        sent = time.time()

        def note_agy(d):
            _record(d, p['id'], report, sent)
            if model and agy.is_agy_model(model):
                roster.by_id(d, p['id'])['model'] = model
        roster.update(note_agy)
        mail.maybe_start()
        return 0, '已新建 agy 岗位「%s」并投进信箱。\n汇报写在 %s 。' % (title, report)

    if how == 'online':
        if roster.caller_is_agy() or (caller and caller.get('engine') == 'Agy'):
            from . import mail
            who = roster.title(caller) if caller else '老板'
            mail.enqueue(p['id'], text, sender=who, sender_id=caller['id'] if caller else None)
            sent = time.time()
            roster.update(lambda d: _record(d, p['id'], report, sent))
            mail.maybe_start()
            return 0, '「%s」的窗口正开着，已代 agy 会话投进对方信箱等待送达。\n汇报写在 %s 。' % (title, report)
        # 12-13 App leader 接了 `| tail`，开头这句被截掉、退出码被吞，以为派出去了：首尾都写「没派出去」，再记一笔让巡查核对方收没收到
        try:
            roster.update(lambda d: roster.by_id(d, p['id']).update(hand_report=str(report), hand_at=time.time()))
        except (roster.RosterError, OSError):
            pass   # 记不上只是巡查少核一单，不影响 leader 照下面的话去送
        return 3, ('没派出去：「%s」的窗口正开着（%s）。请直接用跨会话消息把任务发给会话「%s」，并把下面这段原样附在后面：\n\n%s\n\n'
                   '没派出去：上面这件要你用跨会话消息发给会话「%s」才算派了。'
                   % (title, plan['state'], plan['session'], text[text.index(RULES):], plan['session']))

    session = '%s-%s' % (p['dept'], p['name'])
    use_model = model or p.get('model') or 'sonnet'
    try:
        if how == 'wake':
            job = ext.bg_wake(p['sid'], text)
        else:
            card.mark_starting(session, p['id'])   # 会话还没有 ID，开工卡靠名字认人
            job = ext.bg_new(session, text, use_model, p.get('effort'), remote=p.get('role') in ext.REMOTE_ROLES)
    except ext.CopyStarted as e:  # 叫醒时另起了一份：它已经带着任务在跑，算派出，花名册改指它
        job, how, session = e.job, 'copy', p.get('session') or session
    except ext.ExtError as e:
        msg = '没能在后台叫起「%s」：\n%s' % (title, e)
        if added:
            try:
                if restored:   # 收工的人被挪回来的：失败了送回 archived，别丢他的 old_sids、模型
                    roster.update(lambda d: roster.archive(d, p['id']))
                else:
                    roster.update(lambda d: d.update(people=[x for x in d['people'] if x['id'] != p['id']]))
            except (roster.RosterError, OSError):
                msg += '\n另外，花名册里刚加的「%s」没能删掉，请手动删。' % title
            if not post_existed:
                post.unlink(missing_ok=True)
            try:   # 编号没用上：空的汇报目录也撤掉，不然这个编号算用过，下次就跳号
                report.parent.rmdir()
            except OSError:
                pass
        return 1, msg

    sent = time.time()   # 派出时刻：比它新的汇报才算这次的；等启动命令返回，免得把启动期间写完的上一单算成本单
    if how == 'wake':
        n = wan(plan['ctx'])
        msg = '已把「%s」原来的会话在后台叫起来接着干（后台编号 %s）。它带着 %s的历史。\n汇报写在 %s 。' % (title, job, n, report)
        if plan['ctx'] > WAKE_LIMIT:
            msg = '注意：这次比较贵，它带着 %s的历史。\n' % n + msg
        session = None   # 还是原来的会话，花名册只记这次该交的汇报
    elif how == 'copy':
        msg = '注意：没有接着「%s」原来的会话，claude 另起了一份新会话在干这件事（后台编号 %s）。别再叫一次。\n汇报写在 %s 。' % (title, job, report)
    elif how == 'new':
        done = ('它做完会用跨会话消息向你汇报，汇报写在 %s 。' if back else '它做完会把汇报写进文件 %s 。') % report
        if plan.get('lost'):
            head = '「%s」原来那个会话的对话记录找不到了，新开了一个会话接手（后台编号 %s，模型 %s）。' % (title, job, use_model)
            if wake:
                head += '\n--wake 用不上：没有可以接着的对话记录。'
        else:
            head = '已在后台新开「%s」并派了活（后台编号 %s，模型 %s）。' % (title, job, use_model)
        msg = '%s\n%s\n老板在任务栏上能看到它在忙。' % (head, done)
    else:
        msg = ('「%s」原来的会话有 %s的历史，没有叫醒它，新开了一个会话读岗位文件接手（后台编号 %s，模型 %s）。\n要接着老会话干，加 --wake 。\n汇报写在 %s 。'
               % (title, wan(plan['ctx']), job, use_model, report))
    # 活已经派出去了：后面查会话 ID、写花名册出任何错都不能报失败，否则 leader 会再叫一次、重复开会话
    try:
        sid = None if session is None else _find_sid(job)
        if session is not None and not sid:
            msg += '\n没查到它的会话 ID，花名册里先只记了名字'
        def note(d):
            _record(d, p['id'], report, sent, session, sid)
            if model and how not in ('wake', 'copy'):   # 新会话是用这个模型开的：记下来，换班才不会掉回原来的
                roster.by_id(d, p['id'])['model'] = model
        roster.update(note)
    except Exception as e:
        msg += '\n注意：活已派出，但花名册没记上（%s）。别再叫一次。' % e
    if '验收' not in task:   # 只提醒不拦：有的活确实没有命令可验
        msg += '\n提醒：这次任务里没写怎么验收。下次写清「跑哪条命令、看到什么算过」，它交活时照着贴输出。'
    return 0, msg
