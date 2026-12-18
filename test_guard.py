"""Offline guard regression tests; no Clash process or user files are touched."""
import importlib.util
import json
import os
import subprocess
from pathlib import Path
import tempfile
import time
import unittest
import threading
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

    def test_write_failure_does_not_change_probe(self):
        self.g.run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, '200\n10\n0\n10\n1', ''))
        with mock.patch.object(guard.os, 'open', side_effect=OSError('disk')):
            self.assertTrue(self.g.probe())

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


class JapanTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.g = guard.Guard(tmp.name)
        self.nodes = [f'🇯🇵 Japan {i}' for i in range(7)]
        self.a, self.b, self.c, _, _, self.x, self.y = self.nodes
        self.pins = {n: 'AI-SUB-A' if i < 5 else 'AI-SUB-B' for i, n in enumerate(self.nodes)}
        guard.atomic(self.g.policy_path, self.pins)
        self.providers = {src: dict(vehicleType='HTTP', proxies=[dict(name=n) for n in self.nodes
                          if self.pins[n] == src]) for src in set(self.pins.values())}
        self.current = self.a
        self.changes, self.closed, self.calls = [], [], []
        self.g.api = self.api
        self.g.local_offline = mock.Mock(return_value=False)
        self.g.probe = mock.Mock(return_value=True)
        self.g.trace = mock.Mock(return_value='JP')
        self.outcomes = {}
        self.g.probe_region = self.isolated
        self.g.internet = mock.Mock(return_value=True)

    def isolated(self, n):
        self.calls.append(n)
        return self.outcomes.get(n, ('JP', True))

    def api(self, path, body=None, delete=False):
        if path == 'proxies/OPENAI-JP':
            if body:
                self.current = body['name']
                self.changes.append(self.current)
            return dict(type='Selector', now=self.current, all=['REJECT'] + self.nodes)
        if path == 'providers/proxies':
            return {'providers': self.providers}
        if path == 'connections':
            return dict(connections=[dict(id='old', chains=[self.a, 'OPENAI-JP']),
                                     dict(id='other', chains=['AI-AUTO']),
                                     dict(id='bad/path', chains=['OPENAI-JP'])])
        if delete:
            self.closed.append(path)
            return {}
        self.fail(path)

    def state(self):
        return guard.load(self.g.state_path)

    def test_production_trace_anonymous_and_minimal_telemetry(self):
        for output, country in [('h=chatgpt.com\nloc=JP\n200', 'JP'),
                                ('h=chatgpt.com\nloc=US\n200', 'US'),
                                ('h=chatgpt.com\nloc=JP\n403', None),
                                ('h=chatgpt.com\nloc=US\nloc=JP\n200', None)]:
            self.g.run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, output, ''))
            self.assertEqual(guard.Guard.trace(self.g), country)
            args = self.g.run.call_args.args[0]
            self.assertIn(guard.PROXY, args)
            self.assertNotIn('-H', args)
            self.assertEqual(args[-1], 'https://chatgpt.com/cdn-cgi/trace')
        self.assertNotIn('loc=', (self.g.root/'ai-egress-traffic-live.jsonl').read_text())

    def test_local_reachability_needs_explicit_offline_evidence(self):
        down = '   REACH : flags 0x00000000 (Not Reachable)\n'
        up = '   REACH : flags 0x00000002 (Reachable)\n'
        for rc, text, offline in [(0, down*2, True), (0, 'No network information\n', True),
                                  (0, up+down, False), (0, down+up, False), (0, down, False),
                                  (1, down*2, False), (0, '', False)]:
            self.g.run = mock.Mock(return_value=subprocess.CompletedProcess([], rc, text, ''))
            self.assertEqual(guard.Guard.local_offline(self.g), offline)

    def test_direct_checks_parallel_anonymous_one_success_suffices(self):
        barrier = threading.Barrier(2, timeout=2)
        def run(args, timeout):
            barrier.wait()
            self.assertIn('--head', args)
            self.assertEqual(args[args.index('--noproxy')+1], '*')
            self.assertNotIn('-H', args)
            self.assertNotIn('-L', args)
            self.assertNotIn('chatgpt', args[-1])
            return subprocess.CompletedProcess(args, 0 if 'qq.com' in args[-1] else 28, '403')
        self.assertTrue(guard.local_network.online(run, self.g.log))
        self.assertFalse(guard.local_network.online(lambda *a: subprocess.CompletedProcess([], 28, '000'), self.g.log))

    def test_direct_check_does_not_wait_for_slow_site_after_success(self):
        release = threading.Event()
        waited = []
        def run(args, timeout):
            if 'qq.com' in args[-1]:
                waited.append(release.wait(2))
            return subprocess.CompletedProcess(args, 0, '200')
        try:
            self.assertTrue(guard.local_network.online(run, self.g.log))
            self.assertNotIn(False, waited)
        finally:
            release.set()

    def test_offline_readonly_does_not_switch_or_probe(self):
        self.g.local_offline.return_value = True
        self.g.check(readonly=True)
        self.assertEqual(self.state()['status'], 'local_offline')
        self.assertEqual(self.changes+self.closed+self.calls, [])
        self.g.trace.assert_not_called()
        self.g.internet.assert_not_called()

    def test_internet_and_retry_parallel_transient_failure_keeps_primary(self):
        barrier = threading.Barrier(2, timeout=2)
        def internet():
            barrier.wait()
            return False
        def trace():
            if self.g.trace.call_count == 1:
                return None
            barrier.wait()
            return 'JP'
        self.g.internet.side_effect = internet
        self.g.trace.side_effect = trace
        self.assertEqual(self.g.check(reason='warning'), 'healthy')
        self.assertEqual(self.changes+self.calls, [])

    def test_network_down_no_scan_revalidate_original_on_reconnect(self):
        self.current = self.y
        self.g.trace.return_value = None
        self.g.internet.return_value = False
        self.assertEqual(self.g.check(), 'local_offline')
        self.assertEqual(self.current, 'REJECT')
        self.assertEqual(self.g.check(readonly=True), 'local_offline')
        self.assertEqual(self.g.check(), 'local_offline')
        self.assertNotIn('retry_at', self.state())
        self.assertEqual(self.calls, [])
        self.g.trace.return_value = 'JP'
        self.g.internet.return_value = True
        self.assertEqual(self.g.check(reason='network'), 'healthy')
        self.assertEqual(self.calls, [self.y])
        self.assertEqual(self.changes, ['REJECT', self.y])
        self.g.probe.assert_called_once()

    def test_offline_original_must_still_qualify(self):
        self.g.local_offline.return_value = True
        self.g.check()
        self.g.local_offline.return_value = False
        self.outcomes[self.a] = ('US', True)
        self.assertEqual(self.g.check(), 'healthy')
        self.assertEqual(self.calls[0], self.a)
        self.assertCountEqual(self.calls, self.nodes)
        self.assertNotEqual(self.current, self.a)

    def test_offline_clears_previous_cooldown(self):
        self.current = self.g.expected = 'REJECT'
        self.g.record('blocked', retry_at=time.time()+110)
        self.g.local_offline.return_value = True
        self.g.check()
        self.assertNotIn('retry_at', self.state())
        self.g.local_offline.return_value = False
        self.g.check()
        self.assertEqual(self.state()['status'], 'healthy')

    def test_disconnect_mid_recovery_stops_promotion(self):
        self.current = 'REJECT'
        self.g.local_offline.side_effect = [False, False, True]
        self.assertEqual(self.g.check(), 'local_offline')
        self.assertEqual(self.current, 'REJECT')
        self.assertEqual(self.changes, [])

    def test_second_outage_during_resume_keeps_original_hint(self):
        self.g.local_offline.return_value = True
        self.g.check()
        self.g.local_offline.side_effect = [False, False, True]
        self.assertEqual(self.g.check(), 'local_offline')
        self.assertEqual(self.state()['resume'], self.a)
        self.assertEqual(self.changes, ['REJECT'])

    def test_healthy_primary_sticky_no_discovery(self):
        self.current = self.y
        self.g.check()
        self.assertEqual(self.state()['status'], 'healthy')
        self.assertEqual(self.state()['version'], 4)
        self.assertEqual(self.changes + self.calls, [])

        self.g.internet.assert_not_called()

    def test_six_way_race_first_ready_promotes_on_main_thread(self):
        barrier = threading.Barrier(6, timeout=3)
        promoted = threading.Event()
        def concurrent(n):
            barrier.wait()
            if n != self.y:
                self.assertTrue(promoted.wait(3))
            return self.isolated(n)
        def trace():
            self.assertIs(threading.current_thread(), threading.main_thread())
            if self.current == self.a:
                return 'US'
            self.assertEqual(self.current, self.y)
            promoted.set()
            return 'JP'
        def online():
            self.assertEqual(self.current, 'REJECT')
            return True
        self.g.internet.side_effect = online
        self.g.probe_region = concurrent
        self.g.trace.side_effect = trace
        self.assertEqual(self.g.check(), 'healthy')
        self.assertCountEqual(self.calls, self.nodes[1:])
        self.assertEqual(self.changes, ['REJECT', self.y])
        self.assertEqual(self.closed, ['connections/old'])
        log = self.g.log_path.read_text()
        self.assertIn(' reject ', log)
        self.assertEqual(log.count('since_reject_ms'), 2)
        self.assertNotIn(self.y, log)
        self.g.probe.assert_called_once()

    def test_production_failure_reblocks_then_uses_next_proof(self):
        self.g.trace.side_effect = [None, None, 'US', 'JP']
        self.assertEqual(self.g.check(), 'healthy')
        self.assertCountEqual(self.calls, self.nodes[1:])
        self.assertEqual(self.changes[::2], ['REJECT', 'REJECT'])
        self.assertEqual(len(set(self.changes[1::2])), 2)
        self.assertEqual(self.closed, ['connections/old']*2)

    def test_only_explicit_positive_proof_is_eligible(self):
        self.g.trace.side_effect = ['US', 'JP']
        self.outcomes = dict(zip(self.nodes[1:], [(None, True), ('JP', None), ('DE', True),
                                                  ('JP', False), ('JP', 1), ('JP', True)]))
        self.assertEqual(self.g.check(), 'healthy')
        self.assertEqual(self.changes, ['REJECT', self.y])

    def test_diagnostics_redact_raw_errors_and_node_names(self):
        self.g.members = self.pins
        with mock.patch.object(guard.node_probe, 'probe_node', return_value={
                'country': 'JP', 'reachable': False, 'openai_status': 403, 'reason': 'PRIVATE'}):
            self.assertEqual(guard.Guard.probe_region(self.g, self.a), ('JP', False))
        log = self.g.log_path.read_text()
        self.assertNotIn(self.a, log)
        self.assertNotIn('PRIVATE', log)
        for field in ['elapsed_ms', '403', 'endpoint_failed', 'slot']:
            self.assertIn(field, log)

    def test_reused_guard_never_blocks_stale_selection_when_controller_lost(self):
        self.g.check()
        self.g.group = mock.Mock(side_effect=guard.ControlError)
        self.g.block = mock.Mock()
        self.assertEqual(self.g.check(), 'control_error')
        self.g.block.assert_not_called()

    def test_unknown_retries_first(self):
        self.g.trace.side_effect = [None, 'JP']
        self.g.check()
        self.assertEqual(self.changes, [])
        self.assertEqual(self.state()['status'], 'healthy')

    def test_check_only_never_writes_to_clash(self):
        self.g.trace.return_value = 'US'
        self.g.check(readonly=True)
        self.assertEqual(self.state()['status'], 'probe_failed')
        self.assertEqual(self.closed + self.calls + self.changes, [])

    def test_reject_cooldown_and_automatic_recovery(self):
        self.g.trace.return_value = 'US'
        self.outcomes = {n: ('US', True) for n in self.nodes}
        self.g.check()
        self.assertEqual(self.state()['status'], 'blocked')
        self.assertEqual(self.changes, ['REJECT'])
        self.assertEqual(set(self.calls), set(self.nodes[1:]))
        self.calls.clear()
        self.g.check()
        self.assertEqual(self.calls, [])
        self.g.trace.return_value = 'JP'
        self.outcomes.clear()
        with mock.patch.object(guard.time, 'time', return_value=time.time()+121):
            self.g.check()
        self.assertEqual(self.state()['status'], 'healthy')
        self.assertIn(self.current, self.nodes)
        self.assertCountEqual(self.calls, self.nodes)

    def test_missing_whitelist_fails_closed(self):
        guard.atomic(self.g.policy_path, {})
        self.g.check()
        self.assertEqual(self.changes, ['REJECT'])
        self.assertEqual(self.calls, [])
        self.g.trace.assert_not_called()

    def test_new_duplicate_and_misbound_nodes_are_not_eligible(self):
        self.nodes.append('🇯🇵 Japan NEW')
        self.providers['AI-SUB-B']['proxies'].extend([dict(name=self.a), dict(name=self.nodes[-1])])
        self.pins[self.x] = 'AI-SUB-A'
        guard.atomic(self.g.policy_path, self.pins)
        self.g.check()
        self.assertIn(self.current, self.nodes[1:5] + [self.y])
        self.assertCountEqual(self.calls, self.nodes[1:5] + [self.y])

    def test_external_switch_during_probe_never_overwritten(self):
        self.g.trace.return_value = 'US'
        def changed(n):
            self.current = self.c
            return 'JP', True
        self.g.probe_region = changed
        self.g.check()
        self.assertEqual(self.state()['status'], 'selection_changed')
        self.assertEqual(self.changes, ['REJECT'])
        self.assertEqual(self.current, self.c)

    def test_provider_change_while_isolated_prevents_promotion(self):
        self.g.trace.side_effect = ['US', 'JP']
        def removed(n):
            if n == self.x:
                self.providers['AI-SUB-B']['proxies'].pop(0)
            return 'JP', n == self.x
        self.g.probe_region = removed
        self.g.check()
        self.assertEqual(self.changes, ['REJECT'])


if __name__ == '__main__':
    unittest.main()
