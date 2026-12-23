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
LIVE_TAB = "Checkin_XZ_Live_QSR"
SNAPSHOT_TAB = "Checkin_XZ_Snapshot_QSR"
CHANGELOG_TAB = "Changelog_Live_XZ"
ALERT_EMAIL = "unrealuke2757@gmail.com"

DOTREZ_BASE = "https://booking.aeroitalia.com/api/nsk"
TOKEN_URL = f"{DOTREZ_BASE}/v1/token"
CHECKIN_ENDPOINTS = [
    f"{DOTREZ_BASE}/v1/checkin/stations",
    f"{DOTREZ_BASE}/v1/resources/checkin/stations",
    f"{DOTREZ_BASE}/v1/checkin/configuration",
    f"{DOTREZ_BASE}/v1/checkin/airports",
]

BASE_HEADERS = {
    "accept": "application/json, text/plain, */*",
    "accept-language": "it-IT,it;q=0.9,en-US;q=0.8,en;q=0.7",
    "content-type": "application/json",
    "origin": "https://booking.aeroitalia.com",
    "referer": "https://booking.aeroitalia.com/",
}


def log(msg):
    print(msg, flush=True)


def make_session(token=None):
    sess = cffi_requests.Session(impersonate="chrome131")
    sess.headers.update(BASE_HEADERS)
    if token:
        sess.headers["authorization"] = f"Bearer {token}"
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


def is_cloudflare_403(resp):
    return resp.status_code == 403 and "Just a moment" in (resp.text or "")


def get_dotrez_token():
    log("=== 1. AUTENTICAZIONE ANONIMA DOTREZ (CHECK-IN XZ) ===")
    sess = make_session()
    r = sess.post(TOKEN_URL, json={}, timeout=20, verify=False)
    log(f"   POST {TOKEN_URL} -> HTTP {r.status_code} (verify=False)")

    if is_cloudflare_403(r):
        log("   [INFO] Cloudflare 403 ('Just a moment...') sull'IP corrente: uscita pulita.")
        return None

    if r.status_code not in (200, 201):
        raise RuntimeError(f"Errore token DotRez: HTTP {r.status_code} - {r.text[:200]}")

    body = r.json()
    token = (body.get("data") or {}).get("token") or body.get("token")
    if not token:
        raise RuntimeError("Token non trovato nella risposta DotRez.")
    log("   [OK] Token DotRez acquisito.")
    return token


def fetch_checkin_qsr_status(sess):
    log("\n=== 2. CONTROLLO STATO CHECK-IN SU SALERNO (QSR) ===")
    qsr_entries = []
    active_endpoint = None

    for url in CHECKIN_ENDPOINTS:
        try:
            r = sess.get(url, timeout=20, verify=False)
            log(f"   GET {url} -> HTTP {r.status_code}")
            if r.status_code == 200:
                active_endpoint = url
                payload = r.json()

                def walk(node):
                    if isinstance(node, dict):
                        text_blob = json.dumps(node, ensure_ascii=False).upper()
                        if "QSR" in text_blob:
                            code = str(
                                node.get("stationCode")
                                or node.get("code")
                                or node.get("airportCode")
                                or "QSR"
                            ).upper()
                            if code == "QSR" or len(text_blob) < 600:
                                qsr_entries.append(json.dumps(node, ensure_ascii=False))
                        for v in node.values():
                            walk(v)
                    elif isinstance(node, list):
                        for item in node:
                            walk(item)

                walk(payload)
                break
        except Exception as e:
            log(f"   [WARN] Errore su {url}: {e}")

    if active_endpoint is None:
        log("   [INFO] Nessun endpoint dedicato check-in ha risposto HTTP 200.")
        return "ENDPOINT_NON_ESPOSTO", []

    if qsr_entries:
        log(f"   [OK] Trovati {len(qsr_entries)} record QSR su {active_endpoint}.")
        return "ABILITATO / PRESENTE", qsr_entries

    log("   [INFO] QSR non presente tra le stazioni check-in attive.")
    return "NON_ABILITATO", []


CHECKIN_IT = {
    "ABILITATO / PRESENTE": "check-in online ATTIVO per Salerno",
    "NON_ABILITATO": "check-in online NON attivo per Salerno",
    "ENDPOINT_NON_ESPOSTO": "non verificabile: il sito Aeroitalia non pubblica questa informazione",
    "ASSENTE": "nessuna lettura precedente",
}


def checkin_mail(ts_str, changes):
    stato = next((c for c in changes if c[2] == "QSR"), None)
    if stato:
        a, b = (CHECKIN_IT.get(v, v) for v in stato[3:5])
        testa, righe = b, [f"Prima: {a}", f"Ora: {b}"]
    else:
        testa = "dettagli aggiornati"
        righe = ["Lo stato del check-in non cambia: sono cambiati solo i dati interni di Aeroitalia su Salerno."]
    corpo = ["Check-in Aeroitalia da Salerno", f"Controllo del {ts_str}", ""] + [f"  • {r}" for r in righe]
    corpo += ["", "Dettaglio tecnico:"] + [f"  [{c[1]}] {c[2]}: {c[3]} -> {c[4]}" for c in changes]
    return f"[ALERT CHECK-IN XZ QSR] {testa} · {ts_str}", "\n".join(corpo)


def send_gmail_alert(ts_str, changes):
    if not changes:
        log("[INFO] Nessuna variazione check-in XZ QSR: nessuna mail inviata.")
        return

    app_password = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    if not app_password:
        log("[WARN] GMAIL_APP_PASSWORD non impostata.")
        return

    subject, body = checkin_mail(ts_str, changes)

    msg = MIMEMultipart()
    msg["From"] = ALERT_EMAIL
    msg["To"] = ALERT_EMAIL
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain", "utf-8"))

    try:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=15) as server:
            server.starttls()
            server.login(ALERT_EMAIL, app_password)
            server.send_message(msg)
        log(f"[OK] Mail inviata a {ALERT_EMAIL}.")
    except Exception as e:
        log(f"[WARN] Errore invio mail Gmail: {e}")


def record_cf_skip(spreadsheet, ts_str):
    if spreadsheet is None:
        return
    try:
        ws_chg = spreadsheet.worksheet(CHANGELOG_TAB)
    except gspread.WorksheetNotFound:
        ws_chg = spreadsheet.add_worksheet(title=CHANGELOG_TAB, rows=1000, cols=5)
    existing = ws_chg.get_all_values()
    if not existing:
        ws_chg.append_row(["Timestamp", "Tipo", "Target", "Prima", "Dopo"])
    ws_chg.append_row(
        [ts_str, "CF_403_SKIP", "XZ_CHECKIN", "-", "SKIP_CLEAN"],
        value_input_option="USER_ENTERED",
    )


def update_sheets_and_diff(spreadsheet, ts_str, qsr_status, qsr_entries):
    if spreadsheet is None:
        log("[INFO] GOOGLE_CREDENTIALS_JSON non impostato.")
        return []

    current_kv = {
        "XZ_CHECKIN|QSR": qsr_status,
        "XZ_CHECKIN|QSR_RECORDS": str(len(qsr_entries)),
    }

    try:
        ws_snap = spreadsheet.worksheet(SNAPSHOT_TAB)
    except gspread.WorksheetNotFound:
        ws_snap = spreadsheet.add_worksheet(title=SNAPSHOT_TAB, rows=200, cols=3)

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
                log(f"   [DIFF XZ-CI] [{tipo}] {target}: {old_v} -> {new_v}")

    send_gmail_alert(ts_str, changes)

    snap_mat = [["Chiave", "Valore", "Aggiornato"]] + [
        [k, current_kv[k], ts_str] for k in sorted(current_kv.keys())
    ]
    safe_ws_update(ws_snap, snap_mat, "C")

    try:
        ws_live = spreadsheet.worksheet(LIVE_TAB)
    except gspread.WorksheetNotFound:
        ws_live = spreadsheet.add_worksheet(title=LIVE_TAB, rows=200, cols=5)

    def pad5(row):
        r = list(row)
        while len(r) < 5:
            r.append("")
        return r[:5]

    mat = [
        pad5([f"MONITORAGGIO CHECK-IN AEROITALIA QSR (Ultimo check: {ts_str})"]),
        pad5(["1. STATO CHECK-IN QSR"]),
        pad5(["Scalo", "Stato", "Dettaglio"]),
        pad5([
            "QSR",
            qsr_status,
            qsr_entries[0][:300] if qsr_entries else "Nessun dettaglio esposto",
        ]),
        pad5([]),
        pad5(["2. ULTIME VARIAZIONI RILEVATE"]),
        pad5(["Timestamp", "Tipo", "Target", "Prima", "Dopo"]),
    ]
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
    log(f"[START] Monitoraggio Check-in Aeroitalia QSR ({ts_str})\n")
    spreadsheet = get_spreadsheet()

    token = get_dotrez_token()
    if not token:
        record_cf_skip(spreadsheet, ts_str)
        return

    sess = make_session(token)
    qsr_status, qsr_entries = fetch_checkin_qsr_status(sess)
    update_sheets_and_diff(spreadsheet, ts_str, qsr_status, qsr_entries)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc(file=sys.stdout)
        sys.exit(1)
