import os
import json
import requests
from datetime import datetime, timedelta, timezone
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
DAYS_AHEAD = 7
SHEET_NAME = "Monitoraggio_Aeroitalia_QSR"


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
                print(f"[OK] Token DotRez ottenuto via {path}")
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
    r = requests.post(url, headers=base_headers(token), json=payload, timeout=25)
    if r.status_code != 200:
        return None
    return r.json()


def extract_flights(avail_json):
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


def is_in_t3h_window(std_str):
    if not std_str:
        return False
    try:
        std_dt = datetime.fromisoformat(std_str.replace("Z", "+00:00"))
        if std_dt.tzinfo is None:
            std_dt = std_dt.replace(tzinfo=timezone.utc)
        delta_min = (std_dt - datetime.now(timezone.utc)).total_seconds() / 60
        return 150 <= delta_min <= 225
    except Exception:
        return False


def get_checked_in_from_seatmap(token, journey_key):
    if not journey_key:
        return None
    try:
        requests.post(
            f"{BASE_DOTREZ}/v2/graph/sellTrip",
            headers=base_headers(token),
            json={"keys": [{"journeyKey": journey_key}], "passengers": {"types": [{"type": "ADT", "count": 1}]}},
            timeout=20,
        )
        r = requests.get(
            f"{BASE_DOTREZ}/v2/graph/bookingData_bundlesAvailability_ssrsAvailability_seatMaps",
            headers=base_headers(token),
            timeout=25,
        )
        if r.status_code != 200:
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

        walk(r.json())
        return counts["checked_in"] or counts["assigned"]
    except Exception as e:
        print(f"[WARN] Errore seatmap: {e}")
        return None


def get_sheet_and_client():
    creds_json = json.loads(os.environ["GOOGLE_CREDENTIALS_JSON"])
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = Credentials.from_service_account_info(creds_json, scopes=scopes)
    spreadsheet = gspread.authorize(creds).open(SHEET_NAME)
    sheet = spreadsheet.sheet1

    # Crea intestazione in A1:L1 se manca
    col_a = sheet.col_values(1)
    if not col_a:
        headers = [[
            "Timestamp_UTC",
            "Tipo",
            "Data_Volo",
            "STD",
            "Rotta",
            "Volo",
            "Capacity",
            "Sold",
            "Checked_In",
            "LF_Sold_%",
            "LF_Checkin_%",
            "No_Show",
        ]]
        sheet.update("A1:L1", headers, value_input_option="USER_ENTERED")
        sheet.format("A1:L1", {
            "backgroundColor": {"red": 0.09, "green": 0.22, "blue": 0.42},
            "textFormat": {"foregroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0}, "bold": True},
            "horizontalAlignment": "CENTER",
        })
        sheet.freeze(rows=1)
        sheet.set_basic_filter("A1:L1000")

    return spreadsheet, sheet


def main():
    now_utc = datetime.now(timezone.utc)
    token = get_dotrez_token()
    spreadsheet, sheet = get_sheet_and_client()

    rows_to_write = []

    for origin, dest in ROUTES:
        route = f"{origin}-{dest}"
        for offset in range(0, DAYS_AHEAD + 1):
            fdate = (now_utc + timedelta(days=offset)).strftime("%Y-%m-%d")
            avail = search_availability(token, origin, dest, fdate)
            if not avail:
                continue

            for fl in extract_flights(avail):
                cap = fl["capacity"]
                sold = fl["sold"]
                lf_sold = round((sold / cap) * 100, 1) if cap else 0

                checked = ""
                if is_in_t3h_window(fl["std"]):
                    chk = get_checked_in_from_seatmap(token, fl["journey_key"])
                    if chk is not None:
                        checked = chk

                lf_chk = round((checked / cap) * 100, 1) if isinstance(checked, int) and cap else ""
                no_show = (sold - checked) if isinstance(checked, int) else ""
                tipo = "T3H_CHECKIN" if isinstance(checked, int) else "DAILY_SOLD"
                std_clean = fl["std"][11:16] if len(fl["std"]) >= 16 else fl["std"]

                row = [
                    now_utc.strftime("%Y-%m-%d %H:%M"),
                    tipo,
                    fdate,
                    std_clean,
                    route,
                    fl["flight_number"],
                    cap,
                    sold,
                    checked,
                    lf_sold,
                    lf_chk,
                    no_show,
                ]
                print(f"[{tipo}] {route} {fdate} {std_clean} ({fl['flight_number']}) | Sold: {sold}/{cap} ({lf_sold}%) | Chk: {checked}")
                rows_to_write.append(row)

    if rows_to_write:
        # Calcola la prima riga vuota in colonna A e scrive con coordinate fisse (zero scalette!)
        next_row = len(sheet.col_values(1)) + 1
        end_row = next_row + len(rows_to_write) - 1
        cell_range = f"A{next_row}:L{end_row}"

        # Espande il foglio se serve
        if end_row > sheet.row_count:
            sheet.add_rows(end_row - sheet.row_count + 50)

        sheet.update(cell_range, rows_to_write, value_input_option="USER_ENTERED")

        # Centra tutte le celle appena scritte
        sheet.format(cell_range, {"horizontalAlignment": "CENTER"})

        # Allarga automaticamente le colonne A-L
        spreadsheet.batch_update({
            "requests": [{
                "autoResizeDimensions": {
                    "dimensions": {
                        "sheetId": sheet.id,
                        "dimension": "COLUMNS",
                        "startIndex": 0,
                        "endIndex": 12,
                    }
                }
            }]
        })
        print(f"[OK] Scritte e impaginate {len(rows_to_write)} righe in {cell_range}.")


if __name__ == "__main__":
    main()
