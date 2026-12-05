import json
import os
import smtplib
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from zoneinfo import ZoneInfo

import gspread
from curl_cffi import requests as cffi_requests
from google.oauth2.service_account import Credentials

ROME_TZ = ZoneInfo("Europe/Rome")

SHEET_NAME = "Monitoraggio_Aeroitalia_QSR"
TRACCE_TAB = "Tracce_Caricamento_XZ"
CHANGELOG_TAB = "Changelog_Live_XZ"
SNAPSHOT_TAB = "Snapshot_Stato_XZ"
ALERT_EMAIL = "unrealuke2757@gmail.com"

SUMMER_START = date(2027, 3, 28)
SUMMER_END = date(2027, 10, 30)

DOTREZ_BASE = "https://booking.aeroitalia.com/api/nsk"
TOKEN_URL = f"{DOTREZ_BASE}/v1/token"
STATIONS_URL = f"{DOTREZ_BASE}/v1/resources/stations"
MARKETS_URL = f"{DOTREZ_BASE}/v1/resources/markets"
AVAIL_URL = f"{DOTREZ_BASE}/v4/availability/search/simple"

WATCH_STATIONS = sorted({
    "QSR", "SJJ", "NCE", "MRS", "LYS", "PAR", "ORY", "CDG", "BVA", "NTE",
    "BOD", "TLS", "LIL", "SXB", "MXP", "BGY", "LIN", "FCO", "CIA", "NAP",
    "CTA", "PMO", "TPS", "CIY", "OLB", "CAG", "AHO", "BRI", "BDS", "BLQ",
    "FLR", "PSA", "VCE", "TSF", "VRN", "TRN", "GOA", "AOI", "PSR", "SUF",
    "REG", "PEG", "CUF", "BCN", "MAD", "PMI", "IBZ", "VLC", "AGP", "SVQ",
    "LGW", "STN", "LTN", "LHR", "BRU", "CRL", "AMS", "BER", "MUC", "FRA",
    "VIE", "ZRH", "GVA", "BSL", "PRG", "BUD", "OTP", "BCM", "TIA", "ATH",
})

BASE_HEADERS = {
    "accept": "application/json, text/plain, */*",
    "accept-language": "it-IT,it;q=0.9,en-US;q=0.8,en;q=0.7",
    "content-type": "application/json",
    "origin": "https://booking.aeroitalia.com",
    "referer": "https://booking.aeroitalia.com/",
}


def log(msg):
    print(msg, flush=True)


def get_proxies():
    proxy_url = os.environ.get("XZ_PROXY_URL", "").strip()
    if not proxy_url:
        return None
    return {"http": proxy_url, "https": proxy_url}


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


def get_dotrez_token():
    log("=== 1. AUTENTICAZIONE ANONIMA DOTREZ (AEROITALIA) ===")
    sess = make_session()
    proxies = get_proxies()
    if proxies:
        log("   [INFO] Uso proxy configurato tramite XZ_PROXY_URL.")
    r = sess.post(TOKEN_URL, json={}, timeout=20, verify=False, proxies=proxies)
    log(f"   POST {TOKEN_URL} -> HTTP {r.status_code} (verify=False)")

    if r.status_code == 403 and "Just a moment" in r.text:
        log("   [BLOCCO CF 403] Cloudflare ha bloccato l'IP del runner con challenge JS.")
        return None

    if r.status_code not in (200, 201):
        raise RuntimeError(f"Impossibile ottenere token DotRez: HTTP {r.status_code} - {r.text[:200]}")

    body = r.json()
    token = (body.get("data") or {}).get("token") or body.get("token")
    if not token:
        raise RuntimeError("Token non trovato nella risposta DotRez.")
    log("   [OK] Token DotRez acquisito.")
    return token


def fetch_stations_and_markets(sess):
    log("\n=== 2. SCANSIONE ANAGRAFICA STAZIONI & MERCATI ===")
    proxies = get_proxies()
    r_stn = sess.get(STATIONS_URL, timeout=20, verify=False, proxies=proxies)
    log(f"   GET {STATIONS_URL} -> HTTP {r_stn.status_code}")
    stations_raw = (r_stn.json().get("data") or {}).get("values") if r_stn.status_code == 200 else []
    if not isinstance(stations_raw, list):
        stations_raw = r_stn.json().get("data") or [] if r_stn.status_code == 200 else []

    all_stations = {}
    for st in stations_raw:
        if not isinstance(st, dict):
            continue
        code = str(st.get("stationCode") or st.get("code") or "").upper()
        if len(code) == 3:
            all_stations[code] = st

    r_mkt = sess.get(MARKETS_URL, timeout=20, verify=False, proxies=proxies)
    log(f"   GET {MARKETS_URL} -> HTTP {r_mkt.status_code}")
    markets_raw = (r_mkt.json().get("data") or {}).get("values") if r_mkt.status_code == 200 else []
    if not isinstance(markets_raw, list):
        markets_raw = r_mkt.json().get("data") or [] if r_mkt.status_code == 200 else []

    active_stations_in_markets = set()
    qsr_markets = set()
    for m in markets_raw:
        if not isinstance(m, dict):
            continue
        o = str(m.get("origin") or m.get("locationCode") or "").upper()
        d = str(m.get("destination") or m.get("travelLocationCode") or "").upper()
        if len(o) == 3 and len(d) == 3:
            active_stations_in_markets.add(o)
            active_stations_in_markets.add(d)
            if "QSR" in (o, d):
                qsr_markets.add((o, d))

    radar_status = {}
    for code in WATCH_STATIONS:
        if code in active_stations_in_markets:
            st_label = "ATTIVA"
        elif code in all_stations:
            st_label = "BOZZA"
        else:
            st_label = "ASSENTE"
        radar_status[code] = st_label

    bozze = [c for c, s in radar_status.items() if s == "BOZZA"]
    attive = [c for c, s in radar_status.items() if s == "ATTIVA"]
    log(f"   Stazioni radar ATTIVE ({len(attive)}): {attive}")
    log(f"   Stazioni radar in BOZZA ({len(bozze)}): {bozze}")
    log(f"   Mercati QSR attivi ({len(qsr_markets)}): {sorted([f'{o}-{d}' for o, d in qsr_markets])}")
    return radar_status, sorted(qsr_markets)


def iter_dates(d_start, d_end):
    cur = d_start
    while cur <= d_end:
        yield cur.strftime("%Y-%m-%d")
        cur += timedelta(days=1)


def scan_qsr_summer27_lid0(token, qsr_markets):
    log(f"\n=== 3. SCANSIONE GIORNALIERA SUMMER 2027 QSR (LID=0 INCLUSI: {SUMMER_START} -> {SUMMER_END}) ===")
    if not qsr_markets:
        log("   Nessun mercato QSR presente in DotRez.")
        return {}, []

    all_days = list(iter_dates(SUMMER_START, SUMMER_END))
    proxies = get_proxies()
    summary = {}
    tracce_rows = []

    def probe_day(o, d, dt_str):
        payload = {
            "origin": o,
            "destination": d,
            "beginDate": dt_str,
            "passengers": {"types": [{"type": "ADT", "count": 1}]},
            "codes": {"currency": "EUR"},
            "filters": {
                "includeSoldOut": True,
                "fareTypes": ["R"],
            },
        }
        try:
            sess = make_session(token)
            r = sess.post(AVAIL_URL, json=payload, timeout=15, verify=False, proxies=proxies)
            if r.status_code != 200:
                return None
            data = r.json().get("data") or {}
            results = data.get("results") or []
            day_flights = []
            for res in results:
                for trip in res.get("trips") or []:
                    for j_list in (trip.get("journeysAvailableByMarket") or {}).values():
                        for j in j_list or []:
                            des = j.get("designator") or {}
                            std = str(des.get("departure") or "")[11:16]
                            sta = str(des.get("arrival") or "")[11:16]
                            segs = j.get("segments") or []
                            fnum = ""
                            if segs:
                                ident = segs[0].get("identifier") or {}
                                fnum = f"{ident.get('carrierCode', 'XZ')}{ident.get('identifier', '')}"
                            fares = j.get("fares") or []
                            is_lid0 = len(fares) == 0
                            day_flights.append({
                                "date": dt_str,
                                "route": f"{o}-{d}",
                                "flight": fnum,
                                "std": std,
                                "sta": sta,
                                "lid0": is_lid0,
                            })
            return day_flights if day_flights else None
        except Exception:
            return None

    for o, d in qsr_markets:
        rt = f"{o}-{d}"
        open_dates = []
        lid0_dates = []
        with ThreadPoolExecutor(max_workers=10) as ex:
            futs = [ex.submit(probe_day, o, d, dt) for dt in all_days]
            for fut in as_completed(futs):
                res = fut.result()
                if res:
                    for flt in res:
                        if flt["lid0"]:
                            lid0_dates.append(flt["date"])
                        else:
                            open_dates.append(flt["date"])
                        tracce_rows.append([
                            flt["route"],
                            flt["date"],
                            flt["flight"],
                            f"{flt['std']}->{flt['sta']}",
                            "LID=0 (CHIUSO/BOZZA)" if flt["lid0"] else "IN VENDITA",
                        ])

        open_u = sorted(set(open_dates))
        lid0_u = sorted(set(lid0_dates))
        if open_u or lid0_u:
            parts = []
            if open_u:
                parts.append(f"VENDITA: {len(open_u)}gg ({open_u[0]}->{open_u[-1]})")
            if lid0_u:
                parts.append(f"LID=0: {len(lid0_u)}gg ({lid0_u[0]}->{lid0_u[-1]})")
            summary[rt] = " | ".join(parts)
        else:
            summary[rt] = "CHIUSO (0 voli S27)"
        log(f"   [XZ] {rt}: {summary[rt]}")

    tracce_rows.sort(key=lambda r: (r[0], r[1], r[2]))
    return summary, tracce_rows


def send_gmail_alert(ts_str, changes):
    if not changes:
        log("[INFO] Nessuna variazione Aeroitalia: nessuna mail inviata.")
        return

    alert_changes = []
    for row in changes:
        _, tipo, target, old_v, new_v = row
        tipo_u = str(tipo).upper()
        old_u = str(old_v).upper()
        new_u = str(new_v).upper()

        is_station_transition = (
            any(tag in tipo_u for tag in ("STN", "STATION", "WATCH", "RADAR"))
            or "BOZZA" in old_u
            or "BOZZA" in new_u
            or "ATTIVA" in old_u
            or "ATTIVA" in new_u
        )
        is_qsr_change = "QSR" in str(target).upper() or "QSR" in tipo_u

        if is_station_transition or is_qsr_change:
            alert_changes.append(row)

    if not alert_changes:
        log("[INFO] Nessuna variazione rilevante (QSR o BOZZA/ATTIVA): nessuna mail inviata.")
        return

    app_password = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    if not app_password:
        log("[WARN] GMAIL_APP_PASSWORD non impostata nei Secrets di GitHub.")
        return

    has_activation = any(
        "BOZZA" in str(r[3]).upper() and "ATTIVA" in str(r[4]).upper()
        for r in alert_changes
    )
    prefix = "[!!! ATTIVAZIONE AEROITALIA !!!]" if has_activation else "[ALERT AEROITALIA QSR]"
    subject = f"{prefix} {len(alert_changes)} variazioni rilevate - {ts_str}"

    lines = [
        f"Rilevate {len(alert_changes)} variazioni Aeroitalia alle {ts_str}:",
        "",
    ]
    for _, tipo, target, old_v, new_v in alert_changes:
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
        log(f"[OK] Mail inviata a {ALERT_EMAIL} ({len(alert_changes)} variazioni).")
    except Exception as e:
        log(f"[WARN] Errore invio mail Gmail: {e}")


def record_blocked_status(spreadsheet, ts_str):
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
        [ts_str, "STATUS_XZ", "DOTREZ_TOKEN", "OK", "BLOCKED_CF_403"],
        value_input_option="USER_ENTERED",
    )
    log(f"[OK] Registrato stato BLOCKED_CF_403 su '{CHANGELOG_TAB}'.")


def update_sheets_and_diff(spreadsheet, ts_str, radar_status, qsr_summary, tracce_rows):
    if spreadsheet is None:
        log("[INFO] GOOGLE_CREDENTIALS_JSON non impostato.")
        return []

    current_kv = {}
    for code, st in sorted(radar_status.items()):
        current_kv[f"XZ_RADAR|{code}"] = st
    for rt, val in sorted(qsr_summary.items()):
        current_kv[f"XZ_QSR|{rt}"] = val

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
                log(f"   [DIFF XZ] [{tipo}] {target}: {old_v} -> {new_v}")

    send_gmail_alert(ts_str, changes)

    snap_mat = [["Chiave", "Valore", "Aggiornato"]] + [
        [k, current_kv[k], ts_str] for k in sorted(current_kv.keys())
    ]
    safe_ws_update(ws_snap, snap_mat, "C")

    try:
        ws_chg = spreadsheet.worksheet(CHANGELOG_TAB)
    except gspread.WorksheetNotFound:
        ws_chg = spreadsheet.add_worksheet(title=CHANGELOG_TAB, rows=1000, cols=5)

    if changes:
        existing = ws_chg.get_all_values()
        if not existing:
            ws_chg.append_row(["Timestamp", "Tipo", "Target", "Prima", "Dopo"])
        ws_chg.append_rows(changes, value_input_option="USER_ENTERED")
        log(f"[OK] Aggiunte {len(changes)} righe a '{CHANGELOG_TAB}'.")

    try:
        ws_tr = spreadsheet.worksheet(TRACCE_TAB)
    except gspread.WorksheetNotFound:
        ws_tr = spreadsheet.add_worksheet(title=TRACCE_TAB, rows=2000, cols=5)

    tr_mat = [
        [f"TRACCE CARICAMENTO AEROITALIA QSR S27 (Ultimo check: {ts_str})", "", "", "", ""],
        ["Rotta", "Data", "Volo", "Orario", "Stato_LID"],
    ]
    if tracce_rows:
        tr_mat.extend(tracce_rows)
    else:
        tr_mat.append(["Nessun volo Summer 2027 rilevato su QSR", "-", "-", "-", "-"])

    if safe_ws_update(ws_tr, tr_mat, "E"):
        log(f"[OK] Aggiornato '{TRACCE_TAB}' ({len(tracce_rows)} voli tracciati).")
    return changes


def main():
    ts_str = datetime.now(ROME_TZ).strftime("%Y-%m-%d %H:%M")
    log(f"[START] Deep Forensic Aeroitalia QSR ({ts_str})\n")
    spreadsheet = get_spreadsheet()

    token = get_dotrez_token()
    if not token:
        record_blocked_status(spreadsheet, ts_str)
        return

    sess = make_session(token)
    radar_status, qsr_markets = fetch_stations_and_markets(sess)
    qsr_summary, tracce_rows = scan_qsr_summer27_lid0(token, qsr_markets)
    update_sheets_and_diff(spreadsheet, ts_str, radar_status, qsr_summary, tracce_rows)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc(file=sys.stdout)
        sys.exit(1)
