import json
import sys
import traceback
import requests

HEADERS = {
    "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "accept": "application/json, text/plain, */*",
    "accept-language": "it-IT,it;q=0.9,en-US;q=0.8,en;q=0.7",
    "origin": "https://www.ryanair.com",
    "referer": "https://www.ryanair.com/",
}

RYR_ROUTES = [
    ("QSR", "BGY"),
    ("BGY", "QSR"),
]


def log(msg):
    print(msg, flush=True)


def check_ryanair_availability(origin, dest, date_out, date_in=""):
    url = "https://www.ryanair.com/api/booking/v4/it-it/availability"
    params = {
        "ADT": 1,
        "TEEN": 0,
        "CHD": 0,
        "INF": 0,
        "Origin": origin,
        "Destination": dest,
        "DateOut": date_out,
        "DateIn": date_in,
        "FlexDaysBeforeOut": 0,
        "FlexDaysOut": 0,
        "FlexDaysBeforeIn": 0,
        "FlexDaysIn": 0,
        "RoundTrip": "false",
        "ToUs": "AGREED",
    }
    r = requests.get(url, headers=HEADERS, params=params, timeout=20)
    log(f"[AVAIL] {origin}->{dest} {date_out} | HTTP {r.status_code}")
    if r.status_code != 200:
        log(f"[BODY] {r.text[:300]}")
        return None
    return r.json()


def parse_flights(data):
    flights = []
    if not isinstance(data, dict):
        return flights

    trips = data.get("trips") or []
    for trip in trips:
        for date_item in trip.get("dates") or []:
            for fl in date_item.get("flights") or []:
                flights.append({
                    "flightNumber": fl.get("flightNumber"),
                    "time": fl.get("time"),
                    "faresLeft": fl.get("faresLeft"),
                    "infantsLeft": fl.get("infantsLeft"),
                    "regularFare": (fl.get("regularFare") or {}).get("fares"),
                })
    return flights


def main():
    log("[START] Test disponibilita Ryanair QSR...")
    target_date = "2026-12-01"
    for o, d in RYR_ROUTES:
        data = check_ryanair_availability(o, d, target_date)
        flights = parse_flights(data)
        log(f"[OK] {o}->{d} {target_date}: trovati {len(flights)} voli")
        for f in flights:
            log(f"  - Volo {f['flightNumber']} | {f['time']} | faresLeft={f['faresLeft']}")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log("[FATAL ERROR]")
        traceback.print_exc(file=sys.stdout)
        sys.stdout.flush()
        sys.exit(1)
