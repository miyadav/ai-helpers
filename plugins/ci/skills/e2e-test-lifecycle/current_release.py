#!/usr/bin/env python3
"""Resolve the current OpenShift development release from the Sippy API.

Lifecycle work (promotion, seeding, Component Readiness views) is scoped to the
*current development release* — defined here as the **oldest main-line release
that has not yet gone GA**. This is deliberately NOT the same as
`fetch-releases --latest`, which returns the highest-numbered release and may be
a pre-GA stream that is too new to have meaningful history.

Why this matters: querying Sippy for the wrong release returns an empty result
with no error, which is easy to misread as "this test has no history." Resolving
the release deterministically from `/api/releases` removes the guess.

Exit codes:
  0  success (release printed to stdout)
  1  error (network, no releases, unparseable response)
"""

import argparse
import json
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone

SIPPY_RELEASES_URL = "https://sippy.dptools.openshift.org/api/releases"


def fetch_releases() -> dict:
    """Fetch all release data from the Sippy API."""
    try:
        with urllib.request.urlopen(SIPPY_RELEASES_URL, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        print(f"Error: HTTP {e.code} from Sippy API: {e.reason}", file=sys.stderr)
        sys.exit(1)
    except urllib.error.URLError as e:
        print(f"Error: Failed to connect to Sippy API: {e.reason}", file=sys.stderr)
        print("Check network connectivity to sippy.dptools.openshift.org.", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


def _version_key(release: str) -> tuple:
    """Sort key so '4.9' < '4.10' < '5.0' numerically, not lexically."""
    return tuple(int(part) for part in release.split("."))


def _parse_ga(value: str):
    """Parse a Sippy GA date (e.g. '2025-06-17T00:00:00Z'); None if unparseable."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    # A date-only or offset-less value parses naive; treat it as UTC so it can be
    # compared against an aware "now".
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def resolve_lineage(data: dict, current: str) -> list:
    """Ordered ancestry of `current` (inclusive), newest first.

    Walks each release's `previous_release` attribute from `release_attrs`.
    Sibling / parallel lines are not reachable by walking `previous_release`,
    so a release such as 5.0 (a parallel fork of 4.22) never appears in 4.23's
    lineage even though it has GA'd. When `previous_release` is absent, fall
    back to the next-lower main-line X.Y version so the walk still terminates on
    ordinary linear data. The returned chain is what every GA-relative seeding
    rule measures against — maturity is counted along the current development
    release's own ancestry, never across sibling lines.
    """
    attrs = data.get("release_attrs", {}) or {}
    mainline = sorted(
        (r for r in data.get("releases", []) if re.match(r"^\d+\.\d+$", r)),
        key=_version_key,
    )
    chain: list = []
    seen: set = set()
    r = current
    while r and r not in seen:
        seen.add(r)
        chain.append(r)
        prev = (attrs.get(r) or {}).get("previous_release") or ""
        if not prev:
            lower = [m for m in mainline if _version_key(m) < _version_key(r)]
            prev = lower[-1] if lower else ""
        r = prev
    return chain


def most_recent_ga_on_line(data: dict, current: str):
    """Newest GA'd ancestor on `current`'s lineage: the maturity baseline.

    This is the authoritative "most recent GA" for the recently-added rule. A
    GA'd *sibling* line (for example 5.0 relative to 4.23) is excluded because
    it is not an ancestor of `current`. Returns {"release", "date"} or None.
    """
    now = datetime.now(timezone.utc)
    ga_dates = data.get("ga_dates", {})
    past = []
    for r in resolve_lineage(data, current):
        ga = _parse_ga(ga_dates.get(r, ""))
        if ga is not None and ga <= now:
            past.append((r, ga))
    if not past:
        return None
    rel, ga = max(past, key=lambda x: x[1])
    return {"release": rel, "date": ga.date().isoformat()}


def ga_count_since_on_line(data: dict, current: str, first_appearance: str) -> int:
    """Count GA'd ancestors on `current`'s lineage whose GA date is strictly
    after `first_appearance` (YYYY-MM-DD). This is the deterministic input to the
    active -> stable age rule (">= 2 OCP releases since first appearance").
    Sibling-line GAs are not on the lineage and therefore never counted.
    """
    fa = _parse_ga(first_appearance)
    if fa is None:
        raise ValueError(f"unparseable first_appearance date: {first_appearance!r}")
    now = datetime.now(timezone.utc)
    ga_dates = data.get("ga_dates", {})
    count = 0
    for r in resolve_lineage(data, current):
        ga = _parse_ga(ga_dates.get(r, ""))
        if ga is not None and ga <= now and ga > fa:
            count += 1
    return count


def resolve_current_release(data: dict) -> dict:
    """Return the oldest main-line release that has not yet gone GA.

    A release counts as GA'd only if it has a GA date in the past. Releases with
    no GA date, or a GA date in the future, are still in development. Among those,
    the oldest (lowest version) is the current development release — the one whose
    tests are actively accumulating the history lifecycle decisions rely on.
    """
    now = datetime.now(timezone.utc)
    releases = data.get("releases", [])
    ga_dates = data.get("ga_dates", {})

    # Main-line OCP releases only: 'X.Y'. Excludes okd, aro, presubmits, streams.
    ocp = sorted(
        (r for r in releases if re.match(r"^\d+\.\d+$", r)),
        key=_version_key,
    )
    if not ocp:
        print("Error: No main-line OCP releases found in Sippy API.", file=sys.stderr)
        sys.exit(1)

    pre_ga = []
    for r in ocp:
        ga = _parse_ga(ga_dates.get(r, ""))
        if ga is None or ga > now:
            pre_ga.append(r)

    if pre_ga:
        chosen = pre_ga[0]  # oldest, because `ocp` is sorted ascending
        return {"release": chosen, "ga": None, "pre_ga_releases": pre_ga}

    # Every known release has already GA'd. "Oldest not-yet-GA" is undefined, so
    # fall back to the newest release and say so on stderr rather than guessing.
    newest = ocp[-1]
    print(
        f"Warning: all main-line releases have GA'd; falling back to newest ({newest}).",
        file=sys.stderr,
    )
    return {"release": newest, "ga": ga_dates.get(newest), "pre_ga_releases": []}


def main():
    parser = argparse.ArgumentParser(
        description="Resolve the current OpenShift development release "
        "(oldest main-line release not yet GA) from the Sippy API.",
    )
    parser.add_argument(
        "--format",
        choices=["plain", "json"],
        default="plain",
        help="Output format (default: plain prints just the release string). "
        "json also includes the lineage and most-recent-GA baseline.",
    )
    parser.add_argument(
        "--release",
        help="Override the current release (default: resolved from the API). "
        "Affects --most-recent-ga and --ga-since.",
    )
    parser.add_argument(
        "--most-recent-ga",
        action="store_true",
        help="Print the maturity baseline — the newest GA'd ancestor on the "
        "current release's lineage — as '<release> <YYYY-MM-DD>', then exit. "
        "This, not the globally latest GA, is 'the most recent GA' for the "
        "recently-added rule; sibling lines that have GA'd are excluded.",
    )
    parser.add_argument(
        "--ga-since",
        metavar="YYYY-MM-DD",
        help="Print how many GA'd ancestors on the current release's lineage "
        "have a GA date after this test's first-appearance date, then exit. "
        "This is the deterministic count for the active -> stable age rule.",
    )
    args = parser.parse_args()

    data = fetch_releases()
    current = args.release or resolve_current_release(data)["release"]

    if args.most_recent_ga:
        baseline = most_recent_ga_on_line(data, current)
        if baseline is None:
            print(
                f"Error: no GA'd ancestor on {current}'s lineage.", file=sys.stderr
            )
            sys.exit(1)
        print(f"{baseline['release']} {baseline['date']}")
        return

    if args.ga_since:
        print(ga_count_since_on_line(data, current, args.ga_since))
        return

    result = resolve_current_release(data)
    if args.format == "json":
        result["lineage"] = resolve_lineage(data, result["release"])
        result["most_recent_ga"] = most_recent_ga_on_line(data, result["release"])
        print(json.dumps(result, indent=2))
    else:
        print(result["release"])


if __name__ == "__main__":
    main()
