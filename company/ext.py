"""外部命令的唯一出口。别的文件不得自己起子进程。
每次调用现读环境变量：COMPANY_CLAUDE / COMPANY_ZELLIJ 没设就用 claude / zellij；外包是 COMPANY_KIMI / COMPANY_GROK / COMPANY_DSH。"""
import json
import os
import re
import signal
import subprocess
import tempfile
import time
from typing import Optional


_DETACHED = []


class ExtError(Exception):
    def __init__(self, msg, output=''):
        super().__init__(msg)
        self.output = output


def _claude():
    return os.environ.get('COMPANY_CLAUDE') or 'claude'


def _zellij():
    return os.environ.get('COMPANY_ZELLIJ') or 'zellij'


def _run(argv, timeout, cwd=None, text_in=None):
    """短命令出口：参数列表，不经 shell。返回 (退出码, 合并输出, 仅 stdout)。"""
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, cwd=cwd, encoding='utf-8', errors='replace', input=text_in)
    except subprocess.TimeoutExpired as e:
        raise ExtError('命令超时：%s' % ' '.join(map(str, argv[:3]))) from e
    except OSError as e:
        raise ExtError('命令起不来：%s' % e) from e
    return p.returncode, (p.stdout or '') + (p.stderr or ''), p.stdout or ''


_HELPER_PROC = {'kimi-code': 'Kimi', 'kimi': 'Kimi', 'grok': 'Grok'}   # 进程名 → 花名册里的 engine


def open_url(url) -> bool:
    """用系统默认浏览器打开一个地址。"""
    return _run(['/usr/bin/open', url], 10)[0] == 0


def copy(text) -> bool:
    """放进剪贴板（从标准输入给，不出现在命令行里）。"""
    return _run(['/usr/bin/pbcopy'], 5, text_in=text)[0] == 0


def image_preview(path, edge=1600, quality=80):
    """给一张图出一份小的 JPEG（系统自带的 sips，长边不超过 edge）。做不出来回 None，不抛错。"""
    with tempfile.TemporaryDirectory() as directory:
        out = os.path.join(directory, 'preview.jpg')
        argv = ['/usr/bin/sips', '-s', 'format', 'jpeg', '-s', 'formatOptions', str(quality), '-Z', str(edge), path, '--out', out]
        try:
            if _run(argv, 60)[0] != 0:
                return None
            with open(out, 'rb') as f:
                return f.read() or None
        except (ExtError, OSError):
            return None


def start_detached(argv):
    """起了就不管：输出全去 DEVNULL，新会话组，不 wait；下次启动前仅 poll 回收已结束句柄。"""
    for process in _DETACHED[:]:
        if process.poll() is not None:
            _DETACHED.remove(process)
    try:
        process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   start_new_session=True, close_fds=True)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    _DETACHED.append(process)
    return True


def helpers_busy(timeout=3):
    """哪些外包 Agent 正在后台干活，如 ['Kimi']。只认没有终端的进程：leader 用 `kimi -p` / `grok -p` 派的活；
    他自己开着界面的（有终端）不算。查不了就当没有，不抛异常。COMPANY_PS 没设就用 ps。"""
    # 只按进程名和「没有终端」认，供未走 assist 的旧脚本回退；assist 的部门登记在 status 里优先。
    # 同名的常驻服务会被算成在忙；带着终端派出去的活认不出来。
    try:
        rc, _, stdout = _run([os.environ.get('COMPANY_PS') or 'ps', '-axo', 'tty=,command='], timeout)
    except ExtError:
        return []
    busy = set()
    for line in stdout.splitlines() if rc == 0 else ():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == '??' and os.path.basename(parts[1]) in _HELPER_PROC:
            busy.add(_HELPER_PROC[os.path.basename(parts[1])])
    return sorted(busy)


KILL_AFTER = 3
_POLL = 0.05


def git_branch(directory):
    """当前分支名；游离 HEAD 返回 ''；不在 git 仓库里返回 None。
    看着是仓库却查不出（git 报错、超时）抛 ExtError：调用方不能把它当成「不在仓库里」放行。"""
    d = os.path.abspath(directory)
    while not os.path.lexists(os.path.join(d, '.git')):
        if os.path.dirname(d) == d:
            return None
        d = os.path.dirname(d)
    # symbolic-ref：还没有任何提交的空仓库也读得到分支名（rev-parse HEAD 在那里会失败）；-q：游离 HEAD 时不出声、退 1
    rc, out, stdout = _run(['git', '-C', directory, 'symbolic-ref', '--short', '-q', 'HEAD'], 5)
    if rc == 0 and stdout.strip():
        return stdout.strip()
    if rc == 1 and not out.strip():
        return ''
    raise ExtError('查不出 %s 在哪个分支：%s' % (directory, out.strip()[:200] or '退出码 %d' % rc))


def _stop_group(process):
    def send(sig):   # False：组没了。macOS 上组里只剩还没被收走的僵尸时报的是「没权限」，也算没了
        try:
            os.killpg(process.pid, sig)
            return True
        except OSError:
            return False

    old = {}
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):   # 收尾中再来一次不能被打断，否则 KILL 发不出去，外包没人管了
        try:
            old[sig] = signal.signal(sig, signal.SIG_IGN)
        except ValueError:   # 不在主线程：设不了，照旧
            pass
    try:
        send(signal.SIGTERM)
        deadline = time.monotonic() + KILL_AFTER
        while send(0) and time.monotonic() < deadline:
            process.poll()   # 收走组长，免得它当僵尸占着这个组
            time.sleep(_POLL)
        if send(0):
            send(signal.SIGKILL)
        process.wait()
    finally:
        for sig, handler in old.items():
            if handler is not None:   # None：原来的处理不是 Python 装的，还原不了
                signal.signal(sig, handler)


def run_helper(engine, prompt, cwd, out, timeout, on_start=None):
    """同步跑到结束，返回 (退出码, 是否超时)。输出直接合并写文件，不攒进内存。"""
    prompt_file = None
    env = os.environ.copy()
    if engine == 'kimi':
        argv = [os.environ.get('COMPANY_KIMI') or 'kimi', '-p', prompt, '-m', 'kimi-code/k3.1-pro']
        env['KIMI_MODEL_THINKING_EFFORT'] = 'max'
    elif engine == 'deepseek':
        # 只读审查员：能读文件、跑命令核对，写不进去。配置目录单独一份：和桌面版共用 ~/.dsh 时，
        # 旧命令行读不懂桌面版改写过的凭据文件，一启动就退出（2026-11-30 查实）。目录不存在它会自己建
        argv = [os.environ.get('COMPANY_DSH') or 'dsh', '--profile', 'headless', prompt]
        env['DSH_HOME'] = os.environ.get('COMPANY_DSH_HOME') or os.path.expanduser('~/.dsh-headless')
        env['DSH_PERMISSION_MODE'] = 'read-only'
    else:
        from . import paths
        try:
            paths.cache_dir().mkdir(parents=True, exist_ok=True)
            fd, prompt_file = tempfile.mkstemp(prefix='grok-', suffix='.md', dir=str(paths.cache_dir()))
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                f.write(prompt)
        except OSError as e:
            raise ExtError('Grok 临时材料写不了：%s' % e) from e
        # 写不进文件靠的是 --sandbox read-only。--tools '' 关不掉工具：1.0.95 实测只带它时 Grok 照样写了文件、跑了命令
        argv = [os.environ.get('COMPANY_GROK') or 'grok', '--prompt-file', prompt_file, '--sandbox', 'read-only',
                '--disable-web-search', '--no-subagents', '--no-plan', '--verbatim', '--tools', '', '--max-turns', '6']
        env['GROK_MEMORY'] = '0'
    process = None
    try:
        try:
            result = open(out, 'xb')
        except OSError as e:
            raise ExtError('结果文件写不了：%s' % e) from e
        with result:
            try:
                process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=result, stderr=subprocess.STDOUT,
                                           cwd=cwd, env=env, start_new_session=True, close_fds=True)
            except (OSError, ValueError, subprocess.SubprocessError) as e:
                try:
                    os.unlink(out)
                except OSError:
                    pass
                raise ExtError('外包命令起不来：%s' % e) from e
            try:
                if on_start:   # 登记也在保护之内：这一步被打断，外包同样要跟着停
                    on_start(process.pid)
                return process.wait(timeout=timeout), False
            except subprocess.TimeoutExpired:
                _stop_group(process)
                return 124, True
            except (OSError, subprocess.SubprocessError) as e:
                if process.poll() is None:
                    _stop_group(process)
                raise ExtError('等外包命令结束失败：%s' % e) from e
            except BaseException:   # 自己被停（TERM、Ctrl-C）：外包整组跟着停，不留没人管的进程
                _stop_group(process)
                raise
    finally:
        if prompt_file:
            try:
                os.unlink(prompt_file)
            except OSError:
                pass


def attached(job, name, sid) -> Optional[bool]:
    """有没有进程正接着这个会话；查不到时返回 None，调用方必须按有人接着处理。"""
    try:
        rc, _, stdout = _run([os.environ.get('COMPANY_PS') or 'ps', '-axo', 'command='], 3)
    except ExtError:
        return None
    if rc != 0:
        return None
    wanted = {x for x in (job, name, sid) if x}
    # 名字里可以有空格：按「attach <值>」子串比，宁可多跳过一次也不漏
    return any(('attach ' + x) in line for line in stdout.splitlines() for x in wanted)


def claude_out(args, timeout=8):
    """（退出码, 合并输出）；起不来抛 ExtError。"""
    rc, out, _ = _run([_claude()] + list(args), timeout)
    return rc, out


def zellij_out(args, timeout=5):
    rc, out, _ = _run(zellij_argv(*args), timeout)
    return rc, out


def agents(everything=False, timeout=8):
    rc, out, stdout = _run([_claude(), 'agents', '--json'] + (['--all'] if everything else []), timeout)
    if rc != 0:
        raise ExtError('claude agents 退出码 %d' % rc, out)
    try:
        data = json.loads(stdout)  # 只解析 stdout，stderr 的警告不能搅进来
    except ValueError as e:
        raise ExtError('claude agents 输出不是合法 JSON', out) from e
    if not isinstance(data, list):
        raise ExtError('claude agents 输出不是列表', out)
    return data


class CopyStarted(ExtError):
    """叫醒时 claude 没接着原会话，另起了一份新会话；那份已经带着任务在跑。job 是它的后台编号。"""
    def __init__(self, msg, job):
        super().__init__(msg)
        self.job = job


def _bg(argv, prompt, timeout=60):
    """prompt 是 None：不发任何话，会话起来停在空闲，不跑一轮。"""
    if prompt is not None:
        if prompt.lstrip().startswith('-'):
            prompt = '任务：\n' + prompt  # 以 - 开头会被 claude 当成选项
        argv = argv + [prompt]
    rc, out, _ = _run(argv, timeout, cwd=os.path.expanduser('~'))
    m = re.search(r'backgrounded · (\w+)', out)
    if not m:
        raise ExtError('取不到后台编号，输出末尾：' + out[-600:], out)
    return m.group(1)


REMOTE_ROLES = ('console', 'leader', 'staff')   # 这些岗位的会话启动就连手机远程：推送到得了，老板能在手机上直接回（12-04 老板定员工也连）


def bg_new(name, prompt=None, model=None, effort=None, remote=False):
    argv = [_claude(), '--bg', '--name', name]
    if model:
        argv += ['--model', model]
    if effort:
        argv += ['--effort', effort]
    if remote:
        # 启动就连手机远程，叫醒后自己接回同一个远程会话（Claude Code 2.1.330 实测）；用 = 连着写，免得后面的任务被当成名字
        argv.append('--remote-control=' + name)
    return _bg(argv, prompt)


def bg_wake(sid, prompt=None):
    # 只能是这几个参数：叫醒后台会话时多带任何选项，claude 都会另起一份（Claude Code 2.1.330 实测）
    job = _bg([_claude(), '--resume', sid, '--bg'], prompt)
    if not sid.startswith(job):
        raise CopyStarted('叫醒时另起了一份新会话（编号 %s 不是 %s 的前缀）' % (job, sid), job)
    return job


def stop(job):
    """停掉后台会话（只停，不删，对话记录留着）。"""
    rc, out, _ = _run([_claude(), 'stop', job], 30)
    if rc != 0:
        raise ExtError('claude stop 退出码 %d：%s' % (rc, out[-300:]), out)


# 下面两个只拼参数，由对话位去 exec
def argv_attach(job):
    return [_claude(), 'attach', job]


def argv_sessions():
    return [_claude(), 'agents']


def zellij_argv(*args):
    return [_zellij()] + list(args)


def sessions():
    """正在跑的 zellij 会话名。一个都没有时 zellij 以 1 退出，那不算错。"""
    return [x.strip() for x in _run(zellij_argv('list-sessions', '--no-formatting', '--short'), 5)[2].splitlines() if x.strip()]


def delete_session(name):
    """强删一个 zellij 会话；本来就没有也不算错。"""
    _run(zellij_argv('delete-session', '--force', name), 10)


def zj(*args):
    rc, out, stdout = _run(zellij_argv('action', *args), 5)
    if rc != 0:
        raise ExtError('zellij action %s 退出码 %d' % (' '.join(args[:1]), rc), out)
    return stdout


def tabs():
    """[(名字, 是不是当前页, tab_id)]。关页按 tab_id 关，不用先切过去。"""
    out = zj('list-tabs', '-s', '-j')
    try:
        return [(t['name'], bool(t.get('active') or t.get('is_active')), t['tab_id']) for t in json.loads(out)]
    except (ValueError, TypeError, KeyError) as e:
        raise ExtError('zellij list-tabs 输出看不懂', out) from e
