import os
import json
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo
import gspread
from google.oauth2.service_account import Credentials

# --- CONFIGURAZIONE ---
SUB_KEY = "67d318c9d50e453f93860a7600bcb910"
BASE_DOTREZ = "https://aeroitalia-gateway.azure-api.net/dotrezprod/api"
ANON_TOKEN_URL = "https://aeroitalia-gateway.azure-api.net/mobileappprod-api/api/user/v1/website/anonymousToken"

ROUTES = [
    ("QSR", "MXP"),
    ("MXP", "QSR"),
    ("QSR", "GOA"),
    ("GOA", "QSR"),
    ("QSR", "TRS"),
    ("TRS", "QSR"),
    ("QSR", "TRN"),
    ("TRN", "QSR"),
]
WINTER_END = date(2027, 3, 27)
SHEET_NAME = "Monitoraggio_Aeroitalia_QSR"
ROME_TZ = ZoneInfo("Europe/Rome")


def base_headers(token=None):
    h = {
        "ocp-apim-subscription-key": SUB_KEY,
        "content-type": "application/json",
        "accept": "*/*",
        "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "origin": "https://book.aeroitalia.com",
        "referer": "https://book.aeroitalia.com/",
    }
    if token:
        h["authorization"] = token
    return h


def get_dotrez_token():
    for path in ("/nsk/v1/token", "/nsk/v2/token"):
        r = requests.post(f"{BASE_DOTREZ}{path}", headers=base_headers(), json={}, timeout=20)
        if r.status_code in (200, 201):
            d = r.json()
            tok = d.get("data", {}).get("token") or d.get("token")
            if tok:
                return tok

    r_anon = requests.post(ANON_TOKEN_URL, headers=base_headers(), json={}, timeout=20)
    if r_anon.ok:
        d = r_anon.json()
        for k in ("dotrezToken", "nskToken", "accessToken", "token"):
            val = d.get(k) or (d.get("data", {}).get(k) if isinstance(d.get("data"), dict) else None)
            if val:
                return val

    raise RuntimeError("Nessun token DotRez valido ottenuto.")


def search_availability(token, origin, dest, flight_date):
    url = f"{BASE_DOTREZ}/nsk/v4/availability/search/simple"
    payload = {
        "origin": origin,
        "destination": dest,
        "beginDate": flight_date,
        "passengers": {"types": [{"type": "ADT", "count": 1}]},
        "codes": {"currencyCode": "EUR"},
        "taxesAndFees": 2,
    }
    try:
        r = requests.post(url, headers=base_headers(token), json=payload, timeout=20)
        if r.status_code == 200:
            return r.json()
    except Exception:
        pass
    return None


def extract_flights(avail_json, route, fdate):
    found = []

    def walk(node, ctx):
        if isinstance(node, dict):
            new_ctx = dict(ctx)
            if node.get("journeyKey"):
                new_ctx["journey_key"] = node["journeyKey"]

            des = node.get("designator")
            if isinstance(des, dict) and des.get("departure"):
                new_ctx["std"] = des["departure"]
            elif node.get("std"):
                new_ctx["std"] = node["std"]

            ident = node.get("identifier")
            if isinstance(ident, dict) and ident.get("identifier"):
                cc = ident.get("carrierCode") or "XZ"
                new_ctx["flight_number"] = f"{cc}{ident['identifier']}"
            elif node.get("flightNumber"):
                new_ctx["flight_number"] = str(node["flightNumber"])

            if "sold" in node and any(k in node for k in ("capacity", "lid", "available")):
                found.append({
                    "route": route,
                    "fdate": fdate,
                    "flight_number": new_ctx.get("flight_number", "XZ"),
                    "std": new_ctx.get("std", ""),
                    "capacity": int(node.get("capacity") or node.get("lid") or 189),
                    "sold": int(node.get("sold", 0)),
                    "journey_key": new_ctx.get("journey_key"),
                })
                return

            for v in node.values():
                walk(v, new_ctx)
        elif isinstance(node, list):
            for item in node:
                walk(item, ctx)

    walk(avail_json, {})
    return found


def minutes_to_departure(std_str, now_rome):
    """Calcola i minuti mancanti alla partenza usando l'ora locale italiana."""
    if not std_str:
        return None
    try:
        clean = std_str.replace("Z", "")
        std_dt = datetime.fromisoformat(clean).replace(tzinfo=ROME_TZ)
        return (std_dt - now_rome).total_seconds() / 60
    except Exception:
        return None


def get_checked_in_from_seatmap(journey_key):
    """Crea una sessione pulita, seleziona il volo e conta i posti occupati/checked-in."""
    if not journey_key:
        return None
    try:
        tok = get_dotrez_token()
        r_sell = requests.post(
            f"{BASE_DOTREZ}/v2/graph/sellTrip",
            headers=base_headers(tok),
            json={"keys": [{"journeyKey": journey_key}], "passengers": {"types": [{"type": "ADT", "count": 1}]}},
            timeout=20,
        )
        r_sm = requests.get(
            f"{BASE_DOTREZ}/v2/graph/bookingData_bundlesAvailability_ssrsAvailability_seatMaps",
            headers=base_headers(tok),
            timeout=25,
        )
        if r_sm.status_code != 200:
            print(f"[DEBUG seatmap] sellTrip={r_sell.status_code} | seatMaps={r_sm.status_code}")
            return None

        counts = {"checked_in": 0, "assigned": 0, "open": 0}

        def walk(node):
            if isinstance(node, dict):
                if any(k in node for k in ("designator", "unitKey")) and "availability" in node:
                    val = str(node["availability"]).upper()
                    if val in ("5", "OPEN", "AVAILABLE"):
                        counts["open"] += 1
                    elif val in ("3", "CHECKEDIN", "CHECKED_IN"):
                        counts["checked_in"] += 1
                    else:
                        counts["assigned"] += 1
                    return
                for v in node.values():
                    walk(v)
            elif isinstance(node, list):
                for item in node:
                    walk(item)

        walk(r_sm.json())
        print(f"[DEBUG seatmap] open={counts['open']} assigned={counts['assigned']} checked_in={counts['checked_in']}")
        return counts["checked_in"] or counts["assigned"]
    except Exception as e:
        print(f"[WARN] Errore seatmap: {e}")
        return None


def get_or_create_tab(spreadsheet, title, headers):
    try:
        ws = spreadsheet.worksheet(title)
    except gspread.WorksheetNotFound:
        ws = spreadsheet.add_worksheet(title=title, rows=2000, cols=len(headers))

    if not ws.col_values(1):
        end_col = chr(ord("A") + len(headers) - 1)
        ws.update(f"A1:{end_col}1", [headers], value_input_option="USER_ENTERED")
        ws.format(f"A1:{end_col}1", {
            "backgroundColor": {"red": 0.09, "green": 0.22, "blue": 0.42},
            "textFormat": {"foregroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0}, "bold": True},
            "horizontalAlignment": "CENTER",
        })
        ws.freeze(rows=1)
        ws.set_basic_filter(f"A1:{end_col}2000")
    return ws


def write_rows_clean(spreadsheet, ws, rows):
    if not rows:
        return
    num_cols = len(rows[0])
    end_col = chr(ord("A") + num_cols - 1)
    next_row = len(ws.col_values(1)) + 1
    end_row = next_row + len(rows) - 1

    if end_row > ws.row_count:
        ws.add_rows(end_row - ws.row_count + 200)

    cell_range = f"A{next_row}:{end_col}{end_row}"
    ws.update(cell_range, rows, value_input_option="USER_ENTERED")
    ws.format(cell_range, {"horizontalAlignment": "CENTER"})
    spreadsheet.batch_update({
        "requests": [{
            "autoResizeDimensions": {
                "dimensions": {
                    "sheetId": ws.id,
                    "dimension": "COLUMNS",
                    "startIndex": 0,
                    "endIndex": num_cols,
                }
            }
        }]
    })


def main():
    now_rome = datetime.now(ROME_TZ)
    is_manual = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
    is_morning_run = now_rome.hour == 8  # 08:00 ora italiana

    creds_json = json.loads(os.environ["GOOGLE_CREDENTIALS_JSON"])
    scopes = ["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"]
    spreadsheet = gspread.authorize(Credentials.from_service_account_info(creds_json, scopes=scopes)).open(SHEET_NAME)

    ws_sold = get_or_create_tab(spreadsheet, "Winter_Sold", [
        "Rilevazione_IT", "Data_Volo", "STD", "Rotta", "Volo", "Capacity", "Sold", "LF_Sold_%"
    ])
    ws_chk = get_or_create_tab(spreadsheet, "Checkin_T3H", [
        "Rilevazione_IT", "Data_Volo", "STD", "Rotta", "Volo", "Capacity", "Sold", "Checked_In", "LF_Sold_%", "LF_Checkin_%", "No_Show"
    ])

    token = get_dotrez_token()
    today = now_rome.date()
    ts_str = now_rome.strftime("%Y-%m-%d %H:%M")

    # 1) CONTROLLO CHECK-IN T-3h (gira SEMPRE ogni ora su oggi e domani)
    existing_chk = ws_chk.get_all_values()[1:]
    already_logged_chk = {(r[1], r[3], r[4]) for r in existing_chk if len(r) >= 5}

    chk_rows = []
    tested_seatmap = False

    for offset in (0, 1):
        fdate = (today + timedelta(days=offset)).strftime("%Y-%m-%d")
        for origin, dest in ROUTES:
            route = f"{origin}-{dest}"
            avail = search_availability(token, origin, dest, fdate)
            if not avail:
                continue
            for fl in extract_flights(avail, route, fdate):
                mins = minutes_to_departure(fl["std"], now_rome)
                std_clean = fl["std"][11:16] if len(fl["std"]) >= 16 else fl["std"]

                # Test rapido su 1 volo di domani se avviato manualmente
                if is_manual and not tested_seatmap and offset == 1:
                    print(f"[TEST SEATMAP DOMANI] {route} {fdate} {std_clean} ({fl['flight_number']})")
                    get_checked_in_from_seatmap(fl["journey_key"])
                    tested_seatmap = True

                # Finestra T-3h: tra 150 e 225 minuti prima della partenza
                key = (fdate, route, fl["flight_number"])
                if mins is not None and 150 <= mins <= 225 and key not in already_logged_chk:
                    checked = get_checked_in_from_seatmap(fl["journey_key"])
                    if checked is not None:
                        cap, sold = fl["capacity"], fl["sold"]
                        lf_sold = round((sold / cap) * 100, 1) if cap else 0
                        lf_chk = round((checked / cap) * 100, 1) if cap else 0
                        chk_rows.append([
                            ts_str, fdate, std_clean, route, fl["flight_number"],
                            cap, sold, checked, lf_sold, lf_chk, sold - checked
                        ])
                        already_logged_chk.add(key)

    if chk_rows:
        write_rows_clean(spreadsheet, ws_chk, chk_rows)
        print(f"[OK] Salvati {len(chk_rows)} rilevamenti T-3h in Checkin_T3H.")

    # 2) SCANSIONE COMPLETA WINTER FINO AL 27/03/2027 (solo alle 08:00 IT o avvio manuale)
    if is_morning_run or is_manual:
        total_days = (WINTER_END - today).days + 1
        tasks = [
            (origin, dest, (today + timedelta(days=d)).strftime("%Y-%m-%d"))
            for d in range(total_days)
            for (origin, dest) in ROUTES
        ]
        print(f"Avvio scansione Winter ({total_days} giorni, {len(tasks)} chiamate parallele)...")

        all_flights = []
        with ThreadPoolExecutor(max_workers=10) as ex:
            futures = {
                ex.submit(search_availability, token, o, d, dt): (f"{o}-{d}", dt)
                for (o, d, dt) in tasks
            }
            for fut in as_completed(futures):
                route, fdate = futures[fut]
                avail = fut.result()
                if avail:
                    all_flights.extend(extract_flights(avail, route, fdate))

        # Ordina per data volo, rotta e orario
        all_flights.sort(key=lambda x: (x["fdate"], x["route"], x["std"]))

        sold_rows = []
        for fl in all_flights:
            cap, sold = fl["capacity"], fl["sold"]
            lf_sold = round((sold / cap) * 100, 1) if cap else 0
            std_clean = fl["std"][11:16] if len(fl["std"]) >= 16 else fl["std"]
            sold_rows.append([
                ts_str, fl["fdate"], std_clean, fl["route"], fl["flight_number"], cap, sold, lf_sold
            ])

        write_rows_clean(spreadsheet, ws_sold, sold_rows)
        print(f"[OK] Salvati {len(sold_rows)} voli Winter in Winter_Sold fino al {WINTER_END}.")


if __name__ == "__main__":
    main()
