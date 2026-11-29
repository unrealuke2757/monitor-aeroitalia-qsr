import os
import json
import sys
from datetime import datetime, timedelta, timezone
from playwright.sync_api import sync_playwright
from playwright_stealth import stealth_sync
import gspread
from google.oauth2.service_account import Credentials

ROUTES = [("QSR", "MXP"), ("MXP", "QSR")]
DAYS_AHEAD = 7
SHEET_NAME = "Monitoraggio_Aeroitalia_QSR"
DISCOVER_MODE = "--discover" in sys.argv


def get_gsheet():
    creds_json = json.loads(os.environ["GOOGLE_CREDENTIALS_JSON"])
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = Credentials.from_service_account_info(creds_json, scopes=scopes)
    sheet = gspread.authorize(creds).open(SHEET_NAME).sheet1

    if not sheet.get_all_values():
        sheet.append_row([
            "Timestamp_UTC",
            "Tipo_Rilevazione",
            "Data_Volo",
            "STD",
            "Rotta",
            "Numero_Volo",
            "Capacity",
            "Sold_Navitaire",
            "Checked_In",
            "Load_Factor_Sold_%",
            "Load_Factor_Checkin_%",
            "No_Show_Stimati",
        ])
    return sheet


def extract_navitaire_sold(payload):
    flights = []

    def walk(node):
        if isinstance(node, dict):
            if "sold" in node and any(k in node for k in ("capacity", "lid", "available")):
                flights.append({
                    "flight_number": node.get("flightNumber") or node.get("identifier", {}).get("identifier") or "XZ",
                    "std": node.get("std") or node.get("departureDate") or "",
                    "capacity": int(node.get("capacity") or node.get("lid") or 189),
                    "sold": int(node.get("sold", 0)),
                })
                return
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(payload)
    return flights


def extract_navitaire_seatmap(payload):
    counts = {"total": 0, "checked_in": 0, "assigned": 0, "open": 0}

    def walk(node):
        if isinstance(node, dict):
            if any(k in node for k in ("designator", "seatDesignator", "unitKey")) and (
                "availability" in node or "seatStatus" in node or "status" in node
            ):
                val = str(node.get("availability", node.get("seatStatus", node.get("status")))).upper()
                counts["total"] += 1
                if val in ("OPEN", "AVAILABLE", "5", "FREE"):
                    counts["open"] += 1
                elif val in ("CHECKEDIN", "CHECKED_IN", "3", "BOARDED"):
                    counts["checked_in"] += 1
                else:
                    counts["assigned"] += 1
                return
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(payload)
    return counts


def is_in_t3h_window(std_str):
    if not std_str:
        return False
    try:
        std_dt = datetime.fromisoformat(std_str.replace("Z", "+00:00"))
        if std_dt.tzinfo is None:
            std_dt = std_dt.replace(tzinfo=timezone.utc)
        delta_min = (std_dt - datetime.now(timezone.utc)).total_seconds() / 60
        return 165 <= delta_min <= 225
    except Exception:
        return False


def check_route(page, origin, dest, flight_date, force_seatmap=False):
    avail_payloads = []
    seatmap_payloads = []

    def handle_response(response):
        url = response.url.lower()
        if "application/json" not in response.headers.get("content-type", ""):
            return
        try:
            if any(k in url for k in ("availability", "search", "lowfare", "flights")):
                avail_payloads.append({"url": response.url, "data": response.json()})
            elif any(k in url for k in ("seatmap", "seat-map", "seats", "units")):
                seatmap_payloads.append({"url": response.url, "data": response.json()})
        except Exception:
            pass

    page.on("response", handle_response)

    search_url = (
        f"https://www.aeroitalia.com/booking/flights"
        f"?origin={origin}&destination={dest}&departureDate={flight_date}&adults=1&tripType=OW"
    )
    page.goto(search_url, wait_until="networkidle", timeout=60000)
    page.wait_for_timeout(2000)

    flights = []
    for p in avail_payloads:
        flights.extend(extract_navitaire_sold(p["data"]))

    need_seatmap = force_seatmap or DISCOVER_MODE or any(is_in_t3h_window(f["std"]) for f in flights)
    seatmap_stats = None

    if need_seatmap:
        try:
            page.locator("button:has-text('Seleziona'), button:has-text('Select'), [class*='fare']").first.click(timeout=12000)
            page.wait_for_timeout(1200)
            page.locator("button:has-text('Continua'), button:has-text('Continue')").first.click(timeout=12000)
            page.wait_for_timeout(1500)
            page.fill("input[name*='firstName'], input[placeholder*='Nome']", "Mario")
            page.fill("input[name*='lastName'], input[placeholder*='Cognome']", "Rossi")
            page.locator("button:has-text('Continua'), button:has-text('Continue')").first.click(timeout=12000)
            page.wait_for_timeout(3500)
        except Exception as e:
            print(f"[WARN] Flusso seatmap interrotto su {origin}-{dest} {flight_date}: {e}")

        for p in seatmap_payloads:
            stats = extract_navitaire_seatmap(p["data"])
            if stats["total"] >= 50:
                seatmap_stats = stats
                break

    page.remove_listener("response", handle_response)

    if DISCOVER_MODE:
        os.makedirs("debug_navitaire", exist_ok=True)
        with open(f"debug_navitaire/{origin}_{dest}_{flight_date}_avail.json", "w") as f:
            json.dump(avail_payloads, f, indent=2)
        with open(f"debug_navitaire/{origin}_{dest}_{flight_date}_seatmap.json", "w") as f:
            json.dump(seatmap_payloads, f, indent=2)

    return flights, seatmap_stats


def main():
    now_utc = datetime.now(timezone.utc)
    is_daily_run = now_utc.hour == 7
    sheet = None if DISCOVER_MODE else get_gsheet()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not DISCOVER_MODE)
        context = browser.new_context(viewport={"width": 1366, "height": 900}, locale="it-IT")
        page = context.new_page()
        stealth_sync(page)

        for origin, dest in ROUTES:
            route = f"{origin}-{dest}"
            offsets = range(0, DAYS_AHEAD + 1) if (is_daily_run or DISCOVER_MODE) else [0]

            for offset in offsets:
                fdate = (now_utc + timedelta(days=offset)).strftime("%Y-%m-%d")
                flights, seatmap = check_route(page, origin, dest, fdate)

                for fl in flights:
                    cap = fl["capacity"]
                    sold = fl["sold"]
                    lf_sold = round((sold / cap) * 100, 1) if cap else 0

                    checked = (seatmap["checked_in"] or seatmap["assigned"]) if seatmap else ""
                    lf_chk = round((checked / cap) * 100, 1) if isinstance(checked, int) and cap else ""
                    no_show = (sold - checked) if isinstance(checked, int) else ""

                    tipo = "T3H_CHECKIN" if seatmap else "DAILY_SOLD"
                    row = [
                        now_utc.strftime("%Y-%m-%d %H:%M"),
                        tipo,
                        fdate,
                        fl["std"],
                        route,
                        fl["flight_number"],
                        cap,
                        sold,
                        checked,
                        lf_sold,
                        lf_chk,
                        no_show,
                    ]
                    print(f"[{tipo}] {route} {fdate} | Sold: {sold}/{cap} ({lf_sold}%) | Chk: {checked}")
                    if sheet:
                        sheet.append_row(row)

        browser.close()


if __name__ == "__main__":
    main()
