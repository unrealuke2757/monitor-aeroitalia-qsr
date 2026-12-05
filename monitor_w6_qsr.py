import json
import os
import re
import smtplib
import sys
import time
import traceback
from datetime import date, datetime, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from zoneinfo import ZoneInfo

import gspread
from curl_cffi import requests as cffi_requests
from google.oauth2.service_account import Credentials

ROME_TZ = ZoneInfo("Europe/Rome")

SHEET_NAME = "Monitoraggio_Aeroitalia_QSR"
LIVE_TAB = "WizzAir_Live_QSR"
SNAPSHOT_TAB = "WizzAir_Snapshot_QSR"
ALERT_EMAIL = "unrealuke2757@gmail.com"

SUMMER_START = date(2027, 3, 28)
SUMMER_END = date(2027, 10, 30)

HEADERS = {
    "accept": "application/json, text/plain, */*",
    "accept-language": "it-IT,it;q=0.9,en-US;q=0.8,en;q=0.7",
    "content-type": "application/json;charset=UTF-8",
    "origin": "https://www.wizzair.com",
    "referer": "https://www.wizzair.com/it-it",
}


def log(msg):
    print(msg, flush=True)


def make_session():
    sess = cffi_requests.Session(impersonate="chrome124")
    sess.headers.update(HEADERS)
    return sess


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


def safe_ws_update(ws, mat, col_end_letter):
    for attempt in range(3):
        try:
            ws.clear()
            if len(mat) > ws.row_count:
                ws.add_rows(len(mat) - ws.row_count + 50)
            ws.update(
                values=mat,
                range_name=f"A1:{col_end_letter}{len(mat)}",
                value_input_option="USER_ENTERED",
            )
            return True
        except Exception as e:
            wait = 3 * (attempt + 1)
            log(f"   [WARN Sheets retry {attempt + 1}/3] {e} — attendo {wait}s...")
            time.sleep(wait)
    log(f"   [ERRORE] Impossibile aggiornare '{ws.title}' dopo 3 tentativi.")
    return False


def discover_api_base(sess):
    log("=== 1. RILEVAMENTO VERSIONE API WIZZ AIR ===")
    for url in ("https://www.wizzair.com/it-it", "https://www.wizzair.com/en-gb"):
        try:
            r = sess.get(url, timeout=20)
            log(f"   GET {url} -> HTTP {r.status_code}")
            if r.status_code == 200:
                m = re.search(r"https://be\.wizzair\.com/[0-9.]+/Api", r.text)
                if m:
                    api_base = m.group(0)
                    log(f"   [OK] API base rilevata: {api_base}")
                    return api_base
        except Exception as e:
            log(f"   [WARN] Errore su {url}: {e}")

    raise RuntimeError(
        "Impossibile rilevare apiUrl da wizzair.com (possibile blocco Akamai sugli IP GitHub)."
    )


def fetch_wizz_qsr_routes(sess, api_base):
    log("\n=== 2. SCARICAMENTO MAPPA ROTTE WIZZ AIR (QSR) ===")
    url = f"{api_base}/asset/map?languageCode=it-it"
    r = sess.get(url, timeout=20)
    log(f"   GET {url} -> HTTP {r.status_code}")
    if r.status_code != 200:
        raise RuntimeError(f"Errore asset/map: HTTP {r.status_code}")

    data = r.json()
    cities = data.get("cities") if isinstance(data, dict) else []
    qsr_routes = set()
    qsr_present = False

    for city in cities or []:
        if not isinstance(city, dict):
            continue
        orig = str(city.get("iata") or "").upper()
        if orig == "QSR":
            qsr_present = True
        for conn in city.get("connections") or []:
            if not isinstance(conn, dict):
                continue
            dest = str(conn.get("iata") or "").upper()
            if len(orig) == 3 and len(dest) == 3 and "QSR" in (orig, dest):
                qsr_routes.add((orig, dest))

    sorted_routes = sorted(qsr_routes)
    log(f"   Stazione QSR in anagrafica: {'SI' if qsr_present else 'NO'}")
    log(f"   Rotte QSR trovate ({len(sorted_routes)}): {[f'{o}-{d}' for o, d in sorted_routes]}")
    return qsr_present, sorted_routes


def date_chunks(d_start, d_end, step_days=40):
    cur = d_start
    while cur <= d_end:
        nxt = min(cur + timedelta(days=step_days), d_end)
        yield cur.strftime("%Y-%m-%d"), nxt.strftime("%Y-%m-%d")
        cur = nxt + timedelta(days=1)


def fetch_summer27_timetables(sess, api_base, qsr_routes):
    log(f"\n=== 3. CONTROLLO CALENDARIO SUMMER 2027 ({SUMMER_START} -> {SUMMER_END}) ===")
    url = f"{api_base}/search/timetable"
    schedule_summary = {}
    first_dates = {}

    for o, d in qsr_routes:
        rt = f"{o}-{d}"
        found_dates = set()
        blocked = False

        for c_from, c_to in date_chunks(SUMMER_START, SUMMER_END, step_days=40):
            payload = {
                "flightList": [
                    {
                        "departureStation": o,
                        "arrivalStation": d,
                        "from": c_from,
                        "to": c_to,
                    }
                ],
                "priceType": "regular",
                "adultCount": 1,
                "childCount": 0,
                "infantCount": 0,
            }
            try:
                r = sess.post(url, json=payload, timeout=20)
                if r.status_code == 200:
                    body = r.json()
                    for flt in body.get("outboundFlights") or []:
                        if not isinstance(flt, dict):
                            continue
                        dep = str(flt.get("departureDate") or "")[:10]
                        if dep:
                            found_dates.add(dep)
                elif r.status_code in (403, 429):
                    log(f"   [WARN] Blocco HTTP {r.status_code} su {rt} ({c_from}->{c_to})")
                    blocked = True
                    break
            except Exception as e:
                log(f"   [WARN] Errore su {rt} ({c_from}->{c_to}): {e}")
            time.sleep(0.5)

        sorted_dts = sorted(found_dates)
        if sorted_dts:
            val = f"APERTO S27 ({len(sorted_dts)} gg: {sorted_dts[0]} -> {sorted_dts[-1]})"
            first_dates[rt] = sorted_dts[0]
        elif blocked:
            val = "BLOCCATO_WAF (HTTP 403/429)"
        else:
            val = "CHIUSO (0 voli Summer 2027)"

        schedule_summary[rt] = val
        log(f"   [W6] {rt}: {val}")

    return schedule_summary, first_dates


def probe_search_details(sess, api_base, first_dates):
    """Testa search/search sulla prima data disponibile di ogni rotta QSR per estrarre volo, orari, prezzo e posti residui in tariffa."""
    log("\n=== 4. SONDA DETTAGLI VOLO & POSTI TARIFFA (search/search) ===")
    url = f"{api_base}/search/search"
    details = {}

    for rt, dt in sorted(first_dates.items()):
        o, d = rt.split("-")
        payload = {
            "isFlightChange": False,
            "flightList": [
                {
                    "departureStation": o,
                    "arrivalStation": d,
                    "departureDate": dt,
                }
            ],
            "adultCount": 1,
            "childCount": 0,
            "infantCount": 0,
            "wdc": False,
        }
        try:
            r = sess.post(url, json=payload, timeout=20)
            if r.status_code != 200:
                msg = f"HTTP_{r.status_code} (bloccato o rifiutato)"
                details[rt] = msg
                log(f"   [SEARCH] {rt} ({dt}): {msg}")
                time.sleep(1.0)
                continue

            body = r.json()
            flights = body.get("outboundFlights") or []
            if not flights:
                details[rt] = f"{dt}: nessun volo in search/search"
                log(f"   [SEARCH] {rt} ({dt}): nessun volo restituito")
                continue

            flt = flights[0]
            carrier = flt.get("carrierCode") or "W6"
            fnum = flt.get("flightNumber") or "?"
            std = str(flt.get("departureDateTime") or "")[11:16]
            sta = str(flt.get("arrivalDateTime") or "")[11:16]

            fares = flt.get("fares") or []
            price_str = "N/D"
            seats_str = "N/D"
            if fares:
                f0 = fares[0]
                bp = f0.get("basePrice") or f0.get("fullBasePrice") or {}
                amt = bp.get("amount")
                cur = bp.get("currencyCode") or "EUR"
                if amt is not None:
                    price_str = f"{amt} {cur}"
                avail = f0.get("availableCount")
                if avail is not None:
                    seats_str = f"bucket_avail={avail}"

            info = f"{dt} | {carrier}{fnum} ({std}->{sta}) | min {price_str} | {seats_str}"
            details[rt] = info
            log(f"   [SEARCH OK] {rt}: {info}")
        except Exception as e:
            details[rt] = f"ERR_{type(e).__name__}"
            log(f"   [SEARCH ERR] {rt}: {e}")
        time.sleep(1.0)

    return details


def send_gmail_alert(ts_str, changes):
    if not changes:
        log("[INFO] Nessuna variazione Wizz Air QSR: nessuna mail inviata.")
        return

    app_password = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    if not app_password:
        log("[WARN] GMAIL_APP_PASSWORD non impostata nei Secrets di GitHub.")
        return

    subject = f"[ALERT WIZZ AIR QSR] {len(changes)} variazioni rilevate - {ts_str}"
    lines = [
        f"Rilevate {len(changes)} variazioni Wizz Air su Salerno (QSR) alle {ts_str}:",
        "",
    ]
    for _, tipo, target, old_v, new_v in changes:
        lines.append(f"- [{tipo}] {target}: {old_v} -> {new_v}")

    msg = MIMEMultipart()
    msg["From"] = ALERT_EMAIL
    msg["To"] = ALERT_EMAIL
    msg["Subject"] = subject
    msg.attach(MIMEText("\n".join(lines), "plain", "utf-8"))

    try:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=15) as server:
            server.starttls()
            server.login(ALERT_EMAIL, app_password)
            server.send_message(msg)
        log(f"[OK] Mail inviata a {ALERT_EMAIL}.")
    except Exception as e:
        log(f"[WARN] Errore invio mail Gmail: {e}")


def update_sheets_and_diff(
    spreadsheet, ts_str, qsr_present, qsr_routes, schedule_summary, search_details
):
    if spreadsheet is None:
        log("[INFO] GOOGLE_CREDENTIALS_JSON non impostato.")
        return []

    current_kv = {"W6_STN|QSR": "PRESENTE" if qsr_present else "ASSENTE"}
    for o, d in qsr_routes:
        rt = f"{o}-{d}"
        current_kv[f"W6_ROUTE|{rt}"] = "PRESENTE"
        current_kv[f"W6_S27|{rt}"] = schedule_summary.get(rt, "N/D")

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
                log(f"   [DIFF W6] [{tipo}] {target}: {old_v} -> {new_v}")

    send_gmail_alert(ts_str, changes)

    snap_mat = [["Chiave", "Valore", "Aggiornato"]] + [
        [k, current_kv[k], ts_str] for k in sorted(current_kv.keys())
    ]
    safe_ws_update(ws_snap, snap_mat, "C")

    try:
        ws_live = spreadsheet.worksheet(LIVE_TAB)
    except gspread.WorksheetNotFound:
        ws_live = spreadsheet.add_worksheet(title=LIVE_TAB, rows=500, cols=5)

    def pad5(row):
        r = list(row)
        while len(r) < 5:
            r.append("")
        return r[:5]

    mat = [
        pad5([f"MONITORAGGIO WIZZ AIR QSR - SUMMER 2027 (Ultimo check: {ts_str})"]),
        pad5(["1. ROTTE QSR, STATO SUMMER 2027 & DETTAGLIO VOLO"]),
        pad5(["Rotta", "Stato_Summer_2027", "Dettaglio_Prima_Data"]),
    ]
    if qsr_routes:
        for o, d in qsr_routes:
            rt = f"{o}-{d}"
            mat.append(
                pad5([
                    rt,
                    schedule_summary.get(rt, "N/D"),
                    search_details.get(rt, "-"),
                ])
            )
    else:
        mat.append(pad5(["Nessuna rotta QSR presente in asset/map", "-", "-"]))

    mat.extend([
        pad5([]),
        pad5(["2. ULTIME VARIAZIONI RILEVATE"]),
        pad5(["Timestamp", "Tipo", "Target", "Prima", "Dopo"]),
    ])
    if changes:
        for ch in changes:
            mat.append(pad5(ch))
    else:
        mat.append(pad5([ts_str, "CHECK", "Nessuna variazione", "-", "-"]))

    if safe_ws_update(ws_live, mat, "E"):
        log(f"[OK] Aggiornato '{LIVE_TAB}' ({len(changes)} variazioni).")
    return changes


def main():
    ts_str = datetime.now(ROME_TZ).strftime("%Y-%m-%d %H:%M")
    log(f"[START] Monitoraggio Wizz Air QSR ({ts_str})\n")
    sess = make_session()
    spreadsheet = get_spreadsheet()

    api_base = discover_api_base(sess)
    qsr_present, qsr_routes = fetch_wizz_qsr_routes(sess, api_base)
    schedule_summary, first_dates = fetch_summer27_timetables(sess, api_base, qsr_routes)
    search_details = probe_search_details(sess, api_base, first_dates)
    update_sheets_and_diff(
        spreadsheet, ts_str, qsr_present, qsr_routes, schedule_summary, search_details
    )


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc(file=sys.stdout)
        sys.exit(1)
