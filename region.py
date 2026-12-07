"""Offline region observation and scheduling policy; no network or persistence.

Create one record per (provider, stable node key), and persist it if desired with
``dataclasses.asdict``; reconstruct it with ``RegionRecord(**data)``.  Keys are
caller-supplied identities, not credentials, configuration or probe results.
Times and TTLs are Unix seconds.  The 6-hour TTL is a *suggested default*, not
a confirmed user preference; callers can pass another TTL explicitly.

Each record has a second layer on top of the region observation: an OpenAI
reachability verdict (``apply_openai`` / ``openai_due``) rechecked daily.
``is_usable`` requires both layers, a fresh Japan result and a reachable verdict.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import math


SUGGESTED_JAPAN_TTL = 6 * 60 * 60
JAPAN_RECHECK = 3 * 60 * 60
NON_JAPAN_RECHECK = 24 * 60 * 60
UNKNOWN_BACKOFF_INITIAL = 15 * 60
UNKNOWN_BACKOFF_MAX = 3 * 60 * 60
OPENAI_RECHECK = 24 * 60 * 60
# ISO 3166-1 alpha-2 assigned codes; unknown/reserved codes cannot count as
# valid non-Japan observations. Update this set when ISO assignments change.
_COUNTRIES = frozenset("""
AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ
BL BM BN BO BQ BR BS BT BV BW BY BZ CA CC CD CF CG CH CI CK CL CM CN CO CR
CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO FR
GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU
ID IE IL IM IN IO IQ IR IS IT JE JM JO JP KE KG KH KI KM KN KP KR KW KY KZ
LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO MP MQ
MR MS MT MU MV MW MX MY MZ NA NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF
PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW SA SB SC SD SE SG SH SI
SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO TR
TT TV TW TZ UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW
""".split())


@dataclass(frozen=True)
class RegionRecord:
    """Immutable observation state for one provider and stable node identity.

    ``last_valid_country`` is the last successful observation, not the latest
    attempt. An unknown attempt preserves it and the last Japan timestamp.
    The ``openai_*`` fields are the second layer: the last OpenAI reachability
    verdict (None when never probed), when it was checked and when to recheck.
    """

    provider: str
    node_key: str
    last_checked_at: float | None = None
    last_valid_country: str | None = None
    last_japan_at: float | None = None
    non_japan_streak: int = 0
    unknown_streak: int = 0
    next_check_at: float | None = None
    openai_reachable: bool | None = None
    openai_checked_at: float | None = None
    openai_next_check_at: float | None = None


def _number(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite non-negative number")
    try:
        valid = math.isfinite(value) and value >= 0
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError(f"{name} must be a finite non-negative number")
    return value


def _country(value):
    if not isinstance(value, str) or value not in _COUNTRIES:
        raise ValueError("country must be an assigned uppercase ISO 3166-1 alpha-2 code or None")
    return value


def _validate(record, now):
    _number(now, "now")
    if not isinstance(record, RegionRecord):
        raise ValueError("record must be a RegionRecord")
    for name in ("provider", "node_key"):
        value = getattr(record, name)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{name} must be a non-empty stable string")
    for name in ("non_japan_streak", "unknown_streak"):
        value = getattr(record, name)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{name} must be a non-negative integer")
    for name in ("last_checked_at", "last_japan_at", "next_check_at",
                 "openai_checked_at", "openai_next_check_at"):
        value = getattr(record, name)
        if value is not None:
            _number(value, name)
    if record.last_valid_country is not None:
        _country(record.last_valid_country)
    checked, japan = record.last_checked_at, record.last_japan_at
    if checked is None:
        if (record.last_valid_country is not None or japan is not None
                or record.non_japan_streak or record.unknown_streak
                or record.next_check_at is not None
                or record.openai_reachable is not None
                or record.openai_checked_at is not None
                or record.openai_next_check_at is not None):
            raise ValueError("unobserved record contains observation state")
        return
    if checked > now or (japan is not None and japan > checked):
        raise ValueError("record contains a future or out-of-order observation")
    if record.next_check_at is None or record.next_check_at <= checked:
        raise ValueError("observed record must have a later next_check_at")
    country = record.last_valid_country
    if country is None:
        if japan is not None or record.non_japan_streak or not record.unknown_streak:
            raise ValueError("invalid state without a valid country")
    elif country == "JP":
        if japan is None or record.non_japan_streak:
            raise ValueError("invalid Japan observation state")
    elif not record.non_japan_streak:
        raise ValueError("non-Japan observation requires a non-Japan streak")
    if not record.unknown_streak and country is None:
        raise ValueError("last observation must be valid or unknown")
    if not record.unknown_streak and country == "JP" and japan != checked:
        raise ValueError("latest Japan observation timestamp is inconsistent")
    reachable, openai_checked = record.openai_reachable, record.openai_checked_at
    openai_next = record.openai_next_check_at
    if reachable is not None and not isinstance(reachable, bool):
        raise ValueError("openai_reachable must be True, False or None")
    if (reachable is None) != (openai_checked is None):
        raise ValueError("openai_reachable and openai_checked_at must be set together")
    if openai_checked is None:
        if openai_next is not None:
            raise ValueError("openai_next_check_at requires an OpenAI observation")
        return
    if openai_checked > now:
        raise ValueError("record contains a future or out-of-order observation")
    if openai_next is None or openai_next <= openai_checked:
        raise ValueError("OpenAI observation must have a later openai_next_check_at")


def _next_check(now, delay):
    result = now + delay
    _number(result, "next_check_at")
    if result <= now:
        raise ValueError("now is too large to represent the next check")
    return result


def apply_observation(record, country_or_none, now):
    """Return a new record for an observation at ``now``, without mutating input.

    ``country_or_none`` is an assigned uppercase ISO 3166-1 alpha-2 code, or None when
    unknown. Unknowns do not count as valid non-Japan results, do not break the
    run of valid results, and never establish or refresh Japan. They retry
    with exponential 15-minute backoff capped at 3 hours, preventing hot scans.
    Three consecutive *valid* non-Japan observations schedule daily checks;
    unknown attempts between valid observations leave that valid streak intact.
    Raises ValueError for malformed data, invalid times or out-of-order updates.
    """
    _validate(record, now)
    if country_or_none is None:
        count = record.unknown_streak + 1
        # Cap the exponent before shifting even for untrusted persisted input.
        delay = min(UNKNOWN_BACKOFF_INITIAL * (2 ** min(count - 1, 4)),
                    UNKNOWN_BACKOFF_MAX)
        return replace(record, last_checked_at=now, unknown_streak=count,
                       next_check_at=_next_check(now, delay))
    country = _country(country_or_none)
    if country == "JP":
        return replace(record, last_checked_at=now, last_valid_country=country,
                       last_japan_at=now, non_japan_streak=0, unknown_streak=0,
                       next_check_at=_next_check(now, JAPAN_RECHECK))
    streak = record.non_japan_streak + 1
    interval = NON_JAPAN_RECHECK if streak >= 3 else JAPAN_RECHECK
    return replace(record, last_checked_at=now, last_valid_country=country,
                   non_japan_streak=streak, unknown_streak=0,
                   next_check_at=_next_check(now, interval))


def is_japan_eligible(record, now, ttl=SUGGESTED_JAPAN_TTL):
    """Whether the latest valid result is JP and is younger than ``ttl`` seconds.

    A non-Japan result disqualifies immediately; unknown results neither
    establish nor refresh eligibility. At exactly the TTL boundary it expires.
    Future or inconsistent observation timestamps and invalid TTLs raise ValueError.
    """
    _validate(record, now)
    _number(ttl, "ttl")
    return (record.last_valid_country == "JP" and record.last_japan_at is not None
            and now - record.last_japan_at < ttl)


def due(record, now):
    """Return whether this record needs a probe, including at the due boundary.

    New records are due immediately. Invalid data or future observations raise
    ValueError; a future next-check timestamp is expected and does not raise.
    """
    _validate(record, now)
    return record.next_check_at is None or now >= record.next_check_at


def apply_openai(record, reachable, now):
    """Return a new record with the OpenAI reachability ``reachable`` at ``now``.

    ``reachable`` is the caller's verdict for its OpenAI probe and must be a real
    bool; 1, 0, strings and None are rejected. The verdict is rechecked after
    ``OPENAI_RECHECK`` seconds and no region field is touched. Raises ValueError
    for malformed data or invalid times, and for a record without a region
    observation, which could not carry OpenAI state consistently.
    """
    _validate(record, now)
    if not isinstance(reachable, bool):
        raise ValueError("reachable must be a bool")
    if record.last_checked_at is None:
        raise ValueError("unobserved record contains observation state")
    return replace(record, openai_reachable=reachable, openai_checked_at=now,
                   openai_next_check_at=_next_check(now, OPENAI_RECHECK))


def openai_due(record, now):
    """Return whether the OpenAI reachability needs a recheck, boundary included.

    Records without an OpenAI verdict are due immediately. Invalid data or
    future observations raise ValueError, like ``due``.
    """
    _validate(record, now)
    return record.openai_checked_at is None or now >= record.openai_next_check_at


def is_usable(record, now, ttl=SUGGESTED_JAPAN_TTL):
    """Whether the node is usable as a standby: Japan-eligible and OpenAI-reachable.

    Both layers must hold at ``now``: ``is_japan_eligible`` with the same ``ttl``
    and an ``openai_reachable`` verdict of True. A failed or missing verdict
    disqualifies regardless of the region. Invalid data or TTLs raise ValueError.
    """
    _validate(record, now)
    _number(ttl, "ttl")
    return is_japan_eligible(record, now, ttl) and record.openai_reachable is True
