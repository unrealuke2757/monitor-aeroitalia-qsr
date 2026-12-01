import json
import os
import re
import sys
import traceback
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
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

INTERLINE_HUBS = {
    "DOH", "AUH", "ATL", "BOS", "DTW", "JFK", "MSP",
}

WATCH_STATIONS = {
    "QSR", "MAD", "PRG", "ATH", "OTP", "BBU", "BCM",
    "STN", "LGW", "LHR", "LTN", "SEN", "LCY", "BCN",
    "IBZ", "PMI", "JMK", "JTR", "BRQ", "RLG", "LUZ",
    "TBS", "MLA", "BGY", "FOG", "GOA", "LIN", "MXP",
    "TRN", "TRS",
}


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


def analyze_markets_and_duplicates(sess):
    """Analizza tutti i record markets e rileva eventuali doppi record (Attivo+Bozza)."""
    log("=== 1. AUDIT COMPLETO MARKETS & DUPLICATI DB ===")
    r = sess.get(f"{BASE_DOTREZ}/nsk/v2/resources/markets", timeout=15)
    raw = r.json() if r.status_code == 200 else {}
    items = raw.get("data") if isinstance(raw, dict) else raw

    by_pair = defaultdict(list)
    for it in items or []:
        if not isinstance(it, dict):
            continue
        o = str(it.get("locationCode") or "").upper()
        d = str(it.get("travelLocationCode") or "").upper()
        if len(o) != 3 or len(d) != 3:
            continue
        if o in INTERLINE_HUBS or d in INTERLINE_HUBS:
            continue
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
    duplicates_rows = []
    dcs_configured_drafts = []
    qsr_db_rows = []

    for route in sorted(by_pair.keys()):
        recs = by_pair[route]
        states = sorted({("BOZZA" if x["inActive"] else "ATTIVO") for x in recs})
        combined_state = "+".join(states)
        market_state_map[route] = combined_state

        if len(recs) > 1 or len(states) > 1:
            sigs = " // ".join(x["sig"] for x in recs)
            duplicates_rows.append([route, str(len(recs)), combined_state, sigs])
            log(f"   [DOPPIO RECORD DB] {route} ({len(recs)} righe): {sigs}")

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
        f"Doppi record: {len(duplicates_rows)} | "
        f"Bozze con profilo DCS (LCI>0): {len(dcs_configured_drafts)}"
    )
    return market_state_map, duplicates_rows, dcs_configured_drafts, qsr_db_rows


def analyze_stations_and_searchmask(sess):
    """Legge stato delle stazioni Watch e scompone configurations di searchMask."""
    log("\n=== 2. STATIONS WATCH & DETTAGLIO CONFIGURATIONS SEARCHMASK ===")
    station_state_map = {}
    r_st = sess.get(f"{BASE_DOTREZ}/nsk/v1/resources/stations", timeout=15)
    if r_st.status_code == 200:
        raw = r_st.json()
        items = raw.get("data") if isinstance(raw, dict) else raw
        for it in items or []:
            if not isinstance(it, dict):
                continue
            c = str(it.get("stationCode") or "").upper()
            if c in WATCH_STATIONS:
                st_lbl = "BOZZA" if it.get("inActive") else "ATTIVA"
                curr = str(it.get("currencyCode") or "")
                name = str(it.get("shortName") or "")
                station_state_map[c] = f"{st_lbl} ({name}, {curr})"

    r_sm = sess.post(
        f"{BASE_MOBILE}/ClientConfigurations/v2/searchMask", json={}, timeout=15
    )
    config_rows = []
    qsr_sm_dests = []
    if r_sm.status_code == 200:
        raw_sm = r_sm.json()
        data_sm = raw_sm.get("data") if isinstance(raw_sm, dict) else raw_sm
        cfgs = data_sm.get("configurations") if isinstance(data_sm, dict) else None

        if isinstance(cfgs, list):
            for entry in cfgs:
                if not isinstance(entry, dict):
                    continue
                culture = str(entry.get("cultureCode") or entry.get("culture") or "")
                stations_list = entry.get("stations") or entry.get("airports") or []
                config_rows.append([
                    f"Config culture={culture}",
                    f"Stazioni={len(stations_list)}",
                    str(list(entry.keys()))[:120],
                ])
                if not qsr_sm_dests and isinstance(stations_list, list):
                    for st in stations_list:
                        if isinstance(st, dict) and str(st.get("code")).upper() == "QSR":
                            mkts = st.get("markets") or []
                            qsr_sm_dests = sorted(
                                str(m.get("code")).upper()
                                for m in mkts
                                if isinstance(m, dict) and m.get("code")
                            )
        elif isinstance(cfgs, dict):
            for k, v in cfgs.items():
                config_rows.append([k, type(v).__name__, str(v)[:120]])

    log(f"   QSR destinazioni esposte in searchMask: {qsr_sm_dests}")
    return station_state_map, config_rows, qsr_sm_dests


def check_summer_flights_quick(sess):
    """Verifica rapida dei voli Summer 2027 caricati su QSR e tratte chiave."""
    log("\n=== 3. VERIFICA RAPIDA VOLI SUMMER 2027 (QSR + TRATTE CHIAVE) ===")
    pairs_to_check = [
        ("QSR", "GOA"), ("QSR", "LIN"), ("QSR", "MXP"), ("QSR", "TRN"),
        ("QSR", "TRS"), ("QSR", "CTA"), ("QSR", "OLB"), ("QSR", "CAG"),
        ("QSR", "IBZ"), ("QSR", "PMI"), ("QSR", "JMK"), ("QSR", "JTR"),
        ("QSR", "MAD"), ("QSR", "PRG"), ("QSR", "STN"),
        ("FCO", "IBZ"), ("FCO", "MAD"), ("FCO", "PRG"), ("FCO", "ATH"),
        ("FCO", "OTP"), ("FCO", "BCM"), ("BGY", "CTA"), ("BGY", "FOG"),
    ]
    probe_dates = ["2027-04-15", "2027-05-16", "2027-07-18", "2027-08-15"]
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
    with ThreadPoolExecutor(max_workers=10) as ex:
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
            f"APERTO ({len(dts)}/{len(probe_dates)} date campione: {','.join(dts)})"
            if dts
            else "CHIUSO (0 voli)"
        )
        if dts:
            log(f"   [SUMMER APERTO] {rt}: {dts}")
    return flight_summary


def fetch_wayback_october_content():
    """Scarica gli snapshot Wayback di Ott-Nov 2026 ed estrae rotte/slug reali."""
    log("\n=== 4. ESTRAZIONE ROTTE DAGLI SNAPSHOT ARCHIVIATI (OTT - NOV 2026) ===")
    cdx_url = "https://web.archive.org/cdx/search/cdx"
    params = {
        "url": "aeroitalia.com/*",
        "output": "json",
        "from": "20261001",
        "to": "20261130",
        "fl": "timestamp,original,statuscode,mimetype",
        "filter": "statuscode:200",
        "collapse": "urlkey",
        "limit": "300",
    }
    extracted_routes = []
    seen = set()

    try:
        r = requests.get(cdx_url, params=params, timeout=20)
        if r.status_code != 200:
            return extracted_routes
        rows = r.json()[1:]

        # Salva subito tutti gli URL archiviati di rotte/destinazioni
        pages_to_download = []
        for row in rows:
            if len(row) < 4:
                continue
            ts, orig, _, mime = row[0], row[1], row[2], row[3]
            low = orig.lower()
            if any(
                k in low
                for k in ("voli-da-", "destinaz", "salerno", "madrid", "praga", "londra")
            ):
                dt_fmt = f"{ts[:4]}-{ts[4:6]}-{ts[6:8]} {ts[8:10]}:{ts[10:12]}"
                if orig not in seen:
                    seen.add(orig)
                    extracted_routes.append([dt_fmt, "URL_ARCHIVIATO", orig])
                if "text/html" in mime and len(pages_to_download) < 4:
                    pages_to_download.append((ts, dt_fmt, orig))

        # Scarica il contenuto raw (id_) delle pagine principali di ottobre 2026
        for ts, dt_fmt, orig in pages_to_download:
            raw_wb_url = f"https://web.archive.org/web/{ts}id_/{orig}"
            try:
                rp = requests.get(raw_wb_url, timeout=15)
                if rp.status_code == 200:
                    html = rp.text
                    for slug in re.findall(
                        r"/(?:it|en)/voli-da-[a-z0-9-]+", html, re.I
                    ):
                        clean_s = slug.lower()
                        if clean_s not in seen:
                            seen.add(clean_s)
                            extracted_routes.append([
                                dt_fmt,
                                f"LINK_IN_{orig.split('aeroitalia.com')[-1]}",
                                clean_s,
                            ])
            except Exception:
                pass
    except Exception as e:
        log(f"   [WARN wayback content] {e}")

    log(f"   Totale rotte/URL estratti da archivio Ott-Nov 2026: {len(extracted_routes)}")
    for er in extracted_routes[:25]:
        log(f"   [ARCHIVIO] {er[0]} | {er[1]} -> {er[2]}")
    return extracted_routes


def update_live_changelog(
    spreadsheet, ts_str, market_state_map, station_state_map, flight_summary
):
    """Confronta lo stato attuale con l'ultimo snapshot e registra i diff."""
    if spreadsheet is None:
        return []

    current_kv = {}
    for k, v in market_state_map.items():
        current_kv[f"MKT|{k}"] = v
    for k, v in station_state_map.items():
        current_kv[f"STN|{k}"] = v
    for k, v in flight_summary.items():
        current_kv[f"FLT|{k}"] = v

    try:
        ws_state = spreadsheet.worksheet(STATE_TAB)
    except gspread.WorksheetNotFound:
        ws_state = spreadsheet.add_worksheet(title=STATE_TAB, rows=1500, cols=3)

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

    # Salva nuovo snapshot
    snap_mat = [["Chiave", "Valore", "Aggiornato"]]
    for k in sorted(current_kv.keys()):
        snap_mat.append([k, current_kv[k], ts_str])

    ws_state.clear()
    if len(snap_mat) > ws_state.row_count:
        ws_state.add_rows(len(snap_mat) - ws_state.row_count + 50)
    ws_state.update(
        values=snap_mat,
        range_name=f"A1:C{len(snap_mat)}",
        value_input_option="USER_ENTERED",
    )

    # Aggiorna scheda Changelog_Live_XZ (con tabellina QSR separata in alto)
    try:
        ws_chg = spreadsheet.worksheet(CHANGELOG_TAB)
    except gspread.WorksheetNotFound:
        ws_chg = spreadsheet.add_worksheet(title=CHANGELOG_TAB, rows=1000, cols=6)

    existing_chg = ws_chg.get_all_values()
    past_events = []
    for r in existing_chg:
        if len(r) >= 6 and r[0].startswith("202"):
            past_events.append(r[:6])

    all_events = changes + past_events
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
    for qe in (qsr_events or [[ts_str, "QSR", "CHECK", "Nessuna variazione rispetto al run precedente", "-", "-"]]):
        chg_mat.append(pad6(qe))

    chg_mat.extend([pad6([]), pad6([])])
    chg_mat.append(pad6(["2. TUTTO IL NETWORK - REGISTRO VARIAZIONI LIVE"]))
    chg_mat.append(pad6(["Timestamp", "Ambito", "Tipo", "Target", "Prima", "Dopo"]))
    for ae in (all_events or [[ts_str, "NETWORK", "CHECK", "Nessuna variazione rispetto al run precedente", "-", "-"]]):
        chg_mat.append(pad6(ae))

    ws_chg.clear()
    if len(chg_mat) > ws_chg.row_count:
        ws_chg.add_rows(len(chg_mat) - ws_chg.row_count + 50)
    ws_chg.update(
        values=chg_mat,
        range_name=f"A1:F{len(chg_mat)}",
        value_input_option="USER_ENTERED",
    )
    log(f"[OK] Aggiornato '{CHANGELOG_TAB}' ({len(changes)} nuove variazioni).")
    return changes


def write_traces_sheet(
    spreadsheet,
    ts_str,
    qsr_db_rows,
    qsr_sm_dests,
    flight_summary,
    duplicates_rows,
    dcs_configured_drafts,
    archived_routes,
    config_rows,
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
        pad5([f"1. QSR - STATO COMPLETO DB, SEARCHMASK & VOLI SUMMER ({ts_str})"]),
        pad5(["Fonte", "Rotta", "Stato_DB", "Parametri_ / _Voli_Summer"]),
    ]
    for qr in qsr_db_rows:
        rt = qr[1]
        flt_st = flight_summary.get(rt, "Non sondato")
        mat.append(pad5([qr[0], rt, qr[2], f"{qr[3]} | Summer: {flt_st}"]))
    mat.append(
        pad5([
            "SearchMask_QSR",
            f"{len(qsr_sm_dests)} destinazioni",
            ", ".join(qsr_sm_dests),
            "",
        ])
    )

    mat.extend([pad5([]), pad5(["2. DOPPI RECORD IN DB MARKETS (ATTIVO + BOZZA)"])])
    mat.append(pad5(["Rotta", "N_Record", "Stati", "Dettaglio_Record"]))
    for dr in (duplicates_rows or [["Nessun doppio record rilevato", "0", "-", "-"]]):
        mat.append(pad5(dr))

    mat.extend([pad5([]), pad5(["3. ROTTE ARCHIVIATE SU AEROITALIA.COM (OTT - NOV 2026)"])])
    mat.append(pad5(["Data_Snapshot", "Origine_Dato", "URL_o_Slug_Rotta"]))
    for ar in (archived_routes or [["Nessun dato archiviato", "-", "-"]]):
        mat.append(pad5(ar))

    mat.extend([pad5([]), pad5(["4. BOZZE DISATTIVATE CON PROFILO DCS (LCI > 0, ES. FCO-IBZ)"])])
    mat.append(pad5(["Rotta", "Stato", "Parametri_DCS"]))
    for dc in (dcs_configured_drafts or [["Nessuna", "-", "-"]]):
        mat.append(pad5(dc))

    mat.extend([pad5([]), pad5(["5. CONFIGURATIONS INTERNE SEARCHMASK (51 KB)"])])
    mat.append(pad5(["Sezione", "Dettaglio", "Campione"]))
    for cr in (config_rows or [["Nessuna", "-", "-"]]):
        mat.append(pad5(cr))

    ws.clear()
    if len(mat) > ws.row_count:
        ws.add_rows(len(mat) - ws.row_count + 50)
    ws.update(
        values=mat,
        range_name=f"A1:E{len(mat)}",
        value_input_option="USER_ENTERED",
    )
    log(f"[OK] Aggiornato '{TRACE_TAB}'.")


def main():
    ts_str = datetime.now(ROME_TZ).strftime("%Y-%m-%d %H:%M")
    sess = make_session()
    token = get_token(sess)
    sess.headers.update({"authorization": token})
    log(f"[OK] Token ottenuto ({ts_str})\n")

    spreadsheet = get_spreadsheet()
    market_state_map, duplicates_rows, dcs_configured_drafts, qsr_db_rows = (
        analyze_markets_and_duplicates(sess)
    )
    station_state_map, config_rows, qsr_sm_dests = (
        analyze_stations_and_searchmask(sess)
    )
    flight_summary = check_summer_flights_quick(sess)
    archived_routes = fetch_wayback_october_content()

    update_live_changelog(
        spreadsheet,
        ts_str,
        market_state_map,
        station_state_map,
        flight_summary,
    )
    write_traces_sheet(
        spreadsheet,
        ts_str,
        qsr_db_rows,
        qsr_sm_dests,
        flight_summary,
        duplicates_rows,
        dcs_configured_drafts,
        archived_routes,
        config_rows,
    )


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc(file=sys.stdout)
        sys.exit(1)
