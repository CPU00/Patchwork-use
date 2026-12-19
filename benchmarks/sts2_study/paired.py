"""Compare one preregistered pair of controllers on matched, independent seeds."""

from __future__ import annotations

import argparse
import csv
import json
import math
from collections import Counter
from pathlib import Path
from statistics import median

OUTCOMES = {"win", "loss", "abandoned", "timeout", "takeover", "crash", "stuck"}


def _tail_root(k: int, n: int, tail: float) -> float:
    """Solve P(Binomial(n,p) >= k) = tail by bisection in p."""
    if not k:
        return 0.0
    log_terms = [math.lgamma(n + 1) - math.lgamma(i + 1) - math.lgamma(n - i + 1) for i in range(k, n + 1)]
    low, high = 0.0, 1.0
    for _ in range(48):
        p = (low + high) / 2
        a, b = math.log(p), math.log1p(-p)
        probability = math.fsum(math.exp(c + i * a + (n - i) * b) for i, c in enumerate(log_terms, k))
        if probability > tail:
            high = p
        else:
            low = p
    return low


def _exact(k: int, n: int, alpha: float) -> tuple[float, float]:
    if n == 0:
        return 0.0, 1.0
    return _tail_root(k, n, alpha / 2), 1 - _tail_root(n - k, n, alpha / 2)


def interval(gains: int, losses: int, n: int) -> tuple[float, float]:
    """Conservative 95% interval for paired win-rate difference, including zero discordances."""
    if min(gains, losses) < 0 or n < 1 or gains + losses > n:
        raise ValueError("invalid counts")
    # q=P(discordant), r=P(gain | discordant). Difference = q*(2r-1).
    # Combine two 97.5% Clopper-Pearson intervals by the union bound.
    q = _exact(gains + losses, n, 0.025)
    r = _exact(gains, gains + losses, 0.025)
    endpoints = [x * (2 * y - 1) for x in q for y in r]
    return min(endpoints), max(endpoints)


def compare(base: dict[str, int], candidate: dict[str, int]) -> dict:
    if not base or base.keys() != candidate.keys():
        raise ValueError("need identical nonempty seed sets")
    n = len(base)
    if any(v not in (0, 1) for arm in (base, candidate) for v in arm.values()):
        raise ValueError("expected binary wins")
    cells = Counter((base[s], candidate[s]) for s in base)
    g, l = cells[0, 1], cells[1, 0]
    return {
        "n": n,
        "base_wins": sum(base.values()),
        "candidate_wins": sum(candidate.values()),
        "both_win": cells[1, 1],
        "both_fail": cells[0, 0],
        "gains": g,
        "regressions": l,
        "delta_pp": round(100 * (g - l) / n, 4),
        "paired_ci95_pp": [round(x * 100, 4) for x in interval(g, l, n)],
    }


def score(schedule: Path, records: Path) -> dict:
    """One stratum per schedule. Reject repeated humans, missing pairs and post hoc restarts."""
    plan = json.loads(schedule.read_text(encoding="utf-8-sig"))
    for key in ("version", "character", "ascension", "rules", "budget", "cohort", "baseline", "candidate"):
        if not isinstance(plan.get(key), str) or not plan[key].strip():
            raise ValueError(f"missing {key}")
    seeds = plan["seeds"]
    if (
        not isinstance(seeds, list)
        or not seeds
        or any(not isinstance(s, str) or not s.strip() for s in seeds)
    ):
        raise ValueError("invalid seed schedule")
    if len(set(seeds)) != len(seeds):
        raise ValueError("duplicate schedule seed")
    arms = ("baseline", "candidate")
    wins: dict[str, dict[str, int]] = {k: {} for k in arms}
    detail = {k: Counter() for k in arms}
    durations: dict[str, list[float]] = {k: [] for k in arms}
    enrolled = set()
    with records.open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            seed, arm, status = row["seed"], row["arm"], row["outcome"]
            if arm not in arms or seed not in seeds or seed in wins[arm] or status not in OUTCOMES:
                raise ValueError("unknown or duplicate trial")
            if row["controller"] != plan[arm]:
                raise ValueError("controller mismatch")
            if plan["cohort"] != "agent" and arm == "baseline":
                player = row["participant"].strip()
                if not player or player in enrolled:
                    raise ValueError("one independent primary pair per participant")
                enrolled.add(player)
            seconds = float(row["wall_s"])
            if not math.isfinite(seconds) or seconds <= 0:
                raise ValueError("invalid duration")
            durations[arm].append(seconds)
            wins[arm][seed] = int(status == "win")
            detail[arm][status] += 1
    if any(set(w) != set(seeds) for w in wins.values()):
        raise ValueError("incomplete schedule: finish all pairs before scoring")
    return {
        "stratum": {k: v for k, v in plan.items() if k != "seeds"},
        "outcomes": detail,
        "median_wall_s": {k: median(v) for k, v in durations.items()},
        **compare(wins["baseline"], wins["candidate"]),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("schedule", type=Path)
    parser.add_argument("results", type=Path)
    args = parser.parse_args()
    print(json.dumps(score(args.schedule, args.results), indent=2, ensure_ascii=False))
