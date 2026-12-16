#!/usr/bin/env python3
"""One-shot provider-node probe using an isolated, short-lived mihomo.

Requires PyYAML and macOS lsof. No production mutation or authenticated requests.
Node names must be globally unambiguous in the live provider inventory.
"""
import argparse
import collections
import fcntl
import glob
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import re
import select
import signal
import socket
import stat
import ssl
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote

try:
    import yaml
except ImportError:
    yaml = None

HOME = Path.home()
CLASH_DIR = HOME / 'Library/Application Support/io.github.clash-verge-rev.clash-verge-rev'
MIHOMO = '/Applications/Clash Verge.app/Contents/MacOS/verge-mihomo'
GROUP = 'OPENAI-JP'
GROUP_TEST = '__isolated_probe__'
MAX_BODY = 16384
TRAFFIC_LEDGER = HOME / '.dsh/state/ai-egress-traffic-live.jsonl'
ALLOWED_TYPES = {'vless', 'vmess', 'ss', 'ssr', 'trojan', 'hysteria', 'hysteria2', 'tuic'}


class ProbeError(Exception):
    pass


class Interrupted(BaseException):
    pass


class UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path, timeout=3):
        super().__init__('localhost', timeout=timeout)
        self.path = str(path)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def unix_get(path, route, secret=None):
    c = UnixHTTP(path)
    try:
        headers = {'Authorization': 'Bearer ' + secret} if secret is not None else {}
        c.request('GET', route, headers=headers)
        r = c.getresponse()
        if r.status != 200:
            raise ProbeError('controller request rejected')
        data = r.read(4 * 1024 * 1024 + 1)
        if len(data) > 4 * 1024 * 1024:
            raise ProbeError('controller response too large')
        obj = json.loads(data)
        if not isinstance(obj, dict):
            raise ProbeError('invalid controller response')
        return obj
    except (OSError, ValueError, http.client.HTTPException):
        raise ProbeError('controller request failed') from None
    finally:
        c.close()


def traffic_sample(controller):
    """Read only this isolated controller, with a short bounded timeout."""
    c = UnixHTTP(controller, timeout=0.5)
    try:
        c.request('GET', '/connections')
        response = c.getresponse()
        if response.status != 200:
            return None
        data = response.read(65537)
        if len(data) > 65536:
            return None
        obj = json.loads(data)
        values = (obj.get('uploadTotal'), obj.get('downloadTotal'))
        if any(type(value) is not int or value < 0 for value in values):
            return None
        return values
    except Exception:
        return None
    finally:
        c.close()


def record_traffic(before, after):
    """Best-effort local record; never include node or controller details."""
    try:
        valid = (before is not None and after is not None and
                 all(end >= start for start, end in zip(before, after)))
        record = {'timestamp': time.time(), 'kind': 'isolated_proxy',
                  'scope': 'mihomo_proxy_logical_bytes',
                  'quality': 'measured' if valid else 'unknown',
                  'upload_bytes': after[0] - before[0] if valid else None,
                  'download_bytes': after[1] - before[1] if valid else None}
        data = (json.dumps(record, separators=(',', ':')) + '\n').encode()
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
        fd = os.open(str(TRAFFIC_LEDGER), flags, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                return
            # Cooperate with other ledger writers without delaying the probe.
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.write(fd, data)
        finally:
            os.close(fd)
    except Exception:
        pass


def production_socket():
    paths = glob.glob('/var/folders/*/*/T/verge-mihomo.sock')
    if len(paths) != 1:
        raise ProbeError('production controller socket missing or ambiguous')
    return paths[0]


def provider_inventory(data):
    providers = data.get('providers')
    if not isinstance(providers, dict):
        raise ProbeError('invalid provider inventory')
    appearances = collections.defaultdict(list)
    for provider, obj in providers.items():
        if not isinstance(provider, str) or not isinstance(obj, dict):
            raise ProbeError('invalid provider inventory')
        nodes = obj.get('proxies')
        if not isinstance(nodes, list):
            raise ProbeError('invalid provider inventory')
        for node in nodes:
            name = node.get('name') if isinstance(node, dict) else None
            if not isinstance(name, str) or not name:
                raise ProbeError('invalid provider inventory')
            appearances[name].append(provider)
    return providers, appearances


def choose_provider(data, node, config):
    providers, appearances = provider_inventory(data)
    matches = appearances.get(node, [])
    if len(matches) != 1:
        raise ProbeError('node is unknown or has an ambiguous name')
    name = matches[0]
    configured = config.get('proxy-providers')
    if not isinstance(configured, dict) or name not in configured:
        raise ProbeError('node is not in a supported configured provider')
    item = configured[name]
    if not isinstance(item, dict) or item.get('type') not in ('http', 'file'):
        raise ProbeError('unsupported provider type')
    return name, item, [p['name'] for p in providers[name]['proxies']]


def load_config(path):
    if yaml is None:
        raise ProbeError('PyYAML is required')
    try:
        data = yaml.safe_load(path.read_bytes())
    except (OSError, yaml.YAMLError):
        raise ProbeError('cannot read local configuration') from None
    if not isinstance(data, dict):
        raise ProbeError('invalid local configuration')
    return data


def cache_path(root, provider):
    path = provider.get('path')
    if not path:
        if provider.get('type') != 'http' or not isinstance(provider.get('url'), str):
            raise ProbeError('provider cache location unavailable')
        path = 'proxies/' + hashlib.md5(provider['url'].encode()).hexdigest()
    if not isinstance(path, str):
        raise ProbeError('invalid provider cache path')
    root = root.resolve()
    dest = (root / path).resolve()
    if root not in dest.parents or not dest.is_file():
        raise ProbeError('provider cache missing or outside Clash directory')
    return dest


def validate_provider(provider, cache_bytes):
    # Dependencies on production groups/interfaces cannot safely be reproduced.
    allowed = {'type', 'url', 'path', 'interval', 'health-check', 'override',
               'filter', 'exclude-filter', 'exclude-type'}
    if set(provider) - allowed:
        raise ProbeError('provider has unsupported settings')
    override = provider.get('override') or {}
    if not isinstance(override, dict) or set(override) - {'additional-prefix', 'additional-suffix'}:
        raise ProbeError('provider override cannot be reproduced safely')
    try:
        data = yaml.safe_load(cache_bytes)
    except yaml.YAMLError:
        raise ProbeError('provider cache format is unsupported') from None
    nodes = data.get('proxies') if isinstance(data, dict) else None
    if not isinstance(nodes, list) or not nodes:
        raise ProbeError('provider cache has no nodes')
    names = []
    prefix = override.get('additional-prefix', '')
    suffix = override.get('additional-suffix', '')
    if not isinstance(prefix, str) or not isinstance(suffix, str):
        raise ProbeError('unsupported name override')
    for n in nodes:
        if not isinstance(n, dict) or not isinstance(n.get('name'), str):
            raise ProbeError('invalid cached node')
        if n.get('type') not in ALLOWED_TYPES:
            raise ProbeError('unsupported cached node type')
        if set(n) & {'dialer-proxy', 'interface-name', 'routing-mark', 'plugin', 'plugin-opts'}:
            raise ProbeError('cached node has unsupported dependencies')
        names.append(prefix + n['name'] + suffix)
    if len(names) != len(set(names)):
        raise ProbeError('provider contains duplicate node names')


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def private_write(path, data):
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'wb') as f:
        f.write(data)


def isolated_config(port, controller, provider, node):
    entry = {'type': 'file', 'path': './provider.yaml', 'health-check': {'enable': False}}
    for key in ('override', 'filter', 'exclude-filter', 'exclude-type'):
        if key in provider:
            entry[key] = provider[key]
    return {
        'mixed-port': port, 'bind-address': '127.0.0.1', 'allow-lan': False,
        'mode': 'rule', 'log-level': 'silent', 'ipv6': True,
        'external-controller-unix': str(controller),
        'profile': {'store-selected': False, 'store-fake-ip': False},
        'tun': {'enable': False}, 'dns': {'enable': False},
        'proxy-providers': {'isolated': entry},
        'proxy-groups': [{'name': GROUP_TEST, 'type': 'select', 'use': ['isolated'],
                          'default-selected': node}],
        'rules': ['MATCH,' + GROUP_TEST],
    }


def owns_port(pid, port):
    try:
        r = subprocess.run(['/usr/sbin/lsof', '-nP', '-a', '-p', str(pid),
                            '-iTCP:' + str(port), '-sTCP:LISTEN'],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=3)
        return r.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def wait_ready(process, controller, port, core_pid=None, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise ProbeError('isolated core failed to start')
        if controller.exists():
            try:
                data = unix_get(controller, '/proxies/' + quote(GROUP_TEST, safe=''))
                if not owns_port(core_pid if core_pid is not None else process.pid, port):
                    raise ProbeError('isolated core does not own proxy port')
                return data
            except ProbeError as exc:
                if str(exc) == 'isolated core does not own proxy port':
                    raise
        time.sleep(0.05)
    raise ProbeError('isolated core readiness timed out')


def verify_selection(group, node, expected_names):
    members = group.get('all')
    if not isinstance(members, list) or group.get('now') != node:
        raise ProbeError('isolated selection did not match requested node')
    if len(members) != len(set(members)) or collections.Counter(members) != collections.Counter(expected_names):
        raise ProbeError('provider cache differs from live inventory')


def request_through_proxy(port, path, timeout=8):
    conn = http.client.HTTPSConnection('127.0.0.1', port, timeout=timeout,
                                      context=ssl.create_default_context())
    conn.set_tunnel('chatgpt.com', 443)
    try:
        conn.request('GET', path, headers={'Host': 'chatgpt.com', 'Connection': 'close',
                                           'Accept': 'text/plain'})
        resp = conn.getresponse()
        data = resp.read(MAX_BODY + 1)
        if len(data) > MAX_BODY:
            raise ProbeError('response too large')
        return resp.status, dict(resp.getheaders()), data
    except (OSError, ssl.SSLError, http.client.HTTPException):
        raise ProbeError('TLS or HTTP probe failed') from None
    finally:
        conn.close()


def parse_trace(status, body):
    if status != 200:
        return None
    try:
        text = body.decode('utf-8')
    except UnicodeDecodeError:
        return None
    fields = collections.defaultdict(list)
    for line in text.splitlines():
        key, sep, value = line.partition('=')
        if sep:
            fields[key].append(value)
    if fields.get('h') != ['chatgpt.com'] or len(fields.get('loc', [])) != 1:
        return None
    country = fields['loc'][0]
    if not (re.fullmatch(r'[A-Z]{2}', country) and country not in {'XX', 'ZZ'}):
        return None
    colos = fields.get('colo', [])
    colo = colos[0] if len(colos) == 1 and re.fullmatch(r'[A-Z]{3}', colos[0]) else None
    return country, colo


def parse_country(code, body):
    parsed = parse_trace(code, body)
    return None if parsed is None else parsed[0]


def check_version():
    try:
        r = subprocess.run([MIHOMO, '-v'], stdin=subprocess.DEVNULL, capture_output=True,
                           timeout=3, text=True)
        if r.returncode or not re.search(r'\bv1\.19\.(?:33|35)(?=\s|$)', r.stdout):
            raise ProbeError('unsupported mihomo version')
    except (OSError, subprocess.TimeoutExpired):
        raise ProbeError('mihomo binary unavailable') from None


# A bounded supervisor kills the isolated core if this caller dies, including SIGKILL.
# It receives no secret arguments; configuration remains in the private temp directory.
SUPERVISOR = r'''
import os, shutil, signal, subprocess, sys, time
parent = int(sys.argv[1]); limit = float(sys.argv[2]); root = os.path.realpath(sys.argv[3]); child = None
class Stop(Exception): pass
def stop(sig, frame): raise Stop()
signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGHUP, stop)
try:
    if os.getppid() != parent: raise Stop()
    child = subprocess.Popen(sys.argv[4:], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print(child.pid, flush=True)
    deadline = time.monotonic() + limit
    while child.poll() is None and os.getppid() == parent and time.monotonic() < deadline:
        time.sleep(0.1)
except (Stop, OSError):
    pass
finally:
    if child is not None and child.poll() is None:
        child.terminate()
        try: child.wait(timeout=2)
        except subprocess.TimeoutExpired:
            child.kill(); child.wait()
    # Only remove the generated direct child of the system temp directory.
    if (os.path.dirname(root) == os.path.realpath('/tmp') and
            os.path.basename(root).startswith('mihomo-probe-')):
        shutil.rmtree(root, ignore_errors=True)
'''


def start_supervised(root, env, timeout):
    process = subprocess.Popen([sys.executable, '-c', SUPERVISOR, str(os.getpid()),
                                str(20 + 2 * timeout), str(root), MIHOMO, '-d', str(root),
                                '-f', str(root / 'config.yaml')],
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, env=env, start_new_session=True)
    try:
        ready, _, _ = select.select([process.stdout], [], [], 5)
        if not ready:
            raise ProbeError('isolated core supervisor timed out')
        line = process.stdout.readline(32)
        if not line.strip().isdigit():
            raise ProbeError('isolated core failed to start')
        return process, int(line)
    except BaseException:
        stop(process)
        raise


def stop(process):
    if process:
        try:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=3)
        except ProcessLookupError:
            pass
        finally:
            if process.stdout:
                process.stdout.close()


def run(node=None, region_only=False, provider_name=None, timeout=8, japan_only_openai=True):
    check_version()
    sock = production_socket()
    secret = os.environ.get('CLASH_API_SECRET', 'set-your-secret')
    config = load_config(CLASH_DIR / 'clash-verge.yaml')
    if node is None:
        group = unix_get(sock, '/proxies/' + quote(GROUP, safe=''), secret)
        node = group.get('now')
        if not isinstance(node, str) or not node:
            raise ProbeError('production current node unavailable')
    inventory = unix_get(sock, '/providers/proxies', secret)
    selected_provider, provider, expected_names = choose_provider(inventory, node, config)
    if provider_name is not None and provider_name != selected_provider:
        raise ProbeError('node is not a unique member of the requested provider')
    path = cache_path(CLASH_DIR, provider)
    try:
        before = path.stat()
        cache = path.read_bytes()
        after = path.stat()
    except OSError:
        raise ProbeError('cannot read provider cache') from None
    if (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size):
        raise ProbeError('provider cache changed while reading')
    validate_provider(provider, cache)
    port = free_port()
    process = None
    meter_started = False
    baseline = None
    with tempfile.TemporaryDirectory(prefix='mihomo-probe-', dir='/tmp') as temp:
        root = Path(temp)
        controller = root / 'control.sock'
        private_write(root / 'provider.yaml', cache)
        cfg = isolated_config(port, controller, provider, node)
        private_write(root / 'config.yaml', yaml.safe_dump(cfg, allow_unicode=True).encode())
        env = {'HOME': temp, 'TMPDIR': temp, 'PATH': '/usr/bin:/bin'}
        try:
            process, core_pid = start_supervised(root, env, timeout)
            group = wait_ready(process, controller, port, core_pid)
            verify_selection(group, node, expected_names)
            # Refuse a changed live inventory before sending any external request.
            latest_provider, _, latest = choose_provider(unix_get(sock, '/providers/proxies', secret), node, config)
            if selected_provider != latest_provider or collections.Counter(expected_names) != collections.Counter(latest):
                raise ProbeError('live provider changed before probe')
            meter_started = True
            try:
                baseline = traffic_sample(controller)
            except Exception:
                pass
            country = None
            colo = None
            region_error = None
            try:
                code, _, body = request_through_proxy(port, '/cdn-cgi/trace', timeout)
                parsed = parse_trace(code, body)
                country = None if parsed is None else parsed[0]
                colo = None if parsed is None else parsed[1]
                if country is None:
                    region_error = 'unrecognized trace response'
            except ProbeError:
                region_error = 'region request failed'
            openai_status = None
            openai_error = None
            # Only a confirmed non-Japan egress skips the OpenAI request; an
            # unknown region still gets it so reachability stays independent.
            skip_openai = region_only or (japan_only_openai and country is not None and country != 'JP')
            if not skip_openai:
                try:
                    openai_status, _, _ = request_through_proxy(port, '/backend-api/me', timeout)
                except ProbeError:
                    openai_error = 'OpenAI request failed'
            return {'country': country, 'colo': colo, 'region_error': region_error,
                    'openai_status': openai_status,
                    'openai_reachable': None if skip_openai else openai_status in (200, 401),
                    'openai_error': openai_error}
        finally:
            try:
                if meter_started:
                    try:
                        final_sample = traffic_sample(controller)
                    except Exception:
                        final_sample = None
                    try:
                        record_traffic(baseline, final_sample)
                    except Exception:
                        pass
            finally:
                stop(process)


def probe_node(provider_name, node_name, timeout=8, japan_only_openai=True):
    """Probe an exact unique provider node; timeout is seconds per HTTP request.

    Returns independent country and reachability evidence; a reachable OpenAI
    endpoint does not imply a known country or healthy account/model/stream.
    japan_only_openai (default) sends the OpenAI request only for a Japanese or
    unknown egress: a confirmed non-Japan egress is not tested and returns
    reachable=None with reason 'non-japan egress'. Invalid arguments and failed
    probes return reachable=False. Startup has its own bound. A normal error
    returns a sanitized result.
    """
    failure = {'country': None, 'reachable': False, 'reason': 'probe failed',
               'openai_status': None, 'region_error': None, 'openai_error': None}
    if (not isinstance(provider_name, str) or not provider_name or
            not isinstance(node_name, str) or not node_name or
            isinstance(timeout, bool) or not isinstance(timeout, (float, int)) or
            not 1 <= timeout <= 30 or not math.isfinite(timeout)):
        failure['reason'] = 'invalid probe arguments'
        return failure
    try:
        result = run(node_name, provider_name=provider_name, timeout=timeout,
                     japan_only_openai=japan_only_openai)
        reachable = result['openai_reachable']
        reason = 'ok'
        if result['region_error']:
            reason = result['region_error']
        if result['openai_error']:
            reason = result['openai_error']
        elif reachable is False:
            reason = 'unexpected OpenAI HTTP status'
        elif reachable is None and result['country'] not in (None, 'JP'):
            reason = 'non-japan egress'
        return {'country': result['country'], 'reachable': reachable,
                'reason': reason, 'openai_status': result['openai_status'],
                'region_error': result['region_error'], 'openai_error': result['openai_error']}
    except ProbeError as exc:
        failure['reason'] = str(exc)
        return failure
    except Exception:
        return failure


def main(argv=None):
    parser = argparse.ArgumentParser(description='Probe a provider node without changing production selection')
    parser.add_argument('--node', help='exact globally unique provider node name; defaults to OPENAI-JP current node')
    parser.add_argument('--region-only', action='store_true', help='send only the trace request')
    args = parser.parse_args(argv)
    def interrupt(_signum, _frame):
        raise Interrupted()
    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGHUP, interrupt)
    try:
        print(json.dumps(run(args.node, args.region_only), ensure_ascii=False))
        return 0
    except (ProbeError, Interrupted, KeyboardInterrupt):
        print(json.dumps({'error': 'probe failed or interrupted'}), file=sys.stderr)
        return 1
    except Exception:
        # Never expose values from configuration, URLs, proxy internals, or exceptions.
        print(json.dumps({'error': 'probe failed'}), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
