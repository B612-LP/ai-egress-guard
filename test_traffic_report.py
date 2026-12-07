import datetime as dt
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import traffic_report as report


class TrafficReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "traffic.jsonl"
        self.day = dt.date(2026, 12, 7)
        self.midnight = dt.datetime(2026, 12, 7, tzinfo=report.TZ).timestamp()

    def write(self, *records):
        self.path.write_bytes(b"\n".join(json.dumps(r).encode() if not isinstance(r, bytes) else r for r in records) + b"\n")

    def test_aggregation_unknown_and_damaged(self):
        self.write(
            {"timestamp": self.midnight + 1, "kind": "isolated_proxy", "quality": "measured", "upload_bytes": 10, "download_bytes": 20},
            {"timestamp": self.midnight + 2, "kind": "isolated_proxy", "quality": "partial", "upload_bytes": None, "download_bytes": 0},
            {"timestamp": self.midnight + 3, "kind": "production_http", "quality": "partial", "bytes": {"request_headers": 3, "upload_body": None, "response_headers": 5, "download_body": 8}},
            {"timestamp": self.midnight + 4, "kind": "provider_healthcheck", "quality": "unknown"},
            {"timestamp": self.midnight - 1, "kind": "isolated_proxy", "quality": "measured", "upload_bytes": 999, "download_bytes": 999},
            b"not json", b"\xff", {"timestamp": self.midnight, "kind": "isolated_proxy", "quality": "measured", "upload_bytes": -1, "download_bytes": 0},
        )
        data = report.summarize(self.path, self.day)
        self.assertEqual(data["damaged_lines"], 3)
        self.assertEqual(data["groups"]["isolated_proxy"]["counts"], {"measured": 1, "partial": 1, "unknown": 0})
        self.assertEqual(data["groups"]["isolated_proxy"]["fields"]["upload_bytes"], {"known_bytes": 10, "known_count": 1, "unknown_count": 1})
        self.assertEqual(data["groups"]["production_http"]["fields"]["upload_body"]["unknown_count"], 1)
        self.assertEqual(data["groups"]["production_http"]["directions"]["上行"], {"known_bytes": 3, "known_values": 1, "incomplete_records": 1})
        self.assertEqual(data["groups"]["production_http"]["directions"]["下行"]["known_bytes"], 13)
        self.assertIn("未知（无已知值）", report.render(data))
        self.assertIn("不能证明机场实际计费流量", report.render(data))
        self.assertIn("不代表已捕获所有调用", report.render(data))
        self.assertIn("不晚于当天零点", report.render(data))

    def test_day_boundary_and_blind_spot(self):
        self.write({"timestamp": self.midnight + 1, "kind": "provider_healthcheck", "quality": "unknown"},
                   {"timestamp": self.midnight + 86400, "kind": "provider_healthcheck", "quality": "unknown"})
        data = report.summarize(self.path, self.day)
        self.assertEqual(data["groups"]["provider_healthcheck"]["counts"]["unknown"], 1)
        self.assertIn("历史盲区", report.render(data))

    def test_since_inclusive_timezone_and_cli(self):
        for_write = lambda t, n: {"timestamp": t, "kind": "isolated_proxy", "quality": "measured", "upload_bytes": n, "download_bytes": n}
        self.write(for_write(self.midnight + 1, 100), for_write(self.midnight + 2, 10), for_write(self.midnight + 3, 1), b"invalid")
        since = dt.datetime.fromtimestamp(self.midnight + 2, dt.timezone.utc)
        data = report.summarize(self.path, self.day, since)
        self.assertEqual(data["groups"]["isolated_proxy"]["fields"]["upload_bytes"]["known_bytes"], 11)
        self.assertEqual(data["damaged_lines"], 1)
        self.assertIn("筛选造成历史盲区", report.render(data))
        self.assertIn(since.isoformat(), report.render(data))
        script = str(Path(report.__file__))
        ok = subprocess.run([sys.executable, script, "2026-12-07", "--file", str(self.path), "--since", since.isoformat()], capture_output=True, text=True)
        self.assertEqual(ok.returncode, 0)
        self.assertIn("11 B", ok.stdout)
        for invalid in ("2026-12-07T00:00:02", "", "invalid"):
            bad = subprocess.run([sys.executable, script, "--file", str(self.path), "--since", invalid], capture_output=True, text=True)
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("包含时区", bad.stderr)

    def test_empty_file_and_no_zero_fabricated(self):
        self.path.write_bytes(b"")
        text = report.render(report.summarize(self.path, self.day))
        self.assertIn("历史盲区", text)
        self.assertIn("未知（无已知值）", text)

    def test_cli_path_and_invalid_date(self):
        self.path.write_bytes(b"")
        script = Path(report.__file__)
        ok = subprocess.run([sys.executable, str(script), "2026-12-07", "--file", str(self.path)], capture_output=True, text=True)
        self.assertEqual(ok.returncode, 0)
        self.assertIn("2026-12-07", ok.stdout)
        bad = subprocess.run([sys.executable, str(script), "2026-02-30", "--file", str(self.path)], capture_output=True, text=True)
        self.assertNotEqual(bad.returncode, 0)
        missing = subprocess.run([sys.executable, str(script), "--file", str(self.path.parent / "missing")], capture_output=True, text=True)
        self.assertEqual(missing.returncode, 1)
        self.assertIn("无法读取", missing.stderr)


if __name__ == "__main__":
    unittest.main()
