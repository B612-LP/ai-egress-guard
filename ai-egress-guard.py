#!/usr/bin/env python3
"""GPT egress check + independent read-only standby scout. Standard library only."""
import argparse
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
import fcntl
import glob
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

import node_probe

GROUP = 'OPENAI-JP'
REJECT = 'REJECT'
TRACE = 'https://chatgpt.com/cdn-cgi/trace'
URL = 'https://chatgpt.com/backend-api/me'
PROXY = 'http://127.0.0.1:7897'
TTL = 1800
REFRESH = 900
COOLDOWN = 120
CACHE_VERSION = 4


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
        self.cache_path = self.root / 'ai-egress-standbys.json'
        self.policy_path = self.root / 'ai-egress-jp.json'
        self.members = {}
        self.state_path = self.root / 'ai-egress.json'
        self.log_path = self.home / 'Library/Logs/ai-egress-guard.log'
        sockets = glob.glob('/var/folders/*/*/T/verge-mihomo.sock')
        self.sock = sockets[0] if sockets else ''
        self.expected = ''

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
            raise ControlError('Clash socket missing')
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

    def wait_network_change(self):
        # Only launchd waits. No guard lock held. A missed notification or
        # unavailable notifyd must not stall recovery or cause a spin loop.
        try:
            event = subprocess.run(['/usr/bin/notifyutil', '-1', 'com.apple.system.config.network_change'],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
            if event.returncode:
                time.sleep(5)
        except subprocess.TimeoutExpired:
            pass
        except OSError:
            time.sleep(5)

    def monitor(self):
        while self.check() == 'local_offline':
            self.wait_network_change()

    def production_ok(self):
        for attempt in range(2):
            country = self.trace()
            if country and country != 'JP':
                return False
            if country == 'JP' and self.probe():
                return True
            if not attempt:
                time.sleep(2)
                self.assert_selection()
        return False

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

    def probe_region(self, node):
        """Isolated real-egress probe for one node. Returns (country|None, reachable).

        Never touches the production group; the probe runs through a short-lived
        second mihomo core configured from the provider's own node definition.
        ``reachable`` is True/False when the OpenAI endpoint was tested through the
        node, and None when the probe deliberately did not test it (unknown location never
        authorizes promotion). Failures of every kind are reported as
        (None, False) so nothing is promoted on incomplete evidence.
        """
        provider = self.provider_of(node)
        if not provider:
            return None, False
        try:
            result = node_probe.probe_node(provider, node)
        except Interrupted:
            raise
        except Exception as e:  # probe must never crash the scout
            self.log('region_probe_error', node=node, error=type(e).__name__)
            return None, False
        country = result.get('country')
        country = country if isinstance(country, str) and len(country) == 2 else None
        reachable = result.get('reachable')
        # Keep "not tested" (None) distinct from "tested and failed" (False);
        # only an explicit True may promote a node.
        reachable = reachable if isinstance(reachable, bool) else None
        return (country.upper() if country else None), reachable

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
        atomic(self.state_path, dict(version=CACHE_VERSION, status=status, node=self.expected,
                                     checked_at=now, success_at=success, **fields))
        if (old.get('status'), old.get('node')) != (status, self.expected):
            self.log(status, node=self.expected)

    def standbys(self, cache):
        if cache.get('version') != CACHE_VERSION or not isinstance(cache.get('candidates'), list):
            return []
        now = time.time()
        valid = []
        for entry in cache['candidates']:
            if not isinstance(entry, dict):
                continue
            n, ts = entry.get('node'), entry.get('success_at')
            if (isinstance(n, str) and n in self.members and n != self.expected and n not in valid
                    and entry.get('provider') == self.members[n] and numeric(ts) and 0 <= now-ts < TTL):
                valid.append(n)
        return valid[:2]

    def verified(self, node):
        country, reachable = self.probe_region(node)
        self.assert_selection()
        return country == 'JP' and reachable is True

    def scout(self, force=False):
        # Never hold the production lock across isolated network checks.
        with self.lock('ai-egress-scout.lock') as acquired:
            if not acquired:
                return
            try:
                group = self.group()
                self.expected = group['now']
                if self.expected == REJECT:
                    return
                cache = load(self.cache_path)
                due = cache.get('next_refresh')
                if (not force and cache.get('version') == CACHE_VERSION
                        and cache.get('primary') == self.expected and numeric(due)
                        and 0 < due-time.time() <= REFRESH):
                    return
                self.members = self.inventory(group)
                if self.expected not in self.members:
                    return
                own = self.members[self.expected]
                warm = self.standbys(cache)
                pool = list(dict.fromkeys(warm + [n for n in self.members if n != self.expected]))
                pool.sort(key=lambda n: self.members[n] == own)
                chosen, used, tried = [], set(), set()
                # One per provider first; only spend a second slot on the same
                # provider once the other has no viable standby.
                for fill in (False, True):
                    for n in pool:
                        if len(chosen) == 2:
                            break
                        source = self.members[n]
                        if n in tried or (not fill and source in used):
                            continue
                        if self.local_offline():
                            return
                        tried.add(n)
                        if self.verified(n):
                            chosen.append(dict(node=n, provider=source, success_at=time.time()))
                            used.add(source)
                with self.lock('ai-egress.lock') as idle:
                    if not idle or self.inventory(self.assert_selection()) != self.members:
                        return
                    now = time.time()
                    atomic(self.cache_path, dict(version=CACHE_VERSION, primary=self.expected,
                           candidates=chosen, checked_at=now, next_refresh=now+REFRESH,
                           status='ready' if len(chosen) == 2 else 'insufficient'))
                    self.log('standbys_refreshed', count=len(chosen), scanned=len(tried))
            except (ControlError, node_probe.ProbeError, SelectionChanged, Interrupted):
                return

    def select(self, target):
        if target != REJECT:
            live = self.inventory(self.assert_selection())
            if target not in live or live[target] != self.provider_of(target):
                return False
        self.assert_selection()
        self.api('proxies/' + GROUP, {'name': target})
        self.expected = target
        self.assert_selection()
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

    def recovery_candidates(self, origin, pool):
        warm = [n for n in self.standbys(load(self.cache_path)) if n != origin]
        own = self.provider_of(origin)
        warm.sort(key=lambda n: self.members[n] == own)
        # Workers only probe. Selection checks and all production I/O stay on
        # the caller thread, including when the other probe is still running.
        pending = {n: pool.submit(self.probe_region, n) for n in warm}
        while pending:
            wait(pending.values(), return_when=FIRST_COMPLETED)
            first = next(iter(pending))
            if (len(pending) == 2 and not pending[first].done()
                    and self.members[first] != own and self.members[warm[1]] == own):
                # Prefer a near-tie across providers, never a whole slow timeout.
                wait([pending[first]], timeout=0.25)
            n = next(n for n, job in pending.items() if job.done())
            country, reachable = pending.pop(n).result()
            self.assert_selection()
            yield n, country == 'JP' and reachable is True
        cold = [n for n in self.members if n != origin and n not in warm]
        for n in sorted(cold, key=lambda n: self.members[n] == own):
            yield n, None  # verify cold candidates lazily after the offline check

    def recover(self, origin):
        previous = load(self.state_path)
        retry = previous.get('retry_at')
        if (origin == REJECT and previous.get('version') == CACHE_VERSION
                and numeric(retry) and 0 < retry-time.time() <= COOLDOWN):
            self.record('blocked', retry_at=retry)
            return
        self.record('scanning')
        if self.local_offline():
            self.assert_selection()
            self.record('local_offline')
            return 'local_offline'
        with ThreadPoolExecutor(max_workers=2) as pool:
            for n, valid in self.recovery_candidates(origin, pool):
                if self.local_offline():
                    self.assert_selection()
                    self.record('local_offline')
                    return 'local_offline'
                if valid is None:
                    valid = self.verified(n)
                if not valid or not self.select(n):
                    continue
                if self.production_ok():
                    self.assert_selection()
                    self.record('healthy')
                    self.log('recovered', node=n)
                    return
                self.block()
        self.assert_selection()
        if self.local_offline():
            self.record('local_offline')
            return 'local_offline'
        self.record('blocked', retry_at=time.time()+COOLDOWN)

    def check(self, readonly=False):
        with self.lock('ai-egress.lock') as acquired:
            if not acquired:
                return
            try:
                group = self.group()
                self.expected = origin = group['now']
                if self.local_offline():
                    if not readonly:
                        self.block()
                    self.assert_selection()
                    # Replacing the state also discards any old retry_at.
                    self.record('local_offline')
                    return 'local_offline'
                self.members = self.inventory(group)
                if origin in self.members and self.production_ok():
                    self.assert_selection()
                    self.record('healthy')
                    return
                self.assert_selection()
                if readonly:
                    if origin != REJECT:
                        self.record('probe_failed')
                    else:
                        self.record('blocked', retry_at=load(self.state_path).get('retry_at', 0))
                    return
                self.block()
                return self.recover(origin)
            except SelectionChanged:
                self.record('selection_changed')
            except (ControlError, node_probe.ProbeError, Interrupted) as exc:
                if not readonly and self.expected:
                    try:
                        self.block()
                    except (SelectionChanged, ControlError):
                        pass
                self.record('interrupted' if isinstance(exc, Interrupted) else 'control_error')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=['check', 'scout', 'monitor'], nargs='?', default='check')
    parser.add_argument('--check-only', action='store_true')
    parser.add_argument('--force', action='store_true', help='Refresh scout immediately (never selects nodes)')
    args = parser.parse_args()
    def interrupt(*_):
        raise Interrupted()
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, interrupt)
    guard = Guard()
    if args.mode == 'scout':
        guard.scout(force=args.force)
    elif args.mode == 'monitor' and not args.check_only:
        guard.monitor()
    else:
        guard.check(readonly=args.check_only)


if __name__ == '__main__':
    main()
