"""第 1 项单测：硬盘唯一真值读数（company/disk.py、superclaude 硬盘、任务栏刷新与顶部提醒行）。"""
from collections import namedtuple
import importlib.machinery
import importlib.util
import io
import json
import multiprocessing
import os
import sys
import time
from contextlib import redirect_stdout
from unittest import mock

from company import ext, paths, render, roster, tui
from tests.helpers import Case

_Usage = namedtuple('_Usage', ('total', 'used', 'free'))


def _load_cli():
    loader = importlib.machinery.SourceFileLoader('superclaude_disk_cli', str(paths.repo() / 'bin' / 'superclaude'))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _concurrent_worker(data_dir: str, count_file: str, start_evt, out_q):
    os.environ['COMPANY_DATA'] = data_dir
    from company import disk

    def slow_measure():
        with open(count_file, 'a', encoding='utf-8') as f:
            f.write('1\n')
        time.sleep(0.25)
        return 12 * disk.GB, 9 * disk.GB

    start_evt.wait(timeout=5)
    with mock.patch.object(disk, 'measure', side_effect=slow_measure):
        res = disk.reading(max_age=60)
    out_q.put(res)


def _concurrent_zero_worker(data_dir: str, count_file: str, start_evt, out_q):
    os.environ['COMPANY_DATA'] = data_dir
    from company import disk

    def slow_measure():
        time.sleep(0.05)
        with open(count_file, 'a', encoding='utf-8') as f:
            f.write('1\n')
        time.sleep(0.25)
        return 11 * disk.GB, 7 * disk.GB

    start_evt.wait(timeout=5)
    with mock.patch.object(disk, 'measure', side_effect=slow_measure):
        res = disk.reading(max_age=0)
    out_q.put(res)


class TestDisk(Case):
    def test_measure_uses_osascript_and_never_fabricates_on_failure(self):
        from company import disk
        want_avail = int(9.5 * disk.GB)
        want_free = int(4.2 * disk.GB)
        with mock.patch.object(ext, 'osascript_js', return_value=(0, str(want_avail) + '\n', str(want_avail) + '\n')) as osa, \
                mock.patch.object(disk.shutil, 'disk_usage', return_value=_Usage(100 * disk.GB, 90 * disk.GB, want_free)):
            got = disk.measure()
        self.assertEqual(got, (want_avail, want_free))
        script_arg = osa.call_args.args[0]
        self.assertIn('NSURLVolumeAvailableCapacityForImportantUsageKey', script_arg)
        self.assertIn('ObjC.import("Foundation")', script_arg)

        # osascript 默认超时 5 秒；失败、乱码、布尔、NaN、非纯十进制整数、或非满盘（free > 0）时异常返回 0：一律返回 None，绝不编数
        import inspect
        self.assertEqual(inspect.signature(ext.osascript_js).parameters['timeout'].default, 5)
        for bad in (
            mock.patch.object(ext, 'osascript_js', return_value=(1, 'err', '')),
            mock.patch.object(ext, 'osascript_js', return_value=(0, 'undefined\n', 'undefined\n')),
            mock.patch.object(ext, 'osascript_js', return_value=(0, 'NaN\n', 'NaN\n')),
            mock.patch.object(ext, 'osascript_js', return_value=(0, 'true\n', 'true\n')),
            mock.patch.object(ext, 'osascript_js', return_value=(0, '100.0\n', '100.0\n')),
            mock.patch.object(ext, 'osascript_js', return_value=(0, '0\n', '0\n')),
            mock.patch.object(ext, 'osascript_js', return_value=(0, '', '')),
            mock.patch.object(ext, 'osascript_js', side_effect=ext.ExtError('osascript 超时')),
        ):
            with bad, mock.patch.object(disk.shutil, 'disk_usage', return_value=_Usage(100, 50, 50)):
                self.assertIsNone(disk.measure())
                self.assertFalse(disk.disk_file().exists())

        # 真 0 字节满盘（avail == 0 且 free == 0）：保留 (0, 0) 真值不误吞
        with mock.patch.object(ext, 'osascript_js', return_value=(0, '0\n', '0\n')), \
                mock.patch.object(disk.shutil, 'disk_usage', return_value=_Usage(100, 100, 0)):
            self.assertEqual(disk.measure(), (0, 0))

        with mock.patch.object(ext, 'osascript_js', return_value=(0, '1000', '1000')), \
                mock.patch.object(disk.shutil, 'disk_usage', side_effect=OSError('disk error')):
            self.assertIsNone(disk.measure())

    def test_reading_cache_hit_expiry_failure_and_ten_minute_stale(self):
        from company import disk
        t0 = 1700000000.0
        calls = []

        def fake_measure():
            calls.append(1)
            return int(10.4 * disk.GB), int(6.1 * disk.GB)

        with mock.patch.object(disk, 'measure', side_effect=fake_measure):
            r1 = disk.reading(max_age=60, now=t0)
            self.assertEqual(len(calls), 1)
            self.assertEqual((r1['avail'], r1['free'], r1['at'], r1['stale']),
                             (int(10.4 * disk.GB), int(6.1 * disk.GB), t0, False))
            # 60 秒内直接用缓存，不再量
            r2 = disk.reading(max_age=60, now=t0 + 45)
            self.assertEqual(len(calls), 1)
            self.assertEqual((r2['avail'], r2['at'], r2['age'], r2['stale']), (r1['avail'], t0, 45.0, False))
            # 超过 max_age 重新量一次并更新文件
            r3 = disk.reading(max_age=60, now=t0 + 61)
            self.assertEqual(len(calls), 2)
            self.assertEqual(r3['at'], t0 + 61)

        # 量失败：保留上次读数，调用方看得出 age 和 fresh=False；满 10 分钟（>600s）标为 stale=True（读数过期）
        with mock.patch.object(disk, 'measure', return_value=None):
            r_keep = disk.reading(max_age=60, now=t0 + 200)
            self.assertFalse(r_keep['fresh'])
            self.assertEqual(r_keep['at'], t0 + 61)
            self.assertAlmostEqual(r_keep['age'], 139.0)
            self.assertFalse(r_keep['stale'])

            r_stale = disk.reading(max_age=60, now=t0 + 61 + 601)
            self.assertFalse(r_stale['fresh'])
            self.assertEqual(r_stale['at'], t0 + 61)
            self.assertTrue(r_stale['stale'])

        # 从未成功量过且本次量失败：返回 None，绝不编造读数文件
        disk.disk_file().unlink()
        with mock.patch.object(disk, 'measure', return_value=None):
            self.assertIsNone(disk.reading(max_age=60, now=t0 + 900))
            self.assertFalse(disk.disk_file().exists())

    def test_concurrent_processes_reading_measure_only_once(self):
        ctx = multiprocessing.get_context('spawn')
        count_file = str(self.tmp / 'measure-count.txt')
        start_evt = ctx.Event()
        out_q = ctx.Queue()
        p1 = ctx.Process(target=_concurrent_worker, args=(str(paths.data()), count_file, start_evt, out_q))
        p2 = ctx.Process(target=_concurrent_worker, args=(str(paths.data()), count_file, start_evt, out_q))
        p1.start()
        p2.start()
        try:
            time.sleep(0.15)
            start_evt.set()
            res1 = out_q.get(timeout=10)
            res2 = out_q.get(timeout=10)
            p1.join(timeout=5)
            p2.join(timeout=5)
        finally:
            for p in (p1, p2):
                if p.is_alive():
                    p.terminate()
                    p.join(timeout=2)
        lines = open(count_file, encoding='utf-8').read().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIsNotNone(res1)
        self.assertIsNotNone(res2)
        self.assertEqual((res1['avail'], res1['free'], res1['at']), (res2['avail'], res2['free'], res2['at']))

    def test_cli_disk_command_output_low_warning_and_quiet(self):
        from company import disk
        cli = _load_cli()
        t_meas = 1700000123.0
        want_hms = time.strftime('%H:%M:%S', time.localtime(t_meas))

        # >= 8 GB：强制现量（max_age=0）写盘，只打一行，不带低空间提醒
        with mock.patch.object(disk, 'measure', return_value=(int(12.3 * disk.GB), int(8.4 * disk.GB))), \
                mock.patch.object(disk.time, 'time', return_value=t_meas):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(['硬盘'])
        out_ok = buf.getvalue().strip().splitlines()
        self.assertEqual(rc, 0)
        self.assertEqual(len(out_ok), 1)
        self.assertEqual(out_ok[0], '系统口径可用 12.3 GB，真正空着 8.4 GB（%s 量）' % want_hms)
        saved = json.loads(disk.disk_file().read_text(encoding='utf-8'))
        self.assertEqual(saved['at'], t_meas)

        # < 8 GB：第二行加低空间提醒
        with mock.patch.object(disk, 'measure', return_value=(int(7.5 * disk.GB), int(3.1 * disk.GB))), \
                mock.patch.object(disk.time, 'time', return_value=t_meas + 10):
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli.main(['硬盘'])
        out_low = buf2.getvalue().strip().splitlines()
        self.assertEqual(rc2, 0)
        self.assertEqual(len(out_low), 2)
        self.assertTrue(out_low[0].startswith('系统口径可用 7.5 GB，真正空着 3.1 GB（'))
        self.assertIn('8 GB', out_low[1])

        # --quiet：静默更新缓存，不打印任何字符
        with mock.patch.object(disk, 'measure', return_value=(int(9.0 * disk.GB), int(5.0 * disk.GB))), \
                mock.patch.object(disk.time, 'time', return_value=t_meas + 20):
            buf_q = io.StringIO()
            with redirect_stdout(buf_q):
                rc_q = cli.main(['硬盘', '--quiet'])
        self.assertEqual(rc_q, 0)
        self.assertEqual(buf_q.getvalue(), '')
        self.assertEqual(json.loads(disk.disk_file().read_text(encoding='utf-8'))['at'], t_meas + 20)

        # 量失败且旧读数已超 10 分钟：不能拿旧数冒充当前值，明确报过期并返回非 0
        with mock.patch.object(disk, 'measure', return_value=None), \
                mock.patch.object(disk.time, 'time', return_value=t_meas + 20 + 700):
            buf_exp = io.StringIO()
            with redirect_stdout(buf_exp):
                rc_exp = cli.main(['硬盘'])
        self.assertEqual(rc_exp, 1)
        self.assertIn('过期', buf_exp.getvalue())
        self.assertNotIn('9.0 GB', buf_exp.getvalue())

        # USAGE 说明包含 disk 英文别名；disk 别名可用；多余非法参数打 USAGE 返 2；--quiet 失败静默返 1
        self.assertIn('别名：disk', cli.USAGE)
        with mock.patch.object(disk, 'measure', return_value=(int(10.0 * disk.GB), int(6.0 * disk.GB))), \
                mock.patch.object(disk.time, 'time', return_value=t_meas + 800):
            buf_alias = io.StringIO()
            with redirect_stdout(buf_alias):
                self.assertEqual(cli.main(['disk']), 0)
        self.assertIn('10.0 GB', buf_alias.getvalue())

        with mock.patch.object(disk, 'measure', return_value=None):
            buf_qf = io.StringIO()
            with redirect_stdout(buf_qf):
                self.assertEqual(cli.main(['disk', '--quiet']), 1)
        self.assertEqual(buf_qf.getvalue(), '')

        buf_bad = io.StringIO()
        with redirect_stdout(buf_bad):
            self.assertEqual(cli.main(['硬盘', '--bad']), 2)
        self.assertIn('superclaude 硬盘', buf_bad.getvalue())

    def test_taskbar_reads_disk_json_without_osascript_spawns_detached_and_renders_alerts(self):
        from company import disk
        self.fake('agents.json', '[]')
        people = roster.people(roster.load())
        snap = {'at': 0, 'stale': False, 'all': [], 'by_sid': {}}
        now = 1700001000.0
        hm = time.strftime('%H:%M', time.localtime(now - 30))
        hm_old = time.strftime('%H:%M', time.localtime(now - 700))

        def write_disk(avail_gb: float, at_ts: float):
            paths.cache_dir().mkdir(parents=True, exist_ok=True)
            disk.disk_file().write_text(json.dumps({
                'avail': int(avail_gb * disk.GB), 'free': int(avail_gb * 0.5 * disk.GB), 'at': at_ts,
            }), encoding='utf-8')

        # 1. >= 8 GB（8.0 GB 及 9.2 GB）：不显示任何硬盘提醒行；即使 free < 5 GB，只要系统口径 avail >= 8 GB 也不误报
        for gb in (8.0, 9.2):
            write_disk(gb, now - 30)
            rows = render.build_rows(people, snap, {}, disk_alert=disk.current_alert(now=now))
            self.assertEqual([r for r in rows if r['kind'] == 'alert'], [])

        # 2. < 8 GB 且未过期：顶部 alert 行显示「硬盘只剩 X.X GB（HH:MM 量）」，7.96 GB 向下截断显示 7.9 GB 不自相矛盾
        write_disk(6.4, now - 30)
        rows_low = render.build_rows(people, snap, {}, disk_alert=disk.current_alert(now=now))
        alerts_low = [r for r in rows_low if r['kind'] == 'alert']
        self.assertEqual([r['text'] for r in alerts_low], ['硬盘只剩 6.4 GB（%s 量）' % hm])
        for width in (10, 20, 28, 36, 60):
            rendered = render.render_line(alerts_low[0], width, None, False)
            self.assertEqual(render.dw(render.plain(rendered)), width)

        write_disk(7.96, now - 30)
        self.assertEqual(disk.current_alert(now=now), '硬盘只剩 7.9 GB（%s 量）' % hm)

        # 3. 读数超过 10 分钟（无论旧数是 12 GB 还是 6 GB，或时钟回拨）：显示「硬盘读数过期（HH:MM 量）」
        for old_gb, bad_at in ((12.0, now - 700), (6.4, now - 700), (12.0, now + 60)):
            write_disk(old_gb, bad_at)
            want_hm = time.strftime('%H:%M', time.localtime(bad_at))
            rows_exp = render.build_rows(people, snap, {}, disk_alert=disk.current_alert(now=now))
            alerts_exp = [r for r in rows_exp if r['kind'] == 'alert']
            self.assertEqual([r['text'] for r in alerts_exp], ['硬盘读数过期（%s 量）' % want_hm])
            for width in (10, 20, 28, 36, 60):
                rendered = render.render_line(alerts_exp[0], width, None, False)
                self.assertEqual(render.dw(render.plain(rendered)), width)

        # 4. 任务栏刷新：绝不同步调 osascript；读数未超 60s 不起后台；超 60s 起一次 `superclaude 硬盘 --quiet` 且多任务栏 60s 内只起一次
        os.environ.pop('COMPANY_DISK_REFRESH', None)
        st1 = tui.State(me='app', size=(36, 40))
        st2 = tui.State(me='food', size=(36, 40))
        write_disk(12.0, time.time() - 10)
        with mock.patch.object(ext, 'osascript_js', side_effect=AssertionError('不许在任务栏同步跑 osascript')), \
                mock.patch.object(ext, 'start_detached', return_value=4321) as spawn:
            tui.refresh(st1)
            disk_spawns = [c.args[0] for c in spawn.call_args_list if '硬盘' in c.args[0]]
            self.assertEqual(disk_spawns, [])

            # 读数超过 60s：两个任务栏同时刷新，也只起一次后台 `superclaude 硬盘 --quiet`
            write_disk(12.0, time.time() - 65)
            tui.refresh(st1)
            tui.refresh(st2)
            disk_spawns = [c.args[0] for c in spawn.call_args_list if '硬盘' in c.args[0]]
            self.assertEqual(disk_spawns, [[sys.executable, str(paths.repo() / 'bin' / 'superclaude'), '硬盘', '--quiet']])

    def test_disk_refresh_throttled_on_failure_and_isolated_in_all_test_suites(self):
        from company import disk
        # 1. helpers / e2e / gate 三套测试入口都必须把 COMPANY_DISK_REFRESH 设成假命令，绝不起真 `superclaude 硬盘`
        for rel in ('tests/helpers.py', 'tests/e2e/test_panel_pty.py', 'tests/gate/_common.py'):
            src = (paths.repo() / rel).read_text(encoding='utf-8')
            self.assertIn('COMPANY_DISK_REFRESH', src, rel)
            self.assertIn('/usr/bin/true', src, rel)

        # 2. 即使 disk.json 不存在（后台测量失败未生成缓存）、或两个任务栏进锁前取到的时间戳有毫秒级先后抖动：60 秒内全机也最多起 1 次
        os.environ.pop('COMPANY_DISK_REFRESH', None)
        self.assertFalse(disk.disk_file().exists())
        t_base = 1700050000.0
        with mock.patch.object(ext, 'start_detached', return_value=9999) as spawn:
            self.assertTrue(disk.maybe_refresh(now=t_base + 0.002))    # 任务栏 A 先进锁打戳并起进程
            self.assertFalse(disk.maybe_refresh(now=t_base + 0.001))   # 任务栏 B 入口时间戳早 1ms，进锁后仍被限频拦住
            self.assertFalse(disk.maybe_refresh(now=t_base + 30.0))    # 后台量失败（disk.json 仍不存在），30s 后也不重起
            self.assertFalse(disk.maybe_refresh(now=t_base + 59.9))
            self.assertEqual(spawn.call_count, 1)
            self.assertTrue(disk.maybe_refresh(now=t_base + 60.5))     # 满 60 秒后才允许下一次尝试
            self.assertEqual(spawn.call_count, 2)

    def test_max_age_zero_waits_for_lock_reuses_peer_fresh_reading_and_survives_enospc(self):
        import errno
        from company import disk
        cli = _load_cli()

        # 1. 盘满 ENOSPC 导致写 disk.json 抛 OSError：reading(max_age=0) 与 `superclaude 硬盘` 照样返回并显示 0.0 GB 真值
        old_ts = 1700060000.0
        paths.cache_dir().mkdir(parents=True, exist_ok=True)
        disk.disk_file().write_text(json.dumps({'avail': 15 * disk.GB, 'free': 10 * disk.GB, 'at': old_ts}), encoding='utf-8')

        with mock.patch.object(disk, 'measure', return_value=(0, 0)), \
                mock.patch.object(disk, '_atomic_write_disk', side_effect=OSError(errno.ENOSPC, 'No space left on device')):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(['硬盘'])
        lines = buf.getvalue().strip().splitlines()
        self.assertEqual(rc, 0)
        self.assertEqual(len(lines), 2)
        self.assertIn('系统口径可用 0.0 GB，真正空着 0.0 GB', lines[0])
        self.assertIn('8 GB', lines[1])

        # 2. 已有旧缓存时，两个进程并发调 reading(max_age=0)：都必须阻塞等锁拿到新量（绝不退回 15 GB 旧值），且同伴刚量完只测 1 次
        ctx = multiprocessing.get_context('spawn')
        count_file = str(self.tmp / 'zero-count.txt')
        start_evt = ctx.Event()
        out_q = ctx.Queue()
        p1 = ctx.Process(target=_concurrent_zero_worker, args=(str(paths.data()), count_file, start_evt, out_q))
        p2 = ctx.Process(target=_concurrent_zero_worker, args=(str(paths.data()), count_file, start_evt, out_q))
        p1.start()
        p2.start()
        try:
            time.sleep(0.15)
            start_evt.set()
            z1 = out_q.get(timeout=10)
            z2 = out_q.get(timeout=10)
            p1.join(timeout=5)
            p2.join(timeout=5)
        finally:
            for p in (p1, p2):
                if p.is_alive():
                    p.terminate()
                    p.join(timeout=2)
        self.assertEqual((z1['avail'], z2['avail']), (11 * disk.GB, 11 * disk.GB))
        self.assertGreater(z1['at'], old_ts)
        self.assertEqual(z1['at'], z2['at'])
        self.assertEqual(len(open(count_file, encoding='utf-8').read().splitlines()), 1)

    def test_decimal_gb_avail_threshold_pure_render_and_cold_start_failure_stale(self):
        from company import disk
        # 1. GB 统一按十进制 10^9（和 macOS Finder / 系统设置一致），且写进 disk.py 顶部注释；阈值只看 avail
        self.assertEqual(disk.GB, 10 ** 9)
        self.assertEqual(disk.WARN_BYTES, 8 * (10 ** 9))
        self.assertEqual(disk.URGENT_BYTES, 5 * (10 ** 9))
        doc_head = (paths.repo() / 'company' / 'disk.py').read_text(encoding='utf-8')[:400]
        self.assertIn('10^9', doc_head)
        self.assertIn('avail', doc_head)

        # avail=8.5 GB 但 free=1.2 GB（APFS 常见有可清除快照场景）：只看 avail，绝不误报 < 8 GB
        t0 = 1700070000.0
        info = {'avail': int(8.5 * (10 ** 9)), 'free': int(1.2 * (10 ** 9)), 'at': t0, 'age': 0.0, 'stale': False, 'fresh': True}
        self.assertEqual(disk.alert_text(info), '')

        # 2. render.build_rows 是纯函数：不传 disk_alert 时即使磁盘上有 < 8 GB 的 disk.json 也不读文件，由 tui._rows 注入
        paths.cache_dir().mkdir(parents=True, exist_ok=True)
        disk.disk_file().write_text(json.dumps({'avail': int(3.0 * disk.GB), 'free': int(1.0 * disk.GB), 'at': t0}), encoding='utf-8')
        people = roster.people(roster.load())
        snap = {'at': 0, 'stale': False, 'all': [], 'by_sid': {}}
        self.assertEqual([r for r in render.build_rows(people, snap, {}) if r['kind'] == 'alert'], [])

        # 3. 冷启动无 disk.json 时首秒不闪红条；若连续 >10 分钟每次量失败仍无 disk.json，显示「硬盘读数过期（未量出）」
        disk.disk_file().unlink()
        self.assertEqual(disk.current_alert(now=t0), '')
        with mock.patch.object(disk, 'measure', return_value=None):
            self.assertIsNone(disk.reading(max_age=60, now=t0))
            self.assertEqual(disk.current_alert(now=t0 + 120), '')
            self.assertIsNone(disk.reading(max_age=60, now=t0 + 605))
            self.assertEqual(disk.current_alert(now=t0 + 605), '硬盘读数过期（未量出）')
        with mock.patch.object(disk, 'measure', return_value=(10 * disk.GB, 6 * disk.GB)):
            self.assertIsNotNone(disk.reading(max_age=0, now=t0 + 610))
        self.assertEqual(disk.current_alert(now=t0 + 615), '')

    def test_r1_1_disk_lock_oserror_falls_back_to_cached_or_none_and_mail_survives(self):
        import errno
        from company import disk, mail
        cli = _load_cli()
        t0 = 1700080000.0
        paths.cache_dir().mkdir(parents=True, exist_ok=True)
        disk.disk_file().write_text(json.dumps({
            'avail': 12 * disk.GB, 'free': 8 * disk.GB, 'at': t0,
        }), encoding='utf-8')

        # 1. 拿锁（open/flock）抛 OSError 且有旧缓存：返回旧值并标 fresh=False，CLI 退出码 1 给一行原因不抛异常
        with mock.patch.object(disk.fcntl, 'flock', side_effect=OSError(errno.ENOSPC, 'No space left on device')):
            res = disk.reading(max_age=0, now=t0 + 10)
            self.assertIsNotNone(res)
            self.assertEqual(res['avail'], 12 * disk.GB)
            self.assertFalse(res['fresh'])
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(['硬盘'])
            self.assertEqual(rc, 1)
            self.assertEqual(len(buf.getvalue().strip().splitlines()), 1)
            self.assertIn('本次测量失败', buf.getvalue())

        # 2. 目录建不了（如 NotADirectoryError）且无旧缓存：返回 None，CLI 退出码 1 给一行原因
        bad_file = self.tmp / 'not_a_dir'
        bad_file.write_text('x', encoding='utf-8')
        with mock.patch.dict(os.environ, {'COMPANY_DATA': str(bad_file / 'nope')}):
            self.assertIsNone(disk.reading(max_age=0, now=t0 + 20))
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli.main(['硬盘'])
            self.assertEqual(rc2, 1)
            self.assertEqual(buf2.getvalue().strip(), '硬盘读数测量失败（暂无可用读数）')

        # 3. mail._maybe_patrol_console 调用 disk.reading 遇 OSError 也兜住不崩送信节拍
        self.fake('agents.json', '[]')
        self.fake('agy_conv_list', 'Saved conversations: 0\n')
        paths.usage_file().write_text('{}', encoding='utf-8')
        roster.update(lambda d: (
            d.update(engine='Agy'),
            roster.by_id(d, 'zongkong').update(engine='Agy', sid='5b140000-1111-4222-8333-000000000911'),
        ))
        with mock.patch.object(disk, 'reading', side_effect=OSError(errno.ENOSPC, 'disk full')), \
                mock.patch.object(ext, 'start_detached', return_value=4242):
            acts = mail.deliver_tick(now=t0 + 30)
        self.assertIn(('agy-run', 'zongkong'), acts)
        pending = mail.pending_mails('zongkong')
        self.assertEqual(len(pending), 1)
        self.assertIn('暂无可用读数', pending[0][1]['text'])

