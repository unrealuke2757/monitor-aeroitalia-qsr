import json
import os
import re
import smtplib
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from zoneinfo import ZoneInfo

import gspread
from curl_cffi import requests as cffi_requests
from google.oauth2.service_account import Credentials

ROME_TZ = ZoneInfo("Europe/Rome")

SHEET_NAME = "Monitoraggio_Aeroitalia_QSR"
LIVE_TAB = "Volotea_Live_QSR"
SNAPSHOT_TAB = "Volotea_Snapshot_QSR"
ALERT_EMAIL = "unrealuke2757@gmail.com"

SUMMER_START = "2027-03-28"
SUMMER_END = "2027-10-30"

# Basi e scali principali Volotea (Italia, Francia, Spagna, Grecia, Europa)
VOLOTEA_CANDIDATES = sorted({
    # Italia
    "VRN", "VCE", "OLB", "CAG", "AHO", "CTA", "PMO", "GOA", "TRN",
    "FLR", "BLQ", "BRI", "BDS", "NAP", "FCO", "BGY", "MXP", "LIN",
    "AOI", "PSR", "SUF", "TPS", "CIY", "LMP", "PNL",
    # Francia
    "NTE", "BOD", "TLS", "MRS", "LYS", "SXB", "LIL", "NCE", "LDE",
    "BES", "BIA", "AJA", "FSC", "CLY", "MPL", "PUF", "RNS", "EAP",
    # Spagna & Portogallo
    "BIO", "OVD", "BCN", "MAD", "AGP", "SVQ", "VLC", "ALC", "IBZ",
    "PMI", "MAH", "TFS", "LPA", "ACE", "FUE", "SCQ", "ZAZ", "OPO",
    "LIS", "FAO",
    # Grecia & Europa
    "ATH", "JMK", "JTR", "CFU", "HER", "RHO", "ZTH", "CHQ", "KGS",
    "SKG", "PRG", "VIE", "STR", "HAM", "BER", "MUC", "BRU", "LUX",
    "LGW", "STN", "DBV", "SPU", "SJJ", "MLA",
})

HEADERS = {
    "accept": "application/json, text/plain, */*",
    "accept-language": "it-IT,it;q=0.9,en-US;q=0.8,en;q=0.7",
    "origin": "https://www.volotea.com",
    "referer": "https://www.volotea.com/it/",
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
            if len(mat) > ws.row_count:
                ws.add_rows(len(mat) - ws.row_count + 50)
            ws.update(
                values=mat,
                range_name=f"A1:{col_end_letter}{len(mat)}",
                value_input_option="USER_ENTERED",
            )
            if ws.row_count > len(mat):
                ws.batch_clear([f"A{len(mat) + 1}:{col_end_letter}{ws.row_count}"])
            return True
        except Exception as e:
            wait = 3 * (attempt + 1)
            log(f"   [WARN Sheets retry {attempt + 1}/3] {e} — attendo {wait}s...")
            time.sleep(wait)
    log(f"   [ERRORE] Impossibile aggiornare '{ws.title}' dopo 3 tentativi.")
    return False


GIORNI = ["Lun", "Mar", "Mer", "Gio", "Ven", "Sab", "Dom"]


def parse_schedule(payload, rt=None):
    """Legge i voli dal file {O}-{D}_schedule.json di Volotea.
    Le date nel file sono nel formato 202709041915 (anno, mese, giorno, ora, minuti), senza trattini:
    la versione precedente cercava solo date tipo 2027-09-04 e quindi trovava sempre 0 date.
    Il file di una rotta contiene a volte anche la tratta inversa: si tengono solo i voli della rotta richiesta."""
    flights = []
    if not isinstance(payload, dict):
        return flights
    for key, lst in payload.items():
        if rt and key != rt:
            continue
        for f in lst or []:
            if not isinstance(f, dict):
                continue
            dep = str(f.get("Departure") or "")
            if len(dep) < 12 or not dep[:12].isdigit():
                continue
            day = f"{dep[:4]}-{dep[4:6]}-{dep[6:8]}"
            flights.append({
                "date": day,
                "time": f"{dep[8:10]}:{dep[10:12]}",
                "flight": f"{f.get('CarrierCode') or 'V7'} {f.get('FlightNumber') or ''}",
                "seats": f.get("AvailableSeats"),
            })
    flights.sort(key=lambda x: (x["date"], x["time"]))
    return flights


def weekdays(flights):
    ds = sorted({datetime.strptime(f["date"], "%Y-%m-%d").weekday() for f in flights})
    return ", ".join(GIORNI[d] for d in ds)


def describe(flights):
    """Riassunto stabile (cambia solo se cambiano davvero date, giorni, orari o numeri volo)."""
    s27 = [f for f in flights if SUMMER_START <= f["date"] <= SUMMER_END]
    if s27:
        voli = sorted({f"{f['flight']} {f['time']}" for f in s27})
        return (f"APERTO S27: {len(s27)} voli, {s27[0]['date']} -> {s27[-1]['date']} | "
                f"giorni: {weekdays(s27)} | {', '.join(voli)}")
    if flights:
        return f"NON IN VENDITA S27 (nel file solo voli vecchi, ultimo {flights[-1]['date']})"
    return "NON IN VENDITA S27 (file vuoto)"


def sanity_check_cdn(sess):
    """Verifica su GOA-NAP che la CDN Volotea risponda regolarmente."""
    url = "https://json.volotea.com/dist/schedule/GOA-NAP_schedule.json?v=1"
    r = sess.get(url, timeout=15)
    if r.status_code != 200:
        raise RuntimeError(f"Sanity check fallito su GOA-NAP: HTTP {r.status_code}")
    fl = parse_schedule(r.json(), "GOA-NAP")
    log(f"[OK] Sanity check CDN Volotea (GOA-NAP): HTTP 200 | {len(fl)} voli | {describe(fl)}")
    if not fl:
        raise RuntimeError("Sanity check: GOA-NAP senza voli leggibili, formato del file cambiato?")


UNREAD = set()   # tratte non lette in questo giro (errore di rete o del server)


def scan_qsr_cdn_schedules():
    """Sonda in parallelo tutti i file {O}-{D}_schedule.json per QSR (andata e ritorno)."""
    pairs = []
    for dest in VOLOTEA_CANDIDATES:
        pairs.append(("QSR", dest))
        pairs.append((dest, "QSR"))

    log(
        f"\n=== RADAR CDN VOLOTEA SU QSR "
        f"({len(VOLOTEA_CANDIDATES)} scali -> {len(pairs)} tratte A/R) ==="
    )

    def probe_pair(o, d):
        url = f"https://json.volotea.com/dist/schedule/{o}-{d}_schedule.json?v=1"
        try:
            sess = make_session()
            r = sess.get(url, timeout=12)
            if r.status_code == 200:
                return (f"{o}-{d}", parse_schedule(r.json(), f"{o}-{d}"))
            if r.status_code == 429 or r.status_code >= 500:
                UNREAD.add(f"{o}-{d}")
        except Exception:
            UNREAD.add(f"{o}-{d}")
        return None

    found = {}
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = [ex.submit(probe_pair, o, d) for (o, d) in pairs]
        for fut in as_completed(futs):
            res = fut.result()
            if res:
                rt, fl = res
                found[rt] = describe(fl)
                log(f"   [V7 QSR] {rt}: {found[rt]}")
                for f in fl:
                    if SUMMER_START <= f["date"] <= SUMMER_END:
                        log(f"      {f['date']} ({GIORNI[datetime.strptime(f['date'], '%Y-%m-%d').weekday()]}) {f['time']} {f['flight']} posti {f['seats']}")

    if not found:
        log("   Nessun file _schedule.json attivo rilevato per QSR.")
    return found


# ---------------------------------------------------------------- testo della mail (in italiano chiaro)
APT_IT = {"QSR": "Salerno", "VRN": "Verona", "VCE": "Venezia", "OLB": "Olbia", "CAG": "Cagliari", "AHO": "Alghero",
          "CTA": "Catania", "PMO": "Palermo", "GOA": "Genova", "TRN": "Torino", "FLR": "Firenze", "BLQ": "Bologna",
          "BRI": "Bari", "BDS": "Brindisi", "NAP": "Napoli", "FCO": "Roma Fiumicino", "BGY": "Bergamo",
          "MXP": "Milano Malpensa", "LIN": "Milano Linate", "AOI": "Ancona", "LMP": "Lampedusa", "PNL": "Pantelleria",
          "NTE": "Nantes", "BOD": "Bordeaux", "TLS": "Tolosa", "MRS": "Marsiglia", "LYS": "Lione", "SXB": "Strasburgo",
          "LIL": "Lilla", "NCE": "Nizza", "LDE": "Lourdes", "BIO": "Bilbao", "OVD": "Asturie", "BCN": "Barcellona",
          "MAD": "Madrid", "VLC": "Valencia", "PMI": "Palma di Maiorca", "ATH": "Atene", "JMK": "Mykonos",
          "JTR": "Santorini", "CFU": "Corfù"}
GG_IT = {"Lun": "lunedì", "Mar": "martedì", "Mer": "mercoledì", "Gio": "giovedì",
         "Ven": "venerdì", "Sab": "sabato", "Dom": "domenica"}


def _ap(c):
    return APT_IT.get(c, c)


def _dt(iso):
    y, m, d = iso.split("-")
    return f"{d}/{m}/{y}"


def _coppie(changes_rt):
    """Unisce andata e ritorno quando cambiano allo stesso modo: [(nome, [tratte], prima, dopo)]."""
    out, fatte = [], set()
    for rt, (a, b) in changes_rt.items():
        if rt in fatte:
            continue
        o, _, d = rt.partition("-")
        inv = f"{d}-{o}"
        if changes_rt.get(inv) == (a, b):
            altro = d if o == "QSR" else o
            out.append((f"Salerno ⇄ {_ap(altro)} (andata e ritorno)", [f"QSR-{altro}", f"{altro}-QSR"], a, b))
            fatte.update((rt, inv))
        else:
            out.append((f"{_ap(o)} → {_ap(d)}", [rt], a, b))
            fatte.add(rt)
    return out


def _v7_stato(v):
    """Riassunto scritto da describe() -> dict; None se non ci sono voli estivi."""
    m = re.match(r"APERTO S27: (\d+) voli, (\S+) -> (\S+) \| giorni: ([^|]*) \| (.*)", v or "")
    if not m:
        return None
    return {"n": int(m.group(1)), "da": m.group(2), "al": m.group(3),
            "giorni": ", ".join(GG_IT.get(g.strip(), g.strip()) for g in m.group(4).split(",")),
            "voli": m.group(5).strip()}


def _v7_desc(nome, rts, a, b):
    sa, sb = _v7_stato(a), _v7_stato(b)
    corto = nome.replace(" (andata e ritorno)", "")
    righe = []
    if sb and not sa:
        t = "NUOVA ROTTA IN VENDITA" if a == "ASSENTE" else "VOLI MESSI IN VENDITA"
        f = t if a == "ASSENTE" else "la rotta c'era ma senza voli estivi; ora sono IN VENDITA"
        righe = [f"{sb['n']} voli, dal {_dt(sb['da'])} al {_dt(sb['al'])}", f"Giorni: {sb['giorni']}",
                 f"Volo e orario: {sb['voli']}"]
    elif sa and sb:
        diff = sb["n"] - sa["n"]
        if diff < 0:
            t, f = f"VOLI TOLTI ({sa['n']}→{sb['n']})", f"VOLI TOLTI: {-diff} in meno (da {sa['n']} a {sb['n']})"
        elif diff > 0:
            t, f = f"voli aggiunti ({sa['n']}→{sb['n']})", f"voli AGGIUNTI: {diff} in più (da {sa['n']} a {sb['n']})"
        else:
            t, f = "orari o date cambiati", f"stesso numero di voli ({sb['n']}), cambiano orari o date"
        for k, et in (("da", "Primo volo"), ("al", "Ultimo volo"), ("giorni", "Giorni"), ("voli", "Volo e orario")):
            fmt = _dt if k in ("da", "al") else str
            if sa[k] != sb[k]:
                righe.append(f"{et}: prima {fmt(sa[k])}, ora {fmt(sb[k])}")
    elif sa:
        t = "VOLI SPARITI"
        f = "VOLI SPARITI: non ci sono più voli estivi in vendita"
        righe = [f"Prima c'erano {sa['n']} voli, dal {_dt(sa['da'])} al {_dt(sa['al'])} ({sa['giorni']})"]
    elif b == "RIMOSSO":
        t, f = "rotta tolta", "rotta tolta dagli orari Volotea (non aveva voli estivi in vendita)"
    elif a == "ASSENTE":
        t, f = "rotta inserita, niente voli", "rotta comparsa negli orari Volotea, ma ancora SENZA voli estivi in vendita"
    else:
        t, f = "nessun volo estivo", "ancora nessun volo estivo in vendita; è cambiato solo l'archivio dei voli passati"
    return f"{corto}: {t}", f"{nome}: {f}." + "".join(f"\n      {r}" for r in righe)


def v7_mail(ts_str, changes):
    rotte = {c[2]: (c[3], c[4]) for c in changes if c[2] != "STATO_GENERALE"}
    righe = [_v7_desc(*x) for x in _coppie(rotte)]
    if not righe:
        vuoto = changes[0][4] != "RIMOSSO"
        righe = [("nessuna rotta su Salerno" if vuoto else "Salerno di nuovo negli orari",
                  "Volotea non ha più nessuna rotta su Salerno." if vuoto else "Volotea ha di nuovo rotte su Salerno.")]
    altre = len(righe) - 1
    testa = righe[0][0] + (f" (+{altre} {'altra' if altre == 1 else 'altre'})" if altre else "")
    corpo = ["Volotea su Salerno · estate 2027", f"Controllo del {_dt(ts_str[:10])} alle {ts_str[11:]}", ""]
    corpo += [f"  • {r[1]}\n" for r in righe]
    corpo += ["Come leggere: si contano i voli pubblicati da Volotea tra il 28/03 e il 30/10/2027.", "", "Dettaglio tecnico:"]
    corpo += [f"  [{c[1]}] {c[2]}: {c[3]} -> {c[4]}" for c in changes]
    return f"[ALERT VOLOTEA QSR] {testa} · {ts_str}", "\n".join(corpo)


def send_gmail_alert(ts_str, changes):
    if not changes:
        log("[INFO] Nessuna variazione Volotea QSR: nessuna mail inviata.")
        return

    app_password = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    if not app_password:
        log("[WARN] GMAIL_APP_PASSWORD non impostata nei Secrets di GitHub.")
        return

    subject, body = v7_mail(ts_str, changes)

    msg = MIMEMultipart()
    msg["From"] = ALERT_EMAIL
    msg["To"] = ALERT_EMAIL
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain", "utf-8"))

    try:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=15) as server:
            server.starttls()
            server.login(ALERT_EMAIL, app_password)
            server.send_message(msg)
        log(f"[OK] Mail inviata a {ALERT_EMAIL}.")
    except Exception as e:
        log(f"[WARN] Errore invio mail Gmail: {e}")


def update_sheets_and_diff(spreadsheet, ts_str, found_qsr):
    if spreadsheet is None:
        log("[INFO] GOOGLE_CREDENTIALS_JSON non impostato.")
        return []

    current_kv = {}
    if found_qsr:
        for rt, val in sorted(found_qsr.items()):
            current_kv[f"V7_QSR|{rt}"] = val
    else:
        current_kv["V7_QSR|STATO_GENERALE"] = "NESSUNA_ROTTA_QSR_SU_CDN"

    try:
        ws_snap = spreadsheet.worksheet(SNAPSHOT_TAB)
    except gspread.WorksheetNotFound:
        ws_snap = spreadsheet.add_worksheet(title=SNAPSHOT_TAB, rows=500, cols=3)

    prev_rows = ws_snap.get_all_values()
    prev_kv = {r[0]: r[1] for r in prev_rows[1:] if len(r) >= 2 and r[0]}

    # tratta non letta per un errore: resta il valore di prima, così non parte un falso "voli spariti"
    for rt in UNREAD:
        k = f"V7_QSR|{rt}"
        if k in prev_kv:
            current_kv[k] = prev_kv[k]
            current_kv.pop("V7_QSR|STATO_GENERALE", None)

    # al primo giro col formato nuovo (date lette davvero) non si segnala nulla: cambierebbero tutte le righe
    current_kv["V7_META|formato"] = "v2"
    changes = []
    if prev_kv and prev_kv.get("V7_META|formato") == "v2":
        for k in sorted(set(prev_kv.keys()) | set(current_kv.keys())):
            if k.startswith("V7_META"):
                continue
            old_v = prev_kv.get(k, "ASSENTE")
            new_v = current_kv.get(k, "RIMOSSO")
            if old_v != new_v:
                tipo, target = k.split("|", 1)
                changes.append([ts_str, tipo, target, old_v, new_v])
                log(f"   [DIFF V7] [{tipo}] {target}: {old_v} -> {new_v}")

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
        pad5([f"MONITORAGGIO VOLOTEA QSR - RADAR CDN (Ultimo check: {ts_str})"]),
        pad5(["1. ROTTE QSR RILEVATE SU CDN VOLOTEA"]),
        pad5(["Rotta", "Stato_Operativo"]),
    ]
    if found_qsr:
        for rt, val in sorted(found_qsr.items()):
            mat.append(pad5([rt, val]))
    else:
        mat.append(pad5(["Nessuna rotta QSR caricata sulla CDN", f"Scali sondati: {len(VOLOTEA_CANDIDATES)} A/R"]))

    mat.extend([
        pad5([]),
        pad5(["2. ULTIME VARIAZIONI RILEVATE"]),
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
    log(f"[START] Monitoraggio Volotea QSR ({ts_str})\n")
    sess = make_session()
    spreadsheet = get_spreadsheet()

    sanity_check_cdn(sess)
    found_qsr = scan_qsr_cdn_schedules()
    update_sheets_and_diff(spreadsheet, ts_str, found_qsr)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc(file=sys.stdout)
        sys.exit(1)
