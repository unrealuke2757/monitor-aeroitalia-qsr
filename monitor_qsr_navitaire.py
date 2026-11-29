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
    """Ottiene il token di sessione DotRez (prova /nsk/v1/token e anonymousToken)."""
    # 1. Endpoint standard Navitaire DotRez per creare un nuovo token anonimo
    for path in ("/nsk/v1/token", "/nsk/v2/token"):
        r = requests.post(f"{BASE_DOTREZ}{path}", headers=base_headers(), json={}, timeout=20)
        print(f"[POST {path}] HTTP {r.status_code}")
        if r.status_code in (200, 201):
            d = r.json()
            tok = d.get("data", {}).get("token") or d.get("token")
            if tok:
                print(f"[OK] Token DotRez ottenuto via {path}!")
                return tok

    # 2. Fallback: controlla esattamente cosa restituisce anonymousToken
    r_anon = requests.post(ANON_TOKEN_URL, headers=base_headers(), json={}, timeout=20)
    print(f"[POST anonymousToken] HTTP {r_anon.status_code} | chiavi JSON: {list(r_anon.json().keys()) if r_anon.ok else r_anon.text[:150]}")
    if r_anon.ok:
        d = r_anon.json()
        # Cerca eventuale dotrezToken o token annidato
        for k in ("dotrezToken", "nskToken", "accessToken", "token"):
            val = d.get(k) or (d.get("data", {}).get(k) if isinstance(d.get("data"), dict) else None)
            if val:
                print(f"[INFO] Trovato campo '{k}' (inizia con: {str(val)[:25]}...)")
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
        print(f"[WARN] Availability {origin}-{dest} {flight_date}: HTTP {r.status_code} -> {r.text[:250]}")
        return None
    return r.json()


def extract_flights(avail_json):
    found = []

    def walk(node, parent_journey_key=None):
        if isinstance(node, dict):
            jkey = node.get("journeyKey") or parent_journey_key
            if "sold" in node and any(k in node for k in ("capacity", "lid", "available")):
                found.append({
                    "flight_number": node.get("flightNumber") or node.get("identifier", {}).get("identifier") or "XZ",
                    "std": node.get("std") or node.get("departureDate") or "",
                    "capacity": int(node.get("capacity") or node.get("lid") or 189),
                    "sold": int(node.get("sold", 0)),
                    "journey_key": jkey,
                })
                return
            for v in node.values():
                walk(v, jkey)
        elif isinstance(node, list):
            for item in node:
                walk(item, parent_journey_key)

    walk(avail_json)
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


def get_formatted_sheet():
    creds_json = json.loads(os.environ["GOOGLE_CREDENTIALS_JSON"])
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = Credentials.from_service_account_info(creds_json, scopes=scopes)
    sheet = gspread.authorize(creds).open(SHEET_NAME).sheet1

    if not sheet.get_all_values():
        headers = [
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
        ]
        sheet.append_row(headers)
        sheet.format("A1:L1", {
            "backgroundColor": {"red": 0.09, "green": 0.22, "blue": 0.42},
            "textFormat": {"foregroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0}, "bold": True},
            "horizontalAlignment": "CENTER",
        })
        sheet.freeze(rows=1)
        sheet.set_basic_filter("A1:L1000")
    return sheet


def main():
    now_utc = datetime.now(timezone.utc)
    token = get_dotrez_token()
    sheet = get_formatted_sheet()

    first_raw_logged = False

    for origin, dest in ROUTES:
        route = f"{origin}-{dest}"
        for offset in range(0, DAYS_AHEAD + 1):
            fdate = (now_utc + timedelta(days=offset)).strftime("%Y-%m-%d")
            avail = search_availability(token, origin, dest, fdate)
            if not avail:
                continue

            flights = extract_flights(avail)
            if not flights and not first_raw_logged:
                print(f"[DEBUG] 200 OK per {route} {fdate} ma 0 campi 'sold' trovati. Anteprima JSON:")
                print(json.dumps(avail)[:1500])
                first_raw_logged = True
                continue

            for fl in flights:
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
                print(f"[{tipo}] {route} {fdate} ({fl['flight_number']}) | Sold: {sold}/{cap} ({lf_sold}%) | Chk: {checked}")
                sheet.append_row(row)


if __name__ == "__main__":
    main()
