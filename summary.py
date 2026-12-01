"""把一天（或今天）的记录画成可以直接发出去的图。

为什么单独一个文件：这段逻辑「每日」页的右键菜单和「概览」页的今日总结
按钮都要用，两处各写一遍出图，迟早出现一张卡是 37 局、另一张是 36 局这种事。

口径：总结卡全部来自 core.daily_rows()（一天 = 本地 00:00–24:00，按开始时刻
归日，平均是算术平均）。详细版按级别展示三指标最佳、AVG 和 BV × 用时图。
分档由 daily_rating 逐日回放，图上的参考线取当天以前的录像。
这里只排版与算这些口径，不碰扫描与缓存。

图片为什么用 PIL 画而不是截窗口：截图带窗口边框、跟着 DPI 走、窗口被挡住
就废；而且发到群里要的是干净的一张卡片。字体用程序自带的 MiSans（与界面
同一套），别人机器上也不会掉字。
"""

import ctypes
import math
from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import lru_cache
import io
import os
import sys
from ctypes import wintypes
from datetime import datetime

import core
import daily_rating

# 与 app.LEVEL_ACCENT 一致（test_summary 会比对，改一处忘另一处会红）。
LEVEL_ACCENT = {
    "b": ("#ff6f9c", "#ffe4ee"),
    "i": ("#3fa9dd", "#e0f3fd"),
    "e": ("#8f6ce8", "#ebe4fd"),
}

PAGE_BG = "#faf3fa"
CARD_BG = "#ffffff"
C_INK = "#3c3352"
C_DIM = "#9b8aae"
C_LINE = "#f2e2ef"
C_RULE = "#f6ecf3"
C_PANEL = "#fcf8fb"

SCALE = 2          # 2 倍像素渲染：发到手机上放大也不糊


# ------------------------------------------------- 时间与完成方式的小工具
def _clock(t):
    return core.clock_text(t)


def _meta_text(t_from, t_till, fl=None, nf=None, brief=False):
    """卡片上那行小字：起止 + FL / NF 各多少局。

    只有这三样。不再顺手算一句「跨度 12 小时 48 分」—— 看的人要的是区间
    本身，不是我们再替他做的一位数减法（说过一次，别再往这里加回去）。
    FL（插旗）与 NF（无旗）互斥，但加起来不一定等于总局数：判不出完成方式
    的局（老阿比特的 avf 没有元数据）两边都不算，那种日子这半截整段不写。

    brief=True 用多级别卡里的小块：时分就够，秒在那儿太挤。
    """
    fmt = (lambda t: _clock(t)[:5]) if brief else _clock
    out = "%s – %s" % (fmt(t_from), fmt(t_till))
    if fl or nf:
        out += " · FL %d · NF %d" % (int(fl or 0), int(nf or 0))
    return out


def _today_tag(day):
    """真是今天才写「今日」；拿别的日子作图时别硬叫今日。"""
    return " 今日" if day == datetime.now().strftime("%Y-%m-%d") else ""


# --------------------------------------------------------------- 图片部分
def _font_dirs():
    """与 app.font_dirs() 同一套顺序：打包后先看 _MEIPASS，再看 exe 旁边。"""
    here = os.path.dirname(os.path.abspath(__file__))
    cands = [os.path.join(getattr(sys, "_MEIPASS", here), "fonts"),
             os.path.join(here, "fonts")]
    if getattr(sys, "frozen", False):
        cands.append(os.path.join(os.path.dirname(sys.executable), "fonts"))
    out = []
    for c in cands:
        if c not in out and os.path.isdir(c):
            out.append(c)
    return out


_FONT_CACHE = {}


def _font(size, bold=False):
    """MiSans（随程序打包）；找不到就退到系统雅黑，再不行用 PIL 自带的。"""
    from PIL import ImageFont
    key = (size, bold)
    hit = _FONT_CACHE.get(key)
    if hit is not None:
        return hit
    name = "MiSans-Demibold.ttf" if bold else "MiSans-Regular.ttf"
    path = ""
    for d in _font_dirs():
        p = os.path.join(d, name)
        if os.path.isfile(p):
            path = p
            break
    if not path:
        for p in (r"C:\Windows\Fonts\msyhbd.ttc" if bold
                  else r"C:\Windows\Fonts\msyh.ttc",
                  r"C:\Windows\Fonts\simhei.ttf"):
            if os.path.isfile(p):
                path = p
                break
    try:
        f = (ImageFont.truetype(path, int(round(size * SCALE))) if path
             else ImageFont.load_default())
    except OSError:
        f = ImageFont.load_default()
    _FONT_CACHE[key] = f
    return f


def _px(v):
    return int(round(v * SCALE))


# ---------------------------------------------------- 卡片下方的角色贴纸
# 贴纸必须「无缝」：白底图直接贴会在浅粉页底上留一个白方块，所以素材入库时
# 底色归一成纯白，绘制时按乘性混合（multiply）贴 —— 白的部分正好变成页底色，
# 浅色花瓣也不会被抠出毛边。
MASCOT = "mascot.png"
MASCOT_GAP = 16            # 卡片与贴纸之间的空隙（逻辑像素）
MASCOT_MAX = 490           # 上限：素材原生高度的一半（逻辑像素），再高就是放大，会糊
_MASCOT_ASPECT = None          # 素材原生宽高比，第一次用到时从文件量
_MASCOT_CACHE = {}


def _mascot_dirs():
    here = os.path.dirname(os.path.abspath(__file__))
    cands = [getattr(sys, "_MEIPASS", here), here]
    if getattr(sys, "frozen", False):
        cands.append(os.path.dirname(sys.executable))
    return cands


def mascot(height_px):
    """按设备像素高度取贴纸；找不到图或读不了就返回 None（图照样能出）。"""
    height_px = int(height_px)
    if height_px <= 0:
        return None
    hit = _MASCOT_CACHE.get(height_px)
    if hit is not None:
        return hit or None
    path = ""
    for d in _mascot_dirs():
        p = os.path.join(d, MASCOT)
        if os.path.isfile(p):
            path = p
            break
    img = None
    if path:
        try:
            from PIL import Image
            src = Image.open(path).convert("RGB")
            w = max(1, int(round(src.width * height_px / float(src.height))))
            img = src.resize((w, height_px), Image.LANCZOS)
        except Exception:                     # noqa: BLE001
            img = None
    _MASCOT_CACHE[height_px] = img or False
    return img


def _mascot_aspect():
    """素材的宽高比（从文件量，不写死：换图时不用改代码）。"""
    global _MASCOT_ASPECT
    if _MASCOT_ASPECT is None:
        img = mascot(_px(MASCOT_MAX))
        _MASCOT_ASPECT = (img.width / float(img.height)) if img is not None else 1.44
    return _MASCOT_ASPECT


def _mascot_h(card_w):
    """贴纸高度（设备像素）：宽度跟着卡片走。

    贴在卡片下方时，贴纸是一个「人物横幅」，宽度撑到卡片宽才不显得像个小
    图标；但素材只有 988 px 高，超过原生高度就是放大，会糊，所以高度封顶，
    这时贴纸会比卡片窄、居中站。
    """
    aspect = _mascot_aspect()
    h = min(card_w / float(aspect), _px(MASCOT_MAX))
    return int(max(1, round(h)))


class _Sheet:
    """先在逻辑坐标里排版，最后一次性按 2 倍像素画出来。

    ImageDraw 的圆角矩形与中文都靠 FreeType，字号必须是像素值，所以所有
    坐标在这里乘 SCALE —— 画图代码里就不必到处写 * 2。

    版式是**竖的**：白卡片在上、角色贴纸在下方居中。做成横图（贴纸站右侧）
    时整张 2.5:1，发到手机竖屏上只占中间一条，字得点开放大才看得清；竖图
    的宽度就等于卡片宽，1080 宽的屏上一比一显示，字号才是画出来的那么大。

    排版坐标是相对「白卡片」的，外圈留 MARGIN 的底色：发到群里时白卡片
    自带一圈边，贴在深色背景上也不会糊成一整块。
    """

    MARGIN = 14

    def __init__(self, width, with_mascot=True):
        self.W = width
        self.ops = []
        self.with_mascot = with_mascot

    def text(self, x, y, s, size, color, bold=False, anchor="lt"):
        self.ops.append(("t", x, y, s, _font(size, bold), color, anchor))

    def rect(self, x, y, w, h, color, radius=0):
        self.ops.append(("r", x, y, w, h, color, radius))

    def line(self, x1, y1, x2, y2, color, width=1):
        self.ops.append(("l", x1, y1, x2, y2, color, width))

    def poly(self, points, color, width=1.2):
        """折线。joint="curve" 才不会有折角处的缺口（走势图很密）。"""
        self.ops.append(("p", list(points), color, width))

    def dot(self, x, y, r, color):
        self.ops.append(("e", x, y, r, color))

    def text_w(self, s, size, bold=False):
        return _font(size, bold).getlength(s) / float(SCALE)

    def render(self, height):
        from PIL import Image, ImageChops, ImageDraw
        m = _px(self.MARGIN)
        card_w = _px(self.W)
        card_h = _px(height)
        mk = mascot(_mascot_h(card_w)) if self.with_mascot else None
        # 贴纸底边直接贴住图片下沿：人物是从画面底下冒出来的，底边再留一圈
        # 粉底会像一张被裁掉脚的立牌，越看越别扭。没有贴纸时照常四面留边。
        tail = (_px(MASCOT_GAP) + mk.height) if mk is not None else m
        width = m + card_w + m
        img = Image.new("RGB", (width, m + card_h + tail), PAGE_BG)
        if mk is not None:
            # 乘性混合：贴纸的纯白底乘上页底色还是页底色，等于白底被「去掉」
            page = Image.new("RGB", mk.size, PAGE_BG)
            img.paste(ImageChops.multiply(mk, page),
                      (m + (card_w - mk.width) // 2, m + card_h + _px(MASCOT_GAP)))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle((m - 1, m - 1, m + card_w, m + card_h),
                            radius=_px(18), fill=CARD_BG, outline=C_LINE, width=1)
        off = m                 # 所有排版坐标都是相对卡片左上角的
        for op in self.ops:
            if op[0] == "t":
                _k, x, y, s, f, color, anchor = op
                d.text((_px(x) + off, _px(y) + off), s, font=f, fill=color,
                       anchor=anchor)
            elif op[0] == "r":
                _k, x, y, w, h, color, radius = op
                box = (_px(x) + off, _px(y) + off,
                       _px(x + w) + off - 1, _px(y + h) + off - 1)
                if radius:
                    d.rounded_rectangle(box, radius=_px(radius), fill=color)
                else:
                    d.rectangle(box, fill=color)
            elif op[0] == "p":
                _k, pts, color, width = op
                d.line([(_px(a) + off, _px(b) + off) for a, b in pts],
                       fill=color, width=max(1, _px(width)), joint="curve")
            elif op[0] == "e":
                _k, cx, cy, r, color = op
                d.ellipse((_px(cx - r) + off, _px(cy - r) + off,
                           _px(cx + r) + off, _px(cy + r) + off), fill=color)
            else:
                _k, x1, y1, x2, y2, color, width = op
                d.line((_px(x1) + off, _px(y1) + off,
                        _px(x2) + off, _px(y2) + off),
                       fill=color, width=max(1, _px(width)))
        return img



def _chip(sh, x, y, text, accent, size=12, padh=9, h=22):
    """级别小标签：填充级别色 + 白字。返回占用的宽度。"""
    w = sh.text_w(text, size, True) + padh * 2
    sh.rect(x, y, w, h, accent, radius=h / 2.0)
    sh.text(x + w / 2.0, y + h / 2.0 - 1, text, size, "#ffffff", True, anchor="mm")
    return w


def _footer(sh, y, ver, now=None):
    now = now or datetime.now()
    left = "YuanshenToolbox v%s" % ver if ver else "YuanshenToolbox"
    sh.text(PAD, y, left, 10, C_DIM)
    sh.text(sh.W - PAD, y, now.strftime("%Y-%m-%d %H:%M 生成"), 10, C_DIM,
            anchor="rt")


PAD = 30

# 版式尺寸集中在这里，改比例只动这几行。
# 版式是竖的：白卡片在上、角色贴纸在下面居中。卡片宽度就是图片宽度，所以
# 这个数直接决定手机上的缩放比 —— 1080 宽的屏，卡片做到 540（2 倍渲染 →
# 1136 px）正好一比一，字号是画出来的那么大；做成横图（贴纸站右侧）整张
# 2.5:1，在竖屏上只占中间一条，字全被缩小了。
# 卡片宽度**算出来**，不要手写：数字是右对齐在每列右边界 -8 处，手写宽度
# 一旦与列宽脱节，最右那一列就会顶出卡片。
D_LAB_W, D_COL_W, D_ROW_H = 96, 128, 50
D_W = PAD * 2 + D_LAB_W + D_COL_W * 3


def daily_png(row, level_key, level_cn, ver="", now=None, with_mascot=True,
              tag=""):
    """一天的卡片：标题 + 起止/FL·NF + 三行指标表，下面站个角色。"""
    accent = LEVEL_ACCENT.get(level_key, (C_INK, CARD_BG))[0]
    W = D_W
    sh = _Sheet(W, with_mascot=with_mascot)
    y = 32
    title = row["date"] + tag
    sh.text(PAD, y, title, 26, C_INK, bold=True)
    tw = sh.text_w(title, 26, True)
    _chip(sh, PAD + tw + 12, y + 5, level_cn, accent, size=13, padh=10, h=24)
    sh.text(W - PAD, y + 5, "%d 局" % row["games"], 18, C_INK, True, anchor="rt")

    sh.text(PAD, y + 54,
            _meta_text(row["t_from"], row["t_till"],
                       row.get("fl"), row.get("nf")), 14, C_DIM)

    # 指标表：指标名 + 三列数字（最好 / 平均 / 最差）。三行指标的「好」
    # 方向不同（时间越小越好、3BV/s 与 stnb 越大越好），所以表头只能
    # 用「最好 / 平均 / 最差」这种与方向无关的说法。
    top = y + 54 + 40
    lab_w, col_w = D_LAB_W, D_COL_W
    x0 = PAD + lab_w
    heads = ("最好", "平均", "最差")
    for i, h in enumerate(heads):
        sh.text(x0 + col_w * (i + 1) - 8, top, h, 13, C_DIM, anchor="rt")
    sh.line(PAD, top + 26, W - PAD, top + 26, C_LINE)

    rows = (("时间（秒）", (row["best"], row["avg"], row["worst"]), 3),
            ("3BV/s", (row["bvs_max"], row["bvs_avg"], row["bvs_min"]), 3),
            ("stnb", (row["stnb_max"], row["stnb_avg"], row["stnb_min"]), 2))
    row_h = D_ROW_H
    for j, (label, vals, prec) in enumerate(rows):
        ry = top + 38 + row_h * j
        sh.text(PAD, ry, label, 16, C_INK)
        for i, v in enumerate(vals):
            sh.text(x0 + col_w * (i + 1) - 8, ry, "%.*f" % (prec, v), 18,
                    C_INK, True, anchor="rt")
        if j < len(rows) - 1:
            sh.line(PAD, ry + row_h - 14, W - PAD, ry + row_h - 14, C_RULE)
    bottom = top + 38 + row_h * len(rows) - 14

    fy = bottom + 28
    _footer(sh, fy, ver, now)
    return sh.render(fy + 30)


def levels_png(items, ver="", day="", now=None, with_mascot=True):
    """某一天有局的几个级别，一个级别一块往下排。

    以前是「级别 × 九列」的横表，一行一个级别：那种表只有横屏才看得下去，
    竖屏手机上字缩到看不清。三个块上下排，列还是那三列（最好 / 平均 / 最差），
    只是每块自带级别标题，竖着读就行。
    不出一行「合计」：三个级别的 BV 分布不同，把它们的平均时间再平均一次
    没有任何意义（合计局数放在标题右边就够了）。
    """
    items = [(k, cn, r) for k, cn, r in items if r]
    if not items:
        return None
    day = day or items[0][2]["date"]
    if len(items) == 1:
        # 只有一级时矩阵退化成一行，直接套单日卡版式：还能多给出起止与 FL/NF。
        k, cn, r = items[0]
        return daily_png(r, k, cn, ver, now, with_mascot,
                         tag=_today_tag(day))
    total = sum(r["games"] for _k, _cn, r in items)
    W = D_W
    sh = _Sheet(W, with_mascot=with_mascot)
    y = 32
    sh.text(PAD, y, "%s%s" % (day, _today_tag(day)), 26, C_INK, bold=True)
    sh.text(W - PAD, y + 5, "共 %d 局" % total, 18, C_INK, True, anchor="rt")

    # 列标题只写一次，三个块共用同一组列坐标（数字右对齐到同一批 x）
    top = y + 54
    lab_w, col_w = D_LAB_W, D_COL_W
    x0 = PAD + lab_w
    for i, h in enumerate(("最好", "平均", "最差")):
        sh.text(x0 + col_w * (i + 1) - 8, top, h, 13, C_DIM, anchor="rt")
    sh.line(PAD, top + 26, W - PAD, top + 26, C_LINE)

    row_h = D_ROW_H
    by = top + 26 + 18
    for j, (k, cn, r) in enumerate(items):
        accent = LEVEL_ACCENT.get(k, (C_INK, CARD_BG))[0]
        w = _chip(sh, PAD, by, cn, accent, size=13, padh=10, h=24)
        info = "%d 局 · %s" % (r["games"], _meta_text(
            r["t_from"], r["t_till"], r.get("fl"), r.get("nf"), brief=True))
        sh.text(PAD + w + 10, by + 5, info, 12, C_DIM)
        ry = by + 34
        for label, vals, prec in (
                ("时间（秒）", (r["best"], r["avg"], r["worst"]), 3),
                ("3BV/s", (r["bvs_max"], r["bvs_avg"], r["bvs_min"]), 3),
                ("stnb", (r["stnb_max"], r["stnb_avg"], r["stnb_min"]), 2)):
            sh.text(PAD, ry, label, 16, C_INK)
            for i, v in enumerate(vals):
                sh.text(x0 + col_w * (i + 1) - 8, ry, "%.*f" % (prec, v), 18,
                        C_INK, i == 1, anchor="rt")
            ry += row_h
        by = ry + 2
        if j < len(items) - 1:
            sh.line(PAD, by, W - PAD, by, C_RULE)
            by += 18

    fy = by + 12
    _footer(sh, fy, ver, now)
    return sh.render(fy + 30)



def _median(vals):
    """中位数，空序列返回 None。"""
    vals = sorted(v for v in vals if v is not None)
    n = len(vals)
    if not n:
        return None
    if n % 2:
        return vals[n // 2]
    return (vals[n // 2 - 1] + vals[n // 2]) / 2.0


WINDOW_DAYS = 7


def _pb_curve(games, min_bv=None):
    """每个 BV 的全期最快。返回 {bv: (time, game)}。"""
    out = {}
    for g in games:
        bv = int(g.get("bv") or 0)
        if min_bv and bv < min_bv:
            continue
        cur = out.get(bv)
        if cur is None or g["time"] < cur[0]:
            out[bv] = (g["time"], g)
    return out


def _med_curve(games, win=1):
    """每个 BV 的中位用时，再按 ±win 个 BV 做一次中位平滑。

    参考线用中位不用 PB：PB 是各盘面各自的最快，相邻 BV 之间没有连续性，
    连起来是一排锯齿；中位是「这个盘面我平时打多久」，线上方慢、线下方快。
    """
    bucket = {}
    for g in games:
        bucket.setdefault(int(g.get("bv") or 0), []).append(float(g["time"]))
    med = dict((bv, _median(ts)) for bv, ts in bucket.items())
    out = {}
    for bv in med:
        near = [med[b] for b in range(bv - win, bv + win + 1) if b in med]
        out[bv] = _median(near)
    return out


def _record_bvs(games, pb_ex, history):
    """历史同 BV 至少两局才标 PB，空心环只标当日严格刷新的最佳录像。"""
    cnt = Counter(g["bv"] for g in history)
    best = {}
    for g in games:
        bv = int(g.get("bv") or 0)
        t = float(g["time"])
        if bv not in best or t < best[bv][0]:
            best[bv] = (t, g)
    hit = set()
    for bv, (t, g) in best.items():
        if cnt[bv] < 2:
            continue
        cur = pb_ex.get(bv)
        if cur and t < cur[0] - 1e-9:
            hit.add(id(g))
    return hit


def _mix(c1, c2, t):
    """把 c1 往 c2 混 t（0~1），做散点的淡色。"""
    a = [int(c1[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(c2[i:i + 2], 16) for i in (1, 3, 5)]
    return "#%02x%02x%02x" % tuple(int(round(a[i] + (b[i] - a[i]) * t))
                                   for i in range(3))


def _dash_poly(sh, pts, color, width=1.0, dash=5.0, gap=3.5):
    for i in range(len(pts) - 1):
        (x1, y1), (x2, y2) = pts[i], pts[i + 1]
        dx, dy = x2 - x1, y2 - y1
        L = (dx * dx + dy * dy) ** 0.5
        if L < 0.01:
            continue
        k = 0.0
        while k < L:
            a = k / L
            b = min(1.0, (k + dash) / L)
            sh.line(x1 + dx * a, y1 + dy * a, x1 + dx * b, y1 + dy * b,
                    color, width)
            k += dash + gap


def _scatter(sh, x, y, w, h, games, ref, accent, recs, pb_ref=None):
    """BV × 用时散点 + 平时中位参考线 + PB 折线；新 BV 纪录画成空心环。

    pb_ref 只含今天之前的局：新纪录点落在 PB 线下方，破墙看得见。
    """
    pts = [(int(g["bv"]), float(g["time"])) for g in games if g.get("bv")]
    if len(pts) < 3:
        return False
    bx = [p[0] for p in pts]
    x0, x1 = min(bx), max(bx)
    if x1 - x0 < 1:
        x1 = x0 + 1
    pad = max(1, int(round((x1 - x0) * 0.05)))
    x0, x1 = x0 - pad, x1 + pad
    y1 = max(p[1] for p in pts)
    y0 = min(p[1] for p in pts)
    pin = [(b, v) for b, v in ref.items() if x0 <= b <= x1]
    if pin:
        y0 = min(y0, min(v for _b, v in pin))
        y1 = max(y1, max(v for _b, v in pin))
    ppb = ([(b, t) for b, (t, _g) in pb_ref.items() if x0 <= b <= x1]
           if pb_ref else [])
    if ppb:
        y0 = min(y0, min(t for _b, t in ppb))
        y1 = max(y1, max(t for _b, t in ppb))
    y0 = y0 * 0.94
    y1 = y1 * 1.03
    if y1 - y0 < 0.05:
        y1 = y0 + 0.05

    def fx(bv):
        return x + (bv - x0) / float(x1 - x0) * w

    def fy(t):
        return y + h - (t - y0) / float(y1 - y0) * h

    for i in (0, 1, 2):
        yy = y + h * i / 2.0
        sh.line(x, yy, x + w, yy, C_RULE if i else C_LINE)
    # 纵轴数字放在绘图区外的留白里，点上的标注永远不会压到它
    sh.text(x - 6, y - 1, "%.2f s" % y1, 11, DETAIL_DIM, anchor="rt")
    sh.text(x - 6, y + h - 11, "%.2f s" % y0, 11, DETAIL_DIM, anchor="rt")
    sh.text(x, y + h + 5, "%d BV" % x0, 11, DETAIL_DIM)
    sh.text(x + w, y + h + 5, "%d BV" % x1, 11, DETAIL_DIM, anchor="rt")
    if ppb:
        pb_pts = sorted((fx(b), fy(t)) for b, t in ppb)
        pbc = _mix(accent, CARD_BG, 0.46)
        for a, b in zip(pb_pts, pb_pts[1:]):
            sh.line(a[0], a[1], b[0], b[1], pbc, 1.4)
    if pin:
        _dash_poly(sh, sorted((fx(b), fy(t)) for b, t in pin), C_DIM, 1.0)
    soft = _mix(accent, CARD_BG, 0.45)
    for g in games:
        if not g.get("bv"):
            continue
        bv, t = int(g["bv"]), float(g["time"])
        if id(g) in recs:
            sh.dot(fx(bv), fy(t), 3.4, accent)
            sh.dot(fx(bv), fy(t), 1.9, CARD_BG)
        else:
            sh.dot(fx(bv), fy(t), 2.0, soft)
    best = min(games, key=lambda g: g["time"])
    bp = (fx(int(best["bv"])), fy(float(best["time"])))
    if id(best) not in recs:
        sh.dot(bp[0], bp[1], 3.2, accent)
    lab = "%.3f s" % best["time"]
    label_color = _mix(accent, DETAIL_INK, .52)
    if bp[0] > x + w - 78:
        sh.text(bp[0] - 7, bp[1] - 14, lab, 11, label_color, True, anchor="rb")
    elif bp[1] < y + 18:
        sh.text(bp[0] + 7, bp[1] + 13, lab, 11, label_color, True, anchor="lb")
    else:
        sh.text(bp[0] + 7, bp[1] - 14, lab, 11, label_color, True, anchor="lb")
    return True



# ----------------------------------------------------------- 详细成绩单
DETAIL_INK = "#332b45"
DETAIL_DIM = "#62566f"
DETAIL_LINE = "#e9e2eb"
DETAIL_LEVEL = {"b": ("#943957", "#fbe9f0"),
                "i": ("#3d648d", "#eaf2fa"),
                "e": ("#70508d", "#f0eaf7")}


@dataclass
class _LevelCard:
    level: str
    name: str
    games: list
    rated: list
    history: list
    window: list
    award: daily_rating.Award


def _standard_finish(g):
    return (not g.get("fail") and g.get("completed") is not False
            and g.get("mode") in (None, "", "0", 0)
            and (g.get("bv") or 0) > 0 and (g.get("time") or 0) > 0
            and math.isfinite(g["time"]))


def _scorecards(items, games_by_level, day, all_games=None):
    # 与每日页、PB 页一致，已勾选目录共同构成一份本地档案。比赛编号或改名不会截断历史。
    today = {lv: [g for g in games_by_level.get(lv, ()) if _standard_finish(g)]
             for lv, _, row in items if row and lv in core.LEVELS}
    history = {lv: defaultdict(list) for lv in today if today[lv]}
    if not history:
        return []
    for g in all_games or ():
        lv = g.get("level")
        if lv in history and _standard_finish(g):
            when = core.day_text(daily_rating.stamp(g))
            if when and when < day:
                history[lv][when].append(g)
    cards = []
    for lv, name, _ in items:
        if lv not in history:
            continue
        games, days = today[lv], history[lv]
        gate = core.BV_MIN_DEFAULT[lv]
        state = daily_rating.LevelHistory(lv)
        dates = sorted(days)
        for previous in dates:
            past = days[previous]
            state.assess(previous, [g for g in past if g["bv"] >= gate], details=False)
        rated = [g for g in games if g["bv"] >= gate]
        result = state.assess(day, rated)
        cards.append(_LevelCard(lv, name, games, rated, [g for d in dates for g in days[d]],
                                [g for d in dates[-WINDOW_DAYS:] for g in days[d]], result))
    return cards


@lru_cache(maxsize=len(daily_rating.STICKER_NAMES))
def _detail_sticker(stem):
    from PIL import Image
    for root in _mascot_dirs():
        try:
            with Image.open(os.path.join(root, "stickers", stem + ".png")) as src:
                return src.convert("RGBA").resize((_px(72), _px(72)), Image.LANCZOS)
        except OSError:
            continue
    return None


def _detail_table(sh, y, card, prefix, compact):
    lv = card.level
    fg, bg = DETAIL_LEVEL[lv]
    right = sh.W - PAD
    sh.rect(PAD, y, 54, 27, bg, 13)
    sh.text(PAD + 27, y + 13, card.name, 15, fg, True, anchor="mm")
    sample = "%d 局计入统计 · BV ≥ %d" % (len(card.rated), core.BV_MIN_DEFAULT[lv])
    sh.text(right, y + 7, sample, 12, DETAIL_DIM, anchor="rt")
    sh.text(PAD + 66, y + 5, "完成 %d 局" % len(card.games), 15, DETAIL_INK, True)
    y += 41
    if card.award.badge:
        badge = card.award.badge
        sh.rect(PAD, y, sh.text_w(badge, 12, True) + 18, 22, "#fff2dc", 9)
        sh.text(PAD + 9, y + 4, badge, 12, "#82561e", True)
        y += 31
    mid = PAD + 287
    sh.rect(PAD, y, right - PAD, 30, bg, 6)
    for x, label, anchor in [(PAD + 12, "指标", "lt"), (mid, prefix + "最佳", "rt"),
                             (right - 12, prefix + " AVG", "rt")]:
        sh.text(x, y + 8, label, 13, DETAIL_DIM, True, anchor=anchor)
    y += 30
    height = 39 if compact else 49
    for key in daily_rating.METRICS:
        values = [daily_rating.metric(g, key, lv) for g in card.rated]
        best = (min(values) if key == "time" else max(values)) if values else None
        avg = sum(values) / len(values) if values else None
        fmt = "%.3f" if key == "time" else "%.2f"
        sh.text(PAD + 12, y + height / 2, "用时 / s" if key == "time" else daily_rating.METRIC_NAMES[key],
                16, DETAIL_INK, anchor="lm")
        sh.text(mid, y + height / 2, fmt % best if values else "—", 22 if compact else 24, fg, True, anchor="rm")
        sh.text(right - 12, y + height / 2, fmt % avg if values else "—", 19, DETAIL_INK, anchor="rm")
        sh.line(PAD + 10, y + height - 1, right - 10, y + height - 1, DETAIL_LINE)
        y += height
    return y


def _detail_chart(sh, y, card, compact):
    if len(card.games) < 3:
        return y
    accent = LEVEL_ACCENT[card.level][0]
    med = _med_curve(card.window)
    pb = _pb_curve(card.history)
    recs = _record_bvs(card.games, pb, card.history)
    y += 22
    sh.text(PAD, y, "BV × 用时", 17, DETAIL_INK, True)
    legend = [("当日", "today")]
    if pb:
        legend.append(("历史 PB", "pb"))
    if med:
        legend.append(("近 7 个扫雷日中位", "median"))
    if recs:
        legend.append(("总榜新 PB", "record"))
    x = sh.W - PAD - sum(17 + sh.text_w(label, 11) + 9 for label, _ in legend) + 9
    for label, mark in legend:
        cy = y + 10
        if mark == "median":
            sh.line(x, cy, x + 5, cy, C_DIM)
            sh.line(x + 8, cy, x + 13, cy, C_DIM)
        elif mark == "pb":
            sh.line(x, cy, x + 13, cy, _mix(accent, CARD_BG, .46), 1.5)
        else:
            sh.dot(x + 7, cy, 3, accent)
            if mark == "record":
                sh.dot(x + 7, cy, 1.7, CARD_BG)
        sh.text(x + 17, y + 4, label, 11, DETAIL_DIM)
        x += 17 + sh.text_w(label, 11) + 9
    h = 126 if compact else 171
    _scatter(sh, PAD + 48, y + 34, sh.W - PAD * 2 - 50, h, card.games, med, accent, recs, pb)
    bottom = y + 34 + h + 27
    if len(card.rated) < len(card.games):
        sh.text(PAD, bottom, "图含全部 %d 局，表格只计达标局。" % len(card.games), 11, DETAIL_DIM)
        bottom += 20
    return bottom


def levels_detail_png(items, games_by_level, ver="", day="", now=None,
                      with_mascot=True, all_games=None):
    """单级和多级共用成绩单，右上角展示当日选中的一张表情。"""
    items = [item for item in items if item[2]]
    if not items:
        return None
    day = day or items[0][2]["date"]
    cards = _scorecards(items, games_by_level, day, all_games)
    if not cards:
        return None
    main = max(cards, key=lambda c: c.award.rank(c.level, len(c.rated), len(c.games)))
    result = main.award
    now = now or datetime.now()
    prefix = "今日" if day == now.strftime("%Y-%m-%d") else "当日"
    date = datetime.strptime(day, "%Y-%m-%d")
    weekday = "一二三四五六日"[date.weekday()]
    sh = _Sheet(D_W, with_mascot=False)
    right = sh.W - PAD
    sh.text(PAD, 24, prefix + "总结", 29, DETAIL_INK, True)
    sh.text(PAD, 67, date.strftime("%Y.%m.%d") + "   /   星期" + weekday, 13, DETAIL_DIM)
    sh.line(PAD, 113, right, 113, DETAIL_LINE)
    y = 133
    compact = len(cards) > 1
    for i, card in enumerate(cards):
        if i:
            sh.line(PAD, y + 8, right, y + 8, DETAIL_LINE)
            y += 26
        y = _detail_table(sh, y, card, prefix, compact)
        y = _detail_chart(sh, y, card, compact)
    sh.line(PAD, y + 10, right, y + 10, DETAIL_LINE)
    sh.text(PAD, y + 26, "元神工具箱" + ("  v" + ver if ver else ""), 12, DETAIL_DIM, True)
    sh.text(right, y + 27, "本地录像 · 收录成绩", 11, DETAIL_DIM, anchor="rt")
    image = sh.render(y + 56)
    if with_mascot:
        sticker = _detail_sticker(result.sticker(day, main.level))
        if sticker is not None:
            image.paste(sticker, (_px(sh.MARGIN + right - 72), _px(sh.MARGIN + 30)), sticker)
    return image


# --------------------------------------------------------------- 剪贴板
def clipboard_dib(img):
    """生成 Windows CF_DIB 数据，跳过 BMP 文件的 14 字节文件头。"""
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "BMP")
    return buf.getvalue()[14:]


def copy_image(img):
    """把 PIL 图放进剪贴板，用 CF_DIB（Windows 原生，无需 pywin32）。

    64 位下必须声明 argtypes：HGLOBAL 是指针宽度，按默认的 int 传会把句柄
    截断成 32 位，运气好失败、运气不好直接让进程崩掉。
    """
    if img is None:
        return False
    dib = clipboard_dib(img)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    k32.GlobalAlloc.restype = wintypes.HGLOBAL
    k32.GlobalAlloc.argtypes = (wintypes.UINT, ctypes.c_size_t)
    k32.GlobalLock.restype = wintypes.LPVOID
    k32.GlobalLock.argtypes = (wintypes.HGLOBAL,)
    k32.GlobalUnlock.argtypes = (wintypes.HGLOBAL,)
    k32.GlobalFree.argtypes = (wintypes.HGLOBAL,)
    u32.SetClipboardData.restype = wintypes.HANDLE
    u32.SetClipboardData.argtypes = (wintypes.UINT, wintypes.HANDLE)
    u32.OpenClipboard.argtypes = (wintypes.HWND,)

    if not u32.OpenClipboard(None):
        return False
    try:
        u32.EmptyClipboard()
        h = k32.GlobalAlloc(0x0042, len(dib))       # GMEM_MOVEABLE | ZEROINIT
        if not h:
            return False
        p = k32.GlobalLock(h)
        if not p:
            k32.GlobalFree(h)
            return False
        ctypes.memmove(p, dib, len(dib))
        k32.GlobalUnlock(h)
        if not u32.SetClipboardData(8, h):          # 8 = CF_DIB
            k32.GlobalFree(h)                      # 没移交成功就还是自己的
            return False
        return True                                  # 句柄归剪贴板，别自己释放
    finally:
        u32.CloseClipboard()
