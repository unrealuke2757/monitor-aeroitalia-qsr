import json
import os
import re
import sys
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from urllib.parse import urljoin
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


def inspect_active_stations(sess):
    """Estrae solo le 65 stazioni realmente abilitate (inActive=False)."""
    log("=== 1. STAZIONI ABILITATE IN NAVITAIRE (inActive=False) ===")
    r = sess.get(f"{BASE_DOTREZ}/nsk/v1/resources/stations", timeout=15)
    active_stations = []
    if r.status_code != 200:
        return active_stations

    payload = r.json()
    items = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        return active_stations

    for it in items:
        if not isinstance(it, dict):
            continue
        code = str(it.get("stationCode") or it.get("code") or "").upper()
        if len(code) != 3 or code in INTERLINE_HUBS:
            continue
        if it.get("inActive") is False:
            name = it.get("shortName") or it.get("name") or ""
            ambito = "Italia" if code in IT_AIRPORTS else "Estero"
            active_stations.append((code, name, ambito))

    active_stations.sort(key=lambda x: (x[2], x[0]))
    log(f"Totale stazioni abilitate (inActive=False): {len(active_stations)}")
    for c, nm, amb in active_stations:
        if amb == "Estero" or c == "QSR":
            log(f"   [{amb.upper()}] {c} -> {nm}")
    return active_stations


def deep_inspect_fees_and_resources(sess):
    """Scava nei 128 KB di /fees, /ssrs, /equipment e /settings/booking."""
    log("\n=== 2. SCAVO IN FEES (128KB), SSRS, EQUIPMENT E SETTINGS ===")
    fee_rows = []
    stations_in_fees = set()
    routes_in_fees = set()

    # 1. Fees (tasse aeroportuali e regole per scalo/rotta)
    try:
        r = sess.get(f"{BASE_DOTREZ}/nsk/v1/resources/fees", timeout=15)
        log(f"   [FEES] HTTP {r.status_code} ({len(r.text)} bytes)")
        if r.status_code == 200:
            raw = r.json()
            items = raw.get("data") if isinstance(raw, dict) else raw
            if isinstance(items, list):
                log(f"   Record totali in fees: {len(items)}")
                for f in items:
                    if not isinstance(f, dict):
                        continue
                    fcode = str(f.get("feeCode") or f.get("code") or "")
                    fname = str(f.get("name") or f.get("description") or "")
                    blob = json.dumps(f)
                    # Cerca codici IATA o coppie ORIG-DEST nelle regole della fee
                    for m in re.findall(r"\b([A-Z]{3})-([A-Z]{3})\b", blob):
                        if (
                            m[0] not in INTERLINE_HUBS
                            and m[1] not in INTERLINE_HUBS
                        ):
                            routes_in_fees.add(f"{m[0]}-{m[1]}")
                    for st in re.findall(
                        r'"(?:stationCode|origin|destination|locationCode)"\s*:\s*"([A-Z]{3})"',
                        blob,
                    ):
                        if st not in INTERLINE_HUBS:
                            stations_in_fees.add(st)

                    if any(
                        k in (fcode + " " + fname).upper()
                        for k in (
                            "QSR", "SALERNO", "MAD", "MADRID", "PRG", "PRAGA",
                            "LON", "STN", "LGW", "LHR", "ATH", "OTP", "BCN",
                            "MUNICIPAL", "BOARDING", "PASSENGER", "AIRPORT",
                        )
                    ):
                        fee_rows.append([fcode, fname[:60], blob[:140]])
                        log(f"   [FEE HIT] {fcode} | {fname[:50]}")
    except Exception as e:
        log(f"   [WARN fees] {e}")

    log(f"   Scali citati nelle regole fees: {sorted(stations_in_fees)}")
    if routes_in_fees:
        log(f"   Rotte citate nelle regole fees: {sorted(routes_in_fees)}")

    # 2. Equipment / Flotta / Settings
    extra_endpoints = [
        "/nsk/v1/resources/equipment",
        "/nsk/v1/resources/aircraft",
        "/nsk/v1/resources/productClasses",
        "/nsk/v1/settings/booking",
    ]
    for ep in extra_endpoints:
        try:
            r = sess.get(f"{BASE_DOTREZ}{ep}", timeout=10)
            log(f"   [GET] {ep} -> HTTP {r.status_code}")
            if r.status_code == 200:
                log(f"      Sample: {r.text[:260]}")
        except Exception:
            pass

    return fee_rows, sorted(stations_in_fees), sorted(routes_in_fees)


def walk_lowfare_any(node, out_dates):
    if isinstance(node, dict):
        dt = (
            node.get("date")
            or node.get("departureDate")
            or node.get("std")
        )
        if isinstance(dt, str) and len(dt) >= 10:
            # Controlla se il nodo contiene voli o prezzi
            has_val = False
            for k, v in node.items():
                kl = k.lower()
                if any(w in kl for w in ("amount", "price", "fare", "total")):
                    if isinstance(v, (int, float)) and v > 0:
                        has_val = True
                if isinstance(v, list) and len(v) > 0 and k != "errors":
                    has_val = True
            if has_val:
                out_dates.append(dt[:10])
        for v in node.values():
            walk_lowfare_any(v, out_dates)
    elif isinstance(node, list):
        for item in node:
            walk_lowfare_any(item, out_dates)


def lowfare_30d_sweep(sess, origin, dest, start_dt, end_dt, debug=False):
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
        if debug:
            log(
                f"   [DEBUG LOWFARE {origin}->{dest} {start_dt}] "
                f"HTTP {r.status_code} | {r.text[:300]}"
            )
        if r.status_code == 200:
            walk_lowfare_any(r.json(), dates_found)
    except Exception as e:
        if debug:
            log(f"   [DEBUG ERR] {e}")
    return sorted(set(dates_found))


def sweep_334_days_30d_chunks(sess):
    """Scansiona 11 mesi (Dic 2026 - Ott 2027) a finestre <= 30 giorni."""
    log("\n=== 3. SWEEP 334 GIORNI A BLOCCHI DA 30 GG (DIC 2026 - OTT 2027) ===")
    # Debug preliminare su rotta nota QSR-GOA ad aprile 2027
    lowfare_30d_sweep(sess, "QSR", "GOA", "2027-04-01", "2027-04-30", debug=True)

    target_pairs = [
        ("QSR", "LIN"), ("QSR", "MXP"), ("QSR", "TRN"), ("QSR", "TRS"),
        ("QSR", "GOA"), ("QSR", "CTA"), ("QSR", "PMO"), ("QSR", "OLB"),
        ("QSR", "CAG"), ("QSR", "VCE"), ("QSR", "PMI"), ("QSR", "IBZ"),
        ("QSR", "JMK"), ("QSR", "JTR"), ("QSR", "MAD"), ("QSR", "PRG"),
        ("QSR", "ATH"), ("QSR", "STN"), ("QSR", "LGW"),
        ("FCO", "MAD"), ("FCO", "PRG"), ("FCO", "ATH"), ("FCO", "OTP"),
        ("FCO", "BBU"), ("FCO", "BCM"), ("FCO", "BCN"), ("FCO", "IBZ"),
        ("FCO", "STN"), ("FCO", "LGW"), ("FCO", "LHR"),
        ("CIY", "PRG"), ("CIY", "MAD"), ("CIY", "OTP"), ("CIY", "MLA"),
        ("BGY", "FOG"), ("BGY", "CIY"), ("BGY", "CTA"),
    ]
    windows = [
        ("2026-12-01", "2026-12-31"),
        ("2027-01-01", "2027-01-31"),
        ("2027-02-01", "2027-02-28"),
        ("2027-03-01", "2027-03-27"),
        ("2027-03-28", "2027-04-26"),
        ("2027-04-27", "2027-05-26"),
        ("2027-05-27", "2027-06-25"),
        ("2027-06-26", "2027-07-25"),
        ("2027-07-26", "2027-08-24"),
        ("2027-08-25", "2027-09-23"),
        ("2027-09-24", "2027-10-30"),
    ]
    tasks = [
        (o, d, w1, w2)
        for (o, d) in target_pairs
        for (w1, w2) in windows
    ]
    results_by_route = {}
    with ThreadPoolExecutor(max_workers=25) as ex:
        futs = {
            ex.submit(lowfare_30d_sweep, sess, o, d, w1, w2): (o, d)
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
        log(f"   [LOWFARE HIT] {rt}: {len(uniq)} gg ({uniq[0]} -> {uniq[-1]})")
        summary.append([rt, len(uniq), uniq[0], uniq[-1]])
    return summary


def scan_web_frontend_bundles():
    """Ispeziona HTML, config JSON e bundle JS di book.aeroitalia.com e sito."""
    log("\n=== 4. SCANSIONE FRONTEND & BUNDLE JS AEROITALIA ===")
    web_sess = requests.Session()
    web_sess.headers.update({
        "user-agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        )
    })

    sites = [
        "https://book.aeroitalia.com/",
        "https://www.aeroitalia.com/",
    ]
    js_urls = set()
    frontend_hits = []

    for site in sites:
        try:
            r = web_sess.get(site, timeout=12)
            log(f"   [WEB] {site} -> HTTP {r.status_code} ({len(r.text)} B)")
            if r.status_code == 200:
                for src in re.findall(r'<script[^>]+src="([^"]+)"', r.text):
                    full_js = urljoin(site, src)
                    if "aeroitalia" in full_js or full_js.startswith(site):
                        js_urls.add(full_js)
        except Exception as e:
            log(f"   [WARN web] {site}: {e}")

    # Controlla anche eventuali file config/i18n comuni nelle SPA DotRez
    extra_configs = [
        "https://book.aeroitalia.com/assets/config/app.config.json",
        "https://book.aeroitalia.com/assets/i18n/it.json",
        "https://book.aeroitalia.com/assets/i18n/en.json",
    ]
    for cfg in extra_configs:
        try:
            r = web_sess.get(cfg, timeout=8)
            if r.status_code == 200 and len(r.text) > 50:
                log(f"   [CONFIG] {cfg} -> HTTP 200 ({len(r.text)} B)")
                js_urls.add(cfg)
        except Exception:
            pass

    keywords = [
        "QSR", "Salerno", "PRG", "Praga", "Prague", "MAD", "Madrid",
        "STN", "Stansted", "LGW", "Gatwick", "ATH", "Atene", "Athens",
        "castelli", "miti", "siesta", "fiesta", "summer 2027", "summer27",
    ]

    for u in sorted(js_urls)[:15]:
        try:
            r = web_sess.get(u, timeout=12)
            if r.status_code != 200:
                continue
            txt = r.text
            matched = [kw for kw in keywords if re.search(rf"\b{kw}\b", txt, re.I)]
            if matched:
                short_u = u.split("/")[-1][:45]
                log(f"   [BUNDLE HIT] {short_u}: {matched}")
                # Estrai uno snippet intorno a QSR, PRG o MAD se presenti
                for focus in ("QSR", "PRG", "MAD", "STN", "castelli", "siesta"):
                    m = re.search(rf".{{0,60}}\b{focus}\b.{{0,60}}", txt, re.I)
                    if m:
                        snip = m.group(0).replace("\n", " ").strip()
                        frontend_hits.append([short_u, focus, snip])
        except Exception:
            pass

    return frontend_hits


def write_forensic_sheet(
    spreadsheet,
    ts_str,
    active_stations,
    fee_rows,
    stations_in_fees,
    routes_in_fees,
    lowfare_hits,
    frontend_hits,
):
    if spreadsheet is None:
        log("[INFO] GOOGLE_CREDENTIALS_JSON non impostato.")
        return

    try:
        ws = spreadsheet.worksheet(FORENSIC_TAB)
    except gspread.WorksheetNotFound:
        ws = spreadsheet.add_worksheet(title=FORENSIC_TAB, rows=900, cols=6)

    def pad(row):
        r = list(row)
        while len(r) < 6:
            r.append("")
        return r[:6]

    mat = [
        pad([f"INDAGINE FORENSE LIVELLO 2 AEROITALIA ({ts_str})"]),
        pad(["1. LOWFARE SWEEP 334 GIORNI (DIC 2026 - OTT 2027)"]),
        pad(["Rotta", "Giorni_Trovati", "Prima_Data", "Ultima_Data"]),
    ]
    for r in (lowfare_hits or [["Nessun giorno trovato", 0, "-", "-"]]):
        mat.append(pad(r))

    mat.extend([pad([]), pad(["2. REGOLE FEES / TASSE & SCALI CONFIGURATI (128 KB)"])])
    mat.append(pad(["Scali_In_Fees", ", ".join(stations_in_fees)]))
    mat.append(pad(["Rotte_In_Fees", ", ".join(routes_in_fees) or "Nessuna"]))
    mat.append(pad(["Codice_Fee", "Descrizione", "Dettaglio_Regola"]))
    for fr in (fee_rows or [["Nessuna fee specifica rilevata"]]):
        mat.append(pad(fr))

    mat.extend([pad([]), pad(["3. INDIZI ESTRATTI DAI BUNDLE JS / CONFIG FRONTEND"])])
    mat.append(pad(["File_Bundle", "Keyword", "Contesto_Codice"]))
    for fh in (frontend_hits or [["Nessun match nei bundle JS pubblici"]]):
        mat.append(pad(fh))

    mat.extend([pad([]), pad(["4. TUTTE LE 65 STAZIONI ABILITATE (inActive=False)"])])
    mat.append(pad(["IATA", "Nome_Sito", "Ambito"]))
    for c, nm, amb in active_stations:
        mat.append(pad([c, nm, amb]))

    ws.clear()
    if len(mat) > ws.row_count:
        ws.add_rows(len(mat) - ws.row_count + 50)
    ws.update(
        values=mat,
        range_name=f"A1:F{len(mat)}",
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
    active_stations = inspect_active_stations(sess)
    fee_rows, stations_in_fees, routes_in_fees = deep_inspect_fees_and_resources(
        sess
    )
    lowfare_hits = sweep_334_days_30d_chunks(sess)
    frontend_hits = scan_web_frontend_bundles()

    write_forensic_sheet(
        spreadsheet,
        ts_str,
        active_stations,
        fee_rows,
        stations_in_fees,
        routes_in_fees,
        lowfare_hits,
        frontend_hits,
    )


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc(file=sys.stdout)
        sys.exit(1)
