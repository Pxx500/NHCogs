"""Generate self-contained, JSON-safe test puzzles on a worker thread."""

# Numeric comparisons encode the individual puzzle rules and difficulty thresholds.
# ruff: noqa: PLR2004
from __future__ import annotations

import random
from itertools import combinations

SIX = range(6)
OPERATIONS = ("+1", "+2", "+3", "x2", "+5", "x3")


def generate(previous=None, count=2):
    rng = random.Random()
    puzzles = []
    for _ in range(count):
        kind = rng.choice([name for name in GENERATORS if name != previous])
        puzzles.append({"kind": kind, **GENERATORS[kind](rng)})
        previous = kind
    return puzzles


def _rats(rng):
    while True:
        counts = [1, 2, 3, 4, 5, rng.randint(2, 4)]
        rng.shuffle(counts)
        scores = [
            2 * n + 6 - counts[(i + 1) % 6] - counts[(i + 3) % 6] for i, n in enumerate(counts)
        ]
        if len(set(scores)) == len(SIX):
            rank = rng.randint(2, 4)
            return {
                "pens": [sum(1 << j for j in rng.sample(SIX, n)) for n in counts],
                "rank": rank,
                "answer": scores.index(sorted(scores, reverse=True)[rank - 1]),
            }


def _wiring(rng):
    rows = list(SIX)
    swaps = [0] * 6
    links = []
    start = rng.randrange(2)
    for k in range(8):
        pairs = list(range((k + start) % 2, 5, 2))
        if k not in (0, 7) and rng.randrange(3):
            pairs.pop(rng.randrange(len(pairs)))
        for i in pairs:
            swaps[rows[i]] += 1
            swaps[rows[i + 1]] += 1
            rows[i], rows[i + 1] = rows[i + 1], rows[i]
        links.append(pairs)
    # Force three distinct trips through the busiest wires.
    pins = rng.sample(list(SIX), 6)
    pins.sort(key=swaps.__getitem__, reverse=True)
    outputs = [rows.index(p) for p in pins]
    jump = [0] * 6
    for output, pin in zip(outputs, pins[1:] + pins[:1], strict=True):
        jump[output] = pin
    return {"links": links, "jump": jump, "start": pins[0], "answer": outputs[2]}


def _chickens(rng):
    majority = rng.randrange(16)
    a, b, c, d = rng.sample([1, 2, 4, 8], 4)
    parents = [majority ^ a, majority ^ b, majority ^ c ^ d]
    rng.shuffle(parents)
    result = majority ^ (2 if majority & 1 else 0)
    errors = rng.sample([1, 2, 4, 8], 3) + rng.sample([3, 5, 6, 9, 10, 12], 2)
    options = [result] + [result ^ e for e in errors]
    rng.shuffle(options)
    return {"parents": parents, "options": options, "answer": options.index(result)}


def _ink(rng):
    while True:
        tables = [rng.sample(SIX, 6) for _ in range(2)]
        steps = [1, 1, -1, -1, rng.choice([1, -1])]
        rng.shuffle(steps)
        route = [rng.randrange(6)]
        for k, step in enumerate(steps):
            t = tables[k % 2]
            route.append(t[route[-1]] if step > 0 else t.index(route[-1]))
        if (
            len(set(route)) >= 5
            and route[0] != route[-1]
            and all(x != y for x, y in zip(route[:-1], route[1:], strict=True))
        ):
            choices = rng.sample(SIX, 6)
            return {
                "tables": tables,
                "order": [rng.sample(SIX, 6) for _ in tables],
                "steps": steps,
                "start": route[0],
                "options": choices,
                "answer": choices.index(route[-1]),
            }


def _belts(rng):
    while True:
        cells = [rng.choices([-2, -1, 1, 2], k=2) for _ in SIX]
        station, belt = rng.randrange(6), 0
        trace = [(station, belt)]
        switches = 0
        for _ in range(8):
            delta = cells[station][belt]
            if delta < 0:
                belt = 1 - belt
                switches += 1
            station = (station + delta) % 6
            trace.append((station, belt))
        if len(set(trace)) == len(trace) and len({i for i, _ in trace}) >= 5 and switches >= 3:
            return {"cells": cells, "start": trace[0][0], "answer": station}


def _robots(rng):
    a = rng.randrange(32)
    b = a ^ sum(1 << i for i in rng.sample(range(5), 3))
    left = {v for v in range(32) if (a ^ v).bit_count() == 2}
    right = {v for v in range(32) if (b ^ v).bit_count() == 3}
    target = rng.choice(sorted(left & right))
    choices = [target] + rng.sample(sorted(left - right), 2) + rng.sample(sorted(right - left), 3)
    rng.shuffle(choices)
    return {"parents": [a, b], "options": choices, "answer": choices.index(target)}


def _machines(rng):
    while True:
        machines = [
            (
                rng.randrange(16, 65, 8),
                rng.randint(1, 5),
                rng.randrange(2),
                rng.randint(1, 4),
                rng.randrange(2),
                rng.randrange(10, 100),
            )
            for _ in SIX
        ]
        scores = [v * a // (1 + red) + 32 * (fans % 2) for v, a, red, fans, _, _ in machines]
        valid = [
            i for i, (*_, warning, serial) in enumerate(machines) if not (warning and serial % 2)
        ]
        if len(valid) != 4 or len(set(scores)) != len(SIX):
            continue
        valid.sort(key=scores.__getitem__, reverse=True)
        if (
            any(machines[i][2] for i in valid)
            and any(machines[i][4] for i in valid)
            and any(machines[i][3] % 2 for i in valid)
            and any(i not in valid and scores[i] > scores[valid[1]] for i in SIX)
        ):
            return {"machines": machines, "answer": valid[1]}


def _frogs(rng):
    # Plant a truth assignment, then reject clues admitting another solution.
    while True:
        honest = rng.randint(2, 4)
        truth = set(rng.sample(SIX, honest))
        pairs = [rng.choice(list(combinations([j for j in SIX if j != i], 2))) for i in SIX]
        if len(set(pairs)) != len(SIX) or len(set().union(*pairs)) != len(SIX):
            continue
        clues = [
            (a, b, ((a in truth) == (b in truth)) == (i in truth)) for i, (a, b) in enumerate(pairs)
        ]

        def consistent(candidate, clues=clues):
            return all(
                (((a in candidate) == (b in candidate)) == same) == (i in candidate)
                for i, (a, b, same) in enumerate(clues)
            )

        if sum(consistent(candidate) for candidate in combinations(SIX, honest)) == 1:
            start = rng.randrange(6)
            liars = [i % 6 for i in range(start, start + 6) if i % 6 not in truth]
            rank = rng.randrange(1, len(liars))
            return {
                "clues": clues,
                "honest": honest,
                "start": start,
                "rank": rank + 1,
                "answer": liars[rank],
            }


def _pasta(rng):
    while True:
        source, mask = rng.sample(range(64), 2)
        swap = rng.randrange(2)
        target = int(f"{source:06b}"[::-1], 2) ^ mask
        if swap:
            target = ((target & 7) << 3) | (target >> 3)
        if target not in (source, mask) and all(
            2 <= v.bit_count() <= 4 and v >> 3 != v & 7 for v in (source, mask, target)
        ):
            choices = [target] + [target ^ (1 << i) for i in rng.sample(SIX, 5)]
            rng.shuffle(choices)
            return {
                "parents": [source, mask],
                "options": choices,
                "swap": swap,
                "answer": choices.index(target),
            }


def _logistics(rng):
    while True:
        cells = [rng.sample(OPERATIONS, 6) for _ in range(8)]
        moves = [1] * 5 + [2] * 3
        rng.shuffle(moves)
        start = row = rng.randrange(6)
        initial = stock = rng.randint(3, 8)
        route = {row}
        taxes = down = 0
        rounded = False
        for col, move in zip(cells, moves, strict=True):
            op = col[row]
            stock = stock + int(op[1]) if op[0] == "+" else stock * int(op[1])
            if stock > 10:
                rounded |= bool(stock % 2)
                stock //= 2
                taxes += 1
            down += stock % 2
            row = (row + (move if stock % 2 else -move)) % 6
            route.add(row)
        if taxes >= 3 and rounded and len(route) >= 5 and 3 <= down <= 5:
            return {
                "cells": cells,
                "moves": moves,
                "start": start,
                "initial": initial,
                "answer": row,
            }


GENERATORS = {
    "rats": _rats,
    "wiring": _wiring,
    "chickens": _chickens,
    "ink": _ink,
    "belts": _belts,
    "robots": _robots,
    "machines": _machines,
    "frogs": _frogs,
    "pasta": _pasta,
    "logistics": _logistics,
}
