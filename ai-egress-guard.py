#!/usr/bin/env python3
"""Event-driven OpenAI Japan egress guard."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
import fcntl
import json
import math
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import tempfile
import time
from urllib.parse import quote

import local_network
import node_probe

GROUP = 'OPENAI-JP'
REJECT = 'REJECT'
TRACE = 'https://chatgpt.com/cdn-cgi/trace'
URL = 'https://chatgpt.com/backend-api/me'
PROXY = 'http://127.0.0.1:7897'
COOLDOWN = 120
STATE_VERSION = 4


def numeric(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


class ControlError(Exception):
    pass


class SelectionChanged(Exception):
    pass


class Interrupted(BaseException):
    # Signal cancellation must cross broad Exception handlers in probe libraries.
    pass


def load(path):
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def atomic(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, prefix=path.name+'.', delete=False) as f:
            name = f.name
            json.dump(value, f, ensure_ascii=False)
            f.write('\n')
        os.replace(name, path)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)


class Guard:
    def __init__(self, home=None):
        self.home = Path(home or Path.home())
        self.root = self.home / '.dsh/state'
        self.root.mkdir(parents=True, exist_ok=True)
        self.policy_path = self.root / 'ai-egress-jp.json'
        self.members = {}
        self.state_path = self.root / 'ai-egress.json'
        self.log_path = self.home / 'Library/Logs/ai-egress-guard.log'
        self.sock = None
        self.http = {}
        self.expected = ''
        self.reason = 'manual'
        self.blocked_at = None

    @contextmanager
    def lock(self, name, blocking=False, shared=False):
        with (self.root / name).open('a') as f:
            try:
                fcntl.flock(f, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | (0 if blocking else fcntl.LOCK_NB))
            except BlockingIOError:
                yield False
                return
            try:
                yield True
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def run(self, args, timeout=10):
        try:
            return subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired):
            return subprocess.CompletedProcess(args, 1, '', '')

    def api(self, path, body=None, timeout=3, delete=False):
        if not self.sock:
            self.sock = node_probe.production_socket()
        args = ['curl', '-q', '-fsS', '--connect-timeout', '1', '-m', str(timeout),
                '--noproxy', '*', '--unix-socket', self.sock,
                '-H', 'Authorization: Bearer ' + os.environ.get('CLASH_API_SECRET', 'set-your-secret')]
        if delete:
            args += ['-X', 'DELETE']
        elif body is not None:
            args += ['-X', 'PUT', '-H', 'Content-Type: application/json', '--data-binary', json.dumps(body)]
        result = self.run(args + ['http://localhost/' + path], timeout+1)
        if result.returncode:
            raise ControlError('Clash request failed')
        if delete or body is not None:
            return {}
        try:
            return json.loads(result.stdout)
        except ValueError as e:
            raise ControlError('Invalid Clash response') from e

    def traffic(self, kind, quality, sizes):
        """Best-effort, process-safe append; telemetry must not affect the guard."""
        try:
            record = dict(timestamp=time.time(), kind=kind, quality=quality, bytes=sizes)
            data = (json.dumps(record, separators=(',', ':')) + '\n').encode('utf-8')
            fd = os.open(self.root / 'ai-egress-traffic-live.jsonl',
                         os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                    return
                # Contention must never stall the guard; dropping telemetry is
                # preferable to delaying a probe or the recovery loop.
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    while data:
                        written = os.write(fd, data)
                        if written <= 0:
                            break
                        data = data[written:]
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
        except Exception:
            pass

    def probe(self):
        # The system curl reports size_request=0 even when HTTPS request headers
        # were sent, and size_header includes the local proxy's CONNECT response.
        # Neither is a reliable target-HTTP header count; leave both unknown.
        # Body counters exclude headers; a successful bodyless GET uploads zero.
        fmt = '%{http_code}\n%{size_request}\n%{size_upload}\n%{size_header}\n%{size_download}'
        sizes = dict(request_headers=None, upload_body=None, response_headers=None, download_body=None)
        r = None
        try:
            r = self.run(['curl', '-q', '-sS', '--connect-timeout', '3', '-m', '6',
                          '-x', PROXY, '--noproxy', '', '-o', '/dev/null', '-w', fmt, URL], 7)
            parts = r.stdout.splitlines()
            code = parts[0] if parts else ''
            values = []
            for value in parts[1:5]:
                values.append(int(value) if re.fullmatch(r'[0-9]{1,18}', value) else None)
            values += [None] * (4 - len(values))
            _, upload, _, download = values
            # On failure curl can report zero even when the transfer is unknown.
            def observed(value):
                return value if value is not None and (not r.returncode or value > 0) else None
            sizes['upload_body'] = observed(upload)
            sizes['download_body'] = observed(download)
            quality = ('measured' if not r.returncode and all(v is not None for v in sizes.values())
                       else 'partial' if any(v is not None for v in sizes.values()) else 'unknown')
            self.traffic('production_http', quality, sizes)
            self.http = self.http_result('endpoint', r.returncode, code)
            return r.returncode == 0 and code in ('200', '401')
        except BaseException:
            self.traffic('production_http', 'unknown', sizes)
            raise

    def trace(self):
        # Never persist trace bodies (they contain the public address).
        result = self.run(['curl', '-q', '-sS', '--connect-timeout', '3', '-m', '6',
                           '-x', PROXY, '--noproxy', '', '--max-filesize', '16384',
                           '-w', '\n%{http_code}', TRACE], 7)
        body, _, code = result.stdout.rpartition('\n')
        size = len(body.encode()) if not result.returncode else None
        self.traffic('production_http', 'partial' if size is not None else 'unknown',
                     dict(request_headers=None, upload_body=None, response_headers=None, download_body=size))
        self.http = self.http_result('region', result.returncode, code)
        if not result.returncode and code == '200':
            return node_probe.parse_country(200, body.encode())
        return None

    def local_offline(self):
        # Consult both stacks, not just Wi-Fi. Unknown formats/errors must not
        # suppress recovery. This is not evidence of Internet or JP access.
        r = self.run(['/usr/sbin/scutil', '--nwi'], 2)
        if r.returncode:
            return False
        flags = re.findall(r'^\s*REACH : flags (0x[0-9a-fA-F]+)\b', r.stdout, re.M)
        return (r.stdout.strip() == 'No network information' or
                (len(flags) == 2 and all(int(f, 16) == 0 for f in flags)))

    def monitor(self):
        import guard_events
        guard_events.monitor(lambda reason: self.check(reason=reason),
                             node_probe.production_socket, self.log)

    @staticmethod
    def http_result(stage, rc, code):
        return dict(stage=stage, curl=rc, http=int(code) if re.fullmatch('[0-9]{3}', code) else None)

    def internet(self):
        return local_network.online(self.run, self.log)

    def production(self, readonly=False):
        # Retry immediately alongside the two direct checks. A confirmed region
        # violation must be blocked before waiting for any network diagnosis.
        with ThreadPoolExecutor(max_workers=1) as pool:
            online = None
            for attempt in (1, 2):
                started = time.monotonic()
                self.http = {}
                country = self.trace()
                foreign = bool(country and country != 'JP')
                ok = country == 'JP' and self.probe()
                self.assert_selection()
                if not ok or attempt == 2 or self.reason != 'timer':
                    self.log('production', trigger=self.reason, slot=self.slot(self.expected), attempt=attempt,
                             result='ok' if ok else 'non_jp' if foreign else 'failed',
                             elapsed_ms=round((time.monotonic()-started)*1000), **self.http)
                if ok:
                    return 'healthy'
                if foreign or attempt == 2:
                    if readonly:
                        return 'probe_failed'
                    self.block()
                    connected = online.result() if online else self.internet()
                    if not connected or self.local_offline():
                        return 'local_offline'
                    return 'probe_failed'
                if not readonly:
                    online = pool.submit(self.internet)
                self.assert_selection()

    def group(self):
        data = self.api('proxies/' + GROUP)
        if (not isinstance(data, dict) or data.get('type') != 'Selector'
                or not isinstance(data.get('now'), str) or not data['now']
                or not isinstance(data.get('all'), list) or REJECT not in data['all']):
            raise ControlError('Invalid Japan selector')
        return data

    def assert_selection(self):
        group = self.group()
        if group['now'] != self.expected:
            raise SelectionChanged()
        return group

    def inventory(self, group):
        # Local exact pins intersected with the live selector and unique provider
        # membership. A new name, even a Japanese one, cannot admit itself.
        policy = load(self.policy_path)
        if not 1 <= len(policy) <= 7:
            return {}
        providers, sources = node_probe.provider_inventory(self.api('providers/proxies'))
        return {n: source for n, source in policy.items()
                if isinstance(source, str) and source.startswith('AI-SUB-')
                and ('日本' in n or 'Japan' in n) and '🇯🇵' in n
                and group['all'].count(n) == 1 and sources.get(n) == [source]
                and providers[source].get('vehicleType') in ('HTTP', 'File')}

    def provider_of(self, node):
        return self.members.get(node)

    def slot(self, node):
        return list(self.members).index(node)+1 if node in self.members else None

    def probe_region(self, node):
        started = time.monotonic()
        try:
            result = node_probe.probe_node(self.provider_of(node), node)
            country = result.get('country')
            reachable = result.get('reachable') is True
            status = result.get('openai_status')
            if country == 'JP':
                reason = 'ok' if reachable else 'endpoint_failed'
            elif country:
                reason = 'non_jp'
            elif result.get('region_error'):
                reason = 'region_failed'
            elif result.get('reason') == 'unsupported mihomo version':
                reason = 'unsupported_version'
            else:
                reason = 'setup_failed'
        except Exception:
            country, reachable, status, reason = None, False, None, 'probe_error'
        self.log('candidate', slot=self.slot(node), result=reason,
                 http=status if type(status) is int else None,
                 elapsed_ms=round((time.monotonic()-started)*1000))
        return country, reachable

    def log(self, event, **fields):
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open('a') as f:
                print(time.strftime('%Y-%m-%d %H:%M:%S'), event, '｜',
                      json.dumps(fields, ensure_ascii=False), file=f)
        except OSError:
            pass

    def record(self, status, **fields):
        old = load(self.state_path)
        now = time.time()
        success = now if status == 'healthy' else old.get('success_at', 0)
        atomic(self.state_path, dict(version=STATE_VERSION, status=status, node=self.expected,
                                     checked_at=now, success_at=success, **fields))
        if (old.get('status'), old.get('node')) != (status, self.expected):
            self.log(status, slot=self.slot(self.expected), trigger=self.reason)
        return status

    def select(self, target):
        if target != REJECT:
            live = self.inventory(self.assert_selection())
            if target not in live or live[target] != self.provider_of(target):
                return False
        self.assert_selection()
        self.api('proxies/' + GROUP, {'name': target})
        self.expected = target
        self.assert_selection()
        if target == REJECT and self.blocked_at is None:
            self.blocked_at = time.monotonic()
            self.log('reject', trigger=self.reason)
        return True

    def block(self):
        if self.expected != REJECT:
            self.select(REJECT)
        self.assert_selection()
        # Changing a selector does not necessarily terminate existing streams.
        def streams():
            data = self.api('connections')
            if not isinstance(data, dict) or 'connections' not in data:
                raise ControlError('Invalid connections response')
            return {c['id'] for c in data['connections'] or []
                    if isinstance(c, dict) and isinstance(c.get('chains'), list) and GROUP in c['chains']
                    and isinstance(c.get('id'), str) and re.fullmatch('[a-zA-Z0-9_-]+', c['id'])}

        failed = set()
        for ident in streams():
            self.assert_selection()
            try:
                self.api('connections/' + quote(ident, safe=''), delete=True)
            except ControlError:
                failed.add(ident)
        # A 404 on a stream already gone is harmless; a surviving stream isn't.
        if failed and failed.intersection(streams()):
            raise ControlError('Failed to close old OpenAI streams')

    def offline(self, resume, readonly=False):
        if not readonly and self.expected != REJECT:
            self.block()
        self.assert_selection()
        # This is a hint, never a pass. Revalidate membership and both probes.
        return self.record('local_offline', resume=resume if isinstance(resume, str) else None)

    def since_block(self):
        if self.blocked_at is not None:
            return round((time.monotonic()-self.blocked_at)*1000)

    def try_candidate(self, node, proof, resume):
        self.assert_selection()
        if self.local_offline():
            return self.offline(resume)
        country, reachable = proof
        if country != 'JP' or reachable is not True or not self.select(node):
            return None
        self.log('promoted', slot=self.slot(node), since_reject_ms=self.since_block())
        result = self.production()
        self.assert_selection()
        if result == 'healthy':
            self.log('recovered', slot=self.slot(node), since_reject_ms=self.since_block())
            return self.record('healthy')
        if result == 'local_offline':
            return self.offline(node)
        # production() has already re-blocked and drained the failed promotion.
        return None

    def recover(self, origin, resume=None):
        self.record('scanning')
        if self.local_offline():
            return self.offline(resume or origin)
        if isinstance(resume, str) and resume in self.members:
            status = self.try_candidate(resume, self.probe_region(resume), resume)
            if status:
                return status
        # Workers have no authority to select a node. Promote in completion
        # order, without waiting for slower checks or preferring a provider.
        candidates = [n for n in self.members if n not in (origin, resume)]
        if candidates:
            self.log('race', count=len(candidates))
            with ThreadPoolExecutor(max_workers=len(candidates)) as pool:
                pending = {pool.submit(self.probe_region, n): n for n in candidates}
                for job in as_completed(pending):
                    status = self.try_candidate(pending[job], job.result(), resume or origin)
                    if status:
                        return status
        self.assert_selection()
        if self.local_offline() or (self.members and not self.internet()):
            return self.offline(resume or origin)
        return self.record('blocked', retry_at=time.time()+COOLDOWN)

    def check(self, readonly=False, reason='manual'):
        with self.lock('ai-egress.lock') as acquired:
            if not acquired:
                return
            # A long-lived daemon must not use a previous invocation's socket,
            # selector expectation or membership after a controller restart.
            self.blocked_at = None
            self.sock, self.expected, self.members, self.reason = None, '', {}, reason
            try:
                group = self.group()
                self.expected = origin = group['now']
                old = load(self.state_path)
                resume = old.get('resume') if origin == REJECT else origin
                if self.local_offline():
                    return self.offline(resume, readonly)
                self.members = self.inventory(group)
                if origin in self.members:
                    status = self.production(readonly)
                    self.assert_selection()
                    if status == 'local_offline':
                        return self.offline(origin)
                    if status == 'healthy' or readonly:
                        return self.record(status)
                    return self.recover(origin)
                self.assert_selection()
                if readonly:
                    if origin != REJECT:
                        return self.record('probe_failed')
                    if old.get('status') == 'local_offline':
                        return self.offline(resume, True)
                    return self.record('blocked', retry_at=old.get('retry_at', 0))
                retry = old.get('retry_at')
                if (origin == REJECT and old.get('version') == STATE_VERSION
                        and numeric(retry) and 0 < retry-time.time() <= COOLDOWN):
                    return self.record('blocked', retry_at=retry)
                self.block()
                if self.members and not self.internet():
                    return self.offline(resume)
                return self.recover(origin, resume if origin == REJECT else None)
            except SelectionChanged:
                return self.record('selection_changed')
            except (ControlError, node_probe.ProbeError, Interrupted) as exc:
                if not readonly and self.expected:
                    try:
                        self.block()
                    except (SelectionChanged, ControlError, node_probe.ProbeError):
                        pass
                if isinstance(exc, Interrupted):
                    self.record('interrupted')
                    raise
                return self.record('control_error')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=['check', 'monitor'], nargs='?', default='check')
    parser.add_argument('--check-only', action='store_true')
    args = parser.parse_args()
    def interrupt(*_):
        raise Interrupted()
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, interrupt)
    guard = Guard()
    try:
        if args.mode == 'monitor' and not args.check_only:
            guard.monitor()
        else:
            guard.check(readonly=args.check_only)
    except Interrupted:
        pass


if __name__ == '__main__':
    main()
