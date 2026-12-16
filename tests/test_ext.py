import os
import time
from unittest import mock

from company import ext, paths
from tests.helpers import Case


class TestExt(Case):
    def test_agents_ok_and_all_flag(self):
        self.fake('agents.json', '[{"kind": "interactive", "sessionId": "s1", "name": "甲", "pid": 1}]')
        self.assertEqual(ext.agents()[0]['name'], '甲')
        ext.agents(everything=True)
        self.assertEqual(self.calls()[-1], ['agents', '--json', '--all'])

    def test_agents_failures_raise(self):
        self.fake('agents.json', '[]'); self.fake('agents_rc', '1')
        with self.assertRaises(ext.ExtError): ext.agents()
        self.unfake('agents_rc'); self.fake('agents.json', '不是 JSON')
        with self.assertRaises(ext.ExtError): ext.agents()
        self.fake('agents.json', '{"不是": "列表"}')
        with self.assertRaises(ext.ExtError): ext.agents()

    def test_agents_timeout_raises(self):
        self.fake('agents.json', '[]'); self.fake('agents_sleep', '3')
        t = time.time()
        with self.assertRaises(ext.ExtError): ext.agents(timeout=0.5)
        self.assertLess(time.time() - t, 2.5)

    def test_bg_new_exact_argv_and_no_shell(self):
        nasty = '第一行\n"引号" $(rm -rf ~) `x` ; && 结束'
        self.assertEqual(ext.bg_new('App 开发部-文案', nasty, model='sonnet', effort='high'), 'ab12cd34')
        self.assertEqual(self.calls()[-1], ['--bg', '--name', 'App 开发部-文案', '--model', 'sonnet', '--effort', 'high', nasty])
        self.assertEqual(self.call_cwds()[-1], os.path.expanduser('~'))
        ext.bg_new('甲', '任务')
        self.assertEqual(self.calls()[-1], ['--bg', '--name', '甲', '任务'])

    def test_bg_new_remote_puts_flag_before_prompt(self):
        # 启动就连手机远程（不用再敲 /rc）：名字用 = 连在参数上，免得后面的任务被当成名字
        ext.bg_new('总裁办公室-1126-1522', '任务', 'm', None, remote=True)
        self.assertEqual(self.calls()[-1], ['--bg', '--name', '总裁办公室-1126-1522', '--model', 'm',
                                            '--remote-control=总裁办公室-1126-1522', '任务'])
        ext.bg_new('甲', remote=True)
        self.assertEqual(self.calls()[-1], ['--bg', '--name', '甲', '--remote-control=甲'])

    def test_bg_new_unparsable_output_raises_with_output(self):
        self.fake('bg_out', 'Error: 新版本换了说法')
        with self.assertRaises(ext.ExtError) as e: ext.bg_new('甲', '任务')
        self.assertIn('新版本换了说法', str(e.exception))

    def test_bg_wake(self):
        sid = 'c7185d3a-37d4-5e96-8476-47ad7ab4e7bd'
        self.assertEqual(ext.bg_wake(sid, '任务'), 'c7185d3a')
        self.assertEqual(self.calls()[-1], ['--resume', sid, '--bg', '任务'])
        self.fake('bg_out', 'backgrounded · ffff0000')
        with self.assertRaises(ext.ExtError) as e: ext.bg_wake(sid, '任务')
        self.assertIn('另起了一份', str(e.exception))

    def test_bg_wake_copy_started_carries_job(self):
        self.fake('bg_out', 'backgrounded · ffff0000')
        with self.assertRaises(ext.CopyStarted) as e: ext.bg_wake('c7185d3a-37d4-5e96-8476-47ad7ab4e7bd', '任务')
        self.assertEqual(e.exception.job, 'ffff0000'); self.assertIn('另起了一份', str(e.exception))

    def test_prompt_starting_with_dash_is_not_an_option(self):
        ext.bg_new('甲', '-p 删库')
        self.assertTrue(self.calls()[-1][-1].startswith('任务：\n-'))
        ext.bg_wake('c7185d3a-37d4-5e96-8476-47ad7ab4e7bd', '  --model x')
        self.assertEqual(self.calls()[-1][-1], '任务：\n  --model x')
        ext.bg_new('甲', '正常 -p')
        self.assertEqual(self.calls()[-1][-1], '正常 -p')

    def test_bg_without_prompt(self):
        # 对话位在后台起会话不发任何话：命令行末尾不带任务（新开停在空闲、不跑一轮；叫醒不带别的参数，免得另起一份）
        self.assertEqual(ext.bg_new('甲'), 'ab12cd34')
        self.assertEqual(self.calls()[-1], ['--bg', '--name', '甲'])
        ext.bg_new('甲', None, 'sonnet', 'high')
        self.assertEqual(self.calls()[-1], ['--bg', '--name', '甲', '--model', 'sonnet', '--effort', 'high'])
        self.assertEqual(ext.bg_wake('s1'), 's1')
        self.assertEqual(self.calls()[-1], ['--resume', 's1', '--bg'])

    def test_tabs_and_argv(self):
        self.fake('tabs.txt', 'zongkong\napp\n'); self.fake('active_tab', 'app')
        self.assertEqual(ext.tabs(), [('zongkong', False, 0), ('app', True, 1)])
        self.assertEqual(ext.argv_attach('ab12cd34')[0], os.environ['COMPANY_CLAUDE'])

    def test_detached_process_is_fire_and_forget(self):
        child = mock.Mock()
        with mock.patch.object(ext.subprocess, 'Popen', return_value=child) as popen:
            self.assertTrue(ext.start_detached(['/不存在/命令', '参数']))
        child.wait.assert_not_called()
        child.communicate.assert_not_called()
        self.assertEqual(popen.call_args.args[0], ['/不存在/命令', '参数'])
        kw = popen.call_args.kwargs
        self.assertEqual((kw['stdin'], kw['stdout'], kw['stderr']),
                         (ext.subprocess.DEVNULL, ext.subprocess.DEVNULL, ext.subprocess.DEVNULL))
        self.assertTrue(kw['start_new_session'])
        self.assertTrue(kw['close_fds'])

    def test_gate_environment_cannot_call_real_agy(self):
        src = (paths.repo() / 'tests' / 'gate' / '_common.py').read_text(encoding='utf-8')
        self.assertIn("os.environ['COMPANY_AGY_USAGE_REFRESH']", src)
        self.assertIn("tests' / 'fakes' / 'agy_refresh", src)
        self.assertIn("os.environ['FAKE_DIR']", src)
        self.assertIn("os.environ['COMPANY_GROK_REFRESH'] = '/usr/bin/true'", src)   # 关卡里也不许开真的 Grok 界面
        self.assertIn("os.environ['COMPANY_DISK_REFRESH'] = '/usr/bin/true'", src)   # 关卡里也不许起真的后台硬盘测量

    def test_only_ext_touches_subprocess(self):
        for f in (paths.repo() / 'company').glob('*.py'):
            if f.name != 'ext.py':
                src = f.read_text(encoding='utf-8')
                for bad in ('import subprocess', 'os.system', 'os.popen'):
                    self.assertNotIn(bad, src, f.name)

    def test_zellij_fake_records_and_tolerates_unknown_action(self):
        ext.zj('new-tab', '--name', 'app'); ext.zj('go-to-tab-name', 'app'); ext.zj('move-focus', 'left')
        self.assertEqual(ext.tabs(), [('app', True, 0)])
        ext.zj('close-tab')
        self.assertEqual(ext.tabs(), [])
        # 按 tab_id 关：编号不随别的页被关而变（真 zellij 也是这样）
        for n in ('a', 'b', 'c'):
            ext.zj('new-tab', '--name', n)
        ext.zj('close-tab', '--tab-id', '1'); ext.zj('close-tab', '--tab-id', '2')
        self.assertEqual(ext.tabs(), [('c', False, 3)])
        self.assertEqual(ext.zellij_argv('delete-session', 'x')[1:], ['delete-session', 'x'])

    def test_stderr_noise_does_not_break_json_parsing(self):
        self.fake('stderr_noise', '(node) DeprecationWarning: 某个弃用警告\n')
        self.fake('agents.json', '[{"sessionId": "s1", "name": "甲"}]')
        self.fake('tabs.txt', 'app\n'); self.fake('active_tab', 'app')
        self.assertEqual(ext.agents()[0]['name'], '甲')
        self.assertEqual(ext.tabs(), [('app', True, 0)])

    def test_git_status_takes_no_optional_locks(self):
        # 外包收尾时 git status 别去抢 index.lock：仓库里可能还有人在提交
        (self.tmp / 'r' / '.git').mkdir(parents=True)
        with mock.patch.object(ext, '_run', return_value=(0, '', '')) as run:
            ext.git_status(str(self.tmp / 'r'))
        self.assertEqual(run.call_args.args[0], ['git', '--no-optional-locks', *ext._GIT_SAFE, '-C', str(self.tmp / 'r'), 'status', '--short'])

    def test_attached_matches_job_name_and_sid(self):
        job, name, sid = 'ab12cd34', '名字', 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
        for value in (job, name, sid):
            with self.subTest(value=value):
                self.fake('ps.txt', '/x/claude attach %s\n' % value)
                self.assertIs(ext.attached(job, name, sid), True)
        self.fake('ps.txt', '/x/claude attach 别人\n/x/claude attachment %s\n' % job)
        self.assertIs(ext.attached(job, name, sid), False)

    def test_attached_name_with_space(self):
        self.fake('ps.txt', '/x/claude attach 示例App-iOS 开发\n')
        self.assertIs(ext.attached('ab12cd34', '示例App-iOS 开发', 'sid'), True)

    def test_attached_ps_failure_returns_none(self):
        self.fake('ps.txt', '/x/claude attach ab12cd34\n')
        self.fake('ps_rc', '1')
        self.assertIsNone(ext.attached('ab12cd34', '名字', 'sid'))


class TestImagePreview(Case):
    def test_real_sips_makes_a_smaller_jpeg_and_bad_input_gives_none(self):
        import shutil, struct, zlib
        if not shutil.which('sips'):
            self.skipTest('这台机器没有 sips')
        side = 2000   # 噪点图压不动：原图约 12MB 量级的十分之一也远大于预览
        raw = b''.join(b'\x00' + os.urandom(side * 3) for _ in range(side))
        chunk = lambda kind, data: struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))
        png = self.tmp / '噪点 图.png'
        png.write_bytes(b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', side, side, 8, 2, 0, 0, 0)) + chunk(b'IDAT', zlib.compress(raw, 1)) + chunk(b'IEND', b''))
        before = sorted(p.name for p in self.tmp.iterdir())
        made = ext.image_preview(str(png))
        self.assertEqual(made[:3], b'\xff\xd8\xff')                      # 是 JPEG
        self.assertLess(len(made), png.stat().st_size)
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), before)   # 不在原图旁边留东西
        broken = self.tmp / '坏的.png'
        broken.write_bytes(b'not an image')
        self.assertIsNone(ext.image_preview(str(broken)))
        self.assertIsNone(ext.image_preview(str(self.tmp / '没有.png')))
