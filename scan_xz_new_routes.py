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

ACTIVE_BASES = {
    "QSR", "FCO", "LIN", "MXP", "CTA", "PMO",
    "CAG", "OLB", "CIY", "AHO", "GOA", "TRN",
    "TRS", "VRN", "VCE", "BLQ", "NAP", "PEG", "AOI", "FOG",
}

# Hub partner interline/codeshare da escludere (QR, EY, DL, ecc.)
INTERLINE_HUBS = {
    "DOH", "AUH", "ATL", "BOS", "DTW", "JFK", "MSP",
}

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


def inspect_markets(sess):
    log("=== 1. LETTURA TABELLA MERCATI DOTREZ (/nsk/v2/resources/markets) ===")
    active_db = set()
    draft_db = set()

    r = sess.get(f"{BASE_DOTREZ}/nsk/v2/resources/markets", timeout=15)
    log(f"[RES] HTTP {r.status_code}")
    if r.status_code == 200:
        raw = r.json()
        items = raw.get("data") if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            items = []
        log(f"Record totali in tabella markets: {len(items)}")

        for item in items:
            if not isinstance(item, dict):
                continue
            o = str(item.get("locationCode") or "").upper()
            d = str(item.get("travelLocationCode") or "").upper()
            inactive = bool(item.get("inActive"))
            if len(o) != 3 or len(d) != 3:
                continue
            if o in INTERLINE_HUBS or d in INTERLINE_HUBS:
                continue

            if not inactive:
                active_db.add((o, d))
            else:
                draft_db.add((o, d))

    return active_db, draft_db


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


def extract_direct_xz_flights(avail_json, origin, dest, fdate):
    """Estrae solo voli diretti point-to-point con vettore XZ (no interline/scali)."""
    found = []
    seen = set()

    def walk(node, ctx):
        if isinstance(node, dict):
            # Se il nodo rappresenta un journey con piu tratte (scalo/interline), scarta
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

            if node.get("std"):
                new_ctx["std"] = node["std"]
            if node.get("sta"):
                new_ctx["sta"] = node["sta"]

            ident = node.get("identifier")
            if isinstance(ident, dict) and ident.get("identifier"):
                cc = str(ident.get("carrierCode") or "").upper()
                new_ctx["cc"] = cc
                new_ctx["fn"] = f"{cc}{ident['identifier']}"
            elif node.get("carrierCode"):
                new_ctx["cc"] = str(node["carrierCode"]).upper()

            if "sold" in node and any(
                k in node for k in ("capacity", "lid", "available")
            ):
                cc = new_ctx.get("cc", "")
                if cc and cc != "XZ":
                    return
                orig_leg = new_ctx.get("orig", origin)
                dest_leg = new_ctx.get("dest", dest)
                if orig_leg != origin or dest_leg != dest:
                    return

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


def check_pair_has_flights(sess, origin, dest, probe_date):
    data = probe_simple_date(sess, origin, dest, probe_date)
    if not data:
        return (origin, dest, [])
    return (
        origin,
        dest,
        extract_direct_xz_flights(data, origin, dest, probe_date),
    )


def all_summer_dates():
    days = (SUMMER_END - SUMMER_START).days + 1
    return [
        (SUMMER_START + timedelta(days=i)).strftime("%Y-%m-%d")
        for i in range(days)
    ]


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
        pad15([
            f"1. QSR - DATI REALI ESTRATTI DAL SITO "
            f"(SOLO VOLI DIRETTI XZ | Aggiornato: {ts_str})"
        ])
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
            "2. NETWORK REALE ESTRATTO DAL SITO "
            "(SOLO VOLI DIRETTI XZ + DB NO-BGY/NO-INTERLINE)"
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
        f"nella scheda '{TAB_NAME}'."
    )


def main():
    now_rome = datetime.now(ROME_TZ)
    ts_str = now_rome.strftime("%Y-%m-%d %H:%M")

    sess = make_session()
    token = get_token(sess)
    sess.headers.update({"authorization": token})
    log(f"[OK] Token ottenuto. Summer: {START_STR} -> {END_STR}\n")

    spreadsheet = get_spreadsheet()
    active_db, draft_db = inspect_markets(sess)
    first_seen_map = sync_market_history(
        spreadsheet, active_db, draft_db, ts_str
    )

    # Sonda rapida su 3 date Summer per isolare SOLO le tratte con voli reali XZ
    intl_pairs = {
        (b, t) for b in ACTIVE_BASES for t in TARGET_INTL if b != t
    }
    qsr_dom_pairs = {
        ("QSR", it_apt) for it_apt in IT_AIRPORTS if it_apt != "QSR"
    }
    active_no_bgy = {
        (o, d) for (o, d) in active_db if "BGY" not in (o, d)
    }

    all_probe_pairs = sorted(intl_pairs | qsr_dom_pairs | active_no_bgy)
    sample_dates = ["2027-05-14", "2027-07-13", "2027-07-18"]
    tasks = [(o, d, dt) for dt in sample_dates for (o, d) in all_probe_pairs]

    log(f"\n=== 2. DISCOVERY VOLI REALI DIRETTI XZ ({len(tasks)} test) ===")
    routes_with_flights = set()
    with ThreadPoolExecutor(max_workers=30) as ex:
        futs = [
            ex.submit(check_pair_has_flights, sess, o, d, dt)
            for (o, d, dt) in tasks
        ]
        for fut in as_completed(futs):
            o, d, fls = fut.result()
            if fls:
                routes_with_flights.add((o, d))
                routes_with_flights.add((d, o))

    # Scansiona i 217 giorni SOLO sulle tratte che hanno davvero voli in vendita!
    routes_to_scan = sorted(routes_with_flights)
    summer_dates = all_summer_dates()
    log(
        f"\n=== 3. DETTAGLIO 217 GIORNI SOLO SULLE {len(routes_to_scan)} "
        f"TRATTE CON VOLI REALI ==="
    )

    all_rows = []
    processed = set()

    for o, d in routes_to_scan:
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
                ex.submit(probe_simple_date, sess, o, d, dt): dt
                for dt in summer_dates
            }
            for fut in as_completed(futs):
                dt = futs[fut]
                data = fut.result()
                if data:
                    fl_list.extend(
                        extract_direct_xz_flights(data, o, d, dt)
                    )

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

        log(
            f"[IN VENDITA] {route_str} | Voli: {tot_fl} | "
            f"{first_dt} -> {last_dt} | Sold: {tot_sold}/{tot_cap}"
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

    # Aggiungi subito (0s) i mercati ATTIVI in DB (no BGY) con 0 voli Summer
    for o, d in sorted(active_no_bgy):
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
            route_str,
            ambito,
            "ATTIVO IN DB (0 VOLI SUMMER)",
            first_seen,
            0, "-", "-", "-", "-", "-", "-", 0, 0, 0, 0.0,
        ])

    # Aggiungi subito (0s) le BOZZE pertinenti (no BGY, no interline)
    for o, d in sorted(draft_db):
        if (o, d) in processed or "BGY" in (o, d):
            continue
        is_relevant_draft = (
            (o in ACTIVE_BASES and d in TARGET_INTL)
            or (d in ACTIVE_BASES and o in TARGET_INTL)
            or ("QSR" in (o, d))
        )
        if not is_relevant_draft:
            continue
        route_str = f"{o}-{d}"
        ambito = (
            "Nazionale"
            if (o in IT_AIRPORTS and d in IT_AIRPORTS)
            else "Internazionale"
        )
        first_seen = first_seen_map.get(route_str, "-")
        all_rows.append([
            route_str,
            ambito,
            "BOZZA IN DB (inActive=True)",
            first_seen,
            0, "-", "-", "-", "-", "-", "-", 0, 0, 0, 0.0,
        ])

    status_rank = {
        "IN VENDITA SUL SITO": 0,
        "ATTIVO IN DB (0 VOLI SUMMER)": 1,
        "BOZZA IN DB (inActive=True)": 2,
    }
    all_rows.sort(key=lambda r: (status_rank.get(r[2], 9), r[0]))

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
