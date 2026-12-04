import json
import os
import smtplib
import sys
import time
import traceback
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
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
TRACE_TAB = "Tracce_Caricamento_XZ"
CHANGELOG_TAB = "Changelog_Live_XZ"
STATE_TAB = "Snapshot_Stato_XZ"

ALERT_EMAIL = "unrealuke2757@gmail.com"
MAX_CHANGELOG_EVENTS = 300

INTERLINE_HUBS = {
    "DOH", "AUH", "ATL", "BOS", "DTW", "JFK", "MSP",
}

WATCH_STATIONS = {
    "QSR", "MAD", "PRG", "ATH", "OTP", "BBU", "BCM",
    "STN", "LGW", "LHR", "LTN", "SEN", "LCY", "BCN",
    "IBZ", "PMI", "JMK", "JTR", "BRQ", "RLG", "LUZ",
    "TBS", "MLA", "BGY", "FOG", "GOA", "LIN", "MXP",
    "TRN", "TRS", "FCO", "CTA", "OLB", "CAG", "PMO",
    "AHO", "CIY", "LYS", "CFU", "AOK", "VCE", "BLQ",
    "FLR", "BRI", "BDS", "SUF", "TPS", "VRN",
    "SJJ", "NCE", "MRS",
}


def log(msg):
    print(msg, flush=True)


def make_session(token=None):
    sess = requests.Session()
    adapter = HTTPAdapter(pool_connections=24, pool_maxsize=24, max_retries=1)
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


def get_token(sess):
    for path in ("/nsk/v1/token", "/nsk/v2/token"):
        r = sess.post(f"{BASE_DOTREZ}{path}", json={}, timeout=20)
        if r.status_code in (200, 201):
            d = r.json()
            tok = d.get("data", {}).get("token") or d.get("token")
            if tok:
                return tok

    r_anon = sess.post(ANON_TOKEN_URL, json={}, timeout=20)
    if r_anon.ok:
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


def safe_ws_update(ws, mat, col_end_letter):
    """Scrive su Google Sheets con retry automatico in caso di errori 500/503/429."""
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
    log(f"   [ERRORE] Impossibile aggiornare la scheda '{ws.title}' dopo 3 tentativi.")
    return False


def extract_xz_flight_labels(resp_json, o, d):
    """Estrae numero volo e orari STD->STA per voli diretti XZ dal payload /search."""
    found = []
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
                lbl = f"{nc['fn']} ({nc['std']}->{nc.get('sta', '')})"
                if lbl not in seen:
                    seen.add(lbl)
                    found.append(lbl)
            for v in node.values():
                walk(v, nc)
        elif isinstance(node, list):
            for item in node:
                walk(item, ctx)

    walk(resp_json, {})
    return sorted(found)


def analyze_markets_and_duplicates(sess):
    log("=== 1. AUDIT COMPLETO MARKETS & DUPLICATI DB ===")
    r = sess.get(f"{BASE_DOTREZ}/nsk/v2/resources/markets", timeout=15)
    raw = r.json() if r.status_code == 200 else {}
    items = raw.get("data") if isinstance(raw, dict) else raw

    by_pair = defaultdict(list)
    all_db_pairs = set()

    for it in items or []:
        if not isinstance(it, dict):
            continue
        o = str(it.get("locationCode") or "").upper()
        d = str(it.get("travelLocationCode") or "").upper()
        if len(o) != 3 or len(d) != 3:
            continue
        if o in INTERLINE_HUBS or d in INTERLINE_HUBS:
            continue

        all_db_pairs.add((o, d))
        all_db_pairs.add((d, o))

        inactive = bool(it.get("inActive"))
        eci = int(it.get("earliestCheckInFrom") or 0)
        lci = int(it.get("latestCheckInFrom") or 0)
        tax = int(it.get("includesTaxesAndFees") or 0)
        by_pair[f"{o}-{d}"].append({
            "inActive": inactive,
            "eci": eci,
            "lci": lci,
            "tax": tax,
            "sig": f"inActive={inactive} | ECI={eci} | LCI={lci} | Tax={tax}",
        })

    market_state_map = {}
    qsr_sig_map = {}
    duplicates_rows = []
    dcs_configured_drafts = []
    qsr_db_rows = []

    for route in sorted(by_pair.keys()):
        recs = by_pair[route]
        states = sorted({("BOZZA" if x["inActive"] else "ATTIVO") for x in recs})
        combined_state = "+".join(states)
        market_state_map[route] = combined_state

        if route.startswith("QSR-") or route.endswith("-QSR"):
            qsr_sig_map[route] = " // ".join(x["sig"] for x in recs)

        if len(recs) > 1 or len(states) > 1:
            sigs = " // ".join(x["sig"] for x in recs)
            duplicates_rows.append([route, str(len(recs)), combined_state, sigs])

        for x in recs:
            if x["inActive"] and x["lci"] > 0:
                dcs_configured_drafts.append([route, "BOZZA_CON_DCS", x["sig"]])
            if route.startswith("QSR-") or route.endswith("-QSR"):
                qsr_db_rows.append([
                    "Markets_DB",
                    route,
                    "BOZZA" if x["inActive"] else "ATTIVO",
                    x["sig"],
                ])

    log(
        f"Totale coppie uniche (no interline): {len(by_pair)} | "
        f"Coppie simmetriche A/R: {len(all_db_pairs)}"
    )
    return (
        market_state_map,
        qsr_sig_map,
        duplicates_rows,
        dcs_configured_drafts,
        qsr_db_rows,
        sorted(all_db_pairs),
    )


def analyze_stations_and_searchmask(sess):
    log("\n=== 2. STATIONS WATCH, STAZIONI ATTIVE & SEARCHMASK ===")
    station_state_map = {}
    active_stations_all = set()

    r_st = sess.get(f"{BASE_DOTREZ}/nsk/v1/resources/stations", timeout=15)
    if r_st.status_code == 200:
        raw = r_st.json()
        items = raw.get("data") if isinstance(raw, dict) else raw
        for it in items or []:
            if not isinstance(it, dict):
                continue
            c = str(it.get("stationCode") or "").upper()
            if len(c) != 3 or c in INTERLINE_HUBS:
                continue
            inactive = bool(it.get("inActive"))
            if not inactive:
                active_stations_all.add(c)
            if c in WATCH_STATIONS:
                st_lbl = "BOZZA" if inactive else "ATTIVA"
                curr = str(it.get("currencyCode") or "")
                name = str(it.get("shortName") or "")
                station_state_map[c] = f"{st_lbl} ({name}, {curr})"

    r_sm = sess.post(
        f"{BASE_MOBILE}/ClientConfigurations/v2/searchMask", json={}, timeout=15
    )
    qsr_sm_dests = []
    if r_sm.status_code == 200:
        raw_sm = r_sm.json()
        data_sm = raw_sm.get("data") if isinstance(raw_sm, dict) else raw_sm
        cfgs = data_sm.get("configurations") if isinstance(data_sm, dict) else None

        if isinstance(cfgs, list):
            for entry in cfgs:
                if not isinstance(entry, dict):
                    continue
                stations_list = entry.get("stations") or entry.get("airports") or []
                if not qsr_sm_dests and isinstance(stations_list, list):
                    for st in stations_list:
                        if isinstance(st, dict) and str(st.get("code")).upper() == "QSR":
                            mkts = st.get("markets") or []
                            qsr_sm_dests = sorted(
                                str(m.get("code")).upper()
                                for m in mkts
                                if isinstance(m, dict) and m.get("code")
                            )

    log(f"   Stazioni attive in DB: {len(active_stations_all)} | QSR searchMask: {qsr_sm_dests}")
    return station_state_map, active_stations_all, qsr_sm_dests


def deep_scan_qsr_full_summer(sess, db_pairs):
    """Scansione GIORNALIERA su TUTTA la Summer 2027 (28 Mar -> 25 Ott) per tutte le tratte QSR in DB."""
    log("\n=== 3. SCANSIONE GIORNALIERA COMPLETA QSR (2027-03-28 -> 2027-10-25, INCL. LID=0) ===")
    qsr_pairs = sorted({
        (o, d)
        for (o, d) in db_pairs
        if ("QSR" in (o, d)) and o != d
    })
    d0 = date(2027, 3, 28)
    d1 = date(2027, 10, 25)
    days = []
    cur = d0
    while cur <= d1:
        days.append(cur.strftime("%Y-%m-%d"))
        cur += timedelta(days=1)

    url_deep = f"{BASE_DOTREZ}/nsk/v4/availability/search"

    def probe_qsr_day(o, d, dt):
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
            r = sess.post(url_deep, json=payload, timeout=8)
            if r.status_code == 200 and '"designator"' in r.text and '"XZ"' in r.text:
                labels = extract_xz_flight_labels(r.json(), o, d)
                return (f"{o}-{d}", dt, labels)
        except Exception:
            pass
        return None

    hits = defaultdict(list)
    sample_labels = defaultdict(set)
    tasks = [(o, d, dt) for (o, d) in qsr_pairs for dt in days]
    log(f"   Esecuzione {len(tasks)} verifiche giornaliere su {len(qsr_pairs)} tratte QSR...")

    with ThreadPoolExecutor(max_workers=20) as ex:
        futs = [ex.submit(probe_qsr_day, o, d, dt) for (o, d, dt) in tasks]
        for fut in as_completed(futs):
            res = fut.result()
            if res:
                rt, dt, labels = res
                hits[rt].append(dt)
                for lb in labels:
                    sample_labels[rt].add(lb)

    qsr_daily_summary = {}
    for o, d in qsr_pairs:
        rt = f"{o}-{d}"
        dts = sorted(set(hits.get(rt, [])))
        if dts:
            flts = ", ".join(sorted(sample_labels[rt])[:3])
            qsr_daily_summary[rt] = (
                f"APERTO ({len(dts)} gg: {dts[0]} -> {dts[-1]} | {flts})"
            )
            log(f"   [QSR TROVATO] {rt}: {len(dts)} giorni ({dts[0]} -> {dts[-1]}) | {flts}")
        else:
            qsr_daily_summary[rt] = "CHIUSO (0 voli Mar-Ott)"
    return qsr_daily_summary


def radar_qsr_new_routes(sess, db_pairs, active_stations_all):
    """Radar scoperta NUOVE rotte QSR verso tutte le stazioni attive/watch non ancora in markets."""
    log("\n=== 4. RADAR SCOPERTA NUOVE ROTTE QSR (FUORI DAI 18 MERCATI DB) ===")
    existing_qsr_dests = {
        (d if o == "QSR" else o)
        for (o, d) in db_pairs
        if "QSR" in (o, d) and o != d
    }
    candidate_dests = sorted(
        (active_stations_all | WATCH_STATIONS) - existing_qsr_dests - {"QSR"} - INTERLINE_HUBS
    )
    probe_dates = [
        "2027-04-15",
        "2027-05-16",
        "2027-06-19",
        "2027-07-18",
        "2027-08-15",
        "2027-09-18",
    ]
    url_deep = f"{BASE_DOTREZ}/nsk/v4/availability/search"

    def probe_candidate(o, d, dt):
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
            r = sess.post(url_deep, json=payload, timeout=8)
            if r.status_code == 200 and '"designator"' in r.text and '"XZ"' in r.text:
                labels = extract_xz_flight_labels(r.json(), o, d)
                return (f"{o}-{d}", dt, labels)
        except Exception:
            pass
        return None

    candidate_pairs = []
    for dest in candidate_dests:
        candidate_pairs.append(("QSR", dest))
        candidate_pairs.append((dest, "QSR"))

    tasks = [(o, d, dt) for (o, d) in candidate_pairs for dt in probe_dates]
    log(
        f"   Radar QSR su {len(candidate_dests)} scali extra "
        f"({len(candidate_pairs)} tratte A/R x {len(probe_dates)} date = {len(tasks)} test)..."
    )

    hits = defaultdict(list)
    sample_labels = defaultdict(set)
    with ThreadPoolExecutor(max_workers=20) as ex:
        futs = [ex.submit(probe_candidate, o, d, dt) for (o, d, dt) in tasks]
        for fut in as_completed(futs):
            res = fut.result()
            if res:
                rt, dt, labels = res
                hits[rt].append(dt)
                for lb in labels:
                    sample_labels[rt].add(lb)

    discovery_summary = {}
    for rt, dts in sorted(hits.items()):
        u_dts = sorted(set(dts))
        flts = ", ".join(sorted(sample_labels[rt])[:3])
        discovery_summary[rt] = f"NUOVA ROTTA QSR ({','.join(u_dts)} | {flts})"
        log(f"   [!!! NUOVA ROTTA QSR RILEVATA !!!] {rt}: {u_dts} | {flts}")

    if not discovery_summary:
        log("   Nessuna nuova rotta QSR rilevata fuori dai 18 mercati DB.")
    return discovery_summary


def check_summer_flights_network(sess, db_pairs):
    log("\n=== 5. VERIFICA VOLI SUMMER 2027 SU TUTTE LE ROTTE DB (8 DATE) ===")
    pairs_to_check = sorted({(o, d) for (o, d) in db_pairs if o != d})
    probe_dates = [
        "2027-03-28",
        "2027-04-15",
        "2027-05-16",
        "2027-06-19",
        "2027-07-18",
        "2027-08-15",
        "2027-09-18",
        "2027-10-16",
    ]
    url = f"{BASE_DOTREZ}/nsk/v4/availability/search/simple"

    def probe_one(o, d, dt):
        payload = {
            "origin": o,
            "destination": d,
            "beginDate": dt,
            "passengers": {"types": [{"type": "ADT", "count": 1}]},
            "codes": {"currencyCode": "EUR"},
            "taxesAndFees": 2,
        }
        try:
            r = sess.post(url, json=payload, timeout=8)
            if r.status_code == 200 and '"sold"' in r.text:
                return (f"{o}-{d}", dt)
        except Exception:
            pass
        return None

    hits_by_route = defaultdict(list)
    tasks = [(o, d, dt) for (o, d) in pairs_to_check for dt in probe_dates]
    log(
        f"   Sondaggio {len(pairs_to_check)} rotte reali DB x "
        f"{len(probe_dates)} date ({len(tasks)} test)..."
    )

    with ThreadPoolExecutor(max_workers=20) as ex:
        futs = [ex.submit(probe_one, o, d, dt) for (o, d, dt) in tasks]
        for fut in as_completed(futs):
            res = fut.result()
            if res:
                hits_by_route[res[0]].append(res[1])

    flight_summary = {}
    for o, d in pairs_to_check:
        rt = f"{o}-{d}"
        dts = sorted(set(hits_by_route.get(rt, [])))
        flight_summary[rt] = (
            f"APERTO ({len(dts)}/{len(probe_dates)} date: {','.join(dts)})"
            if dts
            else "CHIUSO (0 voli)"
        )
        if dts:
            log(f"   [SUMMER APERTO] {rt}: {dts}")
    return flight_summary


def send_gmail_alert(ts_str, changes):
    """Invia una mail diretta via Gmail quando cambiano QSR_DAILY, QSR_DISCOVERY, QSR_DB_SIG o MKT."""
    watched = [
        ch
        for ch in changes
        if ch[2] in ("QSR_DAILY", "QSR_DISCOVERY", "QSR_DB_SIG", "MKT")
    ]
    if not watched:
        log("[INFO] Nessuna variazione su QSR o MKT: nessuna mail inviata.")
        return

    app_password = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    if not app_password:
        log("[WARN] GMAIL_APP_PASSWORD non impostata nei Secrets di GitHub.")
        return

    watched.sort(key=lambda ch: (0 if "QSR" in ch[3] else 1, ch[2], ch[3]))
    has_qsr = any("QSR" in ch[3] for ch in watched)

    subject = (
        f"[ALERT QSR] Novita Aeroitalia ({len(watched)} variazioni) - {ts_str}"
        if has_qsr
        else f"[ALERT MKT] Variazione mercati Aeroitalia ({len(watched)} diff) - {ts_str}"
    )

    lines = [
        f"Rilevate {len(watched)} variazioni sul sistema Aeroitalia ({ts_str}):",
        "",
    ]
    for _, _, cat, target, old_v, new_v in watched:
        tag = "[QSR]" if "QSR" in target else "[MKT]"
        lines.append(f"- {tag} {cat} {target}: {old_v} -> {new_v}")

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


def update_live_changelog(
    spreadsheet,
    ts_str,
    market_state_map,
    qsr_sig_map,
    station_state_map,
    flight_summary,
    qsr_daily_summary,
    qsr_discovery_summary,
):
    if spreadsheet is None:
        return []

    current_kv = {}
    for k, v in market_state_map.items():
        current_kv[f"MKT|{k}"] = v
    for k, v in qsr_sig_map.items():
        current_kv[f"QSR_DB_SIG|{k}"] = v
    for k, v in station_state_map.items():
        current_kv[f"STN|{k}"] = v
    for k, v in flight_summary.items():
        current_kv[f"FLT|{k}"] = v
    for k, v in qsr_daily_summary.items():
        current_kv[f"QSR_DAILY|{k}"] = v
    for k, v in qsr_discovery_summary.items():
        current_kv[f"QSR_DISCOVERY|{k}"] = v

    try:
        ws_state = spreadsheet.worksheet(STATE_TAB)
    except gspread.WorksheetNotFound:
        ws_state = spreadsheet.add_worksheet(title=STATE_TAB, rows=2500, cols=3)

    prev_rows = ws_state.get_all_values()
    prev_kv = {}
    for r in prev_rows[1:]:
        if len(r) >= 2 and r[0]:
            prev_kv[r[0]] = r[1]

    changes = []
    if prev_kv:
        all_keys = sorted(set(prev_kv.keys()) | set(current_kv.keys()))
        for k in all_keys:
            old_v = prev_kv.get(k, "ASSENTE")
            new_v = current_kv.get(k, "RIMOSSO")
            if old_v != new_v:
                cat, target = k.split("|", 1)
                ambito = "QSR" if "QSR" in target else "NETWORK"
                changes.append([ts_str, ambito, cat, target, old_v, new_v])
                log(f"   [DIFF RILEVATO] [{ambito}] {cat} {target}: {old_v} -> {new_v}")

    # Invia subito l'email prima di scrivere su Sheets
    send_gmail_alert(ts_str, changes)

    snap_mat = [["Chiave", "Valore", "Aggiornato"]]
    for k in sorted(current_kv.keys()):
        snap_mat.append([k, current_kv[k], ts_str])
    safe_ws_update(ws_state, snap_mat, "C")

    try:
        ws_chg = spreadsheet.worksheet(CHANGELOG_TAB)
    except gspread.WorksheetNotFound:
        ws_chg = spreadsheet.add_worksheet(title=CHANGELOG_TAB, rows=1000, cols=6)

    existing_chg = ws_chg.get_all_values()
    past_events = []
    for r in existing_chg:
        if len(r) >= 6 and r[0].startswith("202"):
            past_events.append(r[:6])

    all_events = (changes + past_events)[:MAX_CHANGELOG_EVENTS]
    qsr_events = [e for e in all_events if e[1] == "QSR"]

    def pad6(row):
        r = list(row)
        while len(r) < 6:
            r.append("")
        return r[:6]

    chg_mat = [
        pad6([f"1. QSR - REGISTRO VARIAZIONI LIVE (Ultimo check: {ts_str})"]),
        pad6(["Timestamp", "Ambito", "Tipo", "Target", "Prima", "Dopo"]),
    ]
    for qe in (
        qsr_events
        or [[ts_str, "QSR", "CHECK", "Nessuna variazione rispetto al run precedente", "-", "-"]]
    ):
        chg_mat.append(pad6(qe))

    chg_mat.extend([pad6([]), pad6([])])
    chg_mat.append(pad6(["2. TUTTO IL NETWORK - REGISTRO VARIAZIONI LIVE (max 300)"]))
    chg_mat.append(pad6(["Timestamp", "Ambito", "Tipo", "Target", "Prima", "Dopo"]))
    for ae in (
        all_events
        or [[ts_str, "NETWORK", "CHECK", "Nessuna variazione rispetto al run precedente", "-", "-"]]
    ):
        chg_mat.append(pad6(ae))

    if safe_ws_update(ws_chg, chg_mat, "F"):
        log(f"[OK] Aggiornato '{CHANGELOG_TAB}' ({len(changes)} nuove variazioni).")
    return changes


def write_traces_sheet(
    spreadsheet,
    ts_str,
    qsr_db_rows,
    qsr_sm_dests,
    flight_summary,
    qsr_daily_summary,
    qsr_discovery_summary,
    duplicates_rows,
    dcs_configured_drafts,
):
    if spreadsheet is None:
        return

    try:
        ws = spreadsheet.worksheet(TRACE_TAB)
    except gspread.WorksheetNotFound:
        ws = spreadsheet.add_worksheet(title=TRACE_TAB, rows=1200, cols=5)

    def pad5(row):
        r = list(row)
        while len(r) < 5:
            r.append("")
        return r[:5]

    mat = [
        pad5([f"1. QSR - STATO COMPLETO DB & SCANSIONE GIORNALIERA MAR-OTT ({ts_str})"]),
        pad5(["Fonte", "Rotta", "Stato_DB", "Parametri_DB", "Esito_Scansione_Reale"]),
    ]
    for qr in qsr_db_rows:
        rt = qr[1]
        daily_st = qsr_daily_summary.get(rt, flight_summary.get(rt, "Non sondato"))
        mat.append(pad5([qr[0], rt, qr[2], qr[3], daily_st]))
    mat.append(
        pad5([
            "SearchMask_QSR",
            f"{len(qsr_sm_dests)} destinazioni",
            ", ".join(qsr_sm_dests),
            "",
            "",
        ])
    )

    mat.extend([pad5([]), pad5(["2. RADAR NUOVE ROTTE QSR (FUORI DAI 18 MERCATI DB)"])])
    mat.append(pad5(["Rotta_Scoperta", "Dettaglio"]))
    if qsr_discovery_summary:
        for rt, val in sorted(qsr_discovery_summary.items()):
            mat.append(pad5([rt, val]))
    else:
        mat.append(pad5(["Nessuna nuova rotta QSR rilevata", "-"]))

    mat.extend([pad5([]), pad5(["3. TUTTE LE ROTTE APERTE RILEVATE SUL SITO (SUMMER 2027)"])])
    mat.append(pad5(["Rotta", "Stato_Sito"]))
    for rt in sorted(flight_summary.keys()):
        if flight_summary[rt].startswith("APERTO"):
            mat.append(pad5([rt, flight_summary[rt]]))

    mat.extend([pad5([]), pad5(["4. DOPPI RECORD IN DB MARKETS"])])
    mat.append(pad5(["Rotta", "N_Record", "Stati", "Dettaglio_Record"]))
    for dr in (duplicates_rows or [["Nessun doppio record rilevato", "0", "-", "-"]]):
        mat.append(pad5(dr))

    mat.extend([pad5([]), pad5(["5. BOZZE DISATTIVATE CON PROFILO DCS (LCI > 0)"])])
    mat.append(pad5(["Rotta", "Stato", "Parametri_DCS"]))
    for dc in (dcs_configured_drafts or [["Nessuna", "-", "-"]]):
        mat.append(pad5(dc))

    if safe_ws_update(ws, mat, "E"):
        log(f"[OK] Aggiornato '{TRACE_TAB}'.")


def main():
    ts_str = datetime.now(ROME_TZ).strftime("%Y-%m-%d %H:%M")
    sess = make_session()
    token = get_token(sess)
    sess.headers.update({"authorization": token})
    log(f"[OK] Token ottenuto ({ts_str})\n")

    spreadsheet = get_spreadsheet()
    (
        market_state_map,
        qsr_sig_map,
        duplicates_rows,
        dcs_configured_drafts,
        qsr_db_rows,
        db_pairs,
    ) = analyze_markets_and_duplicates(sess)
    station_state_map, active_stations_all, qsr_sm_dests = (
        analyze_stations_and_searchmask(sess)
    )
    qsr_daily_summary = deep_scan_qsr_full_summer(sess, db_pairs)
    qsr_discovery_summary = radar_qsr_new_routes(sess, db_pairs, active_stations_all)
    flight_summary = check_summer_flights_network(sess, db_pairs)

    update_live_changelog(
        spreadsheet,
        ts_str,
        market_state_map,
        qsr_sig_map,
        station_state_map,
        flight_summary,
        qsr_daily_summary,
        qsr_discovery_summary,
    )
    write_traces_sheet(
        spreadsheet,
        ts_str,
        qsr_db_rows,
        qsr_sm_dests,
        flight_summary,
        qsr_daily_summary,
        qsr_discovery_summary,
        duplicates_rows,
        dcs_configured_drafts,
    )


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc(file=sys.stdout)
        sys.exit(1)
