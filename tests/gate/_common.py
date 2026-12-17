"""真实关卡脚本共用的部分（tests/gate/ 下的脚本都 import 它，它自己不单独运行）：
- 临时数据目录 ~/agent-company-gate-<时间>-<进程号>/、干净的环境变量；
- 逐项记「通过 / 没过」；
- 试验会话（名字以「试验部」开头）的起、查、清理和收尾检查：清理只认自己记下的后台编号和会话 ID；
- 在模拟终端里起真 zellij 看任务栏（会话名字以 gongsi-test- 开头）：Panel 只看不动，Driver 能点能按。
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
TMP = Path.home() / ('agent-company-gate-%s-%d' % (time.strftime('%Y%m%d-%H%M%S'), os.getpid()))   # 带进程号：两个关卡同一秒起也不撞
# 像在普通终端里跑：去掉从外面 Claude 会话、zellij、测试带进来的变量，试验会话不和任何已有会话扯上关系
for k in list(os.environ):
    if k.startswith(('CLAUDE', 'COMPANY_', 'ZELLIJ')):
        del os.environ[k]
os.environ['COMPANY_DATA'] = str(TMP / 'data')
os.environ['FAKE_DIR'] = str(TMP)
os.environ['COMPANY_AGY_USAGE_REFRESH'] = '/usr/bin/python3 %s' % (REPO / 'tests' / 'fakes' / 'agy_refresh')
os.environ['COMPANY_GROK_REFRESH'] = '/usr/bin/true'
os.environ['COMPANY_DISK_REFRESH'] = '/usr/bin/true'

from company import ext, paths, render, status  # noqa: E402
from tests.e2e.test_panel_pty import BIN, Term, clean_env, kill_session, poll, sessions, zellij  # noqa: E402,F401
from tests.e2e.test_panel_pty import PREFIX as ZJ_PREFIX  # noqa: E402

PREFIX = '试验部'
LEAD, STAFF = '试验部-头', '小工'
SID = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')
CLAUDE_HOME = Path.home() / '.claude'
HAD_DOT_CLAUDE = (REPO / '.claude').exists()
jobs, sids = [], []   # 关卡自己建的后台编号、会话 ID。清理只认这两张单子
# jobs 里由我们自己命令的输出明说「另起了一份」的那些编号。实测另起的那份停下后名字会改成任务的头几个字，
# 不再以「试验部」开头；清理认它靠这张单子，不靠名字
copies = []
results, timings = [], []


def git(*args):
    return subprocess.run(['git', '-C', str(REPO)] + list(args), capture_output=True, text=True).stdout


def worktrees():
    """仓库现有的 worktree：{路径: 分支}。"""
    wt, cur = {}, None
    for line in git('worktree', 'list', '--porcelain').splitlines():
        if line.startswith('worktree '):
            cur = line[len('worktree '):]
            wt[cur] = None
        elif line.startswith('branch refs/heads/') and cur:
            wt[cur] = line[len('branch refs/heads/'):]
    return wt


def branches():
    return set(git('branch', '--format=%(refname:short)').split())


# 老板的记忆目录：试验会话从 home 起，和他的主会话共用这一个。关卡只比对，不改不删
MEMORY = CLAUDE_HOME / 'projects' / re.sub(r'[^A-Za-z0-9]', '-', str(Path.home())) / 'memory'


def memory_files():
    return {str(f.relative_to(MEMORY)): (f.stat().st_mtime_ns, f.stat().st_size) for f in MEMORY.rglob('*') if f.is_file()}


WT_BEFORE, BRANCHES_BEFORE, MEMORY_BEFORE = worktrees(), branches(), memory_files()
REAL_DATA = Path.home() / 'agent-company-data'   # 老板上线后的正式数据目录：上线后一定在，关卡只查是不是这次建出来的
REAL_DATA_BEFORE = REAL_DATA.exists()


def check(name, cond, detail=''):
    results.append(bool(cond))
    print('%s  %s  %s' % ('通过' if cond else '没过', name, detail), flush=True)


def claude_env():
    """给 claude 命令的环境：去掉关卡自己的 COMPANY_*。
    实测：后台会话的环境变量跟监管进程走（不跟起它的那条命令走），监管进程跟冷启动它的那条命令走。关卡要是带着
    COMPANY_DATA=临时目录 把它冷启动，关卡运行期间（以及他的会话让它一直活着的话，之后）老板自己起的后台会话也全带上这个临时目录。"""
    return {k: v for k, v in os.environ.items() if not k.startswith('COMPANY_')}


def sh(argv, timeout=120, env=None):
    """从 home 起（和正式用法一样），返回（退出码，合并输出，用时秒数）。不给 env 时用 claude_env()。"""
    t = time.time()
    r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, cwd=str(Path.home()),
                       env=claude_env() if env is None else env)
    return r.returncode, (r.stdout + r.stderr).strip(), time.time() - t


def call(lead_sid, *args):
    """走命令行入口 bin/superclaude，带着试验 leader 的会话 ID，和 leader 在自己的 Bash 里敲的一样。"""
    rc, out, took = sh([str(REPO / 'bin' / 'superclaude'), 'call'] + list(args), 170,
                       dict(os.environ, CLAUDE_CODE_SESSION_ID=lead_sid))
    print('    ' + out.replace('\n', '\n    '), flush=True)
    m = re.search(r'后台编号 ([0-9a-zA-Z]+)', out)
    if m and m.group(1) not in jobs:
        jobs.append(m.group(1))
    note_copy(out)
    return rc, out, took, m and m.group(1)


def note_copy(out):
    """claude --resume --bg 或 superclaude call 的输出明说另起了一份时，把那份的后台编号记进 jobs 和 copies。"""
    for m in re.finditer(r'started a copy as ([0-9a-f]{8})|另起了一份新会话(?:在干这件事)?（后台编号 ([0-9a-f]{8})）', out):
        job = m.group(1) or m.group(2)
        for lst in (jobs, copies):
            if job not in lst:
                lst.append(job)


def row(key, val):
    return next((r for r in ext.agents(True) if r.get(key) == val), None)


def wait(cond, limit):
    """每 3 秒看一次，成立就返回用了几秒；到点还不成立返回 None。查状态偶尔失败不算。"""
    t = time.time()
    while time.time() - t < limit:
        try:
            if cond():
                return round(time.time() - t)
        except ext.ExtError:
            pass
        time.sleep(3)
    return None


def pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (TypeError, ValueError, OSError):
        return False


def stop_and_settle(sid):
    """claude stop 这个会话，等它真的停下：agents 里没了 pid、原进程退出、再多等 2 秒。
    实测 agents 里刚没 pid 时监管进程可能还算它在跑：这时 --resume --bg 会另起一份，attach 也可能接到还没退干净的旧进程。
    返回（停之前那一行，等到没 pid 用了几秒）。"""
    old = row('sessionId', sid) or {}
    print('    ' + sh(['claude', 'stop', old.get('id') or '?'])[1], flush=True)
    gone = wait(lambda: not (row('sessionId', sid) or {}).get('pid'), 60)
    poll(lambda: not pid_alive(old.get('pid')), 30, 0.2)
    time.sleep(2)
    return old, gone


def lines(sid):
    f = next(paths.projects_dir().glob('*/%s.jsonl' % sid), None)
    return f.read_text(encoding='utf-8', errors='replace').splitlines() if f else []


def records(sid):
    out = []
    for x in lines(sid):
        try:
            out.append(json.loads(x))
        except ValueError:
            pass
    return out


def user_texts(sid):
    out = []
    for r in records(sid):
        c = (r.get('message') or {}).get('content') if r.get('type') == 'user' else None
        if isinstance(c, str):
            out.append(c)
        elif isinstance(c, list):
            out += [b.get('text') or '' for b in c if isinstance(b, dict)]
    return out


def read(f):
    try:
        return f.read_text(encoding='utf-8').strip()
    except OSError:
        return None


def models(recs):
    return {(r.get('message') or {}).get('model') for r in recs if r.get('type') == 'assistant'} - {None, '<synthetic>'}


def got_message(sid, sender):
    """sid 的对话记录里有没有 sender 发来的跨会话消息。
    实测的样子：<cross-session-message from="uds:..." from-name="试验部-小工" from-mode="...">"""
    return any('<cross-session-message' in x and ('from-name="%s"' % sender) in x for x in user_texts(sid))


def memory_touches():
    """试验会话（含它们的子代理）的工具调用里，参数提到老板记忆目录的那些：[(会话 ID 前 8 位, 工具名)]。"""
    rel = str(MEMORY.relative_to(Path.home()))
    marks = (str(MEMORY), '~/' + rel, '$HOME/' + rel, '${HOME}/' + rel)
    out = []
    for s in sids:
        if not SID.match(s):
            continue
        for f in list(paths.projects_dir().glob('*/%s.jsonl' % s)) + list(paths.projects_dir().glob('*/%s/**/*.jsonl' % s)):
            for x in f.read_text(encoding='utf-8', errors='replace').splitlines():
                try:
                    r = json.loads(x)
                except ValueError:
                    continue
                c = (r.get('message') or {}).get('content') if r.get('type') == 'assistant' else None
                for b in c if isinstance(c, list) else []:
                    if isinstance(b, dict) and b.get('type') == 'tool_use' and any(
                            m in json.dumps(b.get('input'), ensure_ascii=False) for m in marks):
                        out.append((s[:8], b.get('name')))
    return out


def env_leaks(rows):
    """这些后台会话的进程环境变量里，带着这次临时目录路径的、和看不到环境变量的：（[编号]，[编号]）。"""
    leaked, unseen = [], []
    for r in rows:
        env = subprocess.run(['ps', '-E', '-ww', '-o', 'command=', '-p', str(r['pid'])], capture_output=True, text=True).stdout
        if 'PATH=' not in env:
            unseen.append(r.get('id'))
        elif str(TMP) in env:
            leaked.append(r.get('id'))
    return leaked, unseen


def idle(sid):
    r = row('sessionId', sid)
    return bool(r) and r.get('status') != 'busy' and r.get('state') != 'working'


def precheck():
    """开跑前：查得到后台会话，而且没有上次留下的「试验部」会话。不满足就不开始。"""
    try:
        old = [r.get('id') for r in ext.agents(True) if str(r.get('name') or '').startswith(PREFIX)]
    except ext.ExtError as e:
        print('查不到后台会话，关卡没开始：%s' % e)
        return False
    if old:   # 上次没清干净的不归这次管，也不去碰它；同名会让跨会话消息找错人
        print('已经有「试验部」开头的会话 %s，关卡没开始。请先确认那是什么、清掉再跑。' % old)
        return False
    return True


def diagnose():
    """有没过的项时，在清理之前打出试验会话的状态和调过的工具，清理会把对话记录删掉。"""
    print('== 没过，清理前的现场 ==')
    try:
        for r in ext.agents(True):
            if r.get('id') in jobs:
                print('    %s %s state=%s status=%s pid=%s cwd=%s' % (r.get('id'), r.get('name'), r.get('state'),
                                                                     r.get('status'), r.get('pid'), r.get('cwd')))
    except ext.ExtError as e:
        print('    查不到后台会话：%s' % e)
    for s in sids:
        print('    —— %s 调过的工具 ——' % s)
        for r in records(s):
            c = (r.get('message') or {}).get('content')
            for b in c if isinstance(c, list) else []:
                if not isinstance(b, dict):
                    continue
                if b.get('type') == 'tool_use':
                    print('    %s %s' % (b.get('name'), json.dumps(b.get('input'), ensure_ascii=False)[:200]))
                elif b.get('type') == 'tool_result' and b.get('is_error'):
                    print('      出错：%s' % str(b.get('content'))[:200])


def cleanup(label='6'):
    """按 jobs、sids 两张单子停掉、删掉试验会话和它们在 ~/.claude 下的记录，删临时目录，再做收尾检查。label 是检查项的编号。"""
    print('== %s. 清理 ==' % label, flush=True)
    errors = []   # 每一步出错都记下来、接着做后面的，最后一起报

    def step(what, fn, *args):
        try:
            return fn(*args)
        except Exception as e:
            errors.append('%s：%r' % (what, e))

    def claude(*args):
        r = subprocess.run(['claude'] + list(args), capture_output=True, text=True, timeout=60, env=claude_env())
        if r.returncode:
            raise RuntimeError('退出码 %d：%s' % (r.returncode, (r.stdout + r.stderr).strip()[-200:]))

    def rmtree(d):
        if d.is_dir():
            shutil.rmtree(str(d))

    mine = step('查后台会话', lambda: [r for r in ext.agents(True) if r.get('id') in jobs and (
        str(r.get('name') or '').startswith(PREFIX) or r.get('id') in copies)]) or []
    if any(r.get('pid') for r in mine):   # 停之前看一眼还在跑的：环境变量里不能有这次的临时目录
        leaked, unseen = env_leaks(r for r in mine if r.get('pid'))
        check('%s 这次的后台会话没带上关卡的临时目录（监管进程不是带着关卡环境冷启动的）' % label, not leaked and not unseen,
              '带着的 %s；看不到环境变量的 %s' % (leaked, unseen) if leaked or unseen else '')
    for r in mine:
        if r.get('sessionId') and r['sessionId'] not in sids:
            sids.append(r['sessionId'])   # 比如叫醒时另起的那份
        step('claude stop %s' % r['id'], claude, 'stop', r['id'])
    # 会话 ID 收齐了（上面把另起的那份也加进了 sids）、对话记录还没删：这时候查，另起那份的工具调用也扫得到
    touched = step('查试验会话碰没碰记忆目录', memory_touches) or []
    ids = {r['id'] for r in mine}
    for n in range(5):   # 刚 stop 的会话可能还没退干净，rm 不掉就等一下再来；只把最后一轮的错算数
        last = []
        for i in ids:
            try:
                claude('rm', i)
            except Exception as e:
                last.append('claude rm %s：%r' % (i, e))
        listed = step('rm 之后查后台会话', lambda: {r.get('id') for r in ext.agents(True)})
        ids &= listed if listed is not None else ids
        if not ids:
            break
        time.sleep(3)
    errors += last if ids else []
    for s in sids:
        if not SID.match(s):   # 只删名字和会话 ID 完全相等的，格式不对的一律不碰
            continue
        for f in paths.projects_dir().glob('*/%s.jsonl' % s):
            step('删对话记录 %s' % f, f.unlink)
        for d in list(paths.projects_dir().glob('*/' + s)) + [CLAUDE_HOME / 'file-history' / s, CLAUDE_HOME / 'session-env' / s]:
            step('删 %s' % d, rmtree, d)
    for j in jobs:
        if re.fullmatch('[0-9a-f]{8}', j):   # tasks 下按后台编号起名
            step('删 tasks/session-%s' % j, rmtree, CLAUDE_HOME / 'tasks' / ('session-' + j))
    step('删临时目录', rmtree, TMP)
    print('    停掉并删除的后台编号：%s；删掉记录的会话 ID：%s' % (sorted(r['id'] for r in mine), sids))

    try:
        left = [(r.get('id'), r.get('name')) for r in ext.agents(True)
                if r.get('id') in jobs or str(r.get('name') or '').startswith(PREFIX)]
    except ext.ExtError as e:
        left = ['查不到：%s' % e]
    check('%s 清理：claude agents --json --all 里没有「试验部」开头的会话' % label, not left, str(left))
    ok = [s for s in sids if SID.match(s)]
    left = [str(d) for d in [CLAUDE_HOME / x / s for s in ok for x in ('file-history', 'session-env')]
            + [CLAUDE_HOME / 'tasks' / ('session-' + j) for j in jobs] if d.exists()]
    left += ['对话记录 %s' % s for s in ok if status.has_transcript(s)] + ([str(TMP)] if TMP.exists() else [])
    check('%s 清理：试验会话在 ~/.claude 下的记录和临时目录都删了' % label, not left, str(left))
    # 仓库里同时有别的 agent 在干活，多出来的 worktree、分支不一定是关卡的：只报不删
    left = (['worktree %s（分支 %s）' % (w, b) for w, b in worktrees().items() if w not in WT_BEFORE]
            + ['分支 %s' % b for b in sorted(branches() - BRANCHES_BEFORE)]
            + ([str(REPO / '.claude')] if not HAD_DOT_CLAUDE and (REPO / '.claude').exists() else []))
    check('%s 这次运行期间仓库里没有多出 worktree、分支' % label, not left, '多出了 %s，请人来看，关卡不删' % left if left else '')
    # 他别的会话同时在干活，也会写这个目录：开跑前后的差别只列出来，没过只算试验会话自己的工具调用碰了它
    now = memory_files()
    changed = sorted(f for f in set(now) | set(MEMORY_BEFORE) if now.get(f) != MEMORY_BEFORE.get(f))
    detail = ['试验会话碰记忆目录的工具调用：%s' % touched] if touched else []
    if changed:
        detail.append('开跑前后变了的文件：%s（%s；关卡不改不删）' % (changed, '有试验会话碰过' if touched else
                                                          '试验会话的对话记录里没有碰记忆目录的工具调用，是他别的会话写的'))
    check('%s 试验会话没有碰老板的记忆目录 %s' % (label, MEMORY), not touched, '；'.join(detail))
    check('%s 清理的每一步都没出错' % label, not errors, '\n      '.join([''] + errors))


def leftovers_check(label):
    """收尾：没有 gongsi-test- 开头的 zellij 会话、临时目录删了、正式数据目录不是这次运行建出来的。"""
    left = [s for s in sessions() if s.startswith(ZJ_PREFIX)]
    check('%s 没有 gongsi-test- 开头的 zellij 会话' % label, not left, str(left))
    left = ([str(TMP)] if TMP.exists() else []) + ([str(REAL_DATA)] if REAL_DATA.exists() and not REAL_DATA_BEFORE else [])
    check('%s 临时目录删了，这次运行没有建出 %s（开跑前%s）' % (label, REAL_DATA, '就有' if REAL_DATA_BEFORE else '没有'), not left,
          '还在：%s' % left if left else '')


def summary(head):
    """打印耗时和总结果，返回退出码。"""
    print(head)
    for what, took in timings:
        print('    %s：%.1f 秒' % (what, took))
    print('结果：%d/%d 通过' % (sum(results), len(results)))
    return 0 if results and all(results) else 1


# ———— 模拟终端里的任务栏 ————

STATUS_WORDS = ('在忙', '等回话', '出错', '没交汇报', '汇报格式不对', '卡住了', '等回答', '等验收', '做完了', '空闲', '没开', '没有会话')
_PERSON = re.compile(r'^[ ›]( *)[●▸▹%s] (.*)$' % render.SPIN)   # 选中标记、缩进、状态图标（在忙时是转圈的点）、名字和状态


def parse_person(line):
    """任务栏上一个人那一行 -> （有没有缩进，名字，右边的状态文字）；不是人那一行返回 None。"""
    m = _PERSON.match(line.rstrip())
    if not m:
        return None
    body, suffix = m.group(2), ''
    if body.endswith(' · 该换班'):
        body, suffix = body[:-len(' · 该换班')].rstrip(), ' · 该换班'
    words = body.rsplit(None, 1)
    if len(words) == 2 and words[1] in STATUS_WORDS:
        return bool(m.group(1)), words[0].strip(), words[1] + suffix
    return bool(m.group(1)), m.group(2).strip(), ''


class Panel:
    """模拟终端里的任务栏（真 zellij）：只看不动。zellij 只许用下面三个只读动作；模拟终端由 term_class 起。"""
    term_class = Term
    allowed = ('list-tabs', 'list-panes', 'dump-screen')

    def __init__(self, session, **env):
        assert session.startswith(ZJ_PREFIX), session
        self.session, self.term = session, None
        self.env = clean_env(COMPANY_SESSION=session, **{k: str(v) for k, v in env.items()})

    def open(self, limit=30):
        """运行 bin/superclaude，等到画面上出现额度条（任务栏起来了）。返回用了几秒，没起来返回 None。"""
        t = time.time()
        self.term = self.term_class([BIN], self.env)
        return round(time.time() - t, 1) if self.term.wait('Week', limit) else None

    def close(self):
        """删掉测试会话（等于老板关了终端），再关掉模拟终端。删不掉抛错。
        先删会话：zellij 客户端随会话自己退出，Term.close 就不会把 /exit 打进对话位（那里可能正接着一个真会话）。"""
        try:
            kill_session(self.session)
        finally:
            if self.term:
                self.term.close()
                self.term = None

    def act(self, *args):
        assert self.allowed is None or args[0] in self.allowed, args
        r = zellij('--session', self.session, 'action', *args)
        if r.returncode != 0:
            raise AssertionError('zellij action %s 失败：%s' % (args[0], r.stderr))
        return r.stdout

    def tabs(self):
        return json.loads(self.act('list-tabs', '-s', '-j'))

    def tab_names(self):
        return [t['name'] for t in self.tabs()]

    def active_tab(self):
        return next(t['name'] for t in self.tabs() if t.get('active') or t.get('is_active'))

    def panes(self, tab=None):
        return [p for p in json.loads(self.act('list-panes', '-a', '-j'))
                if not p['is_plugin'] and (tab is None or p['tab_name'] == tab)]

    def pane(self, tab, title):
        """按窗格里起的命令找（superclaude ui / pane <编号>）：标题会被里面跑的程序改掉，比如 claude 会改成会话名。"""
        arg = {'任务栏': 'ui', '对话位': 'pane'}[title]
        return next(p for p in self.panes(tab) if (p.get('terminal_command') or '').split()[-2:-1] == [arg])

    def exited(self):
        return [(p['tab_name'], p['title']) for p in self.panes() if p['exited']]

    def screen(self, title='任务栏', tab=None, full=False):
        """当前标签页（或 tab）上那个窗格看得见的几行；full 连滚出去的也要。"""
        p = self.pane(tab or self.active_tab(), title)
        out = self.act('dump-screen', '--pane-id', 'terminal_%d' % p['id'], *(['--full'] if full else []))
        return out.split('\n') if full else out.split('\n')[:p['pane_content_rows']]

    def rows(self):
        """当前标签页任务栏上每个人那一行：{(部门, 名字): 右边的状态文字}。没部门的人部门是空字符串。"""
        lines = self.screen()
        out, dept = {}, ''
        for line in lines[1:-4]:   # 第一行是表头，最后四行是提示和额度条
            got = parse_person(line)
            if got:
                out[(dept if got[0] else '', got[1])] = got[2]
            elif line.startswith(' ') and line.strip() and not line.lstrip().startswith(('＋', '任务栏以外', '全部会话', '▲', '▼')):
                dept = line.strip()
        return out

    def wait_status(self, dept, name, want, limit):
        """等到任务栏上这个人显示 want：返回用了几秒；到点没等到返回 None。读画面偶尔失败不算。"""
        t = time.time()

        def ok():
            try:
                return self.rows().get((dept, name)) == want
            except (AssertionError, ValueError, StopIteration):
                return False
        return round(time.time() - t, 1) if poll(ok, limit, 0.5) else None


class Driver(Panel):
    """Panel 加上点鼠标、按键、缩放窗口。只给全程演练和持续运行用。"""
    allowed = None

    def key(self, data):
        self.term.write(data)

    def resize(self, cols, rows):
        self.term.resize(cols, rows)

    def click_line(self, i):
        """点当前标签页任务栏的第 i 行（从 0 数）。真鼠标点一下是按下加松开，任务栏只认松开。"""
        bar = self.pane(self.active_tab(), '任务栏')
        x, y = bar['pane_content_x'] + 3, bar['pane_content_y'] + 1 + i
        self.term.write(b'\x1b[<0;%d;%dM\x1b[<0;%d;%dm' % (x, y, x, y))

    def click_person(self, name):
        lines = self.screen()
        self.click_line(next(i for i, line in enumerate(lines) if (parse_person(line) or (0, None))[1] == name))
