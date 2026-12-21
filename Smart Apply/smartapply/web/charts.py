"""Inline SVG charts for the dashboard (no script needed to draw them; app.js adds the hover labels from `data-tip`).

Dataviz skill rules applied: thin marks, 4px rounded data ends square at the baseline, a 2px surface gap between
stacked segments, recessive grid and axes, one baseline, a legend for 2+ series, a hover label on every mark and a
table under every chart. Colors are CSS variables (style.css): --s-this / --s-last (ordinal violet pair) and
--c1..--c3 (categorical violet, orange, aqua), validated light and dark."""

from __future__ import annotations

import math
from typing import Any

from .views import e


def _hbar(x0: float, y: float, w: float, h: float, r: float = 4) -> str:
    """A horizontal bar square at the baseline (left) with a rounded data end (right)."""
    if w <= 0:
        return ""
    r = min(r, w, h / 2)
    return (f"M{x0:.1f},{y:.1f}h{w - r:.1f}a{r},{r} 0 0 1 {r},{r}v{h - 2 * r:.1f}a{r},{r} 0 0 1 -{r},{r}"
            f"h-{w - r:.1f}z")


def _vbar(x: float, y_base: float, w: float, h: float, *, round_top: bool = True, r: float = 4) -> str:
    """A column from the baseline up `h`, the top (data end) rounded when it is the top segment."""
    if h <= 0:
        return ""
    if not round_top:
        return f"M{x:.1f},{y_base:.1f}v-{h:.1f}h{w:.1f}v{h:.1f}z"
    r = min(r, w / 2, h)
    return (f"M{x:.1f},{y_base:.1f}v-{h - r:.1f}a{r},{r} 0 0 1 {r},-{r}h{w - 2 * r:.1f}a{r},{r} 0 0 1 {r},{r}"
            f"v{h - r:.1f}z")


def nice_max(v: float, ticks: int = 3) -> tuple[float, float]:
    """(axis top, step) with `ticks` round steps covering v."""
    if v <= 0:
        return 1.0, 1.0 / ticks if ticks else 1.0
    raw = v / ticks
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
    return step * ticks, step


def _fmt(v: float) -> str:
    return f"{v:.0f}" if abs(v - round(v)) < 1e-9 else f"{v:.1f}"


def table_view(headers: list[str], rows: list[list[Any]]) -> str:
    th = "".join(f"<th>{e(h)}</th>" for h in headers)
    trs = "".join("<tr>" + "".join(f'<td{" class=num" if j else ""}>{e(c)}</td>' for j, c in enumerate(r)) + "</tr>"
                  for r in rows)
    return (f'<details class="tableview"><summary>Table</summary><table><thead><tr>{th}</tr></thead>'
            f'<tbody>{trs}</tbody></table></details>')


def legend(items: list[tuple[str, str]]) -> str:
    return '<div class="legend">' + "".join(f'<span><i class="sw {c}"></i>{e(n)}</span>' for n, c in items) + "</div>"


# ---------------------------------------------------------------- grouped horizontal bars (this month vs last)

BAR_H, PAIR_GAP, ROW_H = 10, 2, 32
LABEL_W, PLOT_W, VALUE_W = 124, 196, 40


def bar_chart(title: str, rows: list[tuple[str, int, int]], this_label: str, last_label: str, *, note: str = "") -> str:
    """Per row this month (the darker step) above last month (the lighter step). `rows` = (name, this, last)."""
    top = max([1] + [max(a, b) for _, a, b in rows])
    x0 = LABEL_W
    width = LABEL_W + PLOT_W + VALUE_W
    height = ROW_H * len(rows) + 6
    parts = [f'<line class="axis" x1="{x0 - .5}" y1="0" x2="{x0 - .5}" y2="{height - 4}"/>']
    for i, (name, a, b) in enumerate(rows):
        y = i * ROW_H + 4
        wa, wb = PLOT_W * a / top, PLOT_W * b / top
        tip = f"{name}\n{this_label}: {a}\n{last_label}: {b}"
        parts.append(
            f'<g class="row" tabindex="0" role="img" aria-label="{e(tip)}" data-tip="{e(tip)}">'
            f'<rect class="hit" x="0" y="{y - 2}" width="{width}" height="{ROW_H - 2}" rx="6"/>'
            f'<text class="cat" x="{x0 - 8}" y="{y + BAR_H + 2}" text-anchor="end">{e(name)}</text>'
            + (f'<path class="bar this" d="{_hbar(x0, y, wa, BAR_H)}"/>' if a else "")
            + (f'<path class="bar last" d="{_hbar(x0, y + BAR_H + PAIR_GAP, wb, BAR_H)}"/>' if b else "")
            + f'<text class="val" x="{x0 + wa + 5:.1f}" y="{y + BAR_H - 1}">{a}</text></g>')
    svg = (f'<svg class="bars" viewBox="0 0 {width} {height}" width="100%" preserveAspectRatio="xMinYMin meet" '
           f'role="group" aria-label="{e(title)}">{"".join(parts)}</svg>')
    sub = f'<p class="muted small">{e(note)}</p>' if note else ""
    return (f'<figure class="viz card"><figcaption>{e(title)}</figcaption>{sub}'
            f'{legend([(this_label, "this"), (last_label, "last")])}{svg}'
            f'{table_view(["", this_label, last_label], [[n, a, b] for n, a, b in rows])}</figure>')


# ---------------------------------------------------------------- meter against a cap

def meter(pct: float | None, cap: float, *, scale: float = 100.0, what: str = "of the weekly limit used",
          cap_label: str | None = None) -> str:
    """A filled track 0..scale with the cap as a dashed reference line; the fill turns amber past the cap."""
    if pct is None:
        return '<p class="muted small">No reading yet.</p>'
    w = 200
    scale = max(scale, pct, cap) or 1
    fill = max(0.0, min(scale, pct)) / scale * w
    cx = cap / scale * w
    label = cap_label or f"{cap:.0f}% cap"
    tip = f"{pct:.1f}% {what}; stops at {cap:.0f}%"
    return (f'<svg class="meter" viewBox="0 0 {w} 26" role="img" aria-label="{e(tip)}" data-tip="{e(tip)}">'
            f'<rect class="track" x="0" y="4" width="{w}" height="8" rx="4"/>'
            + (f'<rect class="fill{" over" if pct >= cap else ""}" x="0" y="4" width="{max(fill, 8):.1f}" height="8" '
               f'rx="4"/>' if pct > 0 else "")
            + f'<line class="ref" x1="{cx:.1f}" y1="0" x2="{cx:.1f}" y2="16"/>'
            f'<text class="reflabel" x="{min(cx, w - 2):.1f}" y="25" text-anchor="end">{e(label)}</text></svg>')


# ---------------------------------------------------------------- columns over days (stacked when several series)

def columns(title: str, points: list[dict], series: list[tuple[str, str, str]], *, note: str = "",
            ref: tuple[float, str] | None = None, unit: str = "", label_every: int = 7) -> str:
    """`points` = [{"day": date, key: value, ...}] oldest first; `series` = [(key, name, css class)] stacked bottom
    to top in that order. `ref` = (value, label) draws a dashed reference line (a cap)."""
    W, H, L, B, T = 640, 190, 30, 22, 10
    n = max(1, len(points))
    slot = (W - L) / n
    bw = max(3.0, min(16.0, slot * 0.62))
    totals = [sum(float(p.get(k) or 0) for k, _, _ in series) for p in points]
    top, step = nice_max(max(totals + [ref[0] * 1.1 if ref else 0, 1]))
    ph = H - B - T

    def y(v: float) -> float:
        return T + ph - ph * v / top
    parts = []
    v = 0.0
    while v <= top + 1e-9:
        parts.append(f'<line class="grid" x1="{L}" x2="{W}" y1="{y(v):.1f}" y2="{y(v):.1f}"/>'
                     f'<text class="tick" x="{L - 6}" y="{y(v) + 4:.1f}" text-anchor="end">{_fmt(v)}{e(unit)}</text>')
        v += step
    parts.append(f'<line class="axis" x1="{L}" x2="{W}" y1="{y(0):.1f}" y2="{y(0):.1f}"/>')
    for i, p in enumerate(points):
        x = L + i * slot + (slot - bw) / 2
        base = y(0)
        vals = [(k, nm, cls, float(p.get(k) or 0)) for k, nm, cls in series]
        nonzero = [t for t in vals if t[3] > 0]
        segs = []
        for j, (k, nm, cls, val) in enumerate(nonzero):
            h = ph * val / top
            is_top = j == len(nonzero) - 1
            gap = 2 if j else 0                      # 2px surface gap between stacked segments
            segs.append(f'<path class="bar {cls}" d="{_vbar(x, base - gap, bw, max(0.0, h - gap), round_top=is_top)}"/>')
            base -= h
        day = p["day"]
        dl = day.strftime("%a %b %d").replace(" 0", " ")
        lines = [dl] + [f"{nm}: {_fmt(val)}{unit}" for _, nm, _, val in vals]
        if len(series) > 1:
            lines.append(f"Total: {_fmt(totals[i])}{unit}")
        tip = "\n".join(lines)
        parts.append(f'<g class="col" tabindex="0" role="img" aria-label="{e(tip)}" data-tip="{e(tip)}">'
                     f'<rect class="hit" x="{L + i * slot:.1f}" y="{T}" width="{slot:.1f}" height="{ph}" rx="3"/>'
                     f'{"".join(segs)}</g>')
        if (n - 1 - i) % label_every == 0:
            parts.append(f'<text class="tick" x="{x + bw / 2:.1f}" y="{H - 6}" text-anchor="middle">'
                         f'{e(day.strftime("%b %d").replace(" 0", " "))}</text>')
    if ref:
        parts.append(f'<line class="ref" x1="{L}" x2="{W}" y1="{y(ref[0]):.1f}" y2="{y(ref[0]):.1f}"/>'
                     f'<text class="reflabel" x="{L + 4}" y="{y(ref[0]) - 4:.1f}">{e(ref[1])}</text>')
    svg = (f'<svg class="cols" viewBox="0 0 {W} {H}" width="100%" role="group" aria-label="{e(title)}">'
           f'{"".join(parts)}</svg>')
    sub = f'<p class="muted small">{e(note)}</p>' if note else ""
    leg = legend([(nm, cls) for _, nm, cls in series]) if len(series) > 1 else ""
    rows = [[p["day"].strftime("%a %b %d")] + [_fmt(float(p.get(k) or 0)) for k, _, _ in series] for p in points]
    return (f'<figure class="viz card"><figcaption>{e(title)}</figcaption>{sub}{leg}{svg}'
            f'{table_view(["Day"] + [nm for _, nm, _ in series], rows)}</figure>')


# ---------------------------------------------------------------- funnel (one series, horizontal)

def funnel(title: str, stages: list[tuple[str, int, str]], *, note: str = "") -> str:
    top = max([1] + [n for _, n, _ in stages])
    W, LW, PW, row = 560, 190, 280, 34
    parts = []
    prev = None
    for i, (name, n, what) in enumerate(stages):
        yy = i * row + 4
        w = PW * n / top
        share = f"{100 * n / prev:.0f}% of the step before" if prev else ""
        tip = "\n".join(x for x in (name, f"{n}", share, what) if x)
        parts.append(f'<g class="row" tabindex="0" role="img" aria-label="{e(tip)}" data-tip="{e(tip)}">'
                     f'<rect class="hit" x="0" y="{yy - 3}" width="{W}" height="{row - 4}" rx="6"/>'
                     f'<text class="cat" x="{LW - 10}" y="{yy + 14}" text-anchor="end">{e(name)}</text>'
                     + (f'<path class="bar this" d="{_hbar(LW, yy + 2, w, 16)}"/>' if n else "")
                     + f'<text class="val" x="{LW + w + 6:.1f}" y="{yy + 14}">{n}'
                     + (f' <tspan class="tick">({100 * n / prev:.0f}%)</tspan>' if prev else "") + '</text></g>')
        prev = n or None
    H = row * len(stages) + 4
    parts.insert(0, f'<line class="axis" x1="{LW - .5}" y1="0" x2="{LW - .5}" y2="{H - 4}"/>')
    svg = (f'<svg class="bars" style="max-width:{W}px" viewBox="0 0 {W} {H}" width="100%" role="group" '
           f'aria-label="{e(title)}">{"".join(parts)}</svg>')
    sub = f'<p class="muted small">{e(note)}</p>' if note else ""
    return (f'<figure class="viz card"><figcaption>{e(title)}</figcaption>{sub}{svg}'
            f'{table_view(["Step", "Applications", "What it counts"], [[a, b, c] for a, b, c in stages])}</figure>')
