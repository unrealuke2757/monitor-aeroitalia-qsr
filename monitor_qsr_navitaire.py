def get_checked_in_from_seatmap(journey_key, fare_key):
    """Aggiunge il volo via GraphQL sellTrip e conta SOLO i veri sedili occupati/checked-in."""
    if not journey_key or not fare_key:
        return None
    try:
        tok = get_dotrez_token()
        gql_payload = {
            "query": (
                "mutation sellTrip($sellTripRequest: Input_TripSellRequest) {"
                " tripAddv4(request: $sellTripRequest) { journeys { journeyKey } } }"
            ),
            "variables": {
                "sellTripRequest": {
                    "preventOverlap": True,
                    "keys": [{"journeyKey": journey_key, "fareAvailabilityKey": fare_key}],
                    "currencyCode": "EUR",
                    "passengers": {"types": [{"count": 1, "type": "ADT"}]},
                    "infantCount": 0,
                }
            },
        }
        r_sell = requests.post(
            f"{BASE_DOTREZ}/v2/graph/sellTrip",
            headers=base_headers(tok),
            json=gql_payload,
            timeout=20,
        )
        if r_sell.status_code != 200 or "errors" in r_sell.text:
            return None

        sm_json = None
        for path in ("/nsk/v3/booking/seatmaps", "/nsk/v4/booking/seatmaps", "/nsk/v1/booking/seatmaps"):
            r_sm = requests.get(f"{BASE_DOTREZ}{path}", headers=base_headers(tok), timeout=25)
            if r_sm.status_code == 200:
                sm_json = r_sm.json()
                break

        if not sm_json:
            return None

        seat_stats = {}

        def walk(node):
            if isinstance(node, dict):
                # Filtra SOLO i sedili reali (esclude corridoi, bagni, galley, spazi vuoti)
                unit_type = str(node.get("type", "")).upper()
                if "availability" in node and unit_type in ("1", "SEAT"):
                    val = str(node["availability"]).upper()
                    seat_stats[val] = seat_stats.get(val, 0) + 1
                    return
                for v in node.values():
                    walk(v)
            elif isinstance(node, list):
                for item in node:
                    walk(item)

        walk(sm_json)
        print(f"[DEBUG SEATMAP] Codici sedili reali: {seat_stats}")

        # In Navitaire: 5/OPEN = libero; 1/11/12/13/3/ASSIGNED/CHECKEDIN/OCCUPIED = occupato
        occupied = sum(
            cnt for code, cnt in seat_stats.items()
            if code in ("1", "3", "11", "12", "13", "ASSIGNED", "CHECKEDIN", "CHECKED_IN", "OCCUPIED", "RESERVED", "UNAVAILABLE")
        )
        return occupied
    except Exception as e:
        print(f"[WARN] Errore seatmap: {e}")
        return None
