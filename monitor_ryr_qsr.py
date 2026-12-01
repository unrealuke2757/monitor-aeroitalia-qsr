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


def scrape_route(browser, origin, dest, date_out, sched_std="", sched_sta=""):
    route = f"{origin}-{dest}"
    url = (
        f"https://www.ryanair.com/it/it/trip/flights/select?"
        f"adults=1&teens=0&children=0&infants=0&dateOut={date_out}&dateIn="
        f"&isConnectedFlight=false&discount=0&promoCode=&isReturn=false"
        f"&originIata={origin}&destinationIata={dest}"
        f"&tpAdults=1&tpTeens=0&tpChildren=0&tpInfants=0"
        f"&tpStartDate={date_out}&tpEndDate=&tpDiscount=0&tpPromoCode="
        f"&tpOriginIata={origin}&tpDestinationIata={dest}"
    )

    context = browser.new_context(
        locale="it-IT",
        timezone_id="Europe/Rome",
        viewport={"width": 1440, "height": 900},
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
    )
    page = context.new_page()

    result = {
        "route": route,
        "fdate": date_out,
        "std": sched_std,
        "sta": sched_sta,
        "model": "",
        "capacity": None,
        "occupied": None,
        "available": None,
    }

    def on_response(resp):
        try:
            u = resp.url
            if "availability" in u and resp.status == 200:
                txt = resp.text()
                data = json.loads(txt)
                times_pair = extract_ryr_times(data, date_out)
                if times_pair:
                    result["std"], result["sta"] = times_pair

            if "seatmap?aircraftModel=" in u:
                m = re.search(r"aircraftModel=([A-Z0-9]+)", u)
                if m:
                    result["model"] = m.group(1)

            if "catalogapi" in u and "graphql" in u:
                txt = resp.text()
                if "unavailableSeats" in txt:
                    data = json.loads(txt)
                    seats_list = (data.get("data") or {}).get("seats") or []
                    if seats_list and isinstance(seats_list[0], dict):
                        s0 = seats_list[0]
                        if s0.get("equipmentModel"):
                            result["model"] = s0["equipmentModel"]
                        unavail = s0.get("unavailableSeats")
                        if isinstance(unavail, list):
                            result["occupied"] = len(unavail)
        except Exception:
            pass

    page.on("response", on_response)

    try:
        page.goto(url, wait_until="domcontentloaded", timeout=40000)
        page.wait_for_timeout(3000)

        click_if_visible(
            page,
            [
                'button[data-ref="cookie.accept-all"]',
                'button:has-text("Sì, accetto")',
            ],
            timeout=2500,
        )

        flight_card = page.locator(
            'flight-card-new, [data-e2e="flight-card--outbound"]'
        ).first
        try:
            flight_card.wait_for(state="visible", timeout=12000)
