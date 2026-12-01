import json
import os
import re
import sys
import traceback
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import gspread
import requests
from google.oauth2.service_account import Credentials
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

ROME_TZ = ZoneInfo("Europe/Rome")
SHEET_NAME = "Monitoraggio_Aeroitalia_QSR"
TAB_NAME = "Ryanair_Voli"
DASH_TAB_NAME = "Dashboard_Totali"
WINTER_END = date(2027, 3, 27)

RYR_ROUTES = [
    ("QSR", "BGY"),
    ("BGY", "QSR"),
]

CAPACITY_BY_MODEL = {
    "73Q": 189,
    "73H": 189,
    "738": 189,
    "7M8": 197,
    "8200": 197,
    "320": 180,
}


def log(msg):
    print(msg, flush=True)


def safe_int(val, default=0):
    try:
        return int(float(str(val).strip()))
    except Exception:
        return default


def extract_ryr_times(node, target_date):
    """Estrae STD e STA dal JSON availability di Ryanair."""
    if isinstance(node, dict):
        t_list = node.get("time")
        if (
            isinstance(t_list, list)
            and len(t_list) >= 2
            and isinstance(t_list[0], str)
            and isinstance(t_list[1], str)
            and len(t_list[0]) >= 16
            and len(t_list[1]) >= 16
            and t_list[0].startswith(target_date)
        ):
            return t_list[0][11:16], t_list[1][11:16]

        dep = node.get("departureTime") or node.get("std")
        arr = node.get("arrivalTime") or node.get("sta")
        if isinstance(dep, str) and isinstance(arr, str) and dep and arr:
            d_clean = dep[11:16] if len(dep) >= 16 else dep[:5]
            a_clean = arr[11:16] if len(arr) >= 16 else arr[:5]
            if ":" in d_clean and ":" in a_clean:
                return d_clean, a_clean

        for v in node.values():
            res = extract_ryr_times(v, target_date)
            if res:
                return res
    elif isinstance(node, list):
        for item in node:
            res = extract_ryr_times(item, target_date)
            if res:
                return res
    return None


def get_operating_schedule(origin, dest, start_date, end_date):
    """Recupera le date operative dal timetable Ryanair."""
    schedule = {}
    cur = date(start_date.year, start_date.month, 1)
    headers = {
        "user-agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "accept": "application/json",
    }

    while cur <= end_date:
        url = (
            f"https://www.ryanair.com/api/timtbl/3/schedules/"
            f"{origin}/{dest}/years/{cur.year}/months/{cur.month}"
        )
        try:
            r = requests.get(url, headers=headers, timeout=15)
            if r.status_code == 200:
                data = r.json()
                for d_item in data.get("days") or []:
                    day_num = d_item.get("day")
                    flights = d_item.get("flights") or []
                    if day_num and flights:
                        d_obj = date(cur.year, cur.month, int(day_num))
                        if start_date <= d_obj <= end_date:
                            f0 = flights[0]
                            dt_str = d_obj.strftime("%Y-%m-%d")
                            dep = str(f0.get("departureTime") or "")[:5]
                            arr = str(f0.get("arrivalTime") or "")[:5]
                            schedule[dt_str] = {"std": dep, "sta": arr}
        except Exception as e:
            log(
                f"[WARN] Timetable {origin}-{dest} "
                f"{cur.year}-{cur.month:02d}: {e}"
            )

        if cur.month == 12:
            cur = date(cur.year + 1, 1, 1)
        else:
            cur = date(cur.year, cur.month + 1, 1)

    if schedule:
        return schedule

    log(f"[WARN] Timetable vuoto per {origin}-{dest}, uso fallback.")
    total_days = (end_date - start_date).days + 1
    for i in range(total_days):
        dt_str = (start_date + timedelta(days=i)).strftime("%Y-%m-%d")
        schedule[dt_str] = {"std": "", "sta": ""}
    return schedule


def click_if_visible(page, selectors, timeout=3000):
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            loc.wait_for(state="visible", timeout=timeout)
            loc.scroll_into_view_if_needed()
            loc.click()
            return True
        except Exception:
            continue
    return False


def find_flight_card(page):
    card = page.locator(
        'flight-card-new, [data-e2e="flight-card--outbound"]'
    ).first
    try:
        card.wait_for(state="visible", timeout=12000)
        return card
    except PWTimeout:
        return None


def extract_dom_times(flight_card):
    try:
        card_text = flight_card.inner_text()
        times = re.findall(r"([0-2]\d:[0-5]\d)", card_text)
        std = times[0] if len(times) >= 1 else ""
        sta = times[1] if len(times) >= 2 else ""
        return std, sta
    except Exception:
        return "", ""


def get_or_create_tab(spreadsheet, title, cols=11):
    try:
        return spreadsheet.worksheet(title)
    except gspread.WorksheetNotFound:
        return spreadsheet.add_worksheet(title=title, rows=1000, cols=cols)


def load_existing_ryr(ws):
    rows = ws.get_all_values()
    db = {}
    if len(rows) <= 1:
        return db
    for r in rows[1:]:
        if len(r) < 10 or not r[0]:
            continue
        if len(r) == 10:
            r = r[:4] + [""] + r[4:]
        key = (r[0], r[2])
        db[key] = r[:11]
    return db


def write_ryr_tab(spreadsheet, ws, db):
    headers = [
        "Data_Volo",
        "Mese",
        "Rotta",
        "STD",
        "STA",
        "Aereo",
        "Capacity",
        "Occupati",
        "Liberi",
        "LF_Seatmap_%",
        "Ultimo_Aggiornamento",
    ]
    sorted_rows = sorted(db.values(), key=lambda x: (x[0], x[2]))
    matrix = [headers] + sorted_rows

    ws.clear()
    if ws.col_count < 11:
        ws.add_cols(11 - ws.col_count)
    if len(matrix) > ws.row_count:
        ws.add_rows(len(matrix) - ws.row_count + 100)

    ws.update(
        values=matrix,
        range_name=f"A1:K{len(matrix)}",
        value_input_option="USER_ENTERED",
    )
    ws.format(
        "A1:K1",
        {
            "backgroundColor": {"red": 0.05, "green": 0.21, "blue": 0.55},
            "textFormat": {
                "foregroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0},
                "bold": True,
            },
            "horizontalAlignment": "CENTER",
        },
    )
    ws.format(f"A2:K{len(matrix)}", {"horizontalAlignment": "CENTER"})
    ws.freeze(rows=1)
    ws.set_basic_filter(f"A1:K{len(matrix)}")

    spreadsheet.batch_update({
        "requests": [{
            "autoResizeDimensions": {
                "dimensions": {
                    "sheetId": ws.id,
                    "dimension": "COLUMNS",
                    "startIndex": 0,
                    "endIndex": 11,
                }
            }
        }]
    })


def aggregate_ryr(rows_list):
    n_voli = len(rows_list)
    cap = sum(safe_int(r[6]) for r in rows_list)
    occ = sum(safe_int(r[7]) for r in rows_list)
    lib = sum(safe_int(r[8]) for r in rows_list)
    lf = round((occ / cap) * 100, 1) if cap else 0.0
    return [n_voli, cap, occ, lib, lf]


def update_dashboard_ryr(spreadsheet, db, ts_str):
    """Scrive i totali Ryanair in coda a Dashboard_Totali senza toccare XZ."""
    all_rows = list(db.values())
    if not all_rows:
        return

    ws_dash = get_or_create_tab(spreadsheet, DASH_TAB_NAME, cols=12)
    existing = ws_dash.get_all_values()

    cut_idx = len(existing)
    for idx, row in enumerate(existing):
        cell0 = row[0].strip() if row else ""
        if cell0.startswith("4. RYANAIR") or cell0.startswith("RYANAIR WINTER"):
            cut_idx = idx
            break

    base_rows = [(r + [""] * 12)[:12] for r in existing[:cut_idx]]
    while base_rows and not any(c.strip() for c in base_rows[-1]):
        base_rows.pop()

    if base_rows:
        base_rows.append([""] * 12)
        base_rows.append([""] * 12)

    ryr_cols = [
        "Categoria",
        "Voli",
        "Capacity",
        "Occupati",
        "Liberi",
        "LF_Seatmap_%",
    ]
    ryr_block = []
    header_indices = []

    ryr_block.append(
        ([f"4. RYANAIR WINTER QSR (Aggiornato: {ts_str})"] + [""] * 11)[:12]
    )
    ryr_block.append((ryr_cols + [""] * 6)[:12])
    header_indices.append(len(base_rows) + len(ryr_block))

    ryr_block.append(
        (["TOTALE RYANAIR WINTER"] + aggregate_ryr(all_rows) + [""] * 6)[:12]
    )
    for o, d in RYR_ROUTES:
        rt = f"{o}-{d}"
        rt_rows = [r for r in all_rows if r[2] == rt]
        if rt_rows:
            ryr_block.append(
                ([rt] + aggregate_ryr(rt_rows) + [""] * 6)[:12]
            )

    ryr_block.append([""] * 12)
    ryr_block.append((["5. RYANAIR TOTALI PER MESE"] + [""] * 11)[:12])
    ryr_block.append((ryr_cols + [""] * 6
