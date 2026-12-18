import json
import os
import stat
import subprocess
from pathlib import Path
from unittest import mock

from company import paths, roster
from tests.helpers import Case


class TestRoster(Case):
    def test_seed_loads_in_order(self):
        doc = roster.load()
        titles = [roster.title(p) for p in roster.people(doc)]
        self.assertEqual(titles[:4], ['总裁办公室', 'App 开发部 · leader', 'App 开发部 · iOS', 'App 开发部 · 美术'])
        self.assertEqual(titles[-3:], ['外包 Agent · Grok build', '外包 Agent · DeepSeek', '外包 Agent · agy'])
        self.assertEqual(roster.by_sid(doc, '2b494d3a-ecb8-56a2-b310-fc6cd3f96c66')['id'], 'app')
        self.assertEqual({p['model'] for p in doc['people'] if p['role'] == 'leader'}, {'claude-fable-5-2'})
        self.assertTrue(paths.roster_file().exists())

    def test_add_staff(self):
        got = {}
        roster.update(lambda d: got.update(p=roster.add_staff(d, 'App 开发部', '文案')))
        self.assertEqual([got['p'][k] for k in ('id', 'role', 'model', 'effort')], ['app-2', 'staff', 'sonnet', 'high'])
        titles = [roster.title(p) for p in roster.people(roster.load())]
        self.assertEqual(titles[4], 'App 开发部 · 文案')            # 排在本部门末尾，不是整个花名册末尾
        with self.assertRaises(roster.RosterError):
            roster.update(lambda d: roster.add_staff(d, 'App 开发部', '文案'))
        with self.assertRaises(roster.RosterError):
            roster.update(lambda d: roster.add_staff(d, '没有的部门', '甲'))

    def test_set_session_keeps_old_sid(self):
        new = 'aaaaaaaa-0000-4000-8000-000000000001'
        roster.update(lambda d: roster.set_session(d, 'app-3d', 'App 开发部-美术', new))
        p = roster.by_id(roster.load(), 'app-3d')
        self.assertEqual((p['sid'], p['session'], p['old_sids']), (new, 'App 开发部-美术', ['c7185d3a-37d4-5e96-8476-47ad7ab4e7bd']))

    def test_validate_rejects(self):
        base = roster.load()
        for change in (lambda d: d['people'].append(dict(d['people'][2])),                 # 编号重复
                       lambda d: d['people'][2].update(role='boss'),                       # 角色不认识
                       lambda d: d['people'][2].update(sid='不是会话ID'),
                       lambda d: d['people'][3].update(name='leader'),                     # 同部门重名
                       lambda d: d['people'][2].update(dept='没登记的部门'),
                       lambda d: d['people'][-1].update(engine='Claude')):                 # 外包 Agent 不能是 Claude
            doc = json.loads(json.dumps(base)); change(doc)
            with self.assertRaises(roster.RosterError):
                roster.validate(doc)

    def test_validate_rejects_duplicate_current_sid(self):
        doc = roster.load()
        doc['people'][3]['sid'] = doc['people'][2]['sid']
        with self.assertRaises(roster.RosterError) as e:
            roster.validate(doc)
        self.assertIn('会话 ID 重复', str(e.exception))

    def test_bad_file_raises_and_backup_survives(self):
        roster.load(); roster.update(lambda d: None)
        paths.roster_file().write_text('{坏的', encoding='utf-8')
        with self.assertRaises(roster.RosterError) as e:
            roster.load()
        self.assertTrue(str(e.exception).startswith('花名册'))
        json.loads((paths.data() / 'roster.json.bak').read_text(encoding='utf-8'))        # 备份还是好的

    def test_update_atomically_replaces_and_syncs_roster_and_backup(self):
        roster.load()
        with mock.patch.object(roster.os, 'replace', wraps=os.replace) as replace, \
                mock.patch.object(roster.os, 'fsync', wraps=os.fsync) as fsync:
            roster.update(lambda d: roster.add_staff(d, 'App 开发部', '文案'))
        targets = [Path(c.args[1]).name for c in replace.call_args_list]
        self.assertEqual(targets, ['roster.json.bak', 'roster.json'])
        self.assertGreaterEqual(fsync.call_count, 2)
        json.loads(paths.roster_file().read_text(encoding='utf-8'))
        json.loads((paths.data() / 'roster.json.bak').read_text(encoding='utf-8'))

    def test_macos_fullfsync_syncs_roster_and_backup(self):
        self.assertTrue(hasattr(roster.fcntl, 'F_FULLFSYNC'))
        roster.load()
        with mock.patch.object(roster.fcntl, 'fcntl', wraps=roster.fcntl.fcntl) as sync:
            roster.update(lambda d: roster.add_staff(d, 'App 开发部', '文案'))
        calls = [c for c in sync.call_args_list
                 if len(c.args) >= 2 and c.args[1] == roster.fcntl.F_FULLFSYNC]
        self.assertGreaterEqual(len(calls), 2)

    def test_directory_fsync_failure_after_replace_does_not_misreport_update(self):
        roster.load()
        real_fsync, directory_syncs = os.fsync, []

        def flaky_fsync(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                directory_syncs.append(fd)
                if len(directory_syncs) == 2:
                    raise OSError('目录同步失败')
            return real_fsync(fd)

        with mock.patch.object(roster.os, 'fsync', side_effect=flaky_fsync):
            roster.update(lambda d: roster.add_staff(d, 'App 开发部', '文案'))
        self.assertEqual(len(directory_syncs), 2)
        self.assertIsNotNone(roster.find(roster.load(), 'App 开发部', '文案'))

    def test_eight_writers_at_once_lose_nothing(self):
        roster.load()
        code = "import sys; from company import roster; roster.update(lambda d: roster.add_staff(d, 'App 开发部', '并发' + sys.argv[1]))"
        ps = [subprocess.Popen(['/usr/bin/python3', '-c', code, str(i)], cwd=str(paths.repo()), env=os.environ) for i in range(8)]
        self.assertEqual([p.wait() for p in ps], [0] * 8)
        names = {p['name'] for p in roster.load()['people']}
        self.assertEqual({'并发%d' % i for i in range(8)} - names, set())
        self.assertEqual(len({p['id'] for p in roster.load()['people']}), len(roster.load()['people']))

    # —— 总审查修复 ——

    def test_removed_persons_number_is_not_reused(self):
        # I2：删掉 app-2 但他的岗位文件还在，新人不能拿 app-2（会读到老人的岗位文件和汇报）
        roster.update(lambda d: roster.add_staff(d, 'App 开发部', '老张'))
        f = paths.post_file('app-2'); f.parent.mkdir(parents=True, exist_ok=True); f.write_text('老张的\n', encoding='utf-8')
        roster.update(lambda d: d['people'].remove(roster.by_id(d, 'app-2')))
        got = {}
        roster.update(lambda d: got.update(p=roster.add_staff(d, 'App 开发部', '小李')))
        self.assertEqual(got['p']['id'], 'app-3')
        # 只剩汇报目录也算用过
        paths.reports_dir('app-4').mkdir(parents=True)
        roster.update(lambda d: got.update(p=roster.add_staff(d, 'App 开发部', '小王')))
        self.assertEqual(got['p']['id'], 'app-5')

    def test_missing_roster_with_backup_is_not_reseeded(self):
        # I5：roster.json 不见了而备份还在，不能悄悄用种子重建；load 和 update 都报错，备份不动
        roster.update(lambda d: roster.add_staff(d, 'App 开发部', '文案'))
        bak = paths.data() / 'roster.json.bak'
        roster.update(lambda d: None)                     # 备份里也有「文案」
        before, mtime = bak.read_bytes(), bak.stat().st_mtime
        paths.roster_file().unlink()
        for fn in (roster.load, lambda: roster.update(lambda d: None)):
            with self.assertRaises(roster.RosterError) as e:
                fn()
            self.assertIn(str(bak), str(e.exception)); self.assertTrue(str(e.exception).startswith('花名册'))
        self.assertFalse(paths.roster_file().exists())
        self.assertEqual((bak.read_bytes(), bak.stat().st_mtime), (before, mtime))

    def test_no_roster_and_no_backup_seeds(self):
        self.assertFalse(paths.roster_file().exists())
        self.assertEqual(len(roster.update(lambda d: None)['people']), 10)    # update 第一次也能从种子建
        paths.roster_file().unlink(); (paths.data() / 'roster.json.bak').unlink()
        self.assertEqual(len(roster.load()['people']), 10)

    def test_unreadable_file_is_roster_error(self):
        # 读的时候出 OSError（比如被换成了目录）也报成 RosterError，叫人的命令照样返回 1 而不是抛出来
        paths.roster_file().parent.mkdir(parents=True); paths.roster_file().mkdir()
        with self.assertRaises(roster.RosterError):
            roster.load()

    def test_validate_rejects_non_text_fields(self):
        # M4：手改把编号、名字、部门、角色、engine 写成别的类型，统一抛 RosterError，不抛 TypeError 之类
        base = roster.load()
        for key, bad in (('id', ['app-ios']), ('name', 3), ('dept', 1), ('role', ['staff']), ('engine', 1)):
            doc = json.loads(json.dumps(base)); doc['people'][3][key] = bad
            with self.assertRaises(roster.RosterError, msg=key):
                roster.validate(doc)
        doc = json.loads(json.dumps(base)); doc['people'][3].update(expect_report='/x.md', expect_at=1.5)
        roster.validate(doc)                              # I3 记的两样不算错

    def test_b3_validate_rejects_bad_old_sids_and_expect_at_types(self):
        base = roster.load()
        for bad_old in (5, None, 'abc', {'a': 'b'}, [123], ['ok', None], ['ok', True]):
            with self.subTest(old_sids=bad_old):
                doc = json.loads(json.dumps(base))
                doc['people'][3]['old_sids'] = bad_old
                with self.assertRaises(roster.RosterError):
                    roster.validate(doc)
                doc2 = json.loads(json.dumps(base))
                doc2['archived'] = [{'id': 'arch-1', 'old_sids': bad_old}]
                with self.assertRaises(roster.RosterError):
                    roster.validate(doc2)
        for bad_at in (True, False, None, '100', [100], {'at': 1}, float('nan'), float('inf')):
            with self.subTest(expect_at=bad_at):
                doc = json.loads(json.dumps(base))
                doc['people'][3]['expect_at'] = bad_at
                with self.assertRaises(roster.RosterError):
                    roster.validate(doc)
        good = json.loads(json.dumps(base))
        good['people'][3].update(old_sids=['c7185d3a-37d4-5e96-8476-47ad7ab4e7bd', 'old-2'], expect_at=100)
        roster.validate(good)

    def test_4_4_validate_engine_pin(self):
        base = roster.load()
        for bad_pin in ('claude', 'agy', 'Kimi', '', 123, None, ['Claude']):
            with self.subTest(engine_pin=bad_pin):
                doc = json.loads(json.dumps(base))
                doc['people'][0]['engine_pin'] = bad_pin
                with self.assertRaises(roster.RosterError):
                    roster.validate(doc)
        for ok_pin in ('Claude', 'Agy'):
            doc = json.loads(json.dumps(base))
            doc['people'][0]['engine_pin'] = ok_pin
            roster.validate(doc)

    def test_4_5_uses_agy_counts_non_helper_engine_pin(self):
        doc = roster.load()
        self.assertFalse(roster.uses_agy(doc))
        pinned_agy = json.loads(json.dumps(doc))
        roster.by_id(pinned_agy, 'app-ios')['engine_pin'] = 'Agy'
        self.assertTrue(roster.uses_agy(pinned_agy))
        pinned_claude = json.loads(json.dumps(doc))
        roster.by_id(pinned_claude, 'app-ios')['engine_pin'] = 'Claude'
        self.assertFalse(roster.uses_agy(pinned_claude))


    def test_paths_follow_env(self):
        self.assertEqual(paths.post_file('app'), self.tmp / 'data' / 'posts' / 'app.md')
        self.assertEqual(paths.reports_dir('app'), self.tmp / 'data' / 'reports' / 'app')
        self.assertEqual(paths.usage_file(), self.tmp / 'usage.json')
        self.assertEqual(paths.projects_dir(), self.tmp / 'projects')

    def test_data_default_is_outside_repo(self):
        # 后台会话的当前目录进了 git 仓库，就不许直接改仓库里的文件，汇报会写进 worktree 副本；所以数据目录不能在仓库里
        del os.environ['COMPANY_DATA']   # Case 结束时会恢复
        self.assertEqual(paths.data(), Path.home() / 'agent-company-data')
        self.assertNotIn(paths.repo(), paths.data().parents)


class TestArchive(Case):
    def hire(self, name='文案'):
        got = {}
        roster.update(lambda d: got.update(p=roster.add_staff(d, 'App 开发部', name)))
        return got['p']

    def test_archive_moves_to_archived(self):
        p = self.hire()
        roster.update(lambda d: roster.archive(d, p['id'], now=123.0))
        doc = roster.load()
        self.assertIsNone(roster.by_id(doc, p['id']))
        self.assertEqual([(x['id'], x['archived_at']) for x in doc['archived']], [(p['id'], 123.0)])

    def test_archive_refuses_leader(self):
        for pid in ('app', 'zongkong'):
            with self.assertRaises(roster.RosterError):
                roster.update(lambda d: roster.archive(d, pid))

    def test_validate_rejects_archived_id_clash(self):
        doc = roster.load()
        doc['archived'] = [{'id': 'app'}]
        with self.assertRaises(roster.RosterError):
            roster.validate(doc)
        doc['archived'] = ['x']
        with self.assertRaises(roster.RosterError):
            roster.validate(doc)

    def test_add_staff_restores_archived_same_name(self):
        p = self.hire()
        roster.update(lambda d: roster.archive(d, p['id']))
        got = {}
        roster.update(lambda d: got.update(p=roster.add_staff(d, 'App 开发部', '文案')))
        self.assertEqual(got['p']['id'], p['id'])
        doc = roster.load()
        self.assertEqual(doc['archived'], [])
        self.assertNotIn('archived_at', roster.by_id(doc, p['id']))

    def test_add_staff_skips_archived_ids(self):
        p = self.hire()
        roster.update(lambda d: roster.archive(d, p['id']))
        self.assertFalse(paths.post_file(p['id']).exists())
        got = {}
        roster.update(lambda d: got.update(p=roster.add_staff(d, 'App 开发部', '别人')))
        self.assertNotEqual(got['p']['id'], p['id'])

    def test_add_staff_restores_archived_aligning_to_current_target_engine(self):
        p = self.hire()
        roster.update(lambda d: roster.archive(d, p['id']))
        # 1. 归档时是 Claude，恢复时目标引擎已切到 Agy：自动对齐到 Agy 并保存旧 Claude 模型配置
        got1 = {}
        roster.update(lambda d: (d.update(engine='Agy'), got1.update(p=roster.add_staff(d, 'App 开发部', '文案'))))
        self.assertEqual(got1['p']['engine'], 'Agy')
        self.assertNotIn('model', got1['p'])
        self.assertNotIn('effort', got1['p'])
        self.assertEqual(got1['p'].get('claude_model'), 'sonnet')
        # 2. 再次归档后切回 Claude 恢复：自动还原回 Claude 与其模型配置
        roster.update(lambda d: roster.archive(d, p['id']))
        got2 = {}
        roster.update(lambda d: (d.update(engine='Claude'), got2.update(p=roster.add_staff(d, 'App 开发部', '文案'))))
        self.assertEqual(got2['p']['engine'], 'Claude')
        self.assertEqual(got2['p'].get('model'), 'sonnet')
        self.assertNotIn('claude_model', got2['p'])
