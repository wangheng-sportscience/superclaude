"""外部命令的唯一出口。别的文件不得自己起子进程。"""; import errno, json, os, re, select, signal, subprocess, sys, tempfile, threading, time
from typing import Optional; from . import paths; _DETACHED = []; _DETACHED_LOCK = threading.Lock(); _HELPER_PROC = {'agy': 'Agy', 'grok': 'Grok'}; KILL_AFTER, _POLL = 3, 0.05
_GIT_SAFE = ('--no-pager', '-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=/dev/null'); _STOP_SIGS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
REMOTE_ROLES = ('console', 'leader', 'staff'); _UUID_RE = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', re.I)
STREAM_HARD_GRACE, STREAM_EOF_WAIT, STREAM_STALL_TIMEOUT, _TREE_PROBE_GAP = 120, 5, 25 * 60, 15.0; _UPTIME_CLK = getattr(time, 'CLOCK_UPTIME_RAW', None)
def awake_clock() -> float:
    if _UPTIME_CLK is not None:
        try: return time.clock_gettime(_UPTIME_CLK)
        except OSError: pass
    return time.monotonic()
class ExtError(Exception):
    def __init__(self, msg, output=''): super().__init__(msg); self.output = output
class CopyStarted(ExtError):
    def __init__(self, msg, job): super().__init__(msg); self.job = job
def _claude(): return os.environ.get('COMPANY_CLAUDE') or 'claude'
def _zellij(): return os.environ.get('COMPANY_ZELLIJ') or 'zellij'
def _run(argv, timeout, cwd=None, text_in=None, env=None):
    try: p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, cwd=cwd, encoding='utf-8', errors='replace', input=text_in, env=env)
    except subprocess.TimeoutExpired as e: raise ExtError('命令超时：%s' % ' '.join(map(str, argv[:3]))) from e
    except OSError as e: raise ExtError('命令起不来：%s' % e) from e
    return p.returncode, (p.stdout or '') + (p.stderr or ''), p.stdout or ''
def open_url(url) -> bool: return _run(['/usr/bin/open', url], 10)[0] == 0
def osascript_js(script: str, timeout: int = 5) -> tuple: return _run([os.environ.get('COMPANY_OSASCRIPT') or '/usr/bin/osascript', '-l', 'JavaScript', '-e', script], timeout)
def copy(text) -> bool: return _run(['/usr/bin/pbcopy'], 5, text_in=text)[0] == 0
def image_preview(path):
    with tempfile.TemporaryDirectory() as directory:
        out = os.path.join(directory, 'preview.jpg'); argv = ['/usr/bin/sips', '-s', 'format', 'jpeg', '-s', 'formatOptions', '80', '-Z', '1600', path, '--out', out]
        try:
            if _run(argv, 60)[0] != 0: return None
            with open(out, 'rb') as f: return f.read() or None
        except (ExtError, OSError): return None
def start_detached(argv):
    from . import agy
    with _DETACHED_LOCK: _DETACHED[:] = [p for p in _DETACHED if p.poll() is None]
    try: process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=agy.env(), start_new_session=True, close_fds=True)
    except (OSError, ValueError, subprocess.SubprocessError): return False
    with _DETACHED_LOCK: _DETACHED.append(process)
    return process.pid
def _agy_print_args(args) -> bool: return any(a in ('-p', '--print', '--prompt') or a.startswith(('--print=', '--prompt=')) for a in args)
def helpers_busy():
    try: rc, _, stdout = _run([os.environ.get('COMPANY_PS') or 'ps', '-axo', 'tty=,command='], 3)
    except ExtError: return []
    busy = set()
    for line in stdout.splitlines() if rc == 0 else ():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == '??':
            exe = os.path.basename(parts[1])
            if exe in _HELPER_PROC and (exe != 'agy' or _agy_print_args(parts[2:])): busy.add(_HELPER_PROC[exe])
    return sorted(busy)
def _in_git_repo(directory) -> bool:
    d = os.path.abspath(directory)
    while not os.path.lexists(os.path.join(d, '.git')):
        if os.path.dirname(d) == d: return False
        d = os.path.dirname(d)
    return True
def git_branch(directory):
    if not _in_git_repo(directory): return None
    rc, out, stdout = _run(['git', *_GIT_SAFE, '-C', directory, 'symbolic-ref', '--short', '-q', 'HEAD'], 5)
    if rc == 0 and stdout.strip(): return stdout.strip()
    if rc == 1 and not out.strip(): return ''
    raise ExtError('查不出 %s 在哪个分支：%s' % (directory, out.strip()[:200] or '退出码 %d' % rc))
def git_status(directory) -> str:
    if not _in_git_repo(directory): return ''
    try: rc, out, stdout = _run(['git', '--no-optional-locks', *_GIT_SAFE, '-C', directory, 'status', '--short'], 10)
    except ExtError as e: return '（git status 失败：%s）' % e
    return stdout.strip() if rc == 0 else '（git status 退出码 %d：%s）' % (rc, out.strip()[:200])
def _stop_group(process):
    def send(sig):
        try: os.killpg(process.pid, sig); return True
        except OSError: return False
    old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, _STOP_SIGS)
    try:
        send(signal.SIGTERM); deadline = time.monotonic() + KILL_AFTER
        while send(0) and time.monotonic() < deadline: process.poll(); time.sleep(_POLL)
        if send(0): send(signal.SIGKILL)
        process.wait()
    finally: signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)
def _append_git_status(text: str, cwd: str) -> str: st = git_status(cwd); return (text.rstrip('\n') + '\n\n——git status --short——\n' + st + '\n') if st else text
def _close_quiet(*fhs):
    for fh in fhs:
        if fh is not None: paths.silent(lambda: fh.close())
def _unlink_quiet(*paths_list):
    for p in paths_list:
        if p: paths.silent(lambda: os.unlink(p))
def run_reconcile_grok(task_file, cwd, out_file, timeout: int) -> tuple:
    from . import paths; argv = [os.environ.get('COMPANY_GROK') or 'grok', '--prompt-file', str(task_file), '--cwd', str(cwd),
            '--sandbox', 'read-only', '--disable-web-search', '--no-subagents', '--no-plan', '--no-memory', '--permission-mode', 'dontAsk', '--max-turns', '25', '--output-format', 'plain']
    env = dict(os.environ, GROK_MEMORY='0'); process = f_err = err_path = None
    try:
        paths.cache_dir().mkdir(parents=True, exist_ok=True); fd_err, err_path = tempfile.mkstemp(prefix='grok-rec-err-', suffix='.tmp', dir=str(paths.cache_dir())); f_err = os.fdopen(fd_err, 'wb')
        with open(str(out_file), 'wb') as f_out:
            process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=f_out, stderr=f_err, cwd=str(cwd), env=env, start_new_session=True, close_fds=True)
            try: rc, timed_out = process.wait(timeout=max(1, int(timeout))), False
            except subprocess.TimeoutExpired: rc, timed_out = 124, True
            _stop_group(process)
        f_err.close(); f_err = None
        with open(err_path, 'rb') as ef: return rc, timed_out, ef.read().decode('utf-8', 'replace').strip()[-500:]
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        if process is not None and process.poll() is None: _stop_group(process)
        return 127, False, str(e)
    except BaseException:
        if process is not None: _stop_group(process)
        raise
    finally: _close_quiet(f_err); _unlink_quiet(err_path)
def run_helper(engine, prompt, cwd, out, timeout, on_start=None, model=None):
    from . import agy, paths; prompt_file, raw_files, env = None, [], os.environ.copy()
    if engine == 'agy':
        try: argv, env = agy.argv(prompt, model or agy.default_model(), timeout), agy.env()
        except agy.AgyError as e: raise ExtError('外包命令起不来：%s' % e) from e
    elif engine == 'deepseek':
        argv = [os.environ.get('COMPANY_DSH') or 'dsh', '--profile', 'headless', prompt]; env['DSH_HOME'] = os.environ.get('COMPANY_DSH_HOME') or os.path.expanduser('~/.dsh-headless'); env['DSH_PERMISSION_MODE'] = 'read-only'
    else:
        try:
            paths.cache_dir().mkdir(parents=True, exist_ok=True); fd, prompt_file = tempfile.mkstemp(prefix='grok-', suffix='.md', dir=str(paths.cache_dir()))
            with os.fdopen(fd, 'w', encoding='utf-8') as f: f.write(prompt)
        except OSError as e: raise ExtError('Grok 临时材料写不了：%s' % e) from e
        argv = [os.environ.get('COMPANY_GROK') or 'grok', '--prompt-file', prompt_file, '--sandbox', 'read-only', '--disable-web-search', '--no-subagents', '--no-plan', '--verbatim', '--tools', '', '--max-turns', '6']
        env['GROK_MEMORY'] = '0'
    process = f_out = f_err = None
    try:
        try: result = open(out, 'xb')
        except OSError as e: raise ExtError('结果文件写不了：%s' % e) from e
        with result:
            if engine == 'agy':
                try:
                    paths.cache_dir().mkdir(parents=True, exist_ok=True)
                    for pfx in ('agy-out-', 'agy-err-'):
                        fd, p = tempfile.mkstemp(prefix=pfx, suffix='.tmp', dir=str(paths.cache_dir())); raw_files.append(p)
                        if pfx == 'agy-out-': f_out = os.fdopen(fd, 'wb')
                        else: f_err = os.fdopen(fd, 'wb')
                except OSError as e: _unlink_quiet(out); raise ExtError('agy 临时输出文件写不了：%s' % e) from e
                stdout_dest, stderr_dest = f_out, f_err
            else: stdout_dest, stderr_dest = result, subprocess.STDOUT
            try: process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=stdout_dest, stderr=stderr_dest, cwd=cwd, env=env, start_new_session=True, close_fds=True)
            except (OSError, ValueError, subprocess.SubprocessError) as e: _unlink_quiet(out); raise ExtError('外包命令起不来：%s' % e) from e
            try:
                if on_start: on_start(process.pid)
                rc = process.wait(timeout=timeout); _stop_group(process)
                if engine != 'agy': return rc, False
                _close_quiet(f_out, f_err); f_out = f_err = None
                with open(raw_files[0], 'rb') as f0, open(raw_files[1], 'rb') as f1: ok, body = agy.parse_result(f0.read().decode('utf-8', 'replace'), f1.read().decode('utf-8', 'replace'), rc)
                result.write(_append_git_status(body, cwd).encode('utf-8')); return (0 if ok else 5 if rc in (0, 2, 3, 4, 124) else rc), False
            except subprocess.TimeoutExpired:
                _stop_group(process)
                if engine == 'agy': result.write(_append_git_status('【没成】运行超时\n', cwd).encode('utf-8'))
                return 124, True
            except (OSError, subprocess.SubprocessError) as e:
                if process.poll() is None: _stop_group(process)
                raise ExtError('等外包命令结束失败：%s' % e) from e
            except BaseException:
                _stop_group(process)
                if engine == 'agy' and result.tell() == 0: paths.silent(lambda: result.raw.write('【没成】被中途停掉\n'.encode('utf-8')))
                raise
    finally: _close_quiet(f_out, f_err); _unlink_quiet(prompt_file, *raw_files)
def attached(job, name, sid) -> Optional[bool]:
    try: rc, _, stdout = _run([os.environ.get('COMPANY_PS') or 'ps', '-axo', 'command='], 3)
    except ExtError: return None
    if rc != 0: return None
    wanted = {x for x in (job, name, sid) if x}; return any(('attach ' + x) in line for line in stdout.splitlines() for x in wanted)
def claude_out(args): rc, out, _ = _run([_claude()] + list(args), 8); return rc, out
def zellij_out(args): rc, out, _ = _run(zellij_argv(*args), 5); return rc, out
def agents(everything=False, timeout=8):
    rc, out, stdout = _run([_claude(), 'agents', '--json'] + (['--all'] if everything else []), timeout)
    if rc != 0: raise ExtError('claude agents 退出码 %d' % rc, out)
    try: data = json.loads(stdout)
    except ValueError as e: raise ExtError('claude agents 输出不是合法 JSON', out) from e
    if not isinstance(data, list): raise ExtError('claude agents 输出不是列表', out)
    return data
def _bg(argv, prompt):
    if prompt is not None: argv = argv + [('任务：\n' + prompt) if prompt.lstrip().startswith('-') else prompt]
    _, out, _ = _run(argv, 60, cwd=os.path.expanduser('~')); m = re.search(r'backgrounded · (\w+)', out)
    if not m: raise ExtError('取不到后台编号，输出末尾：' + out[-600:], out)
    return m.group(1)
def bg_new(name, prompt=None, model=None, effort=None, remote=False):
    argv = [_claude(), '--bg', '--name', name]
    if model: argv += ['--model', model]
    if effort: argv += ['--effort', effort]
    if remote: argv.append('--remote-control=' + name)
    return _bg(argv, prompt)
def bg_wake(sid, prompt=None):
    job = _bg([_claude(), '--resume', sid, '--bg'], prompt)
    if not sid.startswith(job): raise CopyStarted('叫醒时另起了一份新会话（编号 %s 不是 %s 的前缀）' % (job, sid), job)
    return job
def stop(job):
    rc, out, _ = _run([_claude(), 'stop', job], 30)
    if rc != 0: raise ExtError('claude stop 退出码 %d：%s' % (rc, out[-300:]), out)
def argv_attach(job): return [_claude(), 'attach', job]
def argv_sessions(): return [_claude(), 'agents']
def zellij_argv(*args): return [_zellij()] + list(args)
def sessions(): return [x.strip() for x in _run(zellij_argv('list-sessions', '--no-formatting', '--short'), 15)[2].splitlines() if x.strip()]
def delete_session(name): _run(zellij_argv('delete-session', '--force', name), 15)
def zj(*args):
    rc, out, stdout = _run(zellij_argv('action', *args), 15)
    if rc != 0: raise ExtError('zellij action %s 退出码 %d' % (' '.join(args[:1]), rc), out)
    return stdout
def _parse_tabs(raw: str) -> list: return [(t['name'], bool(t.get('active') or t.get('is_active')), t['tab_id']) for t in json.loads(raw)]
def tabs():
    out = zj('list-tabs', '-s', '-j')
    try: return _parse_tabs(out)
    except (ValueError, TypeError, KeyError) as e: raise ExtError('zellij list-tabs 输出看不懂', out) from e
def tabs_in_session(session: str) -> Optional[list]:
    if not isinstance(session, str) or not session.strip(): return None
    try: rc, _, stdout = _run(zellij_argv('--session', session, 'action', 'list-tabs', '-s', '-j'), 5); return _parse_tabs(stdout) if rc == 0 else None
    except (ExtError, ValueError, TypeError, KeyError): return None
def proc_table() -> Optional[list]:
    try: rc, _, stdout = _run([os.environ.get('COMPANY_PS') or 'ps', '-axo', 'pid=,ppid=,command='], 3)
    except ExtError: return None
    if rc != 0: return None
    rows = []
    for line in stdout.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) >= 3: paths.silent(lambda: rows.append((int(parts[0]), int(parts[1]), parts[2])), ValueError)
    return rows
def _tree_activity_sig(root_pid: int) -> Optional[tuple]:
    try: rc, _, stdout = _run([os.environ.get('COMPANY_PS') or 'ps', '-axo', 'pid=,ppid=,time=,command='], 3)
    except ExtError: return None
    if rc != 0: return None
    by_ppid, info = {}, {}
    for line in stdout.splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) >= 4:
            try: pid, ppid = int(parts[0]), int(parts[1]); by_ppid.setdefault(ppid, []).append(pid); info[pid] = (parts[2], parts[3][:80])
            except ValueError: pass
    seen, stack = set(), [root_pid]
    while stack:
        cur = stack.pop()
        if cur not in seen and cur in info: seen.add(cur); stack.extend(by_ppid.get(cur, ()))
    return tuple(sorted((pid, info[pid][0], info[pid][1]) for pid in seen))
def terminate_pid(pid: int) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1 or pid == os.getpid(): return False
    try: os.kill(pid, signal.SIGTERM); return True
    except ProcessLookupError: return True
    except OSError: return False
def agy_usage() -> tuple: from . import agy; rc, _, stdout = _run([agy.binary(), 'usage', '--json'], 30, env=agy.env()); return rc, stdout
def agy_out(args, timeout=15) -> tuple:
    from . import agy
    try: return _run([agy.binary()] + list(args), timeout, env=agy.env())
    except agy.AgyError as e: raise ExtError(str(e)) from e
def _conv_unsure(why: str) -> None:
    from . import paths; log = paths.cache_dir() / 'agy-conv-parse.log'
    try:
        if not (log.exists() and log.stat().st_size > 256 * 1024):
            paths.cache_dir().mkdir(parents=True, exist_ok=True)
            with open(str(log), 'a', encoding='utf-8') as f: f.write('[%s] 解析不了 agy conversations list，送信全线礼让：%s\n' % (time.strftime('%m-%d %H:%M:%S'), why))
    except OSError: pass
    return None
def agy_active_conversations() -> Optional[set]:
    try: rc, _, out = agy_out(['conversations', 'list', '--limit', '0', '--sort', 'age'], timeout=10)
    except ExtError as e: return _conv_unsure('agy conversations list 跑不起来：%s' % e)
    if rc != 0: return _conv_unsure('agy conversations list 退出码 %d' % rc)
    zero = bool(re.search(r'(?m)^\s*(?:Saved conversations:\s*0+\b|No saved conversations)', out)); lines = out.splitlines(); head = next((i for i, line in enumerate(lines) if {'ID', 'STATUS'} <= set(line.split())), None)
    if head is None: return set() if zero else _conv_unsure('输出里找不到带 ID、STATUS 的表头')
    cols = [(m.group(), m.start()) for m in re.finditer(r'\S+', lines[head])]; span = {name: (start, cols[k + 1][1] if k + 1 < len(cols) else None) for k, (name, start) in enumerate(cols)}; active, rows = set(), 0
    for k, line in enumerate(lines[head + 1:], head + 2):
        if not _UUID_RE.search(line): continue
        rows += 1; s0, e0 = span['ID']; s1, e1 = span['STATUS']; sid, state = line[s0:e0].strip(), line[s1:e1].strip().lower()
        if not _UUID_RE.fullmatch(sid) or not state: return _conv_unsure('第 %d 行的 ID / STATUS 列对不上表头' % k)
        if state == 'active': active.add(sid.lower())
    total = re.search(r'(?m)^\s*Saved conversations:\s*(\d+)', out)
    if total and int(total.group(1)) != rows: return _conv_unsure('首行说 %s 条，解析出 %d 条' % (total.group(1), rows))
    if rows == 0 and not (total or zero): return _conv_unsure('找到表头但未解析出任何会话行')
    return active
def agy_stream_turn(prompt, cwd, model, timeout, sid=None, on_line=None, stall_timeout=None, allow_slash=False) -> tuple:
    from . import agy, paths; safe_prompt = ('任务：\n' + prompt) if (isinstance(prompt, str) and not allow_slash and prompt.lstrip().startswith('/')) else prompt
    settings_json = '{"allowNonWorkspaceAccess":true,"disableSlashCommands":false}' if allow_slash else agy.ALLOW_OUTSIDE
    argv = [agy.binary(), '-p', safe_prompt, '--mode', 'auto', '--dangerously-skip-permissions', '--remote-control', '--output-format', 'stream-json']
    if sid: argv += ['--conversation', sid]
    argv += ['--model', model, '--settings', settings_json, '--print-timeout', '%ds' % max(1, int(timeout))]; paths.cache_dir().mkdir(parents=True, exist_ok=True)
    fd_err, err_path = tempfile.mkstemp(prefix='agy-turn-err-', suffix='.tmp', dir=str(paths.cache_dir())); f_err = os.fdopen(fd_err, 'wb'); process = None
    eff_stall = float(STREAM_STALL_TIMEOUT if stall_timeout is None else stall_timeout); tpath = paths.agy_transcript_file(sid) if sid else None
    def tstat():
        try: st = tpath.stat() if tpath else None; return (st.st_mtime_ns, st.st_size) if st else None
        except OSError: return None
    try:
        process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=f_err, cwd=str(cwd), env=agy.env(), start_new_session=True, close_fds=True)
        fd_out = process.stdout.fileno(); os.set_blocking(fd_out, False); t0 = awake_clock(); hard_deadline = t0 + max(1, int(timeout)) + STREAM_HARD_GRACE
        last_active, last_tstat, last_probe, last_tree = t0, tstat(), t0, None; timed_out, group_stopped, drain_until, eof = False, False, None, False; buf, saw_success = bytearray(), [False]
        def handle_line(text: str):
            s = text.strip()
            if s.startswith('{'):
                try:
                    ev = json.loads(s)
                    if isinstance(ev, dict) and ev.get('event') == 'result' and isinstance(ev.get('result'), dict): saw_success[0] = ev['result'].get('status') == 'SUCCESS' and not ev['result'].get('denied_actions')
                except (ValueError, RecursionError): pass
            if on_line: on_line(text)
        def emit_ready(final=False):
            while True:
                nl = buf.find(b'\n')
                if nl < 0: break
                raw_line = bytes(buf[:nl + 1]); del buf[:nl + 1]; handle_line(raw_line.decode('utf-8', 'replace'))
            if final and buf: tail = bytes(buf); buf.clear(); handle_line(tail.decode('utf-8', 'replace'))
        while not eof:
            now_a = awake_clock(); cur_ts = tstat()
            if cur_ts != last_tstat: last_tstat, last_active = cur_ts, now_a
            elif not group_stopped and now_a - last_active >= min(eff_stall * 0.5, _TREE_PROBE_GAP) and now_a - last_probe >= min(eff_stall * 0.5, _TREE_PROBE_GAP):
                last_probe = now_a; sig = _tree_activity_sig(process.pid)
                if sig is not None and last_tree is not None and sig != last_tree: last_active = now_a
                if sig is not None: last_tree = sig
            rem = min(hard_deadline - now_a, (last_active + eff_stall - now_a) if eff_stall > 0 else (hard_deadline - now_a))
            if rem <= 0: timed_out = True; _stop_group(process); break
            exited = process.poll() is not None
            if exited and not group_stopped: _stop_group(process); group_stopped = True; drain_until = min(hard_deadline, awake_clock() + 0.3)
            wait_s = min(0.05, max(0.0, drain_until - awake_clock())) if exited else min(0.5, rem); select.select([fd_out], [], [], wait_s); read_any = False
            while True:
                if awake_clock() >= hard_deadline: timed_out, eof = True, True; _stop_group(process); break
                try: chunk = os.read(fd_out, 65536)
                except BlockingIOError: break
                except OSError as e:
                    if e.errno not in (errno.EAGAIN, errno.EWOULDBLOCK): eof = True
                    break
                if not chunk: eof = True; break
                read_any, last_active = True, awake_clock(); buf.extend(chunk); emit_ready(final=False)
            if exited and not eof and (not read_any or awake_clock() >= (drain_until or 0)): break
        emit_ready(final=True)
        if not timed_out:
            try: process.wait(timeout=STREAM_EOF_WAIT)
            except subprocess.TimeoutExpired: timed_out = True
            _stop_group(process)
        rc = 0 if (timed_out and saw_success[0]) else (124 if timed_out else (process.returncode or 0))
        if timed_out and saw_success[0]: timed_out = False
        f_err.close(); f_err = None
        with open(err_path, 'rb') as ef: return rc, timed_out, ef.read().decode('utf-8', 'replace')
    except BaseException:
        if process is not None: _stop_group(process)
        raise
    finally:
        if process is not None and getattr(process, 'stdout', None) is not None: _close_quiet(process.stdout)
        _close_quiet(f_err); _unlink_quiet(err_path)
def _noop_sigint(signum, frame): pass
def agy_interactive(cwd, model, sid) -> int:
    from . import agy; argv = [agy.binary(), '--mode', 'auto', '--dangerously-skip-permissions', '--remote-control', '--conversation', sid, '--model', model, '--settings', agy.ALLOW_OUTSIDE]; prev_handler, installed = None, False
    try: prev_handler = signal.getsignal(signal.SIGINT); signal.signal(signal.SIGINT, _noop_sigint); installed = True
    except ValueError: pass
    try: return subprocess.call(argv, cwd=str(cwd), env=agy.env())
    finally:
        if installed: signal.signal(signal.SIGINT, prev_handler)
def argv_agy_open(pid: str, wait: bool = False) -> list: from . import paths; return [sys.executable, str(paths.repo() / 'bin' / 'superclaude'), 'agy-open', pid] + (['--wait'] if wait else [])
