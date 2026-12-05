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

# Include sia gli aeroporti specifici sia i codici area/città (LON, PAR, MIL)
WATCH_TARGETS = [
    "MXP", "LIN", "MIL",
    "ORY", "CDG", "PAR",
    "LGW", "LTN", "STN", "SEN", "LON",
    "BSL", "GVA", "BER", "NCE", "LYS", "AMS", "BCN", "MAN", "BRS",
]

ROUTES_URL = "https://www.easyjet.com/api/routepricing/v3/routes"
AIRPORTS_FUNNEL_URL = "https://www.easyjet.com/funnel/api/query/search/airports"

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
    log("=== 1. WARM-UP SESSIONE EASYJET ===")
    try:
        r = sess.get("https://www.easyjet.com/it", timeout=20)
        log(f"   GET https://www.easyjet.com/it -> HTTP {r.status_code}")
    except Exception as e:
        log(f"   [WARN] Errore warm-up: {e}")


def fetch_easyjet_routes(sess):
    """Scarica /api/routepricing/v3/routes con date esatte startDate -> endDate."""
    log("\n=== 2. DATABASE ROTTE IN VENDITA (routepricing/v3/routes) ===")
    r = sess.get(ROUTES_URL, timeout=20)
    log(f"   GET {ROUTES_URL} -> HTTP {r.status_code}")
    if r.status_code != 200:
        raise RuntimeError(f"Errore {ROUTES_URL}: HTTP {r.status_code}")

    data = r.json()
    qsr_routes = {}

    def walk(node):
        if isinstance(node, dict):
            o = str(
                node.get("originIata") or node.get("OriginIata") or ""
            ).upper()
            d = str(
                node.get("destinationIata") or node.get("DestinationIata") or ""
            ).upper()
            if len(o) == 3 and len(d) == 3 and "QSR" in (o, d):
                sd = str(node.get("startDate") or "")[:10] or "N/D"
                ed = str(node.get("endDate") or "")[:10] or "N/D"
                qsr_routes[f"{o}-{d}"] = f"{sd} -> {ed}"
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(data)
    for rt, rng in sorted(qsr_routes.items()):
        log(f"   [ROUTE DB] {rt}: {rng}")
    return qsr_routes


def probe_funnel_airports(sess):
    """Scava in /funnel/api/query/search/airports per trovare QSR, LON, PAR e connessioni in bozza."""
    log("\n=== 3. SCAVO ANAGRAFICA & BOZZE (funnel/api/query/search/airports) ===")
    found_hits = {}

    for method in ("GET", "POST"):
        try:
            if method == "GET":
                r = sess.get(AIRPORTS_FUNNEL_URL, timeout=20)
            else:
                r = sess.post(AIRPORTS_FUNNEL_URL, json={}, timeout=20)
            log(f"   {method} {AIRPORTS_FUNNEL_URL} -> HTTP {r.status_code}")
            if r.status_code != 200:
                continue

            payload = r.json()

            def walk(node):
                if isinstance(node, dict):
                    code = str(
                        node.get("code")
                        or node.get("iata")
                        or node.get("iataCode")
                        or node.get("airportCode")
                        or ""
                    ).upper()
                    if code in ("QSR", "LON", "PAR", "MIL"):
                        found_hits[code] = node
                    for v in node.values():
                        walk(v)
                elif isinstance(node, list):
                    for item in node:
                        walk(item)

            walk(payload)
            if found_hits:
                for k, v in sorted(found_hits.items()):
                    snippet = json.dumps(v, ensure_ascii=False)[:400]
                    log(f"   [FUNNEL HIT] {k}: {snippet}")
                break
        except Exception as e:
            log(f"   [WARN] Errore {method} funnel/airports: {e}")

    if not found_hits:
        log("   Nessun nodo QSR/LON/PAR estratto direttamente da funnel/airports.")
    return found_hits


def probe_monthly_fares_forced(sess):
    """Sonda forzata su GetLowestMonthlyFares fino al 2027-12-31 anche per rotte NON ancora in routes."""
    log(f"\n=== 4. SONDA FORZATA BOZZE/TARIFFE MENSILI (QSR -> WATCHLIST fino al {SUMMER_END}) ===")
    monthly_hits = {}

    for dest in WATCH_TARGETS:
        rt = f"QSR-{dest}"
        url = (
            "https://www.easyjet.com/api/routepricing/v3/searchfares/GetLowestMonthlyFares"
            f"?originIata=QSR&destinationIata={dest}"
            f"&startDate={SUMMER_START}&endDate={SUMMER_END}&currency=EUR"
        )
        try:
            r = sess.get(url, timeout=15)
            if r.status_code == 200:
                body = r.json()
                months = []
                if isinstance(body, list):
                    for item in body:
                        if not isinstance(item, dict):
                            continue
                        yr = item.get("year") or item.get("Year")
                        mo = item.get("month") or item.get("Month")
                        pr = item.get("lowestFare") or item.get("LowestFare") or item.get("price")
                        if yr and mo:
                            months.append(f"{yr}-{int(mo):02d}({pr})")
                elif isinstance(body, dict) and body:
                    months.append(json.dumps(body, ensure_ascii=False)[:120])

                if months:
                    val = f"TROVATO ({len(months)} mesi: {', '.join(months[:6])})"
                    monthly_hits[rt] = val
                    log(f"   [!!! MONTHLY HIT !!!] {rt}: {val}")
                else:
                    monthly_hits[rt] = "VUOTO (HTTP 200, 0 mesi)"
            else:
                monthly_hits[rt] = f"HTTP_{r.status_code}"
        except Exception as e:
            monthly_hits[rt] = f"ERR_{type(e).__name__}"
        time.sleep(0.35)

    for rt, val in sorted(monthly_hits.items()):
        if not val.startswith("TROVATO"):
            log(f"   [PROBE] {rt}: {val}")
    return monthly_hits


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


def update_sheets_and_diff(spreadsheet, ts_str, qsr_routes, monthly_hits):
    if spreadsheet is None:
        log("[INFO] GOOGLE_CREDENTIALS_JSON non impostato.")
        return []

    current_kv = {}
    for rt, rng in sorted(qsr_routes.items()):
        current_kv[f"U2_ROUTE|{rt}"] = rng

    for dest in WATCH_TARGETS:
        out_ok = f"QSR-{dest}" in qsr_routes
        in_ok = f"{dest}-QSR" in qsr_routes
        if out_ok and in_ok:
            st = f"ATTIVA ({qsr_routes[f'QSR-{dest}']})"
        elif out_ok or in_ok:
            st = "PARZIALE"
        else:
            st = "NON_CARICATA"
        current_kv[f"U2_WATCH|QSR-{dest}"] = st

    for rt, val in sorted(monthly_hits.items()):
        if val.startswith("TROVATO"):
            current_kv[f"U2_MONTHLY|{rt}"] = val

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
        pad5([f"MONITORAGGIO EASYJET QSR - FORENSE FINO AL {SUMMER_END} (Ultimo check: {ts_str})"]),
        pad5(["1. ROTTE QSR IN VENDITA (START -> END)"]),
        pad5(["Rotta", "Finestra_Vendita"]),
    ]
    for rt, rng in sorted(qsr_routes.items()):
        mat.append(pad5([rt, rng]))

    mat.extend([
        pad5([]),
        pad5(["2. WATCHLIST SCALI & CODICI AREA (LON, PAR, MIL, LGW, BSL, GVA)"]),
        pad5(["Target", "Stato_Routes_DB", "Sonda_Mensile_S27"]),
    ])
    for dest in WATCH_TARGETS:
        rt = f"QSR-{dest}"
        mat.append(
            pad5([
                rt,
                current_kv.get(f"U2_WATCH|{rt}", "N/D"),
                monthly_hits.get(rt, "-"),
            ])
        )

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

    if safe_ws_update(ws_live, mat, "E"):
        log(f"[OK] Aggiornato '{LIVE_TAB}' ({len(changes)} variazioni).")
    return changes


def main():
    ts_str = datetime.now(ROME_TZ).strftime("%Y-%m-%d %H:%M")
    log(f"[START] Monitoraggio Forense easyJet QSR ({ts_str})\n")
    sess = make_session()
    spreadsheet = get_spreadsheet()

    warmup_session(sess)
    qsr_routes = fetch_easyjet_routes(sess)
    probe_funnel_airports(sess)
    monthly_hits = probe_monthly_fares_forced(sess)
    update_sheets_and_diff(spreadsheet, ts_str, qsr_routes, monthly_hits)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc(file=sys.stdout)
        sys.exit(1)
