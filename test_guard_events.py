"""Offline wire fixtures and deterministic event scheduling; no live controller."""
import base64
from contextlib import contextmanager
import hashlib
import io
import json
import socket
import threading
import unittest
from unittest.mock import Mock, patch

import guard_events as events


def warning(text='[TCP] dial OPENAI-JP (match DomainSuffix/example) x error: i/o timeout',
            level='warning'):
    return json.dumps({'type': level, 'payload': text}).encode()


def frame(data=b'', opcode=1, final=True):
    assert len(data) < 126
    return bytes([opcode | (128 if final else 0), len(data)]) + data


class WireTests(unittest.TestCase):
    def test_target_scope(self):
        self.assertTrue(events._target_failure(warning()))
        self.assertTrue(events._target_failure(warning('[UDP] dial OPENAI-JP x error: EOF', 'error')))
        for raw in (b'invalid', b'[]', warning(level='info'), warning(None),
                    warning('[TCP] dial OPENAI-JP2 x error: i/o timeout'),
                    warning('[TCP] dial Other (OPENAI-JP) x error: i/o timeout'),
                    warning('[TCP] dial OPENAI-JP x error: REJECT'),
                    warning('[TCP] dial OPENAI-JP using OPENAI-JP[REJECT] x error: EOF'),
                    warning('[TCP] dial OPENAI-JP x error: context canceled'),
                    warning('[TCP] dial OPENAI-JP (match example) using OPENAI-JP[REJECT]')):
            self.assertFalse(events._target_failure(raw))

    def test_upgrade_preserves_buffered_frames_and_filters_noise(self):
        # Use socketpair, never the real API or a proxy. Include a message
        # coalesced into the same read as the end of the HTTP handshake.
        key = base64.b64encode(b'x'*16)
        accept = base64.b64encode(hashlib.sha1(key+b'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').digest())
        client = Mock()
        with self.fake_pair(client) as peer:
            peer.sendall(b'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n'
                         b'Connection: Upgrade\r\nSec-WebSocket-Accept: ' + accept + b'\r\n\r\n' +
                         frame(b'bad json') + frame(warning()) + frame(opcode=8))
            with patch.object(events.node_probe, 'UnixHTTP', return_value=client), \
                    patch.object(events.os, 'urandom', return_value=b'x'*16):
                with events._warnings('test') as alerts:
                    self.assertEqual(list(alerts), [None])
        client.close.assert_called_once()

    @staticmethod
    @contextmanager
    def fake_pair(client):
        a, b = socket.socketpair()
        with a, b:
            client.sock = a
            yield b

    def test_fragmented_text_and_masked_pong(self):
        sock = Mock()
        stream = io.BytesIO(frame(b'one', final=False) + frame(b'ping', 9) +
                            frame(b'two', 0) + frame(opcode=8))
        self.assertEqual(list(events._messages(stream, sock)), [b'onetwo'])
        pong, = sock.sendall.call_args.args
        self.assertEqual(pong[:2], bytes((138, 132)))
        self.assertEqual(bytes(a ^ b for a, b in zip(pong[2:6], pong[6:])), b'ping')

    def test_reject_oversized_invalid_and_incomplete_frames(self):
        for data in (b'\x81\x7f' + (events.MAX_MESSAGE+1).to_bytes(8, 'big'),
                     frame(b'bad', 0), b'\x81\x81', b'\x81\x02x'):
            with self.assertRaises((ValueError, EOFError)):
                list(events._messages(io.BytesIO(data), Mock()))

    def test_reconnect_logs_only_transitions_and_no_details(self):
        fail = OSError('private node and socket')
        connect = Mock(side_effect=[fail, fail, self.one_alert()])
        notify, log, stop = Mock(), Mock(), Mock()
        stop.is_set.side_effect = [False, False, False, False, True]
        events._listen('warning', connect, notify, log, stop)
        notify.assert_called_once_with('warning')
        self.assertEqual([c.args[0] for c in stop.wait.call_args_list], [1, 2, 4])
        self.assertEqual([c.args[0] for c in log.call_args_list],
                         ['listener_disconnected', 'listener_connected', 'listener_disconnected'])
        self.assertTrue(all(c.kwargs == {'source': 'warning'} for c in log.call_args_list))

    @staticmethod
    @contextmanager
    def one_alert():
        yield iter([None])

    def test_network_registration_cleanup(self):
        lib = Mock()
        def register(name, fd, flags, token):
            self.assertEqual(name, b'com.apple.system.config.network_change')
            fd._obj.value, token._obj.value = 9, 42
            return 0
        lib.notify_register_file_descriptor.side_effect = register
        with patch.object(events.ctypes, 'CDLL', return_value=lib), \
                patch.object(events.os, 'set_inheritable') as flags, \
                patch.object(events.os, 'read', side_effect=[b'1234', b'']):
            with events._network() as notes:
                self.assertEqual(list(notes), [b'1234'])
        flags.assert_called_once_with(9, False)
        lib.notify_cancel.assert_called_once_with(42)


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.queue = events._Events()
        self.now = 0
        clock = patch.object(events.time, 'monotonic', side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.queue.cv.wait = self.advance

    def advance(self, duration):
        self.assertGreater(duration, 0)
        self.now += duration

    def test_coalesce_storm_and_ignore_own_alerts(self):
        self.queue.finished('healthy')
        self.now = 8
        for _ in range(500):
            self.queue.notify('warning')
        self.assertEqual(self.queue.next(), 'warning')
        self.queue.notify('warning')  # own probe in flight
        self.queue.finished('healthy')
        self.now += 1
        self.queue.notify('warning')  # late dial failure
        self.assertEqual(self.queue.next(), 'timer')
        self.assertEqual(self.now, 38)

    def test_first_warning_after_periodic_success_is_immediate(self):
        self.queue.finished('healthy')
        self.assertEqual(self.queue.next(), 'timer')
        self.queue.finished('healthy')
        self.now += 0.01
        self.queue.notify('warning')
        self.assertEqual(self.queue.next(), 'warning')
        self.assertAlmostEqual(self.now, 30.01)

    def test_network_change_during_recovery_kept_once(self):
        for _ in range(100):
            self.queue.notify('network')
        self.queue.finished('local_offline')
        self.assertEqual(self.queue.next(), 'network')
        self.assertLess(self.now, 1)
        self.queue.finished('local_offline')
        self.queue.notify('warning')
        self.assertEqual(self.queue.next(), 'timer')
        self.assertAlmostEqual(self.now, 5.3)

    def test_network_burst_during_checks_cannot_cause_back_to_back_rounds(self):
        for _ in range(3):
            self.queue.notify('network')
            self.queue.finished('healthy')
            self.assertEqual(self.queue.next(), 'network')
        self.assertEqual(self.now, 6)

    def test_blocked_ignores_warnings_timer_still_runs(self):
        self.queue.finished('blocked')
        self.now = 10
        self.queue.notify('warning')
        self.assertEqual(self.queue.next(), 'timer')
        self.assertEqual(self.now, 30)

    def test_monitor_calls_check_on_main_thread_and_propagates_stop(self):
        class Stop(BaseException):
            pass
        reasons = []
        def check(reason):
            self.assertIs(threading.current_thread(), threading.main_thread())
            reasons.append(reason)
            if len(reasons) == 3:
                raise Stop
            return 'local_offline' if len(reasons) == 1 else 'healthy'
        with patch.object(events, '_Events', return_value=self.queue), \
                patch.object(events.threading.Thread, 'start') as start, self.assertRaises(Stop):
            events.monitor(check, Mock(), Mock())
        self.assertEqual(start.call_count, 2)
        self.assertEqual(reasons, ['startup', 'timer', 'timer'])
        self.assertEqual(self.now, 35)


if __name__ == '__main__':
    unittest.main()
