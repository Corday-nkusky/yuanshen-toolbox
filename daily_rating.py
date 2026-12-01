"""详细成绩单的分级回放。每个 LevelHistory 只接收同一玩家同一级别的完成局。"""

import hashlib
import math
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from datetime import date
from itertools import groupby

import core


# 同一类事件跨级竞争时比较相对门槛，三种单项纪录同优先。
STATES = {
    "few": (0, "sayu-pillow"),
    "no_ref": (1, "xingqiu-note"),
    "calm": (2, "zhongli-tea", "venti-hum", "woyanisha-hum"),
    "deep_cell": (3, "keqing-focus"),
    "good": (4, "klee-like", "yoimiya-wink"),
    "chain": (5, "yelan-dice"),
    "nflead": (6, "lynette-palms"),
    "harvest": (7, "itto-haul"),
    "vault": (8, "paimon-chest"),
    "rec_time": (9, "sayu-sprint"),
    "rec_bvs": (9, "xiao-dash"),
    "rec_stnb": (9, "furina-cup"),
    "rec_hold": (10, "navia-blast"),
    "split": (11, "navia-hearts"),
    "double": (12, "itto-victory"),
    "triple": (13, "mualani-cheer"),
}
# 依次为同格 PB 之间的完成量、同级单项纪录之间的完成量、AVG 匹配的 BV 半径。
LEVEL_RULES = {"b": (120, 1200, 2), "i": (25, 550, 5), "e": (10, 200, 10)}
METRICS = ("time", "bvs", "stnb")
METRIC_NAMES = {"time": "用时", "bvs": "3BV/s", "stnb": "STNB"}
EPS = 1e-8
STICKER_NAMES = frozenset(stem for _, *choices in STATES.values() for stem in choices)


def metric(game, key, level):
    if key == "time":
        return game["time"]
    if key == "bvs":
        return game["bv"] / game["time"]
    value = game.get("stnb")
    return core.stnb_of(game["bv"], game["time"], level) if value is None else value


def stamp(game):
    return game.get("t0") or game.get("mtime") or 0


def _quantile(values, fraction):
    return sorted(values)[math.ceil(len(values) * fraction) - 1]


def _cutoff(previous, minimum, quantile, floor):
    return max(floor, _quantile(previous, quantile)) if len(previous) >= minimum else floor


@dataclass
class Award:
    kind: str
    weight: float = 0
    badge: str = ""

    def rank(self, level, rated, total):
        return STATES[self.kind][0], self.weight, rated, total, core.LEVELS.index(level)

    def sticker(self, day, level):
        _, *choices = STATES[self.kind]
        if len(choices) == 1:
            return choices[0]
        code = {"b": "BEG", "i": "INT", "e": "EXP"}[level]
        seed = ("%s|%s|%s" % (day, code, self.kind)).encode("ascii")
        return choices[hashlib.sha256(seed).digest()[0] % len(choices)]


@dataclass
class RecordWait:
    games: int
    active_days: int


@dataclass
class GridHit:
    bv: int
    games: int
    days: int
    chain: int
    nf_gain: float


class Cell:
    def __init__(self):
        self.count = self.at_best = 0
        self.best = math.inf
        self.day = 0
        self.only_fl = False

    def update(self, ordinal, games, bv, former_flag_best, details):
        fastest = min(g["time"] for g in games)
        hit = None
        if fastest < self.best - EPS:
            if self.count >= 2:
                chain = 0
                if details and len(games) >= 2:
                    best = self.best
                    for moment, batch in groupby(sorted(games, key=stamp), key=stamp):
                        t = min(g["time"] for g in batch)
                        if moment and t < best - EPS:
                            chain += 1
                            best = t
                nf_gain = 1 - fastest / former_flag_best if former_flag_best else 0
                hit = GridHit(bv, self.count - self.at_best, ordinal - self.day, chain, nf_gain)
            self.best, self.day, self.at_best = fastest, ordinal, self.count + len(games)
            self.only_fl = all(g.get("style") == "fl" for g in games
                               if abs(g["time"] - fastest) <= EPS)
        elif abs(fastest - self.best) <= EPS and self.only_fl:
            self.only_fl = all(g.get("style") == "fl" for g in games
                               if abs(g["time"] - fastest) <= EPS)
        self.count += len(games)
        return hit


class RecentSpeed:
    """每个历史日先合并同风格、相邻 BV，以免同一天因多个 BV 被算作多个参照日。"""

    def __init__(self, radius):
        self.radius = radius
        self.days = deque(maxlen=14)
        self.gains = deque(maxlen=20)

    def assess(self, games):
        cells = defaultdict(list)
        for g in games:
            style = g.get("style")
            if style in ("nf", "fl"):
                cells[style, g["bv"]].append(g["bv"] / g["time"])
        expanded = {}
        matched = above = 0
        actual = expected = 0.0
        for (style, bv), speeds in cells.items():
            total = sum(speeds)
            refs = [day[style, bv] for day in self.days if (style, bv) in day]
            count = sum(n for n, _ in refs)
            if len(refs) >= 3 and count >= 8:
                reference = sum(s for _, s in refs) / count
                matched += len(speeds)
                actual += total
                expected += len(speeds) * reference
                above += sum(v > reference for v in speeds)
            for near in range(bv - self.radius, bv + self.radius + 1):
                n, s = expanded.get((style, near), (0, 0.0))
                expanded[style, near] = n + len(speeds), s + total
        self.days.append(expanded)
        if matched < 4 or matched * 10 < len(games) * 7:
            return None, False, 0
        gain = actual / expected - 1
        bar = max(.02, _quantile(self.gains, .75)) if len(self.gains) >= 8 else .05
        self.gains.append(gain)
        return gain, above * 3 >= matched * 2 and gain >= bar, gain - bar


class LevelHistory:
    """按活跃日向前回放，阈值和比较对象只取今日以前的数据。"""

    def __init__(self, level):
        self.level = level
        self.cell_floor, self.record_floor, radius = LEVEL_RULES[level]
        self.speed = RecentSpeed(radius)
        self.cells = defaultdict(Cell)
        self.flag_counts = Counter()
        self.level_bests = {}
        self.played = self.active_days = 0
        self.depths = deque(maxlen=60)
        self.record_waits = deque(maxlen=20)
        self.opportunities = deque(maxlen=30)
        self.opportunity_days = self.most_hits = 0

    def _grids(self, ordinal, games, details):
        by_bv = defaultdict(list)
        for g in games:
            by_bv[g["bv"]].append(g)
        hits = []
        opportunities = 0
        for bv in sorted(by_bv):
            group = by_bv[bv]
            overall = self.cells[bv, "all"]
            opportunities += overall.count >= 2
            nf = [g for g in group if g.get("style") == "nf"]
            if nf:
                nf_cell = self.cells[bv, "nf"]
                nf_time = min(g["time"] for g in nf)
                overtake = (overall.only_fl and self.flag_counts[bv] >= 2 and nf_cell.count >= 2
                            and nf_time < overall.best - EPS
                            and all(nf_time < g["time"] - EPS for g in group if g.get("style") != "nf"))
                hit = nf_cell.update(ordinal, nf, bv, overall.best if overtake else 0, details)
                if hit:
                    hits.append(hit)
            hit = overall.update(ordinal, group, bv, 0, details)
            if hit:
                hits.append(hit)
            self.flag_counts[bv] += sum(g.get("style") == "fl" for g in group)
        return hits, opportunities

    def _records(self, games, details):
        changes = {}
        winners = Counter()
        for key in METRICS:
            values = [metric(g, key, self.level) for g in games]
            best = min(values) if key == "time" else max(values)
            prev = self.level_bests.get(key)
            if prev:
                old, end_count, index = prev
                delta = old - best if key == "time" else best - old
                if delta <= EPS:
                    continue
                if self.active_days >= 5 and self.played >= 20:
                    changes[key] = RecordWait(self.played - end_count, self.active_days - index - 1)
                    if details:
                        for i, value in enumerate(values):
                            if abs(value - best) <= EPS:
                                winners[i] += 1
            self.level_bests[key] = best, self.played + len(games), self.active_days
        return changes, max(winners.values(), default=0)

    def assess(self, day, rated, *, details=True):
        """rated 已过本级 BV 门槛。回放历史时仅更新基准。"""
        if not rated:
            return Award("few")
        ordinal = date.fromisoformat(day).toordinal()
        hits, opportunities = self._grids(ordinal, rated, details)
        changes, combo = self._records(rated, details)
        depths = {}
        for h in hits:
            depths[h.bv] = max(depths.get(h.bv, 0), h.games)
        count = len(depths)
        speed = self.speed.assess(rated)
        result = None
        if details:
            peers = [n for o, n in self.opportunities if o and opportunities / 2 <= o <= opportunities * 2]
            harvest_bar = _quantile(peers, .90) if len(peers) >= 8 else None
            harvest = harvest_bar is not None and count >= 2 and count > harvest_bar
            if changes:
                record_bar = _cutoff(self.record_waits, 8, .75, self.record_floor)
                result = _record_award(changes, combo, record_bar)
            else:
                cell_bar = _cutoff(self.depths, 30, .90, self.cell_floor)
                result = _play_award(hits, count, harvest, harvest_bar, cell_bar, speed, len(rated))
            if harvest and self.opportunity_days >= 30 and count >= 3 and count > self.most_hits:
                result.badge = "单日 PB 格数新高 · %d → %d 格" % (self.most_hits, count)
        self.depths.extend(depths[bv] for bv in sorted(depths))
        if changes:
            self.record_waits.append(max(c.games for c in changes.values()))
        self.opportunities.append((opportunities, count))
        if opportunities:
            self.opportunity_days += 1
            self.most_hits = max(self.most_hits, count)
        self.active_days += 1
        self.played += len(rated)
        return result


def _record_award(changes, combo, bar):
    if len(changes) > 1:
        kind = {3: "triple", 2: "double"}.get(combo, "split")
        return Award(kind, len(changes))
    key, wait = next(iter(changes.items()))
    kind = "rec_hold" if wait.games >= bar and wait.active_days >= 7 else "rec_" + key
    return Award(kind, wait.games / bar)


def _play_award(hits, count, harvest, harvest_bar, cell_bar, speed, n):
    if harvest:
        age = max((h.days for h in hits if h.games >= 2), default=0)
        if age >= 365:
            return Award("vault", age)
        return Award("harvest", count - harvest_bar)
    nf_gain = max((h.nf_gain for h in hits), default=0)
    if nf_gain:
        return Award("nflead", nf_gain)
    chain = max((h.chain for h in hits), default=0)
    if chain >= 2:
        return Award("chain", chain)
    gain, good, margin = speed
    if good:
        return Award("good", margin)
    depth = max((h.games for h in hits), default=0)
    if depth >= cell_bar:
        return Award("deep_cell", depth / cell_bar)
    if gain is not None:
        return Award("calm", n)
    return Award("no_ref" if n >= 4 else "few", n)
