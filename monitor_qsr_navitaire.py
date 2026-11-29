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
    # Aggiungi qui altre rotte attive da/per Salerno se necessario
]
DAYS_AHEAD = 7
SHEET_NAME = "Monitoraggio_Aeroitalia_QSR"


def get_headers(token=None):
    h = {
        "Ocp-Apim-Subscription-Key": SUB_KEY,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0",
        "Origin": "https://www.aeroitalia.com",
        "Referer": "https://www.aeroitalia.com/",
    }
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def get_navitaire_token():
    """Ottiene il token di sessione anonimo da DotRez."""
    # Tentativo 1: endpoint DotRez diretto
    r = requests.post(f"{BASE_DOTREZ}/auth/v1/token", headers=get_headers(), json={}, timeout=20)
    if r.status_code in (200, 201):
        data = r.json()
        token = data.get("data", {}).get("token") or data.get("token")
        if token:
            print("[OK] Token ottenuto via /auth/v1/token")
            return token

    # Tentativo 2: endpoint website anonymousToken
    r2 = requests.post(ANON_TOKEN_URL, headers=get_headers(), json={}, timeout=20)
    if r2.status_code in (200, 201):
        data = r2.json()
        token = data.get("data", {}).get("token") or data.get("token")
        if token:
            print("[OK] Token ottenuto via anonymousToken")
            return token

    raise RuntimeError(f"Impossibile ottenere token. R1={r.status_code} {r.text[:200]} | R2={r2.status_code} {r2.text[:200]}")


def search_availability(token, origin, dest, flight_date):
    """Chiama /nsk/v4/availability/search/simple per ottenere i voli e i campi sold."""
    url = f"{BASE_DOTREZ}/nsk/v4/availability/search/simple"
    payload = {
        "origin": origin,
        "destination": dest,
        "beginDate": flight_date,
        "passengers": {"types": [{"type": "ADT", "count": 1}]},
        "codes": {"currencyCode": "EUR"},
        "taxesAndFees": 2,
    }
    r = requests.post(url, headers=get_headers(token), json=payload, timeout=25)
    if r.status_code != 200:
        print(f"[WARN] Availability {origin}-{dest} {flight_date}: HTTP {r.status_code} -> {r.text[:200]}")
        return None
    return r.json()


def extract_flights(avail_json):
    """Estrae numero volo, STD, capacity, sold e journeyKey dal JSON Navitaire."""
    found = []

    def walk(node, parent_journey_key=None):
        if isinstance(node, dict):
            jkey = node.get("journeyKey") or parent_journey_key
            # Cerca nodi con dati di inventario Navitaire (sold / capacity / lid)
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
    """True se il volo parte tra 2h 30m e 3h 45m da adesso (finestra check-in)."""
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
    """Simula la selezione volo (sellTrip) e legge la seatMap per contare i checked-in."""
    if not journey_key:
        return None
    try:
        # 1. Sell trip temporaneo in sessione anonima
        sell_url = f"{BASE_DOTREZ}/v2/graph/sellTrip"
        requests.post(
            sell_url,
            headers=get_headers(token),
            json={"keys": [{"journeyKey": journey_key}], "passengers": {"types": [{"type": "ADT", "count": 1}]}},
            timeout=20,
        )
        # 2. Recupera seatMaps
        sm_url = f"{BASE_DOTREZ}/v2/graph/bookingData_bundlesAvailability_ssrsAvailability_seatMaps"
        r = requests.get(sm_url, headers=get_headers(token), timeout=25)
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
    """Apre il Foglio Google e impagina intestazioni, colori e filtri se è vuoto."""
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
        # Impaginazione: barra intestazione blu scuro, testo bianco grassetto, prima riga bloccata e filtro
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
    token = get_navitaire_token()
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
                # Se la struttura JSON è diversa, stampa un estratto per tarare subito il parser
                print(f"[DEBUG] Risposta ricevuta per {route} {fdate} ma 0 campi 'sold' trovati. Anteprima JSON:")
                print(json.dumps(avail)[:1200])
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
