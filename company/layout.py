"""zellij 布局：每人一个标签页（左任务栏、右对话位），保持标签页与花名册同步及切页。"""
import fcntl, json, textwrap, time
from . import ext, paths
SIDE, OUTSIDE, HOME = 36, '_outside', 'zongkong'
def _panes(pid):
    q = lambda s: json.dumps(s, ensure_ascii=False); cmd = q(str(paths.repo() / 'bin' / 'superclaude'))
    return ('pane split_direction="vertical" {\n    pane size=%d name="任务栏" command="/usr/bin/python3" {\n'
            '        args %s "ui" %s\n    }\n    pane focus=true name="" command="/usr/bin/python3" {\n'
            '        args %s "pane" %s\n    }\n}\n') % (SIDE + 1, cmd, q(pid), cmd, q(pid))
def tab_kdl(pid) -> str: return 'layout {\n%s}\n' % textwrap.indent(_panes(pid), '    ')
def layout_kdl(people) -> str:
    ids = [p['id'] for p in people] + [OUTSIDE]; tabs = ''.join('tab name=%s%s {\n%s}\n' % (json.dumps(pid, ensure_ascii=False), ' focus=true' if i == 0 else '',
                                               textwrap.indent(_panes(pid), '    ')) for i, pid in enumerate(ids))
    return 'layout {\n%s}\n' % textwrap.indent(tabs, '    ')
def _new_tab(pid) -> None:
    if not ext.zj('new-tab', '--name', pid, '--layout-string', tab_kdl(pid)).strip():
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not any(n == pid and a for n, a, _ in ext.tabs()): time.sleep(0.2)
def sync_tabs(people, gone=()) -> tuple:
    want = [p['id'] for p in people] + [OUTSIDE]; lp = paths.cache_dir() / 'tabs.lock'; lp.parent.mkdir(parents=True, exist_ok=True)
    with open(str(lp), 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX); tabs = ext.tabs(); have = [name for name, _, _ in tabs]; back = next((name for name, active, _ in tabs if active), None)
        added = [pid for pid in want if pid not in have]; closing = [(name, tid) for name, _, tid in tabs if name in gone and name not in want]
        if not added and not closing: return [], []
        closed = []
        try:
            for pid in added: _new_tab(pid)
            for name, tid in closing: ext.zj('close-tab', '--tab-id', str(tid)); closed.append(name)
        finally:
            if added or back in closed: ext.zj('go-to-tab-name', back if back and back not in closed else HOME); ext.zj('move-focus', 'right')
    return added, closed
def goto(pid) -> None:
    ext.zj('move-focus', 'right')
    if pid == OUTSIDE and not any(name == OUTSIDE for name, _, _ in ext.tabs()): _new_tab(OUTSIDE)
    ext.zj('go-to-tab-name', pid); ext.zj('move-focus', 'right')
