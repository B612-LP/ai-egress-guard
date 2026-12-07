#!/usr/bin/env python3
"""GPT egress check + independent read-only standby scout. Standard library only."""
import argparse
from contextlib import contextmanager, ExitStack
import dataclasses
import fcntl
import glob
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import tempfile
import threading
import time
from urllib.parse import quote

import region

GROUP = 'AI-AUTO'
URL = 'https://chatgpt.com/backend-api/me'
PROXY = 'http://127.0.0.1:7897'
# Keep a standby usable across one delayed five-minute refresh.
TTL = 600
REFRESH = 300
NEW_CANDIDATE_LIMIT = 4
COOLDOWN = 120
SCOUT_LABEL = 'com.b612.ai-egress-scout'
CACHE_VERSION = 3
BACKGROUND_CONCURRENCY = 2
RECOVERY_CONCURRENCY = 6
STANDBY_RETRY_DELAY = 2
REGION_TTL = 6 * 60 * 60  # Suggested default; a JP record older than this is not a safe candidate.
REGION_FILE = 'ai-egress-regions.json'
CENSUS_LIMIT = 4  # Region re-observations per scout round (independent of new-candidate budget)


def subscriptions(path):
    """Explicit exact node-to-subscription mapping; never infer from names."""
    value = load(path)
    return {node: source for node, source in value.items()
            if isinstance(node, str) and node and isinstance(source, str) and source.strip()}


def numeric(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def valid_delay(value):
    return numeric(value) and value >= 0


class ControlError(Exception):
    pass


class SelectionChanged(Exception):
    pass


class ContextChanged(Exception):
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
        # Region observations are kept apart from the standby cache: they are
        # slower, survive standby churn, and gate which nodes may be selected.
        self.region_path = self.root / REGION_FILE
        self._regions = None
        # Independent of cache epochs: network/profile changes must not reset limits.
        self.budget_path = self.root / 'ai-egress-scout-budget.json'
        self.subscriptions_path = self.root / 'ai-egress-subscriptions.json'
        self.state_path = self.root / 'ai-egress.json'
        self.log_path = self.home / 'Library/Logs/ai-egress-guard.log'
        sockets = glob.glob('/var/folders/*/*/T/verge-mihomo.sock')
        self.sock = sockets[0] if sockets else ''
        self.origin = self.last = ''
        self.inflight = ''
        self.restore_needed = False
        self.epoch = ''
        self.members = []
        self.recovery_scan_stop = None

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

    def api(self, path, body=None, timeout=3):
        if not self.sock:
            raise ControlError('Clash socket missing')
        args = ['curl', '-q', '-fsS', '--connect-timeout', '1', '-m', str(timeout),
                '--noproxy', '*', '--unix-socket', self.sock,
                '-H', 'Authorization: Bearer ' + os.environ.get('CLASH_API_SECRET', 'set-your-secret')]
        if body is not None:
            args += ['-X', 'PUT', '-H', 'Content-Type: application/json', '--data-binary', json.dumps(body)]
        result = self.run(args + ['http://localhost/' + path], timeout+1)
        if result.returncode:
            raise ControlError('Clash request failed')
        if body is not None:
            return {}
        try:
            return json.loads(result.stdout)
        except ValueError as e:
            raise ControlError('Invalid Clash response') from e

    def group(self):
        data = self.api('proxies/' + quote(GROUP, safe=''))
        if not isinstance(data, dict) or not data.get('now') or not isinstance(data.get('all'), list):
            raise ControlError('AI-AUTO missing selection/members')
        return data

    def current(self):
        return self.group()['now']

    def network_identity(self):
        # Includes active IP/interface topology and default gateway, but no probe history.
        nwi = self.run(['/usr/sbin/scutil', '--nwi'], 2)
        route = self.run(['/sbin/route', '-n', 'get', 'default'], 2)
        if nwi.returncode or route.returncode:
            raise ContextChanged('Cannot determine network identity')
        stable_route = '\n'.join(x.strip() for x in route.stdout.splitlines()
                                 if x.strip().startswith(('gateway:', 'interface:')))
        # Wake timestamp invalidates even a short sleep on an unchanged network.
        wake = self.run(['/usr/sbin/sysctl', '-n', 'kern.waketime'], 2)
        return [nwi.stdout.strip(), stable_route, wake.stdout.strip() if not wake.returncode else '']

    def context(self):
        group = self.group()
        cfg = self.home / 'Library/Application Support/io.github.clash-verge-rev.clash-verge-rev'
        try:
            text = (cfg/'profiles.yaml').read_text()
            match = re.search(r'^current:\s*[\"\']?([^\s\"\']+)', text, re.M)
            profile = match.group(1) if match else 'unknown'
            p = cfg/'profiles'/(profile + '.yaml')
            stamp = [p.stat().st_mtime_ns, p.stat().st_size] if p.exists() else []
        except OSError:
            profile, stamp = 'unknown', []
        members = list(dict.fromkeys(n for n in group['all'] if isinstance(n, str)
                                     and n not in ('DIRECT', 'REJECT', 'GLOBAL', GROUP)))
        value = [self.network_identity(), profile, stamp, members, self.sock,
                 subscriptions(self.subscriptions_path)]
        epoch = hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
        latest = self.group()
        if latest['all'] != group['all']:
            raise ContextChanged('Members changed while reading context')
        return epoch, members, latest['now']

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

    def base_network_ok(self):
        tests = [('https://captive.apple.com/hotspot-detect.html',
                  '<html><head><title>success</title></head><body>success</body></html>'),
                 ('https://www.msftconnecttest.com/connecttest.txt', 'Microsoft Connect Test')]
        for url, expected in tests:
            r = self.run(['curl', '-q', '-fsS', '--connect-timeout', '2', '-m', '4',
                          '--proxy', '', '--noproxy', '*', '-w', '\n%{http_code}', url], 5)
            body, _, code = r.stdout.rpartition('\n')
            normalize = lambda s: ''.join(s.lower().split())
            if not r.returncode and code == '200' and normalize(body) == normalize(expected):
                return True
        return False

    def delay(self, node, provider=None):
        # Provider members are not reachable through /proxies/{name}/delay:
        # that route only resolves global proxies and returned 404 for every
        # candidate, which the old code collapsed into "node unavailable".
        if provider:
            path = ('providers/proxies/' + quote(provider, safe='') + '/'
                    + quote(node, safe='') + '/healthcheck')
        else:
            path = 'proxies/' + quote(node, safe='') + '/delay'
        # The local control request invokes a remote probe inside mihomo; its
        # traffic is not exposed by the control response and cannot be inferred.
        self.traffic('provider_healthcheck', 'unknown', None)
        try:
            d = self.api(path + '?timeout=5000&url=' + quote(URL, safe=''), timeout=7)
            value = d.get('delay') if isinstance(d, dict) else None
            return value if valid_delay(value) else None
        except ControlError:
            return None

    def provider_of(self, node):
        # Resolve the real subscription provider for a node name. Derived
        # providers (AutoSelection/Fallback/default/...) duplicate subscription
        # nodes and must never be treated as independent sources.
        if not hasattr(self, '_providers') or self._providers is None:
            try:
                data = self.api('providers/proxies', timeout=4)
                items = data.get('providers', {}) if isinstance(data, dict) else {}
            except ControlError:
                items = {}
            self._providers = {name: [p.get('name') for p in v.get('proxies', []) if isinstance(p, dict)]
                               for name, v in items.items() if isinstance(v, dict)}
        hits = [prov for prov, names in self._providers.items() if node in names]
        preferred = [prov for prov in hits if prov.startswith('AI-SUB-')]
        if len(preferred) == 1:
            return preferred[0]
        if len(hits) == 1:
            return hits[0]
        return None

    # ---- region observations -------------------------------------------------
    def regions(self):
        """Load {node: RegionRecord}; corrupt files yield an empty, re-learned table."""
        if self._regions is None:
            raw = load(self.region_path)
            table = {}
            for node, d in raw.items():
                try:
                    table[node] = region.RegionRecord(**d)
                    region.due(table[node], time.time())  # validates consistency
                except (TypeError, ValueError):
                    continue
            self._regions = table
        return self._regions

    def save_regions(self):
        atomic(self.region_path, {n: dataclasses.asdict(r) for n, r in self.regions().items()})

    def observe_region(self, node, provider, country_or_none, reachable=None, started_at=None):
        """Record one observation for node; returns the updated record.

        ``reachable`` is the second-layer evidence: True/False when the OpenAI
        endpoint was actually tested through this node, None when it was not
        (non-Japan egress, region unknown, or a region-only probe). Only a real
        bool is applied; None leaves any earlier OpenAI result untouched.
        """
        # Serialize read/merge/write across processes, not the network probe.
        # A probe begun before a committed observation cannot overwrite it.
        with self.lock('ai-egress-regions.lock', blocking=True):
            self._regions = None
            now = time.time()
            table = self.regions()
            record = table.get(node) or region.RegionRecord(provider or 'unknown', node)
            if started_at is not None and record.last_checked_at is not None and record.last_checked_at > started_at:
                return None
            if provider and record.provider != provider:
                record = region.RegionRecord(provider, node)
            try:
                updated = region.apply_observation(record, country_or_none, now)
            except ValueError:
                # Stale/corrupt state: rebuild from this observation only.
                updated = region.apply_observation(region.RegionRecord(provider or 'unknown', node),
                                                   country_or_none, now)
            if reachable is not None:
                try:
                    updated = region.apply_openai(updated, bool(reachable), now)
                except ValueError:
                    self.log('openai_observation_rejected', node=node, reachable=reachable)
            table[node] = updated
            self.save_regions()
            return updated

    def japan_eligible(self, node):
        """First layer only: a fresh Japan region record, regardless of OpenAI."""
        record = self.regions().get(node)
        return record is not None and region.is_japan_eligible(record, time.time(), REGION_TTL)

    def usable(self, node):
        """Both layers: Japan egress *and* OpenAI endpoint confirmed reachable."""
        record = self.regions().get(node)
        return record is not None and region.is_usable(record, time.time(), REGION_TTL)

    def openai_due(self, node):
        record = self.regions().get(node)
        return (record is not None and self.japan_eligible(node)
                and region.openai_due(record, time.time()))

    def region_due(self, node):
        record = self.regions().get(node)
        return record is None or region.due(record, time.time())

    def probe_region(self, node):
        """Isolated real-egress probe for one node. Returns (country|None, reachable).

        Never touches the production group; the probe runs through a short-lived
        second mihomo core configured from the provider's own node definition.
        ``reachable`` is True/False when the OpenAI endpoint was tested through the
        node, and None when the probe deliberately did not test it (no request is
        sent through a non-Japan egress). Failures of every kind are reported as
        (None, False) so nothing is promoted on incomplete evidence.
        """
        provider = self.provider_of(node)
        if not provider:
            return None, False
        try:
            import node_probe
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

    def region_filter(self, nodes):
        """Probe candidates; record both layers; return nodes usable as standbys.

        A node is returned only when this probe saw a Japan egress *and* the
        OpenAI endpoint answered through it. Japan-only results stay in the
        table for the daily OpenAI layer pass.
        """
        eligible = []
        for node in nodes:
            started_at = time.time()
            country, reachable = self.probe_region(node)
            updated = self.observe_region(node, self.provider_of(node), country, reachable, started_at)
            self.log('region_observed', node=node, country=country, reachable=reachable)
            if updated is not None and country == 'JP' and reachable is True and self.usable(node):
                eligible.append(node)
        return eligible

    def first_census(self, epoch, members, current, started):
        """Learn the region of every member that has no record at all.

        A node without a record can neither be ranked nor promoted, so a fresh
        pool is censused within one scout round, batch by batch, outside the
        rolling new-candidate budget: that budget only paces replenishment once
        the pool is known. Records that exist but are due are left to
        region_census. Stops quietly (never raises) when the selection, network
        or subscriptions change, or a foreground recovery starts; the next round
        resumes with whatever is still unrecorded. Returns whether the round may
        continue.
        """
        table = self.regions()
        unknown = [n for n in members if n != current and table.get(n) is None]
        if not unknown:
            return True

        def live():
            with self.lock('ai-egress-recovery.lock', shared=True) as idle:
                if not idle:
                    return False
            live_epoch, _, live_current = self.context()
            return live_epoch == epoch and live_current == current

        order = self.ordered(unknown, members, current)
        probed = japan = 0
        self.log('first_census_started', total=len(order))
        for i in range(0, len(order), BACKGROUND_CONCURRENCY):
            if not live():
                break
            batch = order[i:i + BACKGROUND_CONCURRENCY]
            japan += len(self.region_filter(batch))
            probed += len(batch)
        complete = probed == len(order) and live()
        self.log('first_census_ended', total=len(order), probed=probed, japan=japan,
                 complete=complete, duration_s=round(time.monotonic()-started, 3))
        return complete

    def region_census(self, epoch, members, current, started):
        """Second layer and drift checks, bounded per scout round.

        Two kinds of work, oldest first, sharing the ``CENSUS_LIMIT`` budget:
        * a Japan record whose 3h region re-check is due (drift detection);
        * a Japan record whose daily OpenAI re-check is due (layer two).
        Each probe refreshes both layers for the node at once, so a node that is
        due on either schedule is probed once. Nodes whose record is unknown or
        non-Japan are left on their own backoff (``region_due``) and are not
        re-probed here.
        """
        with self.lock('ai-egress-recovery.lock', shared=True) as idle:
            if not idle:
                return
        table = self.regions()
        due = [n for n in members if n != current and n in table and table[n].last_valid_country == 'JP'
               and (self.region_due(n) or self.openai_due(n))]
        if not due:
            return
        due.sort(key=lambda n: min(table[n].next_check_at or 0, table[n].openai_next_check_at or 0))
        budget = self.reserve_region_census(due)
        for node in budget:
            live_epoch, _, live_current = self.context()
            if live_epoch != epoch or live_current != current:
                return
            probe_started = time.time()
            country, reachable = self.probe_region(node)
            self.observe_region(node, self.provider_of(node), country, reachable, probe_started)
            self.log('region_census', node=node, country=country, reachable=reachable,
                     duration_s=round(time.monotonic()-started, 3))

    def reserve_region_census(self, due):
        """At most CENSUS_LIMIT re-observations per scout round, rotating."""
        with self.lock('ai-egress-budget.lock', blocking=True):
            budget = self.budget()
            cursor = budget.get('census_cursor')
            if cursor in due:
                i = due.index(cursor) + 1
                due = due[i:] + due[:i]
            selected = due[:CENSUS_LIMIT]
            if selected:
                budget['census_cursor'] = selected[-1]
                atomic(self.budget_path, budget)
            return selected

    def log(self, event, **fields):
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open('a') as f:
            f.write(time.strftime('%F %T ') + event + ' ｜ ' + json.dumps(fields, ensure_ascii=False) + '\n')

    def record(self, status, node):
        old = load(self.state_path)
        now = int(time.time())
        atomic(self.state_path, dict(version=1, status=status, node=node, checked_at=now,
                                    success_at=now if status == 'healthy' else old.get('success_at', 0)))
        if old.get('status') != status or old.get('node') != node:
            self.log(status, node=node)
        if status == 'healthy':
            for name in ('ai-egress.idle', 'ai-egress.slow'):
                (self.root/name).write_text('0\n')

    def ordered(self, nodes, members, current):
        mapping = subscriptions(self.subscriptions_path)
        source = mapping.get(current)
        # Only explicitly known different subscriptions receive priority.
        return sorted(nodes, key=lambda n: (0 if source and mapping.get(n)
                                            and mapping[n] != source else 1,
                                            members.index(n)))

    def budget(self):
        # Corrupt budget state must not silently grant a fresh allowance.
        try:
            value = json.loads(self.budget_path.read_text())
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:
            raise ContextChanged('Cannot read scout budget') from e
        if not isinstance(value, dict):
            raise ContextChanged('Invalid scout budget')
        return value

    def begin_scout_round(self):
        # Claim the five-minute interval before any work, including failed or
        # preempted work; force/kick and epoch changes do not override it.
        with self.lock('ai-egress-budget.lock', blocking=True):
            budget = self.budget()
            now = time.time()
            due = budget.get('next_scout', 0)
            if not numeric(due):
                raise ContextChanged('Invalid scout deadline')
            if now < due:
                return False
            budget['next_scout'] = now + REFRESH
            atomic(self.budget_path, budget)
            return True

    def reserve_candidates(self, members, current, excluded, limit, background):
        # Advance before dispatch so failures, interruption and concurrent
        # recovery cannot repeat the first candidates or reclaim their budget.
        with self.lock('ai-egress-budget.lock', blocking=True):
            budget = self.budget()
            now = time.time()
            order = self.ordered([n for n in members if n != current], members, current)
            key = 'background_cursor' if background else 'recovery_cursor'
            cursor = budget.get(key)
            if cursor in order:
                i = order.index(cursor) + 1
                order = order[i:] + order[:i]
            order = [n for n in order if n not in excluded]
            if background:
                attempts = budget.get('background_attempts', [])
                if not isinstance(attempts, list) or any(not numeric(t) for t in attempts):
                    raise ContextChanged('Invalid scout attempt history')
                # Future timestamps are retained after a backwards clock change.
                attempts = [t for t in attempts if now - t < REFRESH]
                limit = min(limit, max(0, NEW_CANDIDATE_LIMIT - len(attempts)))
            selected = order[:limit]
            if selected:
                budget[key] = selected[-1]
                if background:
                    budget['background_attempts'] = attempts + [now] * len(selected)
                atomic(self.budget_path, budget)
            return selected

    def ranked(self, records, members, current, failed=None):
        now = time.time()
        failed = failed if isinstance(failed, dict) else {}
        if not isinstance(records, list):
            return []
        valid = []
        for d in records:
            if not isinstance(d, dict):
                continue
            n, at = d.get('node'), d.get('success_at')
            start = d.get('started_at', at)
            if (n not in members or n == current or not numeric(at) or not numeric(start)
                    or not 0 <= now-at < TTL or not valid_delay(d.get('delay_ms'))):
                continue
            # A standby must carry a fresh, valid Japan observation *and* a
            # confirmed-reachable OpenAI result. Unknown, stale or untested
            # nodes are never promoted to standby automatically.
            if not self.usable(n):
                continue
            failure = failed.get(n, 0)
            if numeric(failure) and failure >= start:
                continue
            valid.append(d)
        mapping = subscriptions(self.subscriptions_path)
        source = mapping.get(current)
        valid.sort(key=lambda d: (0 if source and mapping.get(d['node'])
                                  and mapping[d['node']] != source else 1,
                                  d['delay_ms'], -d['success_at'], members.index(d['node'])))
        unique = []
        for d in valid:
            if d['node'] not in [v['node'] for v in unique]:
                unique.append(d)
        return unique[:2]

    def valid(self, cache, epoch, members, current):
        if cache.get('version') != CACHE_VERSION or cache.get('epoch') != epoch:
            return []
        return self.ranked(cache.get('candidates', []), members, current, cache.get('failed_at'))

    def cache_update(self, epoch, update, background=False):
        # Slow local control/network sampling must NEVER hold the shared write lock.
        # Observation order prevents a late old-epoch sample replacing a new epoch.
        observed_ns = time.time_ns()
        live_epoch, live_members, live_current = self.context()
        if live_epoch != epoch:
            raise ContextChanged('Stale cache writer')
        with self.lock('ai-egress-cache.lock', blocking=True), ExitStack() as transaction:
            if background and not transaction.enter_context(self.lock('ai-egress-recovery.lock', shared=True)):
                raise ContextChanged('Recovery preempted scout commit')
            cache = load(self.cache_path)
            last_observed = cache.get('context_observed_ns', 0)
            if not numeric(last_observed) or last_observed > time.time_ns():
                # Durable wall-clock ordering survives reboot; discard a future
                # marker after a clock correction rather than wedging all writers.
                last_observed = 0
            if cache.get('epoch') != epoch and last_observed > observed_ns:
                raise ContextChanged('Newer cache generation already committed')
            if cache.get('epoch') != epoch or cache.get('version') != CACHE_VERSION:
                # Old format has no latency; never manufacture a zero-ms score.
                cache = dict(version=CACHE_VERSION, epoch=epoch, candidates=[], failed_at={}, next_refresh=0)
            if not isinstance(cache.get('candidates'), list):
                cache['candidates'] = []
            failed = cache.get('failed_at', {})
            cache['failed_at'] = {n: at for n, at in failed.items() if numeric(at)} if isinstance(failed, dict) else {}
            update(cache)
            cache['context_observed_ns'] = max(last_observed, observed_ns)
            cache['candidates'] = self.ranked(cache['candidates'], live_members, live_current, cache['failed_at'])
            if cache.get('status') in ('ready', 'insufficient'):
                cache['status'] = 'ready' if len(cache['candidates']) == 2 else 'insufficient'
            atomic(self.cache_path, cache)

    def invalidate(self, node):
        def change(c):
            records = c.get('candidates', [])
            c['candidates'] = [x for x in records if isinstance(x, dict) and x.get('node') != node] if isinstance(records, list) else []
            if not isinstance(c.get('failed_at'), dict):
                c['failed_at'] = {}
            c['failed_at'][node] = time.time()
            c['next_refresh'] = 0
        self.cache_update(self.epoch, change)

    def kick_scout(self):
        # launchd owns the worker; no untracked long-running subprocesses.
        self.run(['/bin/launchctl', 'kickstart', 'gui/' + str(os.getuid()) + '/' + SCOUT_LABEL], 2)

    def check_selection(self):
        epoch, _, current = self.context()
        if current != self.last:
            raise SelectionChanged(current)
        if epoch != self.epoch:
            raise ContextChanged('Network/subscription changed')

    def switch(self, node):
        # Recheck immediately before PUT (Clash has no atomic compare-and-set).
        self.check_selection()
        self.restore_needed = True
        self.inflight = node  # Keep last confirmed selection until PUT is acknowledged.
        self.api('proxies/' + quote(GROUP, safe=''), {'name': node})
        if self.current() != node:
            raise SelectionChanged(self.current())
        self.last = node
        self.inflight = ''
        self.check_selection()
        self.log('candidate_selected', node=node)

    def restore(self):
        if not self.restore_needed:
            return
        try:
            epoch, _, current = self.context()
            if current == self.origin:
                self.restore_needed = False
                return
            if current not in (self.last, self.inflight):
                self.record('selection_changed', current)
                return
            if epoch != self.epoch:
                self.record('network_unknown', current)
                return
            # Restoring the origin is a rollback to the pre-scan selection, not
            # a new automatic choice; the origin gate applies when *selecting*.
            self.api('proxies/' + quote(GROUP, safe=''), {'name': self.origin})
            if self.current() != self.origin:
                self.record('restore_failed', self.current())
            else:
                self.log('origin_restored', node=self.origin)
        except (ControlError, ContextChanged):
            self.record('restore_failed', self.last)

    def check(self, readonly=False):
        # Same lock name as old shell: deployment cannot overlap an old recovery scan.
        with self.lock('ai-egress.lock') as acquired, ExitStack() as recovery:
            if not acquired:
                return
            started = time.monotonic()
            try:
                self.epoch, self.members, self.origin = self.context()
                self.last = self.origin
                if self.probe():
                    self.check_selection()
                    self.record('healthy', self.origin)
                    if not readonly:
                        self.kick_scout()
                    return
                time.sleep(2)
                if self.probe():
                    self.check_selection()
                    self.record('healthy', self.origin)
                    if not readonly:
                        self.kick_scout()
                    return
                self.check_selection()
                if not self.base_network_ok():
                    (self.root/'ai-egress.idle').write_text('0\n')
                    self.record('network_unknown', self.origin)
                    return
                if readonly:
                    self.record('probe_failed', self.origin)
                    return
                try:
                    idle = float((self.root/'ai-egress.idle').read_text())
                except (ValueError, OSError):
                    idle = 0
                if 0 < time.time()-idle < COOLDOWN:
                    self.record('unavailable', self.origin)
                    return
                if not recovery.enter_context(self.lock('ai-egress-recovery.lock', blocking=True)):
                    return
                confirmed = time.monotonic()
                self.record('scanning', self.origin)
                self.log('fault_confirmed', node=self.origin, confirmation_s=round(confirmed-started, 3))
                self.invalidate(self.origin)
                tried = {self.origin}
                while True:
                    # In-flight scout results can invalidate/re-rank the second
                    # standby while the first is being truly verified.
                    cached = self.valid(load(self.cache_path), self.epoch, self.members, self.last)
                    cached = [d for d in cached if d['node'] not in tried]
                    if not cached:
                        break
                    d = cached[0]
                    if self.try_candidate(d['node'], tried, confirmed, started, d['delay_ms'], 'standby'):
                        return
                # Standbys first, then no more than four new nodes per recovery.
                # Reserve the rotation before dispatch, even if checks fail or stop.
                remaining = self.reserve_candidates(self.members, self.last, tried,
                                                    NEW_CANDIDATE_LIMIT, background=False)
                # New candidates must prove a Japan egress before any group switch.
                eligible = self.region_filter(remaining)
                scan = self.coarse_candidates(eligible)
                tried.update(n for n in remaining if n not in eligible)
                try:
                    for d in scan:
                        if self.try_candidate(d['node'], tried, confirmed, started, d['delay_ms'], 'live'):
                            return
                finally:
                    scan.close()
                self.check_selection()
                if not self.base_network_ok():
                    (self.root/'ai-egress.idle').write_text('0\n')
                    self.record('network_unknown', self.origin)
                    return
                (self.root/'ai-egress.idle').write_text(str(time.time())+'\n')
                # Distinguish "candidates existed but failed verification" from
                # "no candidate carried a valid Japan record at all".
                if eligible:
                    self.record('unavailable', self.origin)
                else:
                    self.record('no_japan_candidate', self.origin)
                    self.log('no_japan_candidate', node=self.origin, reserved=len(remaining))
            except SelectionChanged as e:
                self.restore_needed = False
                self.record('selection_changed', str(e))
            except ContextChanged:
                self.record('network_unknown', self.last)
            except ControlError:
                self.record('control_error', self.last)
            except Interrupted:
                self.record('interrupted', self.last)
            finally:
                self.restore()

    def try_candidate(self, node, tried, confirmed, started, delay_ms=None, source='live'):
        tried.add(node)
        if not self.base_network_ok():
            raise ContextChanged('Base network unavailable during recovery')
        self.check_selection()
        probe_started = time.time()
        country, reachable = self.probe_region(node)
        # Isolation may take seconds; never commit its result or switch after a
        # manual selection or network/subscription change during the probe.
        self.check_selection()
        updated = self.observe_region(node, self.provider_of(node), country, reachable, probe_started)
        self.log('candidate_region_verified', node=node, country=country, reachable=reachable, source=source)
        if updated is None or country != 'JP' or reachable is not True or not self.usable(node):
            self.invalidate(node)
            return False
        self.log('candidate_verifying', node=node, delay_ms=delay_ms, source=source)
        self.switch(node)
        verification_started = time.monotonic()
        passed = self.probe()
        self.log('candidate_verified', node=node, passed=passed,
                 duration_s=round(time.monotonic()-verification_started, 3))
        if passed:
            self.check_selection()
            if self.recovery_scan_stop is not None:
                self.recovery_scan_stop.set()
            self.restore_needed = False
            self.record('healthy', node)
            self.invalidate(node)  # Current node is not a standby.
            self.log('recovered', node=node, scan_s=round(time.monotonic()-confirmed, 3),
                     observed_s=round(time.monotonic()-started, 3))
            self.kick_scout()
            return True
        self.invalidate(node)
        return False

    def coarse_candidates(self, nodes, background=False, on_result=None):
        # Workers continue dispatching while the caller serially verifies a node.
        # Only measured results enter ready; unstarted/cancelled work is not failure.
        nodes = list(dict.fromkeys(nodes))
        iterator = iter(nodes)
        stop = threading.Event()
        if not background:
            self.recovery_scan_stop = stop
        condition = threading.Condition()
        ready, errors = [], []
        workers = BACKGROUND_CONCURRENCY if background else RECOVERY_CONCURRENCY
        active = workers
        dispatched = completed = 0
        preempted = False
        round_id = ('bg-' if background else 'fg-') + str(os.getpid()) + '-' + str(time.monotonic_ns())
        round_started = time.monotonic()

        def foreground_idle():
            with self.lock('ai-egress-recovery.lock', shared=True) as idle:
                return idle

        def should_stop():
            nonlocal preempted
            if stop.is_set():
                return True
            if background and not foreground_idle():
                preempted = True
                stop.set()
                return True
            return False

        def worker():
            nonlocal active, dispatched, completed
            try:
                while not should_stop():
                    result = None
                    # Background can occupy only slots 0/1; recovery can always
                    # start on the other four even while those requests drain.
                    for slot in range(workers):
                        with self.lock('ai-egress-delay-' + str(slot) + '.lock') as acquired:
                            if not acquired:
                                continue
                            with condition:
                                if should_stop():
                                    return
                                node = next(iterator, None)
                                if node is None:
                                    return
                                dispatched += 1
                            started_at = time.time()
                            delay = self.delay(node, self.provider_of(node))
                            result = dict(node=node, delay_ms=delay if valid_delay(delay) else None,
                                          started_at=started_at, success_at=time.time(),
                                          completed_at=time.monotonic())
                        # Release the scarce global slot before publishing/cache IO.
                        break
                    if result is None:
                        stop.wait(0.05)
                        continue
                    self.log('coarse_result', round_id=round_id, background=background,
                             node=result['node'], delay_ms=result['delay_ms'],
                             started_at=result['started_at'], completed_at=result['success_at'],
                             failure=None if result['delay_ms'] is not None else 'probe_or_delay_invalid')
                    if on_result:
                        on_result(result)
                    with condition:
                        completed += 1
                        if result['delay_ms'] is not None:
                            ready.append(result)
                        condition.notify_all()
            except Exception as e:
                with condition:
                    errors.append(e)
                    stop.set()
                    condition.notify_all()
            finally:
                with condition:
                    active -= 1
                    condition.notify_all()

        self.log('coarse_scan_started', round_id=round_id, background=background, concurrency=workers)
        threads = [threading.Thread(target=worker, name=round_id+'-'+str(i)) for i in range(workers)]
        try:
            for thread in threads:
                thread.start()
            while True:
                with condition:
                    if errors:
                        raise errors[0]
                    if should_stop():
                        break
                    if ready:
                        # Merge ALL completed results before each next candidate.
                        result = min(ready, key=lambda d: (d['delay_ms'], d['completed_at'], nodes.index(d['node'])))
                        ready.remove(result)
                    elif active:
                        condition.wait(0.1)
                        continue
                    else:
                        break
                yield result
        finally:
            stop.set()
            # At most six single bounded requests finish; no whole-round drain.
            # Callback writes finish before the scout releases its lifecycle lock.
            for thread in threads:
                if thread.ident is not None:
                    thread.join()
            if not background:
                self.recovery_scan_stop = None
            self.log('coarse_scan_ended', round_id=round_id, background=background,
                     dispatched=dispatched, completed=completed, preempted=preempted,
                     duration_s=round(time.monotonic()-round_started, 3))

    def scout(self, force=False):
        with self.lock('ai-egress-scout.lock') as acquired:
            if not acquired:
                return
            # Healthy checks must not starve scouting every ten seconds. Only an
            # actual recovery transaction blocks new background probes.
            with self.lock('ai-egress-recovery.lock', shared=True) as foreground_idle:
                if not foreground_idle:
                    return
            try:
                epoch, members, current = self.context()
                cache = load(self.cache_path)
                now = time.time()
                due = cache.get('next_refresh', 0)
                if not numeric(due):
                    due = 0
                records = cache.get('candidates', [])
                retained = self.valid(cache, epoch, members, current)
                invalidated = not isinstance(records, list) or len(retained) < len(records)
                state = load(self.state_path)
                network_recovered = (cache.get('status') == 'network_unknown'
                                     and state.get('status') == 'healthy'
                                     and state.get('checked_at', 0) >= cache.get('checked_at', 0))
                if (not force and cache.get('version') == CACHE_VERSION and cache.get('epoch') == epoch
                        and not invalidated and not network_recovered and 0 < due-now <= REFRESH):
                    return
                if not self.begin_scout_round():
                    return
                if not self.base_network_ok():
                    self.cache_update(epoch, lambda c: c.update(candidates=[], next_refresh=now+REFRESH,
                                                               status='network_unknown', checked_at=now), background=True)
                    return
                started = time.monotonic()
                existing = self.valid(cache, epoch, members, current)
                first = [d['node'] for d in existing]
                scanned = successful = 0

                def batch(nodes):
                    # A fixed-size batch prevents eager worker dispatch from scanning
                    # the whole pool while the consumer is deciding whether to stop.
                    nonlocal scanned, successful
                    results = []
                    scan = self.coarse_candidates(nodes, background=True, on_result=results.append)
                    try:
                        for _ in scan:
                            pass
                    finally:
                        scan.close()
                    with self.lock('ai-egress-recovery.lock', shared=True) as idle:
                        if not idle:
                            raise ContextChanged('Recovery preempted scout')
                    live_epoch, _, live_current = self.context()
                    if live_epoch != epoch or live_current != current or len(results) != len(nodes):
                        raise ContextChanged('Scout context changed or preempted')
                    scanned += len(results)
                    successful += sum(r['delay_ms'] is not None for r in results)
                    return results

                def publish(results):
                    # Merge against the latest cache, never against a stale local
                    # snapshot: a foreground failure marker dominates old probes.
                    with self.lock('ai-egress-recovery.lock', shared=True) as idle:
                        if not idle:
                            raise ContextChanged('Recovery preempted scout')
                    live_epoch, _, live_current = self.context()
                    if live_epoch != epoch or live_current != current:
                        raise ContextChanged('Scout selection changed')
                    def change(c):
                        records = {r['node']: r for r in c['candidates']
                                   if isinstance(r, dict) and isinstance(r.get('node'), str)}
                        for result in results:
                            node = result['node']
                            previous = records.get(node)
                            if previous and previous.get('started_at', 0) > result['started_at']:
                                continue
                            if result['delay_ms'] is None:
                                c['failed_at'][node] = max(c['failed_at'].get(node, 0), result['success_at'])
                                records.pop(node, None)
                            elif c['failed_at'].get(node, 0) < result['started_at']:
                                records[node] = result
                        c['candidates'] = list(records.values())
                        c['status'] = 'ready' if len(self.ranked(c['candidates'], members, current,
                                                                c['failed_at'])) == 2 else 'insufficient'
                    self.cache_update(epoch, change, background=True)

                # Every retained standby gets a fresh isolated region and OpenAI
                # probe each round; unknown is a failure even if old JP evidence
                # remains valid in the historical region table.
                if first:
                    verified, rejected = [], []
                    for node in first:
                        with self.lock('ai-egress-recovery.lock', shared=True) as idle:
                            if not idle:
                                raise ContextChanged('Recovery preempted scout')
                            live_epoch, _, live_current = self.context()
                            if live_epoch != epoch or live_current != current:
                                raise ContextChanged('Scout selection changed')
                        probe_started = time.time()
                        country, reachable = self.probe_region(node)
                        with self.lock('ai-egress-recovery.lock', shared=True) as idle:
                            if not idle:
                                raise ContextChanged('Recovery preempted scout')
                            live_epoch, _, live_current = self.context()
                            if live_epoch != epoch or live_current != current:
                                raise ContextChanged('Scout selection changed')
                            updated = self.observe_region(node, self.provider_of(node), country, reachable, probe_started)
                        self.log('standby_region_verified', node=node, country=country, reachable=reachable)
                        if updated is not None and country == 'JP' and reachable is True and self.usable(node):
                            verified.append(node)
                        else:
                            rejected.append(dict(node=node, delay_ms=None, started_at=probe_started,
                                                 success_at=time.time()))
                    if rejected:
                        publish(rejected)
                    results = batch(verified) if verified else []
                    failed = [r['node'] for r in results if r['delay_ms'] is None]
                    if failed:
                        time.sleep(STANDBY_RETRY_DELAY)
                        retry = batch(failed)
                        retried = {r['node']: r for r in retry}
                        results = [retried.get(r['node'], r) for r in results]
                    publish(results)

                # First-time census: members with no region record at all are
                # probed in this round, outside the standby-replenishment budget,
                # so a fresh pool is learned once instead of four nodes per five
                # minutes. An interruption is normal; the next round resumes.
                if not self.first_census(epoch, members, current, started):
                    return

                attempted = set(first)
                # New candidates must first earn a fresh Japan observation
                # through the isolated per-node probe; only then does the cheap
                # control-API latency check decide whether they become standbys.
                while True:
                    current_cache = load(self.cache_path)
                    count = len(self.valid(current_cache, epoch, members, current))
                    if count >= 2:
                        break
                    limit = min(BACKGROUND_CONCURRENCY, 2-count)
                    # Members already recorded as Japan (first census or an earlier
                    # round) are confirmed and promoted without spending the slow
                    # replenishment budget; only the shortfall falls back to the
                    # rotating, budget-limited reservation.
                    preferred = self.ordered([n for n in members if n != current and n not in attempted
                                               and self.japan_eligible(n)], members, current)
                    nodes = preferred[:limit]
                    if len(nodes) < limit:
                        nodes += self.reserve_candidates(members, current, attempted | set(nodes),
                                                         limit - len(nodes), True)
                    if not nodes:
                        break
                    attempted.update(nodes)
                    eligible = self.region_filter(nodes)
                    results = batch(eligible) if eligible else []
                    if len(results) != len(eligible):
                        raise ContextChanged('Scout context changed or preempted')
                    publish(results)

                # Periodic census: Japan records whose 3h region re-check or
                # daily OpenAI re-check is due, so a drifted or newly blocked
                # node loses eligibility before it is relied on. Bounded per
                # round; never blocks standby work.
                self.region_census(epoch, members, current, started)

                with self.lock('ai-egress-recovery.lock', shared=True) as idle:
                    if not idle:
                        return
                live_epoch, _, live_current = self.context()
                if live_epoch != epoch or live_current != current:
                    return
                def commit(c):
                    c.update(next_refresh=time.time()+REFRESH,
                             status='ready' if len(self.ranked(c['candidates'], members, current,
                                                               c['failed_at'])) == 2 else 'insufficient',
                             checked_at=time.time())
                self.cache_update(epoch, commit, background=True)
                result = load(self.cache_path)
                self.log('standbys_refreshed', count=len(result.get('candidates', [])),
                         nodes=[d['node'] for d in result.get('candidates', [])],
                         delays_ms=[d['delay_ms'] for d in result.get('candidates', [])],
                         scanned=scanned, successful=successful,
                         duration_s=round(time.monotonic()-started, 3))
            except (ControlError, ContextChanged):
                return


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=['check', 'scout'], nargs='?', default='check')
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
    else:
        guard.check(readonly=args.check_only)


if __name__ == '__main__':
    main()
