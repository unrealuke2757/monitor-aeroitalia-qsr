import json
import os
import re
import sys
import traceback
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

INTERLINE_HUBS = {
    "DOH", "AUH", "ATL", "BOS", "DTW", "JFK", "MSP",
}

FOCUS_CODES = {
    "QSR", "MAD", "PRG", "ATH", "OTP", "BBU", "BCM",
    "STN", "LGW", "LHR", "LTN", "SEN", "BCN", "IBZ",
    "PMI", "JMK", "JTR", "HER", "RHO", "CFU", "ZTH",
    "BRQ", "RLG", "LUZ", "TBS", "MLA", "BGY", "FOG",
}


def log(msg):
    print(msg, flush=True)


def make_session(token=None):
    sess = requests.Session()
    adapter = HTTPAdapter(pool_connections=20, pool_maxsize=20, max_retries=1)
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


def collect_iata_codes(node, out_set):
    if isinstance(node, str):
        s = node.strip().upper()
        if len(s) == 3 and s.isalpha() and s not in INTERLINE_HUBS and s != "EUR":
            out_set.add(s)
    elif isinstance(node, list):
        for item in node:
            collect_iata_codes(item, out_set)
    elif isinstance(node, dict):
        for k, v in node.items():
            if k in ("currencyCode", "countryCode", "cultureCode", "language"):
                continue
            collect_iata_codes(v, out_set)


def parse_search_mask_any_schema(data):
    """Decodifica qualsiasi struttura JSON restituita da searchMask (51 KB)."""
    pairs = set()

    def walk(node):
        if isinstance(node, dict):
            # Caso 1: mappa diretta {"QSR": ["LIN", "MXP", ...]}
            for k, v in node.items():
                ku = str(k).strip().upper()
                if len(ku) == 3 and ku.isalpha() and ku not in INTERLINE_HUBS:
                    if isinstance(v, (list, dict)):
                        dest_codes = set()
                        collect_iata_codes(v, dest_codes)
                        for dc in dest_codes:
                            if dc != ku:
                                pairs.add((ku, dc))

            # Caso 2: oggetto stazione con codice + liste/sotto-oggetti collegati
            orig_cand = None
            for key_name in (
                "stationCode", "origin", "originCode", "code", "iata", "airportCode"
            ):
                val = node.get(key_name)
                if isinstance(val, str) and len(val.strip()) == 3 and val.strip().isalpha():
                    orig_cand = val.strip().upper()
                    break

            if orig_cand and orig_cand not in INTERLINE_HUBS:
                for k, v in node.items():
                    if k in (
                        "stationCode", "origin", "originCode", "code",
                        "iata", "airportCode", "currencyCode", "countryCode",
                        "cityCode", "macCode", "timeZoneCode",
                    ):
                        continue
                    if isinstance(v, (list, dict)):
                        dest_codes = set()
                        collect_iata_codes(v, dest_codes)
                        for dc in dest_codes:
                            if dc != orig_cand:
                                pairs.add((orig_cand, dc))

            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(data)
    return sorted(pairs)


def step1_decode_search_mask(sess):
    log("=== 1. DECODIFICA COMPLETA SEARCHMASK (51 KB) ===")
    url = f"{BASE_MOBILE}/ClientConfigurations/v2/searchMask"
    r = sess.post(url, json={}, timeout=15)
    log(f"[POST] searchMask -> HTTP {r.status_code} ({len(r.text)} B)")
    if r.status_code != 200:
        return []

    raw_txt = r.text
    # Stampa un campione intorno a QSR e MAD per vedere lo schema esatto
    for target in ("QSR", "MAD", "PRG"):
        m = re.search(rf'.{{0,120}}"{target}".{{0,220}}', raw_txt)
        if m:
            snip = m.group(0).replace("\n", " ")
            log(f"   [SCHEMA {target}] {snip}")

    data = r.json()
    pairs = parse_search_mask_any_schema(data)
    log(f"Totale coppie estratte da searchMask: {len(pairs)}")

    for o, d in pairs:
        if o in FOCUS_CODES or d in FOCUS_CODES:
            log(f"   [SEARCHMASK] {o} -> {d}")
    return pairs


def step2_audit_manually_edited_inactive_stations(sess):
    """Trova tutte le stazioni inActive=True toccate manualmente (come STN)."""
    log("\n=== 2. AUDIT STAZIONI INACTIVE=TRUE MODIFICATE DA AEROITALIA ===")
    r = sess.get(f"{BASE_DOTREZ}/nsk/v1/resources/stations", timeout=15)
    edited_inactive = []
    if r.status_code != 200:
        return edited_inactive

    raw = r.json()
    items = raw.get("data") if isinstance(raw, dict) else raw
    for it in items or []:
        if not isinstance(it, dict):
            continue
        if it.get("inActive") is not True:
            continue
        code = str(it.get("stationCode") or "").upper()
        if len(code) != 3 or code in INTERLINE_HUBS:
            continue
        name = str(it.get("shortName") or "")
        curr = str(it.get("currencyCode") or "")
        cult = str(it.get("cultureCode") or "")
        cls = str(it.get("class") or "").strip()
        loc = it.get("locationDetails") or {}
        cc = str(loc.get("countryCode") or "")

        # Criteri di modifica manuale: nome italiano (Londra-, ecc.), valuta EUR fuori Eurozona, o class/culture custom
        is_edited = (
            "londra" in name.lower()
            or "praga" in name.lower()
            or "atena" in name.lower()
            or (cc == "GB" and curr == "EUR")
            or cult == "it-IT"
            or (cls and cls not in ("", "\u0000"))
        )
        if is_edited:
            edited_inactive.append([code, name, cc, curr, cult, cls])
            log(
                f"   [EDITED INACTIVE] {code} ({name}) | cc={cc} | "
                f"curr={curr} | cult={cult} | class={cls}"
            )
    return edited_inactive


def walk_v3_dates(node, out_list):
    if isinstance(node, dict):
        dt = node.get("departureDate") or node.get("date")
        if isinstance(dt, str) and len(dt) >= 10:
            price = (
                node.get("fareAmount")
                or node.get("price")
                or node.get("totalAmount")
                or 0
            )
            no_fl = node.get("noFlights")
            if no_fl is False or (isinstance(price, (int, float)) and price > 0):
                out_list.append((dt[:10], price))
        for v in node.values():
            walk_v3_dates(v, out_list)
    elif isinstance(node, list):
        for item in node:
            walk_v3_dates(item, out_list)


def step3_lowfare_v3_flat_criteria(sess):
    """Chiama /nsk/v3/availability/lowfare con originStationCodes flat in criteria."""
    log("\n=== 3. TEST /nsk/v3/availability/lowfare (CRITERIA FLAT) ===")
    url = f"{BASE_DOTREZ}/nsk/v3/availability/lowfare"
    test_pairs = [
        ("QSR", "GOA"), ("QSR", "LIN"), ("QSR", "MXP"), ("QSR", "TRN"),
        ("QSR", "TRS"), ("QSR", "CTA"), ("QSR", "OLB"), ("QSR", "CAG"),
        ("QSR", "MAD"), ("QSR", "PRG"), ("QSR", "ATH"), ("QSR", "STN"),
        ("FCO", "MAD"), ("FCO", "PRG"), ("FCO", "ATH"), ("FCO", "OTP"),
        ("CIY", "PRG"), ("CIY", "MAD"), ("BGY", "FOG"), ("BGY", "CIY"),
    ]
    v3_rows = []

    for idx, (o, d) in enumerate(test_pairs):
        payload = {
            "criteria": [
                {
                    "originStationCodes": [o],
                    "destinationStationCodes": [d],
                    "beginDate": "2027-04-01",
                    "endDate": "2027-07-31",
                }
            ],
            "passengers": {"types": [{"type": "ADT", "count": 1}]},
            "codes": {"currencyCode": "EUR"},
        }
        try:
            r = sess.post(url, json=payload, timeout=10)
            if idx == 0:
                log(f"   [DEBUG V3 QSR-GOA] HTTP {r.status_code} | {r.text[:260]}")
            if r.status_code == 200:
                hits = []
                walk_v3_dates(r.json(), hits)
                if hits:
                    dts = sorted({h[0] for h in hits})
                    v3_rows.append([f"{o}-{d}", len(dts), dts[0], dts[-1]])
                    log(f"   [V3 HIT] {o}-{d}: {len(dts)} gg ({dts[0]} -> {dts[-1]})")
        except Exception:
            pass

    return v3_rows


def write_traces_sheet(spreadsheet, ts_str, mask_pairs, edited_inactive, v3_rows):
    if spreadsheet is None:
        log("[INFO] GOOGLE_CREDENTIALS_JSON non impostato.")
        return

    try:
        ws = spreadsheet.worksheet(TRACE_TAB)
    except gspread.WorksheetNotFound:
        ws = spreadsheet.add_worksheet(title=TRACE_TAB, rows=1200, cols=6)

    def pad(row):
        r = list(row)
        while len(r) < 6:
            r.append("")
        return r[:6]

    qsr_mask = [f"{o}-{d}" for (o, d) in mask_pairs if "QSR" in (o, d)]
    qsr_v3 = [r for r in v3_rows if "QSR" in r[0]]

    mat = [
        pad([f"1. QSR - DATI ESTRATTI DA SEARCHMASK & LOWFARE V3 ({ts_str})"]),
        pad(["Fonte", "Dettaglio", "Valore_1", "Valore_2"]),
        pad([
            "SearchMask_QSR",
            f"{len(qsr_mask)} rotte configurate",
            ", ".join(qsr_mask) or "Nessuna",
        ]),
    ]
    for qv in qsr_v3:
        mat.append(pad(["LowFare_V3", qv[0], f"{qv[1]} giorni", f"{qv[2]} -> {qv[3]}"]))

    mat.extend([pad([]), pad(["2. TUTTE LE COPPIE ESTRATTE DA SEARCHMASK BFF (51 KB)"])])
    mat.append(pad(["Origine", "Destinazione", "Focus_Target"]))
    for o, d in mask_pairs:
        flag = "TARGET" if (o in FOCUS_CODES or d in FOCUS_CODES) else ""
        mat.append(pad([o, d, flag]))
    if not mask_pairs:
        mat.append(pad(["Nessuna coppia estratta", "-", "-"]))

    mat.extend([pad([]), pad(["3. STAZIONI INACTIVE=TRUE MODIFICATE MANUALMENTE (ES. STN)"])])
    mat.append(pad(["IATA", "Nome_Sito", "Paese", "Valuta", "Culture", "Class"]))
    for ei in (edited_inactive or [["Nessuna stazione inactive modificata"]]):
        mat.append(pad(ei))

    mat.extend([pad([]), pad(["4. RISULTATI LOWFARE V3 (APR - LUG 2027)"])])
    mat.append(pad(["Rotta", "Giorni_Trovati", "Prima_Data", "Ultima_Data"]))
    for vr in (v3_rows or [["Nessun hit extra su v3", 0, "-", "-"]]):
        mat.append(pad(vr))

    ws.clear()
    if len(mat) > ws.row_count:
        ws.add_rows(len(mat) - ws.row_count + 50)
    ws.update(
        values=mat,
        range_name=f"A1:F{len(mat)}",
        value_input_option="USER_ENTERED",
    )
    log(f"[OK] Scritta indagine completa nella scheda '{TRACE_TAB}'.")


def main():
    ts_str = datetime.now(ROME_TZ).strftime("%Y-%m-%d %H:%M")
    sess = make_session()
    token = get_token(sess)
    sess.headers.update({"authorization": token})
    log(f"[OK] Token ottenuto ({ts_str})\n")

    spreadsheet = get_spreadsheet()
    mask_pairs = step1_decode_search_mask(sess)
    edited_inactive = step2_audit_manually_edited_inactive_stations(sess)
    v3_rows = step3_lowfare_v3_flat_criteria(sess)

    write_traces_sheet(
        spreadsheet,
        ts_str,
        mask_pairs,
        edited_inactive,
        v3_rows,
    )


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc(file=sys.stdout)
        sys.exit(1)
