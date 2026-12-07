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


class OpenAILayerTests(unittest.TestCase):
    def setUp(self):
        self.start = 1_700_000_000
        self.empty = region.RegionRecord("provider-a", "stable-node-key")
        self.jp = region.apply_observation(self.empty, "JP", self.start)
        self.us = region.apply_observation(self.empty, "US", self.start)

    def probe(self, record, reachable, offset):
        return region.apply_openai(record, reachable, self.start + offset)

    def openai_fields(self, record):
        return (record.openai_reachable, record.openai_checked_at, record.openai_next_check_at)

    def test_usable_requires_japan_and_reachable(self):
        self.assertFalse(region.is_usable(self.empty, self.start))
        self.assertFalse(region.is_usable(self.jp, self.start))
        usable = self.probe(self.jp, True, 0)
        self.assertTrue(region.is_usable(usable, self.start))
        self.assertFalse(region.is_usable(self.probe(self.jp, False, 0), self.start))
        self.assertFalse(region.is_usable(self.probe(self.us, True, 0), self.start))
        self.assertFalse(region.is_usable(self.probe(self.us, False, 0), self.start))
        self.assertTrue(region.is_usable(usable, self.start + 6 * 3600 - 1))
        self.assertFalse(region.is_usable(usable, self.start + 6 * 3600))
        self.assertTrue(region.is_usable(usable, self.start + 10, 11))
        self.assertFalse(region.is_usable(usable, self.start + 10, 10))
        # A later region loss or a failed re-probe revokes usability.
        lost = region.apply_observation(usable, "US", self.start + 10)
        self.assertFalse(region.is_usable(lost, self.start + 10))
        failed = self.probe(usable, False, 10)
        self.assertFalse(region.is_usable(failed, self.start + 10))
        # Restoring the region alone does not revive a failed OpenAI verdict.
        restored = region.apply_observation(failed, "JP", self.start + 20)
        self.assertFalse(region.is_usable(restored, self.start + 20))
        revived = self.probe(restored, True, 30)
        self.assertTrue(region.is_usable(revived, self.start + 30))
        # Unknown region results keep both verdicts, matching is_japan_eligible.
        unknown = region.apply_observation(usable, None, self.start + 10)
        self.assertTrue(region.is_usable(unknown, self.start + 10))

    def test_openai_due_schedule_and_boundary(self):
        self.assertEqual(region.OPENAI_RECHECK, 24 * 3600)
        for record in (self.empty, self.jp, self.us):
            self.assertTrue(region.openai_due(record, self.start))
        checked = self.probe(self.jp, True, 0)
        self.assertEqual(self.openai_fields(checked), (True, self.start, self.start + 24 * 3600))
        self.assertFalse(region.openai_due(checked, self.start + 24 * 3600 - 1))
        self.assertTrue(region.openai_due(checked, self.start + 24 * 3600))
        again = self.probe(checked, False, 24 * 3600)
        self.assertEqual(self.openai_fields(again), (False, self.start + 24 * 3600, self.start + 48 * 3600))
        self.assertFalse(region.openai_due(again, self.start + 48 * 3600 - 1))
        # The region schedule is independent of the OpenAI schedule.
        self.assertEqual(checked.next_check_at, self.start + 3 * 3600)
        self.assertTrue(region.due(checked, self.start + 3 * 3600))
        self.assertFalse(region.openai_due(checked, self.start + 3 * 3600))

    def test_apply_openai_requires_real_bool(self):
        for value in (1, 0, 1.0, 0.0, 2, -1, "yes", "true", "", None, [], ()):
            with self.subTest(reachable=value), self.assertRaises(ValueError):
                self.probe(self.jp, value, 0)
        self.assertIs(self.probe(self.jp, True, 0).openai_reachable, True)
        self.assertIs(self.probe(self.jp, False, 0).openai_reachable, False)

    def test_apply_openai_rejects_bad_now_and_unobserved_record(self):
        for value in (None, True, -1, float("nan"), float("inf"), "1", 10**1000, 1e308):
            with self.subTest(now=value), self.assertRaises(ValueError):
                region.apply_openai(self.jp, True, value)
        # Like apply_observation, now may not precede the region observation.
        with self.assertRaises(ValueError):
            self.probe(self.jp, True, -1)
        # An unobserved record cannot carry OpenAI state, so it cannot be probed.
        with self.assertRaises(ValueError):
            self.probe(self.empty, True, 0)
        self.assertEqual(self.openai_fields(self.empty), (None, None, None))

    def test_apply_openai_is_pure_and_leaves_region_fields_alone(self):
        checked = self.probe(self.jp, True, 5)
        self.assertEqual(checked, replace(self.jp, openai_reachable=True,
                                          openai_checked_at=self.start + 5,
                                          openai_next_check_at=self.start + 5 + region.OPENAI_RECHECK))
        self.assertEqual(self.jp, region.apply_observation(self.empty, "JP", self.start))
        self.assertEqual(self.openai_fields(self.jp), (None, None, None))
        self.assertTrue(region.is_japan_eligible(checked, self.start + 5))
        self.assertFalse(region.is_usable(self.jp, self.start + 5))
        # Non-Japan records accept a verdict too; only the final gate refuses them.
        self.assertIs(self.probe(self.us, True, 5).openai_reachable, True)
        # The OpenAI fields survive a JSON round trip like the rest of the record.
        self.assertEqual(checked, region.RegionRecord(**json.loads(json.dumps(asdict(checked)))))

    def test_region_updates_preserve_openai_fields(self):
        checked = self.probe(self.jp, True, 5)
        expected = (True, self.start + 5, self.start + 5 + region.OPENAI_RECHECK)
        for index, country in enumerate(("JP", None, "US", None, "DE", "JP"), 1):
            with self.subTest(country=country):
                updated = region.apply_observation(checked, country, self.start + 10 * index)
                self.assertEqual(self.openai_fields(updated), expected)
                self.assertFalse(region.openai_due(updated, self.start + 10 * index))
        failed = self.probe(self.jp, False, 5)
        updated = region.apply_observation(failed, "JP", self.start + 100)
        self.assertEqual(self.openai_fields(updated), (False, expected[1], expected[2]))

    def test_corrupt_openai_state_rejected(self):
        checked = self.probe(self.jp, True, 10)
        now = self.start + 20
        corrupt = [
            replace(checked, openai_reachable=1),
            replace(checked, openai_reachable=0),
            replace(checked, openai_reachable=1.0),
            replace(checked, openai_reachable="yes"),
            replace(checked, openai_reachable=None),
            replace(checked, openai_checked_at=None),
            replace(checked, openai_checked_at=None, openai_next_check_at=None),
            replace(checked, openai_next_check_at=None),
            replace(checked, openai_next_check_at=checked.openai_checked_at),
            replace(checked, openai_next_check_at=checked.openai_checked_at - 1),
            replace(checked, openai_checked_at=now + 1),
            replace(checked, openai_checked_at=float("nan")),
            replace(checked, openai_checked_at=-1),
            replace(checked, openai_checked_at=True),
            replace(checked, openai_checked_at="1"),
            replace(checked, openai_next_check_at=float("inf")),
            replace(checked, openai_next_check_at=-5),
            replace(checked, openai_next_check_at=True),
            replace(self.jp, openai_next_check_at=now + 100),
            replace(self.empty, openai_reachable=True),
            replace(self.empty, openai_checked_at=now),
            replace(self.empty, openai_next_check_at=now),
            replace(self.empty, openai_reachable=True, openai_checked_at=now, openai_next_check_at=now + 1),
        ]
        readers = (region.due, region.openai_due, region.is_japan_eligible, region.is_usable)
        updates = (lambda r: region.apply_observation(r, "JP", now),
                   lambda r: region.apply_openai(r, True, now))
        for record in corrupt:
            for function in readers:
                with self.subTest(record=record, function=function.__name__), self.assertRaises(ValueError):
                    function(record, now)
            for function in updates:
                with self.subTest(record=record, action="update"), self.assertRaises(ValueError):
                    function(record)

    def test_old_json_without_openai_fields_loads(self):
        data = asdict(self.jp)
        for key in ("openai_reachable", "openai_checked_at", "openai_next_check_at"):
            del data[key]
        record = region.RegionRecord(**json.loads(json.dumps(data)))
        self.assertEqual(record, self.jp)
        self.assertEqual(self.openai_fields(record), (None, None, None))
        self.assertFalse(region.is_usable(record, self.start))
        self.assertTrue(region.openai_due(record, self.start))
        self.assertEqual(self.probe(record, True, 0), self.probe(self.jp, True, 0))
        legacy = region.RegionRecord(**{"provider": "p", "node_key": "n", "last_checked_at": self.start})
        self.assertEqual(self.openai_fields(legacy), (None, None, None))

    def test_ttl_validation_matches_is_japan_eligible(self):
        usable = self.probe(self.jp, True, 0)
        self.assertEqual(region.is_usable.__defaults__, region.is_japan_eligible.__defaults__)
        for record in (self.empty, self.jp, usable):
            for ttl in (None, True, -1, float("nan"), float("inf"), "1", 10**1000):
                with self.subTest(record=record, ttl=ttl):
                    with self.assertRaises(ValueError):
                        region.is_japan_eligible(record, self.start, ttl)
                    with self.assertRaises(ValueError):
                        region.is_usable(record, self.start, ttl)
            for ttl in (0, 1, 6 * 3600, 7 * 3600):
                expected = region.is_japan_eligible(record, self.start, ttl) and record.openai_reachable is True
                self.assertEqual(region.is_usable(record, self.start, ttl), expected)


if __name__ == "__main__":
    unittest.main()
