"""Offline scout regression tests; no Clash process or user files are touched."""
import dataclasses
import importlib.util
import json
import os
import subprocess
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


class TrafficTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(self.tmp.cleanup)
        self.g = guard.Guard(self.tmp.name)
        self.path = self.g.root / 'ai-egress-traffic-live.jsonl'

    def events(self):
        return [json.loads(line) for line in self.path.read_text().splitlines()]

    def test_probe_success_http_and_byte_accounting(self):
        for code in ('200', '401', '403'):
            self.g.run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, code+'\n125\n5\n90\n12', ''))
            self.assertEqual(self.g.probe(), code != '403')
        for event in self.events():
            self.assertEqual(event['kind'], 'production_http')
            self.assertEqual(event['quality'], 'partial')
            self.assertEqual(event['bytes'], dict(request_headers=None, upload_body=5,
                                                   response_headers=None, download_body=12))
            self.assertIsInstance(event['timestamp'], (int, float))
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertIn('%{size_request}', self.g.run.call_args.args[0][-2])

    def test_probe_failures_and_invalid_metrics_do_not_invent_zeros(self):
        cases = [(28, '000\n120\n0\n30\n0', 'unknown', (None, None, None, None)),
                 (28, '000\n120\n0\n30\n3', 'partial', (None, None, None, 3)),
                 (1, '', 'unknown', (None, None, None, None)),
                 (0, '200\nbad\n0\n40\n3', 'partial', (None, 0, None, 3)),
                 (0, '401', 'unknown', (None, None, None, None))]
        for rc, output, quality, counts in cases:
            self.g.run = mock.Mock(return_value=subprocess.CompletedProcess([], rc, output, ''))
            self.assertEqual(self.g.probe(), rc == 0)
            event = self.events()[-1]
            self.assertEqual(event['quality'], quality)
            self.assertEqual(tuple(event['bytes'].values()), counts)

    def test_healthcheck_attempt_even_on_control_failure(self):
        self.g.api = mock.Mock(side_effect=guard.ControlError('offline'))
        self.assertIsNone(self.g.delay('private-node', 'private-provider'))
        self.assertIsNone(self.g.delay('private-node'))
        events = self.events()
        self.assertEqual(len(events), 2)
        for event in events:
            self.assertEqual(event['kind'], 'provider_healthcheck')
            self.assertEqual(event['quality'], 'unknown')
            self.assertIsNone(event['bytes'])
        self.assertNotIn('private', self.path.read_text())

    def test_write_failure_does_not_change_probe_or_delay(self):
        self.g.run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, '200\n10\n0\n10\n1', ''))
        self.g.api = mock.Mock(return_value={'delay': 23})
        with mock.patch.object(guard.os, 'open', side_effect=OSError('disk')):
            self.assertTrue(self.g.probe())
            self.assertEqual(self.g.delay('n', 'p'), 23)

    def test_concurrent_process_appends_are_complete(self):
        pids = []
        for _ in range(4):
            pid = os.fork()
            if pid == 0:
                for _ in range(40):
                    self.g.traffic('provider_healthcheck', 'unknown', None)
                os._exit(0)
            pids.append(pid)
        for pid in pids:
            _, status = os.waitpid(pid, 0)
            self.assertEqual(status, 0)
        events = self.events()
        # Lock contention intentionally drops events instead of stalling probes.
        self.assertGreater(len(events), 0)
        self.assertLessEqual(len(events), 160)
        self.assertTrue(all(e['kind'] == 'provider_healthcheck' for e in events))

    def test_unsafe_traffic_file_is_never_modified(self):
        target = self.g.root / 'target'
        target.write_text('protected')
        target.chmod(0o644)
        self.path.symlink_to(target)
        self.g.traffic('provider_healthcheck', 'unknown', None)
        self.assertEqual(target.read_text(), 'protected')
        self.assertEqual(target.stat().st_mode & 0o777, 0o644)
        self.path.unlink()
        self.path.write_text('existing')
        self.path.chmod(0o644)
        self.g.traffic('provider_healthcheck', 'unknown', None)
        self.assertEqual(self.path.read_text(), 'existing')
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o644)
        self.path.unlink()
        os.mkfifo(self.path, 0o600)
        self.g.traffic('provider_healthcheck', 'unknown', None)
        self.assertTrue(self.path.is_fifo())

    def test_foreign_owner_is_not_written_or_chmodded(self):
        self.path.write_text('existing')
        self.path.chmod(0o600)
        from types import SimpleNamespace
        fake = SimpleNamespace(st_mode=self.path.stat().st_mode, st_uid=os.getuid() + 1)
        with mock.patch.object(guard.os, 'fstat', return_value=fake):
            self.g.traffic('provider_healthcheck', 'unknown', None)
        self.assertEqual(self.path.read_text(), 'existing')
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_contended_log_lock_does_not_block_probe(self):
        self.g.run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, '200\n10\n0\n10\n1', ''))
        self.path.touch(mode=0o600)
        with self.path.open('a') as held:
            guard.fcntl.flock(held, guard.fcntl.LOCK_EX)
            start = time.monotonic()
            self.assertTrue(self.g.probe())
            self.assertLess(time.monotonic() - start, 1)
        self.assertEqual(self.path.read_text(), '')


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

    def usable(self, node):
        if getattr(self, 'seed_all', False):
            return True
        return super().usable(node)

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

    def region_census(self, epoch, members, current, started):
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


def censused(g, country, nodes):
    """Give ``nodes`` a real region observation on guard ``g`` (provider AI-SUB-YKK).

    Switches ``g`` off the seed_all shortcut so Japan eligibility, the first
    census and Japan-preferred promotion all follow the real region table.
    """
    g.seed_all = False
    g.provider_of = lambda node: 'AI-SUB-YKK'
    for n in nodes:
        g.observe_region(n, 'AI-SUB-YKK', country, True if country == 'JP' else None)


def probe_patch(calls, country):
    """Patch node_probe so every isolated probe reports ``country``.

    Reachability is True for Japan and None otherwise (no request is sent
    through a non-Japan egress); probed node names are appended to ``calls``.
    """
    def fake(provider, node):
        calls.append(node)
        return {'country': country, 'reachable': True if country == 'JP' else None}
    return mock.patch('node_probe.probe_node', fake)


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

    def test_region_filter_requires_reachable_true_not_none(self):
        # A non-Japan egress is never tested for reachability (None). Only an
        # explicit True may promote, so None must not slip through the gate.
        self.g.provider_of = lambda node: 'AI-SUB-YKK'
        self.g.probes = {'jp1': {'country': 'JP', 'reachable': True},
                         'hk1': {'country': 'HK', 'reachable': None},
                         'unknown1': {'country': 'JP', 'reachable': None}}
        events = []
        self.g.log = lambda event, **fields: events.append((event, fields))
        with mock.patch('node_probe.probe_node', self.fake_probe()):
            out = self.g.region_filter(['jp1', 'hk1', 'unknown1'])
        self.assertEqual(out, ['jp1'])
        observed = {f['node']: f['reachable'] for e, f in events if e == 'region_observed'}
        self.assertEqual(observed, {'jp1': True, 'hk1': None, 'unknown1': None})
        # The region itself is still learned; only promotion was withheld.
        self.assertEqual(self.g.regions()['unknown1'].last_valid_country, 'JP')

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

    def test_japan_without_openai_layer_is_eligible_but_not_usable(self):
        self.g.observe_region('jp1', 'AI-SUB-YKK', 'JP')  # region only, no OpenAI test
        self.assertTrue(self.g.japan_eligible('jp1'))
        self.assertFalse(self.g.usable('jp1'))
        now = time.time()
        rec = {'node': 'jp1', 'delay_ms': 10, 'started_at': now - 5, 'success_at': now}
        self.assertEqual(self.g.ranked([rec], self.g.members, 'current'), [])
        # A region-only re-observation (reachable=None) must not change the layer.
        self.g.observe_region('jp1', 'AI-SUB-YKK', 'JP', None)
        self.assertFalse(self.g.usable('jp1'))
        # Applying the OpenAI layer makes it usable and records the schedule.
        self.g.observe_region('jp1', 'AI-SUB-YKK', 'JP', True)
        self.assertTrue(self.g.usable('jp1'))
        self.assertEqual([d['node'] for d in self.g.ranked([rec], self.g.members, 'current')], ['jp1'])
        self.assertFalse(self.g.openai_due('jp1'))
        # Japan record is required for the OpenAI layer to matter.
        self.g.observe_region('hk1', 'AI-SUB-YKK', 'HK', True)
        self.assertFalse(self.g.usable('hk1'))
        self.assertFalse(self.g.openai_due('hk1'))

    def test_openai_false_is_recorded_and_ranked_rejects(self):
        self.g.provider_of = lambda node: 'AI-SUB-YKK'
        self.g.probes = {'jp1': {'country': 'JP', 'reachable': False}}
        with mock.patch('node_probe.probe_node', self.fake_probe()):
            self.assertEqual(self.g.region_filter(['jp1']), [])
        rec = self.g.regions()['jp1']
        self.assertEqual(rec.last_valid_country, 'JP')
        self.assertIs(rec.openai_reachable, False)
        self.assertTrue(self.g.japan_eligible('jp1'))
        self.assertFalse(self.g.usable('jp1'))
        now = time.time()
        d = {'node': 'jp1', 'delay_ms': 10, 'started_at': now - 5, 'success_at': now}
        self.assertEqual(self.g.ranked([d], self.g.members, 'current'), [])

    def test_region_census_rechecks_daily_openai_layer(self):
        self.g.provider_of = lambda node: 'AI-SUB-YKK'
        self.g.observe_region('jp1', 'AI-SUB-YKK', 'JP', True)
        self.assertFalse(self.g.openai_due('jp1'))
        aged = dataclasses.replace(self.g.regions()['jp1'],
                                   openai_checked_at=time.time() - 25 * 3600,
                                   openai_next_check_at=time.time() - 3600)
        self.g._regions = {'jp1': aged}
        self.assertTrue(self.g.openai_due('jp1'))
        self.assertFalse(self.g.region_due('jp1'))  # 3h region check not yet due
        calls = []
        self.g.probes = {'jp1': {'country': 'JP', 'reachable': True}}
        real_census = guard.Guard.region_census  # FakeGuard stubs the census out
        with mock.patch('node_probe.probe_node', lambda p, n: (calls.append(n) or self.g.probes[n])):
            real_census(self.g, 'epoch', self.g.members, 'current', time.monotonic())
        self.assertEqual(calls, ['jp1'])
        self.assertFalse(self.g.openai_due('jp1'))

    def test_ranked_drops_standby_whose_region_lapsed(self):
        now = time.time()
        self.g.observe_region('jp1', 'AI-SUB-YKK', 'JP', True)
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

    def test_concurrent_region_writers_merge_and_discard_old_probe(self):
        other = FakeGuard(self.tmp.name, {})
        self.g.observe_region('jp1', 'p', 'JP', True)
        other.regions()  # take a stale in-memory snapshot
        self.g.observe_region('jp2', 'p', 'JP', True)
        old_probe_started = time.time() - 1
        self.g.observe_region('jp1', 'p', 'HK', None)
        self.assertIsNone(other.observe_region('jp1', 'p', 'JP', True, old_probe_started))
        other.observe_region('unknown1', 'p', 'JP', True)
        reloaded = FakeGuard(self.tmp.name, {}).regions()
        self.assertEqual(reloaded['jp1'].last_valid_country, 'HK')
        self.assertEqual(reloaded['jp2'].last_valid_country, 'JP')
        self.assertEqual(reloaded['unknown1'].last_valid_country, 'JP')

    def test_probe_interrupt_is_not_swallowed(self):
        self.g.provider_of = lambda node: 'p'
        with mock.patch('node_probe.probe_node', side_effect=guard.Interrupted):
            with self.assertRaises(guard.Interrupted):
                self.g.probe_region('jp1')

    def test_region_persistence_survives_reload(self):
        self.g.observe_region('jp1', 'AI-SUB-YKK', 'JP')
        other = FakeGuard(self.tmp.name, {})
        self.assertTrue(other.japan_eligible('jp1'))

    # ---- first census -------------------------------------------------------

    def capture_log(self):
        events = []
        self.g.log = lambda event, **fields: events.append((event, fields))
        return events

    def run_census(self, probed):
        """first_census under the mocked probe, with probe order in ``probed``."""
        def fake(provider, node):
            probed.append(node)
            return self.g.probes[node]
        with mock.patch('node_probe.probe_node', fake):
            return self.g.first_census('epoch', self.g.members, 'current', time.monotonic())

    def test_first_census_probes_all_unknown_without_budget(self):
        self.g.members = ['current', 'jp1', 'jp2', 'u1', 'u2', 'u3', 'u4']
        self.g.provider_of = lambda node: 'AI-SUB-YKK'
        for n in ('jp1', 'jp2'):
            self.g.observe_region(n, 'AI-SUB-YKK', 'JP')
        self.g.probes = {'u1': {'country': 'JP', 'reachable': True},
                         'u2': {'country': 'DE', 'reachable': None},
                         'u3': {'country': 'JP', 'reachable': True},
                         'u4': {'country': 'DE', 'reachable': None}}
        events = self.capture_log()
        probed = []
        self.assertTrue(self.run_census(probed))
        # Every unrecorded member is probed once, in pool order, in a single
        # pass; members with a record are left alone.
        self.assertEqual(probed, ['u1', 'u2', 'u3', 'u4'])
        self.assertEqual({n for n in ('u1', 'u2', 'u3', 'u4') if self.g.japan_eligible(n)},
                         {'u1', 'u3'})
        self.assertTrue(all(self.g.regions().get(n) is not None for n in ('u1', 'u2', 'u3', 'u4')))
        # Nothing is booked against the standby-replenishment budget.
        self.assertFalse(guard.load(self.g.budget_path).get('background_attempts'))
        self.assertEqual(events[0], ('first_census_started', {'total': 4}))
        name, fields = events[-1]
        self.assertEqual(name, 'first_census_ended')
        self.assertEqual((fields['total'], fields['probed'], fields['japan'], fields['complete']),
                         (4, 4, 2, True))

    def test_first_census_skips_when_all_known(self):
        self.g.provider_of = lambda node: 'AI-SUB-YKK'
        for n in self.g.members:
            self.g.observe_region(n, 'AI-SUB-YKK', 'JP')
        # A due record is the periodic region census's job, not the first census'.
        now = time.time()
        aged = dataclasses.replace(self.g.regions()['jp2'], last_checked_at=now - 10,
                                   last_japan_at=now - 10, next_check_at=now - 1)
        self.g._regions['jp2'] = aged
        self.assertTrue(self.g.region_due('jp2'))
        events = self.capture_log()
        probed = []
        self.assertTrue(self.run_census(probed))
        self.assertEqual(probed, [])
        self.assertEqual(events, [])

    def test_first_census_stops_on_context_change(self):
        self.g.members = ['current', 'u0', 'u1', 'u2', 'u3']
        self.g.provider_of = lambda node: 'AI-SUB-YKK'
        self.g.probes = {n: {'country': 'JP', 'reachable': True} for n in self.g.members}
        probed, events = [], []
        def fake(provider, node):
            probed.append(node)
            return self.g.probes[node]

        def context():
            # The network changes while the first batch is being probed.
            return ('epoch' if len(probed) < 2 else 'epoch-2'), self.g.members, 'current'
        self.g.context = context
        self.g.log = lambda event, **fields: events.append((event, fields))
        with mock.patch('node_probe.probe_node', fake):
            # Quiet stop: the next round resumes with what is still unrecorded.
            self.assertFalse(self.g.first_census('epoch', self.g.members, 'current', time.monotonic()))
        self.assertEqual(sorted(probed), ['u0', 'u1'])  # batches of BACKGROUND_CONCURRENCY
        name, fields = events[-1]
        self.assertEqual(name, 'first_census_ended')
        self.assertEqual((fields['probed'], fields['complete']), (2, False))
        self.assertTrue(all(self.g.regions().get(n) is None for n in ('u2', 'u3')))

    def test_first_census_yields_to_foreground_recovery(self):
        self.g.provider_of = lambda node: 'AI-SUB-YKK'
        probed, events = [], []
        def fake(provider, node):
            probed.append(node)
            return {'country': 'JP', 'reachable': True}
        self.g.log = lambda event, **fields: events.append(event)
        with self.g.lock('ai-egress-recovery.lock', blocking=True) as acquired:
            self.assertTrue(acquired)
            with mock.patch('node_probe.probe_node', fake):
                self.assertFalse(self.g.first_census('epoch', self.g.members, 'current', time.monotonic()))
        self.assertEqual(probed, [])
        self.assertEqual(events, ['first_census_started', 'first_census_ended'])

    # ---- standby replenishment over a known pool ----------------------------

    def test_scout_prefers_japan_recorded_nodes_over_budget(self):
        # A fresh pool: the census learns all regions in one round; the members
        # found to be Japan become standbys without touching the slow budget.
        self.g.members = ['current', 'jp1', 'u1', 'u2', 'u3', 'u4']
        self.g.provider_of = lambda node: 'AI-SUB-YKK'
        self.g.observe_region('jp1', 'AI-SUB-YKK', 'JP')
        self.g.probes = {'jp1': {'country': 'JP', 'reachable': True},
                         'u1': {'country': 'JP', 'reachable': True},
                         'u2': {'country': 'JP', 'reachable': True},
                         'u3': {'country': 'DE', 'reachable': None},
                         'u4': {'country': 'DE', 'reachable': None}}
        probed, events = [], []
        def fake(provider, node):
            probed.append(node)
            return self.g.probes[node]
        self.g.log = lambda event, **fields: events.append(event)
        with mock.patch('node_probe.probe_node', fake), \
             mock.patch.object(guard.time, 'sleep', return_value=None):
            self.g.scout(force=True)
        self.assertEqual(events[0], 'first_census_started')
        self.assertEqual(probed[:4], ['u1', 'u2', 'u3', 'u4'])  # census: two batches
        self.assertEqual(probed[4:], ['jp1', 'u1'])  # Japan members confirmed first, then done
        candidates = {x['node'] for x in guard.load(self.g.cache_path)['candidates']}
        self.assertEqual(candidates, {'jp1', 'u1'})
        self.assertFalse(guard.load(self.g.budget_path).get('background_attempts'))

    def test_scout_falls_back_to_budget_for_the_shortfall(self):
        # Only one Japan member is known: it is promoted freely, and the
        # remaining slot is filled through the budget-limited slow path.
        self.g.members = ['current', 'jp1', 'u1', 'u2', 'u3', 'u4']
        self.g.provider_of = lambda node: 'AI-SUB-YKK'
        self.g.observe_region('jp1', 'AI-SUB-YKK', 'JP')
        self.g.probes = {'jp1': {'country': 'JP', 'reachable': True}}
        for n in ('u1', 'u2', 'u3', 'u4'):
            self.g.probes[n] = {'country': 'DE', 'reachable': None}
        probed = []
        def fake(provider, node):
            probed.append(node)
            return self.g.probes[node]
        with mock.patch('node_probe.probe_node', fake), \
             mock.patch.object(guard.time, 'sleep', return_value=None):
            self.g.scout(force=True)
        self.assertEqual(probed[4:6], ['jp1', 'u1'])  # Japan first, then the shortfall
        candidates = {x['node'] for x in guard.load(self.g.cache_path)['candidates']}
        self.assertEqual(candidates, {'jp1'})
        self.assertEqual(len(guard.load(self.g.budget_path)['background_attempts']), 4)


class ScoutTests(unittest.TestCase):
    """Standby maintenance.

    With seed_all=True every member is assumed Japan-recorded, so these tests
    exercise the standby machinery directly. The budget tests use ``censused()``
    to model the slow path's remaining meaning: members recorded as non-Japan
    are re-probed only through the rolling budget, while Japan-recorded members
    are promoted without it and unrecorded ones belong to the first census.
    """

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

    def test_standby_region_drift_or_unknown_is_evicted_and_replaced(self):
        self.seed(['a', 'b'])
        censused(self.g, 'JP', self.g.members)
        probes = []
        def probe(node):
            probes.append(node)
            return {'a': ('HK', None), 'b': (None, False)}.get(node, ('JP', True))
        self.g.probe_region = probe
        self.scout()
        candidates = {x['node'] for x in guard.load(self.g.cache_path)['candidates']}
        self.assertEqual(candidates, {'c', 'd'})
        self.assertEqual(probes[:2], ['a', 'b'])
        self.assertNotIn('a', self.g.calls)
        self.assertNotIn('b', self.g.calls)

    def test_recovery_revalidates_standbys_without_switch_on_failure(self):
        self.g = FakeRecovery(self.tmp.name)
        self.seed(['n0', 'n1'])
        probes = []
        def probe(node):
            probes.append(node)
            return {'n0': ('HK', None), 'n1': ('JP', False)}.get(node, (None, False))
        self.g.probe_region = probe
        with mock.patch.object(guard.time, 'sleep', return_value=None):
            self.g.check()
        self.assertEqual(probes[:2], ['n0', 'n1'])
        self.assertEqual(self.g.switches, [])

    def test_manual_switch_during_isolated_probe_stops_recovery(self):
        self.g = FakeRecovery(self.tmp.name)
        self.seed(['n0', 'n1'])
        def probe(node):
            self.g.live = 'manual'
            return 'JP', True
        self.g.probe_region = probe
        with mock.patch.object(guard.time, 'sleep', return_value=None):
            self.g.check()
        self.assertEqual(self.g.switches, [])
        self.assertIn(('selection_changed', 'manual'), self.g.statuses)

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
        # Recorded non-Japan members only ever advance through the slow budget:
        # four per rolling window, then a rotating four in the next one.
        self.g.members = ['current'] + [f'n{i}' for i in range(10)]
        clock = [time.time()]
        probed = []
        with mock.patch.object(guard.time, 'time', side_effect=lambda: clock[0]), \
             probe_patch(probed, 'HK'):
            censused(self.g, 'HK', self.g.members)  # recorded at the frozen clock
            self.scout()
            self.assertEqual(set(probed), {'n0', 'n1', 'n2', 'n3'})
            self.scout()  # --force must not bypass the round or rolling budget
            self.assertEqual(len(probed), 4)
            clock[0] += guard.REFRESH
            self.scout()
            self.assertEqual(set(probed[4:]), {'n4', 'n5', 'n6', 'n7'})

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
        censused(self.g, 'HK', self.g.members)
        def preempt(*args, **kwargs):
            raise guard.ContextChanged('preempted')
            yield
        probed = []
        with probe_patch(probed, 'JP'), \
             mock.patch.object(self.g, 'coarse_candidates', side_effect=preempt):
            self.scout()
        self.assertEqual(set(probed), {'n0', 'n1'})
        self.assertEqual(len(guard.load(self.g.budget_path)['background_attempts']), 2)
        self.scout()
        self.assertEqual(self.g.calls, [])

    def test_context_change_and_new_guard_cannot_bypass_budget(self):
        self.g.members = ['current'] + [f'n{i}' for i in range(10)]
        self.g.answers = {n: None for n in self.g.members}
        censused(self.g, 'HK', self.g.members)
        probed = []
        with probe_patch(probed, 'JP'):
            self.scout()
            other = FakeGuard(self.tmp.name, self.g.answers)
            other.members = self.g.members
            other.context = lambda: ('new-epoch', other.members, 'current')
            with mock.patch.object(guard.time, 'sleep', return_value=None):
                other.scout(force=True)
        self.assertEqual(len(self.g.calls), 4)
        self.assertEqual(set(probed), {'n0', 'n1', 'n2', 'n3'})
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
            censused(other, 'HK', other.members)
        probed = []
        with probe_patch(probed, 'JP'), \
             mock.patch.object(guard.time, 'sleep', return_value=None):
            threads = [threading.Thread(target=x.scout, kwargs={'force': True}) for x in others]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(sum(len(x.calls) for x in others), 4)
        self.assertEqual(len(probed), 4)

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
        # a/b are (failed) Japan standbys; c/d/e are recorded non-Japan, so
        # replacing them is budget work. Retries of a/b are not.
        censused(self.g, 'JP', ['a', 'b'])
        censused(self.g, 'HK', ['c', 'd', 'e'])
        probed = []
        with probe_patch(probed, 'JP'):
            self.scout()
        self.assertEqual(self.g.calls.count('a'), 2)
        self.assertEqual(self.g.calls.count('b'), 2)
        self.assertEqual(set(self.g.calls) - {'a', 'b'}, {'c', 'd', 'e'})
        self.assertEqual(set(probed), {'a', 'b', 'c', 'd', 'e'})  # standbys also isolated
        self.assertEqual(len(guard.load(self.g.budget_path)['background_attempts']), 3)

    def test_japan_learned_by_budget_is_retried_without_budget_next_round(self):
        # Once the slow budget has confirmed a member is Japan, replenishment
        # re-tries that member freely; the budget is spent only on members that
        # still lack a Japan record.
        self.g.members = ['current'] + [f'n{i}' for i in range(6)]
        self.g.answers = {n: None for n in self.g.members}
        clock = [time.time()]
        probed = []
        with mock.patch.object(guard.time, 'time', side_effect=lambda: clock[0]), \
             probe_patch(probed, 'JP'):
            censused(self.g, 'HK', self.g.members)  # recorded at the frozen clock
            self.scout()
            self.assertEqual(set(probed), {'n0', 'n1', 'n2', 'n3'})
            self.assertEqual(len(guard.load(self.g.budget_path)['background_attempts']), 4)
            clock[0] += guard.REFRESH
            self.scout()
            self.assertEqual(set(probed[4:8]), {'n0', 'n1', 'n2', 'n3'})  # first, unbudgeted
            self.assertEqual(set(probed[8:]), {'n4', 'n5'})  # the shortfall, budgeted
            self.assertEqual(len(guard.load(self.g.budget_path)['background_attempts']), 2)


if __name__ == '__main__':
    unittest.main()
