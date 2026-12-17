"""开工卡：会话启动钩子按会话 ID 查花名册，把身份和规矩附在会话开头。
钩子在这台机器上每个 Claude 会话启动时都跑：只许读文件、不起子进程、不加锁、不改任何东西，所以不能 import status / ext / call。"""
import json
import time
from typing import Optional

from . import paths, roster

STARTING_TTL = 120      # 开工标记的有效期（秒）
HANDOFF_AT = 200000     # 换班门槛（token）；status 也用这个数
_ASSIST = ('叫外包用 `superclaude assist <agy|grok|deepseek> %(id)s <任务单文件> --dir <目录>`，放后台跑：'
           'agy 写初稿，Grok、DeepSeek 审查；规矩自动带上，别再自己拼。写和审不同家；交回来的活逐行核过再用。')

CONSOLE = (
    '你是老板的总裁办公室。老板把自己的全部工作看成一家公司：每个任务是一个部门，部门有一个 leader 会话和若干员工会话。'
    '花名册在 %(roster)s ，每个人的汇报在 %(reports)s/<编号>/ 下（文件名是时间，最新的排最后），岗位文件是 %(posts)s/<编号>.md 。'
    '你做五件事。'
    '一、他问谁在等他、各部门什么情况时，先运行 `superclaude inbox`（花名册上谁在等他、各自要他定什么），照着说；'
    '要更细再运行 `claude agents --json` 按会话 ID 对照花名册、读各人最新的汇报；'
    '花名册以外的会话只说有几个在等他，不说名字。'
    '二、他要加人、加部门、改名、删人（员工活干完要下掉用 `superclaude archive <编号>`）、把已有会话挂给某个人时，直接改花名册文件，格式照文件里已有的写：'
    '新部门先加进 depts；leader 的 role 写 leader，员工写 staff；编号用英文小写，不能重复；岗位文件或汇报目录已经存在的编号也不能用。'
    '改完任务栏几秒内自己更新，不用重开。'
    '三、他让你给某个 leader 带话时，用跨会话消息发过去：照他原话转的直接发，事后告诉他发了什么；'
    '自己加了判断或改了措辞的，发之前把原文给他看，他点头再发；带话里写清这是代转，不算他的授权。'
    '四、他让你叫某个部门的人干活时，运行 `superclaude call <部门>/<名字> "<任务>"`。'
    '谁的历史太长要换班，用 `superclaude handoff <编号>`。'
    '五、他要改进这套系统本身（任务栏、规则、命令）时，你来改：代码在 %(repo)s ，动手之前先读 %(repo)s/docs 下的手册。'
    '不要替各部门干活，不要改各部门的文件。回答用中文，尽量短。'
    % {'roster': paths.roster_file(), 'reports': paths.data() / 'reports', 'posts': paths.data() / 'posts', 'repo': paths.repo()})

_HEAD = ('——公司开工卡（superclaude 自动附上）——\n'
         '你在老板的 Agent 公司里是「%(title)s」%(role)s。岗位文件 %(post)s：开工先读它，换会话接手全靠它。'
         '汇报写进 %(reports)s/ 下，文件名用时间（如 20261125-153000.md），第一行只写四种之一：做完了 / 等回答 / 等验收 / 卡住了；下面写结论、证据、还没做的。\n')
_HEAD_CONSOLE = ('——公司开工卡（superclaude 自动附上）——\n'
                 '你在老板的 Agent 公司里是「%(title)s」。岗位文件 %(post)s：开工先读它，换会话接手全靠它。\n')
_FOLLOW = '派活时说了向谁汇报，就照那个办'
_STAFF_REPORT = _FOLLOW + '；没说就向「%(leader)s」汇报：写完汇报后运行 `superclaude find %(leader_id)s` 查它现在的会话，用跨会话消息发一条（状态、一句结论、汇报路径），只发一条。'
_STAFF_REPORT_AGY = _FOLLOW + '；没说就向「%(leader)s」汇报：写完汇报后运行 `superclaude tell %(leader_id)s "<状态、一句结论、汇报路径>"`，只发一条。'
_STAFF = ('只改派活时说的文件，要动别的先问它。需要老板拍板的事写进汇报，由它上报，不要直接问老板。老板直接找你说的事，事后告诉它。'
          '超过十分钟的活不要派给子代理。开工只读岗位文件和派活时点名的文件，别的用到再读，不要通读。'
          '每做完一件，更新岗位文件的「现状」「下一步」「踩过的坑」。')
_DECIDE = ('要老板定的事用 `superclaude ask %(id)s <事项.json>` 上报，一件一文件（title 要定什么；context 背景；options 的 key/label/desc；'
           'recommend、why；waiting 不定会耽误什么；files 附件绝对路径）。不要另发 claude.ai 网页让他在上面点选。'
           '告知的事、本机页要点的也上报（告知类只给「知道了」）。'
           '上报后调一次 PushNotification（先用 ToolSearch 加载），只说谁要他定什么，只调一次，「Not sent」也别重发。'
           '回话用 `superclaude answers %(id)s` 取，开工、被叫醒、他说批完了都先跑；这是他本人点的原话，只对这件事和这些选项有效。汇报不再写「## 要老板定」小节。')
_LEADER = ('你负责拆活、派活、验收，自己不钻长活：超过十分钟的活用 `superclaude call <名字> "<任务>"` 派给本部门员工（默认 sonnet，难活加 --model opus），'
           '用法见 %(repo)s/docs/手册.md。退出码 3＝没派出去，须亲手发；别接 | tail。派活写清验收：跑哪条命令、看到什么算过；另留两三条不告诉员工的抽查。'
           '员工交的活先亲手跑验收和抽查、在源码或后台核过再上报；验收完、它没有下一件就运行 `superclaude archive <编号>` 收工'
           '（岗位文件和汇报留着，call 同名接着用）。'
           '阶段做完：更新岗位文件，运行 `superclaude handoff` 换班。')
_NUDGE = '\n注意：你现在带着约 %d 万 token 的历史（超过 20 万）。手上这件收尾后，更新岗位文件，运行 `superclaude handoff` 换班，别再接新活。'
_ARCHIVED = ('——公司开工卡——\n你原来是「%s」，这个岗位已经收工归档。别再以这个岗位的身份派活、改文件或写汇报。老板找你查旧事，照查。')
_RETIRED = ('——公司开工卡——\n你原来是「%s」，已经换班下岗：这个岗位%s。别再以这个岗位的身份派活、改文件或写汇报。'
            '老板找你时，告诉他去任务栏点「%s」%s；他要你查旧事，照查。')


def mark_starting(session_name: str, pid: str, now: float = None) -> None:
    """派出新会话前记一笔：这个名字的会话马上启动，是 pid 这个人（此时还没有会话 ID）。"""
    try:
        f = paths.starting_file(session_name)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({'pid': pid, 'at': time.time() if now is None else now}), encoding='utf-8')
    except OSError:
        pass


def read_roster() -> Optional[dict]:
    """只读，不加锁，不从种子重建；任何问题都当没有。"""
    try:
        doc = json.loads(paths.roster_file().read_text(encoding='utf-8'))
        roster.validate(doc)
        return doc
    except Exception:
        return None


def _starting_person(doc, title, now):
    if not title:
        return None
    try:
        m = json.loads(paths.starting_file(title).read_text(encoding='utf-8'))
        if 0 <= now - float(m['at']) <= STARTING_TTL:
            return roster.by_id(doc, m['pid'])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _card(doc, p, ctx):
    role = p['role']
    if role == 'console':   # 总裁办公室不写汇报：去掉汇报那句，省字
        head = _HEAD_CONSOLE % {'title': roster.title(p), 'post': paths.post_file(p['id'])}
        text = head + CONSOLE + _DECIDE % {'id': p['id']} + _ASSIST % {'id': p['id']}
        return text + (_NUDGE % (ctx // 10000) if ctx and ctx > HANDOFF_AT else '')
    text = _HEAD % {'title': roster.title(p), 'post': paths.post_file(p['id']), 'reports': paths.reports_dir(p['id']),
                    'role': {'leader': '（leader）', 'staff': '（员工）'}.get(role, '')}
    if role == 'leader':
        text += _LEADER % {'repo': paths.repo()} + _DECIDE % {'id': p['id']} + _ASSIST % {'id': p['id']}
    else:
        leader = next((x for x in doc['people'] if x.get('dept') == p.get('dept') and x['role'] == 'leader'), None)
        if leader:
            tmpl = _STAFF_REPORT_AGY if leader.get('engine') == 'Agy' else _STAFF_REPORT
            text += tmpl % {'leader': roster.title(leader), 'leader_id': leader['id']} + _STAFF
        else:
            text += _FOLLOW + '。' + _STAFF.replace('它', 'leader')
        text += _ASSIST % {'id': p['id']}
    if ctx and ctx > HANDOFF_AT:
        text += _NUDGE % (ctx // 10000)
    return text


def text_for(doc: dict, sid: str, title: Optional[str] = None, ctx: Optional[int] = None, now: float = None) -> Optional[str]:
    now = time.time() if now is None else now
    p = roster.by_sid(doc, sid)
    if p:
        return _card(doc, p, ctx)
    p = next((x for x in doc['people'] if sid in (x.get('old_sids') or [])), None)
    if p:
        title_p = roster.title(p)
        if p.get('engine') == 'Agy':
            who = '现在在 agy 上运行（发消息用 `superclaude tell %s "<话>"`）' % p['id']
            act = '按回车打开 Agy 交互界面'
        else:
            who = '现在由会话「%s」负责' % p['session'] if p.get('session') else '现在还没有新会话'
            act = '接新会话'
        return _RETIRED % (title_p, who, title_p, act)
    a = next((x for x in doc.get('archived') or [] if x.get('sid') == sid or sid in (x.get('old_sids') or [])), None)
    if a:
        return _ARCHIVED % roster.title(a)
    p = _starting_person(doc, title, now)
    return _card(doc, p, ctx) if p else None


_AGY_HABITS = (
    '运行方式：① 你按信箱轮转运行，办完当前这封信就结束本轮；要过一会儿再看的事用 '
    '`superclaude tell %(id)s "<做什么>" --in <分钟>`（至少 5 分钟），不要 sleep；'
    '② 给同事带话、交汇报通知统一用 `superclaude tell <对方编号> "<话>"`；'
    '③ 每轮结束前更新好岗位文件的「现状」「下一步」「踩过的坑」；代码提交说明中文一行、不带任何署名行，不强推 main。'
)
_AGY_DECIDE = (
    '要老板定的事用 `superclaude ask %(id)s <事项.json>` 上报（title、context、options、recommend、why、waiting、files）；'
    '回话用 `superclaude answers %(id)s` 取，开工或被叫醒先跑一次。汇报不再写「## 要老板定」小节。'
)


def agy_card(doc: dict, p: dict) -> str:
    """生成写进 agy/<编号>/AGENTS.md 的 agy 版岗位开工卡。"""
    role = p['role']
    if role == 'console':
        body = CONSOLE.replace('用跨会话消息发过去', '用 `superclaude tell <对方编号> "<话>"` 发过去')
        return (_HEAD_CONSOLE % {'title': roster.title(p), 'post': paths.post_file(p['id'])}
                + body + '\n' + (_AGY_DECIDE % {'id': p['id']}) + '\n'
                + (_ASSIST % {'id': p['id']}) + '\n' + (_AGY_HABITS % {'id': p['id']}))
    head = _HEAD % {'title': roster.title(p), 'post': paths.post_file(p['id']), 'reports': paths.reports_dir(p['id']),
                    'role': {'leader': '（leader）', 'staff': '（员工）'}.get(role, '')}
    if role == 'leader':
        return (head + (_LEADER % {'repo': paths.repo()}) + '\n' + (_AGY_DECIDE % {'id': p['id']}) + '\n'
                + (_ASSIST % {'id': p['id']}) + '\n' + (_AGY_HABITS % {'id': p['id']}))
    leader = next((x for x in doc['people'] if x.get('dept') == p.get('dept') and x['role'] == 'leader'), None)
    rep = ('派活时说了向谁汇报，就照那个办；没说就向「%s」汇报：写完汇报后运行 `superclaude tell %s "<状态、一句结论、汇报路径>"`，只发一条。'
           % (roster.title(leader), leader['id'])) if leader else (_FOLLOW + '。')
    return head + rep + _STAFF + '\n' + (_ASSIST % {'id': p['id']}) + '\n' + (_AGY_HABITS % {'id': p['id']})


def hook_main(raw) -> int:
    """SessionStart 钩子：raw 是 Claude Code 给的 JSON 文本，或有 read() 的标准输入。永远返回 0，出任何问题都不打印。"""
    try:
        if hasattr(raw, 'read'):
            raw = raw.read()
        data = json.loads(raw)
        sid = data['session_id']
        if not isinstance(sid, str):
            return 0
        doc = read_roster()
        if doc is None:
            return 0
        ctx = data.get('context_tokens')
        text = text_for(doc, sid, data.get('session_title') or None, ctx if isinstance(ctx, int) else None)
        if text:
            print(json.dumps({'hookSpecificOutput': {'hookEventName': 'SessionStart', 'additionalContext': text}}, ensure_ascii=False))
    except Exception:
        pass
    return 0
