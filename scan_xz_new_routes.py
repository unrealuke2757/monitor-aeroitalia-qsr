import os
import sys
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
import requests

SUB_KEY = "67d318c9d50e453f93860a7600bcb910"
BASE_DOTREZ = "https://aeroitalia-gateway.azure-api.net/dotrezprod/api"
ANON_TOKEN_URL = (
    "https://aeroitalia-gateway.azure-api.net"
    "/mobileappprod-api/api/user/v1/website/anonymousToken"
)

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
}

XZ_BASES = [
    "FCO", "LIN", "MXP", "BGY", "CTA", "PMO",
    "CAG", "OLB", "QSR", "TPS", "PEG", "AOI",
    "VCE", "BLQ", "NAP", "VRN", "BRI", "SUF",
]

INTL_CANDIDATES = [
    # --- INDIZIO 1: CASTELLI DA FIABA ---
    "PRG", "MUC", "EDI", "VIE", "BUD", "BTS", "WAW", "KRK",

    # --- INDIZIO 2: DOVE NASCONO I MITI (GRECIA) ---
    "ATH", "SKG", "HER", "CHQ", "RHO", "CFU",
    "JMK", "JTR", "ZTH", "EFL", "KGS", "JSI",
    "PVK", "KLX", "VOL", "GPA", "KVA", "AXD",
    "SMI", "MJT", "JKH", "LXS", "AOK", "JNX", "PAS", "MLO",

    # --- INDIZIO 3: SIESTA, POI FIESTA (SPAGNA) ---
    "MAD", "BCN", "AGP", "VLC", "ALC", "SVQ", "BIO",
    "PMI", "IBZ", "MAH",
    "TFS", "TFN", "LPA", "ACE", "FUE", "SPC",
    "GRO", "REU", "ZAZ", "SCQ", "OVD", "SDR",
    "GRX", "LEI", "RMU", "XRY", "LCG", "VGO",

    # --- ROMANIA ---
    "OTP", "BBU", "BCM", "IAS", "CLJ", "TSR",
    "SBZ", "CND", "CRA", "OMR", "SCV", "TGM",
    "GHV", "BAY", "SUJ", "ARW",

    # --- RESTO EUROPA / MEDITERRANEO (4° OBLO') ---
    "ORY", "CDG", "NCE", "MRS", "LYS", "NTE", "BOD", "TLS",
    "LGW", "STN", "LTN", "LHR", "MAN", "BHX", "BRS", "GLA",
    "TIA", "SKP", "SJJ", "SOF", "VAR", "BOJ",
    "BEG", "DBV", "SPU", "ZAG", "PUY",
    "BRU", "CRL", "AMS", "EIN", "LUX",
    "FRA", "BER", "DUS", "HAM", "STR", "CGN",
    "ZRH", "GVA", "BSL", "CPH", "OSL", "ARN", "DUB",
    "LIS", "OPO", "FAO", "MLA", "LCA", "PFO",
    "IST", "SAW", "AYT", "CAI", "SSH", "HRG",
    "TUN", "DJE", "CMN", "RAK",
]


def log(msg):
    print(msg, flush=True)


def all_summer_dates():
    days = (SUMMER_END - SUMMER_START).days + 1
    return [
        (SUMMER_START + timedelta(days=i)).strftime("%Y-%m-%d")
        for i in range(days)
    ]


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


def parse_resource_item(item, seen_stations, seen_markets):
    if not isinstance(item, dict):
        return
    cc = str(item.get("countryCode") or "").upper()
    code = (
        item.get("stationCode")
        or item.get("code")
        or item.get("origin")
    )
    dest = item.get("destination")
    name = item.get("shortName") or item.get("name") or ""

    if dest and code:
        pair = (code, dest)
        if pair not in seen_markets:
            if code not in IT_AIRPORTS or dest not in IT_AIRPORTS:
                seen_markets.add(pair)
                log(f"      [MARKET] {code} -> {dest}")
    elif code:
        is_foreign = (cc and cc != "IT") or (code not in IT_AIRPORTS)
        if is_foreign and code not in seen_stations:
            seen_stations.add(code)
            log(f"      [STATION ESTERA] {code} ({cc or '??'}) - {name}")


def inspect_resources(token):
    log("=== 1. CONTROLLO TABELLE STATIONS / MARKETS DOTREZ ===")
    endpoints = [
        "/nsk/v1/resources/stations",
        "/nsk/v2/resources/stations",
        "/nsk/v3/resources/stations",
        "/nsk/v1/resources/markets",
        "/nsk/v2/resources/markets",
    ]
    seen_stations = set()
    seen_markets = set()

    for ep in endpoints:
        try:
            r = requests.get(
                f"{BASE_DOTREZ}{ep}",
                headers=base_headers(token),
                timeout=20,
            )
            log(f"[RES] {ep} -> HTTP {r.status_code}")
            if r.status_code == 200:
                payload = r.json()
                data = (
                    payload.get("data")
                    if isinstance(payload, dict)
                    else payload
                )
                if isinstance(data, list):
                    log(f"      Elementi trovati: {len(data)}")
                    for item in data:
                        parse_resource_item(item, seen_stations, seen_markets)
        except Exception as e:
            log(f"[WARN] {ep}: {e}")

    return seen_stations, seen_markets


def check_lowfare_pair(token, origin, dest):
    url = f"{BASE_DOTREZ}/nsk/v4/availability/lowfare/simple"
    payload = {
        "origin": origin,
        "destination": dest,
        "beginDate": START_STR,
        "endDate": END_STR,
        "passengers": {"types": [{"type": "ADT", "count": 1}]},
        "codes": {"currencyCode": "EUR"},
    }
    try:
        r = requests.post(
            url,
            headers=base_headers(token),
            json=payload,
            timeout=15,
        )
        if r.status_code == 200:
            txt = r.text
            has_data = '"fareAmount"' in txt or '"flights"' in txt
            return (origin, dest, 200, has_data)
        return (origin, dest, r.status_code, False)
    except Exception:
        return (origin, dest, 0, False)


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
            timeout=12,
        )
        if r.status_code == 200:
            return r.json()
    except Exception:
        pass
    return None


def extract_flights(avail_json, fdate):
    found = []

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
                found.append({
                    "fdate": fdate,
                    "fn": new_ctx.get("fn", "XZ"),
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


def scan_route_full_summer(token, origin, dest, summer_dates):
    flights = []
    with ThreadPoolExecutor(max_workers=12) as ex:
        futures = {
            ex.submit(probe_simple_date, token, origin, dest, dt): dt
            for dt in summer_dates
        }
        for fut in as_completed(futures):
            dt = futures[fut]
            data = fut.result()
            if data:
                flights.extend(extract_flights(data, dt))

    flights.sort(key=lambda x: (x["fdate"], x["std"]))
    return flights


def main():
    token = get_token()
    log(f"[OK] Token ottenuto. Finestra Summer: {START_STR} -> {END_STR}\n")

    db_stations, db_markets = inspect_resources(token)

    merged_intl = list(dict.fromkeys(INTL_CANDIDATES + sorted(db_stations)))
    pairs = [(b, c) for b in XZ_BASES for c in merged_intl if b != c]

    log(f"\n=== 2. LOWFARE INTERA SUMMER ({len(pairs)} coppie) ===")
    active_pairs = set(db_markets)
    lowfare_ok = 0

    with ThreadPoolExecutor(max_workers=14) as ex:
        futures = [
            ex.submit(check_lowfare_pair, token, o, d) for (o, d) in pairs
        ]
        for fut in as_completed(futures):
            o, d, status, has_data = fut.result()
            if status == 200:
                lowfare_ok += 1
                active_pairs.add((o, d))
                tag = "CON VOLI" if has_data else "0 VOLI"
                log(f"   [LOWFARE 200] {o}-{d} ({tag})")

    log(f"Lowfare 200 trovati: {lowfare_ok}")

    sample_dates = [
        d for d in ("2027-04-17", "2027-06-15", "2027-07-17", "2027-09-18")
        if START_STR <= d <= END_STR
    ]
    if not sample_dates:
        sample_dates = [START_STR]

    log(f"\n=== 3. DISCOVERY MERCATI SU DATE CAMPIONE {sample_dates} ===")
    disc_tasks = [
        (o, d, dt)
        for dt in sample_dates
        for (o, d) in pairs
        if (o, d) not in active_pairs
    ]
    with ThreadPoolExecutor(max_workers=14) as ex:
        futures = {
            ex.submit(probe_simple_date, token, o, d, dt): (o, d, dt)
            for (o, d, dt) in disc_tasks
        }
        for fut in as_completed(futures):
            o, d, dt = futures[fut]
            if fut.result() is not None:
                active_pairs.add((o, d))
                log(f"   [MERCATO ATTIVO] {o}-{d} (risposta 200 su {dt})")

    # Aggiungi anche le tratte di ritorno per ogni coppia trovata
    full_pairs = set()
    for o, d in active_pairs:
        full_pairs.add((o, d))
        full_pairs.add((d, o))

    summer_dates = all_summer_dates()
    log(
        f"\n=== 4. SCANSIONE GIORNALIERA TUTTA LA SUMMER "
        f"({len(full_pairs)} tratte x {len(summer_dates)} giorni) ==="
    )

    if not full_pairs:
        log("Nessuna rotta internazionale configurata su Navitaire.")
        return

    for o, d in sorted(full_pairs):
        fl_list = scan_route_full_summer(token, o, d, summer_dates)
        if not fl_list:
            log(f"[ROTTE CONFIGURATE MA 0 VOLI] {o}-{d}")
            continue

        first_dt = fl_list[0]["fdate"]
        last_dt = fl_list[-1]["fdate"]
        tot_fl = len(fl_list)
        tot_cap = sum(x["cap"] for x in fl_list)
        tot_sold = sum(x["sold"] for x in fl_list)
        dows = sorted({
            WEEKDAYS_IT[date.fromisoformat(x["fdate"]).weekday()]
            for x in fl_list
        }, key=lambda w: WEEKDAYS_IT.index(w))
        sample_f = fl_list[0]

        log(
            f"[ROTTA SUMMER ATTIVA] {o}-{d} | Voli: {tot_fl} | "
            f"Periodo: {first_dt} -> {last_dt} | "
            f"Giorni: {','.join(dows)} | "
            f"Es: {sample_f['fn']} {sample_f['std']}->{sample_f['sta']} | "
            f"Sold: {tot_sold}/{tot_cap}"
        )


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc(file=sys.stdout)
        sys.exit(1)
