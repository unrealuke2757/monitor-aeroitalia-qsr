import json
import os
import sys
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import gspread
import requests
from google.oauth2.service_account import Credentials

ROME_TZ = ZoneInfo("Europe/Rome")
SUB_KEY = "67d318c9d50e453f93860a7600bcb910"
BASE_DOTREZ = "https://aeroitalia-gateway.azure-api.net/dotrezprod/api"
ANON_TOKEN_URL = (
    "https://aeroitalia-gateway.azure-api.net"
    "/mobileappprod-api/api/user/v1/website/anonymousToken"
)

SHEET_NAME = "Monitoraggio_Aeroitalia_QSR"
TAB_NAME = "Aeroitalia_Summer"

START_STR = os.environ.get("SUMMER_START", "2027-03-28").strip()
END_STR = os.environ.get("SUMMER_END", "2027-10-30").strip()
SUMMER_START = date.fromisoformat(START_STR)
SUMMER_END = date.fromisoformat(END_STR)

WEEKDAYS_IT = ["Lun", "Mar", "Mer", "Gio", "Ven", "Sab", "Dom"]

SUMMER_ROUTES = [
    ("QSR", "MXP"), ("MXP", "QSR"),
    ("QSR", "CTA"), ("CTA", "QSR"),
    ("QSR", "OLB"), ("OLB", "QSR"),
    ("QSR", "CAG"), ("CAG", "QSR"),
    ("FCO", "CTA"), ("CTA", "FCO"),
    ("FCO", "PMO"), ("PMO", "FCO"),
    ("FCO", "CAG"), ("CAG", "FCO"),
    ("FCO", "OLB"), ("OLB", "FCO"),
    ("FCO", "AHO"), ("AHO", "FCO"),
    ("FCO", "OTP"), ("OTP", "FCO"),
    ("FCO", "BCM"), ("BCM", "FCO"),
    ("LIN", "CAG"), ("CAG", "LIN"),
    ("LIN", "OLB"), ("OLB", "LIN"),
]


def log(msg):
    print(msg, flush=True)


def base_headers(token=None):
    h = {
        "ocp-apim-subscription-key": SUB_KEY,
        "content-type": "application/json",
        "accept": "*/*",
        "user-agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "origin": "https://book.aeroitalia.com",
        "referer": "https://book.aeroitalia.com/",
    }
    if token:
        h["authorization"] = token
    return h


def get_token():
    for path in ("/nsk/v1/token", "/nsk/v2/token"):
        r = requests.post(
            f"{BASE_DOTREZ}{path}",
            headers=base_headers(),
            json={},
            timeout=20,
        )
        if r.status_code in (200, 201):
            d = r.json()
            tok = d.get("data", {}).get("token") or d.get("token")
            if tok:
                return tok

    r_anon = requests.post(
        ANON_TOKEN_URL,
        headers=base_headers(),
        json={},
        timeout=20,
    )
    if r_anon.ok:
        d = r_anon.json()
        for k in ("dotrezToken", "nskToken", "accessToken", "token"):
            val = d.get(k) or (
                d.get("data", {}).get(k)
                if isinstance(d.get("data"), dict)
                else None
            )
            if val:
                return val
    raise RuntimeError("Token DotRez non ottenuto.")


def all_summer_dates():
    days = (SUMMER_END - SUMMER_START).days + 1
    return [
        (SUMMER_START + timedelta(days=i)).strftime("%Y-%m-%d")
        for i in range(days)
    ]


def probe_simple_date(token, origin, dest, probe_date):
    url = f"{BASE_DOTREZ}/nsk/v4/availability/search/simple"
    payload = {
        "origin": origin,
        "destination": dest,
        "beginDate": probe_date,
        "passengers": {"types": [{"type": "ADT", "count": 1}]},
        "codes": {"currencyCode": "EUR"},
        "taxesAndFees": 2,
    }
    try:
        r = requests.post(
            url,
            headers=base_headers(token),
            json=payload,
            timeout=12,
        )
        if r.status_code == 200:
            return r.json()
    except Exception:
        pass
    return None


def extract_flights(avail_json, fdate):
    found = []
    seen_legs = set()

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
                new_ctx["fn"] = f"{cc}{ident['identifier']}"
            elif node.get("flightNumber"):
                new_ctx["fn"] = str(node["flightNumber"])

            eq = node.get("equipmentType") or node.get("aircraftType")
            if eq:
                new_ctx["eq"] = str(eq)

            if "sold" in node and any(
                k in node for k in ("capacity", "lid", "available")
            ):
                std_raw = new_ctx.get("std", "")
                sta_raw = new_ctx.get("sta", "")
                std_c = std_raw[11:16] if len(std_raw) >= 16 else std_raw
                sta_c = sta_raw[11:16] if len(sta_raw) >= 16 else sta_raw
                fn_c = new_ctx.get("fn", "XZ")

                leg_key = (fdate, fn_c, std_c)
                if leg_key in seen_legs:
                    return
                seen_legs.add(leg_key)

                cap = int(node.get("capacity") or node.get("lid") or 189)
                sold = int(node.get("sold", 0))
                avail = max(cap - sold, 0)
                found.append({
                    "fdate": fdate,
                    "fn": fn_c,
                    "std": std_c,
                    "sta": sta_c,
                    "eq": new_ctx.get("eq", "738"),
                    "cap": cap,
                    "sold": sold,
                    "avail": avail,
                })
                return

            for v in node.values():
                walk(v, new_ctx)
        elif isinstance(node, list):
            for item in node:
                walk(item, ctx)

    walk(avail_json, {})
    return found


def scan_route(token, origin, dest, summer_dates):
    flights = []
    with ThreadPoolExecutor(max_workers=15) as ex:
        futs = {
            ex.submit(probe_simple_date, token, origin, dest, dt): dt
            for dt in summer_dates
        }
        for fut in as_completed(futs):
            dt = futs[fut]
            data = fut.result()
            if data:
                flights.extend(extract_flights(data, dt))

    flights.sort(key=lambda x: (x["fdate"], x["std"], x["fn"]))
    return flights


def write_to_sheet(rows_matrix):
    raw_creds = os.environ.get("GOOGLE_CREDENTIALS_JSON", "").strip()
    if not raw_creds:
        log("[INFO] GOOGLE_CREDENTIALS_JSON non impostato: salto scrittura.")
        return

    creds_json = json.loads(raw_creds)
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = Credentials.from_service_account_info(creds_json, scopes=scopes)
    spreadsheet = gspread.authorize(creds).open(SHEET_NAME)

    try:
        ws = spreadsheet.worksheet(TAB_NAME)
    except gspread.WorksheetNotFound:
        ws = spreadsheet.add_worksheet(title=TAB_NAME, rows=2000, cols=11)

    ws.clear()
    if ws.col_count < 11:
        ws.add_cols(11 - ws.col_count)
    if len(rows_matrix) > ws.row_count:
        ws.add_rows(len(rows_matrix) - ws.row_count + 100)

    ws.update(
        values=rows_matrix,
        range_name=f"A1:K{len(rows_matrix)}",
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
    ws.format(f"A2:K{len(rows_matrix)}", {"horizontalAlignment": "CENTER"})
    ws.freeze(rows=1)
    ws.set_basic_filter(f"A1:K{len(rows_matrix)}")
    log(f"[OK] Salvate {len(rows_matrix) - 1} righe su '{TAB_NAME}'.")


def main():
    now_rome = datetime.now(ROME_TZ)
    ts_str = now_rome.strftime("%Y-%m-%d %H:%M")
    token = get_token()
    summer_dates = all_summer_dates()

    log(
        f"[START] Check Aeroitalia Summer 2027 ({START_STR} -> {END_STR}) "
        f"| {len(SUMMER_ROUTES)} tratte x {len(summer_dates)} giorni"
    )

    headers = [
        "Data_Volo",
        "Mese",
        "Rotta",
        "Numero_Volo",
        "STD",
        "STA",
        "Aereo",
        "Capacity",
        "Occupati",
        "Liberi",
        "Ultimo_Aggiornamento",
    ]
    all_rows = []

    for origin, dest in SUMMER_ROUTES:
        route = f"{origin}-{dest}"
        fl_list = scan_route(token, origin, dest, summer_dates)
        if not fl_list:
            log(f"[0 VOLI] {route}")
            continue

        first_dt = fl_list[0]["fdate"]
        last_dt = fl_list[-1]["fdate"]
        tot_fl = len(fl_list)
        tot_cap = sum(x["cap"] for x in fl_list)
        tot_sold = sum(x["sold"] for x in fl_list)
        dows = sorted(
            {
                WEEKDAYS_IT[date.fromisoformat(x["fdate"]).weekday()]
                for x in fl_list
            },
            key=lambda w: WEEKDAYS_IT.index(w),
        )
        f0 = fl_list[0]
        log(
            f"[OK] {route} | Voli: {tot_fl} | {first_dt} -> {last_dt} | "
            f"Giorni: {','.join(dows)} | "
            f"Es: {f0['fn']} {f0['std']}->{f0['sta']} | "
            f"Sold: {tot_sold}/{tot_cap}"
        )

        for x in fl_list:
            all_rows.append([
                x["fdate"],
                x["fdate"][:7],
                route,
                x["fn"],
                x["std"],
                x["sta"],
                x["eq"],
                x["cap"],
                x["sold"],
                x["avail"],
                ts_str,
            ])

    all_rows.sort(key=lambda r: (r[0], r[2], r[4]))
    log(f"\n[RIEPILOGO] Totale voli Summer caricati: {len(all_rows)}")
    if all_rows:
        write_to_sheet([headers] + all_rows)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc(file=sys.stdout)
        sys.exit(1)
