import json
import os
import smtplib
import sys
import time
import traceback
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from zoneinfo import ZoneInfo

import gspread
from curl_cffi import requests as cffi_requests
from google.oauth2.service_account import Credentials

ROME_TZ = ZoneInfo("Europe/Rome")

SHEET_NAME = "Monitoraggio_Aeroitalia_QSR"
LIVE_TAB = "EasyJet_Live_QSR"
SNAPSHOT_TAB = "EasyJet_Snapshot_QSR"
ALERT_EMAIL = "unrealuke2757@gmail.com"

SUMMER_START = "2027-03-28"
SUMMER_END = "2027-12-31"

ROUTES_ENDPOINTS = [
    "https://www.easyjet.com/ejcms/cache15m/api/routes/get/",
    "https://www.easyjet.com/api/routepricing/v3/routes",
]

HEADERS = {
    "accept": "application/json, text/plain, */*",
    "accept-language": "it-IT,it;q=0.9,en-US;q=0.8,en;q=0.7",
    "origin": "https://www.easyjet.com",
    "referer": "https://www.easyjet.com/it",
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


def warmup_session(sess):
    """Apre la homepage per raccogliere i cookie Akamai prima di chiamare le API."""
    log("=== 1. WARM-UP SESSIONE EASYJET ===")
    try:
        r = sess.get("https://www.easyjet.com/it", timeout=20)
        log(f"   GET https://www.easyjet.com/it -> HTTP {r.status_code}")
    except Exception as e:
        log(f"   [WARN] Errore warm-up: {e}")


def fetch_easyjet_qsr_routes(sess):
    """Scarica l'elenco rotte easyJet e isola tutte le coppie da/per QSR."""
    log("\n=== 2. SCARICAMENTO ROTTE EASYJET (QSR) ===")
    data = None
    used_url = None

    for url in ROUTES_ENDPOINTS:
        try:
            r = sess.get(url, timeout=20)
            log(f"   GET {url} -> HTTP {r.status_code}")
            if r.status_code == 200:
                data = r.json()
                used_url = url
                break
        except Exception as e:
            log(f"   [WARN] Errore su {url}: {e}")

    if data is None:
        raise RuntimeError(
            "Impossibile leggere le rotte easyJet (possibile blocco Akamai 403 o cambio endpoint)."
        )

    qsr_routes = set()

    def walk(node):
        if isinstance(node, dict):
            o = str(
                node.get("OriginIata")
                or node.get("originIata")
                or node.get("origin")
                or node.get("Origin")
                or ""
            ).upper()
            d = str(
                node.get("DestinationIata")
                or node.get("destinationIata")
                or node.get("destination")
                or node.get("Destination")
                or ""
            ).upper()
            if len(o) == 3 and len(d) == 3 and "QSR" in (o, d):
                qsr_routes.add((o, d))
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(data)
    sorted_routes = sorted(qsr_routes)
    log(f"   Fonte usata: {used_url}")
    log(f"   Rotte QSR trovate ({len(sorted_routes)}): {[f'{o}-{d}' for o, d in sorted_routes]}")
    return sorted_routes


def extract_dates_and_min_price(payload):
    """Estrae date Summer 2027 e prezzo minimo dai payload easyJet."""
    dates = set()
    min_price = None

    def walk(node):
        nonlocal min_price
        if isinstance(node, str):
            s = node[:10]
            if len(s) == 10 and s[4] == "-" and s[7] == "-" and s[:4].isdigit():
                if SUMMER_START <= s <= SUMMER_END:
                    dates.add(s)
        elif isinstance(node, dict):
            dep = str(
                node.get("FlightDate")
                or node.get("flightDate")
                or node.get("Date")
                or node.get("date")
                or ""
            )[:10]
            price = (
                node.get("LowestFare")
                or node.get("lowestFare")
                or node.get("Price")
                or node.get("price")
            )
            if dep and SUMMER_START <= dep <= SUMMER_END:
                dates.add(dep)
                if isinstance(price, (int, float)) and price > 0:
                    if min_price is None or price < min_price[0]:
                        min_price = (float(price), dep)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(payload)
    return sorted(dates), min_price


def fetch_summer27_schedule(sess, qsr_routes):
    """Interroga le date operative Summer 2027 per ogni rotta QSR trovata."""
    log(f"\n=== 3. CONTROLLO CALENDARIO SUMMER 2027 ({SUMMER_START} -> {SUMMER_END}) ===")
    schedule_summary = {}
    min_price_summary = {}

    for o, d in qsr_routes:
        rt = f"{o}-{d}"
        candidate_urls = [
            f"https://www.easyjet.com/api/routepricing/v3/searchfares/GetLowestDailyFares?OriginIata={o}&DestinationIata={d}&StartDate={SUMMER_START}&EndDate={SUMMER_END}&Currency=EUR",
            f"https://www.easyjet.com/ejcms/cache15m/api/routedates/get/?originIata={o}&destinationIata={d}",
        ]
        found_dates = []
        min_price = None
        status_note = "NON_DISPONIBILE"

        for url in candidate_urls:
            try:
                r = sess.get(url, timeout=20)
                if r.status_code == 200:
                    found_dates, min_price = extract_dates_and_min_price(r.json())
                    status_note = "OK"
                    break
                else:
                    status_note = f"HTTP_{r.status_code}"
            except Exception as e:
                status_note = f"ERR_{type(e).__name__}"

        if found_dates:
            val = f"APERTO S27 ({len(found_dates)} gg: {found_dates[0]} -> {found_dates[-1]})"
        elif status_note == "OK":
            val = "CHIUSO (0 voli Summer 2027)"
        else:
            val = f"DA_VERIFICARE ({status_note})"

        p_str = f"{min_price[0]:.2f} EUR ({min_price[1]})" if min_price else "N/D"
        schedule_summary[rt] = val
        min_price_summary[rt] = p_str
        log(f"   [U2] {rt}: {val} | Min: {p_str}")
        time.sleep(0.8)

    return schedule_summary, min_price_summary


def send_gmail_alert(ts_str, changes):
    if not changes:
        log("[INFO] Nessuna variazione easyJet QSR: nessuna mail inviata.")
        return

    app_password = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    if not app_password:
        log("[WARN] GMAIL_APP_PASSWORD non impostata nei Secrets di GitHub.")
        return

    subject = f"[ALERT EASYJET QSR] {len(changes)} variazioni rilevate - {ts_str}"
    lines = [
        f"Rilevate {len(changes)} variazioni easyJet su Salerno (QSR) alle {ts_str}:",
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
    spreadsheet, ts_str, qsr_routes, schedule_summary, min_price_summary
):
    if spreadsheet is None:
        log("[INFO] GOOGLE_CREDENTIALS_JSON non impostato.")
        return []

    current_kv = {}
    if qsr_routes:
        for o, d in qsr_routes:
            rt = f"{o}-{d}"
            current_kv[f"U2_ROUTE|{rt}"] = "PRESENTE"
            current_kv[f"U2_S27|{rt}"] = schedule_summary.get(rt, "N/D")
    else:
        current_kv["U2_ROUTE|STATO_GENERALE"] = "NESSUNA_ROTTA_QSR"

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
                log(f"   [DIFF U2] [{tipo}] {target}: {old_v} -> {new_v}")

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
        pad5([f"MONITORAGGIO EASYJET QSR - SUMMER 2027 (Ultimo check: {ts_str})"]),
        pad5(["1. ROTTE QSR, STATO SUMMER 2027 & PREZZO MINIMO"]),
        pad5(["Rotta", "Stato_Summer_2027", "Prezzo_Minimo_S27"]),
    ]
    if qsr_routes:
        for o, d in qsr_routes:
            rt = f"{o}-{d}"
            mat.append(
                pad5([
                    rt,
                    schedule_summary.get(rt, "N/D"),
                    min_price_summary.get(rt, "N/D"),
                ])
            )
    else:
        mat.append(pad5(["Nessuna rotta QSR trovata", "-", "-"]))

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
    log(f"[START] Monitoraggio easyJet QSR ({ts_str})\n")
    sess = make_session()
    spreadsheet = get_spreadsheet()

    warmup_session(sess)
    qsr_routes = fetch_easyjet_qsr_routes(sess)
    schedule_summary, min_price_summary = fetch_summer27_schedule(sess, qsr_routes)
    update_sheets_and_diff(
        spreadsheet, ts_str, qsr_routes, schedule_summary, min_price_summary
    )


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc(file=sys.stdout)
        sys.exit(1)
