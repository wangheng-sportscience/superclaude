"""外部命令的唯一出口。别的文件不得自己起子进程。
每次调用现读环境变量：COMPANY_CLAUDE / COMPANY_ZELLIJ 没设就用 claude / zellij；外包是 COMPANY_AGY / COMPANY_GROK / COMPANY_DSH。"""
import errno
import json
import os
import re
import select
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Optional


_DETACHED = []
_DETACHED_LOCK = threading.Lock()


class ExtError(Exception):
    def __init__(self, msg, output=''):
        super().__init__(msg)
        self.output = output


def _claude():
    return os.environ.get('COMPANY_CLAUDE') or 'claude'


def _zellij():
    return os.environ.get('COMPANY_ZELLIJ') or 'zellij'


def _run(argv, timeout, cwd=None, text_in=None, env=None):
    """短命令出口：参数列表，不经 shell。返回 (退出码, 合并输出, 仅 stdout)。"""
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, cwd=cwd,
                           encoding='utf-8', errors='replace', input=text_in, env=env)
    except subprocess.TimeoutExpired as e:
        raise ExtError('命令超时：%s' % ' '.join(map(str, argv[:3]))) from e
    except OSError as e:
        raise ExtError('命令起不来：%s' % e) from e
    return p.returncode, (p.stdout or '') + (p.stderr or ''), p.stdout or ''


_HELPER_PROC = {'agy': 'Agy', 'grok': 'Grok'}   # 进程名 → 花名册里的 engine


def open_url(url) -> bool:
    """用系统默认浏览器打开一个地址。"""
    return _run(['/usr/bin/open', url], 10)[0] == 0


def osascript_js(script: str, timeout: int = 5) -> tuple:
    """运行 osascript -l JavaScript -e <script>，返回 (退出码, 合并输出, stdout)。"""
    exe = os.environ.get('COMPANY_OSASCRIPT') or '/usr/bin/osascript'
    return _run([exe, '-l', 'JavaScript', '-e', script], timeout)


def copy(text) -> bool:
    """放进剪贴板（从标准输入给，不出现在命令行里）。"""
    return _run(['/usr/bin/pbcopy'], 5, text_in=text)[0] == 0


def image_preview(path):
    """给一张图出一份小的 JPEG（系统自带的 sips，长边不超过 1600）。做不出来回 None，不抛错。"""
    with tempfile.TemporaryDirectory() as directory:
        out = os.path.join(directory, 'preview.jpg')
        argv = ['/usr/bin/sips', '-s', 'format', 'jpeg', '-s', 'formatOptions', '80', '-Z', '1600', path, '--out', out]
        try:
            if _run(argv, 60)[0] != 0:
                return None
            with open(out, 'rb') as f:
                return f.read() or None
        except (ExtError, OSError):
            return None


def start_detached(argv):
    """起了就不管：输出全去 DEVNULL，新会话组，不 wait；剥掉调用者会话身份变量，下次启动前仅 poll 回收已结束句柄。
    起成了返回子进程 pid（真值），起不了返回 False。"""
    from . import agy
    with _DETACHED_LOCK:
        _DETACHED[:] = [p for p in _DETACHED if p.poll() is None]
    try:
        process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   env=agy.env(), start_new_session=True, close_fds=True)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    with _DETACHED_LOCK:
        _DETACHED.append(process)
    return process.pid


def _agy_print_args(args) -> bool:
    return any(a in ('-p', '--print', '--prompt') or a.startswith(('--print=', '--prompt=')) for a in args)


def helpers_busy():
    """哪些外包 Agent 正在后台干活，如 ['Agy']。只认没有终端的进程：leader 用 `agy -p` / `grok -p` 派的活；
    他自己开着界面的（有终端）和 agy 常驻守护进程不算。查不了就当没有，不抛异常。COMPANY_PS 没设就用 ps。"""
    try:
        rc, _, stdout = _run([os.environ.get('COMPANY_PS') or 'ps', '-axo', 'tty=,command='], 3)
    except ExtError:
        return []
    busy = set()
    for line in stdout.splitlines() if rc == 0 else ():
        parts = line.split()
        if len(parts) < 2 or parts[0] != '??':
            continue
        exe = os.path.basename(parts[1])
        if exe in _HELPER_PROC and (exe != 'agy' or _agy_print_args(parts[2:])):
            busy.add(_HELPER_PROC[exe])
    return sorted(busy)


KILL_AFTER = 3
_POLL = 0.05


_GIT_SAFE = ('--no-pager', '-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=/dev/null')


def _in_git_repo(directory) -> bool:
    d = os.path.abspath(directory)
    while not os.path.lexists(os.path.join(d, '.git')):
        if os.path.dirname(d) == d:
            return False
        d = os.path.dirname(d)
    return True


def git_branch(directory):
    """当前分支名；游离 HEAD 返回 ''；不在 git 仓库里返回 None。
    看着是仓库却查不出（git 报错、超时）抛 ExtError：调用方不能把它当成「不在仓库里」放行。"""
    if not _in_git_repo(directory):
        return None
    # symbolic-ref：还没有任何提交的空仓库也读得到分支名（rev-parse HEAD 在那里会失败）；-q：游离 HEAD 时不出声、退 1
    rc, out, stdout = _run(['git', *_GIT_SAFE, '-C', directory, 'symbolic-ref', '--short', '-q', 'HEAD'], 5)
    if rc == 0 and stdout.strip():
        return stdout.strip()
    if rc == 1 and not out.strip():
        return ''
    raise ExtError('查不出 %s 在哪个分支：%s' % (directory, out.strip()[:200] or '退出码 %d' % rc))


def git_status(directory) -> str:
    """仓库的 `git status --short` 输出；不在仓库里返回 ''。"""
    if not _in_git_repo(directory):
        return ''
    try:
        rc, out, stdout = _run(['git', '--no-optional-locks', *_GIT_SAFE, '-C', directory, 'status', '--short'], 10)
    except ExtError as e:
        return '（git status 失败：%s）' % e
    return stdout.strip() if rc == 0 else '（git status 退出码 %d：%s）' % (rc, out.strip()[:200])


_STOP_SIGS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)


def _stop_group(process):
    def send(sig):   # False：组没了。macOS 上组里只剩还没被收走的僵尸时报的是「没权限」，也算没了
        try:
            os.killpg(process.pid, sig)
            return True
        except OSError:
            return False

    old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, _STOP_SIGS)   # 收尾期间阻塞排队，收完组立刻投递，不丢终止信号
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
        signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)


def _append_git_status(text: str, cwd: str) -> str:
    st = git_status(cwd)
    return (text.rstrip('\n') + '\n\n——git status --short——\n' + st + '\n') if st else text


def run_reconcile_grok(task_file, cwd, out_file, timeout: int) -> tuple:
    """交接对账专用只读 Grok：保留 --sandbox read-only 允许读文件搜关键词，stdout 与 stderr 分离，返回 (rc, timed_out, err_tail)。"""
    from . import paths
    argv = [
        os.environ.get('COMPANY_GROK') or 'grok',
        '--prompt-file', str(task_file),
        '--cwd', str(cwd),
        '--sandbox', 'read-only',
        '--disable-web-search',
        '--no-subagents',
        '--no-plan',
        '--no-memory',
        '--permission-mode', 'dontAsk',
        '--max-turns', '25',
        '--output-format', 'plain',
    ]
    env = os.environ.copy()
    env['GROK_MEMORY'] = '0'
    process, f_err, err_path = None, None, None
    try:
        paths.cache_dir().mkdir(parents=True, exist_ok=True)
        fd_err, err_path = tempfile.mkstemp(prefix='grok-rec-err-', suffix='.tmp', dir=str(paths.cache_dir()))
        f_err = os.fdopen(fd_err, 'wb')
        with open(str(out_file), 'wb') as f_out:
            process = subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, stdout=f_out, stderr=f_err,
                cwd=str(cwd), env=env, start_new_session=True, close_fds=True,
            )
            try:
                rc = process.wait(timeout=max(1, int(timeout)))
                _stop_group(process)
                timed_out = False
            except subprocess.TimeoutExpired:
                _stop_group(process)
                rc, timed_out = 124, True
        f_err.close()
        f_err = None
        with open(err_path, 'rb') as ef:
            err_tail = ef.read().decode('utf-8', 'replace').strip()[-500:]
        return rc, timed_out, err_tail
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        if process is not None and process.poll() is None:
            _stop_group(process)
        return 127, False, str(e)
    except BaseException:
        if process is not None:
            _stop_group(process)
        raise
    finally:
        if f_err is not None:
            try:
                f_err.close()
            except OSError:
                pass
        if err_path:
            try:
                os.unlink(err_path)
            except OSError:
                pass


def run_helper(engine, prompt, cwd, out, timeout, on_start=None, model=None):
    """同步跑到结束，返回 (退出码, 是否超时)。"""
    from . import agy, paths
    prompt_file, raw_files = None, []
    env = os.environ.copy()
    if engine == 'agy':
        try:
            argv, env = agy.argv(prompt, model or agy.default_model(), timeout), agy.env()
        except agy.AgyError as e:
            raise ExtError('外包命令起不来：%s' % e) from e
    elif engine == 'deepseek':
        # 只读审查员：能读文件、跑命令核对，写不进去。配置目录单独一份：和桌面版共用 ~/.dsh 时，
        # 旧命令行读不懂桌面版改写过的凭据文件，一启动就退出（2026-11-30 查实）。目录不存在它会自己建
        argv = [os.environ.get('COMPANY_DSH') or 'dsh', '--profile', 'headless', prompt]
        env['DSH_HOME'] = os.environ.get('COMPANY_DSH_HOME') or os.path.expanduser('~/.dsh-headless')
        env['DSH_PERMISSION_MODE'] = 'read-only'
    else:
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
    process, f_out, f_err = None, None, None
    try:
        try:
            result = open(out, 'xb')
        except OSError as e:
            raise ExtError('结果文件写不了：%s' % e) from e
        with result:
            if engine == 'agy':
                try:
                    paths.cache_dir().mkdir(parents=True, exist_ok=True)
                    fd1, p1 = tempfile.mkstemp(prefix='agy-out-', suffix='.tmp', dir=str(paths.cache_dir()))
                    raw_files.append(p1)
                    f_out = os.fdopen(fd1, 'wb')
                    fd2, p2 = tempfile.mkstemp(prefix='agy-err-', suffix='.tmp', dir=str(paths.cache_dir()))
                    raw_files.append(p2)
                    f_err = os.fdopen(fd2, 'wb')
                except OSError as e:
                    try:
                        os.unlink(out)
                    except OSError:
                        pass
                    raise ExtError('agy 临时输出文件写不了：%s' % e) from e
                stdout_dest, stderr_dest = f_out, f_err
            else:
                stdout_dest, stderr_dest = result, subprocess.STDOUT
            try:
                process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=stdout_dest, stderr=stderr_dest,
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
                rc = process.wait(timeout=timeout)
                _stop_group(process)   # 正常退出也清同进程组残留子进程，免得跑完还在后台改文件
                if engine != 'agy':
                    return rc, False
                f_out.close(); f_err.close()
                f_out = f_err = None
                with open(raw_files[0], 'rb') as f:
                    raw_text = f.read().decode('utf-8', 'replace')
                with open(raw_files[1], 'rb') as f:
                    err_text = f.read().decode('utf-8', 'replace')
                ok, body = agy.parse_result(raw_text, err_text, rc)
                result.write(_append_git_status(body, cwd).encode('utf-8'))
                # 2/3/4/124 是 assist 自己的（用法错、没派、太短、超时），agy 退这些也报 5；原始退出码写在结果文件里
                return (0 if ok else 5 if rc in (0, 2, 3, 4, 124) else rc), False
            except subprocess.TimeoutExpired:
                _stop_group(process)
                if engine == 'agy':
                    result.write(_append_git_status('【没成】运行超时\n', cwd).encode('utf-8'))
                return 124, True
            except (OSError, subprocess.SubprocessError) as e:
                if process.poll() is None:
                    _stop_group(process)
                raise ExtError('等外包命令结束失败：%s' % e) from e
            except BaseException:   # 自己被停（TERM、Ctrl-C）：外包整组跟着停，不留没人管的进程
                _stop_group(process)
                if engine == 'agy' and result.tell() == 0:   # 0 字节的结果文件下次同一个 --out 还会被拒
                    try:   # 写不进（盘满）就算了，别盖掉原来的异常；直写底层文件，免得关文件时冲缓冲再报一次
                        result.raw.write('【没成】被中途停掉\n'.encode('utf-8'))
                    except OSError:
                        pass
                raise
    finally:
        for fh in (f_out, f_err):
            if fh is not None:
                try:
                    fh.close()
                except OSError:
                    pass
        for path in ([prompt_file] if prompt_file else []) + raw_files:
            try:
                os.unlink(path)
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


def claude_out(args):
    """（退出码, 合并输出）；起不来抛 ExtError。"""
    rc, out, _ = _run([_claude()] + list(args), 8)
    return rc, out


def zellij_out(args):
    rc, out, _ = _run(zellij_argv(*args), 5)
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


def _bg(argv, prompt):
    """prompt 是 None：不发任何话，会话起来停在空闲，不跑一轮。"""
    if prompt is not None:
        if prompt.lstrip().startswith('-'):
            prompt = '任务：\n' + prompt  # 以 - 开头会被 claude 当成选项
        argv = argv + [prompt]
    rc, out, _ = _run(argv, 60, cwd=os.path.expanduser('~'))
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
    return [x.strip() for x in _run(zellij_argv('list-sessions', '--no-formatting', '--short'), 15)[2].splitlines() if x.strip()]


def delete_session(name):
    """强删一个 zellij 会话；本来就没有也不算错。"""
    _run(zellij_argv('delete-session', '--force', name), 15)


def zj(*args):
    rc, out, stdout = _run(zellij_argv('action', *args), 15)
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


def tabs_in_session(session: str) -> Optional[list]:
    """查询指定 zellij 会话里的标签页 [(名字, 是不是当前页, tab_id)]；失败返回 None。"""
    if not isinstance(session, str) or not session.strip():
        return None
    try:
        rc, _, stdout = _run(zellij_argv('--session', session, 'action', 'list-tabs', '-s', '-j'), 5)
    except ExtError:
        return None
    if rc != 0:
        return None
    try:
        return [(t['name'], bool(t.get('active') or t.get('is_active')), t['tab_id']) for t in json.loads(stdout)]
    except (ValueError, TypeError, KeyError):
        return None


def proc_table() -> Optional[list]:
    """返回当前进程表 [(pid, ppid, command), ...]；查不到返回 None。"""
    try:
        rc, _, stdout = _run([os.environ.get('COMPANY_PS') or 'ps', '-axo', 'pid=,ppid=,command='], 3)
    except ExtError:
        return None
    if rc != 0:
        return None
    rows = []
    for line in stdout.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        try:
            rows.append((int(parts[0]), int(parts[1]), parts[2]))
        except ValueError:
            continue
    return rows


def terminate_pid(pid: int) -> bool:
    """温和向单个进程发 SIGTERM；拒绝 pid<=1 或自身。进程已不存在也算成功。"""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1 or pid == os.getpid():
        return False
    try:
        os.kill(pid, signal.SIGTERM)
        return True
    except ProcessLookupError:
        return True
    except OSError:
        return False


def agy_usage() -> tuple:
    """查一次 agy 套餐额度（JSON），返回 (退出码, stdout)。"""
    from . import agy
    rc, _, stdout = _run([agy.binary(), 'usage', '--json'], 30, env=agy.env())
    return rc, stdout


def agy_out(args, timeout=15) -> tuple:
    """运行短 agy 子命令（--version / --help / login --status / remote-control status），返回 (rc, 合并输出, stdout)。"""
    from . import agy
    try:
        exe = agy.binary()
    except agy.AgyError as e:
        raise ExtError(str(e)) from e
    return _run([exe] + list(args), timeout, env=agy.env())


_UUID_RE = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', re.I)


def _conv_unsure(why: str) -> None:
    """agy 会话列表查不准：往 cache/agy-conv-parse.log 记一行原因（不写会话 ID 和标题），返回 None。"""
    from . import paths
    log = paths.cache_dir() / 'agy-conv-parse.log'
    try:
        if log.exists() and log.stat().st_size > 256 * 1024:   # 一直查不准时每拍一行：攒到 256 KB 就不再记
            return None
        paths.cache_dir().mkdir(parents=True, exist_ok=True)
        with open(str(log), 'a', encoding='utf-8') as f:
            f.write('[%s] 解析不了 agy conversations list，送信全线礼让：%s\n' % (time.strftime('%m-%d %H:%M:%S'), why))
    except OSError:
        pass
    return None


def agy_active_conversations() -> Optional[set]:
    """当前在手机/网页或别处处于 active 的 agy 会话 ID（小写）集合。
    首行明说 0 条（Saved conversations: 0 / No saved conversations）返回空集合。
    子命令失败、超时、输出里找不到带 ID 和 STATUS 的表头时返回 None（不确定：调用方当作开着，不抢）。
    按表头里 ID、STATUS 两列的起止位置取值，不写死第几列。带 UUID 的行算数据行，别的行（页脚、空行）跳过；
    数据行切出来 ID 不是 UUID 或 STATUS 空着（列错位），或首行「Saved conversations: N」和数据行数对不上，都返回 None。"""
    try:
        rc, _, out = agy_out(['conversations', 'list', '--limit', '0', '--sort', 'age'], timeout=10)
    except ExtError as e:
        return _conv_unsure('agy conversations list 跑不起来：%s' % e)
    if rc != 0:
        return _conv_unsure('agy conversations list 退出码 %d' % rc)
    zero = bool(re.search(r'(?m)^\s*(?:Saved conversations:\s*0+\b|No saved conversations)', out))
    lines = out.splitlines()
    head = next((i for i, line in enumerate(lines) if {'ID', 'STATUS'} <= set(line.split())), None)
    if head is None:
        return set() if zero else _conv_unsure('输出里找不到带 ID、STATUS 的表头')
    cols = [(m.group(), m.start()) for m in re.finditer(r'\S+', lines[head])]
    span = {name: (start, cols[k + 1][1] if k + 1 < len(cols) else None) for k, (name, start) in enumerate(cols)}

    def cell(line, name):
        start, end = span[name]
        return line[start:end].strip()

    active, rows = set(), 0
    for k, line in enumerate(lines[head + 1:], head + 2):
        if not _UUID_RE.search(line):
            continue
        rows += 1
        sid, state = cell(line, 'ID'), cell(line, 'STATUS').lower()
        if not _UUID_RE.fullmatch(sid) or not state:
            return _conv_unsure('第 %d 行的 ID / STATUS 列对不上表头' % k)
        if state == 'active':
            active.add(sid.lower())
    total = re.search(r'(?m)^\s*Saved conversations:\s*(\d+)', out)
    if total and int(total.group(1)) != rows:
        return _conv_unsure('首行说 %s 条，解析出 %d 条' % (total.group(1), rows))
    if rows == 0 and not (total or zero):
        return _conv_unsure('找到表头但未解析出任何会话行')
    return active


STREAM_HARD_GRACE = 120
STREAM_EOF_WAIT = 5


def agy_stream_turn(prompt, cwd, model, timeout, sid=None, on_line=None) -> tuple:
    """跑一轮 agy stream-json，全程非阻塞按换行切并受硬截止时间约束，进程退出先清进程组，返回 (rc, timed_out, stderr_text)。"""
    from . import agy, paths
    argv = [agy.binary(), '-p', prompt, '--mode', 'auto', '--dangerously-skip-permissions',
            '--remote-control', '--output-format', 'stream-json']
    if sid:
        argv += ['--conversation', sid]
    argv += ['--model', model, '--settings', agy.ALLOW_OUTSIDE, '--print-timeout', '%ds' % max(1, int(timeout))]
    paths.cache_dir().mkdir(parents=True, exist_ok=True)
    fd_err, err_path = tempfile.mkstemp(prefix='agy-turn-err-', suffix='.tmp', dir=str(paths.cache_dir()))
    f_err = os.fdopen(fd_err, 'wb')
    process = None
    try:
        process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=f_err,
                                   cwd=str(cwd), env=agy.env(), start_new_session=True, close_fds=True)
        fd_out = process.stdout.fileno()
        os.set_blocking(fd_out, False)
        hard_deadline = time.monotonic() + max(1, int(timeout)) + STREAM_HARD_GRACE
        timed_out = False
        buf = bytearray()
        group_stopped = False
        drain_until = None
        saw_success = [False]

        def handle_line(text: str):
            s = text.strip()
            if s.startswith('{'):
                try:
                    ev = json.loads(s)
                    if isinstance(ev, dict) and ev.get('event') == 'result':
                        res = ev.get('result')
                        if isinstance(res, dict):
                            saw_success[0] = res.get('status') == 'SUCCESS' and not res.get('denied_actions')
                except (ValueError, RecursionError):
                    pass
            if on_line:
                on_line(text)

        def emit_ready(final=False):
            while True:
                nl = buf.find(b'\n')
                if nl < 0:
                    break
                raw_line = bytes(buf[:nl + 1])
                del buf[:nl + 1]
                handle_line(raw_line.decode('utf-8', 'replace'))
            if final and buf:
                tail = bytes(buf)
                buf.clear()
                handle_line(tail.decode('utf-8', 'replace'))

        eof = False
        while not eof:
            now_m = time.monotonic()
            rem = hard_deadline - now_m
            if rem <= 0:
                timed_out = True
                _stop_group(process)
                break
            exited = process.poll() is not None
            if exited and not group_stopped:
                _stop_group(process)
                group_stopped = True
                drain_until = min(hard_deadline, time.monotonic() + 0.3)
            wait_s = min(0.05, max(0.0, drain_until - time.monotonic())) if exited else min(0.5, rem)
            select.select([fd_out], [], [], wait_s)
            read_any = False
            while True:
                if time.monotonic() >= hard_deadline:
                    timed_out = True
                    _stop_group(process)
                    eof = True
                    break
                try:
                    chunk = os.read(fd_out, 65536)
                except BlockingIOError:
                    break
                except OSError as e:
                    if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                        break
                    eof = True
                    break
                if not chunk:
                    eof = True
                    break
                read_any = True
                buf.extend(chunk)
                emit_ready(final=False)
            if exited and not eof and (not read_any or time.monotonic() >= (drain_until or 0)):
                break
        emit_ready(final=True)
        if not timed_out:
            try:
                process.wait(timeout=STREAM_EOF_WAIT)
            except subprocess.TimeoutExpired:
                timed_out = True
            _stop_group(process)
        if timed_out and saw_success[0]:
            timed_out = False
            rc = 0
        else:
            rc = 124 if timed_out else (process.returncode or 0)
        f_err.close()
        f_err = None
        with open(err_path, 'rb') as ef:
            err_text = ef.read().decode('utf-8', 'replace')
        return rc, timed_out, err_text
    except BaseException:
        if process is not None:
            _stop_group(process)
        raise
    finally:
        if f_err is not None:
            try:
                f_err.close()
            except OSError:
                pass
        try:
            os.unlink(err_path)
        except OSError:
            pass


def _noop_sigint(signum, frame):
    pass


def agy_interactive(cwd, model, sid) -> int:
    """在当前终端交互打开 agy 会话（给 superclaude agy-open 调用）。"""
    from . import agy
    argv = [agy.binary(), '--mode', 'auto', '--dangerously-skip-permissions', '--remote-control',
            '--conversation', sid, '--model', model, '--settings', agy.ALLOW_OUTSIDE]
    prev_handler = None
    installed = False
    try:
        prev_handler = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGINT, _noop_sigint)
        installed = True
    except ValueError:
        pass
    try:
        return subprocess.call(argv, cwd=str(cwd), env=agy.env())
    finally:
        if installed:
            signal.signal(signal.SIGINT, prev_handler)


def argv_agy_open(pid: str, wait: bool = False) -> list:
    from . import paths
    return [sys.executable, str(paths.repo() / 'bin' / 'superclaude'), 'agy-open', pid] + (['--wait'] if wait else [])
