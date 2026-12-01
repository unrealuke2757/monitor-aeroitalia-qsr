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
TAB_L4 = "Forensic_Livello4_XZ"

IT_AIRPORTS = {
    "FCO", "CIA", "LIN", "MXP", "BGY", "CTA", "PMO",
    "CAG", "OLB", "AHO", "QSR", "NAP", "TPS", "PNL",
    "LMP", "CIY", "PEG", "AOI", "VCE", "TSF", "VRN",
    "BLQ", "FLR", "PSA", "TRN", "GOA", "TRS", "BRI",
    "BDS", "SUF", "REG", "CRV", "PSR", "RMI", "FRL",
    "FOG", "CUF", "PMF", "VBS",
}

INTERLINE_HUBS = {
    "DOH", "AUH", "ATL", "BOS", "DTW", "JFK", "MSP",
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


def layer1_playwright_recon():
    """Usa Chromium headless per bypassare Cloudflare e catturare API/JS."""
    log("=== 1. PLAYWRIGHT HEADLESS RECON (BYPASS CLOUDFLARE) ===")
    discovered_apis = set()
    bundle_hits = []

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        log("   [INFO] Playwright non installato nel workflow: salto Layer 1.")
        return [], []

    keywords = [
        "QSR", "Salerno", "PRG", "Praga", "MAD", "Madrid",
        "STN", "Stansted", "LGW", "Gatwick", "ATH", "Atene",
        "TBS", "Tbilisi", "BRQ", "Brno", "RLG", "Rostock",
    ]

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage"],
            )
            context = browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                ),
                locale="it-IT",
            )
            page = context.new_page()

            def on_response(resp):
                url = resp.url
                if "azure-api.net" in url:
                    short_u = url.split("azure-api.net")[-1].split("?")[0]
                    discovered_apis.add(
                        f"{resp.request.method} {short_u} -> {resp.status}"
                    )
                elif resp.status == 200 and any(
                    ext in url for ext in (".js", ".json")
                ):
                    try:
                        txt = resp.text()
                        if len(txt) < 2_500_000:
                            found_kw = [
                                kw
                                for kw in keywords
                                if re.search(rf"\b{kw}\b", txt, re.I)
                            ]
                            if found_kw:
                                fname = url.split("/")[-1].split("?")[0][:45]
                                m = re.search(
                                    rf".{{0,50}}\b{found_kw[0]}\b.{{0,50}}",
                                    txt,
                                    re.I,
                                )
                                snip = (
                                    m.group(0).replace("\n", " ").strip()
                                    if m
                                    else ""
                                )
                                bundle_hits.append(
                                    [fname, ", ".join(found_kw), snip]
                                )
                    except Exception:
                        pass

            page.on("response", on_response)

            for target_url in (
                "https://book.aeroitalia.com/",
                "https://www.aeroitalia.com/",
            ):
                try:
                    page.goto(target_url, wait_until="domcontentloaded", timeout=25000)
                    page.wait_for_timeout(7000)
                    title = page.title()
                    log(f"   [PAGE] {target_url} -> title='{title}'")
                except Exception as e:
                    log(f"   [WARN page] {target_url}: {e}")

            browser.close()
    except Exception as e:
        log(f"   [WARN playwright] {e}")

    for api in sorted(discovered_apis):
        log(f"   [API INTERCEPT] {api}")
    for bh in bundle_hits[:15]:
        log(f"   [JS HIT] {bh[0]} -> {bh[1]}")

    return sorted(discovered_apis), bundle_hits


def layer2_unlock_v3_and_flight_status(sess):
    """Testa /nsk/v3/availability/lowfare (flat) e flightStatus O&D."""
    log("\n=== 2. SBLOCCO ENDPOINT LOWFARE V3 & FLIGHT STATUS O&D ===")
    hits = []

    # 1. Prova varianti payload per /nsk/v3/availability/lowfare
    v3_url = f"{BASE_DOTREZ}/nsk/v3/availability/lowfare"
    v3_payloads = [
        {
            "origin": "QSR",
            "destination": "GOA",
            "beginDate": "2027-04-01",
            "endDate": "2027-04-30",
            "passengers": {"types": [{"type": "ADT", "count": 1}]},
            "currencyCode": "EUR",
        },
        {
            "origin": "QSR",
            "destination": "GOA",
            "beginDate": "2027-04-01",
            "endDate": "2027-04-30",
            "passengers": [{"type": "ADT", "count": 1}],
            "currencyCode": "EUR",
        },
        {
            "origin": "QSR",
            "destination": "GOA",
            "beginDate": "2027-04-01",
            "endDate": "2027-04-30",
            "adt": 1,
            "currencyCode": "EUR",
        },
    ]

    v3_working_template = None
    for idx, p in enumerate(v3_payloads, 1):
        try:
            r = sess.post(v3_url, json=p, timeout=10)
            log(f"   [LOWFARE V3 test {idx}] HTTP {r.status_code} | {r.text[:180]}")
            if r.status_code == 200:
                v3_working_template = p
                break
        except Exception as e:
            log(f"   [ERR v3] {e}")

    # 2. Prova /nsk/v1/flightStatus e v2 con origin/destination
    for ver in ("v1", "v2"):
        fs_url = f"{BASE_DOTREZ}/nsk/{ver}/flightStatus"
        for params in (
            {"origin": "QSR", "destination": "GOA", "beginDate": "2027-04-01"},
            {"origin": "QSR", "destination": "MXP", "beginDate": "2026-12-20"},
        ):
            try:
                r = sess.get(fs_url, params=params, timeout=8)
                log(
                    f"   [FLIGHTSTATUS {ver} {params['origin']}-{params['destination']}] "
                    f"HTTP {r.status_code} | {r.text[:160]}"
                )
                if r.status_code == 200 and '"designator"' in r.text:
                    hits.append([
                        f"flightStatus/{ver}",
                        f"{params['origin']}-{params['destination']}",
                        r.text[:140],
                    ])
            except Exception:
                pass

    # Se lowfare v3 e' sbloccato, testalo subito sulle tratte chiave Summer 2027
    if v3_working_template:
        test_pairs = [
            ("QSR", "LIN"), ("QSR", "MXP"), ("QSR", "TRN"), ("QSR", "TRS"),
            ("QSR", "GOA"), ("QSR", "CTA"), ("QSR", "OLB"), ("QSR", "CAG"),
            ("QSR", "MAD"), ("QSR", "PRG"), ("QSR", "STN"), ("QSR", "LGW"),
            ("FCO", "MAD"), ("FCO", "PRG"), ("FCO", "ATH"), ("FCO", "TBS"),
            ("CIY", "PRG"), ("BGY", "FOG"), ("BGY", "CIY"),
        ]
        for o, d in test_pairs:
            for m_start, m_end in (
                ("2027-04-01", "2027-04-30"),
                ("2027-07-01", "2027-07-31"),
            ):
                p = dict(v3_working_template)
                p["origin"] = o
                p["destination"] = d
                p["beginDate"] = m_start
                p["endDate"] = m_end
                try:
                    r = sess.post(v3_url, json=p, timeout=10)
                    if r.status_code == 200 and '"departureDate"' in r.text:
                        hits.append([
                            "lowfare/v3",
                            f"{o}-{d} ({m_start[:7]})",
                            r.text[:140],
                        ])
                        log(f"   [LOWFARE V3 HIT] {o}-{d} {m_start[:7]}")
                except Exception:
                    pass

    return hits


def probe_deep_legs(sess, origin, dest, probe_date):
    url = f"{BASE_DOTREZ}/nsk/v4/availability/search"
    payload = {
        "criteria": [
            {
                "stations": {
                    "originStationCodes": [origin],
                    "destinationStationCodes": [dest],
                },
                "dates": {"beginDate": probe_date},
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
    found = []
    seen = set()
    try:
        r = sess.post(url, json=payload, timeout=9)
        if r.status_code != 200 or '"designator"' not in r.text:
            return found

        def walk(node, ctx):
            if isinstance(node, dict):
                legs = node.get("legs")
                if isinstance(legs, list) and len(legs) > 1:
                    return
                new_ctx = dict(ctx)
                des = node.get("designator")
                if isinstance(des, dict):
                    if des.get("origin"):
                        new_ctx["orig"] = str(des["origin"]).upper()
                    if des.get("destination"):
                        new_ctx["dest"] = str(des["destination"]).upper()
                    if des.get("departure"):
                        new_ctx["std"] = des["departure"]
                    if des.get("arrival"):
                        new_ctx["sta"] = des["arrival"]
                ident = node.get("identifier")
                if isinstance(ident, dict) and ident.get("identifier"):
                    cc = str(ident.get("carrierCode") or "").upper()
                    new_ctx["cc"] = cc
                    new_ctx["fn"] = f"{cc}{ident['identifier']}"

                if (
                    new_ctx.get("cc") == "XZ"
                    and new_ctx.get("orig") == origin
                    and new_ctx.get("dest") == dest
                    and new_ctx.get("std")
                    and new_ctx.get("sta")
                ):
                    std_c = new_ctx["std"][11:16]
                    sta_c = new_ctx["sta"][11:16]
                    fn_c = new_ctx.get("fn", "XZ")
                    k = (probe_date, fn_c, std_c)
                    if k not in seen:
                        seen.add(k)
                        found.append({
                            "route": f"{origin}-{dest}",
                            "date": probe_date,
                            "fn": fn_c,
                            "std": std_c,
                            "sta": sta_c,
                        })
                for v in node.values():
                    walk(v, new_ctx)
            elif isinstance(node, list):
                for item in node:
                    walk(item, ctx)

        walk(r.json(), {})
    except Exception:
        pass
    return found


def layer3_universal_65_stations_sweep(sess):
    """Scansiona TUTTE le combinazioni tra le 65 stazioni abilitate."""
    log("\n=== 3. SCANSIONE UNIVERSALE SULLE 65 STAZIONI ABILITATE ===")
    r = sess.get(f"{BASE_DOTREZ}/nsk/v1/resources/stations", timeout=15)
    active_codes = set()
    if r.status_code == 200:
        raw = r.json()
        items = raw.get("data") if isinstance(raw, dict) else raw
        for it in items or []:
            if isinstance(it, dict) and it.get("inActive") is False:
                c = str(it.get("stationCode") or it.get("code") or "").upper()
                if len(c) == 3 and c not in INTERLINE_HUBS:
                    active_codes.add(c)

    # Aggiungi anche TBS (Tbilisi) vista in productClasses
    active_codes.add("TBS")
    it_active = sorted(active_codes & IT_AIRPORTS)
    all_active = sorted(active_codes)

    # Tutte le coppie con almeno uno scalo italiano (solo andata, poi deduciamo R/T)
    pairs = set()
    for o in it_active:
        for d in all_active:
            if o != d:
                pairs.add(tuple(sorted((o, d))))

    sample_dates = ["2027-05-14", "2027-07-17", "2027-08-14"]
    tasks = [(o, d, dt) for (o, d) in sorted(pairs) for dt in sample_dates]
    log(
        f"Stazioni attive: {len(all_active)} | Coppie IT<->All: {len(pairs)} | "
        f"Test totali: {len(tasks)}"
    )

    all_legs = []
    routes_found = set()
    with ThreadPoolExecutor(max_workers=15) as ex:
        futs = [
            ex.submit(probe_deep_legs, sess, o, d, dt)
            for (o, d, dt) in tasks
        ]
        for fut in as_completed(futs):
            legs = fut.result()
            for lg in legs:
                all_legs.append(lg)
                if lg["route"] not in routes_found:
                    routes_found.add(lg["route"])
                    log(
                        f"   [UNIVERSAL HIT] {lg['route']} ({lg['fn']} "
                        f"{lg['std']}->{lg['sta']} su {lg['date']})"
                    )

    return sorted(routes_found), all_legs


def layer4_rotation_gap_analysis(all_legs):
    """Ricostruisce i giri macchina e segnala i buchi orari."""
    log("\n=== 4. ANALISI GIRI MACCHINA & BUCHI OPERATIVI ===")
    by_date_fn = defaultdict(list)
    for lg in all_legs:
        by_date_fn[lg["date"]].append(lg)

    # Prendi la data di picco luglio con piu voli
    if not by_date_fn:
        return []
    peak_date = max(by_date_fn.keys(), key=lambda d: len(by_date_fn[d]))
    legs_peak = sorted(by_date_fn[peak_date], key=lambda x: (x["fn"], x["std"]))

    log(f"Data campione analizzata: {peak_date} ({len(legs_peak)} voli)")
    rotation_rows = []
    for lg in legs_peak:
        block = lg["fn"][:4]
        rotation_rows.append([
            peak_date,
            block,
            lg["fn"],
            lg["route"],
            lg["std"],
            lg["sta"],
        ])
    return rotation_rows


def write_level4_sheet(
    spreadsheet, ts_str, api_list, bundle_hits, v3_hits, universal_routes, rot_rows
):
    if spreadsheet is None:
        log("[INFO] GOOGLE_CREDENTIALS_JSON non impostato.")
        return

    try:
        ws = spreadsheet.worksheet(TAB_L4)
    except gspread.WorksheetNotFound:
        ws = spreadsheet.add_worksheet(title=TAB_L4, rows=800, cols=7)

    def pad(row):
        r = list(row)
        while len(r) < 7:
            r.append("")
        return r[:7]

    mat = [
        pad([f"INDAGINE FORENSE LIVELLO 4 AEROITALIA ({ts_str})"]),
        pad(["1. ROTTE REALI RILEVATE SU TUTTE LE 65 STAZIONI ABILITATE"]),
        pad(["Rotta"]),
    ]
    for rt in (universal_routes or ["Nessuna rotta trovata"]):
        mat.append(pad([rt]))

    mat.extend([pad([]), pad(["2. ENDPOINT LOWFARE V3 & FLIGHT STATUS O&D"])])
    mat.append(pad(["Endpoint", "Target", "Dettaglio"]))
    for h in (v3_hits or [["Nessun hit extra su v3/flightStatus", "-", "-"]]):
        mat.append(pad(h))

    mat.extend([pad([]), pad(["3. API & BUNDLE JS INTERCETTATI VIA PLAYWRIGHT"])])
    mat.append(pad(["Tipo / File", "Dettaglio / Keyword", "Snippet"]))
    for api in api_list:
        mat.append(pad(["API_NETWORK", api, ""]))
    for bh in bundle_hits[:30]:
        mat.append(pad(bh))
    if not api_list and not bundle_hits:
        mat.append(pad(["Playwright non attivo o nessun hit", "-", "-"]))

    mat.extend([pad([]), pad(["4. SCHEMA VOLI PICCO SUMMER PER BLOCCO NUMERICO"])])
    mat.append(pad(["Data", "Blocco", "Volo", "Rotta", "STD", "STA"]))
    for rr in (rot_rows or [["Nessun volo", "-", "-", "-", "-", "-"]]):
        mat.append(pad(rr))

    ws.clear()
    if len(mat) > ws.row_count:
        ws.add_rows(len(mat) - ws.row_count + 50)
    ws.update(
        values=mat,
        range_name=f"A1:G{len(mat)}",
        value_input_option="USER_ENTERED",
    )
    log(f"[OK] Scritta indagine completa nella scheda '{TAB_L4}'.")


def main():
    ts_str = datetime.now(ROME_TZ).strftime("%Y-%m-%d %H:%M")
    sess = make_session()
    token = get_token(sess)
    sess.headers.update({"authorization": token})
    log(f"[OK] Token ottenuto ({ts_str})\n")

    spreadsheet = get_spreadsheet()
    api_list, bundle_hits = layer1_playwright_recon()
    v3_hits = layer2_unlock_v3_and_flight_status(sess)
    universal_routes, all_legs = layer3_universal_65_stations_sweep(sess)
    rot_rows = layer4_rotation_gap_analysis(all_legs)

    write_level4_sheet(
        spreadsheet,
        ts_str,
        api_list,
        bundle_hits,
        v3_hits,
        universal_routes,
        rot_rows,
    )


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc(file=sys.stdout)
        sys.exit(1)
