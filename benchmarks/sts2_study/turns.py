"""Sealed one-turn puzzles. Synthetic, deterministic and deliberately not a game emulator."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from random import Random

# cost, damage, block. No hidden effects or triggered abilities in this restricted model.
CARDS = {"strike": (1, 6, 0), "defend": (1, 0, 5), "wave": (1, 5, 5), "twin": (1, 10, 0)}
ARMS = {"fresh": 0, "last8": 8, "long": 128, "longer": 512}
RULES = (
    "单回合简化题。只用 current，history 是已结束的其他战斗。"
    "hand 按零起始编号。每张最多一次。cards 依次是费用、伤害、格挡。"
    "enemies 每项为生命和攻击，索引固定，生命归零不能再被选中也不会进攻。"
    "可随时停牌，存活敌人的攻击总额减累计格挡，最低为零。没有其他效果。"
    "先最小化实际损失生命（上限为自身生命），再最小化敌人剩余生命总和。"
    "仅返回完整动作数组，例如 [[0,1],[2,null]]，有伤害的牌必须指定敌人，无伤害必须填 null。"
    "空数组表示立即结束。"
)
Move = tuple[int, int | None]
Plan = tuple[Move, ...]


@dataclass(frozen=True)
class Turn:
    hp: int
    energy: int
    hand: tuple[str, ...]
    enemies: tuple[tuple[int, int], ...]


def generate(rng: Random) -> Turn:
    return Turn(
        rng.randint(2, 20),
        rng.randint(1, 3),
        tuple(rng.choices(list(CARDS), k=5)),
        tuple((rng.randint(3, 18), rng.randint(1, 15)) for _ in range(2)),
    )


def enumerate_turn(t: Turn) -> Iterator[tuple[Plan, tuple[int, int]]]:
    """Include end turn at every prefix, preserve duplicate card instances by index."""

    def visit(path: Plan, hp: tuple[int, ...], block: int) -> Iterator[tuple[Plan, tuple[int, int]]]:
        incoming = sum(enemy[1] for enemy, h in zip(t.enemies, hp, strict=True) if h > 0)
        yield path, (min(t.hp, max(0, incoming - block)), sum(hp))
        if not any(hp):
            return
        remaining = t.energy - sum(CARDS[t.hand[i]][0] for i, _ in path)
        for i, card in enumerate(t.hand):
            cost, damage, guard = CARDS[card]
            if cost > remaining or any(i == played for played, _ in path):
                continue
            if damage == 0:
                yield from visit((*path, (i, None)), hp, block + guard)
            else:
                for j, h in enumerate(hp):
                    if h:
                        nxt = list(hp)
                        nxt[j] = max(0, h - damage)
                        yield from visit((*path, (i, j)), tuple(nxt), block + guard)

    yield from visit((), tuple(e[0] for e in t.enemies), 0)


def certificate(t: Turn) -> dict:
    leaves = dict(enumerate_turn(t))
    value = min(leaves.values())
    optimal = [path for path, v in leaves.items() if v == value]
    first_moves = {p[0] if p else None for p in optimal}
    return {
        "scope": "restricted_one_turn_only",
        "current": asdict(t),
        "cards": CARDS,
        "optimal_first_moves": len(first_moves),
        "plans": len(leaves),
        "optimal_count": len(optimal),
        "best_losses": value,
        "witness": optimal[0],
        "survival_impossible_this_turn": value[0] == t.hp,
    }


def suite(count: int, seed: int) -> list[Turn]:
    if count <= 0:
        raise ValueError("count must be positive")
    rng = Random(seed)
    return [generate(rng) for _ in range(count)]


def packets(turns: list[Turn], seed: int) -> Iterator[tuple[str, int, dict]]:
    """Opaque ids keep arm names and solution keys out of model input."""
    rng = Random(seed + 1)
    order = [(i, a) for i in range(len(turns)) for a in ARMS]
    rng.shuffle(order)
    for i, arm in order:
        history_rng = Random(f"{seed}:{i}:other_fights")
        # Reverse chronological generation keeps the most recent suffix identical.
        history = [asdict(generate(history_rng)) for _ in range(ARMS[arm])]
        yield arm, i, {"rules": RULES, "cards": CARDS, "history": history[::-1], "current": asdict(turns[i])}


def export(folder: Path, turns: list[Turn], seed: int) -> None:
    folder.mkdir(parents=True, exist_ok=False)
    index = {}
    for seq, (arm, i, payload) in enumerate(packets(turns, seed)):
        name = f"p{seq:05}"
        index[name] = [arm, i]
        (folder / f"{name}.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf8")
    (folder / "key.json").write_text(
        json.dumps({"seed": seed, "count": len(turns), "index": index}), encoding="utf8"
    )


def parse_plan(actions: object) -> Plan | None:
    if not isinstance(actions, list):
        return None
    path = []
    for action in actions:
        if (
            not isinstance(action, list)
            or len(action) != 2
            or type(action[0]) is not int
            or (action[1] is not None and type(action[1]) is not int)
        ):
            return None
        path.append((action[0], action[1]))
    return tuple(path)


def grade(key: dict, answers: dict) -> dict:
    """Missing or malformed trials are failures, never silently dropped."""
    turns = suite(key["count"], key["seed"])
    leaves = [dict(enumerate_turn(t)) for t in turns]
    index = key["index"]
    if not isinstance(answers, dict) or set(answers) - set(index):
        raise ValueError("unknown answer id or invalid answers")
    if Counter((a, i) for a, i in index.values()) != Counter((a, i) for a in ARMS for i in range(len(turns))):
        raise ValueError("incomplete packet index")
    result = {arm: Counter(total=len(turns)) for arm in ARMS}
    solved = {arm: set() for arm in ARMS}
    for name, (arm, i) in index.items():
        row = result[arm]
        plan = parse_plan(answers.get(name))
        if plan is None or plan not in leaves[i]:
            row["missing" if name not in answers else "invalid"] += 1
            continue
        value = leaves[i][plan]
        best = min(leaves[i].values())
        row["valid"] += 1
        row["excess_hp_loss_on_valid"] += value[0] - best[0]
        if value[0] == turns[i].hp and best[0] < turns[i].hp:
            row["avoidable_death"] += 1
        if value == best:
            row["optimal"] += 1
            solved[arm].add(i)
    for arm in ARMS:
        result[arm]["lost_vs_fresh"] = len(solved["fresh"] - solved[arm])
        result[arm]["gained_vs_fresh"] = len(solved[arm] - solved["fresh"])
    return result


def describe(turns: list[Turn]) -> dict:
    certs = [certificate(t) for t in turns]
    return {
        "cases": len(certs),
        "plans": sum(c["plans"] for c in certs),
        "forced_deaths": sum(c["survival_impossible_this_turn"] for c in certs),
        "multiple_optima": sum(c["optimal_count"] > 1 for c in certs),
        "multiple_first_moves": sum(c["optimal_first_moves"] > 1 for c in certs),
        "example_forced": next((c for c in certs if c["survival_impossible_this_turn"]), None),
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--export", type=Path)
    mode.add_argument("--score", nargs=2, type=Path, metavar=("KEY", "ANSWERS"))
    p.add_argument("--count", type=int, default=64)
    p.add_argument("--seed", type=int, default=20261219)
    args = p.parse_args()
    if args.score:
        print(
            json.dumps(
                grade(*(json.loads(path.read_text(encoding="utf-8-sig")) for path in args.score)), indent=2
            )
        )
    else:
        cases = suite(args.count, args.seed)
        if args.export:
            export(args.export, cases, args.seed)
        print(json.dumps(describe(cases), indent=2))
