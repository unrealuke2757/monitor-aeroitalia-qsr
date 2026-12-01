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


def pad12(items):
    row = list(items)
    while len(row) < 12:
        row.append("")
    return row[:12]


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
    """Scrive i totali Ryanair in coda a Dashboard_Totali."""
    all_rows = list(db.values())
    if not all_rows:
        return

    ws_dash = get_or_create_tab(spreadsheet, DASH_TAB_NAME, cols=12)
    existing = ws_dash.get_all_values()

    cut_idx = len(existing)
    for idx, row in enumerate(existing):
        cell0 = row[0].strip() if row else ""
        if cell0.startswith("4. RYANAIR"):
            cut_idx = idx
            break
        if cell0.startswith("RYANAIR WINTER"):
            cut_idx = idx
            break

    base_rows = [pad12(r) for r in existing[:cut_idx]]
    while base_rows and not any(c.strip() for c in base_rows[-1]):
        base_rows.pop()

    if base_rows:
        base_rows.append(pad12([]))
        base_rows.append(pad12([]))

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

    title_row = [f"4. RYANAIR WINTER QSR (Aggiornato: {ts_str})"]
    ryr_block.append(pad12(title_row))
    ryr_block.append(pad12(ryr_cols))
    header_indices.append(len(base_rows) + len(ryr_block))

    tot_row = ["TOTALE RYANAIR WINTER"] + aggregate_ryr(all_rows)
    ryr_block.append(pad12(tot_row))

    for o, d in RYR_ROUTES:
        rt = f"{o}-{d}"
        rt_rows = [r for r in all_rows if r[2] == rt]
        if rt_rows:
            rt_row = [rt] + aggregate_ryr(rt_rows)
            ryr_block.append(pad12(rt_row))

    ryr_block.append(pad12([]))
    ryr_block.append(pad12(["5. RYANAIR TOTALI PER MESE"]))
    ryr_block.append(pad12(ryr_cols))
    header_indices.append(len(base_rows) + len(ryr_block))

    months = sorted({r[1] for r in all_rows if r[1]})
    for m in months:
        m_rows = [r for r in all_rows if r[1] == m]
        m_row = [m] + aggregate_ryr(m_rows)
        ryr_block.append(pad12(m_row))

    final_matrix = base_rows + ryr_block
    start_ryr_row = len(base_rows) + 1
    end_ryr_row = len(final_matrix)

    if len(existing) > len(final_matrix):
        extra = len(existing) - len(final_matrix)
        for _ in range(extra):
            final_matrix.append(pad12([]))

    ws_dash.update(
        values=final_matrix,
        range_name=f"A1:L{len(final_matrix)}",
        value_input_option="USER_ENTERED",
    )

    header_style = {
        "backgroundColor": {"red": 0.05, "green": 0.21, "blue": 0.55},
        "textFormat": {
            "foregroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0},
            "bold": True,
        },
        "horizontalAlignment": "CENTER",
    }
    for h_row in header_indices:
        ws_dash.format(f"A{h_row}:F{h_row}", header_style)

    ws_dash.format(
        f"B{start_ryr_row}:F{end_ryr_row}",
        {"horizontalAlignment": "CENTER"},
    )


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

        flight_card = find_flight_card(page)
        if not flight_card:
            log(f"[SKIP] {route} {date_out}: nessun volo prenotabile/aperto.")
            return None

        if not result["std"] or not result["sta"]:
            dom_std, dom_sta = extract_dom_times(flight_card)
            if not result["std"] and dom_std:
                result["std"] = dom_std
            if not result["sta"] and dom_sta:
                result["sta"] = dom_sta

        flight_card.click()
        page.wait_for_timeout(1500)

        click_if_visible(
            page,
            [
                '[data-e2e="fare-card--standard"] button',
                'button:has-text("Basic")',
            ],
            timeout=5000,
        )
        page.wait_for_timeout(1500)

        click_if_visible(
            page,
            [
                'button[data-e2e="value"]',
                'button:has-text("Continua con Basic")',
            ],
            timeout=3000,
        )
        page.wait_for_timeout(1500)

        click_if_visible(
            page,
            [
                '.login-touchpoint__login-later',
                'button:has-text("Accedi più tardi")',
            ],
            timeout=5000,
        )
        page.wait_for_timeout(1500)

        title_dd = page.locator(
            'pax-passenger button.dropdown__toggle, button.dropdown__toggle'
        ).first
        title_dd.scroll_into_view_if_needed()
        title_dd.click(timeout=12000)
        page.wait_for_timeout(400)
        page.locator('ry-dropdown-item:has-text("Sig.")').first.click()
        page.locator('input[id*="name"]').nth(0).fill("Mario")
        page.locator('input[id*="surname"]').nth(0).fill("Rossi")
        page.wait_for_timeout(800)

        click_if_visible(
            page,
            [
                'button.continue-flow__button',
                'button:has-text("Continua")',
            ],
            timeout=7000,
        )
        page.wait_for_url(re.compile(r".*/seats.*"), timeout=25000)
        page.wait_for_timeout(4000)

        js_code = (
            "() => {"
            " const all = Array.from("
            "document.querySelectorAll('[id^=\"seat-\"]'));"
            " const btns = all.filter(el => el.tagName === 'BUTTON');"
            " const nonBtns = all.filter(el => el.tagName !== 'BUTTON');"
            " return {"
            "total: all.length,"
            " available: btns.length,"
            " occupied: nonBtns.length"
            "};"
            "}"
        )
        dom_stats = page.evaluate(js_code)

        cap = dom_stats["total"] or CAPACITY_BY_MODEL.get(result["model"], 189)
        occ = (
            result["occupied"]
            if result["occupied"] is not None
            else dom_stats["occupied"]
        )
        avail = cap - occ

        result["capacity"] = cap
        result["occupied"] = occ
        result["available"] = avail
        log(
            f"[OK] {route} {date_out} {result['std']}->{result['sta']} | "
            f"{occ}/{cap} (Liberi={avail})"
        )
        return result

    except Exception as e:
        log(f"[ERRORE] {route} {date_out}: {e}")
        return None
    finally:
        context.close()


def main():
    now_rome = datetime.now(ROME_TZ)
    today = now_rome.date()
    ts_str = now_rome.strftime("%Y-%m-%d %H:%M")
    end_date = WINTER_END

    log(f"[START] Monitoraggio Ryanair QSR (WINTER COMPLETA) - {ts_str}")

    creds_json = json.loads(os.environ["GOOGLE_CREDENTIALS_JSON"])
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = Credentials.from_service_account_info(creds_json, scopes=scopes)
    spreadsheet = gspread.authorize(creds).open(SHEET_NAME)
    ws = get_or_create_tab(spreadsheet, TAB_NAME, cols=11)
    db = load_existing_ryr(ws)

    tasks_by_date = {}
    for origin, dest in RYR_ROUTES:
        sched = get_operating_schedule(origin, dest, today, end_date)
        op_dates = sorted(sched.keys())
        log(
            f"[CALENDARIO] {origin}-{dest}: {len(op_dates)} date "
            f"-> prime 5: {op_dates[:5]}"
        )
        for dt_str in op_dates:
            info = sched[dt_str]
            tasks_by_date.setdefault(dt_str, []).append(
                (origin, dest, dt_str, info["std"], info["sta"])
            )

    tasks = []
    for dt_str in sorted(tasks_by_date.keys()):
        tasks.extend(tasks_by_date[dt_str])

    log(f"[INFO] Totale controlli pianificati: {len(tasks)}")

    updated = 0
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"],
        )
        try:
            for idx, (origin, dest, dt_str, s_std, s_sta) in enumerate(
                tasks, start=1
            ):
                res = scrape_route(browser, origin, dest, dt_str, s_std, s_sta)
                if not res:
                    continue
                cap = res["capacity"]
                occ = res["occupied"]
                avail = res["available"]
                lf = round((occ / cap) * 100, 1) if cap else 0.0

                key = (res["fdate"], res["route"])
                db[key] = [
                    res["fdate"],
                    res["fdate"][:7],
                    res["route"],
                    res["std"],
                    res["sta"],
                    res["model"] or "73Q",
                    cap,
                    occ,
                    avail,
                    lf,
                    ts_str,
                ]
                updated += 1

                if updated % 6 == 0:
                    write_ryr_tab(spreadsheet, ws, db)
                    update_dashboard_ryr(spreadsheet, db, ts_str)
                    log(
                        f"[SAVE] Salvataggio intermedio "
                        f"({updated} voli aggiornati, {idx}/{len(tasks)})"
                    )
        finally:
            browser.close()

    if updated > 0:
        write_ryr_tab(spreadsheet, ws, db)
        update_dashboard_ryr(spreadsheet, db, ts_str)
        log(
            f"[OK] Completato: salvati {updated} voli su '{TAB_NAME}' "
            f"e aggiornata '{DASH_TAB_NAME}' (totale in foglio: {len(db)})."
        )
    else:
        log("[INFO] Nessun volo Ryanair aperto/aggiornato in questo giro.")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log("[FATAL ERROR]")
        traceback.print_exc(file=sys.stdout)
        sys.stdout.flush()
        sys.exit(1)
