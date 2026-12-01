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

ROME_TZ = ZoneInfo("Europe/Rome")
SUB_KEY = "67d318c9d50e453f93860a7600bcb910"
BASE_DOTREZ = "https://aeroitalia-gateway.azure-api.net/dotrezprod/api"
ANON_TOKEN_URL = (
    "https://aeroitalia-gateway.azure-api.net"
    "/mobileappprod-api/api/user/v1/website/anonymousToken"
)

SHEET_NAME = "Monitoraggio_Aeroitalia_QSR"
TAB_NAME = "Network_Summer_Reale"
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

XZ_BASES = [
    "QSR", "FCO", "LIN", "MXP", "BGY", "CTA", "PMO",
    "CAG", "OLB", "CIY", "AHO", "TPS", "PEG", "AOI",
    "VCE", "BLQ", "NAP", "GOA", "TRN", "TRS", "VRN",
]

LONDON_AIRPORTS = {"LGW", "STN", "LTN", "SEN", "LHR", "LCY", "LON"}

TARGET_INTL = LONDON_AIRPORTS | {
    # Praga
    "PRG",
    # Spagna
    "MAD", "BCN", "AGP", "VLC", "ALC", "SVQ", "BIO",
    "PMI", "IBZ", "MAH", "TFS", "TFN", "LPA", "ACE",
    "FUE", "SPC", "GRO", "REU", "ZAZ", "SCQ", "OVD",
    "SDR", "GRX", "LEI", "RMU", "XRY", "LCG", "VGO",
    # Grecia
    "ATH", "SKG", "HER", "CHQ", "RHO", "CFU", "JMK",
    "JTR", "ZTH", "EFL", "KGS", "JSI", "PVK", "KLX",
    "VOL", "GPA", "KVA", "AXD", "SMI", "MJT", "JKH",
    "LXS", "AOK", "JNX", "PAS", "MLO",
    # Romania
    "OTP", "BBU", "BCM", "IAS", "CLJ", "TSR", "SBZ",
    "CND", "CRA", "OMR", "SCV", "TGM", "GHV", "BAY",
    "SUJ", "ARW",
}


def log(msg):
    print(msg, flush=True)


def base_headers(token=None):
    h = {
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
        h["authorization"] = token
    return h


def get_token():
    for path in ("/nsk/v1/token", "/nsk/v2/token"):
        r = requests.post(
            f"{BASE_DOTREZ}{path}",
            headers=base_headers(),
            json={},
            timeout=20,
        )
        if r.status_code in (200, 201):
            d = r.json()
            tok = d.get("data", {}).get("token") or d.get("token")
            if tok:
                return tok

    r_anon = requests.post(
        ANON_TOKEN_URL,
        headers=base_headers(),
        json={},
        timeout=20,
    )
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


def inspect_markets(token):
    log("=== 1. LETTURA TABELLA MERCATI DOTREZ (/nsk/v2/resources/markets) ===")
    active_db = set()
    draft_db = set()

    try:
        r = requests.get(
            f"{BASE_DOTREZ}/nsk/v2/resources/markets",
            headers=base_headers(token),
            timeout=15,
        )
        log(f"[RES] HTTP {r.status_code}")
        if r.status_code == 200:
            raw = r.json()
            items = raw.get("data") if isinstance(raw, dict) else raw
            if not isinstance(items, list):
                items = []
            log(f"Record totali in tabella markets: {len(items)}")
            if items and isinstance(items[0], dict):
                log(f"Chiavi disponibili record DB: {sorted(items[0].keys())}")

            for item in items:
                if not isinstance(item, dict):
                    continue
                o = str(item.get("locationCode") or "").upper()
                d = str(item.get("travelLocationCode") or "").upper()
                inactive = bool(item.get("inActive"))
                if len(o) != 3 or len(d) != 3:
                    continue

                if not inactive:
                    active_db.add((o, d))
                else:
                    draft_db.add((o, d))

            qsr_act = sorted(p for p in active_db if "QSR" in p)
            qsr_drf = sorted(p for p in draft_db if "QSR" in p)
            lon_act = sorted(
                p for p in active_db if p[0] in LONDON_AIRPORTS or p[1] in LONDON_AIRPORTS
            )
            lon_drf = sorted(
                p for p in draft_db if p[0] in LONDON_AIRPORTS or p[1] in LONDON_AIRPORTS
            )

            log(f"QSR attivi in DB ({len(qsr_act)}): {qsr_act}")
            log(f"QSR bozze in DB ({len(qsr_drf)}): {qsr_drf}")
            log(f"Londra attivi in DB ({len(lon_act)}): {lon_act}")
            log(f"Londra bozze in DB ({len(lon_drf)}): {lon_drf}")
    except Exception as e:
        log(f"[WARN] markets: {e}")

    return active_db, draft_db


def sync_market_history(spreadsheet, active_db, draft_db, ts_str):
    """Traccia la data di prima rilevazione di ogni mercato DB sul foglio."""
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
    new_entries = []
    out_matrix = [["Rotta", "Stato_DB", "Primo_Rilevamento", "Ultimo_Check"]]

    for route in sorted(current_states.keys()):
        stato = current_states[route]
        first_seen = history_map.get((route, stato))
        if not first_seen:
            first_seen = ts_str
            if existing_rows:
                new_entries.append((route, stato))
        first_seen_by_route[route] = first_seen
        out_matrix.append([route, stato, first_seen, ts_str])

    if new_entries:
        log(f"[NOVITA DB] Rilevati {len(new_entries)} nuovi inserimenti:")
        for rt, st in new_entries:
            log(f"   + {rt} ({st}) rilevato il {ts_str}")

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


def probe_simple_date(token, origin, dest, probe_date):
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
        r = requests.post(
            url,
            headers=base_headers(token),
            json=payload,
            timeout=8,
        )
        if r.status_code == 200:
            return r.json()
    except Exception:
        pass
    return None


def extract_flights(avail_json, fdate):
    found = []
    seen = set()

    def walk(node, ctx):
        if isinstance(node, dict):
            new_ctx = dict(ctx)
            des = node.get("designator")
            if isinstance(des, dict):
                if des.get("departure"):
                    new_ctx["std"] = des["departure"]
                if des.get("arrival"):
                    new_ctx["sta"] = des["arrival"]
            if node.get("std"):
                new_ctx["std"] = node["std"]
            if node.get("sta"):
                new_ctx["sta"] = node["sta"]

            ident = node.get("identifier")
            if isinstance(ident, dict) and ident.get("identifier"):
                cc = ident.get("carrierCode") or "XZ"
                new_ctx["fn"] = f"{cc}{ident['identifier']}"
            elif node.get("flightNumber"):
                new_ctx["fn"] = str(node["flightNumber"])

            if "sold" in node and any(
                k in node for k in ("capacity", "lid", "available")
            ):
                std_raw = new_ctx.get("std", "")
                sta_raw = new_ctx.get("sta", "")
                std_c = std_raw[11:16] if len(std_raw) >= 16 else std_raw
                sta_c = sta_raw[11:16] if len(sta_raw) >= 16 else sta_raw
                fn_c = new_ctx.get("fn", "XZ")
                k_leg = (fdate, fn_c, std_c)
                if k_leg in seen:
                    return
                seen.add(k_leg)

                found.append({
                    "fdate": fdate,
                    "fn": fn_c,
                    "std": std_c,
                    "sta": sta_c,
                    "cap": int(
                        node.get("capacity") or node.get("lid") or 189
                    ),
                    "sold": int(node.get("sold", 0)),
                })
                return

            for v in node.values():
                walk(v, new_ctx)
        elif isinstance(node, list):
            for item in node:
                walk(item, ctx)

    walk(avail_json, {})
    return found


def check_pair_has_flights(token, origin, dest, probe_date):
    data = probe_simple_date(token, origin, dest, probe_date)
    if not data:
        return (origin, dest, [])
    return (origin, dest, extract_flights(data, probe_date))


def all_summer_dates():
    days = (SUMMER_END - SUMMER_START).days + 1
    return [
        (SUMMER_START + timedelta(days=i)).strftime("%Y-%m-%d")
        for i in range(days)
    ]


def is_kept_zero_flight_route(o, d, active_db, draft_db):
    """Filtra fuori le vecchie rotte BGY e nazionali ferme con 0 voli."""
    if "QSR" in (o, d):
        return (o, d) in active_db or (o, d) in draft_db

    # Scarta qualsiasi coppia con BGY che non abbia voli reali Summer
    if "BGY" in (o, d):
        return False

    # Scarta nazionali con 0 voli (non QSR)
    if o in IT_AIRPORTS and d in IT_AIRPORTS:
        return False

    # Tieni solo internazionali su basi attuali (no BGY) presenti in DB
    if (o in XZ_BASES or d in XZ_BASES) and (
        (o, d) in active_db or (o, d) in draft_db
    ):
        return True

    return False


def write_results_to_sheet(spreadsheet, all_rows, qsr_rows, ts_str):
    if spreadsheet is None:
        log("[INFO] GOOGLE_CREDENTIALS_JSON non impostato: salto scrittura.")
        return

    try:
        ws = spreadsheet.worksheet(TAB_NAME)
    except gspread.WorksheetNotFound:
        ws = spreadsheet.add_worksheet(title=TAB_NAME, rows=500, cols=15)

    headers = [
        "Rotta",
        "Ambito",
        "Stato_Sito",
        "Primo_Rilevamento_DB",
        "Voli_Summer",
        "Primo_Volo",
        "Ultimo_Volo",
        "Giorni_Operativi",
        "Numero_Volo",
        "STD",
        "STA",
        "Capacity",
        "Occupati",
        "Liberi",
        "LF_%",
    ]

    def pad15(row):
        r = list(row)
        while len(r) < 15:
            r.append("")
        return r[:15]

    matrix = []
    matrix.append(
        pad15([f"1. QSR - DATI REALI ESTRATTI DAL SITO (Aggiornato: {ts_str})"])
    )
    matrix.append(pad15(headers))
    qsr_hdr_row = 2

    if qsr_rows:
        for r in qsr_rows:
            matrix.append(pad15(r))
    else:
        matrix.append(pad15(["Nessun dato QSR trovato sul sito", "-", "-"]))

    matrix.append(pad15([]))
    matrix.append(pad15([]))

    matrix.append(
        pad15([
            "2. NETWORK REALE FILTRATO "
            "(VOLI SUMMER ATTIVI + MERCATI ESTERI NO-BGY)"
        ])
    )
    matrix.append(pad15(headers))
    net_hdr_row = len(matrix)

    if all_rows:
        for r in all_rows:
            matrix.append(pad15(r))
    else:
        matrix.append(pad15(["Nessuna rotta trovata sul sito", "-", "-"]))

    ws.clear()
    if ws.col_count < 15:
        ws.add_cols(15 - ws.col_count)
    if len(matrix) > ws.row_count:
        ws.add_rows(len(matrix) - ws.row_count + 50)

    ws.update(
        values=matrix,
        range_name=f"A1:O{len(matrix)}",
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
    ws.format(f"A{qsr_hdr_row}:O{qsr_hdr_row}", hdr_style)
    ws.format(f"A{net_hdr_row}:O{net_hdr_row}", hdr_style)
    ws.format(f"B1:O{len(matrix)}", {"horizontalAlignment": "CENTER"})

    spreadsheet.batch_update({
        "requests": [{
            "autoResizeDimensions": {
                "dimensions": {
                    "sheetId": ws.id,
                    "dimension": "COLUMNS",
                    "startIndex": 0,
                    "endIndex": 15,
                }
            }
        }]
    })
    log(
        f"[OK] Scritte {len(qsr_rows)} righe QSR e {len(all_rows)} righe "
        f"filtrate nella scheda '{TAB_NAME}'."
    )


def main():
    now_rome = datetime.now(ROME_TZ)
    ts_str = now_rome.strftime("%Y-%m-%d %H:%M")
    token = get_token()
    log(f"[OK] Token ottenuto. Summer: {START_STR} -> {END_STR}\n")

    spreadsheet = get_spreadsheet()
    active_db, draft_db = inspect_markets(token)
    first_seen_map = sync_market_history(
        spreadsheet, active_db, draft_db, ts_str
    )

    intl_pairs = {
        (b, t) for b in XZ_BASES for t in TARGET_INTL if b != t
    }
    qsr_dom_pairs = {
        ("QSR", it_apt) for it_apt in IT_AIRPORTS if it_apt != "QSR"
    }
    base_dom_pairs = {
        (b1, b2) for b1 in XZ_BASES for b2 in XZ_BASES if b1 != b2
    }

    all_probe_pairs = sorted(intl_pairs | qsr_dom_pairs | base_dom_pairs)
    sample_dates = [
        "2027-05-14",
        "2027-07-13",
        "2027-07-16",
        "2027-07-18",
    ]
    tasks = [(o, d, dt) for dt in sample_dates for (o, d) in all_probe_pairs]

    log(
        f"\n=== 2. VERIFICA VOLI REALI LONDRA/PRG/ES/GR/RO + NAZIONALE "
        f"({len(tasks)} test) ==="
    )

    routes_with_flights = set()
    with ThreadPoolExecutor(max_workers=25) as ex:
        futs = [
            ex.submit(check_pair_has_flights, token, o, d, dt)
            for (o, d, dt) in tasks
        ]
        done = 0
        for fut in as_completed(futs):
            done += 1
            if done % 2000 == 0:
                log(f"   ...avanzamento {done}/{len(tasks)}")
            o, d, fls = fut.result()
            if fls:
                routes_with_flights.add((o, d))

    # Aggiungi solo le coppie DB rilevanti (no vecchie rotte BGY/nazionali ferme)
    candidate_routes = set()
    for o, d in routes_with_flights:
        candidate_routes.add((o, d))
        candidate_routes.add((d, o))

    for o, d in active_db | draft_db:
        if is_kept_zero_flight_route(o, d, active_db, draft_db):
            candidate_routes.add((o, d))

    summer_dates = all_summer_dates()
    log(
        f"\n=== 3. DETTAGLIO SUMMER FILTRATO ({len(candidate_routes)} tratte) ==="
    )

    all_rows = []
    for o, d in sorted(candidate_routes):
        route_str = f"{o}-{d}"
        ambito = (
            "Nazionale"
            if (o in IT_AIRPORTS and d in IT_AIRPORTS)
            else "Internazionale"
        )
        first_seen = first_seen_map.get(route_str, "-")

        fl_list = []
        with ThreadPoolExecutor(max_workers=15) as ex:
            futs = {
                ex.submit(probe_simple_date, token, o, d, dt): dt
                for dt in summer_dates
            }
            for fut in as_completed(futs):
                dt = futs[fut]
                data = fut.result()
                if data:
                    fl_list.extend(extract_flights(data, dt))

        fl_list.sort(key=lambda x: (x["fdate"], x["std"]))
        if not fl_list:
            if not is_kept_zero_flight_route(o, d, active_db, draft_db):
                continue
            stato = (
                "ATTIVO IN DB (0 VOLI SUMMER)"
                if (o, d) in active_db
                else "BOZZA IN DB (inActive=True)"
            )
            log(f"[{stato}] {route_str} (rilevato: {first_seen})")
            all_rows.append([
                route_str, ambito, stato, first_seen, 0, "-", "-", "-",
                "-", "-", "-", 0, 0, 0, 0.0,
            ])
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

        log(
            f"[IN VENDITA] {route_str} | Voli: {tot_fl} | "
            f"{first_dt} -> {last_dt} | Giorni: {','.join(dows)} | "
            f"Sold: {tot_sold}/{tot_cap}"
        )

        all_rows.append([
            route_str,
            ambito,
            "IN VENDITA SUL SITO",
            first_seen,
            tot_fl,
            first_dt,
            last_dt,
            ",".join(dows),
            " / ".join(fns[:3]),
            " / ".join(stds[:3]),
            " / ".join(stas[:3]),
            tot_cap,
            tot_sold,
            tot_lib,
            lf_pct,
        ])

    qsr_rows = [
        r for r in all_rows
        if r[0].startswith("QSR-") or r[0].endswith("-QSR")
    ]
    write_results_to_sheet(spreadsheet, all_rows, qsr_rows, ts_str)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc(file=sys.stdout)
        sys.exit(1)
