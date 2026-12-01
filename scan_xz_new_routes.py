import json
import os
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
TAB_NETWORK = "Network_Summer_Reale"
TAB_DEEP = "Indagine_Profonda_XZ"
HISTORY_TAB = "Storico_Markets_DB"

START_STR = os.environ.get("SUMMER_START", "2027-03-28").strip()
END_STR = os.environ.get("SUMMER_END", "2027-10-30").strip()
SUMMER_START = date.fromisoformat(START_STR)
SUMMER_END = date.fromisoformat(END_STR)

WEEKDAYS_IT = ["Lun", "Mar", "Mer", "Gio", "Ven", "Sab", "Dom"]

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

LONDON_AIRPORTS = {"LGW", "STN", "LTN", "SEN", "LHR", "LCY", "LON"}

TARGET_INTL = LONDON_AIRPORTS | {
    "PRG",
    "MAD", "BCN", "AGP", "VLC", "ALC", "SVQ", "BIO",
    "PMI", "IBZ", "MAH", "TFS", "TFN", "LPA", "ACE",
    "FUE", "SPC", "GRO", "REU", "ZAZ", "SCQ", "OVD",
    "SDR", "GRX", "LEI", "RMU", "XRY", "LCG", "VGO",
    "ATH", "SKG", "HER", "CHQ", "RHO", "CFU", "JMK",
    "JTR", "ZTH", "EFL", "KGS", "JSI", "PVK", "KLX",
    "VOL", "GPA", "KVA", "AXD", "SMI", "MJT", "JKH",
    "LXS", "AOK", "JNX", "PAS", "MLO",
    "OTP", "BBU", "BCM", "IAS", "CLJ", "TSR", "SBZ",
    "CND", "CRA", "OMR", "SCV", "TGM", "GHV", "BAY",
    "SUJ", "ARW",
}

# Rotte ad alta priorita da sondare in profondita (anche con posti=0 / Closed)
DEEP_PRIORITY_PAIRS = [
    # QSR (attive, stagionali e sospette)
    ("QSR", "LIN"), ("QSR", "MXP"), ("QSR", "TRN"), ("QSR", "TRS"),
    ("QSR", "GOA"), ("QSR", "CTA"), ("QSR", "PMO"), ("QSR", "OLB"),
    ("QSR", "CAG"), ("QSR", "VCE"), ("QSR", "PMI"), ("QSR", "IBZ"),
    ("QSR", "JMK"), ("QSR", "JTR"), ("QSR", "MAD"), ("QSR", "PRG"),
    ("QSR", "ATH"), ("QSR", "STN"), ("QSR", "LGW"),
    # Bergamo (attive reali)
    ("BGY", "FOG"), ("BGY", "CIY"), ("BGY", "CTA"),
    # Madrid, Praga, Grecia, Romania, Londra dalle basi principali
    ("FCO", "MAD"), ("FCO", "PRG"), ("FCO", "ATH"), ("FCO", "OTP"),
    ("FCO", "BBU"), ("FCO", "BCM"), ("FCO", "BCN"), ("FCO", "IBZ"),
    ("FCO", "STN"), ("FCO", "LGW"), ("FCO", "LHR"),
    ("CIY", "PRG"), ("CIY", "MAD"), ("CIY", "BCN"), ("CIY", "OTP"),
    ("CIY", "BBU"), ("CIY", "BCM"), ("CIY", "MLA"),
    ("CTA", "MAD"), ("CTA", "BCN"), ("CTA", "IBZ"), ("CTA", "OTP"),
    ("CTA", "BBU"), ("CTA", "STN"),
    ("PMO", "MAD"), ("PMO", "BCN"), ("PMO", "IBZ"), ("PMO", "OTP"),
    ("CAG", "MAD"), ("CAG", "BCN"), ("CAG", "IBZ"), ("CAG", "OTP"),
    ("OLB", "MAD"), ("OLB", "BCN"), ("OLB", "IBZ"), ("OLB", "STN"),
]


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


def probe_hidden_endpoints(sess):
    """Testa endpoint secondari DotRez e mobileappprod-api."""
    log("=== 1. PROBE ENDPOINT SECONDARI DOTREZ & MOBILE BFF ===")
    candidates = [
        f"{BASE_DOTREZ}/nsk/v1/resources/routeNetworks",
        f"{BASE_DOTREZ}/nsk/v1/resources/cityPairs",
        f"{BASE_DOTREZ}/nsk/v1/resources/regions",
        f"{BASE_DOTREZ}/nsk/v1/settings/booking",
        f"{BASE_MOBILE}/flight/v1/routes",
        f"{BASE_MOBILE}/flight/v2/routes",
        f"{BASE_MOBILE}/v1/routes",
        f"{BASE_MOBILE}/v1/destinations",
        f"{BASE_MOBILE}/config/v1/settings",
    ]
    hits = []
    for url in candidates:
        try:
            r = sess.get(url, timeout=6)
            short_u = url.replace("https://aeroitalia-gateway.azure-api.net", "")
            log(f"   [PROBE] {short_u} -> HTTP {r.status_code}")
            if r.status_code == 200:
                hits.append((short_u, len(r.text), r.text[:250]))
        except Exception as e:
            log(f"   [ERR] {url}: {e}")
    return hits


def inspect_markets_forensic(sess):
    """Analizza i parametri interni di tutti i 1182 mercati di Navitaire."""
    log("\n=== 2. ANALISI FORENSE TABELLA MERCATI (/nsk/v2/resources/markets) ===")
    active_db = set()
    draft_db = set()
    forensic_drafts = []

    r = sess.get(f"{BASE_DOTREZ}/nsk/v2/resources/markets", timeout=15)
    if r.status_code != 200:
        log(f"[WARN] markets HTTP {r.status_code}")
        return active_db, draft_db, forensic_drafts

    raw = r.json()
    items = raw.get("data") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        items = []

    # Calcola le firme (checkin/tasse) tipiche dei mercati attivi reali XZ
    active_signatures = set()
    parsed = []
    for item in items:
        if not isinstance(item, dict):
            continue
        o = str(item.get("locationCode") or "").upper()
        d = str(item.get("travelLocationCode") or "").upper()
        if len(o) != 3 or len(d) != 3:
            continue
        inactive = bool(item.get("inActive"))
        sig = (
            item.get("earliestCheckInFrom"),
            item.get("earliestCheckInTo"),
            item.get("latestCheckInFrom"),
            item.get("latestCheckInTo"),
            item.get("includesTaxesAndFees"),
            item.get("locationType"),
            item.get("travelLocationType"),
        )
        parsed.append((o, d, inactive, sig))
        if not inactive:
            active_signatures.add(sig)

    log(f"Firme operative rilevate sui mercati attivi: {active_signatures}")

    for o, d, inactive, sig in parsed:
        if o in INTERLINE_HUBS or d in INTERLINE_HUBS:
            continue
        if not inactive:
            active_db.add((o, d))
        else:
            draft_db.add((o, d))
            is_xz_sig = sig in active_signatures
            is_interesting = (
                "QSR" in (o, d)
                or o in TARGET_INTL
                or d in TARGET_INTL
                or (o in IT_AIRPORTS and d in IT_AIRPORTS)
            )
            if is_interesting:
                forensic_drafts.append({
                    "route": f"{o}-{d}",
                    "xz_signature": "SI (Configurata XZ)" if is_xz_sig else "NO (Template)",
                    "checkin_from": sig[0],
                    "checkin_to": sig[3],
                    "taxes_flag": sig[4],
                })

    forensic_drafts.sort(key=lambda x: (x["xz_signature"], x["route"]))
    log(
        f"Attivi DB (no interline): {len(active_db)} | "
        f"Bozze DB filtrate: {len(forensic_drafts)}"
    )
    return active_db, draft_db, forensic_drafts


def sync_market_history(spreadsheet, active_db, draft_db, ts_str):
    current_states = {}
    for o, d in active_db:
        current_states[f"{o}-{d}"] = "ATTIVO"
    for o, d in draft_db:
        k = f"{o}-{d}"
        if k not in current_states:
            current_states[k] = "BOZZA"

    if spreadsheet is None:
        return {k: ts_str for k in current_states}

    try:
        ws = spreadsheet.worksheet(HISTORY_TAB)
    except gspread.WorksheetNotFound:
        ws = spreadsheet.add_worksheet(title=HISTORY_TAB, rows=1500, cols=4)

    existing_rows = ws.get_all_values()
    history_map = {}
    for row in existing_rows[1:]:
        if len(row) >= 3 and row[0]:
            history_map[(row[0].strip(), row[1].strip())] = row[2].strip()

    first_seen_by_route = {}
    out_matrix = [["Rotta", "Stato_DB", "Primo_Rilevamento", "Ultimo_Check"]]

    for route in sorted(current_states.keys()):
        stato = current_states[route]
        first_seen = history_map.get((route, stato)) or ts_str
        first_seen_by_route[route] = first_seen
        out_matrix.append([route, stato, first_seen, ts_str])

    ws.clear()
    if len(out_matrix) > ws.row_count:
        ws.add_rows(len(out_matrix) - ws.row_count + 50)
    ws.update(
        values=out_matrix,
        range_name=f"A1:D{len(out_matrix)}",
        value_input_option="USER_ENTERED",
    )
    ws.freeze(rows=1)
    return first_seen_by_route


def probe_deep_availability(sess, origin, dest, probe_date):
    """Interroga v4/availability/search includendo voli SoldOut/Closed (Lid=0)."""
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
    try:
        r = sess.post(url, json=payload, timeout=9)
        if r.status_code == 200:
            return r.json()
    except Exception:
        pass
    return None


def probe_simple_date(sess, origin, dest, probe_date):
    url = f"{BASE_DOTREZ}/nsk/v4/availability/search/simple"
    payload = {
        "origin": origin,
        "destination": dest,
        "beginDate": probe_date,
        "passengers": {"types": [{"type": "ADT", "count": 1}]},
        "codes": {"currencyCode": "EUR"},
        "taxesAndFees": 2,
    }
    try:
        r = sess.post(url, json=payload, timeout=8)
        if r.status_code == 200:
            return r.json()
    except Exception:
        pass
    return None


def extract_all_xz_legs(avail_json, origin, dest, fdate):
    """Estrae voli XZ anche se Closed/SoldOut/Lid=0."""
    found = []
    seen = set()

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

            leg_info = node.get("legInfo")
            if isinstance(leg_info, dict):
                if "capacity" in leg_info or "lid" in leg_info:
                    new_ctx["cap"] = int(
                        leg_info.get("capacity") or leg_info.get("lid") or 0
                    )
                if "sold" in leg_info:
                    new_ctx["sold"] = int(leg_info.get("sold") or 0)
                if "status" in leg_info:
                    new_ctx["leg_status"] = str(leg_info.get("status"))

            if "sold" in node and any(
                k in node for k in ("capacity", "lid", "available")
            ):
                new_ctx["cap"] = int(
                    node.get("capacity") or node.get("lid") or new_ctx.get("cap", 0)
                )
                new_ctx["sold"] = int(node.get("sold", 0))

            # Se abbiamo designator completo + identificativo XZ, registra la leg
            if (
                new_ctx.get("cc") == "XZ"
                and new_ctx.get("std")
                and new_ctx.get("sta")
                and new_ctx.get("orig") == origin
                and new_ctx.get("dest") == dest
            ):
                std_raw = new_ctx["std"]
                sta_raw = new_ctx["sta"]
                std_c = std_raw[11:16] if len(std_raw) >= 16 else std_raw
                sta_c = sta_raw[11:16] if len(sta_raw) >= 16 else sta_raw
                fn_c = new_ctx.get("fn", "XZ")
                k_leg = (fdate, fn_c, std_c)
                if k_leg not in seen:
                    seen.add(k_leg)
                    found.append({
                        "fdate": fdate,
                        "fn": fn_c,
                        "std": std_c,
                        "sta": sta_c,
                        "cap": new_ctx.get("cap", 0),
                        "sold": new_ctx.get("sold", 0),
                        "status": new_ctx.get("leg_status", "Open"),
                    })

            for v in node.values():
                walk(v, new_ctx)
        elif isinstance(node, list):
            for item in node:
                walk(item, ctx)

    walk(avail_json, {})
    return found


def deep_check_pair(sess, origin, dest, probe_date):
    data = probe_deep_availability(sess, origin, dest, probe_date)
    if not data:
        data = probe_simple_date(sess, origin, dest, probe_date)
    if not data:
        return (origin, dest, probe_date, [])
    return (
        origin,
        dest,
        probe_date,
        extract_all_xz_legs(data, origin, dest, probe_date),
    )


def all_summer_dates():
    days = (SUMMER_END - SUMMER_START).days + 1
    return [
        (SUMMER_START + timedelta(days=i)).strftime("%Y-%m-%d")
        for i in range(days)
    ]


def write_sheets(
    spreadsheet, all_rows, qsr_rows, deep_hits, forensic_drafts, endpoint_hits, ts_str
):
    if spreadsheet is None:
        log("[INFO] GOOGLE_CREDENTIALS_JSON non impostato: salto scrittura.")
        return

    # --- 1. FOGLIO NETWORK_SUMMER_REALE (QSR a parte + Network completo con BGY) ---
    try:
        ws_net = spreadsheet.worksheet(TAB_NETWORK)
    except gspread.WorksheetNotFound:
        ws_net = spreadsheet.add_worksheet(title=TAB_NETWORK, rows=600, cols=15)

    headers = [
        "Rotta", "Ambito", "Stato_Sito", "Primo_Rilevamento_DB",
        "Voli_Summer", "Primo_Volo", "Ultimo_Volo", "Giorni_Operativi",
        "Numero_Volo", "STD", "STA", "Capacity", "Occupati", "Liberi", "LF_%",
    ]

    def pad(row, n=15):
        r = list(row)
        while len(r) < n:
            r.append("")
        return r[:n]

    mat_net = [
        pad([f"1. QSR - DATI REALI ESTRATTI DAL SITO (Aggiornato: {ts_str})"]),
        pad(headers),
    ]
    for r in (qsr_rows or [["Nessun dato QSR trovato", "-", "-"]]):
        mat_net.append(pad(r))
    mat_net.extend([pad([]), pad([])])
    mat_net.append(
        pad(["2. NETWORK REALE COMPLETO (INCLUSO BGY ATTIVO + VOLI CHIUSI/SOLD OUT)"])
    )
    mat_net.append(pad(headers))
    net_hdr_idx = len(mat_net)
    for r in (all_rows or [["Nessuna rotta trovata", "-", "-"]]):
        mat_net.append(pad(r))

    ws_net.clear()
    if len(mat_net) > ws_net.row_count:
        ws_net.add_rows(len(mat_net) - ws_net.row_count + 50)
    ws_net.update(
        values=mat_net,
        range_name=f"A1:O{len(mat_net)}",
        value_input_option="USER_ENTERED",
    )

    hdr_style = {
        "backgroundColor": {"red": 0.05, "green": 0.21, "blue": 0.55},
        "textFormat": {
            "foregroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0},
            "bold": True,
        },
        "horizontalAlignment": "CENTER",
    }
    ws_net.format("A2:O2", hdr_style)
    ws_net.format(f"A{net_hdr_idx}:O{net_hdr_idx}", hdr_style)

    # --- 2. FOGLIO INDAGINE_PROFONDA_XZ ---
    try:
        ws_deep = spreadsheet.worksheet(TAB_DEEP)
    except gspread.WorksheetNotFound:
        ws_deep = spreadsheet.add_worksheet(title=TAB_DEEP, rows=600, cols=8)

    mat_deep = [
        pad([f"1. VOLI NASCOSTI / LID=0 / CLOSED INTERCETTATI ({ts_str})"], 8),
        pad(["Rotta", "Data", "Volo", "STD", "STA", "Capacity", "Sold", "Stato_Leg"], 8),
    ]
    if deep_hits:
        for h in deep_hits:
            mat_deep.append(pad(h, 8))
    else:
        mat_deep.append(
            pad(["Nessun volo nascosto/Lid=0 esposto dalle API pubbliche", "-", "-"], 8)
        )

    mat_deep.extend([pad([], 8), pad([], 8)])
    mat_deep.append(
        pad(["2. ANALISI FORENSE BOZZE DB (inActive=True) - FIRMA OPERATIVA XZ"], 8)
    )
    mat_deep.append(
        pad(["Rotta", "Firma_Operativa_XZ", "CheckIn_From", "CheckIn_To", "Taxes_Flag", "", "", ""], 8)
    )
    f_hdr_idx = len(mat_deep)
    for fd in forensic_drafts:
        mat_deep.append(
            pad([
                fd["route"],
                fd["xz_signature"],
                fd["checkin_from"],
                fd["checkin_to"],
                fd["taxes_flag"],
            ], 8)
        )

    ws_deep.clear()
    if len(mat_deep) > ws_deep.row_count:
        ws_deep.add_rows(len(mat_deep) - ws_deep.row_count + 50)
    ws_deep.update(
        values=mat_deep,
        range_name=f"A1:H{len(mat_deep)}",
        value_input_option="USER_ENTERED",
    )
    ws_deep.format("A2:H2", hdr_style)
    ws_deep.format(f"A{f_hdr_idx}:H{f_hdr_idx}", hdr_style)
    log(f"[OK] Aggiornati '{TAB_NETWORK}' e '{TAB_DEEP}' su Google Sheets.")


def main():
    now_rome = datetime.now(ROME_TZ)
    ts_str = now_rome.strftime("%Y-%m-%d %H:%M")

    sess = make_session()
    token = get_token(sess)
    sess.headers.update({"authorization": token})
    log(f"[OK] Token ottenuto. Finestra Summer: {START_STR} -> {END_STR}\n")

    spreadsheet = get_spreadsheet()
    endpoint_hits = probe_hidden_endpoints(sess)
    active_db, draft_db, forensic_drafts = inspect_markets_forensic(sess)
    first_seen_map = sync_market_history(
        spreadsheet, active_db, draft_db, ts_str
    )

    # Costruisci le coppie da sondare in profondita (andata + ritorno)
    probe_pairs = set()
    for o, d in DEEP_PRIORITY_PAIRS:
        probe_pairs.add((o, d))
        probe_pairs.add((d, o))
    for o, d in active_db:
        probe_pairs.add((o, d))

    sample_dates = [
        "2027-04-16", "2027-05-14", "2027-06-15",
        "2027-07-13", "2027-07-18", "2027-09-17",
    ]
    tasks = [(o, d, dt) for dt in sample_dates for (o, d) in sorted(probe_pairs)]
    log(f"\n=== 3. SONDA PROFONDA (includeSoldOut=True) SU {len(tasks)} TEST ===")

    routes_with_any_leg = set()
    deep_hits = []
    with ThreadPoolExecutor(max_workers=25) as ex:
        futs = [
            ex.submit(deep_check_pair, sess, o, d, dt)
            for (o, d, dt) in tasks
        ]
        for fut in as_completed(futs):
            o, d, dt, legs = fut.result()
            if legs:
                routes_with_any_leg.add((o, d))
                routes_with_any_leg.add((d, o))
                for lg in legs:
                    if lg["cap"] == 0 or lg["status"] not in ("0", "Open"):
                        deep_hits.append([
                            f"{o}-{d}", dt, lg["fn"], lg["std"], lg["sta"],
                            lg["cap"], lg["sold"], lg["status"],
                        ])
                        log(
                            f"   [NASCOSTO/CLOSED] {o}-{d} {dt} {lg['fn']} "
                            f"{lg['std']}->{lg['sta']} cap={lg['cap']} st={lg['status']}"
                        )

    summer_dates = all_summer_dates()
    log(
        f"\n=== 4. SCANSIONE 217 GIORNI SOLO SULLE {len(routes_with_any_leg)} "
        f"TRATTE CON VOLI RILEVATI ==="
    )

    all_rows = []
    processed = set()

    for o, d in sorted(routes_with_any_leg):
        processed.add((o, d))
        route_str = f"{o}-{d}"
        ambito = (
            "Nazionale"
            if (o in IT_AIRPORTS and d in IT_AIRPORTS)
            else "Internazionale"
        )
        first_seen = first_seen_map.get(route_str, "-")

        fl_list = []
        with ThreadPoolExecutor(max_workers=25) as ex:
            futs = {
                ex.submit(probe_deep_availability, sess, o, d, dt): dt
                for dt in summer_dates
            }
            for fut in as_completed(futs):
                dt = futs[fut]
                data = fut.result()
                if data:
                    fl_list.extend(extract_all_xz_legs(data, o, d, dt))

        fl_list.sort(key=lambda x: (x["fdate"], x["std"]))
        if not fl_list:
            continue

        first_dt = fl_list[0]["fdate"]
        last_dt = fl_list[-1]["fdate"]
        tot_fl = len(fl_list)
        tot_cap = sum(x["cap"] for x in fl_list)
        tot_sold = sum(x["sold"] for x in fl_list)
        tot_lib = max(tot_cap - tot_sold, 0)
        lf_pct = round((tot_sold / tot_cap) * 100, 1) if tot_cap else 0.0

        dows = sorted(
            {
                WEEKDAYS_IT[date.fromisoformat(x["fdate"]).weekday()]
                for x in fl_list
            },
            key=lambda w: WEEKDAYS_IT.index(w),
        )
        fns = sorted({x["fn"] for x in fl_list if x["fn"]})
        stds = sorted({x["std"] for x in fl_list if x["std"]})
        stas = sorted({x["sta"] for x in fl_list if x["sta"]})
        stato_str = (
            "IN VENDITA SUL SITO"
            if tot_cap > 0
            else "CARICATO MA CHIUSO (LID=0)"
        )

        log(
            f"[{stato_str}] {route_str} | Voli: {tot_fl} | "
            f"{first_dt} -> {last_dt} | Sold: {tot_sold}/{tot_cap}"
        )

        all_rows.append([
            route_str, ambito, stato_str, first_seen, tot_fl,
            first_dt, last_dt, ",".join(dows),
            " / ".join(fns[:3]), " / ".join(stds[:3]), " / ".join(stas[:3]),
            tot_cap, tot_sold, tot_lib, lf_pct,
        ])

    # Aggiungi tutti i mercati ATTIVI in DB (INCLUSO BGY-FOG, BGY-CIY, QSR-LIN, ecc.)
    for o, d in sorted(active_db):
        if (o, d) in processed:
            continue
        processed.add((o, d))
        route_str = f"{o}-{d}"
        ambito = (
            "Nazionale"
            if (o in IT_AIRPORTS and d in IT_AIRPORTS)
            else "Internazionale"
        )
        first_seen = first_seen_map.get(route_str, "-")
        all_rows.append([
            route_str, ambito, "ATTIVO IN DB (0 VOLI SUMMER)", first_seen,
            0, "-", "-", "-", "-", "-", "-", 0, 0, 0, 0.0,
        ])

    # Aggiungi le bozze target rilevanti (es. FCO-MAD, FCO-PRG, CIY-PRG, ecc.)
    for fd in forensic_drafts:
        route_str = fd["route"]
        o, d = route_str.split("-")
        if (o, d) in processed:
            continue
        if not (
            "QSR" in (o, d)
            or (o in IT_AIRPORTS and d in TARGET_INTL)
            or (d in IT_AIRPORTS and o in TARGET_INTL)
        ):
            continue
        ambito = (
            "Nazionale"
            if (o in IT_AIRPORTS and d in IT_AIRPORTS)
            else "Internazionale"
        )
        first_seen = first_seen_map.get(route_str, "-")
        all_rows.append([
            route_str,
            ambito,
            f"BOZZA DB ({fd['xz_signature']})",
            first_seen,
            0, "-", "-", "-", "-", "-", "-", 0, 0, 0, 0.0,
        ])

    qsr_rows = [
        r for r in all_rows
        if r[0].startswith("QSR-") or r[0].endswith("-QSR")
    ]
    write_sheets(
        spreadsheet,
        all_rows,
        qsr_rows,
        deep_hits,
        forensic_drafts,
        endpoint_hits,
        ts_str,
    )


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc(file=sys.stdout)
        sys.exit(1)
