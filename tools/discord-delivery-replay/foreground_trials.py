"""Run alternating foreground trials and compare the tails of their latency distributions."""

import argparse
import itertools
import json
import subprocess
import sys
from math import ceil
from pathlib import Path
from statistics import median

CASES = ("quiet", "draining", "global-limit", "route-limit", "simultaneous", "intake", "parked", "restart", "mixed", "shared-route")


def run_trials(directory, trials, samples):
    directory.mkdir(parents=True, exist_ok=True)
    for trial, observer, case in itertools.product(range(trials), (False, True), CASES):
        for direct in ([True, False] if trial % 2 == 0 else [False, True]):
            filename = directory / f"{case}-{int(observer)}-{trial}-{int(direct)}.json"
            if filename.exists():
                raise FileExistsError(f"Choose a fresh output directory to avoid mixing revisions: {filename}")
            cmd = [sys.executable, str(Path(__file__).with_name("foreground.py")), case, "--samples", str(samples)]
            if direct:
                cmd.append("--direct")
            if observer:
                cmd.append("--observer")
            result = subprocess.run(cmd, check=True, stdout=subprocess.PIPE, text=True)
            data = json.loads(result.stdout)
            filename.write_text(json.dumps(data), encoding="utf-8")


def compare(directory, trials):
    comparisons = []
    for observer, case, lane in itertools.product((False, True), CASES, ("ENFORCEMENT", "REPLY")):
        deltas = []
        sample_count = 0
        for trial in range(trials):
            pair = []
            for direct in (True, False):
                path = directory / f"{case}-{int(observer)}-{trial}-{int(direct)}.json"
                row = json.loads(path.read_text(encoding="utf-8"))
                if row["direct"] != direct or row["observer"] != observer or row["case"] != case:
                    raise ValueError(f"Incorrect trial metadata in {path}")
                pair.append(row["samples"][lane])
            # Compare exactly the submission indices eligible in both arms. Never
            # discard different observations then treat equal counts as a match.
            indices = [i for i, flags in enumerate(zip(pair[0]["eligible"], pair[1]["eligible"], strict=True))
                       if all(flags)]
            if not indices:
                raise ValueError(f"No matched eligible submissions in {case}")
            p99s = [sorted(arm["entry_ms"][i] for i in indices)[ceil(.99 * len(indices)) - 1] for arm in pair]
            sample_count += len(indices)
            deltas.append(p99s[1] - p99s[0])
        comparisons.append({
            "case": case, "observer": observer, "lane": lane, "samples_per_arm": sample_count,
            "paired_added_p99_ms": deltas, "median_added_p99_ms": median(deltas),
        })
    return comparisons


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--samples", type=int, default=128)
    parser.add_argument("--compare-only", action="store_true")
    args = parser.parse_args()
    if args.trials < 1 or args.samples < 1:
        parser.error("Use positive sample and trial counts")
    if not args.compare_only:
        run_trials(args.directory, args.trials, args.samples)
    rows = compare(args.directory, args.trials)
    print(json.dumps(rows, indent=2))
    if any(max(r["paired_added_p99_ms"]) >= 1 for r in rows):
        parser.exit(1, "At least one matched trial exceeded the 1 ms p99 admission budget\n")
