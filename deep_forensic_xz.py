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
    adapter = HTTPAdapter(pool_connections=15, pool_maxsize=15, max_retries=1)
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


def inspect_product_classes_and_cultures(sess):
    """Legge tutte le productClasses e le stringhe custom in cultures."""
    log("=== 1. ANALISI PRODUCT CLASSES & CULTURES DOTREZ ===")
    pclasses = []
    try:
        r = sess.get(f"{BASE_DOTREZ}/nsk/v1/resources/productClasses", timeout=10)
        if r.status_code == 200:
            raw = r.json()
            items = raw.get("data") if isinstance(raw, dict) else raw
            if isinstance(items, list):
                for it in items:
                    if isinstance(it, dict):
                        code = str(it.get("productClassCode") or "")
                        name = str(it.get("name") or "")
                        inact = str(it.get("inActive"))
                        pclasses.append([code, name, inact])
                        log(f"   [CLASS] {code} -> {name} (inActive={inact})")
    except Exception as e:
        log(f"   [WARN productClasses] {e}")

    culture_hits = []
    try:
        r = sess.get(f"{BASE_DOTREZ}/nsk/v1/resources/cultures", timeout=10)
        if r.status_code == 200:
            txt = r.text
            for kw in ("QSR", "Salerno", "PRG", "Praga", "MAD", "Madrid", "STN", "LGW"):
                if re.search(rf"\b{kw}\b", txt, re.I):
                    culture_hits.append(kw)
            log(f"   Keyword trovate in cultures: {culture_hits}")
    except Exception as e:
        log(f"   [WARN cultures] {e}")

    return pclasses, culture_hits


def inspect_active_stations(sess):
    """Estrae le 65 stazioni abilitate (inActive=False) con il nome esatto."""
    log("\n=== 2. STAZIONI ABILITATE IN NAVITAIRE (inActive=False) ===")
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
    log(f"Totale stazioni abilitate: {len(active_stations)}")
    return active_stations


def walk_lowfare_dates(node, out_dates):
    if isinstance(node, dict):
        dt = node.get("date") or node.get("departureDate")
        if isinstance(dt, str) and len(dt) >= 10:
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
            walk_lowfare_dates(v, out_dates)
    elif isinstance(node, list):
        for item in node:
            walk_lowfare_dates(item, out_dates)


def detect_working_lowfare_endpoint(sess):
    """Testa gli endpoint lowfare standard DotRez su QSR-GOA ad aprile 2027."""
    log("\n=== 3. RICERCA ENDPOINT LOWFARE ATTIVO SU APIM ===")
    payload_criteria = {
        "criteria": [
            {
                "stations": {
                    "originStationCodes": ["QSR"],
                    "destinationStationCodes": ["GOA"],
                },
                "dates": {
                    "beginDate": "2027-04-01",
                    "endDate": "2027-04-30",
                },
            }
        ],
        "passengers": {"types": [{"type": "ADT", "count": 1}]},
        "codes": {"currencyCode": "EUR"},
    }
    candidates = [
        "/nsk/v4/availability/lowfare",
        "/nsk/v3/availability/lowfare",
        "/nsk/v1/availability/lowfare",
    ]
    for ep in candidates:
        try:
            r = sess.post(f"{BASE_DOTREZ}{ep}", json=payload_criteria, timeout=10)
            log(f"   [TEST] {ep} -> HTTP {r.status_code}")
            if r.status_code == 200:
                dts = []
                walk_lowfare_dates(r.json(), dts)
                if dts:
                    log(f"   [OK] Endpoint lowfare attivo: {ep} ({len(set(dts))} gg)")
                    return ep
        except Exception as e:
            log(f"   [ERR] {ep}: {e}")

    log("   Nessun endpoint lowfare esposto: attivo fallback search/simple.")
    return None


def lowfare_window(sess, ep, origin, dest, start_dt, end_dt):
    payload = {
        "criteria": [
            {
                "stations": {
                    "originStationCodes": [origin],
                    "destinationStationCodes": [dest],
                },
                "dates": {"beginDate": start_dt, "endDate": end_dt},
            }
        ],
        "passengers": {"types": [{"type": "ADT", "count": 1}]},
        "codes": {"currencyCode": "EUR"},
    }
    dts = []
    try:
        r = sess.post(f"{BASE_DOTREZ}{ep}", json=payload, timeout=10)
        if r.status_code == 200:
            walk_lowfare_dates(r.json(), dts)
    except Exception:
        pass
    return sorted(set(dts))


def simple_has_flight(sess, origin, dest, probe_dt):
    url = f"{BASE_DOTREZ}/nsk/v4/availability/search/simple"
    payload = {
        "origin": origin,
        "destination": dest,
        "beginDate": probe_dt,
        "passengers": {"types": [{"type": "ADT", "count": 1}]},
        "codes": {"currencyCode": "EUR"},
        "taxesAndFees": 2,
    }
    try:
        r = sess.post(url, json=payload, timeout=8)
        if r.status_code == 200 and '"sold"' in r.text:
            return (origin, dest, probe_dt)
    except Exception:
        pass
    return None


def sweep_334_days_real(sess, lowfare_ep):
    """Scansiona tutti i 334 giorni (Dic 2026 - Ott 2027) sulle rotte target."""
    log("\n=== 4. SWEEP COMPLETO 334 GIORNI (DIC 2026 - OTT 2027) ===")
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

    results_by_route = {}

    if lowfare_ep:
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
        with ThreadPoolExecutor(max_workers=12) as ex:
            futs = {
                ex.submit(lowfare_window, sess, lowfare_ep, o, d, w1, w2): (o, d)
                for (o, d, w1, w2) in tasks
            }
            for fut in as_completed(futs):
                o, d = futs[fut]
                dts = fut.result()
                if dts:
                    results_by_route.setdefault(f"{o}-{d}", []).extend(dts)
    else:
        # Fallback: campiona ogni 3 giorni su tutti i 334 giorni (112 date x 37 rotte)
        d0 = date(2026, 12, 1)
        d1 = date(2027, 10, 30)
        sample_dates = []
        cur = d0
        while cur <= d1:
            sample_dates.append(cur.strftime("%Y-%m-%d"))
            cur += timedelta(days=3)

        tasks = [(o, d, dt) for (o, d) in target_pairs for dt in sample_dates]
        log(f"   Esecuzione fallback search/simple ({len(tasks)} test)...")
        with ThreadPoolExecutor(max_workers=12) as ex:
            futs = [
                ex.submit(simple_has_flight, sess, o, d, dt)
                for (o, d, dt) in tasks
            ]
            for fut in as_completed(futs):
                res = fut.result()
                if res:
                    o, d, dt = res
                    results_by_route.setdefault(f"{o}-{d}", []).append(dt)

    summary = []
    for rt, dts in sorted(results_by_route.items()):
        uniq = sorted(set(dts))
        log(f"   [HIT] {rt}: {len(uniq)} date ({uniq[0]} -> {uniq[-1]})")
        summary.append([rt, len(uniq), uniq[0], uniq[-1]])
    return summary


def write_forensic_sheet(
    spreadsheet, ts_str, lowfare_hits, pclasses, culture_hits, active_stations
):
    if spreadsheet is None:
        log("[INFO] GOOGLE_CREDENTIALS_JSON non impostato.")
        return

    try:
        ws = spreadsheet.worksheet(FORENSIC_TAB)
    except gspread.WorksheetNotFound:
        ws = spreadsheet.add_worksheet(title=FORENSIC_TAB, rows=600, cols=6)

    def pad(row):
        r = list(row)
        while len(r) < 6:
            r.append("")
        return r[:6]

    mat = [
        pad([f"INDAGINE FORENSE LIVELLO 3 AEROITALIA ({ts_str})"]),
        pad(["1. SWEEP 334 GIORNI (DIC 2026 - OTT 2027)"]),
        pad(["Rotta", "Date_Trovate", "Prima_Data", "Ultima_Data"]),
    ]
    for r in (lowfare_hits or [["Nessuna data trovata", 0, "-", "-"]]):
        mat.append(pad(r))

    mat.extend([pad([]), pad(["2. CLASSI TARIFFARIE & PRODUCT CLASSES CONFIGURATE"])])
    mat.append(pad(["Codice_Classe", "Nome_Classe", "inActive"]))
    for pc in (pclasses or [["Nessuna classe", "-", "-"]]):
        mat.append(pad(pc))
    mat.append(pad(["Keyword_In_Cultures", ", ".join(culture_hits) or "Nessuna"]))

    mat.extend([pad([]), pad(["3. TUTTE LE 65 STAZIONI ABILITATE (inActive=False)"])])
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
    pclasses, culture_hits = inspect_product_classes_and_cultures(sess)
    active_stations = inspect_active_stations(sess)
    lowfare_ep = detect_working_lowfare_endpoint(sess)
    lowfare_hits = sweep_334_days_real(sess, lowfare_ep)

    write_forensic_sheet(
        spreadsheet,
        ts_str,
        lowfare_hits,
        pclasses,
        culture_hits,
        active_stations,
    )


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc(file=sys.stdout)
        sys.exit(1)
