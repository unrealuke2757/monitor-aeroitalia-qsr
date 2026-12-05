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
LIVE_TAB = "Volotea_Live_QSR"
SNAPSHOT_TAB = "Volotea_Snapshot_QSR"
ALERT_EMAIL = "unrealuke2757@gmail.com"

SUMMER_START = "2027-03-28"
SUMMER_END = "2027-10-30"

ROUTES_ENDPOINTS = [
    "https://json.volotea.com/dist/routes/routes.json",
    "https://www.volotea.com/api/v1/routes",
]

HEADERS = {
    "accept": "application/json, text/plain, */*",
    "accept-language": "it-IT,it;q=0.9,en-US;q=0.8,en;q=0.7",
    "origin": "https://www.volotea.com",
    "referer": "https://www.volotea.com/it/",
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


def fetch_volotea_qsr_routes(sess):
    """Scarica l'anagrafica rotte Volotea e isola tutte le coppie da/per QSR."""
    log("=== 1. SCARICAMENTO ROTTE VOLOTEA (QSR) ===")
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
            "Impossibile leggere le rotte Volotea (possibile blocco WAF o cambio endpoint)."
        )

    qsr_routes = set()

    # Gestisce sia formato dict {"QSR": ["VRN", ...]} sia lista di oggetti
    if isinstance(data, dict):
        if "QSR" in data and isinstance(data["QSR"], list):
            for dest in data["QSR"]:
                code = (
                    dest.get("code") or dest.get("iata") or dest.get("destination")
                    if isinstance(dest, dict)
                    else str(dest)
                )
                if code and len(code) == 3:
                    qsr_routes.add(("QSR", code.upper()))
        for orig, dests in data.items():
            if not isinstance(orig, str) or len(orig) != 3 or not isinstance(dests, list):
                continue
            for dest in dests:
                code = (
                    dest.get("code") or dest.get("iata") or dest.get("destination")
                    if isinstance(dest, dict)
                    else str(dest)
                )
                if code and code.upper() == "QSR":
                    qsr_routes.add((orig.upper(), "QSR"))
    elif isinstance(data, list):
        for item in data:
            if not isinstance(item, dict):
                continue
            o = str(
                item.get("origin")
                or item.get("departureStation")
                or item.get("from")
                or ""
            ).upper()
            d = str(
                item.get("destination")
                or item.get("arrivalStation")
                or item.get("to")
                or ""
            ).upper()
            if len(o) == 3 and len(d) == 3 and "QSR" in (o, d):
                qsr_routes.add((o, d))

    sorted_routes = sorted(qsr_routes)
    log(f"   Fonte usata: {used_url}")
    log(f"   Rotte QSR trovate ({len(sorted_routes)}): {[f'{o}-{d}' for o, d in sorted_routes]}")
    return sorted_routes


def extract_dates_from_payload(payload):
    """Estrae tutte le date YYYY-MM-DD presenti in una risposta calendario Volotea."""
    dates = set()

    def walk(node):
        if isinstance(node, str):
            s = node[:10]
            if len(s) == 10 and s[4] == "-" and s[7] == "-" and s[:4].isdigit():
                dates.add(s)
        elif isinstance(node, dict):
            for k, v in node.items():
                if isinstance(k, str) and len(k) == 10 and k[4] == "-" and k[7] == "-":
                    dates.add(k)
                walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(payload)
    return sorted(d for d in dates if SUMMER_START <= d <= SUMMER_END)


def fetch_summer27_schedule(sess, qsr_routes):
    """Controlla le date operative Summer 2027 per ogni rotta QSR trovata."""
    log(f"\n=== 2. CONTROLLO CALENDARIO SUMMER 2027 ({SUMMER_START} -> {SUMMER_END}) ===")
    schedule_summary = {}

    for o, d in qsr_routes:
        rt = f"{o}-{d}"
        candidate_urls = [
            f"https://json.volotea.com/dist/flight-dates/{o}-{d}.json",
            f"https://api.volotea.com/api/v1/flights/dates?origin={o}&destination={d}&from={SUMMER_START}&to={SUMMER_END}",
        ]
        found_dates = []
        status_note = "NON_DISPONIBILE"

        for url in candidate_urls:
            try:
                r = sess.get(url, timeout=15)
                if r.status_code == 200:
                    found_dates = extract_dates_from_payload(r.json())
                    status_note = "OK"
                    break
                else:
                    status_note = f"HTTP_{r.status_code}"
            except Exception as e:
                status_note = f"ERR_{type(e).__name__}"

        if found_dates:
            val = f"APERTO ({len(found_dates)} gg: {found_dates[0]} -> {found_dates[-1]})"
        elif status_note == "OK":
            val = "CHIUSO (0 voli Summer 2027)"
        else:
            val = f"DA_VERIFICARE ({status_note})"

        schedule_summary[rt] = val
        log(f"   [V7] {rt}: {val}")
        time.sleep(0.5)

    return schedule_summary


def send_gmail_alert(ts_str, changes):
    if not changes:
        log("[INFO] Nessuna variazione Volotea QSR: nessuna mail inviata.")
        return

    app_password = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    if not app_password:
        log("[WARN] GMAIL_APP_PASSWORD non impostata nei Secrets di GitHub.")
        return

    subject = f"[ALERT VOLOTEA QSR] {len(changes)} variazioni rilevate - {ts_str}"
    lines = [
        f"Rilevate {len(changes)} variazioni Volotea su Salerno (QSR) alle {ts_str}:",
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


def update_sheets_and_diff(spreadsheet, ts_str, qsr_routes, schedule_summary):
    if spreadsheet is None:
        log("[INFO] GOOGLE_CREDENTIALS_JSON non impostato.")
        return []

    current_kv = {}
    for o, d in qsr_routes:
        rt = f"{o}-{d}"
        current_kv[f"V7_ROUTE|{rt}"] = "PRESENTE"
        current_kv[f"V7_S27|{rt}"] = schedule_summary.get(rt, "N/D")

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
                log(f"   [DIFF V7] [{tipo}] {target}: {old_v} -> {new_v}")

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
        pad5([f"MONITORAGGIO VOLOTEA QSR - SUMMER 2027 (Ultimo check: {ts_str})"]),
        pad5(["1. ROTTE QSR & STATO SUMMER 2027"]),
        pad5(["Rotta", "Stato_Summer_2027"]),
    ]
    for o, d in qsr_routes:
        rt = f"{o}-{d}"
        mat.append(pad5([rt, schedule_summary.get(rt, "N/D")]))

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
    log(f"[START] Monitoraggio Volotea QSR ({ts_str})\n")
    sess = make_session()
    spreadsheet = get_spreadsheet()

    qsr_routes = fetch_volotea_qsr_routes(sess)
    schedule_summary = fetch_summer27_schedule(sess, qsr_routes)
    update_sheets_and_diff(spreadsheet, ts_str, qsr_routes, schedule_summary)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc(file=sys.stdout)
        sys.exit(1)
