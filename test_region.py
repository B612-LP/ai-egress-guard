"""Offline tests for the standalone region cache policy."""

from dataclasses import asdict, replace
import json
import unittest

import region


class RegionPolicyTests(unittest.TestCase):
    def setUp(self):
        self.empty = region.RegionRecord("provider-a", "stable-node-key")
        self.start = 1_700_000_000

    def observe(self, record, country, offset):
        return region.apply_observation(record, country, self.start + offset)

    def test_new_record_and_identity_round_trip(self):
        self.assertTrue(region.due(self.empty, self.start))
        self.assertFalse(region.is_japan_eligible(self.empty, self.start))
        a = self.observe(self.empty, "JP", 0)
        b = region.RegionRecord("provider-b", "stable-node-key")
        c = region.RegionRecord("provider-a", "other-node-key")
        cache = {(r.provider, r.node_key): r for r in (a, b, c)}
        self.assertEqual(len(cache), 3)
        self.assertEqual(a, region.RegionRecord(**json.loads(json.dumps(asdict(a)))))
        self.assertIsNone(self.empty.last_checked_at)  # immutable pure update

    def test_japan_ttl_recheck_and_boundary(self):
        record = self.observe(self.empty, "JP", 0)
        self.assertEqual(record.next_check_at, self.start + 3 * 3600)
        self.assertFalse(region.due(record, self.start + 3 * 3600 - 1))
        self.assertTrue(region.due(record, self.start + 3 * 3600))
        self.assertTrue(region.is_japan_eligible(record, self.start + 6 * 3600 - 1))
        self.assertFalse(region.is_japan_eligible(record, self.start + 6 * 3600))
        self.assertFalse(region.is_japan_eligible(record, self.start, 0))
        self.assertTrue(region.is_japan_eligible(record, self.start + 10, 11))
        self.assertFalse(region.is_japan_eligible(record, self.start + 10, 10))
        refreshed = self.observe(record, "JP", 3 * 3600)
        self.assertEqual(refreshed.last_japan_at, self.start + 3 * 3600)
        self.assertTrue(region.is_japan_eligible(refreshed, self.start + 6 * 3600))

    def test_non_japan_revokes_immediately_and_three_valid_results_go_daily(self):
        record = self.observe(self.empty, "JP", 0)
        for index, country in enumerate(("US", "FR", "GB"), 1):
            record = self.observe(record, country, index * 100)
            self.assertEqual(record.non_japan_streak, index)
            self.assertFalse(region.is_japan_eligible(record, self.start + index * 100))
            expected = 24 * 3600 if index >= 3 else 3 * 3600
            self.assertEqual(record.next_check_at, self.start + index * 100 + expected)
        again = self.observe(record, "US", 400)
        self.assertEqual(again.next_check_at, self.start + 400 + 24 * 3600)
        restored = self.observe(again, "JP", 500)
        self.assertEqual(restored.non_japan_streak, 0)
        self.assertTrue(region.is_japan_eligible(restored, self.start + 500))
        self.assertEqual(restored.next_check_at, self.start + 500 + 3 * 3600)

    def test_unknown_never_establishes_or_refreshes_japan(self):
        unknown = self.observe(self.empty, None, 0)
        self.assertFalse(region.is_japan_eligible(unknown, self.start))
        self.assertIsNone(unknown.last_japan_at)
        self.assertEqual(unknown.non_japan_streak, 0)
        jp = self.observe(unknown, "JP", 10)
        unknown = self.observe(jp, None, 100)
        self.assertEqual(unknown.last_japan_at, self.start + 10)
        self.assertTrue(region.is_japan_eligible(unknown, self.start + 100))
        self.assertFalse(region.is_japan_eligible(unknown, self.start + 10 + 6 * 3600))
        non_jp = self.observe(unknown, "US", 200)
        unknown = self.observe(non_jp, None, 300)
        self.assertEqual(unknown.last_japan_at, self.start + 10)
        self.assertFalse(region.is_japan_eligible(unknown, self.start + 300))
        self.assertEqual(unknown.non_japan_streak, 1)

    def test_unknown_preserves_valid_streak_and_uses_bounded_backoff(self):
        record = self.observe(self.empty, "US", 0)
        offset = 0
        for expected in (900, 1800, 3600, 7200, 10800, 10800, 10800):
            offset += 1
            record = self.observe(record, None, offset)
            self.assertEqual(record.next_check_at, self.start + offset + expected)
            self.assertFalse(region.due(record, self.start + offset))
            self.assertTrue(region.due(record, self.start + offset + expected))
            self.assertEqual(record.non_japan_streak, 1)
        record = self.observe(record, "US", offset + 1)
        self.assertEqual(record.unknown_streak, 0)
        self.assertEqual(record.non_japan_streak, 2)
        record = self.observe(record, None, offset + 2)
        self.assertEqual(record.next_check_at, self.start + offset + 2 + 900)
        record = self.observe(record, "DE", offset + 3)
        self.assertEqual(record.non_japan_streak, 3)
        self.assertEqual(record.next_check_at, self.start + offset + 3 + 86400)

    def test_reject_bad_now_and_ttl(self):
        for value in (None, True, -1, float("nan"), float("inf"), "1", 10**1000):
            with self.subTest(now=value):
                with self.assertRaises(ValueError):
                    region.due(self.empty, value)
            with self.subTest(ttl=value):
                with self.assertRaises(ValueError):
                    region.is_japan_eligible(self.empty, self.start, value)
        with self.assertRaises(ValueError):
            region.apply_observation(self.empty, "JP", 1e308)

    def test_reject_bad_country_and_identity(self):
        for value in ("jp", " JAPAN ", "", "J", "JP1", "日本", "ZZ", "XX", "XK", 123, True):
            with self.subTest(country=value), self.assertRaises(ValueError):
                self.observe(self.empty, value, 0)
        for provider, node in (("", "node"), ("p", "  "), (None, "node"), ("p", 3)):
            with self.subTest(provider=provider, node=node), self.assertRaises(ValueError):
                region.due(region.RegionRecord(provider, node), self.start)

    def test_future_observations_and_corrupt_records_rejected(self):
        jp = self.observe(self.empty, "JP", 10)
        for function in (lambda r: region.due(r, self.start),
                         lambda r: region.is_japan_eligible(r, self.start),
                         lambda r: region.apply_observation(r, "US", self.start)):
            with self.assertRaises(ValueError):
                function(jp)
        corrupt = [
            None, {},
            replace(self.empty, last_japan_at=self.start),
            replace(self.empty, non_japan_streak=1),
            replace(jp, last_japan_at=self.start + 11),
            replace(jp, last_japan_at=None),
            replace(jp, non_japan_streak=1),
            replace(jp, next_check_at=None),
            replace(jp, next_check_at=self.start + 10),
            replace(jp, next_check_at=float("nan")),
            replace(jp, last_valid_country="jp"),
            replace(jp, last_valid_country="US", non_japan_streak=0),
            replace(jp, unknown_streak=-1),
            replace(jp, unknown_streak=True),
        ]
        for record in corrupt:
            with self.subTest(record=record), self.assertRaises(ValueError):
                region.due(record, self.start + 20)


if __name__ == "__main__":
    unittest.main()
