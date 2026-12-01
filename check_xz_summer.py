import json
import os
import sys
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import gspread
import requests
from requests.adapters import HTTPAdapter
from google.oauth2.service_account import Credentials

SUB_KEY = "67d318c9d50e453f93860a7600bcb910"
BASE_DOTREZ = "https://aeroitalia-gateway.azure-api.net/dotrezprod/api"
ANON_TOKEN_URL = "https://aeroitalia-gateway.azure-api.net/mobileappprod-api/api/user/v1/website/anonymousToken"

DESTINATIONS = [
    "LIN", "MXP", "GOA", "TRS", "TRN",
    "OTP", "PMI", "JMK", "IBZ", "JTR", "NCE", "MRS", "OLB",
]
ROUTES = [(o, d) for dest in DESTINATIONS for (o, d) in (("QSR", dest), (dest, "QSR"))]

SUMMER_START = date(2027, 3, 28)
SUMMER_END = date(2027, 10, 30)
SHEET_NAME = "Monitoraggio_Aeroitalia_QSR"
TAB_NAME = "Summer_2027_XZ"
ROME_TZ = ZoneInfo("Europe/Rome")


def log(msg):
    print(msg, flush=True)


def base_headers(token=None):
    h = {
        "ocp-apim-subscription-key": SUB_KEY,
        "content-type": "application/json",
        "accept": "*/*",
        "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0 Safari/537.36",
        "origin": "https://book.aeroitalia.com",
        "referer": "https://book.aeroitalia.com/",
    }
    if token:
        h["authorization"] = token
    return h


def build_session(token=None):
    s = requests.Session()
    adapter = HTTPAdapter(pool_connections=20, pool_maxsize=20)
    s.mount("https://", adapter)
    s.headers.update(base_headers(token))
    return s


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


def search_availability(session, origin, dest, flight_date):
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
        r = session.post(url, json=payload, timeout=20)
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
            des = node.get("designator")
            if isinstance(des, dict):
                if des.get("departure"):
                    new_ctx["std"] = des["departure"]
                if des.get("arrival"):
                    new_ctx["sta"] = des["arrival"]
            if node.get("std"):
                new_ctx["std"] = node["std"]
            if node.get("sta"):
                new_ctx["sta"] = node["sta"]

            ident = node.get("identifier")
            if isinstance(ident, dict) and ident.get("identifier"):
                cc = ident.get("carrierCode") or "XZ"
                new_ctx["flight_number"] = f"{cc}{ident['identifier']}"
            elif node.get("flightNumber"):
                new_ctx["flight_number"] = str(node["flightNumber"])

            if "sold" in node and any(k in node for k in ("capacity", "lid", "available")):
                std_raw = new_ctx.get("std", "")
                std_clean = std_raw[11:16] if len(std_raw) >= 16 else std_raw
                sta_raw = new_ctx.get("sta", "")
                sta_clean = sta_raw[11:16] if len(sta_raw) >= 16 else sta_raw
                cap = int(node.get("capacity") or node.get("lid") or 189)
                sold = int(node.get("sold", 0))
                lf = round((sold / cap) * 100, 1) if cap else 0.0
                found.append({
                    "fdate": fdate,
                    "month": fdate[:7],
                    "std": std_clean,
                    "sta": sta_clean,
                    "route": route,
                    "flight_number": new_ctx.get("flight_number", "XZ"),
                    "capacity": cap,
                    "sold": sold,
                    "lf": lf,
                })
                return

            for v in node.values():
                walk(v, new_ctx)
        elif isinstance(node, list):
            for item in node:
                walk(item, ctx)

    walk(avail_json, {})
    return found


def get_or_create_tab(spreadsheet, title, cols=10):
    try:
        return spreadsheet.worksheet(title)
    except gspread.WorksheetNotFound:
        return spreadsheet.add_worksheet(title=title, rows=1000, cols=cols)


def main():
    now_rome = datetime.now(ROME_TZ)
    ts_str = now_rome.strftime("%Y-%m-%d %H:%M")
    log(f"[START] Controllo Summer 2027 Aeroitalia QSR ({len(ROUTES)} tratte | {SUMMER_START} -> {SUMMER_END})")

    token = get_dotrez_token()
    session = build_session(token)

    total_days = (SUMMER_END - SUMMER_START).days + 1
    tasks = [
        (o, d, (SUMMER_START + timedelta(days=i)).strftime("%Y-%m-%d"))
        for i in range(total_days)
        for (o, d) in ROUTES
    ]
    log(f"[INFO] Invio {len(tasks)} chiamate availability...")

    unique_flights = {}
    with ThreadPoolExecutor(max_workers=16) as ex:
        futures = {
            ex.submit(search_availability, session, o, d, dt): (f"{o}-{d}", dt)
            for (o, d, dt) in tasks
        }
        for fut in as_completed(futures):
            route, fdate = futures[fut]
            avail = fut.result()
            if avail:
                for fl in extract_flights(avail, route, fdate):
                    key = (fl["fdate"], fl["route"], fl["flight_number"])
                    unique_flights[key] = fl

    log(f"[OK] Trovati {len(unique_flights)} voli Aeroitalia Summer 2027.")

    creds_json = json.loads(os.environ["GOOGLE_CREDENTIALS_JSON"])
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    spreadsheet = gspread.authorize(
        Credentials.from_service_account_info(creds_json, scopes=scopes)
    ).open(SHEET_NAME)
    ws = get_or_create_tab(spreadsheet, TAB_NAME, cols=10)

    headers = [
        "Data_Volo", "Mese", "STD", "STA", "Rotta", "Volo",
        "Capacity", "Sold", "LF_%", "Ultimo_Aggiornamento"
    ]
    matrix = [headers]

    if unique_flights:
        for fl in sorted(unique_flights.values(), key=lambda x: (x["fdate"], x["route"], x["std"])):
            matrix.append([
                fl["fdate"], fl["month"], fl["std"], fl["sta"], fl["route"],
                fl["flight_number"], fl["capacity"], fl["sold"], fl["lf"], ts_str
            ])
    else:
        matrix.append([
            "NESSUN VOLO CARICATO", "", "", "", "QSR Summer 2027", "", "", "", "", ts_str
        ])

    ws.clear()
    if ws.col_count < 10:
        ws.add_cols(10 - ws.col_count)
    if len(matrix) > ws.row_count:
        ws.add_rows(len(matrix) - ws.row_count + 50)

    ws.update(values=matrix, range_name=f"A1:J{len(matrix)}", value_input_option="USER_ENTERED")
    ws.format("A1:J1", {
        "backgroundColor": {"red": 0.13, "green": 0.37, "blue": 0.25},
        "textFormat": {"foregroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0}, "bold": True},
        "horizontalAlignment": "CENTER",
    })
    ws.format(f"A2:J{len(matrix)}", {"horizontalAlignment": "CENTER"})
    ws.freeze(rows=1)

    spreadsheet.batch_update({
        "requests": [{
            "autoResizeDimensions": {
                "dimensions": {"sheetId": ws.id, "dimension": "COLUMNS", "startIndex": 0, "endIndex": 10}
            }
        }]
    })
    log(f"[OK] Scheda '{TAB_NAME}' aggiornata.")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log("[FATAL ERROR]")
        traceback.print_exc(file=sys.stdout)
        sys.stdout.flush()
        sys.exit(1)
