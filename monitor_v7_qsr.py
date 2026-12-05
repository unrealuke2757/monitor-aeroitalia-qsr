import json
import os
import smtplib
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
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

# Basi e scali principali Volotea (Italia, Francia, Spagna, Grecia, Europa)
VOLOTEA_CANDIDATES = sorted({
    # Italia
    "VRN", "VCE", "OLB", "CAG", "AHO", "CTA", "PMO", "GOA", "TRN",
    "FLR", "BLQ", "BRI", "BDS", "NAP", "FCO", "BGY", "MXP", "LIN",
    "AOI", "PSR", "SUF", "TPS", "CIY", "LMP", "PNL",
    # Francia
    "NTE", "BOD", "TLS", "MRS", "LYS", "SXB", "LIL", "NCE", "LDE",
    "BES", "BIA", "AJA", "FSC", "CLY", "MPL", "PUF", "RNS", "EAP",
    # Spagna & Portogallo
    "BIO", "OVD", "BCN", "MAD", "AGP", "SVQ", "VLC", "ALC", "IBZ",
    "PMI", "MAH", "TFS", "LPA", "ACE", "FUE", "SCQ", "ZAZ", "OPO",
    "LIS", "FAO",
    # Grecia & Europa
    "ATH", "JMK", "JTR", "CFU", "HER", "RHO", "ZTH", "CHQ", "KGS",
    "SKG", "PRG", "VIE", "STR", "HAM", "BER", "MUC", "BRU", "LUX",
    "LGW", "STN", "DBV", "SPU", "SJJ", "MLA",
})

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


def extract_dates_from_payload(payload):
    """Estrae tutte le date YYYY-MM-DD dal file _schedule.json di Volotea."""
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
    all_dates = sorted(dates)
    s27_dates = [d for d in all_dates if SUMMER_START <= d <= SUMMER_END]
    return all_dates, s27_dates


def sanity_check_cdn(sess):
    """Verifica su GOA-NAP che la CDN Volotea risponda regolarmente."""
    url = "https://json.volotea.com/dist/schedule/GOA-NAP_schedule.json?v=1"
    r = sess.get(url, timeout=15)
    if r.status_code != 200:
        raise RuntimeError(f"Sanity check fallito su GOA-NAP: HTTP {r.status_code}")
    all_d, s27_d = extract_dates_from_payload(r.json())
    log(
        f"[OK] Sanity check CDN Volotea (GOA-NAP): HTTP 200 | "
        f"{len(all_d)} date totali ({len(s27_d)} in Summer 2027)"
    )


def scan_qsr_cdn_schedules():
    """Sonda in parallelo tutti i file {O}-{D}_schedule.json per QSR (andata e ritorno)."""
    pairs = []
    for dest in VOLOTEA_CANDIDATES:
        pairs.append(("QSR", dest))
        pairs.append((dest, "QSR"))

    log(
        f"\n=== RADAR CDN VOLOTEA SU QSR "
        f"({len(VOLOTEA_CANDIDATES)} scali -> {len(pairs)} tratte A/R) ==="
    )

    def probe_pair(o, d):
        url = f"https://json.volotea.com/dist/schedule/{o}-{d}_schedule.json?v=1"
        try:
            sess = make_session()
            r = sess.get(url, timeout=12)
            if r.status_code == 200:
                all_d, s27_d = extract_dates_from_payload(r.json())
                return (f"{o}-{d}", all_d, s27_d)
        except Exception:
            pass
        return None

    found = {}
    with ThreadPoolExecutor(max_workers=15) as ex:
        futs = [ex.submit(probe_pair, o, d) for (o, d) in pairs]
        for fut in as_completed(futs):
            res = fut.result()
            if res:
                rt, all_d, s27_d = res
                if s27_d:
                    summary = (
                        f"APERTO S27 ({len(s27_d)} gg: {s27_d[0]} -> {s27_d[-1]} | "
                        f"tot {len(all_d)} gg)"
                    )
                elif all_d:
                    summary = f"FILE PRESENTE ({len(all_d)} gg: {all_d[0]} -> {all_d[-1]}, 0 in S27)"
                else:
                    summary = "FILE PRESENTE (0 date)"
                found[rt] = summary
                log(f"   [!!! V7 QSR TROVATO !!!] {rt}: {summary}")

    if not found:
        log("   Nessun file _schedule.json attivo rilevato per QSR.")
    return found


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


def update_sheets_and_diff(spreadsheet, ts_str, found_qsr):
    if spreadsheet is None:
        log("[INFO] GOOGLE_CREDENTIALS_JSON non impostato.")
        return []

    current_kv = {}
    if found_qsr:
        for rt, val in sorted(found_qsr.items()):
            current_kv[f"V7_QSR|{rt}"] = val
    else:
        current_kv["V7_QSR|STATO_GENERALE"] = "NESSUNA_ROTTA_QSR_SU_CDN"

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
        pad5([f"MONITORAGGIO VOLOTEA QSR - RADAR CDN (Ultimo check: {ts_str})"]),
        pad5(["1. ROTTE QSR RILEVATE SU CDN VOLOTEA"]),
        pad5(["Rotta", "Stato_Operativo"]),
    ]
    if found_qsr:
        for rt, val in sorted(found_qsr.items()):
            mat.append(pad5([rt, val]))
    else:
        mat.append(pad5(["Nessuna rotta QSR caricata sulla CDN", f"Scali sondati: {len(VOLOTEA_CANDIDATES)} A/R"]))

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

    sanity_check_cdn(sess)
    found_qsr = scan_qsr_cdn_schedules()
    update_sheets_and_diff(spreadsheet, ts_str, found_qsr)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc(file=sys.stdout)
        sys.exit(1)
