import json
import os
import re
import sys
import traceback
from datetime import datetime
from zoneinfo import ZoneInfo

import gspread
from google.oauth2.service_account import Credentials
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

ROME_TZ = ZoneInfo("Europe/Rome")
SHEET_NAME = "Monitoraggio_Aeroitalia_QSR"
TAB_NAME = "Ryanair_Voli"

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


def click_if_visible(page, selectors, step_label, timeout=3000):
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            loc.wait_for(state="visible", timeout=timeout)
            loc.scroll_into_view_if_needed()
            loc.click()
            log(f"[{step_label}] Cliccato: {sel}")
            return True
        except Exception:
            continue
    return False


def get_or_create_tab(spreadsheet, title, cols=10):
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
        key = (r[0], r[2])  # (Data_Volo, Rotta)
        db[key] = r[:10]
    return db


def write_ryr_tab(spreadsheet, ws, db):
    headers = [
        "Data_Volo",
        "Mese",
        "Rotta",
        "STD",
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
    if len(matrix) > ws.row_count:
        ws.add_rows(len(matrix) - ws.row_count + 100)

    ws.update(values=matrix, range_name=f"A1:J{len(matrix)}", value_input_option="USER_ENTERED")
    ws.format("A1:J1", {
        "backgroundColor": {"red": 0.05, "green": 0.21, "blue": 0.55},
        "textFormat": {"foregroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0}, "bold": True},
        "horizontalAlignment": "CENTER",
    })
    ws.format(f"A2:J{len(matrix)}", {"horizontalAlignment": "CENTER"})
    ws.freeze(rows=1)
    ws.set_basic_filter(f"A1:J{len(matrix)}")

    spreadsheet.batch_update({
        "requests": [{
            "autoResizeDimensions": {
                "dimensions": {"sheetId": ws.id, "dimension": "COLUMNS", "startIndex": 0, "endIndex": 10}
            }
        }]
    })


def scrape_route(browser, origin, dest, date_out):
    route = f"{origin}-{dest}"
    url = (
        f"https://www.ryanair.com/it/it/trip/flights/select?"
        f"adults=1&teens=0&children=0&infants=0&dateOut={date_out}&dateIn="
        f"&isConnectedFlight=false&discount=0&promoCode=&isReturn=false"
        f"&originIata={origin}&destinationIata={dest}"
        f"&tpAdults=1&tpTeens=0&tpChildren=0&tpInfants=0&tpStartDate={date_out}"
        f"&tpEndDate=&tpDiscount=0&tpPromoCode=&tpOriginIata={origin}&tpDestinationIata={dest}"
    )

    log(f"[START] {route} per {date_out}")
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
        "std": "",
        "model": "",
        "capacity": None,
        "occupied": None,
        "available": None,
    }

    def on_response(resp):
        try:
            u = resp.url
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
                            log(f"[{route}] JSON unavailableSeats={result['occupied']} | model={result['model']}")
        except Exception:
            pass

    page.on("response", on_response)

    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(4000)

        # 1. Cookie
        click_if_visible(
            page,
            ['button[data-ref="cookie.accept-all"]', 'button:has-text("Sì, accetto")'],
            f"{route} COOKIE",
            timeout=3500,
        )
        page.wait_for_timeout(1000)

        # 2. Volo (se non c'è volo oggi o è già chiuso, esce pulito)
        flight_card = page.locator('flight-card-new, [data-e2e="flight-card--outbound"]').first
        try:
            flight_card.wait_for(state="visible", timeout=15000)
        except PWTimeout:
            log(f"[SKIP] {route}: nessun volo prenotabile/aperto trovato per {date_out}.")
            return None

        # Estrae orario STD dalla card del volo
        try:
            card_text = flight_card.inner_text()
            times = re.findall(r"\b([0-2]\d:[0-5]\d)\b", card_text)
            if times:
                result["std"] = times[0]
        except Exception:
            pass

        flight_card.click()
        page.wait_for_timeout(2000)

        # 3. Tariffa Basic
        click_if_visible(
            page,
            ['[data-e2e="fare-card--standard"] button', 'button:has-text("Basic")'],
            f"{route} FARE",
            timeout=6000,
        )
        page.wait_for_timeout(2000)
        click_if_visible(
            page,
            ['button[data-e2e="value"]', 'button:has-text("Continua con Basic")'],
            f"{route} FARE-CONFIRM",
            timeout=3500,
        )
        page.wait_for_timeout(2000)

        # 4. Accedi più tardi
        click_if_visible(
            page,
            ['.login-touchpoint__login-later', 'button:has-text("Accedi più tardi")'],
            f"{route} GUEST",
            timeout=6000,
        )
        page.wait_for_timeout(2000)

        # 5. Passeggero fittizio
        title_dd = page.locator('pax-passenger button.dropdown__toggle, button.dropdown__toggle').first
        title_dd.scroll_into_view_if_needed()
        title_dd.click(timeout=15000)
        page.wait_for_timeout(500)
        page.locator('ry-dropdown-item:has-text("Sig.")').first.click()
        page.locator('input[id*="name"]').nth(0).fill("Mario")
        page.locator('input[id*="surname"]').nth(0).fill("Rossi")
        page.wait_for_timeout(1000)

        # 6. Continua su /seats
        click_if_visible(
            page,
            ['button.continue-flow__button', 'button:has-text("Continua")'],
            f"{route} CONTINUE",
            timeout=8000,
        )
        page.wait_for_url(re.compile(r".*/seats.*"), timeout=25000)
        page.wait_for_timeout(5000)

        # 7. Controprova DOM
        dom_stats = page.evaluate("""() => {
            const all = Array.from(document.querySelectorAll('[id^="seat-"]'));
            const buttons = all.filter(el => el.tagName === 'BUTTON');
            const nonButtons = all.filter(el => el.tagName !== 'BUTTON');
            return {
                total: all.length,
                available: buttons.length,
                occupied: nonButtons.length
            };
        }""")

        cap = dom_stats["total"] or CAPACITY_BY_MODEL.get(result["model"], 189)
        occ = result["occupied"] if result["occupied"] is not None else dom_stats["occupied"]
        avail = cap - occ

        result["capacity"] = cap
        result["occupied"] = occ
        result["available"] = avail
        log(f"[OK] {route} {date_out} STD={result['std']} | {occ}/{cap} (Liberi={avail})")
        return result

    except Exception as e:
        log(f"[ERRORE] {route}: {e}")
        traceback.print_exc(file=sys.stdout)
        return None
    finally:
        context.close()


def main():
    now_rome = datetime.now(ROME_TZ)
    today_str = now_rome.strftime("%Y-%m-%d")
    ts_str = now_rome.strftime("%Y-%m-%d %H:%M")

    log(f"[START] Monitoraggio Ryanair QSR ({ts_str})")

    creds_json = json.loads(os.environ["GOOGLE_CREDENTIALS_JSON"])
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    spreadsheet = gspread.authorize(
        Credentials.from_service_account_info(creds_json, scopes=scopes)
    ).open(SHEET_NAME)
    ws = get_or_create_tab(spreadsheet, TAB_NAME, cols=10)
    db = load_existing_ryr(ws)

    updated = 0
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"],
        )
        try:
            for origin, dest in RYR_ROUTES:
                res = scrape_route(browser, origin, dest, today_str)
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
                    res["model"] or "73Q",
                    cap,
                    occ,
                    avail,
                    lf,
                    ts_str,
                ]
                updated += 1
        finally:
            browser.close()

    if updated > 0:
        write_ryr_tab(spreadsheet, ws, db)
        log(f"[OK] Salvati {updated} voli su '{TAB_NAME}' (totale storico: {len(db)} righe).")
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
