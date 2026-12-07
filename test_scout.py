"""Offline scout regression tests; no Clash process or user files are touched."""
import dataclasses
import importlib.util
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('guard', ROOT / 'ai-egress-guard.py')
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


class FakeGuard(guard.Guard):
    def __init__(self, home, answers):
        super().__init__(home)
        self.members = ['current', 'a', 'b', 'c', 'd', 'e']
        self.answers = answers
        self.calls = []
        self.calls_lock = threading.Lock()
        # Legacy tests model the standby/recovery machinery with every member
        # already carrying a valid Japan record (the region policy itself is
        # covered by RegionGateTests and test_region). Set seed_all=False to
        # exercise the real probe path through `probes` / node_probe mocks.
        self.seed_all = True

    def seed_japan(self, nodes):
        for n in nodes:
            self.observe_region(n, 'AI-SUB-YKK', 'JP')

    def japan_eligible(self, node):
        # seed_all: every member is assumed to carry a valid Japan record.
        if getattr(self, 'seed_all', False):
            return True
        return super().japan_eligible(node)

    def probe_region(self, node):
        if getattr(self, 'seed_all', False):
            return 'JP', True
        return super().probe_region(node)

    def context(self):
        return 'epoch', self.members, 'current'

    def base_network_ok(self):
        return True

    def delay(self, node, provider=None):
        with self.calls_lock:
            self.calls.append(node)
            response = self.answers.get(node, 10)
            if isinstance(response, list):
                return response.pop(0) if response else None
            return response

    def provider_of(self, node):
        return None

    def log(self, *args, **kwargs):
        pass

    def region_census(self, epoch, current, started):
        return None


class FakeRecovery(FakeGuard):
    def __init__(self, home):
        super().__init__(home, {})
        self.live = 'current'
        self.members = ['current'] + [f'n{i}' for i in range(10)]
        self.switches = []
        self.statuses = []
        self.manual_change = False

    def context(self):
        return 'epoch', self.members, self.live

    def probe(self):
        if self.manual_change and self.live != 'current':
            self.live = 'manual'
        return False

    def api(self, path, body=None, timeout=3):
        if body is not None:
            self.live = body['name']
            self.switches.append(self.live)
            return {}
        raise AssertionError('unexpected API call')

    def current(self):
        return self.live

    def record(self, status, node):
        self.statuses.append((status, node))

    def kick_scout(self):
        pass


class RegionGateTests(unittest.TestCase):
    """Automatic selection must never promote a node without a fresh JP record."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(self.tmp.cleanup)
        self.g = FakeGuard(self.tmp.name, {})
        self.g.seed_all = False  # exercise the real region table
        self.g.members = ['current', 'jp1', 'jp2', 'hk1', 'unknown1']
        self.g.probes = {}  # node -> dict returned by node_probe.probe_node

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp.name, ignore_errors=True)

    def fake_probe(self):
        probes = self.g.probes
        return lambda provider, node: probes[node]

    def test_observe_japan_then_eligible_and_expiry(self):
        self.assertFalse(self.g.japan_eligible('jp1'))
        self.g.observe_region('jp1', 'AI-SUB-YKK', 'JP')
        self.assertTrue(self.g.japan_eligible('jp1'))
        # Unknown observations never refresh eligibility, but do not break it.
        self.g.observe_region('jp1', 'AI-SUB-YKK', None)
        self.assertTrue(self.g.japan_eligible('jp1'))
        rec = self.g.regions()['jp1']
        self.assertEqual(rec.unknown_streak, 1)
        self.assertEqual(rec.last_valid_country, 'JP')
        # A record older than REGION_TTL is not eligible.
        aged = dataclasses.replace(rec, last_japan_at=time.time() - guard.REGION_TTL - 1,
                                   last_checked_at=time.time() - guard.REGION_TTL - 1,
                                   next_check_at=time.time() + 1)
        self.g._regions = {'jp1': aged}
        self.assertFalse(self.g.japan_eligible('jp1'))

    def test_non_japan_immediately_disqualifies(self):
        self.g.observe_region('jp1', 'AI-SUB-YKK', 'JP')
        self.assertTrue(self.g.japan_eligible('jp1'))
        self.g.observe_region('jp1', 'AI-SUB-YKK', 'HK')
        self.assertFalse(self.g.japan_eligible('jp1'))

    def test_region_filter_records_and_returns_only_japan(self):
        self.g.provider_of = lambda node: 'AI-SUB-YKK'
        self.g.probes = {'jp1': {'country': 'JP', 'reachable': True},
                         'hk1': {'country': 'HK', 'reachable': True},
                         'unknown1': {'country': None, 'reachable': False}}
        with mock.patch('node_probe.probe_node', self.fake_probe()):
            out = self.g.region_filter(['jp1', 'hk1', 'unknown1'])
        self.assertEqual(out, ['jp1'])
        table = self.g.regions()
        self.assertEqual(table['jp1'].last_valid_country, 'JP')
        self.assertEqual(table['hk1'].last_valid_country, 'HK')
        self.assertIsNone(table['unknown1'].last_valid_country)
        self.assertEqual(table['unknown1'].unknown_streak, 1)

    def test_probe_errors_are_unknown_not_eligible(self):
        self.g.provider_of = lambda node: 'AI-SUB-YKK'
        def boom(provider, node):
            raise RuntimeError('core failed to start')
        with mock.patch('node_probe.probe_node', boom):
            out = self.g.region_filter(['jp1'])
        self.assertEqual(out, [])
        self.assertFalse(self.g.japan_eligible('jp1'))
        self.assertEqual(self.g.regions()['jp1'].unknown_streak, 1)

    def test_recovery_skips_non_japan_new_candidates_without_switching(self):
        self.g = FakeRecovery(self.tmp.name)
        self.g.seed_all = False
        self.g.members = ['current', 'jp1', 'hk1', 'jp2', 'hk2']
        self.g.provider_of = lambda node: 'AI-SUB-YKK'
        self.g.probes = {n: {'country': 'JP', 'reachable': True} for n in ('jp1', 'jp2')}
        self.g.probes.update({n: {'country': 'HK', 'reachable': True} for n in ('hk1', 'hk2')})
        with mock.patch('node_probe.probe_node', self.fake_probe()), \
             mock.patch.object(guard.time, 'sleep', return_value=None):
            self.g.check()
        self.assertNotIn('hk1', self.g.switches)
        self.assertNotIn('hk2', self.g.switches)
        self.assertEqual(set(self.g.switches) - {'current'}, {'jp1', 'jp2'})
        self.assertIn(('unavailable', 'current'), self.g.statuses)

    def test_recovery_reports_no_japan_candidate_when_none_eligible(self):
        self.g = FakeRecovery(self.tmp.name)
        self.g.seed_all = False
        self.g.members = ['current', 'hk1', 'hk2']
        self.g.provider_of = lambda node: 'AI-SUB-YKK'
        self.g.probes = {n: {'country': 'HK', 'reachable': True} for n in ('hk1', 'hk2')}
        with mock.patch('node_probe.probe_node', self.fake_probe()), \
             mock.patch.object(guard.time, 'sleep', return_value=None):
            self.g.check()
        self.assertEqual(self.g.switches, [])  # never left the original node
        self.assertIn(('no_japan_candidate', 'current'), self.g.statuses)

    def test_ranked_drops_standby_whose_region_lapsed(self):
        now = time.time()
        self.g.observe_region('jp1', 'AI-SUB-YKK', 'JP')
        rec = {'node': 'jp1', 'delay_ms': 10, 'started_at': now - 5, 'success_at': now}
        self.assertEqual([d['node'] for d in self.g.ranked([rec], self.g.members, 'current')], ['jp1'])
        rec = self.g.regions()['jp1']
        aged = dataclasses.replace(rec, last_japan_at=time.time() - guard.REGION_TTL - 1,
                                   last_checked_at=time.time() - guard.REGION_TTL - 1)
        self.g._regions = {'jp1': aged}
        self.assertEqual(self.g.ranked([rec], self.g.members, 'current'), [])

    def test_census_bounded_and_rotates(self):
        for n in ('jp1', 'jp2'):
            self.g.observe_region(n, 'AI-SUB-YKK', 'JP')
        table = self.g.regions()
        for n in ('jp1', 'jp2'):
            table[n] = dataclasses.replace(table[n], next_check_at=time.time() - 1)
        self.g._regions = table
        with mock.patch.object(guard, 'CENSUS_LIMIT', 1):
            self.assertEqual(self.g.reserve_region_census(['jp1', 'jp2']), ['jp1'])
            self.assertEqual(self.g.reserve_region_census(['jp1', 'jp2']), ['jp2'])

    def test_region_persistence_survives_reload(self):
        self.g.observe_region('jp1', 'AI-SUB-YKK', 'JP')
        other = FakeGuard(self.tmp.name, {})
        self.assertTrue(other.japan_eligible('jp1'))


class ScoutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(self.tmp.cleanup)
        self.g = FakeGuard(self.tmp.name, {})

    def seed(self, nodes):
        now = time.time()
        guard.atomic(self.g.cache_path, dict(version=guard.CACHE_VERSION, epoch='epoch',
            candidates=[dict(node=n, delay_ms=10, started_at=now, success_at=now) for n in nodes],
            failed_at={}, next_refresh=0))

    def scout(self):
        with mock.patch.object(guard.time, 'sleep', return_value=None):
            self.g.scout(force=True)

    def test_full_standby_set_only_rechecks_standbys(self):
        self.seed(['a', 'b'])
        self.scout()
        self.assertCountEqual(self.g.calls, ['a', 'b'])
        self.assertEqual({x['node'] for x in guard.load(self.g.cache_path)['candidates']}, {'a', 'b'})

    def test_transient_failure_retested_before_removal(self):
        self.seed(['a', 'b'])
        self.g.answers['a'] = [None, 15]
        self.scout()
        self.assertEqual(self.g.calls.count('a'), 2)
        self.assertEqual(self.g.calls.count('b'), 1)
        self.assertEqual(set(self.g.calls), {'a', 'b'})
        self.assertEqual({x['node'] for x in guard.load(self.g.cache_path)['candidates']}, {'a', 'b'})

    def test_definitive_failure_retested_then_replenished(self):
        self.seed(['a', 'b'])
        self.g.answers['a'] = [None, None]
        self.scout()
        self.assertEqual(self.g.calls.count('a'), 2)
        self.assertEqual(self.g.calls.count('b'), 1)
        candidates = {x['node'] for x in guard.load(self.g.cache_path)['candidates']}
        self.assertNotIn('a', candidates)
        self.assertIn('b', candidates)
        self.assertEqual(len(candidates), 2)
        # A full pool scan for one missing standby is forbidden.
        self.assertLess(len(set(self.g.calls)), len(self.g.members) - 1)

    def test_explicit_cross_subscription_preferred(self):
        guard.atomic(self.g.subscriptions_path, {'current': 'A', 'a': 'A', 'b': 'B', 'c': 'B'})
        self.scout()
        candidates = {x['node'] for x in guard.load(self.g.cache_path)['candidates']}
        self.assertEqual(candidates, {'b', 'c'})
        self.assertNotIn('a', self.g.calls)

    def test_unknown_current_uses_group_order(self):
        guard.atomic(self.g.subscriptions_path, {'a': 'A', 'b': 'B'})
        self.scout()
        self.assertEqual({x['node'] for x in guard.load(self.g.cache_path)['candidates']}, {'a', 'b'})

    def test_invalid_mapping_uses_group_order(self):
        self.g.subscriptions_path.write_text('{invalid')
        self.scout()
        self.assertEqual({x['node'] for x in guard.load(self.g.cache_path)['candidates']}, {'a', 'b'})

    def test_mapping_change_invalidates_context_epoch(self):
        with mock.patch.object(guard.Guard, 'group', return_value={'now': 'current', 'all': self.g.members}), \
             mock.patch.object(self.g, 'network_identity', return_value=['network']):
            first = guard.Guard.context(self.g)[0]
            guard.atomic(self.g.subscriptions_path, {'current': 'A', 'b': 'B'})
            second = guard.Guard.context(self.g)[0]
        self.assertNotEqual(first, second)

    def test_failed_marker_rejects_older_success(self):
        now = time.time()
        record = {'node': 'a', 'delay_ms': 10, 'started_at': now - 5, 'success_at': now}
        self.assertEqual(self.g.ranked([record], self.g.members, 'current', {'a': now - 1}), [])

    def test_active_recovery_preempts_background(self):
        self.seed(['a', 'b'])
        with self.g.lock('ai-egress-recovery.lock', blocking=True) as acquired:
            self.assertTrue(acquired)
            self.scout()
        self.assertEqual(self.g.calls, [])

    def test_not_due_does_not_probe(self):
        self.seed(['a', 'b'])
        cache = guard.load(self.g.cache_path)
        cache['next_refresh'] = time.time() + guard.REFRESH / 2
        guard.atomic(self.g.cache_path, cache)
        self.g.scout()
        self.assertEqual(self.g.calls, [])

    def test_empty_cache_stops_after_two_candidates(self):
        self.seed([])
        self.scout()
        candidates = guard.load(self.g.cache_path)['candidates']
        self.assertEqual(len(candidates), 2)
        self.assertLess(len(self.g.calls), len(self.g.members) - 1)

    def test_failed_candidates_limited_and_rotate_next_round(self):
        self.g.members = ['current'] + [f'n{i}' for i in range(10)]
        self.g.answers = {n: None for n in self.g.members}
        clock = [10000.0]
        with mock.patch.object(guard.time, 'time', side_effect=lambda: clock[0]):
            self.scout()
            first = set(self.g.calls)
            self.assertEqual(first, {'n0', 'n1', 'n2', 'n3'})
            self.scout()  # --force must not bypass the round or rolling budget
            self.assertEqual(len(self.g.calls), 4)
            clock[0] += guard.REFRESH
            self.scout()
            self.assertEqual(set(self.g.calls[4:]), {'n4', 'n5', 'n6', 'n7'})

    def test_standby_retest_no_more_than_once_per_interval(self):
        self.seed(['a', 'b'])
        clock = [time.time()]
        with mock.patch.object(guard.time, 'time', side_effect=lambda: clock[0]):
            self.scout()
            self.scout()
            self.assertEqual(len(self.g.calls), 2)
            clock[0] += guard.REFRESH
            self.scout()
            self.assertEqual(self.g.calls.count('a'), 2)
            self.assertEqual(self.g.calls.count('b'), 2)

    def test_preempted_dispatch_does_not_refund_reserved_budget(self):
        self.g.members = ['current'] + [f'n{i}' for i in range(10)]
        def preempt(*args, **kwargs):
            raise guard.ContextChanged('preempted')
            yield
        with mock.patch.object(self.g, 'coarse_candidates', side_effect=preempt):
            self.scout()
        self.assertEqual(len(guard.load(self.g.budget_path)['background_attempts']), 2)
        self.scout()
        self.assertEqual(self.g.calls, [])

    def test_context_change_and_new_guard_cannot_bypass_budget(self):
        self.g.members = ['current'] + [f'n{i}' for i in range(10)]
        self.g.answers = {n: None for n in self.g.members}
        self.scout()
        other = FakeGuard(self.tmp.name, self.g.answers)
        other.members = self.g.members
        other.context = lambda: ('new-epoch', other.members, 'current')
        with mock.patch.object(guard.time, 'sleep', return_value=None):
            other.scout(force=True)
        self.assertEqual(len(self.g.calls), 4)
        self.assertEqual(other.calls, [])

    def test_rolling_budget_survives_round_deadline_and_future_timestamps(self):
        clock = [10000.0]
        self.g.members = ['current'] + [f'n{i}' for i in range(10)]
        with mock.patch.object(guard.time, 'time', side_effect=lambda: clock[0]):
            self.assertEqual(len(self.g.reserve_candidates(self.g.members, 'current', set(), 4, True)), 4)
            clock[0] += guard.REFRESH - 1
            self.assertEqual(self.g.reserve_candidates(self.g.members, 'current', set(), 4, True), [])
            clock[0] -= 1000  # clock correction cannot create allowance
            self.assertEqual(self.g.reserve_candidates(self.g.members, 'current', set(), 4, True), [])
            clock[0] += 1001
            self.assertEqual(len(self.g.reserve_candidates(self.g.members, 'current', set(), 4, True)), 4)

    def test_failed_or_interrupted_scout_round_is_still_throttled(self):
        self.g.base_network_ok = lambda: False
        self.scout()
        self.g.base_network_ok = lambda: True
        self.scout()
        self.assertEqual(self.g.calls, [])
        self.assertEqual(guard.load(self.g.cache_path)['status'], 'network_unknown')

    def test_corrupt_budget_fails_closed(self):
        self.g.budget_path.write_text('{bad json')
        self.scout()
        self.assertEqual(self.g.calls, [])

    def test_simultaneous_forced_scouts_share_limit(self):
        self.g.members = ['current'] + [f'n{i}' for i in range(10)]
        self.g.answers = {n: None for n in self.g.members}
        others = [FakeGuard(self.tmp.name, self.g.answers) for _ in range(4)]
        for other in others:
            other.members = self.g.members
        with mock.patch.object(guard.time, 'sleep', return_value=None):
            threads = [threading.Thread(target=x.scout, kwargs={'force': True}) for x in others]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(sum(len(x.calls) for x in others), 4)

    def test_recovery_tries_standbys_before_four_new_candidates(self):
        self.g = FakeRecovery(self.tmp.name)
        self.seed(['n0', 'n1'])
        with mock.patch.object(guard.time, 'sleep', return_value=None):
            self.g.check()
        self.assertEqual(self.g.switches[:2], ['n0', 'n1'])
        self.assertEqual(set(self.g.calls), {'n2', 'n3', 'n4', 'n5'})
        self.assertEqual(len(self.g.calls), 4)
        self.assertEqual(self.g.switches[-1], 'current')  # original selection restored
        self.assertIn(('unavailable', 'current'), self.g.statuses)

    def test_manual_selection_change_stops_recovery_without_restoring(self):
        self.g = FakeRecovery(self.tmp.name)
        self.seed(['n0', 'n1'])
        self.g.manual_change = True
        with mock.patch.object(guard.time, 'sleep', return_value=None):
            self.g.check()
        self.assertEqual(self.g.live, 'manual')
        self.assertEqual(self.g.switches, ['n0'])
        self.assertIn(('selection_changed', 'manual'), self.g.statuses)

    def test_failed_standby_retries_do_not_spend_new_candidate_budget(self):
        self.seed(['a', 'b'])
        self.g.answers = {'a': [None, None], 'b': [None, None],
                          'c': None, 'd': None, 'e': None}
        self.scout()
        self.assertEqual(self.g.calls.count('a'), 2)
        self.assertEqual(self.g.calls.count('b'), 2)
        self.assertEqual(set(self.g.calls) - {'a', 'b'}, {'c', 'd', 'e'})
        self.assertEqual(len(guard.load(self.g.budget_path)['background_attempts']), 3)


if __name__ == '__main__':
    unittest.main()
