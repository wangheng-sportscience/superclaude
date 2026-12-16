import fcntl
import json
import threading
import time
from unittest import mock

from company import org, paths
from tests.helpers import Case


class TestOrg(Case):
    def config(self, uuid='org-a', name='甲组织', kind='claude_max'):
        paths.claude_config().write_text(json.dumps({'oauthAccount': {
            'organizationUuid': uuid,
            'organizationName': name,
            'organizationType': kind,
        }}), encoding='utf-8')

    @staticmethod
    def limits(mtime=90, five=(10, 1000), week=(20, 2000)):
        return {'five': five, 'week': week, 'age': 10, 'mtime': mtime}

    def state(self):
        return json.loads(paths.org_state_file().read_text(encoding='utf-8'))

    def test_paths_are_isolated_and_org_state_lives_in_cache(self):
        self.assertEqual(paths.claude_config(), self.tmp / 'claude.json')
        self.assertEqual(paths.org_state_file(), paths.cache_dir() / 'claude-orgs.json')

    def test_current_reads_only_oauth_organization(self):
        self.config()
        self.assertEqual(org.current(), {'uuid': 'org-a', 'name': '甲组织', 'type': 'claude_max'})

    def test_current_bad_file_fields_or_uuid_is_none(self):
        self.assertIsNone(org.current())
        for content in ('{坏的', '{}', '[]',
                        '{"oauthAccount": {"organizationUuid": "org-a"}}',
                        '{"oauthAccount": {"organizationUuid": "", "organizationName": "甲", "organizationType": "x"}}',
                        '{"oauthAccount": {"organizationUuid": 3, "organizationName": "甲", "organizationType": "x"}}'):
            with self.subTest(content=content):
                paths.claude_config().write_text(content, encoding='utf-8')
                self.assertIsNone(org.current())

    def test_first_observation_only_sets_baseline(self):
        self.config()
        state = org.observe(100, self.limits())
        self.assertEqual(state['uuid'], 'org-a')
        self.assertIsNone(state['switched_at'])
        self.assertEqual(state['orgs']['org-a'], {
            'name': '甲组织', 'type': 'claude_max',
            'five': [10, 1000], 'week': [20, 2000], 'seen_at': 100,
        })
        self.assertEqual(org.observe(110, self.limits())['switched_at'], None)

    def test_only_a_real_uuid_change_is_a_switch_and_it_is_remembered(self):
        self.config()
        org.observe(100, self.limits())
        self.config(name='甲组织改名')
        state = org.observe(110, self.limits(mtime=105))
        self.assertIsNone(state['switched_at'])
        self.config(uuid='org-b', name='乙组织', kind='claude_pro')
        state = org.observe(200, self.limits(mtime=150))
        self.assertEqual(state['uuid'], 'org-b')
        self.assertEqual(state['switched_at'], 200)
        self.assertEqual(org.observe(210, self.limits(mtime=150))['switched_at'], 200)

    def test_bad_read_does_not_change_state_or_count_as_switch(self):
        self.config()
        org.observe(100, self.limits())
        before = paths.org_state_file().read_bytes()
        paths.claude_config().write_text('{坏的', encoding='utf-8')
        self.assertEqual(org.observe(200, self.limits(mtime=200, five=(99, 3000))), json.loads(before))
        self.assertEqual(paths.org_state_file().read_bytes(), before)

    def test_stale_limits_are_not_recorded_under_the_new_org(self):
        self.config()
        org.observe(100, self.limits(five=(100, 500), week=(90, 900)))
        self.config(uuid='org-b', name='乙组织')
        state = org.observe(200, self.limits(mtime=150, five=(1, 1), week=(2, 2)))
        self.assertEqual(state['orgs']['org-a']['five'], [100, 500])
        self.assertNotEqual(state['orgs']['org-b'].get('five'), [1, 1])
        state = org.observe(230, self.limits(mtime=220, five=(1, 1), week=(2, 2)))
        self.assertEqual(state['orgs']['org-b']['five'], [1, 1])
        self.assertEqual(state['orgs']['org-b']['week'], [2, 2])
        self.assertEqual(state['orgs']['org-b']['seen_at'], 230)
        self.assertEqual(state['orgs']['org-a']['five'], [100, 500])

    def test_corrupt_saved_state_only_sets_a_new_baseline(self):
        paths.cache_dir().mkdir(parents=True)
        paths.org_state_file().write_text('{坏的', encoding='utf-8')
        self.config()
        self.assertIsNone(org.observe(100, self.limits())['switched_at'])

    def test_write_failure_does_not_escape(self):
        self.config()
        with mock.patch.object(org.os, 'replace', side_effect=OSError('磁盘满了')):
            state = org.observe(100, self.limits())
        self.assertEqual(state['uuid'], 'org-a')
        self.assertIsNone(state['switched_at'])

    def test_concurrent_observes_queue_on_a_lock_and_keep_the_high_water_mark(self):
        # 十来个任务栏同时读改写：高值先写、低值后写，后写的那个得先读到高值，不能拿旧的空缓存把高值盖掉
        self.config()
        real = org.current

        def slow():   # 读完缓存后慢一拍再写：没有锁时两边都读到空缓存
            time.sleep(0.3)
            return real()
        with mock.patch.object(org, 'current', slow):
            high = threading.Thread(target=org.observe, args=(100, self.limits(mtime=95, five=(80, 5000), week=(90, 9000))))
            low = threading.Thread(target=org.observe, args=(100, self.limits(mtime=95, five=(10, 5000), week=(20, 9000))))
            high.start()
            time.sleep(0.05)
            low.start()
            high.join(5); low.join(5)
        entry = self.state()['orgs']['org-a']
        self.assertEqual((entry['five'], entry['week']), ([80, 5000], [90, 9000]))

    def test_lock_held_by_a_stuck_process_gives_up_without_writing(self):
        # 拿锁的进程卡住了：任务栏刷新线程不能一直挂着，到点只读缓存、不写盘
        self.config()
        org.observe(100, self.limits())
        before = paths.org_state_file().read_bytes()
        holder = open(str(paths.cache_dir() / 'claude-orgs.lock'), 'w')
        self.addCleanup(holder.close)
        fcntl.flock(holder, fcntl.LOCK_EX)
        got = []
        t = threading.Thread(target=lambda: got.append(org.observe(200, self.limits(mtime=200, five=(99, 3000)))), daemon=True)
        with mock.patch.object(org, 'LOCK_WAIT', 0.2):
            t.start()
            t.join(2)
        self.assertFalse(t.is_alive())
        self.assertEqual(got, [org.cached()])
        self.assertEqual(paths.org_state_file().read_bytes(), before)

    def test_lock_failure_does_not_escape(self):
        self.config()
        with mock.patch.object(org.fcntl, 'flock', side_effect=OSError('锁不上')):
            self.assertEqual(org.observe(100, self.limits()), org._blank())

    def test_old_format_cache_round_trips(self):
        # 旧格式：没有 seen_at，five / week 是两元素列表。读得了，写回去还是两元素列表，别的组织原样留着
        other = {'name': '乙组织', 'type': 'team', 'five': [5, 700], 'week': [6, 800]}
        old = {'uuid': 'org-a', 'name': '甲组织', 'type': 'claude_max', 'switched_at': None,
               'orgs': {'org-a': {'name': '甲组织', 'type': 'claude_max', 'five': [64, 5000], 'week': [74, 9000]}, 'org-b': other}}
        paths.cache_dir().mkdir(parents=True)
        paths.org_state_file().write_text(json.dumps(old, ensure_ascii=False), encoding='utf-8')
        self.config()
        org.observe(100, self.limits(mtime=95, five=(70, 5000), week=(51, 9000)))
        state = self.state()
        self.assertEqual(set(state), set(old))
        self.assertEqual(state['orgs']['org-b'], other)
        self.assertEqual(state['orgs']['org-a'], {'name': '甲组织', 'type': 'claude_max', 'five': [70, 5000], 'week': [74, 9000], 'seen_at': 100})

    def test_effective_limits_needs_now(self):
        with self.assertRaises(TypeError):   # now 漏传时永不过期：不给默认值
            org.effective_limits(self.limits(), org._blank())

    def test_labels_personal_orgs_and_clip_display_width(self):
        for kind, want in (('claude_max', '个人 Max'), ('claude_pro', '个人 Pro'), ('team', '个人')):
            with self.subTest(kind=kind):
                self.assertEqual(org.label({'name': "someone@example.com's Organization", 'type': kind}, 30), want)
        self.assertEqual(org.label({'name': '甲乙丙丁', 'type': 'team'}, 5), '甲乙')
        self.assertEqual(org.label({'name': 'abcdef', 'type': 'team'}, 0), '')

    def test_partial_or_lower_pool_reading_within_same_window_does_not_jump_down(self):
        self.config()
        # Opus/Fable 写入完整高水位：5h 64%（5000 重置）、Week 74%（9000 重置）
        state = org.observe(100, self.limits(mtime=95, five=(64, 5000), week=(74, 9000)))
        self.assertEqual(state['orgs']['org-a']['five'], [64, 5000])
        self.assertEqual(state['orgs']['org-a']['week'], [74, 9000])
        # Sonnet 会话随后刷状态栏：缺 five_hour，且 seven_day 报 Sonnet 子池 51% → 不得抹空 5h、不得把 74% 拉低到 51%
        state = org.observe(120, self.limits(mtime=118, five=(None, None), week=(51, 9000)))
        self.assertEqual(state['orgs']['org-a']['five'], [64, 5000])
        self.assertEqual(state['orgs']['org-a']['week'], [74, 9000])
        # 同一窗口内用量上升时正常更新
        state = org.observe(140, self.limits(mtime=138, five=(82, 5000), week=(76, 9000)))
        self.assertEqual(state['orgs']['org-a']['five'], [82, 5000])
        self.assertEqual(state['orgs']['org-a']['week'], [76, 9000])
        # 过了 5h 重置时刻（now=5001 > 5000），新窗口的低百分比正常回落
        state = org.observe(5001, self.limits(mtime=5001, five=(8, 23000), week=(76, 9000)))
        self.assertEqual(state['orgs']['org-a']['five'], [8, 23000])
        self.assertEqual(state['orgs']['org-a']['week'], [76, 9000])

    def test_merge_pool_takes_a_clearly_later_reset_as_a_new_window(self):
        # 官方提前重置额度：新读数 3%、下周重置，不能被今晚才重置的旧高水位 74% 压住
        self.assertEqual(org.merge_pool([74, 5000], [3, 600000], 1000), [3, 600000])
        self.assertEqual(org.merge_pool([84, 9000], [71, 9000], 1000), [84, 9000])
        self.assertEqual(org.merge_pool([84, 9000], [71, 9030], 1000), [84, 9000])   # 只差 30 秒：同一个窗口
        self.assertEqual(org.merge_pool([84, 9000], [None, None], 1000), [84, 9000])

    def test_effective_limits_stabilizes_current_org_without_bleeding_across_switch(self):
        self.config()
        state = org.observe(100, self.limits(mtime=95, five=(64, 5000), week=(74, 9000)))
        jitter = self.limits(mtime=118, five=(None, None), week=(51, 9000))
        eff = org.effective_limits(jitter, state, 120)
        self.assertEqual((eff['five'], eff['week']), ((64, 5000), (74, 9000)))
        # 刚切到乙组织且状态栏文件尚未刷新（pending）：不把甲组织的旧数塞进乙组织缓存，原样透传
        self.config(uuid='org-b', name='乙组织')
        switched = org.observe(200, jitter)
        raw_new = self.limits(mtime=210, five=(12, 6000), week=(15, 9500))
        self.assertEqual(org.effective_limits(raw_new, switched, 215)['five'], (12, 6000))


class TestLabelTier(Case):
    def test_label_shows_max_multiplier_from_recorded_tier(self):
        from company import org
        self.assertEqual(org.label({'name': '某公司', 'type': 'claude_team', 'tier': 'default_claude_max_5x'}, 99), '团队 Max×5')
        self.assertEqual(org.label({'name': 'a@b.c', 'type': 'claude_max', 'tier': 'default_claude_max_20x'}, 99), '个人 Max×20')
        self.assertEqual(org.label({'name': 'a@b.c', 'type': 'claude_max'}, 99), '个人 Max')
        self.assertEqual(org.label({'name': '某公司', 'type': 'claude_team'}, 99), '团队')
        self.assertEqual(org.label({'name': '某公司', 'type': 'claude_enterprise'}, 99), '某公司')

    def test_current_and_cache_record_tier(self):
        from company import org, paths
        paths.claude_config().write_text(json.dumps({'oauthAccount': {
            'organizationUuid': 'org-t', 'organizationName': '某公司', 'organizationType': 'claude_team',
            'userRateLimitTier': 'default_claude_max_5x'}}), encoding='utf-8')
        self.assertEqual(org.current()['tier'], 'default_claude_max_5x')
