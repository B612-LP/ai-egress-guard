import collections
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import tempfile
import unittest
from unittest import mock

import node_probe as p


class IsolatedLedgerTestCase(unittest.TestCase):
    def setUp(self):
        super().setUp()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        patcher = mock.patch.object(p, 'TRAFFIC_LEDGER', Path(temporary.name) / 'traffic.jsonl')
        patcher.start()
        self.addCleanup(patcher.stop)


class VersionTests(unittest.TestCase):
    def test_only_verified_releases(self):
        for version in ('1.19.33', '1.19.35', '1.19.350', '1.19.35-dev', '1.20.0'):
            r = subprocess.CompletedProcess([], 0, f'Mihomo Meta v{version} darwin arm64')
            with mock.patch.object(p.subprocess, 'run', return_value=r):
                if version in ('1.19.33', '1.19.35'):
                    p.check_version()
                else:
                    with self.assertRaises(p.ProbeError):
                        p.check_version()


class InventoryTests(IsolatedLedgerTestCase):
    def setUp(self):
        super().setUp()
        self.config = {'proxy-providers': {'p': {'type': 'http', 'url': 'PRIVATE'}}}
        self.data = {'providers': {'p': {'proxies': [{'name': 'one'}, {'name': 'two'}]}}}

    def test_exact_unique_selection(self):
        name, _, nodes = p.choose_provider(self.data, 'one', self.config)
        self.assertEqual(name, 'p')
        self.assertEqual(nodes, ['one', 'two'])
        with self.assertRaises(p.ProbeError):
            p.choose_provider(self.data, 'on', self.config)

    def test_duplicate_across_providers_and_within_provider_rejected(self):
        self.data['providers']['other'] = {'proxies': [{'name': 'one'}]}
        with self.assertRaises(p.ProbeError):
            p.choose_provider(self.data, 'one', self.config)
        del self.data['providers']['other']
        self.data['providers']['p']['proxies'].append({'name': 'one'})
        with self.assertRaises(p.ProbeError):
            p.choose_provider(self.data, 'one', self.config)

    def test_unconfigured_or_invalid_inventory_rejected(self):
        with self.assertRaises(p.ProbeError):
            p.choose_provider(self.data, 'one', {})
        with self.assertRaises(p.ProbeError):
            p.provider_inventory({'providers': {'p': {'proxies': [{}]}}})

    def test_cache_cannot_escape_root(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            outside = root.parent / 'not-a-probe-cache'
            with self.assertRaises(p.ProbeError):
                p.cache_path(root, {'path': str(outside)})
            (root / 'cache').write_text('ok')
            self.assertEqual(p.cache_path(root, {'path': 'cache'}), (root / 'cache').resolve())

    def test_cache_validation_fail_closed(self):
        good = b'proxies:\n  - name: one\n    type: vless\n    server: example.invalid\n'
        p.validate_provider({'type': 'http'}, good)
        for suffix in (b'    dialer-proxy: other\n', b'    interface-name: other\n', b'    plugin: external\n'):
            with self.subTest(suffix=suffix), self.assertRaises(p.ProbeError):
                p.validate_provider({'type': 'http'}, good + suffix)
        with self.assertRaises(p.ProbeError):
            p.validate_provider({'type': 'http', 'override': {'dialer-proxy': 'x'}}, good)
        with self.assertRaises(p.ProbeError):
            p.validate_provider({'type': 'http', 'override-expr': 'x'}, good)
        with self.assertRaises(p.ProbeError):
            p.validate_provider({'type': 'http'}, good + b'  - name: one\n    type: vmess\n')


class ResultTests(IsolatedLedgerTestCase):
    def test_country_requires_authenticated_trace_shape(self):
        self.assertEqual(p.parse_country(200, b'fl=1\nh=chatgpt.com\nloc=JP\n'), 'JP')
        for status, body in [
            (403, b'h=chatgpt.com\nloc=JP\n'),
            (200, b'<html>challenge</html>'),
            (200, b'h=other.example\nloc=JP\n'),
            (200, b'h=chatgpt.com\nloc=JP\nloc=US\n'),
            (200, b'h=chatgpt.com\nloc=Japan\n'),
            (200, b'h=chatgpt.com\nloc=XX\n'),
            (200, b'\xff'),
        ]:
            with self.subTest(status=status, body=body):
                self.assertIsNone(p.parse_country(status, body))

    def test_strict_isolated_selection_and_members(self):
        p.verify_selection({'now': 'one', 'all': ['one', 'two']}, 'one', ['two', 'one'])
        for group in [{'now': 'two', 'all': ['one', 'two']},
                      {'now': 'one', 'all': ['one', 'one']},
                      {'now': 'one', 'all': ['one']}]:
            with self.subTest(group=group), self.assertRaises(p.ProbeError):
                p.verify_selection(group, 'one', ['one', 'two'])

    def test_isolation_config_disables_tun_and_network_provider(self):
        cfg = p.isolated_config(12000, '/tmp/c.sock', {'type': 'http', 'url': 'SECRET'}, 'node')
        self.assertEqual(cfg['bind-address'], '127.0.0.1')
        self.assertFalse(cfg['allow-lan'])
        self.assertFalse(cfg['tun']['enable'])
        self.assertFalse(cfg['dns']['enable'])
        self.assertEqual(cfg['proxy-providers']['isolated']['type'], 'file')
        self.assertNotIn('SECRET', repr(cfg))
        self.assertEqual(cfg['rules'], ['MATCH,' + p.GROUP_TEST])

    def test_private_files_have_restricted_mode(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'private'
            p.private_write(path, b'private')
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(FileExistsError):
                p.private_write(path, b'override')

    def test_body_cap_and_requests_are_tls_to_host(self):
        with mock.patch.object(p.http.client, 'HTTPSConnection') as https:
            conn = https.return_value
            resp = conn.getresponse.return_value
            resp.status = 200
            resp.getheaders.return_value = []
            resp.read.return_value = b'x' * (p.MAX_BODY + 1)
            with self.assertRaises(p.ProbeError):
                p.request_through_proxy(1234, '/cdn-cgi/trace')
            conn.set_tunnel.assert_called_once_with('chatgpt.com', 443)
            conn.close.assert_called_once()

    def test_supervisor_cleans_after_caller_exit(self):
        root = tempfile.mkdtemp(prefix='mihomo-probe-', dir='/tmp')
        private = Path(root) / 'secret'
        private.write_text('test-only')
        driver = '''import os,subprocess,sys
import node_probe
p=subprocess.Popen([sys.executable,'-c',node_probe.SUPERVISOR,str(os.getpid()),'10',sys.argv[1],sys.executable,'-c','import time;time.sleep(30)'],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
print(p.stdout.readline().decode().strip(),flush=True)
'''
        proc = subprocess.run([sys.executable, '-c', driver, root], capture_output=True,
                              text=True, timeout=5, env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})
        self.assertEqual(proc.returncode, 0)
        self.assertTrue(proc.stdout.strip().isdigit())
        end = time.monotonic() + 4
        while Path(root).exists() and time.monotonic() < end:
            time.sleep(0.05)
        self.assertFalse(Path(root).exists(), 'supervisor left a private directory after parent exit')

    def test_stop_kills_after_timeout(self):
        process = mock.Mock()
        process.poll.return_value = None
        process.wait.side_effect = [subprocess.TimeoutExpired('x', 3), 0]
        p.stop(process)
        process.terminate.assert_called_once()
        process.kill.assert_called_once()


class PublicInterfaceTests(IsolatedLedgerTestCase):
    def test_guard_signal_interrupt_crosses_real_probe_node(self):
        spec = importlib.util.spec_from_file_location('guard_interrupt_test',
                                                     Path(__file__).parent / 'ai-egress-guard.py')
        guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
        previous = signal.getsignal(signal.SIGTERM)
        def interrupt(signum, frame):
            raise guard.Interrupted()
        def interrupted_run(*args, **kwargs):
            os.kill(os.getpid(), signal.SIGTERM)
            self.fail('signal handler did not run')
        try:
            signal.signal(signal.SIGTERM, interrupt)
            with tempfile.TemporaryDirectory() as home, mock.patch.object(p, 'run', side_effect=interrupted_run):
                g = guard.Guard(home)
                g.provider_of = lambda node: 'provider'
                with self.assertRaises(guard.Interrupted):
                    g.probe_region('node')
        finally:
            signal.signal(signal.SIGTERM, previous)

    def test_native_probe_interruption_not_converted_to_failure(self):
        with mock.patch.object(p, 'run', side_effect=p.Interrupted):
            with self.assertRaises(p.Interrupted):
                p.probe_node('provider', 'node')

    def test_success_keeps_country_and_reachability_independent(self):
        value = {'country': None, 'region_error': 'unrecognized trace response',
                 'openai_status': 401, 'openai_reachable': True, 'openai_error': None}
        with mock.patch.object(p, 'run', return_value=value) as run:
            result = p.probe_node('provider', 'node', 5)
        self.assertEqual(result['country'], None)
        self.assertTrue(result['reachable'])
        self.assertEqual(result['reason'], 'unrecognized trace response')
        run.assert_called_once_with('node', provider_name='provider', timeout=5, japan_only_openai=True)

    def test_non_japan_egress_is_not_tested(self):
        value = {'country': 'DE', 'region_error': None, 'openai_status': None,
                 'openai_reachable': None, 'openai_error': None}
        with mock.patch.object(p, 'run', return_value=value):
            result = p.probe_node('provider', 'node', 5)
        self.assertIsNone(result['reachable'])
        self.assertEqual(result['country'], 'DE')
        self.assertEqual(result['reason'], 'non-japan egress')

    def test_unknown_region_without_openai_keeps_region_error(self):
        value = {'country': None, 'region_error': 'region request failed', 'openai_status': None,
                 'openai_reachable': None, 'openai_error': None}
        with mock.patch.object(p, 'run', return_value=value):
            result = p.probe_node('provider', 'node', 5)
        self.assertIsNone(result['reachable'])
        self.assertEqual(result['reason'], 'region request failed')

    def test_unexpected_openai_status_is_unreachable(self):
        value = {'country': 'JP', 'region_error': None, 'openai_status': 403,
                 'openai_reachable': False, 'openai_error': None}
        with mock.patch.object(p, 'run', return_value=value):
            result = p.probe_node('provider', 'node', 5)
        self.assertIs(result['reachable'], False)
        self.assertEqual(result['reason'], 'unexpected OpenAI HTTP status')

    def test_japan_only_filter_is_passed_through(self):
        value = {'country': 'DE', 'region_error': None, 'openai_status': 401,
                 'openai_reachable': True, 'openai_error': None}
        with mock.patch.object(p, 'run', return_value=value) as run:
            result = p.probe_node('p', 'n', 5, japan_only_openai=False)
        run.assert_called_once_with('n', provider_name='p', timeout=5, japan_only_openai=False)
        self.assertIs(result['reachable'], True)
        self.assertEqual(result['reason'], 'ok')

    def test_invalid_arguments_do_not_run(self):
        with mock.patch.object(p, 'run') as run:
            for provider, node, timeout in [('', 'n', 5), ('p', '', 5), ('p', 'n', 0),
                                            ('p', 'n', float('nan')), ('p', 'n', True),
                                            ('p', 'n', 10**1000)]:
                self.assertFalse(p.probe_node(provider, node, timeout)['reachable'])
            run.assert_not_called()

    def test_wrong_provider_is_rejected_before_start(self):
        provider = {'type': 'http', 'url': 'PRIVATE'}
        config = {'proxy-providers': {'actual': provider}}
        inventory = {'providers': {'actual': {'proxies': [{'name': 'n'}]}}}
        with mock.patch.object(p, 'check_version'), mock.patch.object(p, 'production_socket', return_value='sock'), \
             mock.patch.object(p, 'load_config', return_value=config), \
             mock.patch.object(p, 'unix_get', return_value=inventory), \
             mock.patch.object(p, 'start_supervised') as start:
            result = p.probe_node('other', 'n')
        self.assertFalse(result['reachable'])
        self.assertIn('requested provider', result['reason'])
        start.assert_not_called()


class TrafficTests(IsolatedLedgerTestCase):
    def test_samples_require_nonnegative_integers_and_bounded_response(self):
        with mock.patch.object(p, 'UnixHTTP') as http:
            conn = http.return_value
            response = conn.getresponse.return_value
            response.status = 200
            for body, expected in [(b'{"uploadTotal":3,"downloadTotal":5}', (3, 5)),
                                   (b'{"uploadTotal":true,"downloadTotal":5}', None),
                                   (b'{"uploadTotal":-1,"downloadTotal":5}', None),
                                   (b'{}', None), (b'x' * 65537, None)]:
                response.read.return_value = body
                self.assertEqual(p.traffic_sample('/local/socket'), expected)
            http.assert_called_with('/local/socket', timeout=0.5)
            conn.request.assert_called_with('GET', '/connections')

    def test_records_deltas_or_explicit_unknown_and_private_mode(self):
        with tempfile.TemporaryDirectory() as td:
            ledger = Path(td) / 'ledger'
            with mock.patch.object(p, 'TRAFFIC_LEDGER', ledger):
                p.record_traffic((10, 20), (15, 29))
                p.record_traffic(None, (15, 29))
                p.record_traffic((10, 20), (9, 30))
            rows = [json.loads(line) for line in ledger.read_text().splitlines()]
            self.assertEqual(ledger.stat().st_mode & 0o777, 0o600)
            self.assertEqual((rows[0]['upload_bytes'], rows[0]['download_bytes']), (5, 9))
            self.assertEqual(rows[0]['quality'], 'measured')
            self.assertEqual(rows[0]['scope'], 'mihomo_proxy_logical_bytes')
            self.assertEqual(rows[0]['kind'], 'isolated_proxy')
            self.assertIsInstance(rows[0]['timestamp'], (float, int))
            for row in rows[1:]:
                self.assertEqual(row['quality'], 'unknown')
                self.assertIsNone(row['upload_bytes'])
                self.assertIsNone(row['download_bytes'])
            self.assertEqual(set(rows[0]), {'timestamp', 'kind', 'scope', 'quality',
                                             'upload_bytes', 'download_bytes'})

    def test_ledger_lock_contention_does_not_block(self):
        with tempfile.TemporaryDirectory() as td:
            ledger = Path(td) / 'ledger'
            with mock.patch.object(p, 'TRAFFIC_LEDGER', ledger), \
                 mock.patch.object(p.fcntl, 'flock', side_effect=BlockingIOError) as lock:
                p.record_traffic((0, 0), (1, 2))
            self.assertEqual(ledger.read_bytes(), b'')
            self.assertEqual(lock.call_args.args[1], p.fcntl.LOCK_EX | p.fcntl.LOCK_NB)

    def test_ledger_failure_is_best_effort(self):
        with mock.patch.object(p, 'TRAFFIC_LEDGER', p.TRAFFIC_LEDGER.parent / 'missing' / 'ledger'):
            p.record_traffic((0, 0), (1, 2))


class RunTests(IsolatedLedgerTestCase):
    TRACE_JP = (200, {}, b'fl=1\nh=chatgpt.com\nloc=JP\n')
    TRACE_DE = (200, {}, b'fl=1\nh=chatgpt.com\nloc=DE\n')
    TRACE_UNKNOWN = (200, {}, b'<html>challenge</html>')
    OPENAI_401 = (401, {}, b'')

    def run_isolated(self, responses, stop_mock=None, sample_side_effect=None,
                     record_side_effect=None, **kwargs):
        """Drive run() through a fully mocked isolated core.

        responses feeds request_through_proxy in call order (trace, then OpenAI).
        Returns (result, request, stop, fake) for assertions.
        """
        provider = {'type': 'http', 'url': 'PRIVATE'}
        inventory = {'providers': {'p': {'proxies': [{'name': 'n'}]}}}
        config = {'proxy-providers': {'p': provider}}
        fake = mock.Mock()
        fake.pid = 123
        fake.poll.return_value = None
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td) / 'cache'
            cache.write_bytes(b'proxies:\n  - name: n\n    type: vless\n')
            with mock.patch.object(p, 'check_version'), mock.patch.object(p, 'production_socket', return_value='sock'), \
                 mock.patch.object(p, 'load_config', return_value=config), \
                 mock.patch.object(p, 'unix_get', return_value=inventory), \
                 mock.patch.object(p, 'cache_path', return_value=cache), \
                 mock.patch.object(p, 'free_port', return_value=1234), \
                 mock.patch.object(p, 'start_supervised', return_value=(fake, 123)), \
                 mock.patch.object(p, 'wait_ready', return_value={'now': 'n', 'all': ['n']}), \
                 mock.patch.object(p, 'request_through_proxy', side_effect=responses) as request, \
                 mock.patch.object(p, 'traffic_sample', side_effect=sample_side_effect, return_value=(0, 0)), \
                 mock.patch.object(p, 'record_traffic', side_effect=record_side_effect), \
                 mock.patch.object(p, 'stop', new=stop_mock or mock.Mock()) as stop:
                result = p.run('n', **kwargs)
        return result, request, stop, fake

    def test_meter_failures_do_not_change_probe_or_cleanup(self):
        result, request, stop, fake = self.run_isolated(
            [self.TRACE_JP, self.OPENAI_401],
            sample_side_effect=OSError('sample failed'),
            record_side_effect=OSError('disk failed'))
        self.assertTrue(result['openai_reachable'])
        self.assertEqual(request.call_count, 2)
        stop.assert_called_once_with(fake)

    def test_meter_interrupt_still_cleans_up(self):
        for samples in ([p.Interrupted()], [(0, 0), p.Interrupted()]):
            stop = mock.Mock()
            with self.subTest(samples=samples), self.assertRaises(p.Interrupted):
                self.run_isolated([self.TRACE_DE], stop_mock=stop, sample_side_effect=samples)
            stop.assert_called_once()

    def test_interruption_stops_isolated_core(self):
        stop = mock.Mock()
        with self.assertRaises(p.Interrupted):
            self.run_isolated([p.Interrupted()], stop_mock=stop)
        stop.assert_called_once()
        self.assertEqual(stop.call_args.args[0].pid, 123)

    def test_region_failure_does_not_skip_openai_and_cleanup_runs(self):
        result, request, stop, fake = self.run_isolated([p.ProbeError(), self.OPENAI_401])
        self.assertIsNone(result['country'])
        self.assertEqual(result['region_error'], 'region request failed')
        self.assertTrue(result['openai_reachable'])
        self.assertEqual(request.call_count, 2)
        stop.assert_called_once_with(fake)

    def test_non_japan_skips_openai_request(self):
        result, request, _, _ = self.run_isolated([self.TRACE_DE])
        self.assertEqual(result['country'], 'DE')
        self.assertIsNone(result['region_error'])
        self.assertIsNone(result['openai_reachable'])
        self.assertIsNone(result['openai_status'])
        self.assertIsNone(result['openai_error'])
        self.assertEqual(request.call_count, 1)
        self.assertEqual(request.call_args_list, [mock.call(1234, '/cdn-cgi/trace', 8)])

    def test_non_japan_sends_openai_request_when_filter_disabled(self):
        result, request, _, _ = self.run_isolated([self.TRACE_DE, self.OPENAI_401], japan_only_openai=False)
        self.assertEqual(result['country'], 'DE')
        self.assertIs(result['openai_reachable'], True)
        self.assertEqual(request.call_count, 2)

    def test_japan_sends_openai_request(self):
        result, request, _, _ = self.run_isolated([self.TRACE_JP, self.OPENAI_401])
        self.assertEqual(result['country'], 'JP')
        self.assertEqual(result['openai_status'], 401)
        self.assertIs(result['openai_reachable'], True)
        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.call_args_list, [mock.call(1234, '/cdn-cgi/trace', 8),
                                                  mock.call(1234, '/backend-api/me', 8)])

    def test_japan_unexpected_openai_status_is_unreachable(self):
        result, request, _, _ = self.run_isolated([self.TRACE_JP, (403, {}, b'')])
        self.assertEqual(result['country'], 'JP')
        self.assertEqual(result['openai_status'], 403)
        self.assertIs(result['openai_reachable'], False)
        self.assertEqual(request.call_count, 2)

    def test_unknown_country_sends_openai_request(self):
        result, request, _, _ = self.run_isolated([self.TRACE_UNKNOWN, self.OPENAI_401])
        self.assertIsNone(result['country'])
        self.assertEqual(result['region_error'], 'unrecognized trace response')
        self.assertIs(result['openai_reachable'], True)
        self.assertEqual(request.call_count, 2)

    def test_region_only_sends_only_trace_request(self):
        result, request, _, _ = self.run_isolated([self.TRACE_JP], region_only=True)
        self.assertEqual(result['country'], 'JP')
        self.assertIsNone(result['openai_reachable'])
        self.assertEqual(request.call_count, 1)

    def test_no_request_when_selection_ambiguous(self):
        data = {'providers': {'p': {'proxies': [{'name': 'n'}]},
                              'q': {'proxies': [{'name': 'n'}]}}}
        with mock.patch.object(p, 'check_version'), mock.patch.object(p, 'production_socket', return_value='sock'), \
             mock.patch.object(p, 'load_config', return_value={}), \
             mock.patch.object(p, 'unix_get', return_value=data), \
             mock.patch.object(p, 'request_through_proxy') as request:
            with self.assertRaises(p.ProbeError):
                p.run('n')
            request.assert_not_called()


if __name__ == '__main__':
    unittest.main()
