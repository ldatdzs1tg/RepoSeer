"""Cutoff-only release features for the separate 12-month inactivity target."""

import math
import statistics
from datetime import datetime

from packaging.version import InvalidVersion, Version

from reposeer.contracts.identity import add_calendar_months

SCHEMA_VERSION = "release-inactivity-features-v1"
# name, transform, definition, unit, hypothesis about label 1 (no new version)
FEATURE_SPECS = (
    ("package_age_days", "log1p", "Days since the first release; requires a complete lifetime census", "days", "Age distinguishes new projects from established release cycles; direction is empirical."),
    ("releases_total", "log1p", "Number of distinct version identifiers released by cutoff; requires lifetime coverage", "versions", "A sustained release history may indicate an established maintenance process."),
    ("days_since_latest_release", "log1p", "Whole days since the most recent pre-cutoff release", "days", "Longer silence may signal greater near-term inactivity."),
    ("release_count_3m", "log1p", "New versions in the preceding 3 calendar months", "versions", "Recent publishing activity may indicate lower inactivity risk."),
    ("release_count_6m", "log1p", "New versions in the preceding 6 calendar months", "versions", "Medium-term frequency helps distinguish a recent burst from sustained activity."),
    ("release_count_12m", "log1p", "New versions in the preceding 12 calendar months", "versions", "The past annual release rate supplies a baseline for the next year."),
    ("release_count_previous_12m", "log1p", "Versions between 24 and 12 months before cutoff", "versions", "Provides the earlier baseline for detecting slowing or accelerating releases."),
    ("active_release_months_12m", "log1p", "Number of distinct UTC calendar months with a release in the past year", "months", "Releases spread across months may indicate more sustained activity than one burst."),
    ("recent_release_share_3m", "identity", "release_count_3m / release_count_12m", "fraction", "Shows whether recent publishing is increasing or fading relative to the whole year."),
    ("release_growth_log_ratio", "identity", "log((release_count_12m + 1) / (release_count_previous_12m + 1))", "log ratio", "Negative growth may indicate a slowing project; +1 smoothing handles zero counts."),
    ("median_release_gap_days_24m", "log1p", "Median gap between consecutive releases in the past 24 months; needs at least two releases", "days", "A normally slow release cycle can explain a long current silence."),
    ("release_gap_cv_24m", "log1p", "Population standard deviation / mean of release gaps in the past 24 months; needs at least three releases and a positive mean gap", "ratio", "Irregular publishing may differ from a stable release schedule; direction is empirical."),
    ("recency_to_median_gap_ratio", "log1p", "days_since_latest_release / max(median_release_gap_days_24m, 1 day)", "ratio", "Measures how overdue a release is relative to the package's usual cadence."),
    ("prerelease_fraction_12m", "identity", "Fraction of past-year versions parsed as prereleases; missing if any version is not PEP 440 parseable", "fraction", "Experimental release patterns may differ from stable ones; direction is empirical."),
)
FEATURE_NAMES = tuple(spec[0] for spec in FEATURE_SPECS)
LOG_FEATURE_INDICES = tuple(i for i, spec in enumerate(FEATURE_SPECS) if spec[1] == "log1p")


def dt(timestamp):
    return datetime.fromisoformat(timestamp.replace("Z", "+00:00"))


def compute_features(releases, cutoff, *, lifetime_complete=True, window_24m_complete=True):
    """Only records available by cutoff can contribute. Twelve-month coverage is required by the caller."""
    unique = {}
    for row in releases:
        at = row["available_at"]
        if at <= cutoff and (row["version"] not in unique or at < unique[row["version"]]["available_at"]):
            unique[row["version"]] = row
    before = sorted(unique.values(), key=lambda r: r["available_at"])
    if not before:
        raise ValueError("no releases available at cutoff")
    boundaries = {n: add_calendar_months(cutoff, -n) for n in (3, 6, 12, 24)}
    recent = [r for r in before if boundaries[12] < r["available_at"]]
    if not recent:
        raise ValueError("recently active cohort requires a release in the past year")
    counts = {n: sum(r["available_at"] > boundaries[n] for r in before) for n in (3, 6, 12)}
    prior = sum(boundaries[24] < r["available_at"] <= boundaries[12] for r in before)
    times = [dt(r["available_at"]) for r in before if r["available_at"] > boundaries[24]]
    gaps = [(b - a).total_seconds() / 86400 for a, b in zip(times, times[1:], strict=False)]
    median = statistics.median(gaps) if gaps and window_24m_complete else None
    mean = statistics.mean(gaps) if gaps else 0
    cv = statistics.pstdev(gaps) / mean if len(gaps) >= 2 and mean > 0 and window_24m_complete else None
    recency = max(0, (dt(cutoff) - dt(before[-1]["available_at"])).days)
    try:
        prerelease = sum(Version(r["version"]).is_prerelease for r in recent) / len(recent)
    except InvalidVersion:
        prerelease = None
    return {
        "package_age_days": max(0, (dt(cutoff) - dt(before[0]["available_at"])).days) if lifetime_complete else None,
        "releases_total": len(before) if lifetime_complete else None,
        "days_since_latest_release": recency,
        "release_count_3m": counts[3], "release_count_6m": counts[6], "release_count_12m": counts[12],
        "release_count_previous_12m": prior if window_24m_complete else None,
        "active_release_months_12m": len({r["available_at"][:7] for r in recent}),
        "recent_release_share_3m": counts[3] / counts[12],
        "release_growth_log_ratio": math.log((counts[12] + 1) / (prior + 1)) if window_24m_complete else None,
        "median_release_gap_days_24m": median, "release_gap_cv_24m": cv,
        "recency_to_median_gap_ratio": recency / max(median, 1) if median is not None else None,
        "prerelease_fraction_12m": prerelease,
    }
