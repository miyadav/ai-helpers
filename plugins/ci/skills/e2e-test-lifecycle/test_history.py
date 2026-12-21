#!/usr/bin/env python3
"""Classify a test's Sippy history into a typed verdict, not a raw ``[]``.

``ci:fetch-test-report`` reads Sippy's pre-computed pass rate over a **7-day
window per release**. An empty result from it is ambiguous — it can mean any of:

  1. wrong release (the test's history lives under a different release),
  2. a renamed or misspelled test name (exact-match finds nothing), or
  3. a real, correctly-named test that simply did not run in the last 7 days.

Reading that empty ``[]`` as "no history / not promotable" is the trap this
helper exists to prevent. It queries Sippy for the exact name, and on a miss
retries with a substring ("contains") query to see whether similarly-named
tests exist, then emits one of four verdicts with a stable exit code:

Exit codes / verdicts:
  0  found              exact name present with runs in the window
  2  nothing-in-window  exact name known to Sippy but 0 runs in the 7-day window
  3  likely-renamed     exact name absent, but similarly-named tests exist
  4  not-found          neither exact nor similar names found in this release
  1  error              network / unexpected response

For a definitive answer about whether a test *exists at all* and *when it first
appeared* (across all releases, not just a 7-day window), use
``bigquery-ci-data:jobs-and-tests`` — Sippy alone cannot distinguish "wrong
release" from "never ran." Treat verdicts 3 and 4 as "confirm in BigQuery,"
never as "no history."
"""

import argparse
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

SIPPY_API_BASE = "https://sippy.dptools.openshift.org/api"
SIPPY_RELEASES_URL = "https://sippy.dptools.openshift.org/api/releases"

VERDICT_EXIT = {
    "found": 0,
    "nothing-in-window": 2,
    "likely-renamed": 3,
    "not-found": 4,
}


def _get(url: str):
    try:
        with urllib.request.urlopen(urllib.request.Request(url), timeout=30) as resp:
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
    return tuple(int(part) for part in release.split("."))


def _parse_ga(value: str):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def resolve_current_release() -> str:
    """Oldest main-line release not yet GA — mirrors current_release.py."""
    data = _get(SIPPY_RELEASES_URL)
    now = datetime.now(timezone.utc)
    ga_dates = data.get("ga_dates", {})
    ocp = sorted(
        (r for r in data.get("releases", []) if re.match(r"^\d+\.\d+$", r)),
        key=_version_key,
    )
    if not ocp:
        print("Error: No main-line OCP releases found in Sippy API.", file=sys.stderr)
        sys.exit(1)
    for r in ocp:
        ga = _parse_ga(ga_dates.get(r, ""))
        if ga is None or ga > now:
            return r
    return ocp[-1]


def _query(test_name: str, release: str, operator: str) -> list:
    filter_param = json.dumps({
        "items": [{
            "columnField": "name",
            "operatorValue": operator,
            "value": test_name,
        }],
    })
    params = urllib.parse.urlencode({"release": release, "filter": filter_param})
    data = _get(f"{SIPPY_API_BASE}/tests/v2?{params}")
    if not isinstance(data, list):
        print("Error: Unexpected API response format (expected a JSON array).", file=sys.stderr)
        sys.exit(1)
    return data


def _search_term(test_name: str) -> str:
    """A distinctive substring for the fallback 'contains' query.

    Strip bracketed tags ([sig-x], [Serial], [Suite:...]) and collapse spaces, so
    a rename that only changed a tag still matches on the descriptive text.
    """
    stripped = re.sub(r"\[[^\]]*\]", " ", test_name)
    stripped = re.sub(r"\s+", " ", stripped).strip()
    return stripped or test_name


def classify(test_name: str, release: str) -> dict:
    exact = _query(test_name, release, "equals")
    if exact:
        row = exact[0]
        runs = (row.get("current_runs", 0) or 0) + (row.get("previous_runs", 0) or 0)
        if runs > 0:
            return {
                "verdict": "found",
                "release": release,
                "name": row.get("name", test_name),
                "current_runs": row.get("current_runs", 0),
                "current_pass_percentage": row.get("current_pass_percentage"),
                "previous_runs": row.get("previous_runs", 0),
            }
        return {
            "verdict": "nothing-in-window",
            "release": release,
            "name": row.get("name", test_name),
            "note": "Name is known to Sippy but recorded 0 runs in the 7-day "
                    "window. Not the same as 'no history' — confirm first "
                    "appearance via bigquery-ci-data:jobs-and-tests.",
        }

    # Exact miss: look for near-matches before concluding anything.
    term = _search_term(test_name)
    similar = _query(term, release, "contains")
    candidates = []
    seen = set()
    for t in similar:
        name = t.get("name")
        if name and name != test_name and name not in seen:
            seen.add(name)
            candidates.append(name)
    if candidates:
        return {
            "verdict": "likely-renamed",
            "release": release,
            "search_term": term,
            "candidates": candidates[:20],
            "note": "Exact name not found, but similarly-named tests exist. The "
                    "test may have been renamed. Confirm via ci-test-mapping and "
                    "bigquery-ci-data:jobs-and-tests.",
        }

    return {
        "verdict": "not-found",
        "release": release,
        "search_term": term,
        "note": "No exact or similar name found in this release's 7-day window. "
                "This does NOT prove the test has no history — it may live under "
                "a different release or simply not have run recently. Confirm "
                "existence and first appearance with "
                "bigquery-ci-data:jobs-and-tests before treating it as new.",
    }


def main():
    parser = argparse.ArgumentParser(
        description="Classify a test's Sippy history into a typed verdict "
        "(found / nothing-in-window / likely-renamed / not-found).",
    )
    parser.add_argument("test_name", help="The full test name to look up.")
    parser.add_argument(
        "--release",
        default=None,
        help="OpenShift release (e.g. 5.1). If omitted, the current development "
        "release (oldest main-line release not yet GA) is resolved automatically.",
    )
    parser.add_argument(
        "--format",
        choices=["json", "summary"],
        default="json",
        help="Output format (default: json).",
    )
    args = parser.parse_args()

    release = args.release
    if release is None:
        release = resolve_current_release()
        print(f"Using current development release: {release}", file=sys.stderr)

    result = classify(args.test_name, release)

    if args.format == "summary":
        print(f"verdict: {result['verdict']}")
        print(f"release: {result['release']}")
        if result.get("name"):
            print(f"name:    {result['name']}")
        if result.get("candidates"):
            print("candidates:")
            for c in result["candidates"]:
                print(f"  - {c}")
        if result.get("note"):
            print(f"note:    {result['note']}")
    else:
        print(json.dumps(result, indent=2))

    sys.exit(VERDICT_EXIT[result["verdict"]])


if __name__ == "__main__":
    main()
