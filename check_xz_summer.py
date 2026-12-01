import os
import sys
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
import requests

SUB_KEY = "67d318c9d50e453f93860a7600bcb910"
BASE_DOTREZ = "https://aeroitalia-gateway.azure-api.net/dotrezprod/api"
ANON_TOKEN_URL = (
    "https://aeroitalia-gateway.azure-api.net"
    "/mobileappprod-api/api/user/v1/website/anonymousToken"
)

START_STR = os.environ.get("SUMMER_START", "2027-03-28").strip()
END_STR = os.environ.get("SUMMER_END", "2027-10-30").strip()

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
    "VCE", "BLQ", "NAP",
]

INTL_CANDIDATES = [
    # --- PRAGA (1) ---
    "PRG",

    # --- SPAGNA (26) ---
    "MAD", "BCN", "AGP", "VLC", "ALC", "SVQ", "BIO",
    "PMI", "IBZ", "MAH",
    "TFS", "TFN", "LPA", "ACE", "FUE", "SPC",
    "GRO", "REU", "ZAZ", "SCQ", "OVD", "SDR",
    "GRX", "LEI", "RMU", "XRY",

    # --- GRECIA (22) ---
    "ATH", "SKG", "HER", "CHQ", "RHO", "CFU",
    "JMK", "JTR", "ZTH", "EFL", "KGS", "JSI",
    "PVK", "KLX", "VOL", "GPA", "KVA", "AXD",
    "SMI", "MJT", "JKH", "LXS",

    # --- ROMANIA (15) ---
    "OTP", "BBU", "BCM", "IAS", "CLJ", "TSR",
    "SBZ", "CND", "CRA", "OMR", "SCV", "TGM",
    "GHV", "BAY", "SUJ",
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


def load_station_names(token):
    """Carica i nomi degli aeroporti senza stamparli tutti."""
    names = {}
    try:
        r = requests.get(
            f"{BASE_DOTREZ}/nsk/v1/resources/stations",
            headers=base_headers(token),
            timeout=15,
        )
        if r.status_code == 200:
            payload = r.json()
            data = (
                payload.get("data")
                if isinstance(payload, dict)
                else payload
            )
            if isinstance(data, list):
                for item in data:
                    if not isinstance(item, dict):
                        continue
                    code = item.get("stationCode") or item.get("code")
                    nm = item.get("shortName") or item.get("name") or ""
                    if code:
                        names[code] = nm
    except Exception:
        pass
    return names


def extract_markets_from_json(node, markets_set):
    if isinstance(node, dict):
        o = (
            node.get("origin")
            or node.get("originStationCode")
            or node.get("departureStation")
        )
        d = (
            node.get("destination")
            or node.get("destinationStationCode")
            or node.get("arrivalStation")
        )
        if (
            isinstance(o, str)
            and isinstance(d, str)
            and len(o) == 3
            and len(d) == 3
        ):
            markets_set.add((o.upper(), d.upper()))

        for k, v in node.items():
            if (
                isinstance(k, str)
                and len(k) == 3
                and k.isalpha()
                and isinstance(v, list)
            ):
                for dest in v:
                    if (
                        isinstance(dest, str)
                        and len(dest) == 3
                        and dest.isalpha()
                    ):
                        markets_set.add((k.upper(), dest.upper()))
            else:
                extract_markets_from_json(v, markets_set)
    elif isinstance(node, list):
        for item in node:
            extract_markets_from_json(item, markets_set)


def inspect_markets(token, station_names):
    log("=== 1. MERCATI INTERNAZIONALI IN /nsk/v2/resources/markets ===")
    intl_markets = set()
    try:
        r = requests.get(
            f"{BASE_DOTREZ}/nsk/v2/resources/markets",
            headers=base_headers(token),
            timeout=15,
        )
        log(f"[RES] /nsk/v2/resources/markets -> HTTP {r.status_code}")
        if r.status_code == 200:
            raw = r.json()
            all_markets = set()
            extract_markets_from_json(raw, all_markets)
            log(f"Totale coppie estratte dal JSON: {len(all_markets)}")
            if not all_markets:
                log(f"[DEBUG SAMPLE] {str(raw)[:500]}")
            for o, d in sorted(all_markets):
                if o not in IT_AIRPORTS or d not in IT_AIRPORTS:
                    intl_markets.add((o, d))
                    nm_o = station_names.get(o, "")
                    nm_d = station_names.get(d, "")
                    log(f"   [MARKET DB] {o} ({nm_o}) -> {d} ({nm_d})")
    except Exception as e:
        log(f"[WARN] markets: {e}")

    if not intl_markets:
        log("   Nessun mercato estero trovato nella tabella markets.")
    return intl_markets


def extract_active_lowfare_dates(lowfare_json):
    dates = set()

    def walk(node):
        if isinstance(node, dict):
            dt_raw = node.get("date") or node.get("departureDate")
            if isinstance(dt_raw, str) and len(dt_raw) >= 10:
                dt_str = dt_raw[:10]
                has_price = False
                for k, v in node.items():
                    kl = k.lower()
                    if any(w in kl for w in ("amount", "price", "fare")):
                        if isinstance(v, (int, float)) and v > 0:
                            has_price = True
                fls = node.get("flights")
                if isinstance(fls, list) and len(fls) > 0:
                    has_price = True
                if has_price:
                    dates.add(dt_str)

            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(lowfare_json)
    return sorted(dates)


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
            timeout=12,
        )
        if r.status_code == 200:
            active_dates = extract_active_lowfare_dates(r.json())
            return (origin, dest, 200, active_dates)
        return (origin, dest, r.status_code, [])
    except Exception:
        return (origin, dest, 0, [])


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


def main():
    token = get_token()
    log(f"[OK] Token ottenuto. Summer: {START_STR} -> {END_STR}\n")

    station_names = load_station_names(token)
    db_markets = inspect_markets(token, station_names)

    candidates = list(dict.fromkeys(INTL_CANDIDATES))
    pairs_set = {(b, c) for b in XZ_BASES for c in candidates if b != c}
    for o, d in db_markets:
        if o in IT_AIRPORTS:
            pairs_set.add((o, d))

    pairs = sorted(pairs_set)
    log(f"\n=== 2. LOWFARE SUMMER ({len(pairs)} coppie PRG/ES/GR/RO) ===")
    routes_with_flights = {}

    with ThreadPoolExecutor(max_workers=20) as ex:
        futures = [
            ex.submit(check_lowfare_pair, token, o, d) for (o, d) in pairs
        ]
        for fut in as_completed(futures):
            o, d, status, active_dates = fut.result()
            if status == 200 and active_dates:
                routes_with_flights[(o, d)] = active_dates
                log(
                    f"   [VOLI TROVATI] {o}-{d} -> "
                    f"{len(active_dates)} date attive"
                )

    if not routes_with_flights:
        log("\nNessun volo ancora caricato su PRG, Spagna, Grecia o Romania.")
        return

    log("\n=== 3. DETTAGLIO VOLI CARICATI ===")
    for (o, d), active_dates in sorted(routes_with_flights.items()):
        fl_list = []
        with ThreadPoolExecutor(max_workers=15) as ex:
            futs = {
                ex.submit(probe_simple_date, token, o, d, dt): dt
                for dt in active_dates
            }
            for fut in as_completed(futs):
                dt = futs[fut]
                data = fut.result()
                if data:
                    fl_list.extend(extract_flights(data, dt))

        fl_list.sort(key=lambda x: (x["fdate"], x["std"]))
        if not fl_list:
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
            f"[ROTTA ATTIVA] {o}-{d} | Voli: {tot_fl} | "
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
