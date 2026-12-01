"""总结图（总结 / 详细总结 / 剪贴板）的回归。

分两层：
  1. 图片：尺寸、白卡片位置、没有字溢到卡片外（按像素查，不看图）；
     详细版还要保证「比总结高、宽不变」，否则手机上又得放大；
  2. 剪贴板：图写一次再读回来，CF_DIB 那条路最容易在 64 位下悄悄截断
     句柄。剪贴板被别的程序占着时跳过，不算失败。
"""
import os
import sys
import tkinter as tk
from datetime import datetime

import core
import summary

checks = []


def check(label, ok):
    checks.append((label, bool(ok)))
    print("%s %s" % ("OK  " if ok else "FAIL", label))


def row(games=3, **kw):
    """造一行 daily_rows 的输出（字段与 core 完全一致）。"""
    base = {"date": "2026-11-15", "games": games,
            "t_from": datetime(2026, 11, 15, 21, 2, 11).timestamp(),
            "t_till": datetime(2026, 11, 15, 23, 58, 3).timestamp(),
            "best": 16.741, "avg": 19.482, "worst": 24.120,
            "bvs_max": 3.383, "bvs_avg": 2.981, "bvs_min": 2.412,
            "stnb_max": 35.392, "stnb_avg": 23.392, "stnb_min": 10.908,
            "nf": 1, "fl": 2, "style_unknown": 0, "best_path": "x.avf"}
    base["span"] = base["t_till"] - base["t_from"]
    base.update(kw)
    return base


def test_png():
    img = summary.daily_png(row(), "i", "中级", "0.28.0")
    w, h = img.size
    plain = summary.daily_png(row(), "i", "中级", "0.28.0", with_mascot=False)
    pw, ph = plain.size
    m = summary._Sheet.MARGIN * summary.SCALE
    gap = summary.MASCOT_GAP * summary.SCALE
    card_h = ph - 2 * m
    check("单日图是竖的（宽小于高），不再是一条横带", h > w * 1.15)
    check("加贴纸只变高、不加宽（贴纸在卡片下方，不占右边）",
          w == pw and h > ph + 200)
    check("宽度 = 卡片宽 + 两侧留边",
          w == int((summary.D_W + 2 * summary._Sheet.MARGIN) * summary.SCALE))
    check("左上与左下角是底色（白卡片外留了一圈边）",
          img.getpixel((0, 0)) == _rgb(summary.PAGE_BG)
          and img.getpixel((0, h - 1)) == _rgb(summary.PAGE_BG))
    check("卡片内部是白底",
          img.getpixel((m + 20, m + 20)) == _rgb(summary.CARD_BG))
    check("卡片外沿 3 px 内没有深色像素（左右与顶边）",
          not _ink_near_edge(img, 3))

    # 贴纸：在卡片下方、居中、贴住图片下沿
    y0 = m + card_h + gap
    check("卡片与贴纸之间留了一条页底色的缝（不是糊在一起）",
          _row_is_bg(img, m + card_h + gap // 2, 0, w))
    art, total = _block_stats(img, m, y0, w - m, h - 1)
    # 只查「有内容」和「四角仍是页底」：这一块被角色填掉七成是正常的，
    # 真正要防的是整块变成一个白色方块（白底没被乘掉）。
    check("贴纸区域真的有画（占 20%–90%）", 0.20 < art / float(total) < 0.90)
    check("贴纸底边贴住图片下沿（最后几行有内容）",
          _row_has_ink(img, h - 2, m, w - m))
    check("贴纸左右留白对称（左右边 20 px 内那一行仍是页底）",
          _row_is_bg(img, y0 + 20, 0, m) and _row_is_bg(img, y0 + 20, w - m, w))

    one = summary.levels_png([("e", "高级", row())], "0.28.0")
    three = summary.levels_png([("b", "初级", row(games=7)),
                               ("i", "中级", row(games=9)),
                               ("e", "高级", row())], "0.28.0")
    check("今日图：一个级别也能画", one is not None and one.size[0] > 800)
    # 只有一级时改走单日卡版式（矩阵退化成一行，卡片太矮就成一条长带）
    check("今日图：只有一个级别时套用单日卡版式",
          one.size == summary.daily_png(row(), "e", "高级", "0.28.0").size)
    check("今日图：三个级别也还是竖图（不是横表）",
          three.size[1] > three.size[0])
    two = summary.levels_png([("i", "中级", row(games=9)),
                             ("e", "高级", row())], "0.28.0")
    m2 = summary._Sheet.MARGIN * summary.SCALE
    check("今日图：三个级别比两个级别的卡片高",
          _card_height(three, m2 + 20) > _card_height(two, m2 + 20))
    check("今日图：没有级别时返回 None", summary.levels_png([]) is None)
    check("今日图：图宽与单日图一致（同一套列宽）",
          summary.levels_png([("b", "初级", row(games=7)),
                             ("i", "中级", row(games=9)),
                             ("e", "高级", row())],
                            with_mascot=False).size[0]
          == int((summary.D_W + 2 * summary._Sheet.MARGIN) * summary.SCALE))
    check("图里不含时间戳之外的随机内容（同参数两次尺寸相同）",
          summary.daily_png(row(), "i", "中级", "0.28.0").size
          == summary.daily_png(row(), "i", "中级", "0.28.0").size)


def test_mascot():
    path = os.path.join(os.path.dirname(os.path.abspath(summary.__file__)),
                        summary.MASCOT)
    check("贴纸图随仓库带着（mascot.png）", os.path.isfile(path))
    mk = summary.mascot(300)
    check("按高度取到贴纸，宽高比不变（约 1.44）",
          mk is not None and mk.height == 300
          and 1.35 < mk.width / float(mk.height) < 1.55)
    check("同一高度取第二次走缓存（同一个对象）", summary.mascot(300) is mk)

    # 图丢了不能把整张卡片带崩：只是下面空着、图矮一截
    old, cached = summary.MASCOT, dict(summary._MASCOT_CACHE)
    summary.MASCOT = "no-such-mascot.png"
    summary._MASCOT_CACHE.clear()
    try:
        img = summary.daily_png(row(), "i", "中级", "0.28.0")
        plain = summary.daily_png(row(), "i", "中级", "0.28.0",
                                  with_mascot=False)
        check("贴纸缺失时照常出图，只是没有下面那一段",
              summary.mascot(300) is None
              and img.size[0] == plain.size[0]
              and img.size[1] < plain.size[1] + 100)
    finally:
        summary.MASCOT = old
        summary._MASCOT_CACHE.clear()
        summary._MASCOT_CACHE.update(cached)


def _card_height(img, x):
    """某一列上连续白卡片的高度（用来比较卡片本身有多高）。"""
    px = img.load()
    return sum(1 for y in range(img.height) if px[x, y] == _rgb(summary.CARD_BG))


def _block_stats(img, x0, y0, x1, y1, step=3):
    """统计区域里有多少像素不是页底色（用来判断「有没有画东西」）。"""
    bg = _rgb(summary.PAGE_BG)
    px = img.load()
    art = total = 0
    for x in range(x0, x1, step):
        for y in range(y0, y1, step):
            total += 1
            if px[x, y] != bg:
                art += 1
    return art, total


def _row_has_ink(img, y, x0, x1):
    px = img.load()
    return any(sum(px[x, y]) < 600 for x in range(x0 + 2, x1 - 2))


def _row_is_bg(img, y, x0, x1):
    """这一行（区间内）是不是全是页底色 —— 用来查贴纸左右有没有溢出。"""
    bg = _rgb(summary.PAGE_BG)
    px = img.load()
    return all(px[x, y] == bg for x in range(x0, x1))


def _rgb(hexcolor):
    h = hexcolor.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def _ink_near_edge(img, margin):
    """卡片边缘 margin 像素以内有没有深色像素（用于查文字溢出）。

    只查左右与顶边：贴纸贴在图片下沿，底边本来就该是画。
    """
    w, h = img.size
    px = img.load()
    bad = [(x, y) for x in range(margin) for y in range(h)
           if sum(px[x, y]) < 500]
    bad += [(x, y) for x in range(w - margin, w) for y in range(h)
            if sum(px[x, y]) < 500]
    bad += [(x, y) for y in range(margin) for x in range(w)
            if sum(px[x, y]) < 500]
    return bad


def test_accent():
    """summary 里的级别配色必须与 app 一致，否则图上的紫不是表格上的紫。"""
    try:
        import app
    except Exception as e:                       # noqa: BLE001
        print("跳过：导入 app 失败（%s）" % e)
        return
    check("级别配色与 app.LEVEL_ACCENT 一致",
          app.LEVEL_ACCENT == summary.LEVEL_ACCENT)


def test_clipboard():
    img = summary.daily_png(row(), "e", "高级", "0.26.0")
    ok = summary.copy_image(img)
    if not ok:
        print("跳过剪贴板图片：写不进去（被别的程序占着？）")
    else:
        try:
            from PIL import ImageGrab
            back = ImageGrab.grabclipboard()
            check("图片进剪贴板再读回来，尺寸一致",
                  back is not None and tuple(back.size) == img.size)
        except Exception as e:                   # noqa: BLE001
            print("跳过剪贴板回读：%s" % e)
def _games(n=12, base=18.0, step=0.8):
    """造 n 局（time / bv / style 三个字段就够详细版画图）。"""
    out = []
    for i in range(n):
        out.append({"time": base + step * i, "bv": 20 + 3 * i,
                    "stnb": 40.0 + 2.5 * (n - i),
                    "style": "nf" if i % 3 else "fl",
                    "t0": 1763200000.0 + i * 60})
    return out


def test_detail():
    k, cn = "e", "高级"
    r = row(games=12)
    games = {k: _games(12)}
    img = summary.levels_detail_png([(k, cn, r)], games, "0.28.0", "2026-11-15")
    plain = summary.levels_png([(k, cn, r)], "0.28.0", "2026-11-15")
    check("详细版能出图", img is not None)
    check("详细版与总结卡同宽（手机上缩放比一致）",
          img.size[0] == plain.size[0] ==
          int((summary.D_W + 2 * summary._Sheet.MARGIN) * summary.SCALE))
    check("详细成绩单是竖图", img.height > img.width)
    from PIL import ImageChops
    bare = summary.levels_detail_png([(k, cn, r)], games, "0.28.0", "2026-11-15", with_mascot=False)
    diff = ImageChops.difference(img, bare).getbbox() if img.size == bare.size else None
    check("详细版只在右上角加表情，页底和整张图尺寸相同",
          diff is not None and diff[0] > img.width // 2 and diff[3] <= summary._px(summary._Sheet.MARGIN + 102))
    m = summary._Sheet.MARGIN * summary.SCALE
    check("详细版四角仍是页底色", img.getpixel((0, 0)) == _rgb(summary.PAGE_BG)
          and img.getpixel((img.size[0] - 1, img.size[1] - 1))
          == _rgb(summary.PAGE_BG))
    check("详细版卡片边缘没有字溢出去", not _ink_near_edge(img, 3))

    three = summary.levels_detail_png(
        [("b", cn, row(games=5)), (k, cn, row(games=12))],
        {"b": _games(5), k: _games(12)}, "0.28.0", "2026-11-15")
    check("两级详细版比单级高（每级一块）", three.size[1] > img.size[1])

    one = summary.levels_detail_png([(k, cn, row(games=1))],
                                    {k: _games(1)}, "0.28.0", "2026-11-15")
    check("只有一局时照样出图（不画分布、不列两栏极值）",
          one is not None and one.size[1] > 0
          and one.size[1] < img.size[1])
    check("没有级别时返回 None", summary.levels_detail_png([], {}) is None)


def test_meta_text():
    """小字那一行：只有起止与 FL / NF。

    这里钉的是「不许再算跨度」—— 加过一次「跨度 12 小时 48 分」，被要求删掉后
    又混进详细版。小字归 _meta_text 一家生产，两张卡都不许自己拼。
    """
    t0 = datetime(2026, 11, 15, 21, 2, 11).timestamp()
    t1 = datetime(2026, 11, 15, 23, 58, 3).timestamp()
    line = summary._meta_text(t0, t1, 0, 37)
    check("小字 = 起止 + FL / NF", line == "21:02:11 – 23:58:03 · FL 0 · NF 37")
    check("小字里没有「小时 / 分 / 跨度 / 历时」",
          not any(w in line for w in ("小时", "分", "跨度", "历时")))
    check("FL 为 0 也照写（全 NF 的日子要看得出是 0）", "FL 0" in line)
    check("判不出完成方式时只剩起止",
          summary._meta_text(t0, t1, 0, 0) == "21:02:11 – 23:58:03")
    check("多级别小块里用时分",
          summary._meta_text(t0, t1, 3, 4, brief=True)
          == "21:02 – 23:58 · FL 3 · NF 4")


def test_helpers():
    check("中位数取中间两个的平均", abs(summary._median([1, 2, 3, 10]) - 2.5) < 1e-9)
    check("空列表的中位数是 None（调用方写「—」）", summary._median([]) is None)
    check("中位数不过滤 0（相对平时的 0 是合法值）",
          summary._median([-0.1, 0.0, 0.5]) == 0.0)


def _seen_texts(fn):
    """收集一张卡上写过的所有字符串（查块在不在、口径红线用）。"""
    seen = []
    orig = summary._Sheet.text

    def rec(self, x, y, s, *a, **kw):
        seen.append(s)
        return orig(self, x, y, s, *a, **kw)
    summary._Sheet.text = rec
    try:
        fn()
    finally:
        summary._Sheet.text = orig
    return seen


def _day_games(n, day="2026-11-15", bv0=100, base=20.0, step=0.5):
    """造 n 局当天局（e 级门槛 100 BV 起）。"""
    t0 = datetime.strptime(day, "%Y-%m-%d").timestamp() + 21 * 3600
    return [{"time": base + step * i, "bv": bv0 + 3 * i, "style": "nf",
             "t0": t0 + i * 60, "level": "e"} for i in range(n)]


def _hist_games(gs, day="2026-11-01", copies=(1.15, 1.25, 1.3)):
    """每个 BV 造几局更慢的历史局：中位线 / PB / 纪录都有得算。"""
    t0 = datetime.strptime(day, "%Y-%m-%d").timestamp() + 21 * 3600
    out = []
    for i, g in enumerate(gs):
        for k, mul in enumerate(copies):
            out.append(dict(g, time=g["time"] * mul,
                            t0=t0 + (i * len(copies) + k) * 60))
    return out





def _rounds(level, day, scores):
    """scores 里的每项是 BV、秒、STNB 和风格。"""
    t = datetime.fromisoformat(day).timestamp() + 12 * 3600
    return [dict(level=level, bv=b, time=sec, stnb=stnb, style=style, t0=t+i)
            for i, (b, sec, stnb, style) in enumerate(scores)]


def test_rating():
    from datetime import date, timedelta
    from daily_rating import LevelHistory, STICKER_NAMES

    def play(state, day, scores):
        gs = _rounds(state.level, day, scores)
        return state.assess(day, gs)

    def after(n):
        return (date(2025, 1, 1) + timedelta(days=n)).isoformat()

    def standard(b, t, st=100):
        return (b, t, st, "fl")

    visited = set()
    def expect(name, award):
        check("分档 · " + name, award.kind == name)
        visited.add(award.kind)
        return award

    state = LevelHistory("e")
    expect("few", play(state, after(0), [standard(100, 20)]))
    for i in range(1, 5):
        a = play(state, after(i), [standard(100, x) for x in (15, 20, 20, 20)])
        if i == 1:
            expect("no_ref", a)
    calm = expect("calm", play(state, after(5), [standard(100, 20)] * 4))
    good = expect("good", play(state, after(6), [standard(100, 17)] * 4))
    for award, choices in [(calm, {"zhongli-tea", "venti-hum", "woyanisha-hum"}),
                           (good, {"klee-like", "yoimiya-wink"})]:
        picks = [award.sticker(after(i), "e") for i in range(32)]
        check("同日重复出图稳定，候选均可出现 · " + award.kind,
              set(picks) == choices and picks == [award.sticker(after(i), "e") for i in range(32)])

    for lv, bv, floor in [("b", 13, 120), ("i", 55, 25), ("e", 153, 10)]:
        for depth in (floor-1, floor):
            state = LevelHistory(lv)
            play(state, after(0), [standard(bv, 10), standard(bv, 12)])
            play(state, after(1), [standard(bv, 11)] * depth)
            a = play(state, after(2), [standard(bv, 9)])
            check(lv + " 的久攻门槛只数两端日期之间的同格完成局", (a.kind == "deep_cell") == (depth == floor))
        visited.add(a.kind)

    base = [standard(105, 10), standard(105, 11), (105, 14, 90, "nf"), (105, 15, 90, "nf")]
    state = LevelHistory("e")
    play(state, after(0), base)
    expect("nflead", play(state, after(1), [(105, 9, 110, "nf")]))
    state = LevelHistory("e")
    play(state, after(0), base + [(105, 10, 90, None)])
    a = play(state, after(1), [(105, 9, 110, "nf")])
    check("旧总榜有未知风格并列时不宣称反超插旗", a.kind != "nflead")
    for tied in (True, False):
        state = LevelHistory("e")
        play(state, after(0), [standard(105, 10), standard(105, 11)])
        gs = _rounds("e", after(1), [standard(105, 9), standard(105, 8)])
        if tied:
            gs[1]["t0"] = gs[0]["t0"]
        a = state.assess(after(1), list(reversed(gs)))
        check("连破按时间顺序，相同时间戳只取一次", (a.kind == "chain") == (not tied))
    visited.add(a.kind)

    grid = [standard(b, 40) for b in (102, 105, 109)]
    for delay, force_record in [(31, False), (370, False), (31, True)]:
        state = LevelHistory("e")
        play(state, after(0), [standard(100, 10)] + grid * 2)
        for i in range(1, 31):
            play(state, after(i), grid)
        new = [standard(b, 35) for b in (102, 105, 109)]
        a = play(state, after(delay), new + ([standard(100, 9)] if force_record else []))
        if not force_record:
            expect("vault" if delay > 365 else "harvest", a)
        check("单日格数新高可叠加在丰收、宝箱或级别纪录上", a.badge.endswith("→ 3 格"))

    old = [standard(100, 20, 100), standard(200, 30, 90), standard(100, 30, 130), standard(120, 26, 80)]
    for kind, scores in [
        ("rec_time", [standard(100, 19, 110)]), ("rec_bvs", [standard(180, 25, 120)]),
        ("rec_stnb", [standard(100, 25, 140)]), ("split", [standard(100, 19, 110), standard(180, 25, 100)]),
        ("double", [standard(135, 18, 120), standard(100, 25, 140)]),
        ("triple", [standard(135, 18, 140)])]:
        state = LevelHistory("e")
        for i in range(5):
            play(state, after(i), old)
        expect(kind, play(state, after(5), scores))
    for lv, depth in (("b", 1200), ("i", 550), ("e", 200)):
        state = LevelHistory(lv)
        play(state, after(0), old)
        for i in range(1, 9):
            play(state, after(i), [standard(100, 28)] * (depth // 8 + (i <= depth % 8)))
        award = expect("rec_hold", play(state, after(40), [standard(100, 19, 110)]))
        check(lv + " 久违纪录按该级门槛与活跃日判断", award.weight == 1)

    # 已有足够个人样本时门槛会上调，历史不足仍用级别底线。
    for n_hist in (29, 30):
        state = LevelHistory("i")
        play(state, after(0), [standard(55, 10), standard(55, 12)])
        play(state, after(1), [standard(55, 11)] * 25)
        state.depths.extend([60] * n_hist)
        a = play(state, after(2), [standard(55, 9)])
        check("同格个人门槛从第 30 个既有样本起生效", (a.kind == "deep_cell") == (n_hist < 30))
    for n_hist in (7, 8):
        state = LevelHistory("e")
        play(state, after(0), old)
        for i in range(1, 9):
            play(state, after(i), [standard(100, 28)] * 25)
        state.record_waits.extend([500] * n_hist)
        a = play(state, after(40), [standard(100, 19, 110)])
        check("单项个人门槛从第 8 个既有纪录日起生效", a.kind == ("rec_hold" if n_hist == 7 else "rec_time"))
    state = LevelHistory("e")
    play(state, after(0), [standard(200, 1), standard(105, 10), standard(105, 15)])
    for i in range(1, 6):
        play(state, after(i), [standard(105, 13)] * 4)
    a = play(state, after(6), [standard(105, v) for v in (9.8, 10.5, 10.4, 10.6)])
    check("久攻一格与整体提速同日，AVG 优先", a.kind == "good")
    state = LevelHistory("e")
    play(state, after(0), old * 5)
    a = play(state, after(1), [standard(135, 18, 140)])
    check("短档填榜允许留底，达到局数但仅 1 个既往活跃日时不庆祝级别纪录",
          not a.kind.startswith("rec_") and a.kind not in ("split", "double", "triple"))
    check("16 个主分支都可到达", visited == set(summary.daily_rating.STATES))
    check("全部表情均可按最终显示尺寸加载",
          len(STICKER_NAMES) == 19 and all(summary._detail_sticker(k).size == (144, 144) for k in STICKER_NAMES))


def test_scorecard():
    lv, day = "e", "2026-11-15"
    good = _day_games(5, day, 100)
    below = dict(good[0], bv=4, time=.8)
    wrong = dict(good[0], mode="5", time=.5)
    games = good + [below, wrong]
    past = _hist_games(good)
    future = dict(good[0], time=1, t0=good[0]["t0"] + 86400)
    past[0]["mtime"] = past[0].pop("t0")
    args = ([(lv, "高级", row(games=7))], {lv: games}, day)
    card, = summary._scorecards(*args, all_games=past + games + [future])
    check("只统计标准局，门槛以下仍计入完成数", len(card.games) == 6 and len(card.rated) == 5)
    check("历史只取日期之前且兼容 mtime", len(card.history) == len(past) and future not in card.history)
    seen = _seen_texts(lambda: summary.levels_detail_png(args[0], args[1], day=day, all_games=past))
    check("有门槛及三指标的当日最佳和 AVG", all(t in seen for t in
          ("当日最佳", "当日 AVG", "用时 / s", "3BV/s", "STNB", "5 局计入统计 · BV ≥ 100")))
    check("今日表只用达标局，旧复盘块退场", "20.000" in seen and "0.800" not in seen
          and all(k not in seen for k in ("节奏", "最快 5 局", "这一天的每一局")))
    check("有历史时保留两条参考线及新 PB 图例",
          all(t in seen for t in ("历史 PB", "近 7 个扫雷日中位", "总榜新 PB")))
    check("无标准局时不出图", summary.levels_detail_png(args[0], {lv: [wrong]}, day=day) is None)
    seen = _seen_texts(lambda: summary.levels_detail_png(args[0], {lv: [below]}, day=day))
    check("没有达标局时三项指标显示缺值", seen.count("—") == 6 and "短打留影" not in seen)
    gs = [dict(good[0], time=t) for t in (9., 10., 11.)]
    past = [dict(good[0], time=t) for t in (12., 13.)]
    pb = summary._pb_curve(past)
    recs = summary._record_bvs(gs, pb, past)
    check("同一 BV 只标真正打破旧成绩的那一局", recs == {id(gs[0])})
    check("以前只有一局时当天打再多也不算成熟格", not summary._record_bvs(gs, pb, past[:1]))
    check("追平和新格不会获得 PB 环", not summary._record_bvs(past[:1], pb, past)
          and not summary._record_bvs(gs, {}, []))
    trace = summary._Sheet(540, False)
    summary._scatter(trace, 50, 20, 400, 100, gs, {100: 600.}, "#8f6ce8", recs, {100: (12., past[0])})
    check("较慢的参考线计入纵轴且最快新 PB 保留空心环",
          any(op[0]=="t" and op[3]=="618.00 s" for op in trace.ops)
          and not any(op[0]=="e" and op[3]==3.2 for op in trace.ops))
    # 两个级别竞争主贴纸时只出一个，较低优先级那一栏仍显示自己的标签。
    from unittest.mock import patch
    c1 = card
    c2 = summary._LevelCard("b", "初级", good, good, [], [],
                            summary.daily_rating.Award("harvest", badge="单日 PB 格数新高 · 2 → 3 格"))
    c1.award = summary.daily_rating.Award("double")
    with patch.object(summary, "_scorecards", return_value=[c2, c1]), \
            patch.object(summary, "_detail_sticker", wraps=summary._detail_sticker) as sticker:
        seen = _seen_texts(lambda: summary.levels_detail_png(args[0], args[1], day=day))
    check("跨级只显示优先级最高的贴纸，格数新高仍在本级",
          sticker.call_count == 1 and sticker.call_args.args == ("itto-victory",) and c2.award.badge in seen)
    first_table = seen.index("初级")
    check("标题和日期后直接进入成绩单，各分支不显示名称或原因",
          first_table == 2 and "一局双破" not in seen and "PB 丰收" not in seen)


def test_clipboard_free():
    """剪贴板失败路径必须 GlobalFree，否则一次漏整张 DIB。"""
    import ctypes
    from types import SimpleNamespace
    img = summary.daily_png(row(), "e", "高级", "t")
    real_windll, real_memmove = ctypes.WinDLL, ctypes.memmove
    for lock_ok, set_ok, want_free in ((False, True, 1), (True, False, 1),
                                       (True, True, 0)):
        calls = []

        def fn(tag, ret):
            def f(*a):
                calls.append(tag)
                return ret
            return f
        k = SimpleNamespace(GlobalAlloc=fn("alloc", 7),
                            GlobalLock=fn("lock", 1 if lock_ok else 0),
                            GlobalUnlock=fn("unlock", 1),
                            GlobalFree=fn("free", 1))
        u = SimpleNamespace(OpenClipboard=fn("open", 1),
                            EmptyClipboard=fn("empty", 1),
                            SetClipboardData=fn("set", 1 if set_ok else 0),
                            CloseClipboard=fn("close", 1))
        ctypes.WinDLL = lambda name, use_last_error=False: (
            k if name == "kernel32" else u)
        ctypes.memmove = fn("memmove", 0)
        try:
            ok = summary.copy_image(img)
        finally:
            ctypes.WinDLL, ctypes.memmove = real_windll, real_memmove
        check("lock=%s set=%s：返回%s且 GlobalFree %d 次"
              % (lock_ok, set_ok, lock_ok and set_ok, want_free),
              ok == (lock_ok and set_ok) and calls.count("free") == want_free)


def test_sheet_off():
    """排版坐标相对卡片左上角：x 与 y 一样要加左边距，不能整卡左移。"""
    sh = summary._Sheet(summary.D_W, with_mascot=False)
    sh.rect(0, 0, 10, 10, (255, 0, 0))
    img = sh.render(40)
    m = summary._px(summary._Sheet.MARGIN)
    from PIL import ImageColor
    check("卡片原点落在左边距上（x 不漏 off）",
          img.getpixel((m + 2, m + 2)) == (255, 0, 0)
          and img.getpixel((2, m + 2)) == ImageColor.getrgb(summary.PAGE_BG))


def test_none_hooks():
    check("copy_image(None) 返回 False，不炸", summary.copy_image(None) is False)


def main():
    test_png()
    test_detail()
    test_meta_text()
    test_helpers()
    test_mascot()
    test_accent()
    test_rating()
    test_scorecard()
    test_clipboard_free()
    test_sheet_off()
    test_none_hooks()
    test_clipboard()
    bad = sum(1 for _l, ok in checks if not ok)
    print("== %s（%d 项）==" % ("全部通过" if not bad else "%d 项失败" % bad,
                               len(checks)))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
