"""zellij 布局：每人一个标签页（左任务栏、右对话位），让标签页和花名册保持一致，切页。
标签页的名字是编号，所以改名、换部门不用动标签页，只有加人、删人要动。"""
import fcntl
import json
import textwrap
import time

from . import ext, paths

SIDE = 36              # 任务栏窗格里面能画的列数；无边框布局里 size 写 SIDE + 1（中间竖分隔线占 1 列）
OUTSIDE = '_outside'   # 花名册以外的会话那一页，不在花名册里
HOME = 'zongkong'      # 所在的那页被关掉了，就回总裁办公室


def _panes(pid):
    q = lambda s: json.dumps(s, ensure_ascii=False)
    cmd = q(str(paths.repo() / 'bin' / 'superclaude'))
    return ('pane split_direction="vertical" {\n'
            '    pane size=%d name="任务栏" command="/usr/bin/python3" {\n'
            '        args %s "ui" %s\n'
            '    }\n'
            '    pane focus=true name="" command="/usr/bin/python3" {\n'
            '        args %s "pane" %s\n'
            '    }\n'
            '}\n') % (SIDE + 1, cmd, q(pid), cmd, q(pid))


def tab_kdl(pid) -> str:
    """一个标签页的布局，给 new-tab --name <pid> 用。
    不带 tab 节点：zellij 0.44.3 的 new-tab 遇到带 tab 的布局可能报「Tab layout cannot itself have tabs」，名字由 --name 给。"""
    return 'layout {\n%s}\n' % textwrap.indent(_panes(pid), '    ')


def layout_kdl(people) -> str:
    ids = [p['id'] for p in people] + [OUTSIDE]
    tabs = ''.join('tab name=%s%s {\n%s}\n' % (json.dumps(pid, ensure_ascii=False), ' focus=true' if i == 0 else '',
                                               textwrap.indent(_panes(pid), '    '))
                   for i, pid in enumerate(ids))
    return 'layout {\n%s}\n' % textwrap.indent(tabs, '    ')


def _new_tab(pid) -> None:
    if not ext.zj('new-tab', '--name', pid, '--layout-string', tab_kdl(pid)).strip():
        deadline = time.monotonic() + 10   # zellij 0.44.3 高负载下 new-tab 超 1 秒先空手返回，等它真正落完页再切回原页
        while time.monotonic() < deadline and not any(n == pid and a for n, a, _ in ext.tabs()):
            time.sleep(0.2)


def sync_tabs(people, gone=()) -> tuple:
    """花名册有、标签页没有的建上；gone（上一份花名册有、这一份没有的编号）那几页关掉，别的页一律不碰
    （包括老板自己开的）。返回（新建的，关掉的）。
    十几个任务栏会同时来同步，加锁排队，在锁里现查标签页，后来的就什么都不用做。"""
    want = [p['id'] for p in people] + [OUTSIDE]
    lock_path = paths.cache_dir() / 'tabs.lock'
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(lock_path), 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        tabs = ext.tabs()
        have = [name for name, _, _ in tabs]
        back = next((name for name, active, _ in tabs if active), None)
        added = [pid for pid in want if pid not in have]
        closing = [(name, tid) for name, _, tid in tabs if name in gone and name not in want]
        if not added and not closing:
            return [], []
        closed = []
        try:
            for pid in added:
                _new_tab(pid)
            for name, tid in closing:   # 按编号关：不用先切过去，切换没成功也不会关错页
                ext.zj('close-tab', '--tab-id', str(tid))
                closed.append(name)
        finally:
            # 新建会换到新页、关掉当前页会落到隔壁页：这两种回到原来那页（它被关了就去总裁办公室），焦点给对话位。
            # 只关了别的页：不切页、不动焦点。中途出错也照这个办
            if added or back in closed:
                ext.zj('go-to-tab-name', back if back and back not in closed else HOME)
                ext.zj('move-focus', 'right')
    return added, closed


def goto(pid) -> None:
    ext.zj('move-focus', 'right')   # 离开的这页焦点还给对话位，下次不管怎么回来，打字都进对话
    if pid == OUTSIDE and not any(name == OUTSIDE for name, _, _ in ext.tabs()):
        _new_tab(OUTSIDE)
    ext.zj('go-to-tab-name', pid)
    ext.zj('move-focus', 'right')   # 到达那页焦点给对话位，接着就能打字
