"""Bonsai — scan a receipt, split it per item, see where your money goes.

Flow: upload a receipt -> MiniCPM-V (on Modal) extracts items -> we categorise
them -> you add the people on the bill and split each item -> save -> the
dashboard and history update. "Your share" of every item drives the budget;
balances track who owes whom.
"""
from __future__ import annotations

import calendar
import csv
import json
import os
import tempfile
from datetime import date

import gradio as gr
import pandas as pd

import categorize
import charts
import config
import db
import insights
from extract import extract_receipt
from ui import theme

db.init_db()

BASE_COLS = ["Item", "Qty", "Line total", "Category"]
BASE_TYPES = ["str", "number", "number", "str"]
CAT_HINT = " / ".join(config.CATEGORY_KEYS)


# --- people helpers ---------------------------------------------------------
def _me_name() -> str:
    return next(p["name"] for p in db.list_people() if p["is_me"])


def _all_names() -> list[str]:
    return [p["name"] for p in db.list_people()]


def _name_to_id() -> dict[str, int]:
    return {p["name"]: p["id"] for p in db.list_people()}


def _grid_update(df: pd.DataFrame, person_cols: list[str]):
    cols = BASE_COLS + person_cols
    if df is None:
        df = pd.DataFrame(columns=cols)
    df = df.copy()
    for c in cols:
        if c not in df.columns:
            df[c] = 1.0 if c in person_cols else ("" if c in ("Item", "Category") else 0)
    df = df[cols]
    return gr.update(value=df, headers=cols, datatype=BASE_TYPES + ["number"] * len(person_cols))


def _apply_people(df, selected):
    me = _me_name()
    selected = [me] + [s for s in (selected or []) if s != me]
    return _grid_update(df, selected), gr.update(choices=selected, value=me)


# --- step 1: read receipt ---------------------------------------------------
def on_upload(image_path):
    if not image_path:
        raise gr.Error("Upload a receipt photo first.")
    try:
        receipt = extract_receipt(image_path)
    except Exception as exc:
        raise gr.Error(f"Couldn't read that receipt: {exc}")

    cats = categorize.categorize([it.name for it in receipt.items])
    me = _me_name()
    rows = [[it.name, it.qty, it.line_total, cats.get(it.name, "other"), 1.0]
            for it in receipt.items]
    df = pd.DataFrame(rows, columns=BASE_COLS + [me])
    meta = {
        "store": receipt.store or "",
        "date": (receipt.date or date.today()).isoformat(),
        "currency": receipt.currency or config.DEFAULT_CURRENCY,
        "total": receipt.total or receipt.line_sum(),
    }
    warn = "" if receipt.totals_match() else (
        f"⚠ Line items add up to {config.money(receipt.line_sum())} but the printed "
        f"total is {config.money(receipt.total)}. Check the rows before saving.")
    return (
        _grid_update(df, [me]), json.dumps(meta),
        gr.update(value=meta["store"]), gr.update(value=meta["date"]),
        gr.update(choices=_all_names(), value=[me]),   # people checkbox
        gr.update(choices=[me], value=me),             # paid-by
        gr.update(value=warn, visible=bool(warn)),
        gr.update(value="", visible=False),            # reset save banner
        gr.update(selected="review"),
    )


def on_add_person(name, selected, df):
    name = (name or "").strip()
    if not name:
        raise gr.Error("Type a name first.")
    db.add_person(name)
    sel = list(dict.fromkeys((selected or [_me_name()]) + [name]))
    grid_u, paid_u = _apply_people(df, sel)
    return gr.update(choices=_all_names(), value=sel), gr.update(value=""), grid_u, paid_u


def on_people_change(selected, df):
    return _apply_people(df, selected)


# --- step 2: save -----------------------------------------------------------
def on_save(df, meta_json, store, date_str, paid_by_name, selected):
    if df is None or len(df) == 0:
        raise gr.Error("Nothing to save.")
    meta = json.loads(meta_json or "{}")
    name2id = _name_to_id()
    me = _me_name()
    person_cols = [c for c in df.columns if c in name2id and c not in BASE_COLS]

    items = []
    for _, r in df.iterrows():
        name = str(r["Item"]).strip()
        if not name:
            continue
        try:
            line_total = float(r["Line total"] or 0)
        except (ValueError, TypeError):
            line_total = 0.0
        shares = {}
        for pc in person_cols:
            try:
                w = float(r.get(pc, 0) or 0)
            except (ValueError, TypeError):
                w = 0.0
            if w > 0:
                shares[name2id[pc]] = w
        if not shares:
            shares = {name2id[me]: 1.0}
        items.append({
            "name": name, "qty": float(r["Qty"] or 1), "line_total": line_total,
            "category": config.normalise_category(str(r["Category"])), "shares": shares,
        })
    if not items:
        raise gr.Error("Nothing to save.")

    total = round(sum(i["line_total"] for i in items), 2)
    payer = name2id.get(paid_by_name, name2id[me])
    db.save_receipt(store=store or meta.get("store"),
                    purchase_date=date_str or meta.get("date"),
                    currency=meta.get("currency", config.DEFAULT_CURRENCY),
                    total=total, items=items, paid_by=payer)

    my = round(sum(i["line_total"] * i["shares"].get(name2id[me], 0) / sum(i["shares"].values())
                   for i in items), 2)
    gr.Info(f"Saved · {config.money(total)} total · your share {config.money(my)}")
    banner = (f'<div class="save-ok"><span class="tick">✓</span><span>Saved '
              f'{config.money(total)} from {paid_by_name or "you"} — your share '
              f'{config.money(my)}. Added to your month.</span></div>')
    return (gr.update(value=banner, visible=True), *dashboard_state(),
            gr.update(selected="dashboard"), *history_state())


def on_export_csv():
    rows = db.month_items()
    path = os.path.join(tempfile.gettempdir(), "bonsai_month.csv")
    cols = ["date", "store", "item", "category", "line_total", "my_share", "paid_by"]
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in cols})
    return path


# --- dashboard --------------------------------------------------------------
def dashboard_state():
    spent = db.month_total()
    budget = db.get_monthly_budget()
    today = date.today()
    days_left = max(1, calendar.monthrange(today.year, today.month)[1] - today.day)
    per_day = max(0, budget - spent) / days_left
    over = spent > budget
    return (
        gr.update(value=theme.kpi_grid(spent, budget, per_day, days_left, over)),
        gr.update(value=theme.budget_bar_html(spent, budget)),
        gr.update(value=theme.insight_html(insights.headline(), insights.category_note())),
        gr.update(value=theme.balances_html(db.balances(), config.DEFAULT_CURRENCY)),
        charts.donut(db.category_totals_month()),
        charts.trend(db.category_by_month(3)),
    )


def on_set_budget(value):
    db.set_setting("monthly_budget", str(float(value or 0)))
    return dashboard_state()


# --- history / calendar -----------------------------------------------------
def _history_for(month: str):
    daily = db.daily_my_totals(int(month[:4]), int(month[5:7]))
    days = db.days_with_spend(month)
    day = days[-1] if days else None
    detail = db.day_detail(day) if day else []
    return (gr.update(value=theme.calendar_html(month, daily)),
            gr.update(choices=days, value=day),
            gr.update(value=theme.day_detail_html(day, detail)))


def history_state(month: str | None = None):
    months = db.months_with_data() or [date.today().strftime("%Y-%m")]
    month = month if month in months else months[0]
    cal_u, day_u, detail_u = _history_for(month)
    return (gr.update(choices=months, value=month), cal_u, day_u, detail_u)


def on_month_change(month):
    return _history_for(month) if month else (gr.update(), gr.update(), gr.update())


def on_day_change(day):
    detail = db.day_detail(day) if day else []
    return gr.update(value=theme.day_detail_html(day, detail))


# --- layout -----------------------------------------------------------------
def build() -> gr.Blocks:
    with gr.Blocks(theme=theme.THEME, css=theme.css(), title="Bonsai") as demo:
        meta_state = gr.State("{}")
        gr.HTML(theme.header_html())

        with gr.Tabs() as tabs:
            with gr.Tab("Add receipt", id="add"):
                with gr.Row():
                    with gr.Column(scale=1):
                        image = gr.Image(type="filepath", label="Receipt photo",
                                         sources=["upload", "webcam"], height=360)
                        read_btn = gr.Button("Read receipt", variant="primary",
                                             elem_classes="primary")
                    with gr.Column(scale=1):
                        gr.Markdown("### How it works")
                        gr.Markdown(
                            "1. Snap or upload a receipt.\n"
                            "2. Bonsai reads the items and tags each one.\n"
                            "3. Add who's on the bill and split each item — "
                            "tomato for you, orange for them, fish 50/50.\n"
                            "4. Save. Your budget counts only your share; Bonsai "
                            "tracks who owes whom.")

            with gr.Tab("Split & review", id="review"):
                warn_box = gr.Markdown(visible=False)
                with gr.Row():
                    store_in = gr.Textbox(label="Store", scale=2)
                    date_in = gr.Textbox(label="Date (YYYY-MM-DD)", scale=1)
                with gr.Row():
                    people_cb = gr.CheckboxGroup(label="People on this bill",
                                                 choices=[_me_name()], value=[_me_name()], scale=3)
                    paid_by = gr.Dropdown(label="Paid by", choices=[_me_name()],
                                          value=_me_name(), scale=1)
                with gr.Row():
                    new_person = gr.Textbox(label="Add someone", placeholder="e.g. Alex", scale=3)
                    add_btn = gr.Button("Add person", scale=1)
                gr.Markdown(
                    "Each person's column is their **share weight** for that item: "
                    "`1` = splits it, `0` = not theirs. Equal split is all `1`s.")
                grid = gr.Dataframe(
                    headers=BASE_COLS + [_me_name()],
                    datatype=BASE_TYPES + ["number"],
                    label=f"Items — category: {CAT_HINT}", interactive=True, wrap=True)
                save_btn = gr.Button("Save & split", variant="primary", elem_classes="primary")
                save_status = gr.HTML(visible=False)

            with gr.Tab("Dashboard", id="dashboard"):
                kpi_row = gr.HTML()
                with gr.Row():
                    with gr.Column(scale=2):
                        budget_bar = gr.HTML()
                        with gr.Row():
                            budget_in = gr.Number(label="Monthly budget",
                                                  value=db.get_monthly_budget(), scale=2)
                            budget_btn = gr.Button("Update", scale=1)
                        insight_box = gr.HTML()
                        balance_box = gr.HTML()
                    with gr.Column(scale=1):
                        donut_plot = gr.Plot(label="This month by category")
                trend_plot = gr.Plot(label="Last 3 months — your share")
                export_btn = gr.DownloadButton("Download this month (CSV)")

            with gr.Tab("History", id="history") as history_tab:
                month_dd = gr.Dropdown(label="Month", choices=db.months_with_data() or None)
                calendar_box = gr.HTML()
                day_dd = gr.Dropdown(label="Jump to a day")
                day_detail_box = gr.HTML()

        dash_outputs = [kpi_row, budget_bar, insight_box, balance_box, donut_plot, trend_plot]
        hist_outputs = [month_dd, calendar_box, day_dd, day_detail_box]

        read_btn.click(
            on_upload, inputs=image,
            outputs=[grid, meta_state, store_in, date_in, people_cb, paid_by,
                     warn_box, save_status, tabs])
        add_btn.click(on_add_person, inputs=[new_person, people_cb, grid],
                      outputs=[people_cb, new_person, grid, paid_by])
        people_cb.change(on_people_change, inputs=[people_cb, grid],
                         outputs=[grid, paid_by])
        save_btn.click(
            lambda: gr.update(value="Saving…", interactive=False),
            outputs=save_btn,
        ).then(
            on_save, inputs=[grid, meta_state, store_in, date_in, paid_by, people_cb],
            outputs=[save_status, *dash_outputs, tabs, *hist_outputs],
        ).then(
            lambda: gr.update(value="Save & split", interactive=True),
            outputs=save_btn,
        )
        budget_btn.click(on_set_budget, inputs=budget_in, outputs=dash_outputs)
        export_btn.click(on_export_csv, outputs=export_btn)
        month_dd.change(on_month_change, inputs=month_dd,
                        outputs=[calendar_box, day_dd, day_detail_box])
        day_dd.change(on_day_change, inputs=day_dd, outputs=day_detail_box)
        history_tab.select(history_state, outputs=hist_outputs)
        demo.load(lambda: (*dashboard_state(), *history_state()),
                  outputs=[*dash_outputs, *hist_outputs])
    return demo


if __name__ == "__main__":
    build().launch(show_api=False)
