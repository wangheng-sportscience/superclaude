"""换班：一个人背后的会话换成新开的。新会话先读岗位文件接手，旧会话留着、下岗。外部命令一律经 ext。"""
import os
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


def run(spec: Optional[str]) -> tuple:
    """（退出码，话）。0 已换（含新会话已起、花名册没改上）；1 没换。"""
    me = os.environ.get('CLAUDE_CODE_SESSION_ID')
    try:
        doc, _ = _fresh()
        p, msg = _resolve(spec, doc, roster.by_sid(doc, me) if me else None)
        if not p:
            return 1, msg
        lock = call._take_lock(p.get('dept', ''), p['name'])   # 和 call、对话位同一把锁：同一个人只起一份新会话
        try:
            doc, snap = _fresh()   # 拿到锁之后再现查：等锁之前别人可能刚派过活、换过会话
            return _handoff(roster.by_id(doc, p['id']), snap, me)
        finally:
            lock.close()
    except (call._CallError,) + roster.LOAD_ERRORS as e:   # 都在新会话起来之前；起来之后的错 _handoff 自己兜住
        return 1, str(e)


def _handoff(p, snap, me) -> tuple:
    if not p:
        return 1, '这个人已经不在花名册上了。'
    title, sid = roster.title(p), p.get('sid')
    if not sid:
        return 1, '「%s」花名册里没有会话 ID，没有可换的会话。还没开过的，在任务栏点它按回车新开；只记了会话名的，请总裁办公室核对花名册。' % title
    if snap.get('stale'):
        return 1, '现在查不到会话状态，没有换班。稍后再试。'
    post = paths.post_file(p['id'])
    try:
        now, mtime = time.time(), post.stat().st_mtime
        miss = posts.missing_sections(post.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return 1, '没有换班：岗位文件 %s 不在或读不了。%s' % (post, _POST_HINT)
    if miss:
        return 1, '没有换班：岗位文件 %s 缺这几栏：%s。%s' % (post, '、'.join(miss), _POST_HINT)
    # 从它最后一次有动静算起：写完岗位文件就停着等老板的，等多久岗位文件都还是最新的（历史超线的又不能戳它去改）
    if min(now, status.last_active(sid) or now) - mtime > POST_FRESH:
        return 1, '没有换班：岗位文件 %s 已经 %d 分钟没改过了。%s' % (post, (now - mtime) // 60, _POST_HINT)
    s = snap['by_sid'].get(sid) or {}
    # 12-12：Claude Code 自动升级把 App leader 的进程换掉后，status 一直为空、state 停在 working，一个多小时没动静、
    # 员工的消息也送不进去，却被当成在忙换不了班。status 为空时「在忙」只是猜的：这么久没动静就不算
    quiet = s.get('nostatus') and now - (status.last_active(sid) or now) > QUIET_OK
    if s.get('busy') and not quiet and me != sid:
        return 1, '「%s」没有换：它在忙，等它空闲再换。' % title

    old = s.get('name') or p.get('session') or sid[:8]
    name = '%s-%s' % (title.replace(' · ', '-'), time.strftime('%m%d-%H%M'))
    report = posts.new_report_path(p['id'])
    extra = LEADER_EXTRA.format(roster=paths.roster_file()) if p['role'] == 'leader' else ''
    text = BRIEF.format(old=old, title=title, post=post, reports=paths.reports_dir(p['id']), leader_extra=extra, report=report)
    card.mark_starting(name, p['id'])   # 新会话还没有 ID，开工卡靠名字认人
    try:
        job = ext.bg_new(name, text, p.get('model'), p.get('effort'), remote=p.get('role') in ext.REMOTE_ROLES)
    except ext.ExtError as e:
        return 1, '没能在后台起新会话，没有换班：%s' % e
    sent = time.time()
    # 新会话已经起来了：后面出任何错都不能报没换，否则会再换一次、多开一份
    try:
        new_sid = call._find_sid(job)
        if not new_sid:
            raise LookupError('没查到它的会话 ID')
        roster.update(lambda d: call._record(d, p['id'], report, sent, name, new_sid))   # 旧 ID 进 old_sids
    except Exception as e:
        return 0, '新会话已起（后台编号 %s），花名册没改上，请总裁办公室核对；别再换一次。\n新会话名「%s」；原因：%s' % (job, name, e)
    msg = ('已换班：「%s」现在由新会话「%s」负责（后台编号 %s，模型 %s）。它先读岗位文件，把「我理解的现状和下一步」写进 %s'
           '（任务栏上这一行会显示等验收）。旧会话「%s」留着没停，已经下岗。' % (title, name, job, p.get('model') or '默认', report, old))
    if me == sid:
        msg += '你这一轮说完就停下，别再派活或改文件。'
    return 0, msg


def archive_cmd(spec: Optional[str]) -> tuple:
    """收工（退出码，话）。0 已收工；1 没收工。在忙、开在别的窗口里的不收；后台会话停掉（不删），停不掉照样收工。"""
    me = os.environ.get('CLAUDE_CODE_SESSION_ID')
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
    if snap.get('stale'):
        return 1, '现在查不到会话状态，没有收工。稍后再试。'
    s = snap['by_sid'].get(p.get('sid')) or {}
    if s.get('busy'):
        return 1, '「%s」没有收工：它在忙，等它停下再收工。' % title
    job = None
    if s.get('alive'):
        if s.get('kind') != 'background' or not s.get('job'):
            return 1, '「%s」没有收工：它开在别的窗口里，先在那个窗口退出再收工。' % title
        job = s['job']
    warn = ''
    if job:
        try:
            ext.stop(job)
        except ext.ExtError as e:
            warn = '后台会话没停掉：%s。请自己停（claude stop %s）。\n' % (e, job)
    roster.update(lambda d: roster.archive(d, p['id']))
    ended = '后台会话已停（没删）' if job and not warn else '后台会话还在跑' if job else '没有在跑的会话'
    return 0, warn + ('已收工：「%s」不再显示在任务栏。岗位文件 %s 和汇报 %s/ 都留着；%s。'
                      '以后 superclaude call 同一个名字，会接着用这个编号和岗位文件，开新会话。'
                      % (title, paths.post_file(p['id']), paths.reports_dir(p['id']), ended))
