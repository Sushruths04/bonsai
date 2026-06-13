"""Gradio theme + small HTML builders shared by app.py."""
from __future__ import annotations

import calendar as _cal
from datetime import date
from pathlib import Path

import gradio as gr

import config

THEME = gr.themes.Soft(
    primary_hue=gr.themes.colors.green,
    neutral_hue=gr.themes.colors.stone,
    font=[gr.themes.GoogleFont("Inter"), "system-ui", "sans-serif"],
).set(
    body_background_fill="#faf9f6",
    block_background_fill="#ffffff",
    block_border_width="1px",
    block_radius="16px",
)


def css() -> str:
    return (Path(__file__).parent / "styles.css").read_text()


def header_html() -> str:
    return (
        '<div id="bonsai-header">'
        '<span class="mark">Bonsai</span>'
        '<span class="tag">Scan it, split it, see where it goes.</span>'
        "</div>"
    )


# --- KPIs -------------------------------------------------------------------
def kpi_grid(spent, budget, per_day, days_left, over) -> str:
    def tile(label, value, sub, warn=False):
        cls = "value warn" if warn else "value"
        return (f'<div class="kpi"><div class="label">{label}</div>'
                f'<div class="{cls}">{value}</div><div class="sub">{sub}</div></div>')
    return (
        '<div class="kpi-grid">'
        + tile("Your spend this month", config.money(spent),
               "across all your receipts", warn=over)
        + tile("Budget left", config.money(max(0, budget - spent)),
               ("Over budget" if over else f"{days_left} days to go"), warn=over)
        + tile("Daily allowance", config.money(per_day), "for the rest of the month")
        + "</div>"
    )


def budget_bar_html(spent: float, budget: float) -> str:
    pct = min(100, round(100 * spent / budget)) if budget else 0
    over = spent > budget
    cls = "budget-fill over" if over else "budget-fill"
    caption = (f"{config.money(spent)} of {config.money(budget)}"
               + (" — over budget" if over else ""))
    return (f'<div class="budget-track"><div class="{cls}" style="width:{pct}%"></div></div>'
            f'<div class="sub" style="margin-top:6px;color:#6b736e">{caption}</div>')


def insight_html(headline: str, note: str) -> str:
    return (f'<div class="insight">{headline}'
            f'<div class="muted" style="margin-top:6px">{note}</div></div>')


# --- Balances ("settle up") -------------------------------------------------
def balances_html(rows: list[dict], currency: str = "EUR") -> str:
    if not rows:
        return ('<div class="bonsai-card"><div class="card-title">Settle up</div>'
                '<div class="empty">No shared bills yet. Add people on a receipt '
                'and split items to track who owes whom.</div></div>')
    lines = []
    for r in rows:
        net = r["net"]
        if net >= 0:
            who, cls, amt = f'<b>{r["name"]}</b> owes you', "owed-pos", net
        else:
            who, cls, amt = f'You owe <b>{r["name"]}</b>', "owed-neg", -net
        lines.append(
            f'<div class="balance-row"><span class="avatar">{r["name"][:1].upper()}</span>'
            f'<span class="who">{who}</span>'
            f'<span class="amt {cls}">{config.money(amt, currency)}</span></div>')
    return ('<div class="bonsai-card"><div class="card-title">Settle up</div>'
            + "".join(lines) + "</div>")


# --- Calendar heatmap -------------------------------------------------------
def calendar_html(month: str, daily: dict[int, float]) -> str:
    year, mon = int(month[:4]), int(month[5:7])
    peak = max(daily.values()) if daily else 0
    today = date.today()
    head = "".join(f'<div class="cal-dow">{d}</div>' for d in
                   ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"])
    cells = []
    first_wd, ndays = _cal.monthrange(year, mon)  # first_wd: Mon=0
    cells += ['<div class="cal-cell empty"></div>'] * first_wd
    for day in range(1, ndays + 1):
        amt = daily.get(day, 0)
        alpha = 0.0 if peak == 0 else 0.12 + 0.88 * (amt / peak) if amt else 0.0
        bg = f"background:rgba(47,111,78,{alpha:.2f});" if amt else ""
        is_today = (year, mon, day) == (today.year, today.month, today.day)
        ring = "box-shadow:inset 0 0 0 2px #2f6f4e;" if is_today else ""
        amt_html = (f'<span class="cal-amt">{config.money(amt)}</span>' if amt
                    else '<span class="cal-amt muted">·</span>')
        cells.append(
            f'<div class="cal-cell" style="{bg}{ring}">'
            f'<span class="cal-num">{day}</span>{amt_html}</div>')
    title = f"{_cal.month_name[mon]} {year}"
    return (f'<div class="bonsai-card"><div class="card-title">{title}</div>'
            f'<div class="cal-grid">{head}{"".join(cells)}</div>'
            '<div class="sub" style="margin-top:8px">Shaded by how much you spent that day. '
            'Pick a day below for the breakdown.</div></div>')


# --- Day detail -------------------------------------------------------------
def day_detail_html(day: str, receipts: list[dict]) -> str:
    if not receipts:
        return ('<div class="bonsai-card"><div class="empty">'
                'Nothing recorded on this day.</div></div>')
    pretty = date.fromisoformat(day).strftime("%A, %-d %B %Y") if day else ""
    day_my = sum(r["my_total"] for r in receipts)
    blocks = []
    for r in receipts:
        rows = []
        for it in r["items"]:
            color = config.CATEGORY_COLOR.get(it["category"], "#9aa0a6")
            fully_mine = abs(it["mine"] - it["line_total"]) < 0.01 and len(it["sharers"]) == 1
            split_tag = ("" if fully_mine
                         else f'<span class="share-tag">{", ".join(it["sharers"])}</span>')
            mine_note = ("" if fully_mine
                         else f' <span class="muted">· you {config.money(it["mine"])}</span>')
            rows.append(
                f'<div class="item-row"><span class="dot" style="background:{color}"></span>'
                f'<span class="item-name">{it["name"]}</span>{split_tag}'
                f'<span class="item-amt">{config.money(it["line_total"])}{mine_note}</span></div>')
        blocks.append(
            f'<div class="receipt-block"><div class="receipt-head">'
            f'<span class="store">{r["store"]}</span>'
            f'<span class="muted">paid by {r["paid_by"]} · {config.money(r["total"])}</span>'
            f'</div>{"".join(rows)}</div>')
    return (f'<div class="bonsai-card"><div class="card-title">{pretty}</div>'
            f'<div class="day-summary">Your share that day: '
            f'<b>{config.money(day_my)}</b></div>{"".join(blocks)}</div>')
