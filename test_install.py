"""Offline installer migration tests. Fake launchctl, HOME, payloads and YAML."""
import fcntl
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parent
GUARD = 'com.b612.ai-egress-guard'
SCOUT = 'com.b612.ai-egress-scout'
FAKE = '''#!/bin/bash
set -eu
case "$1" in
  print) [ -s "$HOME/${2##*/}" ] || exit 113 ;;
  bootout) label="${2##*/}"; echo "stop $label" >> "$HOME/events"
    [ "$label" != "${FAIL_STOP:-}" ] || exit 5
    : > "$HOME/$label" ;;
  bootstrap) label="${3##*/}"; label="${label%.plist}"
    echo "start $label" >> "$HOME/events"
    if [ "$label" = "${FAIL_START:-}" ] && [ ! -f "$HOME/failed" ]; then
        touch "$HOME/failed"; exit 5
    fi
    echo running > "$HOME/$label" ;;
  *) exit 10 ;;
esac
'''


class InstallerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.home = root / 'home & space'
        self.src = root / 'src'
        self.bin_dir = self.home / '.dsh/bin'
        self.agents = self.home / 'Library/LaunchAgents'
        self.state = self.home / '.dsh/state'
        self.cache = self.state / 'ai-egress-standbys.json'
        self.entry = self.bin_dir / 'ai-egress-guard.sh'
        for path in (self.bin_dir, self.agents, self.state, self.src):
            path.mkdir(parents=True)
        (self.src / 'yaml.py').touch()
        fake = self.src / 'launchctl'
        fake.write_text(FAKE)
        fake.chmod(0o700)
        for name in ('install.sh', 'ai-egress-guard.sh'):
            shutil.copyfile(ROOT / name, self.src / name)
        for name in ('launchd', 'swiftbar'):
            shutil.copytree(ROOT / name, self.src / name)
        for module in ('ai-egress-guard', 'node_probe', 'guard_events', 'local_network', 'traffic_report'):
            (self.src / (module + '.py')).write_text('# test module\n')

    def agent(self, label):
        return self.agents / (label + '.plist')

    def previous_install(self):
        self.entry.write_text('previous entry')
        self.cache.write_text('old cache')
        for label, command in ((GUARD, 'monitor'), (SCOUT, 'scout')):
            cfg = dict(Label=label, ProgramArguments=['/bin/bash', str(self.entry), command],
                       EnvironmentVariables={'LOCAL_ONLY': 'stub'}, StartInterval=30)
            self.agent(label).write_bytes(plistlib.dumps(cfg))
            (self.home / label).write_text('running')

    def install(self, ok=True, **flags):
        env = dict(PATH=f'{self.src}:/usr/bin:/bin', HOME=str(self.home), PYTHONPATH=str(self.src), **flags)
        result = subprocess.run(['/bin/bash', 'install.sh'], cwd=self.src, env=env,
                                text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        return result

    def test_single_guard_install_and_repeat(self):
        self.install()
        cfg = plistlib.loads(self.agent(GUARD).read_bytes())
        self.assertEqual(cfg['ProgramArguments'], ['/bin/bash', str(self.entry), 'monitor'])
        self.assertIs(cfg['KeepAlive'], True)
        self.assertNotIn('StartInterval', cfg)
        self.assertFalse(self.agent(SCOUT).exists())
        for name in ('guard_events.py', 'local_network.py', 'ai-egress-traffic-report.py'):
            self.assertEqual((self.bin_dir / name).read_text(), '# test module\n')
        self.install()
        self.assertEqual((self.home / 'events').read_text().splitlines(), [f'start {GUARD}'])

    def test_retire_scout_and_archive_cache(self):
        self.previous_install()
        self.install()
        self.assertFalse(self.agent(SCOUT).exists())
        self.assertFalse(self.cache.exists())
        backup, = self.state.glob('ai-egress-backup-*')
        self.assertEqual(backup.stat().st_mode & 0o777, 0o700)
        self.assertEqual((backup / self.cache.name).read_text(), 'old cache')
        self.assertTrue((backup / self.agent(SCOUT).name).is_file())
        self.assertEqual(plistlib.loads(self.agent(GUARD).read_bytes())['EnvironmentVariables'],
                         {'LOCAL_ONLY': 'stub'})
        self.assertEqual((self.home / 'events').read_text().splitlines(),
                         [f'stop {SCOUT}', f'stop {GUARD}', f'start {GUARD}'])

    def test_bootstrap_failure_restores_files_and_services(self):
        self.previous_install()
        self.install(ok=False, FAIL_START=GUARD)
        self.assertEqual(self.cache.read_text(), 'old cache')
        self.assertTrue(self.agent(SCOUT).is_file())
        self.assertIn('StartInterval', plistlib.loads(self.agent(GUARD).read_bytes()))
        self.assertEqual(self.entry.read_text(), 'previous entry')
        self.assertFalse((self.bin_dir / 'guard_events.py').exists())
        self.assertEqual((self.home / 'events').read_text().splitlines()[-2:],
                         [f'start {GUARD}', f'start {SCOUT}'])

    def test_failed_bootout_never_overwrites_payloads(self):
        self.previous_install()
        self.install(ok=False, FAIL_STOP=GUARD)
        self.assertEqual(self.entry.read_text(), 'previous entry')
        self.assertEqual(self.cache.read_text(), 'old cache')
        self.assertEqual((self.home / 'events').read_text().splitlines()[-1], f'start {SCOUT}')

    def test_busy_guard_aborts_before_stopping_services(self):
        self.previous_install()
        with (self.state / 'ai-egress.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.install(ok=False)
        self.assertFalse((self.home / 'events').exists())

    def test_reject_unexpected_cache_symlink(self):
        self.cache.symlink_to(self.entry)
        self.entry.write_text('preserve')
        self.install(ok=False)
        self.assertEqual(self.entry.read_text(), 'preserve')
        self.assertTrue(self.cache.is_symlink())
        self.assertFalse((self.home / 'events').exists())
