"""Render the SwiftBar menu offline. No actions, system settings or live sockets."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest


PLUGIN = Path(__file__).parent / 'swiftbar' / 'status.30s.sh'
STUBS = r'''
ls() { echo /mock/socket; }
curl() {
    [[ "${!#}" == http://localhost/proxies/OPENAI-JP ]] || return 1
    printf '%s' "$GROUP"
}
pmset() { printf "Now drawing from 'Battery Power'\nBattery 78%%\nSleepDisabled 1\n"; }
'''


class MenuTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.state = self.home / '.dsh/state'
        self.state.mkdir(parents=True)
        (self.home / '.local/state').mkdir(parents=True)
        daemon = self.home / '.local/bin/dsh-awake-daemon'
        daemon.parent.mkdir()
        daemon.write_text('#!/bin/sh\necho lid=open\n')
        daemon.chmod(0o700)
        self.now = time.time()
        self.node = '[Test] 🇯🇵 Japan 01'
        allowed = {self.node: 'test', 'B': 'test', 'C': 'backup', 'other': 'backup'}
        (self.state / 'ai-egress-jp.json').write_text(json.dumps(allowed))
        self.record = dict(version=4, node=self.node, status='healthy',
                           checked_at=self.now, success_at=self.now)

    def render(self):
        (self.state / 'ai-egress.json').write_text(json.dumps(self.record))
        group = dict(now=self.node, all=[self.node, 'B', 'C', 'REJECT', 'foreign'])
        result = subprocess.run(['/bin/bash'], text=True, check=True, capture_output=True,
                                env=dict(PATH=os.environ['PATH'], HOME=str(self.home),
                                         GROUP=json.dumps(group), LC_ALL='en_US.UTF-8'),
                                input=STUBS + PLUGIN.read_text().replace('/usr/bin/pmset', 'pmset'))
        self.assertEqual(result.stderr, '')
        return result.stdout

    def test_compact_menu_and_actions(self):
        rows = [dict(node=name, success_at=self.now) for name in (self.node, 'B', 'B', 'C', 'other', 'REJECT', 'foreign')]
        rows[1]['success_at'] -= 901
        rows[2]['success_at'] -= 901
        rows[3]['success_at'] -= 1800
        (self.state / 'ai-egress-standbys.json').write_text(json.dumps(dict(version=4, candidates=rows)))
        menu = self.render()
        self.assertTrue(menu.startswith('🟢\n'))
        self.assertIn('当前节点\t🇯🇵 Japan 01 |', menu)
        self.assertIn('备用节点\t1 个 |', menu)
        self.assertIn('电池供电\t78%', menu)
        self.assertNotIn('最近动作', menu)
        self.assertEqual(menu.count('--合盖'), 4)
        self.assertEqual(menu.count('bash=/usr/bin/tail'), 3)
        self.assertIn('/awake param1=toggle ', menu)
        self.assertIn('/awake param1=lid param2=toggle ', menu)
        self.assertIn('/ai-egress-guard.sh terminal=false refresh=true', menu)
        self.assertIn('--刷新面板 | refresh=true', menu)

    def test_reject_overrides_last_healthy_and_stale_state(self):
        self.node = 'REJECT'
        for record in (self.record, {}):
            self.record = record
            menu = self.render()
            self.assertTrue(menu.startswith('🔴\n'))
            self.assertIn('已阻断', menu)

    def test_local_offline_only_claims_block_with_live_reject(self):
        self.record['status'] = 'local_offline'
        self.assertIn('本机断网', self.render())
        self.assertNotIn('已阻断', self.render())
        self.node = self.record['node'] = 'REJECT'
        self.assertIn('本机断网，已阻断', self.render())

    def test_blocked_requires_live_reject(self):
        self.record['status'] = 'blocked'
        self.assertNotIn('已阻断', self.render())

    def test_missing_allowlist_cannot_show_green(self):
        (self.state / 'ai-egress-jp.json').unlink()
        self.assertIn('未获准出口', self.render())

    def test_old_cache_is_not_counted(self):
        cache = dict(version=3, candidates=[dict(node='B', success_at=self.now)])
        (self.state / 'ai-egress-standbys.json').write_text(json.dumps(cache))
        self.assertIn('备用节点\t— |', self.render())

    def test_long_node_cannot_expand_or_add_menu_commands(self):
        self.node = '日本' * 80 + '07|v123'
        menu = self.render()
        self.assertIn('…07 |', menu)
        self.assertIn('tooltip="' + self.node.replace('|', '｜') + '"', menu)
        self.assertTrue(menu.startswith('🟡\n'))
        self.node = 'x|bash=bad\n--oops\t" bash=bad \\n'
        line, = [s for s in self.render().splitlines() if s.startswith('当前节点')]
        self.assertEqual(line.count('|'), 1)
        self.assertEqual(line.count('"'), 2)
        self.assertNotIn('\\', line)

    def test_health_requires_fresh_record_for_exact_node(self):
        self.record['node'] = '[Other] 🇯🇵 Japan 01'
        self.assertIn('已换节点', self.render())
        self.record.update(node=self.node, checked_at=self.now - 181)
        self.assertIn('等待探测', self.render())
        self.record.clear()
        self.assertTrue(self.render().startswith('🟡\n'))
        self.node = ''
        self.assertTrue(self.render().startswith('⚪️\n'))

    def test_alerts_take_priority_over_paused_switches(self):
        (self.home / '.local/state/lid-dim.off').touch()
        menu = self.render()
        self.assertTrue(menu.startswith('🌗\n'))
        self.assertIn('--合盖熄屏 | checked=false', menu)
        (self.home / '.local/state/dsh-keepawake.off').touch()
        self.assertTrue(self.render().startswith('💤\n'))
        for status, icon in [('probe_failed', '🟡'), ('interrupted', '🟡'),
                             ('control_error', '⚪️'), ('scanning', '🟡')]:
            self.record['status'] = status
            self.assertTrue(self.render().startswith(icon + '\n'), status)
