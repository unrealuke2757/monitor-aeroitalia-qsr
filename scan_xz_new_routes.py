import os
import sys
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests

SUB_KEY = "67d318c9d50e453f93860a7600bcb910"
BASE_DOTREZ = "https://aeroitalia-gateway.azure-api.net/dotrezprod/api"
ANON_TOKEN_URL = (
    "https://aeroitalia-gateway.azure-api.net"
    "/mobileappprod-api/api/user/v1/website/anonymousToken"
)

RAW_DATES = os.environ.get("PROBE_DATES", "2027-06-15,2027-06-19")
PROBE_DATES = [d.strip() for d in RAW_DATES.split(",") if d.strip()]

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


def probe_pair(token, origin, dest, probe_date):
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
            txt = r.text
            has_flights = '"journeyKey"' in txt or '"sold"' in txt
            return (origin, dest, probe_date, 200, has_flights)
        return (origin, dest, probe_date, r.status_code, False)
    except Exception:
        return (origin, dest, probe_date, 0, False)


def main():
    token = get_token()
    log("[OK] Token ottenuto.\n")

    inspect_resources(token)

    candidates = list(dict.fromkeys(INTL_CANDIDATES))
    log(f"\n=== 2. SONDA COPPIE INTERNAZIONALI ({PROBE_DATES}) ===")
    tasks = [
        (b, c, dt)
        for dt in PROBE_DATES
        for b in XZ_BASES
        for c in candidates
        if b != c
    ]
    log(f"Test di {len(tasks)} combinazioni...\n")

    found = {}
    with ThreadPoolExecutor(max_workers=14) as ex:
        futures = [
            ex.submit(probe_pair, token, o, d, dt)
            for (o, d, dt) in tasks
        ]
        for fut in as_completed(futures):
            o, d, dt, status, has_fl = fut.result()
            if status == 200:
                prev = found.get((o, d))
                if has_fl:
                    found[(o, d)] = f"VOLI CARICATI ({dt})"
                elif not prev:
                    found[(o, d)] = f"MERCATO CONFIGURATO ({dt}, 0 voli)"

    if found:
        for (o, d), tag in sorted(found.items()):
            log(f"[TROVATO] {o}-{d} -> {tag}")
    else:
        log("Nessuna coppia internazionale trovata sulle date sondate.")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc(file=sys.stdout)
        sys.exit(1)
