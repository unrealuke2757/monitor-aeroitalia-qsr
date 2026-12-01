import json
import os
import re
import sys
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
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
FORENSIC_TAB = "Forensic_Deep_Scan"

IT_AIRPORTS = {
    "FCO", "CIA", "LIN", "MXP", "BGY", "CTA", "PMO",
    "CAG", "OLB", "AHO", "QSR", "NAP", "TPS", "PNL",
    "LMP", "CIY", "PEG", "AOI", "VCE", "TSF", "VRN",
    "BLQ", "FLR", "PSA", "TRN", "GOA", "TRS", "BRI",
    "BDS", "SUF", "REG", "CRV", "PSR", "RMI", "FRL",
    "FOG", "CUF", "PMF",
}

INTERLINE_HUBS = {
    "DOH", "AUH", "ATL", "BOS", "DTW", "JFK", "MSP",
}


def log(msg):
    print(msg, flush=True)


def make_session(token=None):
    sess = requests.Session()
    adapter = HTTPAdapter(pool_connections=35, pool_maxsize=35, max_retries=1)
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
        "origin": "https://book.aeroitalia.com",
        "referer": "https://book.aeroitalia.com/",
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


def probe_stations_metadata(sess):
    """Isola le stazioni con metadati realmente configurati da XZ."""
    log("=== 1. FORENSICS METADATI STATIONS (/nsk/v1/resources/stations) ===")
    r = sess.get(f"{BASE_DOTREZ}/nsk/v1/resources/stations", timeout=15)
    configured = []
    if r.status_code != 200:
        log(f"[WARN] stations HTTP {r.status_code}")
        return configured

    payload = r.json()
    items = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        return configured

    # Analizza quali campi differenziano una stazione configurata da una stock
    for it in items:
        if not isinstance(it, dict):
            continue
        code = str(it.get("stationCode") or it.get("code") or "").upper()
        if len(code) != 3 or code in INTERLINE_HUBS:
            continue
        inactive = it.get("inActive")
        tz = it.get("timeZoneCode") or ""
        cc = it.get("countryCode") or ""
        curr = it.get("currencyCode") or ""
        name = it.get("shortName") or it.get("name") or ""

        # Le stazioni toccate dal vettore hanno inActive=False oppure tz/curr valorizzati
        if inactive is False or tz or curr:
            configured.append({
                "code": code,
                "name": name,
                "cc": cc,
                "inActive": str(inactive),
                "tz": tz,
                "curr": curr,
            })

    log(f"Stazioni con metadati custom/attivi: {len(configured)}")
    for st in sorted(configured, key=lambda x: (x["inActive"], x["code"]))[:80]:
        log(
            f"   [STATION] {st['code']} ({st['name']}) | cc={st['cc']} | "
            f"inActive={st['inActive']} | tz={st['tz']} | curr={st['curr']}"
        )
    return configured


def probe_resources_and_settings(sess):
    """Esplora settings/booking e tabelle tariffe/tasse/SSR."""
    log("\n=== 2. PROBE SETTINGS & RESOURCE TABLES DOTREZ ===")
    endpoints = [
        "/nsk/v1/settings/booking",
        "/nsk/v2/settings/booking",
        "/nsk/v1/settings/general",
        "/nsk/v1/resources/fees",
        "/nsk/v1/resources/ssrs",
        "/nsk/v1/resources/fares",
        "/nsk/v1/resources/fareClasses",
        "/nsk/v1/resources/productClasses",
        "/nsk/v1/resources/currencies",
        "/nsk/v1/resources/cultures",
    ]
    extracted_codes = set()
    hits = []

    for ep in endpoints:
        try:
            r = sess.get(f"{BASE_DOTREZ}{ep}", timeout=10)
            log(f"   [GET] {ep} -> HTTP {r.status_code} ({len(r.text)} bytes)")
            if r.status_code == 200:
                txt = r.text
                hits.append((ep, len(txt), txt[:300]))
                # Cerca eventuali coppie IATA nascoste in regole tasse/tariffe
                for m in re.findall(r"\b([A-Z]{3})-([A-Z]{3})\b", txt):
                    if m[0] not in INTERLINE_HUBS and m[1] not in INTERLINE_HUBS:
                        extracted_codes.add(f"{m[0]}-{m[1]}")
        except Exception as e:
            log(f"   [ERR] {ep}: {e}")

    if extracted_codes:
        log(f"Coppie IATA trovate in settings/resources: {sorted(extracted_codes)}")
    return hits, sorted(extracted_codes)


def probe_flight_status_number(sess, flight_num, probe_date):
    """Interroga direttamente InventoryLeg via flightStatus per numero volo."""
    urls_and_params = [
        (
            f"{BASE_DOTREZ}/nsk/v1/flightStatus",
            {
                "flightNumber": str(flight_num),
                "carrierCode": "XZ",
                "beginDate": probe_date,
            },
        ),
        (
            f"{BASE_DOTREZ}/nsk/v2/flightStatus",
            {
                "flightNumber": str(flight_num),
                "carrierCode": "XZ",
                "departureDate": probe_date,
            },
        ),
    ]
    found = []
    for url, params in urls_and_params:
        try:
            r = sess.get(url, params=params, timeout=6)
            if r.status_code == 200 and '"designator"' in r.text:
                data = r.json()
                walk_legs(data, probe_date, str(flight_num), found)
                if found:
                    return found
        except Exception:
            pass
    return found


def walk_legs(node, fdate, fallback_fn, out_list):
    if isinstance(node, dict):
        des = node.get("designator")
        ident = node.get("identifier")
        if isinstance(des, dict) and des.get("origin") and des.get("destination"):
            o = str(des["origin"]).upper()
            d = str(des["destination"]).upper()
            std = str(des.get("departure") or "")
            sta = str(des.get("arrival") or "")
            cc = "XZ"
            fn = fallback_fn
            if isinstance(ident, dict):
                cc = str(ident.get("carrierCode") or "XZ").upper()
                if ident.get("identifier"):
                    fn = str(ident["identifier"])
            if cc == "XZ":
                out_list.append({
                    "fn": f"XZ{fn}",
                    "route": f"{o}-{d}",
                    "date": fdate,
                    "std": std[11:16] if len(std) >= 16 else std,
                    "sta": sta[11:16] if len(sta) >= 16 else sta,
                    "status": str(node.get("status") or node.get("legStatus") or ""),
                })
        for v in node.values():
            walk_legs(v, fdate, fallback_fn, out_list)
    elif isinstance(node, list):
        for item in node:
            walk_legs(item, fdate, fallback_fn, out_list)


def scan_flight_number_blocks(sess):
    """Scansiona i blocchi numerici XZ (QSR 20xx + 1xxx/29xx/3xxx/4xxx/5xxx)."""
    log("\n=== 3. SCANSIONE NUMERI VOLO XZ (INVENTORY LEG BRUTE-FORCE) ===")
    # Blocca QSR completo (2000-2099) + blocchi espansione
    ranges = [
        range(2000, 2100),  # Intero blocco QSR
        range(2900, 3100),  # Nuovo blocco internazionale
        range(1000, 1200),  # Blocco 1xxx
        range(3100, 3300),  # Blocco 3xxx
        range(4000, 4200),  # Blocco 4xxx
        range(5000, 5200),  # Blocco 5xxx
    ]
    nums = [n for r in ranges for n in r]
    check_dates = ["2026-12-20", "2027-04-16", "2027-07-17"]

    # Prima test rapido su un volo noto (XZ2030) per vedere se flightStatus risponde
    test_known = probe_flight_status_number(sess, 2030, "2026-12-20")
    log(f"Test flightStatus su volo noto XZ2030 (2026-12-20): {test_known}")
    if not test_known:
        log("Endpoint flightStatus non espone voli su questo token: salto brute-force.")
        return []

    tasks = [(n, dt) for dt in check_dates for n in nums]
    log(f"Scansione {len(tasks)} combinazioni numero volo x data...")
    hits = []
    seen = set()

    with ThreadPoolExecutor(max_workers=25) as ex:
        futs = [
            ex.submit(probe_flight_status_number, sess, n, dt)
            for (n, dt) in tasks
        ]
        for fut in as_completed(futs):
            for item in fut.result():
                k = (item["fn"], item["route"], item["date"], item["std"])
                if k not in seen:
                    seen.add(k)
                    hits.append(item)
                    log(
                        f"   [FLIGHT STATUS] {item['fn']} | {item['route']} | "
                        f"{item['date']} {item['std']}->{item['sta']} | "
                        f"st={item['status']}"
                    )
    return hits


def lowfare_month_sweep(sess, origin, dest, start_dt, end_dt):
    url = f"{BASE_DOTREZ}/nsk/v4/availability/lowfare/simple"
    payload = {
        "origin": origin,
        "destination": dest,
        "beginDate": start_dt,
        "endDate": end_dt,
        "passengers": {"types": [{"type": "ADT", "count": 1}]},
        "codes": {"currencyCode": "EUR"},
    }
    dates_found = []
    try:
        r = sess.post(url, json=payload, timeout=10)
        if r.status_code == 200:
            data = r.json()
            walk_lowfare(data, dates_found)
    except Exception:
        pass
    return sorted(set(dates_found))


def walk_lowfare(node, out_dates):
    if isinstance(node, dict):
        dt = node.get("date") or node.get("departureDate")
        if isinstance(dt, str) and len(dt) >= 10:
            fls = node.get("flights")
            amt = node.get("fareAmount") or node.get("amount")
            if (isinstance(fls, list) and len(fls) > 0) or (
                isinstance(amt, (int, float)) and amt > 0
            ):
                out_dates.append(dt[:10])
        for v in node.values():
            walk_lowfare(v, out_dates)
    elif isinstance(node, list):
        for item in node:
            walk_lowfare(item, out_dates)


def sweep_334_days_on_targets(sess):
    """Scansiona tutti i 334 giorni (Dic 2026 -> Ott 2027) via lowfare."""
    log("\n=== 4. SWEEP COMPLETO 334 GIORNI (DIC 2026 - OTT 2027) ===")
    target_pairs = [
        ("QSR", "LIN"), ("QSR", "MXP"), ("QSR", "TRN"), ("QSR", "TRS"),
        ("QSR", "GOA"), ("QSR", "CTA"), ("QSR", "PMO"), ("QSR", "OLB"),
        ("QSR", "CAG"), ("QSR", "PMI"), ("QSR", "IBZ"), ("QSR", "JMK"),
        ("QSR", "JTR"), ("QSR", "MAD"), ("QSR", "PRG"), ("QSR", "ATH"),
        ("QSR", "STN"), ("QSR", "LGW"),
        ("FCO", "MAD"), ("FCO", "PRG"), ("FCO", "ATH"), ("FCO", "OTP"),
        ("FCO", "BBU"), ("FCO", "BCM"), ("FCO", "BCN"), ("FCO", "IBZ"),
        ("FCO", "STN"), ("FCO", "LGW"), ("FCO", "LHR"),
        ("CIY", "PRG"), ("CIY", "MAD"), ("CIY", "OTP"), ("CIY", "MLA"),
        ("BGY", "FOG"), ("BGY", "CIY"), ("BGY", "CTA"),
    ]
    windows = [
        ("2026-12-01", "2027-01-31"),
        ("2027-02-01", "2027-03-27"),
        ("2027-03-28", "2027-05-31"),
        ("2027-06-01", "2027-07-31"),
        ("2027-08-01", "2027-09-30"),
        ("2027-10-01", "2027-10-30"),
    ]
    tasks = [
        (o, d, w1, w2)
        for (o, d) in target_pairs
        for (w1, w2) in windows
    ]
    results_by_route = {}
    with ThreadPoolExecutor(max_workers=20) as ex:
        futs = {
            ex.submit(lowfare_month_sweep, sess, o, d, w1, w2): (o, d)
            for (o, d, w1, w2) in tasks
        }
        for fut in as_completed(futs):
            o, d = futs[fut]
            dts = fut.result()
            if dts:
                results_by_route.setdefault(f"{o}-{d}", []).extend(dts)

    summary = []
    for rt, dts in sorted(results_by_route.items()):
        uniq = sorted(set(dts))
        log(f"   [LOWFARE HIT] {rt}: {len(uniq)} giorni ({uniq[0]} -> {uniq[-1]})")
        summary.append([rt, len(uniq), uniq[0], uniq[-1]])
    return summary


def inspect_asymmetric_markets(sess):
    """Trova coppie asimmetriche (solo andata o solo ritorno) nel DB markets."""
    log("\n=== 5. AUDIT COPPIE ASIMMETRICHE IN TABELLA MARKETS ===")
    r = sess.get(f"{BASE_DOTREZ}/nsk/v2/resources/markets", timeout=15)
    if r.status_code != 200:
        return []
    raw = r.json()
    items = raw.get("data") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return []

    pairs_state = {}
    for it in items:
        if not isinstance(it, dict):
            continue
        o = str(it.get("locationCode") or "").upper()
        d = str(it.get("travelLocationCode") or "").upper()
        if len(o) != 3 or len(d) != 3:
            continue
        if o in INTERLINE_HUBS or d in INTERLINE_HUBS:
            continue
        pairs_state[(o, d)] = "ATTIVO" if not it.get("inActive") else "BOZZA"

    asym = []
    for (o, d), st in sorted(pairs_state.items()):
        rev_st = pairs_state.get((d, o), "ASSENTE")
        if st != rev_st:
            log(f"   [ASIMMETRICO] {o}-{d} ({st}) vs {d}-{o} ({rev_st})")
            asym.append([f"{o}-{d}", st, f"{d}-{o}", rev_st])
    return asym


def write_forensic_sheet(
    spreadsheet, ts_str, stations_cfg, res_pairs, fstatus_hits, lowfare_hits, asym_rows
):
    if spreadsheet is None:
        log("[INFO] GOOGLE_CREDENTIALS_JSON non impostato.")
        return

    try:
        ws = spreadsheet.worksheet(FORENSIC_TAB)
    except gspread.WorksheetNotFound:
        ws = spreadsheet.add_worksheet(title=FORENSIC_TAB, rows=800, cols=8)

    def pad(row):
        r = list(row)
        while len(r) < 8:
            r.append("")
        return r[:8]

    mat = [
        pad([f"INDAGINE FORENSE PROFONDA AEROITALIA ({ts_str})"]),
        pad(["1. INVENTORY LEG / FLIGHT STATUS SCOPERTE"]),
        pad(["Volo", "Rotta", "Data", "STD", "STA", "Stato_Leg"]),
    ]
    for h in (fstatus_hits or []):
        mat.append(pad([h["fn"], h["route"], h["date"], h["std"], h["sta"], h["status"]]))
    if not fstatus_hits:
        mat.append(pad(["Nessun volo extra esposto da flightStatus"]))

    mat.extend([pad([]), pad(["2. LOWFARE SWEEP 334 GIORNI (DIC 2026 - OTT 2027)"])])
    mat.append(pad(["Rotta", "Giorni_Trovati", "Prima_Data", "Ultima_Data"]))
    for r in (lowfare_hits or [["Nessun giorno aggiuntivo", 0, "-", "-"]]):
        mat.append(pad(r))

    mat.extend([pad([]), pad(["3. COPPIE ASIMMETRICHE IN DB MARKETS (LAVORAZIONI IN CORSO)"])])
    mat.append(pad(["Tratta_Andata", "Stato_Andata", "Tratta_Ritorno", "Stato_Ritorno"]))
    for r in (asym_rows or [["Nessuna asimmetria rilevata"]]):
        mat.append(pad(r))

    mat.extend([pad([]), pad(["4. STAZIONI CON METADATI CUSTOM IN NAVITAIRE"])])
    mat.append(pad(["IATA", "Nome", "Paese", "inActive", "TimeZone", "Valuta"]))
    for st in (stations_cfg or []):
        mat.append(pad([st["code"], st["name"], st["cc"], st["inActive"], st["tz"], st["curr"]]))

    ws.clear()
    if len(mat) > ws.row_count:
        ws.add_rows(len(mat) - ws.row_count + 50)
    ws.update(
        values=mat,
        range_name=f"A1:H{len(mat)}",
        value_input_option="USER_ENTERED",
    )
    log(f"[OK] Scritta indagine completa nella scheda '{FORENSIC_TAB}'.")


def main():
    ts_str = datetime.now(ROME_TZ).strftime("%Y-%m-%d %H:%M")
    sess = make_session()
    token = get_token(sess)
    sess.headers.update({"authorization": token})
    log(f"[OK] Token ottenuto ({ts_str})\n")

    spreadsheet = get_spreadsheet()
    stations_cfg = probe_stations_metadata(sess)
    _, res_pairs = probe_resources_and_settings(sess)
    fstatus_hits = scan_flight_number_blocks(sess)
    lowfare_hits = sweep_334_days_on_targets(sess)
    asym_rows = inspect_asymmetric_markets(sess)

    write_forensic_sheet(
        spreadsheet,
        ts_str,
        stations_cfg,
        res_pairs,
        fstatus_hits,
        lowfare_hits,
        asym_rows,
    )


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc(file=sys.stdout)
        sys.exit(1)
