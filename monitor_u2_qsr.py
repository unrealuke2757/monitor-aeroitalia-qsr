import json
import os
import smtplib
import sys
import time
import traceback
import uuid
from datetime import datetime, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from zoneinfo import ZoneInfo

import gspread
from curl_cffi import requests as cffi_requests
from google.oauth2.service_account import Credentials

ROME_TZ = ZoneInfo("Europe/Rome")

SHEET_NAME = "Monitoraggio_Aeroitalia_QSR"
LIVE_TAB = "EasyJet_Live_QSR"
SNAPSHOT_TAB = "EasyJet_Snapshot_QSR"
ALERT_EMAIL = "unrealuke2757@gmail.com"

SUMMER_END = "2027-12-31"

# Include aeroporti singoli e codici area/città easyJet (*LO, *PA, *MI)
WATCH_TARGETS = [
    "MXP", "LIN", "*MI",
    "ORY", "CDG", "*PA",
    "LGW", "LTN", "STN", "SEN", "*LO",
    "BSL", "GVA", "BER", "NCE", "LYS", "AMS", "BCN", "MAN", "BRS",
]

ROUTES_URL = "https://www.easyjet.com/api/routepricing/v3/routes"
AIRPORTS_FUNNEL_URL = "https://www.easyjet.com/funnel/api/query/search/airports"

HEADERS = {
    "accept": "application/json",
    "accept-language": "it-IT,it;q=0.9,en-US;q=0.8,en;q=0.7",
    "content-type": "application/json",
    "origin": "https://www.easyjet.com",
    "referer": "https://www.easyjet.com/it/buy/flights?isOneWay=off",
}


def log(msg):
    print(msg, flush=True)


def make_session():
    sess = cffi_requests.Session(impersonate="chrome124")
    sess.headers.update(HEADERS)
    return sess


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


def safe_ws_update(ws, mat, col_end_letter):
    for attempt in range(3):
        try:
            ws.clear()
            if len(mat) > ws.row_count:
                ws.add_rows(len(mat) - ws.row_count + 50)
            ws.update(
                values=mat,
                range_name=f"A1:{col_end_letter}{len(mat)}",
                value_input_option="USER_ENTERED",
            )
            return True
        except Exception as e:
            wait = 3 * (attempt + 1)
            log(f"   [WARN Sheets retry {attempt + 1}/3] {e} — attendo {wait}s...")
            time.sleep(wait)
    log(f"   [ERRORE] Impossibile aggiornare '{ws.title}' dopo 3 tentativi.")
    return False


def warmup_session(sess):
    log("=== 1. WARM-UP SESSIONE EASYJET ===")
    try:
        r = sess.get("https://www.easyjet.com/it", timeout=20)
        log(f"   GET https://www.easyjet.com/it -> HTTP {r.status_code}")
    except Exception as e:
        log(f"   [WARN] Errore warm-up: {e}")


def fetch_easyjet_routes(sess):
    """Scarica /api/routepricing/v3/routes con date esatte startDate -> endDate."""
    log("\n=== 2. DATABASE ROTTE IN VENDITA (routepricing/v3/routes) ===")
    r = sess.get(ROUTES_URL, timeout=20)
    log(f"   GET {ROUTES_URL} -> HTTP {r.status_code}")
    if r.status_code != 200:
        raise RuntimeError(f"Errore {ROUTES_URL}: HTTP {r.status_code}")

    data = r.json()
    qsr_routes = {}

    def walk(node):
        if isinstance(node, dict):
            o = str(
                node.get("originIata") or node.get("OriginIata") or ""
            ).upper()
            d = str(
                node.get("destinationIata") or node.get("DestinationIata") or ""
            ).upper()
            if len(o) == 3 and len(d) == 3 and "QSR" in (o, d):
                sd = str(node.get("startDate") or "")[:10] or "N/D"
                ed = str(node.get("endDate") or "")[:10] or "N/D"
                qsr_routes[f"{o}-{d}"] = f"{sd} -> {ed}"
                # tutti i campi della rotta nel log: servono per capire se easyJet indica anche i giorni operati
                log(f"   [ROUTE RAW] {o}-{d}: {json.dumps({k: v for k, v in node.items() if not isinstance(v, (dict, list))}, ensure_ascii=False)[:900]}")
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(data)
    for rt, rng in sorted(qsr_routes.items()):
        log(f"   [ROUTE DB] {rt}: {rng}")
    return qsr_routes


GIORNI = ["Lun", "Mar", "Mer", "Gio", "Ven", "Sab", "Dom"]
DAILY_URL = "https://www.easyjet.com/api/routepricing/v3/searchfares/GetLowestDailyFares"


def fetch_daily(qsr_routes):
    """Voli in vendita giorno per giorno (lo stesso dato del calendario prezzi del sito): da qui si vedono
    i giorni della settimana operati, quindi anche una frequenza in più (es. il sabato) appena va in vendita.
    Richiesta normale, senza camuffamenti: se easyJet la rifiuta si salta e resta il valore precedente."""
    import requests
    log("\n=== 2b. VOLI IN VENDITA GIORNO PER GIORNO (GetLowestDailyFares) ===")
    out = {}
    for rt in sorted(qsr_routes):
        o, d = rt.split("-")
        try:
            r = requests.get(DAILY_URL, params={"departureAirport": o, "arrivalAirport": d, "currency": "EUR"},
                             headers={"accept": "application/json", "user-agent": "InfoVoli-FlySalerno/1.0 (monitoraggio operativo QSR)"},
                             timeout=20)
            if r.status_code != 200:
                log(f"   [{rt}] HTTP {r.status_code}: saltata")
                continue
            fl = [x for x in r.json() if isinstance(x, dict) and x.get("departureDateTime")]
        except Exception as e:
            log(f"   [{rt}] errore {type(e).__name__}: saltata")
            continue
        if not fl:
            out[rt] = "NESSUN VOLO IN VENDITA"
        else:
            fl.sort(key=lambda x: x["departureDateTime"])
            combos = {}
            for x in fl:
                dt = datetime.fromisoformat(x["departureDateTime"][:19])
                combos.setdefault(f"U2 {x.get('flightNumber', '')} {dt:%H:%M}", set()).add(dt.weekday())
            parts = [f"{k} ({', '.join(GIORNI[g] for g in sorted(v))})" for k, v in sorted(combos.items())]
            # niente conteggio dei voli: cambierebbe a ogni volo esaurito e manderebbe mail inutili
            out[rt] = (f"{fl[0]['departureDateTime'][:10]} -> {fl[-1]['departureDateTime'][:10]} | "
                       + " · ".join(parts))
        log(f"   [DAILY] {rt}: {out[rt]}")
        time.sleep(1)
    return out


SCHED_URL = "https://www.easyjet.com/homepage/api/availability"
# gruppi città di easyJet: con "tutti gli aeroporti" il calendario della home mostra anche i giorni
# già programmati ma non ancora in vendita (date senza prezzo), es. il sabato su Parigi
SCHED_GROUPS = {"*PA": "PARIS", "*MI": "MILAN", "*LO": "LONDON"}


def fetch_schedule():
    """Programma per gruppo città (lo stesso dato del calendario della home easyJet).
    Ritorna {"QSR-*PA (programma)": "...", ...}: per ogni giorno della settimana prima e ultima data
    e quanti voli, separando andata (da QSR) e ritorno (verso QSR)."""
    import requests
    # easyJet rifiuta una data di inizio nel passato: si parte da oggi e si guarda avanti 13 mesi
    today = datetime.now(ROME_TZ).date()
    start, end = today.isoformat(), (today + timedelta(days=395)).isoformat()
    log("\n=== 2c. PROGRAMMA VOLI ANCHE NON IN VENDITA (calendario home, tutti gli aeroporti) ===")
    out = {}
    for grp, market in SCHED_GROUPS.items():
        try:
            r = requests.get(SCHED_URL, params={
                "origin": "QSR", "destination": grp, "currency": "EUR", "isReturn": "true",
                "destinationMarketGroup": market, "startDate": start, "endDate": end, "isWorldwide": "false",
            }, headers={"accept": "application/json", "user-agent": "InfoVoli-FlySalerno/1.0 (monitoraggio operativo QSR)"},
                timeout=20)
            if r.status_code != 200:
                log(f"   [{grp}] HTTP {r.status_code}: saltato")
                continue
            j = r.json()
        except Exception as e:
            log(f"   [{grp}] errore {type(e).__name__}: saltato")
            continue
        for lab, key in (("QSR-" + grp, "departureFlights"), (grp + "-QSR", "returnFlights")):
            days = sorted({str(x.get("date"))[:10] for x in j.get(key) or [] if isinstance(x, dict) and x.get("date")})
            if not days:
                val = "NESSUN VOLO PROGRAMMATO"
            else:
                byw = {}
                for d in days:
                    byw.setdefault(datetime.strptime(d, "%Y-%m-%d").weekday(), []).append(d)
                val = " · ".join(f"{GIORNI[w]} {v[0][8:]}/{v[0][5:7]}-{v[-1][8:]}/{v[-1][5:7]} ({len(v)})"
                                 for w, v in sorted(byw.items()))
            out[f"{lab} (programma)"] = val
            log(f"   [PROGRAMMA] {lab}: {val}")
        time.sleep(1)
    return out


def fetch_funnel_airports(sess):
    """Interroga /funnel/api/query/search/airports con gli header richiesti ed estrae il nodo QSR e i gruppi *LO/*PA/*MI."""
    log("\n=== 3. SCAVO ANAGRAFICA & BOZZE (funnel/api/query/search/airports) ===")
    funnel_headers = {
        "x-language-code": "it",
        "x-transaction-id": str(uuid.uuid4()),
        "cache-control": "no-cache",
        "pragma": "no-cache",
    }

    r = sess.get(AIRPORTS_FUNNEL_URL, headers=funnel_headers, timeout=20)
    log(f"   GET {AIRPORTS_FUNNEL_URL} -> HTTP {r.status_code} ({len(r.content)} bytes)")
    if r.status_code != 200:
        log(f"   [WARN] Risposta non 200: {r.text[:250]}")
        return {}, []

    payload = r.json()
    qsr_node = None
    group_nodes = {}
    qsr_linked_codes = set()

    def walk(node):
        nonlocal qsr_node
        if isinstance(node, dict):
            code = str(
                node.get("code")
                or node.get("iata")
                or node.get("iataCode")
                or node.get("airportCode")
                or ""
            ).upper()
            if code == "QSR":
                qsr_node = node
            elif code in ("*LO", "*PA", "*MI", "LON", "PAR", "MIL"):
                group_nodes[code] = node

            # Cerca anche aeroporti che citano QSR nelle loro destinazioni
            for k, v in node.items():
                if isinstance(v, list) and "QSR" in [
                    str(x).upper() for x in v if isinstance(x, str)
                ]:
                    if code:
                        qsr_linked_codes.add(code)
                walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(payload)

    if qsr_node:
        log(f"   [FUNNEL QSR] {json.dumps(qsr_node, ensure_ascii=False)[:1000]}")
        # Estrae eventuali codici destinazione presenti dentro il nodo QSR
        for v in qsr_node.values():
            if isinstance(v, list):
                for item in v:
                    if isinstance(item, str) and 2 <= len(item) <= 4:
                        qsr_linked_codes.add(item.upper())
                    elif isinstance(item, dict):
                        c = str(
                            item.get("code")
                            or item.get("iata")
                            or item.get("iataCode")
                            or ""
                        ).upper()
                        if c:
                            qsr_linked_codes.add(c)
    else:
        log("   [FUNNEL] Nodo QSR non trovato con chiave standard; stampo chiavi root:")
        if isinstance(payload, dict):
            log(f"   Root keys: {list(payload.keys())[:20]}")
        elif isinstance(payload, list) and payload:
            log(f"   Primo elemento lista: {json.dumps(payload[0], ensure_ascii=False)[:300]}")

    for gk, gv in sorted(group_nodes.items()):
        log(f"   [FUNNEL GROUP {gk}] {json.dumps(gv, ensure_ascii=False)[:350]}")

    sorted_links = sorted(qsr_linked_codes - {"QSR"})
    log(f"   [FUNNEL LINKS QSR] ({len(sorted_links)}): {sorted_links}")
    return qsr_node or {}, sorted_links


def send_gmail_alert(ts_str, changes):
    if not changes:
        log("[INFO] Nessuna variazione easyJet QSR: nessuna mail inviata.")
        return

    app_password = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    if not app_password:
        log("[WARN] GMAIL_APP_PASSWORD non impostata nei Secrets di GitHub.")
        return

    subject = f"[ALERT EASYJET QSR] {len(changes)} variazioni rilevate - {ts_str}"
    lines = [
        f"Rilevate {len(changes)} variazioni easyJet su Salerno (QSR) alle {ts_str}:",
        "",
    ]
    for _, tipo, target, old_v, new_v in changes:
        lines.append(f"- [{tipo}] {target}: {old_v} -> {new_v}")

    msg = MIMEMultipart()
    msg["From"] = ALERT_EMAIL
    msg["To"] = ALERT_EMAIL
    msg["Subject"] = subject
    msg.attach(MIMEText("\n".join(lines), "plain", "utf-8"))

    try:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=15) as server:
            server.starttls()
            server.login(ALERT_EMAIL, app_password)
            server.send_message(msg)
        log(f"[OK] Mail inviata a {ALERT_EMAIL}.")
    except Exception as e:
        log(f"[WARN] Errore invio mail Gmail: {e}")


def update_sheets_and_diff(spreadsheet, ts_str, qsr_routes, funnel_links, daily=None):
    if spreadsheet is None:
        log("[INFO] GOOGLE_CREDENTIALS_JSON non impostato.")
        return []

    current_kv = {}
    for rt, rng in sorted(qsr_routes.items()):
        current_kv[f"U2_ROUTE|{rt}"] = rng

    for rt, val in (daily or {}).items():
        current_kv[f"U2_DAYS|{rt}"] = val

    if funnel_links:
        current_kv["U2_FUNNEL|QSR_LINKS"] = ", ".join(funnel_links)

    for dest in WATCH_TARGETS:
        out_ok = f"QSR-{dest}" in qsr_routes
        in_ok = f"{dest}-QSR" in qsr_routes
        in_funnel = dest in funnel_links
        if out_ok and in_ok:
            st = f"ATTIVA ({qsr_routes[f'QSR-{dest}']})"
        elif out_ok or in_ok:
            st = "PARZIALE"
        elif in_funnel:
            st = "BOZZA_IN_FUNNEL"
        else:
            st = "NON_CARICATA"
        current_kv[f"U2_WATCH|QSR-{dest}"] = st

    try:
        ws_snap = spreadsheet.worksheet(SNAPSHOT_TAB)
    except gspread.WorksheetNotFound:
        ws_snap = spreadsheet.add_worksheet(title=SNAPSHOT_TAB, rows=500, cols=3)

    prev_rows = ws_snap.get_all_values()
    prev_kv = {r[0]: r[1] for r in prev_rows[1:] if len(r) >= 2 and r[0]}

    changes = []
    if prev_kv:
        for k in sorted(set(prev_kv.keys()) | set(current_kv.keys())):
            if k.startswith("U2_DAYS") and (k not in prev_kv or k not in current_kv):
                continue   # prima lettura, o lettura giornaliera saltata in questo giro: nessuna variazione
            old_v = prev_kv.get(k, "ASSENTE")
            new_v = current_kv.get(k, "RIMOSSO")
            if old_v != new_v:
                tipo, target = k.split("|", 1)
                changes.append([ts_str, tipo, target, old_v, new_v])
                log(f"   [DIFF U2] [{tipo}] {target}: {old_v} -> {new_v}")

    send_gmail_alert(ts_str, changes)

    snap_mat = [["Chiave", "Valore", "Aggiornato"]] + [
        [k, current_kv[k], ts_str] for k in sorted(current_kv.keys())
    ]
    safe_ws_update(ws_snap, snap_mat, "C")

    try:
        ws_live = spreadsheet.worksheet(LIVE_TAB)
    except gspread.WorksheetNotFound:
        ws_live = spreadsheet.add_worksheet(title=LIVE_TAB, rows=500, cols=5)

    def pad5(row):
        r = list(row)
        while len(r) < 5:
            r.append("")
        return r[:5]

    mat = [
        pad5([f"MONITORAGGIO EASYJET QSR - FORENSE FINO AL {SUMMER_END} (Ultimo check: {ts_str})"]),
        pad5(["1. ROTTE QSR IN VENDITA (START -> END)"]),
        pad5(["Rotta", "Finestra_Vendita"]),
    ]
    for rt, rng in sorted(qsr_routes.items()):
        mat.append(pad5([rt, rng]))

    if daily:
        mat.append(pad5(["Giorni in vendita", ""]))
        for rt, val in sorted(daily.items()):
            mat.append(pad5([rt, val]))

    mat.extend([
        pad5([]),
        pad5(["2. WATCHLIST SCALI & CODICI AREA (*LO, *PA, *MI, LGW, BSL, GVA)"]),
        pad5(["Target", "Stato"]),
    ])
    for dest in WATCH_TARGETS:
        rt = f"QSR-{dest}"
        mat.append(pad5([rt, current_kv.get(f"U2_WATCH|{rt}", "N/D")]))

    mat.extend([
        pad5([]),
        pad5(["3. ULTIME VARIAZIONI RILEVATE"]),
        pad5(["Timestamp", "Tipo", "Target", "Prima", "Dopo"]),
    ])
    if changes:
        for ch in changes:
            mat.append(pad5(ch))
    else:
        mat.append(pad5([ts_str, "CHECK", "Nessuna variazione", "-", "-"]))

    if safe_ws_update(ws_live, mat, "E"):
        log(f"[OK] Aggiornato '{LIVE_TAB}' ({len(changes)} variazioni).")
    return changes


def main():
    ts_str = datetime.now(ROME_TZ).strftime("%Y-%m-%d %H:%M")
    log(f"[START] Monitoraggio Forense easyJet QSR ({ts_str})\n")
    sess = make_session()
    spreadsheet = get_spreadsheet()

    warmup_session(sess)
    qsr_routes = fetch_easyjet_routes(sess)
    daily = fetch_daily(qsr_routes)
    daily.update(fetch_schedule())
    _, funnel_links = fetch_funnel_airports(sess)
    update_sheets_and_diff(spreadsheet, ts_str, qsr_routes, funnel_links, daily)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc(file=sys.stdout)
        sys.exit(1)
