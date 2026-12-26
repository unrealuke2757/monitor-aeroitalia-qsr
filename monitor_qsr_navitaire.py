import os
import sys
import json
import smtplib
import traceback
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, date, timedelta
from email.mime.text import MIMEText
from zoneinfo import ZoneInfo
import gspread
from google.oauth2.service_account import Credentials

# --- CONFIGURAZIONE ---
SUB_KEY = "67d318c9d50e453f93860a7600bcb910"
BASE_DOTREZ = "https://aeroitalia-gateway.azure-api.net/dotrezprod/api"
ANON_TOKEN_URL = (
    "https://aeroitalia-gateway.azure-api.net"
    "/mobileappprod-api/api/user/v1/website/anonymousToken"
)

ROUTES = [
    ("QSR", "LIN"),
    ("LIN", "QSR"),
    ("QSR", "MXP"),
    ("MXP", "QSR"),
    ("QSR", "GOA"),
    ("GOA", "QSR"),
    ("QSR", "TRS"),
    ("TRS", "QSR"),
    ("QSR", "TRN"),
    ("TRN", "QSR"),
]
WINTER_END = date(2027, 3, 27)
# il giro completo (una volta al giorno) arriva fino alla fine dell'estate 2027: venduto e check-in anche dei voli estivi.
# Le righe estive stanno nella stessa scheda (il sito legge quella); Dashboard_Totali resta solo inverno.
SUMMER_END = date(2027, 10, 30)
SHEET_NAME = "Monitoraggio_Aeroitalia_QSR"
ROME_TZ = ZoneInfo("Europe/Rome")
ALERT_EMAIL = "unrealuke2757@gmail.com"
TOLTI_TAB = "Voli_Tolti_XZ"
FULL_TAB = "Stato_Giro_Winter"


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


def get_dotrez_token():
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

    raise RuntimeError("Nessun token DotRez valido ottenuto.")


def search_availability(token, origin, dest, flight_date, anche_esauriti=False):
    url = f"{BASE_DOTREZ}/nsk/v4/availability/search/simple"
    payload = {
        "origin": origin,
        "destination": dest,
        "beginDate": flight_date,
        "passengers": {"types": [{"type": "ADT", "count": 1}]},
        "codes": {"currencyCode": "EUR"},
        "taxesAndFees": 2,
    }
    if anche_esauriti:
        # la ricerca normale nasconde i voli pieni: con questo filtro si vedono anche quelli
        payload["filters"] = {"maxConnections": 4, "type": "All", "exclusionType": "Default"}
    try:
        r = requests.post(
            url,
            headers=base_headers(token),
            json=payload,
            timeout=20,
        )
        if r.status_code == 200:
            return r.json()
        if r.status_code == 400 and "InvalidMarket" in (r.text or ""):
            # rotta non più esistente in Aeroitalia (es. Linate): è una risposta valida, cioè nessun volo.
            # Se la si contasse come errore, bloccherebbe il controllo dei voli tolti su tutte le rotte.
            return {"mercato_inesistente": True}
    except Exception:
        pass
    return None


def find_first_fare_key(node):
    if isinstance(node, dict):
        if node.get("fareAvailabilityKey"):
            return node["fareAvailabilityKey"]
        for v in node.values():
            res = find_first_fare_key(v)
            if res:
                return res
    elif isinstance(node, list):
        for item in node:
            res = find_first_fare_key(item)
            if res:
                return res
    return None


def extract_flights(avail_json, route, fdate):
    found = []

    def walk(node, ctx):
        if isinstance(node, dict):
            new_ctx = dict(ctx)
            if node.get("journeyKey"):
                new_ctx["journey_key"] = node["journeyKey"]
                fkey = find_first_fare_key(node)
                if fkey:
                    new_ctx["fare_key"] = fkey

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
                new_ctx["flight_number"] = f"{cc}{ident['identifier']}"
            elif node.get("flightNumber"):
                new_ctx["flight_number"] = str(node["flightNumber"])

            if "sold" in node and any(
                k in node for k in ("capacity", "lid", "available")
            ):
                std_raw = new_ctx.get("std", "")
                std_clean = std_raw[11:16] if len(std_raw) >= 16 else std_raw
                sta_raw = new_ctx.get("sta", "")
                sta_clean = sta_raw[11:16] if len(sta_raw) >= 16 else sta_raw
                found.append({
                    "route": route,
                    "fdate": fdate,
                    "month": fdate[:7],
                    "flight_number": new_ctx.get("flight_number", "XZ"),
                    "std_raw": std_raw,
                    "std": std_clean,
                    "sta": sta_clean,
                    "capacity": int(
                        node.get("capacity") or node.get("lid") or 189
                    ),
                    "sold": int(node.get("sold", 0)),
                    "journey_key": new_ctx.get("journey_key"),
                    "fare_key": new_ctx.get("fare_key"),
                })
                return

            for v in node.values():
                walk(v, new_ctx)
        elif isinstance(node, list):
            for item in node:
                walk(item, ctx)

    walk(avail_json, {})
    return found


def minutes_to_departure(std_raw, fdate, std_hhmm, now_rome):
    try:
        if std_raw and len(std_raw) >= 16:
            dt = datetime.fromisoformat(
                std_raw.replace("Z", "")
            ).replace(tzinfo=ROME_TZ)
        elif fdate and std_hhmm:
            dt = datetime.fromisoformat(
                f"{fdate}T{std_hhmm}:00"
            ).replace(tzinfo=ROME_TZ)
        else:
            return None
        return (dt - now_rome).total_seconds() / 60
    except Exception:
        return None


def get_checked_in_from_seatmap(journey_key, fare_key):
    if not journey_key or not fare_key:
        return None
    try:
        tok = get_dotrez_token()
        gql_payload = {
            "query": (
                "mutation sellTrip($sellTripRequest: Input_TripSellRequest) {"
                " tripAddv4(request: $sellTripRequest) {"
                " journeys { journeyKey } } }"
            ),
            "variables": {
                "sellTripRequest": {
                    "preventOverlap": True,
                    "keys": [
                        {
                            "journeyKey": journey_key,
                            "fareAvailabilityKey": fare_key,
                        }
                    ],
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
        for path in (
            "/nsk/v3/booking/seatmaps",
            "/nsk/v4/booking/seatmaps",
            "/nsk/v1/booking/seatmaps",
        ):
            r_sm = requests.get(
                f"{BASE_DOTREZ}{path}",
                headers=base_headers(tok),
                timeout=25,
            )
            if r_sm.status_code == 200:
                sm_json = r_sm.json()
                break

        if not sm_json:
            return None

        # Stati dei posti in Navitaire (numero o nome, a seconda della versione):
        #   5 Open = libero · 7 CheckedIn = passeggero con check-in fatto
        #   1 Reserved, 11 ReservedForPnr, 3 HeldForAnotherSession = posto assegnato a una prenotazione
        #   2 Blocked, 8 FleetBlocked, 12 SoftBlocked, 9 Restricted, 10 Broken, 13 Unavailable, 6 Missing = NON sono passeggeri
        # Prima si contava "tutto ciò che non è libero": così entravano anche i posti bloccati dalla
        # compagnia (file intere chiuse) e il check-in risultava più alto dei venduti.
        names = {"0": "UNKNOWN", "1": "RESERVED", "2": "BLOCKED", "3": "HELDFORANOTHERSESSION", "4": "HELDFORTHISSESSION",
                 "5": "OPEN", "6": "MISSING", "7": "CHECKEDIN", "8": "FLEETBLOCKED", "9": "RESTRICTED", "10": "BROKEN",
                 "11": "RESERVEDFORPNR", "12": "SOFTBLOCKED", "13": "UNAVAILABLE"}
        counts = {}

        def walk(node):
            if isinstance(node, dict):
                unit_type = str(node.get("type", "")).upper()
                if "availability" in node and unit_type in ("1", "SEAT"):
                    val = str(node["availability"]).upper().replace(" ", "")
                    val = names.get(val, val)
                    counts[val] = counts.get(val, 0) + 1
                    return
                for v in node.values():
                    walk(v)
            elif isinstance(node, list):
                for item in node:
                    walk(item)

        walk(sm_json)
        log(f"   [SEATMAP] stati dei posti: {dict(sorted(counts.items()))}")
        if not counts:
            return None
        return counts.get("CHECKEDIN", 0)
    except Exception as e:
        log(f"[WARN] Errore seatmap: {e}")
        return None


def safe_int(val, default=0):
    try:
        return int(str(val).strip())
    except Exception:
        return default


def get_or_create_tab(spreadsheet, title, cols=16):
    try:
        return spreadsheet.worksheet(title)
    except gspread.WorksheetNotFound:
        return spreadsheet.add_worksheet(title=title, rows=2000, cols=cols)


def load_existing_flights(ws):
    rows = ws.get_all_values()
    db = {}
    if len(rows) <= 1:
        return db

    for r in rows[1:]:
        if len(r) < 15 or not r[0]:
            continue
        # Compatibilità con vecchie righe da 15 colonne (senza STA)
        if len(r) == 15:
            r = r[:3] + [""] + r[3:]

        key = (r[0], r[4], r[5])  # (Data_Volo, Rotta, Volo)
        chk_val = (
            safe_int(r[12], None)
            if str(r[12]).strip() != ""
            else None
        )
        db[key] = {
            "fdate": r[0],
            "month": r[1],
            "std": r[2],
            "sta": r[3],
            "route": r[4],
            "flight_number": r[5],
            "capacity": safe_int(r[6]),
            "sold_ieri": safe_int(r[7]),
            "sold_oggi": safe_int(r[8]),
            "checked_in": chk_val,
            "last_update": r[15],
        }
    return db


def aggregate_group(flights_list):
    n_voli = len(flights_list)
    cap = sum(f["capacity"] for f in flights_list)
    sold_ieri = sum(f["sold_ieri"] for f in flights_list)
    sold_oggi = sum(f["sold_oggi"] for f in flights_list)
    delta_sold = sold_oggi - sold_ieri

    lf_ieri = round((sold_ieri / cap) * 100, 1) if cap else 0.0
    lf_oggi = round((sold_oggi / cap) * 100, 1) if cap else 0.0
    delta_lf = round(lf_oggi - lf_ieri, 1)

    chk_flights = [f for f in flights_list if f["checked_in"] is not None]
    n_chk = len(chk_flights)
    cap_chk = sum(f["capacity"] for f in chk_flights)
    tot_chk = sum(f["checked_in"] for f in chk_flights)
    tot_sold_chk = sum(f["sold_oggi"] for f in chk_flights)
    lf_chk = round((tot_chk / cap_chk) * 100, 1) if cap_chk else ""
    no_show = (tot_sold_chk - tot_chk) if n_chk else ""

    return [
        n_voli,
        cap,
        sold_ieri,
        sold_oggi,
        delta_sold,
        lf_oggi,
        delta_lf,
        n_chk,
        tot_chk if n_chk else "",
        lf_chk,
        no_show,
    ]


def write_winter_tab(spreadsheet, ws, db):
    headers = [
        "Data_Volo",
        "Mese",
        "STD",
        "STA",
        "Rotta",
        "Volo",
        "Capacity",
        "Sold_Ieri",
        "Sold_Oggi",
        "Delta_Sold",
        "LF_Sold_%",
        "Delta_LF_%",
        "Checked_In",
        "LF_Checkin_%",
        "No_Show",
        "Ultimo_Aggiornamento",
    ]
    sorted_items = sorted(
        db.values(),
        key=lambda x: (x["fdate"], x["route"], x["std"]),
    )

    matrix = [headers]
    for f in sorted_items:
        cap = f["capacity"]
        s_ieri = f["sold_ieri"]
        s_oggi = f["sold_oggi"]
        delta_s = s_oggi - s_ieri
        lf_ieri = round((s_ieri / cap) * 100, 1) if cap else 0.0
        lf_oggi = round((s_oggi / cap) * 100, 1) if cap else 0.0
        delta_lf = round(lf_oggi - lf_ieri, 1)
        chk = f["checked_in"]
        lf_chk = (
            round((chk / cap) * 100, 1)
            if (chk is not None and cap)
            else ""
        )
        no_show = (s_oggi - chk) if chk is not None else ""

        matrix.append([
            f["fdate"],
            f["month"],
            f["std"],
            f.get("sta", ""),
            f["route"],
            f["flight_number"],
            cap,
            s_ieri,
            s_oggi,
            delta_s,
            lf_oggi,
            delta_lf,
            chk if chk is not None else "",
            lf_chk,
            no_show,
            f["last_update"],
        ])

    if ws.col_count < 16:
        ws.add_cols(16 - ws.col_count)
    if len(matrix) > ws.row_count:
        ws.add_rows(len(matrix) - ws.row_count + 100)
    # prima si scrivono i dati nuovi, poi si svuotano solo le righe in più:
    # con ws.clear() il foglio restava vuoto per qualche secondo e chi lo leggeva in quel momento non trovava voli
    ws.update(
        values=matrix,
        range_name=f"A1:P{len(matrix)}",
        value_input_option="USER_ENTERED",
    )
    if ws.row_count > len(matrix):
        ws.batch_clear([f"A{len(matrix) + 1}:P{ws.row_count}"])
    ws.format(
        "A1:P1",
        {
            "backgroundColor": {"red": 0.09, "green": 0.22, "blue": 0.42},
            "textFormat": {
                "foregroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0},
                "bold": True,
            },
            "horizontalAlignment": "CENTER",
        },
    )
    ws.format(f"A2:P{len(matrix)}", {"horizontalAlignment": "CENTER"})
    ws.freeze(rows=1)
    ws.set_basic_filter(f"A1:P{len(matrix)}")

    spreadsheet.batch_update({
        "requests": [{
            "autoResizeDimensions": {
                "dimensions": {
                    "sheetId": ws.id,
                    "dimension": "COLUMNS",
                    "startIndex": 0,
                    "endIndex": 16,
                }
            }
        }]
    })


def write_dashboard_tab(spreadsheet, ws, db, ts_str):
    all_fl = [f for f in db.values() if f["fdate"] <= WINTER_END.isoformat()]
    cols_header = [
        "Categoria",
        "Voli",
        "Capacity",
        "Sold_Ieri",
        "Sold_Oggi",
        "Delta_Sold",
        "LF_Sold_%",
        "Delta_LF_%",
        "Voli_Chk",
        "Checked_In",
        "LF_Checkin_%",
        "No_Show",
    ]

    matrix = []
    header_rows = []

    matrix.append([f"DASHBOARD WINTER QSR (Aggiornato: {ts_str})"] + [""] * 11)
    matrix.append(["1. TOTALE GENERALE SEASON"] + [""] * 11)
    matrix.append(cols_header)
    header_rows.append(len(matrix))
    matrix.append(["TOTALE SEASON"] + aggregate_group(all_fl))
    matrix.append([""] * 12)

    matrix.append(["2. TOTALI PER ROTTA"] + [""] * 11)
    matrix.append(cols_header)
    header_rows.append(len(matrix))
    for o, d in ROUTES:
        r = f"{o}-{d}"
        r_fl = [f for f in all_fl if f["route"] == r]
        if r_fl:
            matrix.append([r] + aggregate_group(r_fl))
    matrix.append([""] * 12)

    matrix.append(["3. TOTALI PER MESE"] + [""] * 11)
    matrix.append(cols_header)
    header_rows.append(len(matrix))
    for m in sorted({f["month"] for f in all_fl}):
        m_fl = [f for f in all_fl if f["month"] == m]
        matrix.append([m] + aggregate_group(m_fl))

    ws.clear()
    ws.update(
        values=matrix,
        range_name=f"A1:L{len(matrix)}",
        value_input_option="USER_ENTERED",
    )
    ws.format("A1:L1", {"textFormat": {"bold": True, "fontSize": 12}})
    for r_idx in header_rows:
        ws.format(
            f"A{r_idx}:L{r_idx}",
            {
                "backgroundColor": {"red": 0.09, "green": 0.22, "blue": 0.42},
                "textFormat": {
                    "foregroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0},
                    "bold": True,
                },
                "horizontalAlignment": "CENTER",
            },
        )
    ws.format(f"B2:L{len(matrix)}", {"horizontalAlignment": "CENTER"})

    spreadsheet.batch_update({
        "requests": [{
            "autoResizeDimensions": {
                "dimensions": {
                    "sheetId": ws.id,
                    "dimension": "COLUMNS",
                    "startIndex": 0,
                    "endIndex": 12,
                }
            }
        }]
    })


GG = ["lun", "mar", "mer", "gio", "ven", "sab", "dom"]
CITTA = {"QSR": "Salerno", "LIN": "Milano Linate", "MXP": "Milano Malpensa",
         "GOA": "Genova", "TRS": "Trieste", "TRN": "Torino"}


def tratta(route):
    o, _, d = route.partition("-")
    return f"{CITTA.get(o, o)} → {CITTA.get(d, d)}"


def find_removed(db, letti, fetched, today_str, recheck):
    """Voli futuri che erano nel foglio e che il sito non mostra più.
    Conta solo i giorni letti bene; ogni sospetto viene riletto una seconda volta."""
    visti = {(f["fdate"], f["route"], f["flight_number"]) for f in fetched}
    sospetti = [k for k in db
                if k[0] > today_str and (k[1], k[0]) in letti and k not in visti]
    riletti = {}
    tolti = []
    for k in sorted(sospetti):
        g = (k[1], k[0])
        if g not in riletti:
            riletti[g] = recheck(*g)   # None = non letto
        if riletti[g] is not None and k[2] not in riletti[g]:
            tolti.append(k)
    return tolti


def removed_mail(ts_str, voli):
    """Oggetto e testo della mail: una riga per tratta e volo, con le date tolte."""
    per_citta, gruppi = {}, {}
    for f in voli:
        altro = [x for x in f["route"].split("-") if x != "QSR"][0]
        per_citta[altro] = per_citta.get(altro, 0) + 1
        gruppi.setdefault((altro, f["route"], f["flight_number"], f["std"]), []).append(f)
    elenco = ", ".join(f"{CITTA.get(c, c)} {n}" for c, n in sorted(per_citta.items(), key=lambda x: -x[1]))
    subject = f"[!!! SALERNO: {len(voli)} VOLI TOLTI !!!] Aeroitalia: {elenco} · {ts_str}"
    righe = [f"Aeroitalia ha tolto {len(voli)} voli su Salerno ({elenco}).",
             f"Posti già venduti su questi voli: {sum(f['sold_oggi'] for f in voli)}.", ""]
    prec = None
    for (altro, route, num, std), ff in sorted(gruppi.items()):
        if altro != prec:
            righe += ([""] if prec else []) + [CITTA.get(altro, altro).upper()]
            prec = altro
        date_ = []
        for f in sorted(ff, key=lambda x: x["fdate"]):
            d = date.fromisoformat(f["fdate"])
            date_.append(f"{GG[d.weekday()]} {d:%d/%m} ({f['sold_oggi']} venduti)")
        righe.append(f"  • {tratta(route)}, {num} delle {std}: " + ", ".join(date_))
    righe += ["", "Ogni volo è stato cercato due volte sul sito Aeroitalia prima di questo avviso.",
              f"L'elenco resta nella scheda {TOLTI_TAB} del foglio."]
    return subject, "\n".join(righe)


def send_mail(subject, text):
    pw = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    if not pw:
        log("[MAIL] GMAIL_APP_PASSWORD mancante: avviso non inviato")
        return False
    msg = MIMEText(text, "plain", "utf-8")
    msg["From"] = msg["To"] = ALERT_EMAIL
    msg["Subject"] = subject
    try:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=20) as s:
            s.starttls()
            s.login(ALERT_EMAIL, pw)
            s.send_message(msg)
        log("[MAIL] avviso inviato")
        return True
    except Exception as e:
        log(f"[MAIL] non inviata: {e}")
        return False


def main():
    log("[START] Avvio script monitoraggio QSR...")
    now_rome = datetime.now(ROME_TZ)
    today = now_rome.date()
    today_str = today.strftime("%Y-%m-%d")
    ts_str = now_rome.strftime("%Y-%m-%d %H:%M")

    mode = os.environ.get("MODE", "").strip().lower()
    is_manual = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"

    creds_json = json.loads(os.environ["GOOGLE_CREDENTIALS_JSON"])
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = Credentials.from_service_account_info(creds_json, scopes=scopes)
    spreadsheet = gspread.authorize(creds).open(SHEET_NAME)

    ws_full = get_or_create_tab(spreadsheet, FULL_TAB, cols=2)
    last_full = str(ws_full.acell("B1").value or "")[:10]

    if mode == "checkin_only":
        do_full_winter = False
        total_days = 2  # oggi e domani (copre tutta la finestra check-in 48h)
        run_label = "SOLO CHECK-IN (OGGI+DOMANI)"
    else:
        # Prima il giro completo partiva solo tra le 8:00 e le 8:14: se GitHub avviava in ritardo saltava
        # tutto il giorno. Ora parte al primo avvio utile dopo le 8, una volta al giorno.
        do_full_winter = is_manual or (
            now_rome.hour >= 8 and last_full != today_str
        )
        total_days = (SUMMER_END - today).days + 1 if do_full_winter else 3
        run_label = (
            "INVERNO + ESTATE" if do_full_winter else "CHECK-IN PERIODICO"
        )

    ws_winter = get_or_create_tab(spreadsheet, "Winter_Voli", cols=16)
    ws_dash = get_or_create_tab(spreadsheet, "Dashboard_Totali", cols=12)

    db = load_existing_flights(ws_winter)
    token = get_dotrez_token()
    log(f"[OK] Token ottenuto. Voli gia in memoria: {len(db)}")

    tasks = [
        (origin, dest, (today + timedelta(days=d)).strftime("%Y-%m-%d"))
        for d in range(total_days)
        for (origin, dest) in ROUTES
    ]
    log(f"Avvio rilevazione ({run_label}): {len(tasks)} chiamate...")

    fetched = []
    letti = set()   # (rotta, giorno) letti senza errori
    with ThreadPoolExecutor(max_workers=4) as ex:
        futures = {
            ex.submit(search_availability, token, o, d, dt): (f"{o}-{d}", dt)
            for (o, d, dt) in tasks
        }
        for fut in as_completed(futures):
            route, fdate = futures[fut]
            avail = fut.result()
            if avail:
                letti.add((route, fdate))
                fetched.extend(extract_flights(avail, route, fdate))

    log(f"[OK] Estratti {len(fetched)} voli dalle availability.")

    for fl in fetched:
        key = (fl["fdate"], fl["route"], fl["flight_number"])
        old = db.get(key)

        if old:
            old_date = old["last_update"][:10] if old["last_update"] else ""
            sold_ieri = (
                old["sold_oggi"]
                if old_date != today_str
                else old["sold_ieri"]
            )
            checked_in = old["checked_in"]
            sta_val = fl["sta"] or old.get("sta", "")
        else:
            sold_ieri = fl["sold"]
            checked_in = None
            sta_val = fl["sta"]

        # Aggiorna Checked_In nelle 48h prima del volo, fino a T-3h 10m (190 min)
        mins = minutes_to_departure(
            fl["std_raw"], fl["fdate"], fl["std"], now_rome
        )
        if mins is not None and 190 <= mins <= 2880:
            chk = get_checked_in_from_seatmap(
                fl["journey_key"], fl["fare_key"]
            )
            if chk is not None and chk > fl["sold"]:
                log(f"[ATTENZIONE] {fl['route']} {fl['fdate']}: check-in {chk} > venduti {fl['sold']}, dato non scritto")
            elif chk is not None:
                checked_in = chk
                log(
                    f"[CHECK-IN] {fl['route']} {fl['fdate']} "
                    f"{fl['std']}->{sta_val} (T-{int(mins)}m) "
                    f"-> Chk: {checked_in}/{fl['sold']}"
                )

        db[key] = {
            "fdate": fl["fdate"],
            "month": fl["month"],
            "std": fl["std"],
            "sta": sta_val,
            "route": fl["route"],
            "flight_number": fl["flight_number"],
            "capacity": fl["capacity"],
            "sold_ieri": sold_ieri,
            "sold_oggi": fl["sold"],
            "checked_in": checked_in,
            "last_update": ts_str,
        }

    tolti = []
    if fetched and len(letti) >= len(tasks) * 0.9:
        token2 = get_dotrez_token()

        def recheck(route, fdate):
            # un volo esaurito sparisce dalla ricerca normale ma NON è stato tolto
            av = search_availability(token2, *route.split("-"), fdate, anche_esauriti=True)
            if not av:
                return None
            return {f["flight_number"] for f in extract_flights(av, route, fdate)}

        chiavi = find_removed(db, letti, fetched, today_str, recheck)
        tolti = [db[k] for k in chiavi]
        if tolti:
            log(f"[VOLI TOLTI] {len(tolti)}: " + ", ".join(f"{f['route']} {f['fdate']} {f['flight_number']}" for f in tolti))
            ws_tolti = get_or_create_tab(spreadsheet, TOLTI_TAB, cols=7)
            righe = [[ts_str, f["fdate"], f["std"], f["route"], f["flight_number"],
                      f["sold_oggi"], f["last_update"]] for f in tolti]
            if not ws_tolti.acell("A1").value:
                righe.insert(0, ["Tolto_Rilevato", "Data_Volo", "STD", "Rotta", "Volo",
                                 "Venduti", "Ultima_Volta_Visto"])
            ws_tolti.append_rows(righe, value_input_option="USER_ENTERED")
            # se la mail non parte i voli restano in Winter_Voli e l'avviso si ripete al giro dopo
            if send_mail(*removed_mail(ts_str, tolti)):
                for k in chiavi:
                    del db[k]
    elif fetched:
        log(f"[WARN] letti solo {len(letti)}/{len(tasks)} giorni: controllo voli tolti saltato")

    if fetched:
        if do_full_winter and len(letti) >= len(tasks) * 0.9:
            ws_full.update(values=[["Ultimo giro completo", ts_str]], range_name="A1:B1", value_input_option="RAW")
        write_winter_tab(spreadsheet, ws_winter, db)
        write_dashboard_tab(spreadsheet, ws_dash, db, ts_str)
        log(
            f"[OK] Aggiornati Winter_Voli ({len(db)} voli) e Dashboard_Totali."
        )
    else:
        log("[WARN] Nessun volo estratto da Navitaire.")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log("[FATAL ERROR]")
        traceback.print_exc(file=sys.stdout)
        sys.stdout.flush()
        sys.exit(1)