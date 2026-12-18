#!/bin/bash
# Install the resident guard and retire the former standby agent. No Clash writes.
set -euo pipefail
exec /usr/bin/python3 -B - "$(cd "$(dirname "$0")" && pwd)" <<'PY'
import fcntl
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
import yaml  # required by node_probe in the launchd interpreter

src = Path(sys.argv[1])
home = Path.home().resolve(strict=True)
bin_dir, state = home / '.dsh/bin', home / '.dsh/state'
agents = home / 'Library/LaunchAgents'
panel = home / 'Library/Application Support/SwiftBar/Plugins/status.30s.sh'
guard, scout = 'com.b612.ai-egress-guard', 'com.b612.ai-egress-scout'
domain = f'gui/{os.getuid()}'
plist = {label: agents / (label + '.plist') for label in (guard, scout)}
entry = bin_dir / 'ai-egress-guard.sh'
retired = (plist[scout], state / 'ai-egress-standbys.json', state / 'ai-egress-scout.lock')


def validate(path):
    if (path.resolve() != path or not path.is_relative_to(home) or path.is_symlink()
            or path.exists() and (not path.is_file() or path.stat().st_uid != os.getuid())):
        raise SystemExit(f'Refusing unexpected install target: {path}')


def loaded(label):
    result = subprocess.run(['launchctl', 'print', domain + '/' + label],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if result.returncode not in (0, 113):  # launchd: service not found
        raise RuntimeError(f'Cannot query launchd service {label}')
    return result.returncode == 0


def bootstrap(label):
    subprocess.run(['launchctl', 'bootstrap', domain, str(plist[label])], check=True)


def bootout(label):
    subprocess.run(['launchctl', 'bootout', domain + '/' + label], check=True)


# Read and validate every payload before touching existing services.
paths = {bin_dir / name: src / name for name in
         ('ai-egress-guard.sh', 'ai-egress-guard.py', 'node_probe.py', 'guard_events.py', 'local_network.py')}
paths[bin_dir / 'ai-egress-traffic-report.py'] = src / 'traffic_report.py'
paths[panel] = src / 'swiftbar' / panel.name
payload = {}
for dest, source in paths.items():
    data = source.read_bytes()
    if source.suffix == '.py':
        compile(data, str(source), 'exec')
    else:
        subprocess.run(['/bin/bash', '-n', str(source)], check=True)
    mode = 0o644 if source.name in ('node_probe.py', 'guard_events.py', 'local_network.py') else 0o755
    payload[dest] = (data, mode)

for path in (*payload, plist[guard], *retired):
    validate(path)
    path.parent.mkdir(parents=True, exist_ok=True)
config = plistlib.loads((src / 'launchd' / plist[guard].name).read_bytes())
config['ProgramArguments'] = ['/bin/bash', str(entry), 'monitor']
config['StandardOutPath'] = config['StandardErrorPath'] = str(home / 'Library/Logs/ai-egress-guard.launchd.log')
if config['Label'] != guard or config.get('KeepAlive') is not True or 'StartInterval' in config:
    raise SystemExit('Invalid resident guard definition')
for label, action in ((guard, 'monitor'), (scout, 'scout')):
    if plist[label].exists():
        old = plistlib.loads(plist[label].read_bytes())
        if old.get('Label') != label or old.get('ProgramArguments') != ['/bin/bash', str(entry), action]:
            raise SystemExit(f'Refusing to replace unrelated LaunchAgent: {label}')
        if label == guard and 'EnvironmentVariables' in old:
            config['EnvironmentVariables'] = old['EnvironmentVariables']
payload[plist[guard]] = (plistlib.dumps(config), 0o600)

# Do not interrupt an in-flight recovery or an old scout writing its cache.
locks = []
for path in (state / 'ai-egress.lock', state / 'ai-egress-scout.lock'):
    if path == retired[-1] and not path.exists():
        continue
    validate(path)
    lock = path.open('a')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit('Guard or scout is busy; retry after this check finishes')
    locks.append(lock)

active = [label for label in (scout, guard) if loaded(label)]
if any(not plist[label].exists() for label in active):
    raise SystemExit('Loaded agent has no rollback plist; inspect before deploying')
changed = [p for p, (data, mode) in payload.items() if not p.exists()
           or p.read_bytes() != data or p.stat().st_mode & 0o7777 != mode]
legacy = [p for p in retired if p.exists()]
if not changed and not legacy and active == [guard]:
    print('Resident guard already installed')
    sys.exit(0)

backup = Path(tempfile.mkdtemp(prefix='ai-egress-backup-', dir=state))
print('Local rollback snapshot:', backup, flush=True)
for path in (*payload, *legacy):
    if path.exists():
        shutil.copy2(path, backup / path.name)

stopped, touched = [], []
started = False
try:
    for label in active:
        bootout(label)
        stopped.append(label)
    for path in changed:
        data, mode = payload[path]
        with tempfile.TemporaryDirectory(prefix='.install-', dir=path.parent) as temp:
            staged = Path(temp) / path.name
            staged.write_bytes(data)
            staged.chmod(mode)
            validate(path)
            os.replace(staged, path)
        touched.append(path)
    for path in legacy:
        validate(path)
        path.unlink()  # already archived under the private snapshot
        touched.append(path)
    for lock in locks:
        lock.close()
    bootstrap(guard)
    started = True
    if not loaded(guard) or loaded(scout):
        raise RuntimeError('Unexpected launchd services after installation')
except BaseException:
    print('Installation failed; restoring previous deployment', file=sys.stderr)
    if started:
        bootout(guard)
    for path in reversed(touched):
        validate(path)
        previous = backup / path.name
        if previous.exists():
            shutil.copy2(previous, path)
        else:
            path.unlink(missing_ok=True)
    for lock in locks:
        lock.close()
    for label in reversed(stopped):
        bootstrap(label)
    raise
print('Installed one resident guard and SwiftBar panel; verify launchd and fresh health status.')
PY
