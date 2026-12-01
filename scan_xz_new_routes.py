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
    "VCE", "BLQ", "NAP",
]

TARGET_AIRPORTS = {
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


def load_station_names(token):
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
                    if isinstance(item, dict):
                        c = item.get("stationCode") or item.get("code")
                        n = item.get("shortName") or item.get("name") or ""
                        if c:
                            names[c] = n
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
    log("=== 1. TABELLA MERCATI AEROITALIA (/nsk/v2/resources/markets) ===")
    target_markets = set()
    other_intl = set()

    try:
        r = requests.get(
            f"{BASE_DOTREZ}/nsk/v2/resources/markets",
            headers=base_headers(token),
            timeout=15,
        )
        log(f"[RES] HTTP {r.status_code}")
        if r.status_code == 200:
            raw = r.json()
            all_markets = set()
            extract_markets_from_json(raw, all_markets)
            log(f"Totale coppie configurate da XZ nel DB: {len(all_markets)}")
            if not all_markets:
                log(f"[DEBUG SAMPLE] {str(raw)[:500]}")

            for o, d in sorted(all_markets):
                if o in TARGET_AIRPORTS or d in TARGET_AIRPORTS:
                    target_markets.add((o, d))
                    no = station_names.get(o, "")
                    nd = station_names.get(d, "")
                    log(f"   [TARGET DB] {o} ({no}) -> {d} ({nd})")
                elif o not in IT_AIRPORTS or d not in IT_AIRPORTS:
                    other_intl.add((o, d))

            log(f"Altri mercati esteri in DB ({len(other_intl)}):")
            for o, d in sorted(other_intl):
                log(f"   [ESTERO DB] {o} -> {d}")
    except Exception as e:
        log(f"[WARN] markets: {e}")

    return target_markets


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


def check_pair_has_flights(token, origin, dest, probe_date):
    data = probe_simple_date(token, origin, dest, probe_date)
    if not data:
        return (origin, dest, probe_date, [])
    return (origin, dest, probe_date, extract_flights(data, probe_date))


def all_summer_dates():
    days = (SUMMER_END - SUMMER_START).days + 1
    return [
        (SUMMER_START + timedelta(days=i)).strftime("%Y-%m-%d")
        for i in range(days)
    ]


def main():
    token = get_token()
    log(f"[OK] Token ottenuto. Summer: {START_STR} -> {END_STR}\n")

    station_names = load_station_names(token)
    db_target_markets = inspect_markets(token, station_names)

    targets_sorted = sorted(TARGET_AIRPORTS)
    pairs = [(b, t) for b in XZ_BASES for t in targets_sorted if b != t]
    sample_dates = ["2027-07-13", "2027-07-17"]

    tasks = [(o, d, dt) for dt in sample_dates for (o, d) in pairs]
    log(
        f"\n=== 2. VERIFICA VOLI REALI PRG/ES/GR/RO ({len(tasks)} test) ==="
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
            if done % 500 == 0:
                log(f"   ...avanzamento {done}/{len(tasks)}")
            o, d, dt, fls = fut.result()
            if fls:
                routes_with_flights.add((o, d))
                f0 = fls[0]
                log(
                    f"   [VOLO REALE] {o}-{d} su {dt}: "
                    f"{f0['fn']} {f0['std']}->{f0['sta']} "
                    f"({f0['sold']}/{f0['cap']})"
                )

    for o, d in db_target_markets:
        if o in IT_AIRPORTS:
            routes_with_flights.add((o, d))

    if not routes_with_flights:
        log(
            "\nNessun volo ancora caricato in vendita su PRG, Spagna, "
            "Grecia o Romania (controlla la sezione 1 sopra per i mercati DB)."
        )
        return

    full_routes = set()
    for o, d in routes_with_flights:
        full_routes.add((o, d))
        full_routes.add((d, o))

    summer_dates = all_summer_dates()
    log(
        f"\n=== 3. DETTAGLIO INTERA SUMMER ({len(full_routes)} tratte) ==="
    )

    for o, d in sorted(full_routes):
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
            log(f"[IN DB MA 0 VOLI SUMMER] {o}-{d}")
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
            f"[ROTTA SUMMER] {o}-{d} | Voli: {tot_fl} | "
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
