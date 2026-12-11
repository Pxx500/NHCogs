"""Report user-visible drift between baseline and candidate capture sets."""

import argparse
import difflib
import json
from pathlib import Path


def serialized(payload):
    return json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True).splitlines()


def compare(baseline, candidate):
    old, new = baseline["events"], candidate["events"]
    count = 0
    for name in sorted(old.keys() | new.keys()):
        if old.get(name) == new.get(name):
            continue
        count += 1
        print(f"\n{name}")
        for line in difflib.unified_diff(serialized(old.get(name)), serialized(new.get(name)),
                                         fromfile="approved", tofile="candidate", lineterm=""):
            print(line)
    print(f"{count} changed scenarios across {len(old.keys() | new.keys())} compared")
    return count


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    args = parser.parse_args()
    baseline = json.loads(args.baseline.read_bytes())
    candidate = json.loads(args.candidate.read_bytes())
    raise SystemExit(1 if compare(baseline, candidate) else 0)
