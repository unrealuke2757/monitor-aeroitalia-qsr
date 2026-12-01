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


def extract_pairs_recursive(node, pairs_out, codes_out):
    """Estrae tutte le coppie origine-destinazione da qualsiasi JSON BFF."""
    if isinstance(node, dict):
        o = (
            node.get("origin")
            or node.get("originCode")
            or node.get("departureStation")
            or node.get("from")
            or node.get("code")
        )
        dests = (
            node.get("destinations")
            or node.get("arrivalStations")
            or node.get("routes")
            or node.get("to")
        )
        if isinstance(o, str) and len(o.strip()) == 3 and o.strip().isalpha():
            o_u = o.strip().upper()
            if o_u not in INTERLINE_HUBS:
                codes_out.add(o_u)
                if isinstance(dests, list):
                    for d_item in dests:
                        d_code = None
                        if isinstance(d_item, str) and len(d_item.strip()) == 3:
                            d_code = d_item.strip().upper()
                        elif isinstance(d_item, dict):
                            cand = (
                                d_item.get("code")
                                or d_item.get("destination")
                                or d_item.get("stationCode")
                                or d_item.get("iata")
                            )
                            if isinstance(cand, str) and len(cand.strip()) == 3:
                                d_code = cand.strip().upper()
                        if d_code and d_code not in INTERLINE_HUBS and d_code != o_u:
                            pairs_out.add((o_u, d_code))

        # Controlla anche coppie piatte {origin: X, destination: Y}
        d_single = (
            node.get("destination")
            or node.get("destinationCode")
            or node.get("arrivalStation")
            or node.get("travelLocationCode")
        )
        if (
            isinstance(o, str)
            and isinstance(d_single, str)
            and len(o.strip()) == 3
            and len(d_single.strip()) == 3
        ):
            o_u, d_u = o.strip().upper(), d_single.strip().upper()
            if o_u not in INTERLINE_HUBS and d_u not in INTERLINE_HUBS:
                pairs_out.add((o_u, d_u))

        for v in node.values():
            extract_pairs_recursive(v, pairs_out, codes_out)
    elif isinstance(node, list):
        for item in node:
            extract_pairs_recursive(item, pairs_out, codes_out)


def step1_inspect_search_mask_and_bff(sess):
    """Interroga searchMask e tutti gli endpoint ClientConfigurations BFF."""
    log("=== 1. ISPEZIONE SEARCHMASK & CLIENT CONFIGURATIONS BFF ===")
    bff_endpoints = [
        ("POST", f"{BASE_MOBILE}/ClientConfigurations/v2/searchMask", {}),
        ("GET", f"{BASE_MOBILE}/ClientConfigurations/v2/searchMask", None),
        ("POST", f"{BASE_MOBILE}/ClientConfigurations/v1/searchMask", {}),
        ("GET", f"{BASE_MOBILE}/ClientConfigurations/v1/destinations", None),
        ("GET", f"{BASE_MOBILE}/ClientConfigurations/v2/destinations", None),
        ("GET", f"{BASE_MOBILE}/ClientConfigurations/v1/routes", None),
        ("GET", f"{BASE_MOBILE}/ClientConfigurations/v2/routes", None),
        ("GET", f"{BASE_MOBILE}/ClientConfigurations/v1/airports", None),
        ("GET", f"{BASE_MOBILE}/ClientConfigurations/v2/airports", None),
    ]

    mask_pairs = set()
    mask_codes = set()
    raw_samples = []

    for method, url, body in bff_endpoints:
        try:
            if method == "POST":
                r = sess.post(url, json=body, timeout=12)
            else:
                r = sess.get(url, timeout=12)
            short_u = url.split("mobileappprod-api")[-1]
            log(f"   [{method}] {short_u} -> HTTP {r.status_code} ({len(r.text)} B)")
            if r.status_code == 200 and len(r.text) > 10:
                raw_samples.append((short_u, r.text[:400]))
                try:
                    data = r.json()
                    extract_pairs_recursive(data, mask_pairs, mask_codes)
                except Exception:
                    pass
        except Exception as e:
            log(f"   [ERR] {url}: {e}")

    log(f"   Scali estratti da searchMask: {sorted(mask_codes)}")
    log(f"   Coppie estratti da searchMask: {len(mask_pairs)}")
    for o, d in sorted(mask_pairs):
        if o in FOCUS_CODES or d in FOCUS_CODES:
            log(f"   [SEARCHMASK HIT] {o} -> {d}")

    return sorted(mask_pairs), sorted(mask_codes), raw_samples


def step2_inspect_public_website_cms():
    """Legge www.aeroitalia.com, sitemap.xml e JSON interni del sito."""
    log("\n=== 2. SCANSIONE CMS, SITEMAP & ROTTE SU WWW.AEROITALIA.COM ===")
    web = requests.Session()
    web.headers.update({
        "user-agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "accept-language": "it-IT,it;q=0.9,en;q=0.8",
    })

    urls_to_check = [
        "https://www.aeroitalia.com/",
        "https://www.aeroitalia.com/sitemap.xml",
        "https://www.aeroitalia.com/sitemap_index.xml",
        "https://www.aeroitalia.com/robots.txt",
        "https://www.aeroitalia.com/it/destinazioni",
        "https://www.aeroitalia.com/en/destinations",
    ]
    cms_hits = []
    seen_hits = set()

    for u in urls_to_check:
        try:
            r = web.get(u, timeout=12)
            log(f"   [WEB] {u} -> HTTP {r.status_code} ({len(r.text)} B)")
            if r.status_code != 200:
                continue
            txt = r.text

            # Cerca slug rotte o citta negli URL / JSON della pagina
            for pattern in (
                r"https?://www\.aeroitalia\.com/[^\s\"'<>]+",
                r'"(?:slug|url|path|route|destination|origin)"\s*:\s*"([^"]+)"',
            ):
                for m in re.findall(pattern, txt, re.I):
                    low = m.lower()
                    if any(
                        kw in low
                        for kw in (
                            "salerno", "qsr", "madrid", "mad", "praga", "prg",
                            "prague", "atene", "athena", "ath", "londra",
                            "london", "stn", "lgw", "lhr", "bucarest", "otp",
                            "bacau", "bcm", "volo", "voli", "flight", "destin",
                        )
                    ):
                        clean = m[:120]
                        if clean not in seen_hits:
                            seen_hits.add(clean)
                            cms_hits.append([u.replace("https://www.aeroitalia.com", ""), clean])
        except Exception as e:
            log(f"   [WARN web] {u}: {e}")

    for src, val in cms_hits[:40]:
        log(f"   [CMS HIT] {src} -> {val}")
    return cms_hits


def step3_deep_resources_traces(sess):
    """Cerca tracce residue di QSR/MAD/PRG/STN in ssrs, fees, stations e markets."""
    log("\n=== 3. TRACCE RESIDUE IN SSRS (47KB), FEES (128KB) E STATIONS ===")
    resource_traces = []

    for ep in (
        "/nsk/v1/resources/ssrs",
        "/nsk/v1/resources/fees",
        "/nsk/v1/resources/bundles",
        "/nsk/v1/settings/booking",
    ):
        try:
            r = sess.get(f"{BASE_DOTREZ}{ep}", timeout=12)
            if r.status_code != 200:
                continue
            txt = r.text
            for code in sorted(FOCUS_CODES):
                # Cerca il codice IATA come valore JSON esatto
                matches = re.findall(rf'.{{0,45}}"{code}".{{0,45}}', txt)
                if matches:
                    snip = matches[0].replace("\n", " ").strip()
                    resource_traces.append([ep, code, len(matches), snip])
                    log(f"   [TRACE {ep}] {code} ({len(matches)} occorrenze): {snip[:90]}")
        except Exception as e:
            log(f"   [WARN {ep}] {e}")

    # Confronta i campi completi delle stazioni QSR, MAD, PRG, ATH, STN, LGW
    try:
        r_st = sess.get(f"{BASE_DOTREZ}/nsk/v1/resources/stations", timeout=15)
        if r_st.status_code == 200:
            raw = r_st.json()
            items = raw.get("data") if isinstance(raw, dict) else raw
            for it in items or []:
                if not isinstance(it, dict):
                    continue
                c = str(it.get("stationCode") or it.get("code") or "").upper()
                if c in ("QSR", "MAD", "PRG", "ATH", "OTP", "STN", "LGW", "LHR"):
                    log(f"   [STATION RAW {c}] {json.dumps(it, ensure_ascii=False)}")
    except Exception:
        pass

    return resource_traces


def step4_lowfare_v3_criteria(sess):
    """Chiama /nsk/v3/availability/lowfare con il blocco criteria richiesto."""
    log("\n=== 4. TEST /nsk/v3/availability/lowfare CON SCHEMA CRITERIA ===")
    url = f"{BASE_DOTREZ}/nsk/v3/availability/lowfare"
    test_pairs = [
        ("QSR", "GOA"), ("QSR", "LIN"), ("QSR", "MXP"), ("QSR", "TRN"),
        ("QSR", "TRS"), ("QSR", "CTA"), ("QSR", "OLB"), ("QSR", "CAG"),
        ("QSR", "MAD"), ("QSR", "PRG"), ("QSR", "ATH"), ("QSR", "STN"),
        ("FCO", "MAD"), ("FCO", "PRG"), ("FCO", "ATH"), ("FCO", "OTP"),
        ("CIY", "PRG"), ("CIY", "MAD"), ("BGY", "FOG"), ("BGY", "CIY"),
    ]
    v3_hits = []

    for idx, (o, d) in enumerate(test_pairs):
        payload = {
            "criteria": [
                {
                    "stations": {
                        "originStationCodes": [o],
                        "destinationStationCodes": [d],
                    },
                    "dates": {
                        "beginDate": "2027-04-01",
                        "endDate": "2027-07-31",
                    },
                }
            ],
            "passengers": {"types": [{"type": "ADT", "count": 1}]},
            "codes": {"currencyCode": "EUR"},
        }
        try:
            r = sess.post(url, json=payload, timeout=10)
            if idx == 0:
                log(f"   [DEBUG V3 QSR-GOA] HTTP {r.status_code} | {r.text[:220]}")
            if r.status_code == 200 and '"departureDate"' in r.text:
                v3_hits.append([f"{o}-{d}", "2027-04 -> 2027-07", r.text[:160]])
                log(f"   [V3 LOWFARE HIT] {o}-{d}")
        except Exception:
            pass

    return v3_hits


def write_traces_sheet(
    spreadsheet, ts_str, mask_pairs, mask_codes, cms_hits, resource_traces, v3_hits
):
    if spreadsheet is None:
        log("[INFO] GOOGLE_CREDENTIALS_JSON non impostato.")
        return

    try:
        ws = spreadsheet.worksheet(TRACE_TAB)
    except gspread.WorksheetNotFound:
        ws = spreadsheet.add_worksheet(title=TRACE_TAB, rows=800, cols=6)

    def pad(row):
        r = list(row)
        while len(r) < 6:
            r.append("")
        return r[:6]

    qsr_mask = [f"{o}-{d}" for (o, d) in mask_pairs if "QSR" in (o, d)]
    qsr_traces = [t for t in resource_traces if t[1] == "QSR"]

    mat = [
        pad([f"1. QSR - TRACCE RESIDUE CARICAMENTO ({ts_str})"]),
        pad(["Fonte", "Dettaglio", "Valore"]),
        pad(["SearchMask_QSR", ", ".join(qsr_mask) or "Nessuna coppia QSR in searchMask"]),
    ]
    for qt in qsr_traces:
        mat.append(pad(["Risorsa_DotRez", qt[0], qt[3]]))

    mat.extend([pad([]), pad(["2. TUTTE LE COPPIE ESTRATTE DA SEARCHMASK BFF"])])
    mat.append(pad(["Origine", "Destinazione", "Focus_Target"]))
    for o, d in mask_pairs:
        flag = "TARGET" if (o in FOCUS_CODES or d in FOCUS_CODES) else ""
        mat.append(pad([o, d, flag]))
    if not mask_pairs:
        mat.append(pad(["Nessuna coppia estratta da searchMask", ", ".join(mask_codes), ""]))

    mat.extend([pad([]), pad(["3. TRACCE IN SSRS / FEES / BUNDLES / SETTINGS"])])
    mat.append(pad(["Endpoint", "Codice_IATA", "Occorrenze", "Contesto_JSON"]))
    for rt in (resource_traces or [["Nessuna traccia extra", "-", 0, "-"]]):
        mat.append(pad(rt))

    mat.extend([pad([]), pad(["4. ROTTE / URL ESTRATTI DA WWW.AEROITALIA.COM (CMS/SITEMAP)"])])
    mat.append(pad(["Pagina_Sorgente", "URL_o_Slug_Trovato"]))
    for ch in (cms_hits or [["Nessun match CMS", "-"]]):
        mat.append(pad(ch))

    mat.extend([pad([]), pad(["5. RISULTATI LOWFARE V3 (SCHEMA CRITERIA)"])])
    mat.append(pad(["Rotta", "Finestra", "Risposta"]))
    for vh in (v3_hits or [["Nessun hit extra su v3", "-", "-"]]):
        mat.append(pad(vh))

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
    mask_pairs, mask_codes, _ = step1_inspect_search_mask_and_bff(sess)
    cms_hits = step2_inspect_public_website_cms()
    resource_traces = step3_deep_resources_traces(sess)
    v3_hits = step4_lowfare_v3_criteria(sess)

    write_traces_sheet(
        spreadsheet,
        ts_str,
        mask_pairs,
        mask_codes,
        cms_hits,
        resource_traces,
        v3_hits,
    )


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc(file=sys.stdout)
        sys.exit(1)
