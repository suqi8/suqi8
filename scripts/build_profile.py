#!/usr/bin/env python3
"""Generate the profile README and its SVGs (neofetch card, link buttons, heatmap).

Every number is fetched live on each run; nothing about the account is hard-coded.
Settings live in profile.config.json. Only dependency: Pillow.

    GITHUB_TOKEN=... python scripts/build_profile.py
"""
from __future__ import annotations

import colorsys
import datetime as dt
import hashlib
import html
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from collections import deque
from pathlib import Path

from PIL import Image, ImageEnhance, ImageFilter

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "assets" / "generated"
CFG = json.loads((ROOT / "profile.config.json").read_text(encoding="utf-8"))
USER = CFG["username"]
TOKEN = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
UA = f"{USER}-profile-builder"

FONT = "'JetBrains Mono','Cascadia Code','SFMono-Regular',Consolas,'Liberation Mono',Menlo,monospace"
SANS = "-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei','Noto Sans CJK SC',sans-serif"

# Same pastel-pink card in both GitHub themes: it is meant to look pink everywhere.
PINK = {
        "bg": "#fefdfd", "bg2": "#fbf8f9", "border": "#ebe3e7", "bar": "#f6f1f3",
        "text": "#3d3540", "muted": "#9a8c94", "key": "#b85a7e", "accent": "#3b8fd0",
        "heat": ["#f2edef", "#ead8df", "#dcbac8", "#c995ab", "#b2728d"],
    }
THEMES = {"dark": PINK, "light": PINK}
DOTS = ["#ff6b8b", "#ffc66d", "#7ee0a8"]
PALETTE = ["#ff9ec0", "#ffc8a2", "#fff1a8", "#b8f0c8", "#a6e4ff", "#b9c8ff", "#d7c8ff", "#e7e2f0"]


# ----------------------------------------------------------------- fetching
def http(url: str, *, api: bool = True) -> bytes:
    headers = {"User-Agent": UA}
    if api:
        headers["Accept"] = "application/vnd.github+json"
        if TOKEN:
            headers["Authorization"] = f"Bearer {TOKEN}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()


def api(path: str):
    return json.loads(http("https://api.github.com" + path))


def fetch_user() -> dict:
    return api(f"/users/{USER}")


def fetch_repos() -> list[dict]:
    repos, page = [], 1
    while True:
        batch = api(f"/users/{USER}/repos?per_page=100&type=owner&page={page}")
        repos += batch
        if len(batch) < 100:
            return repos
        page += 1


def fetch_languages(repos: list[dict]) -> list[tuple[str, float]]:
    cfg = CFG["languages"]
    total: dict[str, int] = {}
    for r in repos:
        if r["fork"] and not cfg.get("include_forks"):
            continue
        if r.get("archived") or not r.get("language"):
            continue
        for lang, size in api(f"/repos/{r['full_name']}/languages").items():
            if lang in cfg.get("exclude", []):
                continue
            total[lang] = total.get(lang, 0) + size
    s = sum(total.values()) or 1
    ranked = sorted(total.items(), key=lambda kv: -kv[1])
    return [(k, v * 100 / s) for k, v in ranked[: cfg.get("top", 4)]]


def fetch_commit_count() -> int:
    q = urllib.parse.quote(f"author:{USER}")
    return api(f"/search/commits?q={q}&per_page=1")["total_count"]


def fetch_contributions() -> tuple[int, list[tuple[dt.date, int, int]]]:
    """Scrape the public contributions calendar: (total last year, [(date, count, level)])."""
    page = http(f"https://github.com/users/{USER}/contributions", api=False).decode("utf-8")
    m = re.search(r'id="js-contribution-activity-description"[^>]*>\s*([\d,]+)\s+contribution', page)
    total = int(m.group(1).replace(",", "")) if m else 0
    counts: dict[str, int] = {}
    for cid, text in re.findall(r'<tool-tip[^>]*\bfor="([^"]+)"[^>]*>([^<]*)</tool-tip>', page):
        n = re.match(r"\s*([\d,]+) contribution", text)
        counts[cid] = int(n.group(1).replace(",", "")) if n else 0
    days = []
    for td in re.findall(r"<td[^>]*ContributionCalendar-day[^>]*>", page):
        d = re.search(r'data-date="([\d-]+)"', td)
        i = re.search(r'\bid="([^"]+)"', td)
        lv = re.search(r'data-level="(\d)"', td)
        if not (d and i):
            continue
        days.append((dt.date.fromisoformat(d.group(1)), counts.get(i.group(1), 0), int(lv.group(1)) if lv else 0))
    days.sort()
    if not days:
        raise SystemExit("contributions page returned no calendar cells; layout may have changed")
    return total, days


# ------------------------------------------------------------------ helpers
def esc(s) -> str:
    return html.escape(str(s), quote=True)


def fmt(n: int) -> str:
    return f"{n:,}"


def uptime(created: str, today: dt.date) -> str:
    c = dt.date.fromisoformat(created[:10])
    y, m, d = today.year - c.year, today.month - c.month, today.day - c.day
    if d < 0:
        m -= 1
        prev = (today.replace(day=1) - dt.timedelta(days=1))
        d += prev.day
    if m < 0:
        y -= 1
        m += 12
    parts = [(y, "year"), (m, "month"), (d, "day")]
    return ", ".join(f"{v} {u}{'s' if v != 1 else ''}" for v, u in parts if v) or "0 days"


def streaks(days: list[tuple[dt.date, int, int]]) -> tuple[int, int]:
    best = run = 0
    for _, n, _ in days:
        run = run + 1 if n else 0
        best = max(best, run)
    cur = 0
    seq = [n for _, n, _ in days]
    if seq and seq[-1] == 0:  # today not started yet: count from yesterday
        seq = seq[:-1]
    for n in reversed(seq):
        if not n:
            break
        cur += 1
    return cur, best


# --------------------------------------------------------------- portrait
def portrait_dots() -> tuple[int, int, list[tuple[int, int, str, float, bool]]]:
    """Downsample the portrait into a dot grid and cut out the backdrop.

    Keying is by saturation (pastel/white backdrop = low saturation, bright),
    never by brightness alone. But grey hair, white apron and skin are also
    low-saturation and touch the backdrop, so a plain threshold or flood fill
    leaks straight into the character. Instead the flood fill runs at 4x the
    dot resolution, starts at the image border and stops at line-art edges;
    thin leftovers (plush outlines) are removed with a morphological opening
    and a minimum island size.
    """
    p = CFG["portrait"]
    im = Image.open(ROOT / p["path"]).convert("RGB")
    if p.get("saturation", 1) != 1:
        im = ImageEnhance.Color(im).enhance(p["saturation"])
    if p.get("contrast", 1) != 1:
        im = ImageEnhance.Contrast(im).enhance(p["contrast"])
    cols = p["cols"]
    rows = round(cols * im.height / im.width)
    sub = 4
    W, H = cols * sub, rows * sub
    hi = im.resize((W, H), Image.LANCZOS)
    edge = hi.convert("L").filter(ImageFilter.FIND_EDGES).filter(ImageFilter.MaxFilter(3)).load()
    hp = hi.load()
    px = im.resize((cols, rows), Image.LANCZOS).load()
    if not p.get("cutout", True):  # render the whole picture, every dot
        return cols, rows, [(x, y, "#%02x%02x%02x" % px[x, y], 1.0, False) for y in range(rows) for x in range(cols)]

    def bg_like(c):
        _, s, v = colorsys.rgb_to_hsv(*(x / 255 for x in c))
        return s <= p["bg_saturation_max"] and v >= p["bg_value_min"]

    # 1. edge-stopped flood fill from the border (inset: the edge filter is noisy there)
    B, et = 3, p["edge_threshold"]
    bg = bytearray(W * H)
    q = deque()
    for x in range(B, W - B):
        q.append((x, B))
        if p.get("seed_bottom", True):
            q.append((x, H - 1 - B))
    for y in range(B, int((H - B) * p.get("seed_sides_until", 1.0))):
        q.append((B, y)); q.append((W - 1 - B, y))
    while q:
        x, y = q.popleft()
        if not (B <= x < W - B and B <= y < H - B) or bg[y * W + x]:
            continue
        if edge[x, y] > et or not bg_like(hp[x, y]):
            continue
        bg[y * W + x] = 1
        q.extend(((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)))

    keep = [[False] * cols for _ in range(rows)]
    for gy in range(rows):
        for gx in range(cols):
            n = sum(bg[(gy * sub + j) * W + gx * sub + i] for j in range(sub) for i in range(sub))
            border = gy == 0 or (gx in (0, cols - 1) and gy < rows * p.get("seed_sides_until", 1.0))
            keep[gy][gx] = not (n > sub * sub * 0.6 or (border and bg_like(px[gx, gy])))

    # 2. opening (erode, dilate) strips 1-2 dot wide outlines
    def morph(m, fn):
        return [[fn(m[yy][xx] for yy in range(max(0, y - 1), min(rows, y + 2)) for xx in range(max(0, x - 1), min(cols, x + 2)))
                 for x in range(cols)] for y in range(rows)]
    opened = morph(morph(keep, all), any)
    keep = [[keep[y][x] and opened[y][x] for x in range(cols)] for y in range(rows)]

    # 3. drop small islands
    seen = [[False] * cols for _ in range(rows)]
    for y0 in range(rows):
        for x0 in range(cols):
            if not keep[y0][x0] or seen[y0][x0]:
                continue
            comp, dq = [], deque([(x0, y0)])
            seen[y0][x0] = True
            while dq:
                x, y = dq.popleft()
                comp.append((x, y))
                for xx, yy in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
                    if 0 <= xx < cols and 0 <= yy < rows and keep[yy][xx] and not seen[yy][xx]:
                        seen[yy][xx] = True
                        dq.append((xx, yy))
            if len(comp) < p["min_island"]:
                for x, y in comp:
                    keep[y][x] = False

    fade_from = int(rows * p.get("fade_from", 1))
    dots = []
    for y in range(rows):
        fade = 1.0 if y < fade_from else max(0.0, 1 - (y - fade_from + 1) / (rows - fade_from + 1))
        for x in range(cols):
            r, g, b = px[x, y]
            dots.append((x, y, f"#{r:02x}{g:02x}{b:02x}", fade, not keep[y][x]))
    return cols, rows, dots


# ------------------------------------------------------------------- cute bits
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def mood(cur: int, week: int) -> str:
    if cur >= 7:
        return "(=^･ω･^=) ✧ on a roll"
    if week >= 20:
        return "(•̀ω•́)و busy week"
    if cur >= 1:
        return "(•ω•) ♪ coding"
    return "(-ω-) zzZ napping"


def cat(x: float, y: float, s: float, fill: str, eye: str) -> str:
    return (
        f'<g transform="translate({x} {y}) scale({s})">'
        f'<path d="M-9 -2 L-8 -12 L-2 -7 Q0 -8 2 -7 L8 -12 L9 -2 Q9 7 0 7 Q-9 7 -9 -2z" fill="{fill}"/>'
        f'<circle cx="-3.6" cy="-1" r="1.3" fill="{eye}"/><circle cx="3.6" cy="-1" r="1.3" fill="{eye}"/>'
        f'<path d="M-1.6 2.2 Q0 3.6 1.6 2.2" fill="none" stroke="{eye}" stroke-width="1" stroke-linecap="round"/>'
        "</g>"
    )


def sparkle(x: float, y: float, r: float, fill: str, delay: float) -> str:
    k = r * 0.28
    return (
        f'<path class="tw" style="animation-delay:{delay:.1f}s" fill="{fill}" '
        f'd="M{x} {y-r} Q{x+k} {y-k} {x+r} {y} Q{x+k} {y+k} {x} {y+r} Q{x-k} {y+k} {x-r} {y} Q{x-k} {y-k} {x} {y-r}z"/>'
    )


# ------------------------------------------------------------------- card
def render_card(t: dict, data: dict, grid) -> str:
    cols, rows, dots = grid
    PAD, BAR = 26, 38
    cell = float(CFG["portrait"].get("cell", 7))
    radius = cell * 0.44
    pw, ph = cols * cell, rows * cell
    sx, sy = PAD + 8, BAR + 22
    W = int(sx + pw + 40 + 560 + PAD)
    data["card_w"] = W

    right_x = sx + pw + 40
    key_w = 112
    lh = 23
    lines: list[tuple[str, str] | None | str] = []
    lines.append("__title__")
    lines.append("__rule__")
    info = CFG["info"]
    lines += [("OS", info["OS"]), ("Host", info["Host"]), ("Uptime", data["uptime"]), ("Shell", info["Shell"])]
    lines.append(("Languages", "  ".join(f"{k} {v:.0f}%" for k, v in data["languages"])))
    lines += [("Focus", info["Focus"]), ("Contact", info["Contact"])]
    lines.append(None)
    lines += [
        ("Repos", f"{data['repos_own']} original · {data['repos_all']} public"),
        ("Stars", f"★ {fmt(data['stars'])}"),
        ("Followers", fmt(data["followers"])),
        ("Commits", fmt(data["commits"])),
        ("Contrib", f"{fmt(data['contrib_total'])} in the last year"),
        ("Streak", f"{data['streak_cur']} days · best {data['streak_best']}"),
        ("This week", f"{data['week']} contributions"),
        ("Fav day", f"{data['fav_day']}s"),
        ("Mood", mood(data["streak_cur"], data["week"])),
    ]
    lines.append(None)
    lines.append("__palette__")

    text_h = lh * (len(lines) + 2)
    H = int(max(sy + ph + 40, BAR + 30 + text_h) + PAD)
    text_top = BAR + max(40, (H - BAR - text_h) / 2)

    o = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" role="img" aria-label="{esc(USER)} neofetch card">',
        "<style>",
        f".m{{font-family:{FONT};font-size:14px}} .k{{fill:{t['key']};font-weight:700}} .v{{fill:{t['text']}}}",
        f".mu{{fill:{t['muted']}}} .a{{fill:{t['accent']};font-weight:700}}",
        ".ln{opacity:0;animation:in .45s ease-out forwards}",
        "@keyframes in{from{opacity:0;transform:translateX(-6px)}to{opacity:1;transform:none}}",
        ".cur{animation:blink 1.1s steps(1) infinite}@keyframes blink{50%{opacity:0}}",
        ".tw{animation:tw 2.4s ease-in-out infinite}@keyframes tw{0%,100%{opacity:.25}50%{opacity:.9}}",
        "@media (prefers-reduced-motion:reduce){.ln{animation:none;opacity:1}.cur,.tw{animation:none}}",
        "</style>",
        f'<defs><linearGradient id="bgg" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="{t["bg"]}"/><stop offset="1" stop-color="{t.get("bg2", t["bg"])}"/></linearGradient></defs>',
        f'<rect x=".5" y=".5" width="{W-1}" height="{H-1}" rx="14" fill="url(#bgg)" stroke="{t["border"]}"/>',
        f'<path d="M14.5 .5h{W-29}a14 14 0 0 1 14 14v{BAR-14}h-{W-1}v-{BAR-14}a14 14 0 0 1 14-14z" fill="{t["bar"]}"/>',
        f'<line x1="1" y1="{BAR}.5" x2="{W-1}" y2="{BAR}.5" stroke="{t["border"]}"/>',
    ]
    for i, c in enumerate(DOTS):
        o.append(f'<circle cx="{22 + i * 20}" cy="{BAR/2}" r="6" fill="{c}"/>')
    o.append(f'<text x="{W/2}" y="{BAR/2 + 5}" text-anchor="middle" class="m mu" font-size="13">{esc(USER)}@{esc(CFG["prompt_host"])}: ~ — neofetch</text>')

    o.append(cat(W - 34, BAR / 2 + 2, 1.05, t["muted"], t["bg"]))
    o.append('<g>')
    for x, y, color, fade, is_bg in dots:
        cx, cy = sx + x * cell + cell / 2, sy + y * cell + cell / 2
        if not is_bg and fade > 0.02:
            op = f' fill-opacity="{fade:.2f}"' if fade < 1 else ""
            o.append(f'<circle cx="{cx:g}" cy="{cy:g}" r="{radius:.2f}" fill="{color}"{op}/>')
    o.append("</g>")
    credit = CFG["portrait"].get("credit")
    if credit:
        o.append(f'<text x="{sx + pw/2}" y="{sy + ph + 26}" text-anchor="middle" font-family="{SANS}" font-size="11" fill="{t["muted"]}">{esc(credit)}</text>')

    # info lines
    y = text_top
    for i, ln in enumerate(lines):
        delay = f' style="animation-delay:{0.15 + i*0.06:.2f}s"'
        if ln == "__title__":
            tx = right_x + 8.6 * (len(USER) + 1 + len(CFG["prompt_host"])) + 14
            o += [sparkle(tx, y - 9, 6, t["key"], 0), sparkle(tx + 14, y - 1, 3.5, t["accent"], 0.8), sparkle(tx + 24, y - 13, 2.6, t["key"], 1.5)]
            o.append(f'<text x="{right_x}" y="{y}" class="m ln"{delay}><tspan class="k">{esc(USER)}</tspan><tspan class="v">@</tspan><tspan class="a">{esc(CFG["prompt_host"])}</tspan></text>')
        elif ln == "__rule__":
            o.append(f'<text x="{right_x}" y="{y}" class="m mu ln"{delay}>{"-" * (len(USER) + 1 + len(CFG["prompt_host"]))}</text>')
        elif ln == "__palette__":
            g = [f'<g class="ln"{delay}>']
            for j, c in enumerate(PALETTE):
                g.append(f'<rect x="{right_x + j*30}" y="{y-14}" width="26" height="16" rx="4" fill="{c}"/>')
            g.append("</g>")
            o += g
        elif ln is None:
            pass
        else:
            k, v = ln
            o.append(f'<text x="{right_x}" y="{y}" class="m ln"{delay}><tspan class="k">{esc(k)}</tspan><tspan class="v" x="{right_x + key_w}">{esc(v)}</tspan></text>')
        y += lh
    y += 6
    o.append(f'<text x="{right_x}" y="{y}" class="m ln" style="animation-delay:{0.15 + len(lines)*0.06:.2f}s"><tspan class="k">{esc(USER)}</tspan><tspan class="v">@{esc(CFG["prompt_host"])}:~$ </tspan><tspan class="cur a">▌</tspan></text>')
    for i in range(4):
        px_, py_ = W - 150 + i * 32, H - 26 - i * 9 + (6 if i % 2 else 0)
        o.append(f'<g opacity="{0.14 + i * 0.07:.2f}" transform="rotate(62 {px_} {py_})">{paw(px_, py_, 0.95, t["key"])}</g>')
    o.append("</svg>")
    return "\n".join(o)


# ---------------------------------------------------------------- buttons
def render_button(b: dict, stars: int | None) -> str:
    W, H = 300, 64
    star = f"★ {fmt(stars)}" if stars is not None else ""
    return "\n".join([
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" role="img" aria-label="{esc(b["label"])}">',
        "<defs><linearGradient id=\"g\" x1=\"0\" y1=\"0\" x2=\"1\" y2=\"1\">",
        f'<stop offset="0" stop-color="{b["color"]}"/><stop offset="1" stop-color="#ffffff" stop-opacity=".55"/>',
        "</linearGradient></defs>",
        f'<rect x="1" y="1" width="{W-2}" height="{H-2}" rx="16" fill="{b["color"]}"/>',
        f'<rect x="1" y="1" width="{W-2}" height="{H-2}" rx="16" fill="url(#g)" opacity=".6"/>',
        f'<rect x="1.5" y="1.5" width="{W-3}" height="{H-3}" rx="15.5" fill="none" stroke="#2b2533" stroke-opacity=".12"/>',
        f'<text x="20" y="29" font-family="{FONT}" font-size="17" font-weight="700" fill="#2b2533">{esc(b["label"])}</text>',
        f'<text x="20" y="49" font-family="{SANS}" font-size="12" fill="#2b2533" fill-opacity=".72">{esc(b["sub"])}</text>',
        f'<text x="{W-20}" y="29" text-anchor="end" font-family="{FONT}" font-size="13" font-weight="700" fill="#2b2533" fill-opacity=".8">{esc(star)}</text>',
        f'<text x="{W-20}" y="49" text-anchor="end" font-family="{FONT}" font-size="15" fill="#2b2533" fill-opacity=".7">→</text>',
        "</svg>",
    ])


# ---------------------------------------------------------------- heatmap
def paw(x: float, y: float, s: float, fill: str) -> str:
    return (
        f'<g fill="{fill}" transform="translate({x} {y}) scale({s})">'
        '<ellipse cx="0" cy="3" rx="5" ry="4.2"/><circle cx="-5.4" cy="-3" r="2.1"/><circle cx="-2" cy="-6" r="2.1"/>'
        '<circle cx="2" cy="-6" r="2.1"/><circle cx="5.4" cy="-3" r="2.1"/></g>'
    )


def render_heatmap(t: dict, data: dict) -> str:
    days = data["days"]
    W, PAD, cell, gap = data.get("card_w", 960), 26, 13, 3
    step = cell + gap
    first = days[0][0]
    start = first - dt.timedelta(days=(first.weekday() + 1) % 7)  # align to Sunday
    weeks = (days[-1][0] - start).days // 7 + 1
    gx = (W - weeks * step + gap) / 2 + 14
    gy = 74
    H = gy + 7 * step + 46
    o = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" role="img" aria-label="contribution heatmap">',
        "<style>.c{opacity:0;animation:pop .5s ease-out forwards}@keyframes pop{to{opacity:1}}"
        "@media (prefers-reduced-motion:reduce){.c{animation:none;opacity:1}}</style>",
        f'<defs><linearGradient id="bgg" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="{t["bg"]}"/><stop offset="1" stop-color="{t.get("bg2", t["bg"])}"/></linearGradient></defs>',
        f'<rect x=".5" y=".5" width="{W-1}" height="{H-1}" rx="14" fill="url(#bgg)" stroke="{t["border"]}"/>',
        paw(PAD + 10, 32, 1.25, t["key"]),
        f'<text x="{PAD + 26}" y="37" font-family="{FONT}" font-size="15" font-weight="700" fill="{t["text"]}">{fmt(data["contrib_total"])} contributions in the last year</text>',
        f'<text x="{W - PAD}" y="37" text-anchor="end" font-family="{FONT}" font-size="13" fill="{t["muted"]}">streak <tspan fill="{t["key"]}" font-weight="700">{data["streak_cur"]}d</tspan> · best <tspan fill="{t["accent"]}" font-weight="700">{data["streak_best"]}d</tspan></text>',
    ]
    last_month = None
    for w in range(weeks):
        d = start + dt.timedelta(days=w * 7)
        if d.month != last_month and w < weeks - 2:
            o.append(f'<text x="{gx + w*step}" y="{gy - 8}" font-family="{FONT}" font-size="11" fill="{t["muted"]}">{d.strftime("%b")}</text>')
            last_month = d.month
    for i, name in ((1, "Mon"), (3, "Wed"), (5, "Fri")):
        o.append(f'<text x="{gx - 8}" y="{gy + i*step + 10}" text-anchor="end" font-family="{FONT}" font-size="10" fill="{t["muted"]}">{name}</text>')
    for d, n, lv in days:
        w = (d - start).days // 7
        r = (d - start).days % 7
        delay = 0.004 * w * 7 + 0.004 * r
        o.append(
            f'<rect class="c" style="animation-delay:{delay:.2f}s" x="{gx + w*step:.1f}" y="{gy + r*step}" width="{cell}" height="{cell}" rx="3.5" fill="{t["heat"][min(lv, 4)]}">'
            f"<title>{d.isoformat()}: {n}</title></rect>"
        )
    ly = gy + 7 * step + 22
    lx = W - PAD - 5 * step - 40
    o.append(f'<text x="{lx - 8}" y="{ly + 10}" text-anchor="end" font-family="{FONT}" font-size="11" fill="{t["muted"]}">less</text>')
    for i, c in enumerate(t["heat"]):
        o.append(f'<rect x="{lx + i*step}" y="{ly}" width="{cell}" height="{cell}" rx="3.5" fill="{c}"/>')
    o.append(f'<text x="{lx + 5*step + 4}" y="{ly + 10}" font-family="{FONT}" font-size="11" fill="{t["muted"]}">more</text>')
    o.append(f'<text x="{PAD}" y="{ly + 10}" font-family="{FONT}" font-size="11" fill="{t["muted"]}">updated {esc(data["today"].isoformat())}</text>')
    bd, bn, _ = max(days, key=lambda d: d[1])
    o.append(f'<text x="{W/2}" y="{ly + 10}" text-anchor="middle" font-family="{FONT}" font-size="11" fill="{t["muted"]}">busiest day <tspan fill="{t["key"]}" font-weight="700">{bd.strftime("%b %d")} · {bn}</tspan> ♡</text>')
    o.append("</svg>")
    return "\n".join(o)


# ----------------------------------------------------------------- README
def write_svg(name: str, svg: str) -> str:
    """Write the file and return its raw URL with a content-hash version.

    GitHub's camo proxy caches images by URL, so without ?v=<hash> a changed
    SVG keeps rendering the stale copy.
    """
    path = OUT / name
    path.write_text(svg, encoding="utf-8", newline="\n")
    h = hashlib.sha1(svg.encode("utf-8")).hexdigest()[:10]
    return f"https://raw.githubusercontent.com/{USER}/{USER}/{CFG['branch']}/assets/generated/{name}?v={h}"


def picture(dark: str, light: str, alt: str, width: str = "100%") -> str:
    return (
        "<picture>\n"
        f'  <source media="(prefers-color-scheme: dark)" srcset="{dark}">\n'
        f'  <source media="(prefers-color-scheme: light)" srcset="{light}">\n'
        f'  <img alt="{esc(alt)}" src="{light}" width="{width}">\n'
        "</picture>"
    )


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    user = fetch_user()
    repos = fetch_repos()
    own = [r for r in repos if not r["fork"]]
    contrib_total, days = fetch_contributions()
    cur, best = streaks(days)
    today = days[-1][0]
    data = {
        "today": today,
        "uptime": uptime(user["created_at"], today),
        "languages": fetch_languages(repos),
        "repos_all": user["public_repos"],
        "repos_own": len(own),
        "stars": sum(r["stargazers_count"] for r in own),
        "followers": user["followers"],
        "commits": fetch_commit_count(),
        "contrib_total": contrib_total,
        "days": days,
        "streak_cur": cur,
        "streak_best": best,
        "week": sum(n for _, n, _ in days[-7:]),
        "fav_day": WEEKDAYS[max(range(7), key=lambda w: sum(n for d, n, _ in days if d.weekday() == w))],
    }
    by_name = {r["full_name"].lower(): r for r in repos}
    grid = portrait_dots()

    card = {k: write_svg(f"card-{k}.svg", render_card(t, data, grid)) for k, t in THEMES.items()}
    heat = {k: write_svg(f"heatmap-{k}.svg", render_heatmap(t, data)) for k, t in THEMES.items()}
    buttons = []
    for i, b in enumerate(CFG["buttons"]):
        repo = by_name.get(b.get("repo", "").lower())
        url = write_svg(f"button-{i}.svg", render_button(b, repo["stargazers_count"] if repo else None))
        buttons.append(f'<a href="{esc(b["url"])}"><img alt="{esc(b["label"])}" src="{url}" width="32%"></a>')

    readme = "\n".join([
        "<!-- Generated by scripts/build_profile.py — edit profile.config.json instead. -->",
        '<div align="center">',
        "",
        picture(card["dark"], card["light"], f"{USER} neofetch"),
        "",
        "<p>",
        "\n".join(buttons),
        "</p>",
        "",
        picture(heat["dark"], heat["light"], "contribution heatmap"),
        "",
        "</div>",
        "",
    ])
    (ROOT / "README.md").write_text(readme, encoding="utf-8", newline="\n")
    print(json.dumps({k: v for k, v in data.items() if k not in ("days",)}, default=str, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    sys.exit(main())
