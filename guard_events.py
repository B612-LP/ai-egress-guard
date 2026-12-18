"""Local hints wake a single production checker. No event can select a proxy."""
import base64
from contextlib import contextmanager
import ctypes
import hashlib
import http.client
import json
import os
import re
import threading
import time

import node_probe


INTERVAL = 30
OFFLINE_INTERVAL = 5
MAX_MESSAGE = 65536


def _target_failure(message):
    # Match the route, not an arbitrary mention in a destination or error.
    try:
        item = json.loads(message)
    except (ValueError, RecursionError):
        return False
    if not isinstance(item, dict) or item.get('type') not in ('warning', 'error'):
        return False
    text = item.get('payload')
    if not isinstance(text, str) or not re.match(r'^\[(TCP|UDP)\] dial OPENAI-JP ', text):
        return False
    _, _, error = text.partition(' error: ')
    return bool(error and not re.search(r'\breject(?:ed)?\b|context cancel(?:l)?ed', text, re.I))


def _messages(stream, sock):
    """Bounded, uncompressed server frames; only ping needs a client reply."""
    def read(n):
        data = stream.read(n)
        if len(data) != n:
            raise EOFError
        return data

    pending = None
    while True:
        flags, size = read(2)
        opcode = flags & 15
        final = flags & 128
        if flags & 112 or size & 128 or (opcode >= 8 and (not final or size > 125)):
            raise ValueError
        if size >= 126:
            size = int.from_bytes(read(2 if size == 126 else 8), 'big')
        if size > MAX_MESSAGE:
            raise ValueError
        data = read(size)
        if opcode == 8:
            return
        if opcode == 9:
            mask = os.urandom(4)
            sock.sendall(bytes((138, 128 | size)) + mask +
                         bytes(b ^ mask[i % 4] for i, b in enumerate(data)))
            continue
        if opcode == 10:
            continue
        if opcode in (1, 2) and pending is None:
            pending = bytearray()
        elif opcode != 0 or pending is None:
            raise ValueError
        pending.extend(data)
        if len(pending) > MAX_MESSAGE:
            raise ValueError
        if final:
            yield pending
            pending = None


@contextmanager
def _warnings(path):
    # The ordinary /logs stream can withhold HTTP headers until the first
    # warning. Upgrade instead so connection health is observable even idle.
    key = base64.b64encode(os.urandom(16)).decode('ascii')
    expected = hashlib.sha1((key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()
    client = node_probe.UnixHTTP(path)
    try:
        client.request('GET', '/logs?level=warning', headers={
            'Authorization': 'Bearer ' + os.environ.get('CLASH_API_SECRET', 'set-your-secret'),
            'Connection': 'Upgrade', 'Upgrade': 'websocket', 'Sec-WebSocket-Version': '13',
            'Sec-WebSocket-Key': key})
        # Keep the underlying socket for masked pongs. Read from fp so bytes
        # buffered with the HTTP upgrade are not lost.
        with http.client.HTTPResponse(client.sock) as response:
            response.begin()
            if (response.status != 101 or response.getheader('Upgrade', '').lower() != 'websocket'
                    or response.getheader('Sec-WebSocket-Accept') != base64.b64encode(expected).decode()):
                raise OSError
            client.sock.settimeout(None)
            yield (None for msg in _messages(response.fp, client.sock) if _target_failure(msg))
    finally:
        client.close()


@contextmanager
def _network():
    lib = ctypes.CDLL(None)
    fd, token = ctypes.c_int(-1), ctypes.c_int()
    if lib.notify_register_file_descriptor(b'com.apple.system.config.network_change',
                                           ctypes.byref(fd), 0, ctypes.byref(token)):
        raise OSError
    try:
        os.set_inheritable(fd.value, False)
        yield iter(lambda: os.read(fd.value, 4096), b'')
    finally:
        lib.notify_cancel(token.value)  # libnotify also releases this private fd


def _listen(source, connect, notify, log, stop):
    connected = None
    delay = 1

    def status(up):
        nonlocal connected
        if connected != up:
            connected = up
            log('listener_connected' if up else 'listener_disconnected', source=source)

    while not stop.is_set():
        start = time.monotonic()
        try:
            with connect() as hints:
                status(True)
                for _ in hints:
                    if stop.is_set():
                        return
                    notify(source)
        except Exception:
            # Never forward log payloads, headers, socket paths or exceptions.
            pass
        status(False)
        if time.monotonic() - start >= INTERVAL:
            delay = 1
        stop.wait(delay)
        delay = min(delay * 2, INTERVAL)


class _Events:
    """Constant-size coalescing queue. Only the main thread calls check()."""
    def __init__(self):
        self.cv = threading.Condition()
        self.timer = 0
        self.warning = False
        self.accept_warning = float('inf')
        self.warning_check = False
        self.network = None
        self.accept_network = 0

    def notify(self, source):
        with self.cv:
            now = time.monotonic()
            if source == 'network':
                # Keep a link change even during recovery. Give interfaces a
                # moment to settle, but a burst never pushes the deadline out.
                if self.network is not None:
                    return
                self.network = max(self.accept_network, now + 0.3)
            elif now >= self.accept_warning and not self.warning:
                self.warning = True
            else:
                return
            self.cv.notify()

    def finished(self, state):
        with self.cv:
            now = time.monotonic()
            offline = state == 'local_offline'
            self.timer = now + (OFFLINE_INTERVAL if offline else INTERVAL)
            # Rate-limit repeated warnings, not the first warning after an
            # ordinary healthy timer check. A late dial error can at most
            # trigger one extra verification, never a direct switch.
            self.accept_warning = now + (5 if self.warning_check else 0)
            if offline or state == 'blocked':
                self.accept_warning = float('inf')
            self.accept_network = now + (0 if offline else 2)
            if self.network is not None:
                self.network = max(self.network, self.accept_network)

    def next(self):
        with self.cv:
            while True:
                now = time.monotonic()
                if self.network is not None and now >= self.network:
                    reason = 'network'
                elif now >= self.timer:
                    reason = 'timer'
                elif self.warning:
                    reason = 'warning'
                else:
                    wake = min(self.timer, self.network) if self.network is not None else self.timer
                    self.cv.wait(wake - now)
                    continue
                self.network = None
                self.warning = False
                self.warning_check = reason == 'warning'
                self.accept_warning = float('inf')  # mute while checking and switching
                return reason


def monitor(check, socket_path, log):
    """Run until the caller interrupts; listeners never own the guard lock."""
    events = _Events()
    stop = threading.Event()
    try:
        for source, connect in [('network', _network), ('warning', lambda: _warnings(socket_path()))]:
            worker = threading.Thread(target=_listen, daemon=True, name='egress-' + source,
                                      args=(source, connect, events.notify, log, stop))
            worker.start()
        reason = 'startup'
        while True:
            events.finished(check(reason))
            reason = events.next()
    finally:
        stop.set()
