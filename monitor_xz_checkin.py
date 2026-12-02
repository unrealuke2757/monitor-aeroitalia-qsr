import json
import os
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import gspread
import requests
from google.oauth2.service_account import Credentials
from requests.adapters import HTTPAdapter

ROME_TZ = ZoneInfo("Europe/Rome")
SUB_KEY = "67d318c9d50e453f93860a7600bcb910"
BASE_DOTREZ = "https://aeroitalia-gateway.azure-api.net/dotrezprod/api"
BASE_MOBILE = "https://aeroitalia-gateway.azure-api.net/mobileappprod-api/api"
ANON_TOKEN_URL = f"{BASE_MOBILE}/user/v1/website/anonymousToken"

SHEET_NAME = "Monitoraggio_Aeroitalia_QSR"
CHECKIN_TAB = "Checkin_Live_QSR"
SNAPSHOT_TAB = "Checkin_Snapshot_QSR"

INTERLINE_HUBS = {"DOH", "AUH", "ATL", "BOS", "DTW", "JFK", "MSP"}


def log(msg):
    print(msg, flush=True)


def make_session(token=None):
    sess = requests.Session()
    adapter = HTTPAdapter(pool_connections=12, pool_maxsize=12, max_retries=1)
    sess.mount("https://", adapter)
    headers = {
        "ocp-apim-subscription-key": SUB_KEY,
        "content-type": "application/json",
        "accept": "*/*",
        "user-agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "origin": "https://www.aeroitalia.com",
        "referer": "https://www.aeroitalia.com/",
    }
    if token:
        headers["authorization"] = token
    sess.headers.update(headers)
    return sess


def request_with_backoff(sess, method, url, **kwargs):
    """Esegue richieste con backoff automatico su 429 o 5xx per evitare rate-limit."""
    for attempt in range(3):
        try:
            r = sess.request(method, url, **kwargs)
            if r.status_code == 429 or r.status_code >= 500:
                wait = 2 * (attempt + 1)
                log(f"   [RETRY {attempt+1}] HTTP {r.status_code} su {url}, attendo {wait}s...")
                time.sleep(wait)
                continue
            return r
        except requests.RequestException as e:
            if attempt == 2:
                raise e
            time.sleep(2 * (attempt + 1))
    return None


def get_token(sess):
    for path in ("/nsk/v1/token", "/nsk/v2/token"):
        r = request_with_backoff(sess, "POST", f"{BASE_DOTREZ}{path}", json={}, timeout=20)
        if r is not None and r.status_code in (200, 201):
            d = r.json()
            tok = d.get("data", {}).get("token") or d.get("token")
            if tok:
                return tok

    r_anon = request_with_backoff(sess, "POST", ANON_TOKEN_URL, json={}, timeout=20)
    if r_anon is not None and r_anon.ok:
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


def get_spreadsheet():
    raw_creds = os.environ.get("GOOGLE_CREDENTIALS_JSON", "").strip()
    if not raw_creds:
        return None
    creds_json = json.loads(raw_creds)
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = Credentials.from_service_account_info(creds_json, scopes=scopes)
    return gspread.authorize(creds).open(SHEET_NAME)


def fetch_qsr_checkin_markets(sess):
    """Estrae tutte le rotte QSR dal DB markets con parametri check-in completi."""
    log("=== 1. CONTROLLO PARAMETRI CHECK-IN & MERCATI QSR ===")
    r = request_with_backoff(sess, "GET", f"{BASE_DOTREZ}/nsk/v2/resources/markets", timeout=15)
    raw = r.json() if (r is not None and r.status_code == 200) else {}
    items = raw.get("data") if isinstance(raw, dict) else raw

    qsr_markets = {}
    qsr_pairs = set()

    for it in items or []:
        if not isinstance(it, dict):
            continue
        o = str(it.get("locationCode") or "").upper()
        d = str(it.get("travelLocationCode") or "").upper()
        if len(o) != 3 or len(d) != 3:
            continue
        if o in INTERLINE_HUBS or d in INTERLINE_HUBS:
            continue
        if "QSR" not in (o, d):
            continue

        rt = f"{o}-{d}"
        qsr_pairs.add((o, d))
        inactive = bool(it.get("inActive"))
        eci_from = int(it.get("earliestCheckInFrom") or 0)
        eci_to = int(it.get("earliestCheckInTo") or 0)
        lci_from = int(it.get("latestCheckInFrom") or 0)
        lci_to = int(it.get("latestCheckInTo") or 0)
        tax = int(it.get("includesTaxesAndFees") or 0)

        stato = "BOZZA" if inactive else "ATTIVO"
        sig = f"{stato} | ECI={eci_from}/{eci_to} | LCI={lci_from}/{lci_to} | Tax={tax}"
        qsr_markets[rt] = sig
        log(f"   [QSR MKT] {rt}: {sig}")

    return qsr_markets, sorted(qsr_pairs)


def scan_qsr_checkin_window_flights(sess, qsr_pairs):
    """Controlla i voli QSR nei prossimi 3 giorni (finestra check-in attiva, incl. Sold Out)."""
    log("\n=== 2. CONTROLLO VOLI QSR IN FINESTRA CHECK-IN (OGGI + 2 GIORNI) ===")
    today = datetime.now(ROME_TZ).date()
    dates_window = [(today + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(3)]
    url = f"{BASE_DOTREZ}/nsk/v4/availability/search"

    def probe_day(o, d, dt):
        payload = {
            "criteria": [
                {
                    "stations": {
                        "originStationCodes": [o],
                        "destinationStationCodes": [d],
                    },
                    "dates": {"beginDate": dt},
                    "filters": {
                        "includeSoldOut": True,
                        "flightType": "NonStop",
                    },
                }
            ],
            "passengers": {"types": [{"type": "ADT", "count": 1}]},
            "codes": {"currencyCode": "EUR"},
            "taxesAndFees": 2,
        }
        try:
            r = request_with_backoff(sess, "POST", url, json=payload, timeout=10)
            if r is None or r.status_code != 200 or '"designator"' not in r.text:
                return None

            flights_found = []
            seen = set()

            def walk(node, ctx):
                if isinstance(node, dict):
                    legs = node.get("legs")
                    if isinstance(legs, list) and len(legs) > 1:
                        return
                    nc = dict(ctx)
                    des = node.get("designator")
                    if isinstance(des, dict):
                        if des.get("origin"):
                            nc["orig"] = str(des["origin"]).upper()
                        if des.get("destination"):
                            nc["dest"] = str(des["destination"]).upper()
                        if des.get("departure"):
                            nc["std"] = des["departure"][11:16]
                        if des.get("arrival"):
                            nc["sta"] = des["arrival"][11:16]
                    ident = node.get("identifier")
                    if isinstance(ident, dict) and ident.get("identifier"):
                        cc = str(ident.get("carrierCode") or "").upper()
                        nc["cc"] = cc
                        nc["fn"] = f"{cc}{ident['identifier']}"

                    if (
                        nc.get("cc") == "XZ"
                        and nc.get("orig") == o
                        and nc.get("dest") == d
                        and nc.get("std")
                    ):
                        label = f"{nc['fn']} ({nc['std']}->{nc.get('sta', '')})"
                        if label not in seen:
                            seen.add(label)
                            flights_found.append(label)
                    for v in node.values():
                        walk(v, nc)
                elif isinstance(node, list):
                    for item in node:
                        walk(item, ctx)

            walk(r.json(), {})
            if flights_found:
                return (f"{o}-{d}|{dt}", ", ".join(sorted(flights_found)))
        except Exception:
            pass
        return None

    tasks = [(o, d, dt) for (o, d) in qsr_pairs for dt in dates_window]
    active_flights = {}

    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = [ex.submit(probe_day, o, d, dt) for (o, d, dt) in tasks]
        for fut in as_completed(futs):
            res = fut.result()
            if res:
                active_flights[res[0]] = res[1]
                log(f"   [VOLO CHECK-IN] {res[0]} -> {res[1]}")

    return active_flights, dates_window


def update_sheets_and_diff(spreadsheet, ts_str, qsr_markets, active_flights, dates_window):
    if spreadsheet is None:
        log("[INFO] GOOGLE_CREDENTIALS_JSON non impostato.")
        return []

    current_kv = {}
    for rt, sig in qsr_markets.items():
        current_kv[f"MKT_CI|{rt}"] = sig
    for k, val in active_flights.items():
        current_kv[f"FLT_CI|{k}"] = val

    try:
        ws_snap = spreadsheet.worksheet(SNAPSHOT_TAB)
    except gspread.WorksheetNotFound:
        ws_snap = spreadsheet.add_worksheet(title=SNAPSHOT_TAB, rows=500, cols=3)

    prev_rows = ws_snap.get_all_values()
    prev_kv = {r[0]: r[1] for r in prev_rows[1:] if len(r) >= 2 and r[0]}

    changes = []
    if prev_kv:
        for k in sorted(set(prev_kv.keys()) | set(current_kv.keys())):
            old_v = prev_kv.get(k, "ASSENTE")
            new_v = current_kv.get(k, "RIMOSSO")
            if old_v != new_v:
                tipo, target = k.split("|", 1)
                changes.append([ts_str, tipo, target, old_v, new_v])
                log(f"   [DIFF] [{tipo}] {target}: {old_v} -> {new_v}")

    snap_mat = [["Chiave", "Valore", "Aggiornato"]] + [
        [k, current_kv[k], ts_str] for k in sorted(current_kv.keys())
    ]
    ws_snap.clear()
    ws_snap.update(values=snap_mat, range_name=f"A1:C{len(snap_mat)}", value_input_option="USER_ENTERED")

    try:
        ws_live = spreadsheet.worksheet(CHECKIN_TAB)
    except gspread.WorksheetNotFound:
        ws_live = spreadsheet.add_worksheet(title=CHECKIN_TAB, rows=500, cols=5)

    def pad5(row):
        r = list(row)
        while len(r) < 5:
            r.append("")
        return r[:5]

    mat = [
        pad5([f"MONITORAGGIO CHECK-IN QSR (Ultimo controllo: {ts_str})"]),
        pad5(["1. STATO MERCATI & PARAMETRI CHECK-IN QSR"]),
        pad5(["Rotta", "Configurazione_CheckIn_DB"]),
    ]
    for rt in sorted(qsr_markets.keys()):
        mat.append(pad5([rt, qsr_markets[rt]]))

    mat.extend([
        pad5([]),
        pad5([f"2. VOLI QSR IN FINESTRA CHECK-IN ({dates_window[0]} -> {dates_window[-1]})"]),
        pad5(["Rotta_Data", "Voli_Rilevati"]),
    ])
    if active_flights:
        for k in sorted(active_flights.keys()):
            mat.append(pad5([k, active_flights[k]]))
    else:
        mat.append(pad5(["Nessun volo QSR rilevato nei prossimi 3 giorni", "-"]))

    mat.extend([
        pad5([]),
        pad5(["3. ULTIME VARIAZIONI RILEVATE"]),
        pad5(["Timestamp", "Tipo", "Target", "Prima", "Dopo"]),
    ])
    if changes:
        for ch in changes:
            mat.append(pad5(ch))
    else:
        mat.append(pad5([ts_str, "CHECK", "Nessuna variazione", "-", "-"]))

    ws_live.clear()
    ws_live.update(values=mat, range_name=f"A1:E{len(mat)}", value_input_option="USER_ENTERED")
    log(f"[OK] Aggiornato '{CHECKIN_TAB}' ({len(changes)} variazioni).")
    return changes


def main():
    ts_str = datetime.now(ROME_TZ).strftime("%Y-%m-%d %H:%M")
    sess = make_session()
    token = get_token(sess)
    sess.headers.update({"authorization": token})
    log(f"[OK] Token ottenuto ({ts_str})\n")

    spreadsheet = get_spreadsheet()
    qsr_markets, qsr_pairs = fetch_qsr_checkin_markets(sess)
    active_flights, dates_window = scan_qsr_checkin_window_flights(sess, qsr_pairs)
    update_sheets_and_diff(spreadsheet, ts_str, qsr_markets, active_flights, dates_window)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc(file=sys.stdout)
        sys.exit(1)
