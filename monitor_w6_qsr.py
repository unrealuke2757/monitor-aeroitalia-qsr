import json
import os
import re
import smtplib
import sys
import time
import traceback
from datetime import date, datetime, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from zoneinfo import ZoneInfo

import gspread
from curl_cffi import requests as cffi_requests
from google.oauth2.service_account import Credentials

ROME_TZ = ZoneInfo("Europe/Rome")

SHEET_NAME = "Monitoraggio_Aeroitalia_QSR"
LIVE_TAB = "WizzAir_Live_QSR"
SNAPSHOT_TAB = "WizzAir_Snapshot_QSR"
ALERT_EMAIL = "unrealuke2757@gmail.com"

PRICES_TAB = "WizzAir_Prezzi_QSR"
PER_FLIGHT = []   # prezzo di ogni volo letto in questo giro (riempito da fetch_summer27_timetables)
GIORNI = ["Lun", "Mar", "Mer", "Gio", "Ven", "Sab", "Dom"]

SUMMER_START = date(2027, 3, 28)
SUMMER_END = date(2027, 10, 30)

HEADERS = {
    "accept": "application/json, text/plain, */*",
    "accept-language": "it-IT,it;q=0.9,en-US;q=0.8,en;q=0.7",
    "content-type": "application/json;charset=UTF-8",
    "origin": "https://www.wizzair.com",
    "referer": "https://www.wizzair.com/it-it",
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


def discover_api_base(sess):
    log("=== 1. RILEVAMENTO VERSIONE API WIZZ AIR ===")
    for url in ("https://www.wizzair.com/it-it", "https://www.wizzair.com/en-gb"):
        try:
            r = sess.get(url, timeout=20)
            log(f"   GET {url} -> HTTP {r.status_code}")
            if r.status_code == 200:
                m = re.search(r"https://be\.wizzair\.com/[0-9.]+/Api", r.text)
                if m:
                    api_base = m.group(0)
                    log(f"   [OK] API base rilevata: {api_base}")
                    return api_base
        except Exception as e:
            log(f"   [WARN] Errore su {url}: {e}")

    raise RuntimeError(
        "Impossibile rilevare apiUrl da wizzair.com (possibile blocco Akamai sugli IP GitHub)."
    )


def fetch_wizz_qsr_routes(sess, api_base):
    log("\n=== 2. SCARICAMENTO MAPPA ROTTE WIZZ AIR (QSR) ===")
    url = f"{api_base}/asset/map?languageCode=it-it"
    r = sess.get(url, timeout=20)
    log(f"   GET {url} -> HTTP {r.status_code}")
    if r.status_code != 200:
        raise RuntimeError(f"Errore asset/map: HTTP {r.status_code}")

    data = r.json()
    cities = data.get("cities") if isinstance(data, dict) else []
    qsr_routes = set()
    qsr_present = False

    # Wizz ha anche codici "finti" che raggruppano più aeroporti (es. WSW = "Warsaw Any" = tutti gli aeroporti di Varsavia):
    # non sono rotte vere e duplicherebbero quelle reali, quindi si scartano
    fake = {str(c.get("iata") or "").upper() for c in cities or [] if isinstance(c, dict) and c.get("isFakeStation")}
    for city in cities or []:
        if not isinstance(city, dict):
            continue
        orig = str(city.get("iata") or "").upper()
        if orig in fake:
            continue
        if orig == "QSR":
            qsr_present = True
        for conn in city.get("connections") or []:
            if not isinstance(conn, dict):
                continue
            dest = str(conn.get("iata") or "").upper()
            if dest in fake:
                continue
            if len(orig) == 3 and len(dest) == 3 and "QSR" in (orig, dest):
                qsr_routes.add((orig, dest))

    sorted_routes = sorted(qsr_routes)
    log(f"   Stazione QSR in anagrafica: {'SI' if qsr_present else 'NO'}")
    log(f"   Rotte QSR trovate ({len(sorted_routes)}): {[f'{o}-{d}' for o, d in sorted_routes]}")
    return qsr_present, sorted_routes


def date_chunks(d_start, d_end, step_days=40):
    cur = d_start
    while cur <= d_end:
        nxt = min(cur + timedelta(days=step_days), d_end)
        yield cur.strftime("%Y-%m-%d"), nxt.strftime("%Y-%m-%d")
        cur = nxt + timedelta(days=1)


def fetch_summer27_timetables(sess, api_base, qsr_routes):
    """Interroga search/timetable per ogni rotta QSR ed estrae date operative e prezzo minimo."""
    log(f"\n=== 3. CONTROLLO CALENDARIO & PREZZI MINIMI SUMMER 2027 ({SUMMER_START} -> {SUMMER_END}) ===")
    url = f"{api_base}/search/timetable"
    schedule_summary = {}
    min_price_summary = {}

    for o, d in qsr_routes:
        rt = f"{o}-{d}"
        found_dates = set()
        min_price = None  # tupla (amount, currency, dep_date)
        blocked = False

        for c_from, c_to in date_chunks(SUMMER_START, SUMMER_END, step_days=40):
            payload = {
                "flightList": [
                    {
                        "departureStation": o,
                        "arrivalStation": d,
                        "from": c_from,
                        "to": c_to,
                    }
                ],
                "priceType": "regular",
                "adultCount": 1,
                "childCount": 0,
                "infantCount": 0,
            }
            try:
                r = sess.post(url, json=payload, timeout=20)
                if r.status_code == 200:
                    body = r.json()
                    for flt in body.get("outboundFlights") or []:
                        if not isinstance(flt, dict):
                            continue
                        dep = str(flt.get("departureDate") or "")[:10]
                        if dep:
                            found_dates.add(dep)
                        price_obj = flt.get("price") or {}
                        amt = price_obj.get("amount")
                        cur = price_obj.get("currencyCode") or "EUR"
                        if dep:
                            PER_FLIGHT.append({
                                "rt": rt, "date": dep,
                                "time": ", ".join(str(x)[11:16] for x in flt.get("departureDates") or []),
                                "amt": float(amt) if amt else None, "cur": cur,
                            })
                        if amt is not None and amt > 0:
                            if min_price is None or amt < min_price[0]:
                                min_price = (float(amt), cur, dep)
                elif r.status_code in (403, 429):
                    log(f"   [WARN] Blocco HTTP {r.status_code} su {rt} ({c_from}->{c_to})")
                    blocked = True
                    break
                else:
                    log(f"   [WARN] HTTP {r.status_code} su {rt} ({c_from}->{c_to})")
                    blocked = True
            except Exception as e:
                log(f"   [WARN] Errore su {rt} ({c_from}->{c_to}): {e}")
                blocked = True
            time.sleep(0.5)

        sorted_dts = sorted(found_dates)
        if blocked:   # lettura incompleta: il conteggio dei giorni sarebbe falso
            val = "BLOCCATO_WAF (lettura incompleta)"
        elif sorted_dts:
            val = f"APERTO S27 ({len(sorted_dts)} gg: {sorted_dts[0]} -> {sorted_dts[-1]})"
        else:
            val = "CHIUSO (0 voli Summer 2027)"

        if min_price is not None:
            p_str = f"{min_price[0]:.2f} {min_price[1]} ({min_price[2]})"
        else:
            p_str = "N/D"

        schedule_summary[rt] = val
        min_price_summary[rt] = p_str
        log(f"   [W6] {rt}: {val} | Min: {p_str}")

    return schedule_summary, min_price_summary


# ---------------------------------------------------------------- testo della mail (in italiano chiaro)
APT_IT = {"QSR": "Salerno", "BUD": "Budapest", "TIA": "Tirana", "WMI": "Varsavia Modlin", "WAW": "Varsavia Chopin",
          "WRO": "Breslavia", "KTW": "Katowice", "KRK": "Cracovia", "GDN": "Danzica", "OTP": "Bucarest Otopeni",
          "BBU": "Bucarest Baneasa", "CLJ": "Cluj", "IAS": "Iasi", "SOF": "Sofia", "BEG": "Belgrado", "SKP": "Skopje",
          "PRN": "Pristina", "SJJ": "Sarajevo", "TZL": "Tuzla", "VIE": "Vienna", "LTN": "Londra Luton",
          "LGW": "Londra Gatwick", "MXP": "Milano Malpensa", "FCO": "Roma Fiumicino", "RMO": "Chisinau"}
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


def _w6_stato(v):
    """'APERTO S27 (30 gg: 2027-06-06 -> 2027-09-15)' -> (30, inizio, fine); None se non ci sono voli."""
    m = re.search(r"\((\d+) gg: (\S+) -> ([\d-]+)\)", v or "")
    return (int(m.group(1)), m.group(2), m.group(3)) if m else None


def _w6_ora(rts):
    """Com'è la rotta adesso: giorni della settimana, orari e prezzo più basso letti in questo giro."""
    righe = []
    for rt in rts:
        fl = [f for f in PER_FLIGHT if f["rt"] == rt]
        if not fl:
            continue
        gg = sorted({datetime.strptime(f["date"], "%Y-%m-%d").weekday() for f in fl})
        ore = sorted({x for f in fl for x in f["time"].split(", ") if x})
        prezzi = [(f["amt"], f["cur"], f["date"]) for f in fl if f["amt"]]
        o, _, d = rt.partition("-")
        r = f"{_ap(o)} → {_ap(d)}: {', '.join(GG_IT[GIORNI[g]] for g in gg)}"
        if ore:
            r += f"; partenza {', '.join(ore)}"
        if prezzi:
            p = min(prezzi)
            r += f"; da {p[0]:.2f} {p[1]} (il {_dt(p[2])})".replace(".", ",", 1)
        righe.append(r)
    return righe


def _w6_desc(nome, rts, a, b):
    sa, sb = _w6_stato(a), _w6_stato(b)
    corto = nome.replace(" (andata e ritorno)", "")
    if sb and not sa:
        if a == "ASSENTE":
            t, f = "NUOVA ROTTA IN VENDITA", "NUOVA ROTTA, già in vendita"
        elif "BLOCCATO" in a:
            t, f = "di nuovo leggibile", "nel giro prima il sito Wizz non rispondeva; ora la rotta si legge"
        else:
            t, f = "VOLI MESSI IN VENDITA", "la rotta c'era ma senza voli estivi; ora sono IN VENDITA"
        righe = [f"{sb[0]} giorni di volo, dal {_dt(sb[1])} al {_dt(sb[2])}"]
    elif sa and sb:
        diff = sb[0] - sa[0]
        if diff < 0:
            t, f = f"VOLI TOLTI ({sa[0]}→{sb[0]} giorni)", f"VOLI TOLTI: {-diff} giorni di volo in meno ({sa[0]} → {sb[0]})"
        elif diff > 0:
            t, f = f"voli aggiunti ({sa[0]}→{sb[0]} giorni)", f"voli AGGIUNTI: {diff} giorni di volo in più ({sa[0]} → {sb[0]})"
        else:
            t, f = "date cambiate", f"stesso numero di giorni ({sb[0]}), ma cambiano le date"
        righe = []
        if sa[1] != sb[1]:
            righe.append(f"Primo volo: prima {_dt(sa[1])}, ora {_dt(sb[1])}")
        if sa[2] != sb[2]:
            righe.append(f"Ultimo volo: prima {_dt(sa[2])}, ora {_dt(sb[2])}")
        if not righe:
            righe.append(f"Periodo invariato: dal {_dt(sb[1])} al {_dt(sb[2])}")
    elif sa:
        t = "ROTTA TOLTA" if b == "RIMOSSO" else "VOLI SPARITI"
        f = ("ROTTA TOLTA: non è più nella rete Wizz Air" if b == "RIMOSSO"
             else "VOLI SPARITI: la rotta c'è ancora, ma senza voli estivi in vendita")
        righe = [f"Prima c'erano {sa[0]} giorni di volo, dal {_dt(sa[1])} al {_dt(sa[2])}"]
    elif b == "RIMOSSO":
        t, f, righe = "rotta tolta", "rotta tolta dalla rete Wizz Air (non aveva voli estivi in vendita)", []
    else:
        t, f, righe = "rotta inserita, niente voli", "rotta inserita nella rete Wizz Air, ma ancora SENZA voli estivi in vendita", []
    if sb:
        righe += [f"Adesso {r}" for r in _w6_ora(rts)]
    return f"{corto}: {t}", f"{nome}: {f}." + "".join(f"\n      {r}" for r in righe)


def w6_mail(ts_str, changes):
    righe, rotte, solo_rotta = [], {}, {}
    for _, tipo, target, a, b in changes:
        if tipo == "W6_S27":
            rotte[target] = (a, b)
        elif tipo == "W6_ROUTE":
            solo_rotta[target] = (a, b)
        elif b == "PRESENTE":
            righe.append(("Salerno è tornata sul sito Wizz", "Salerno è di nuovo tra gli aeroporti Wizz Air."))
        else:
            righe.append(("SALERNO TOLTA DAL SITO WIZZ", "SALERNO NON È PIÙ tra gli aeroporti Wizz Air."))
    for rt, v in solo_rotta.items():
        rotte.setdefault(rt, v)   # di solito W6_S27 dice già tutto: una frase sola per rotta
    righe += [_w6_desc(*x) for x in _coppie(rotte)]
    altre = len(righe) - 1
    testa = righe[0][0] + (f" (+{altre} {'altra' if altre == 1 else 'altre'})" if altre else "")
    corpo = ["Wizz Air su Salerno · estate 2027", f"Controllo del {_dt(ts_str[:10])} alle {ts_str[11:]}", ""]
    corpo += [f"  • {r[1]}\n" for r in righe]
    corpo += ["Come leggere: «giorni di volo» = quante date hanno un volo in vendita tra il 28/03 e il 30/10/2027.",
              "Il prezzo è il più basso trovato, solo andata, 1 adulto.", "", "Dettaglio tecnico:"]
    corpo += [f"  [{c[1]}] {c[2]}: {c[3]} -> {c[4]}" for c in changes]
    return f"[ALERT WIZZ AIR QSR] {testa} · {ts_str}", "\n".join(corpo)


def send_gmail_alert(ts_str, changes):
    if not changes:
        log("[INFO] Nessuna variazione Wizz Air QSR: nessuna mail inviata.")
        return

    app_password = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    if not app_password:
        log("[WARN] GMAIL_APP_PASSWORD non impostata nei Secrets di GitHub.")
        return

    subject, body = w6_mail(ts_str, changes)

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


def update_sheets_and_diff(
    spreadsheet, ts_str, qsr_present, qsr_routes, schedule_summary, min_price_summary
):
    if spreadsheet is None:
        log("[INFO] GOOGLE_CREDENTIALS_JSON non impostato.")
        return []

    current_kv = {"W6_STN|QSR": "PRESENTE" if qsr_present else "ASSENTE"}
    for o, d in qsr_routes:
        rt = f"{o}-{d}"
        current_kv[f"W6_ROUTE|{rt}"] = "PRESENTE"
        current_kv[f"W6_S27|{rt}"] = schedule_summary.get(rt, "N/D")

    try:
        ws_snap = spreadsheet.worksheet(SNAPSHOT_TAB)
    except gspread.WorksheetNotFound:
        ws_snap = spreadsheet.add_worksheet(title=SNAPSHOT_TAB, rows=500, cols=3)

    prev_rows = ws_snap.get_all_values()
    prev_kv = {r[0]: r[1] for r in prev_rows[1:] if len(r) >= 2 and r[0]}

    # rotta non letta per intero in questo giro: resta il valore di prima, così non partono avvisi falsi
    for k, v in list(current_kv.items()):
        if v.startswith("BLOCCATO") and k in prev_kv:
            current_kv[k] = prev_kv[k]

    changes = []
    if prev_kv:
        for k in sorted(set(prev_kv.keys()) | set(current_kv.keys())):
            old_v = prev_kv.get(k, "ASSENTE")
            new_v = current_kv.get(k, "RIMOSSO")
            if old_v != new_v:
                tipo, target = k.split("|", 1)
                changes.append([ts_str, tipo, target, old_v, new_v])
                log(f"   [DIFF W6] [{tipo}] {target}: {old_v} -> {new_v}")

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
        pad5([f"MONITORAGGIO WIZZ AIR QSR - SUMMER 2027 (Ultimo check: {ts_str})"]),
        pad5(["1. ROTTE QSR, STATO SUMMER 2027 & PREZZO MINIMO"]),
        pad5(["Rotta", "Stato_Summer_2027", "Prezzo_Minimo_S27"]),
    ]
    if qsr_routes:
        for o, d in qsr_routes:
            rt = f"{o}-{d}"
            mat.append(
                pad5([
                    rt,
                    schedule_summary.get(rt, "N/D"),
                    min_price_summary.get(rt, "N/D"),
                ])
            )
    else:
        mat.append(pad5(["Nessuna rotta QSR presente in asset/map", "-", "-"]))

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


def update_price_tab(spreadsheet, ts_str, flights):
    """Registro prezzi volo per volo: Wizz non pubblica i passeggeri, ma vende a scaglioni di tariffa,
    quindi un volo che sale di prezzo molto prima della partenza si sta riempiendo.
    Il prezzo è la tariffa più bassa in vendita quel giorno (Wizz Classic, 1 adulto, solo andata).
    Le righe dei voli non letti in questo giro restano com'erano."""
    if spreadsheet is None or not flights:
        return
    try:
        ws = spreadsheet.worksheet(PRICES_TAB)
    except gspread.WorksheetNotFound:
        ws = spreadsheet.add_worksheet(title=PRICES_TAB, rows=1000, cols=11)
    header = ["Rotta", "Data", "Giorno", "Ora", "Valuta", "Prezzo_oggi", "Prezzo_iniziale",
              "Diff_da_inizio_%", "Ultimo_cambio", "Storico (data: prezzo)", "Primo_rilevamento"]
    old = {}
    for r in ws.get_all_values()[1:]:
        if len(r) >= 11 and r[0]:
            old[(r[0], r[1])] = r
    day = ts_str[:10]
    fmt = lambda v: "" if v is None else f"{v:.2f}"
    new = dict(old)
    for f in flights:
        k = (f["rt"], f["date"])
        cur_p = f["amt"]
        txt = fmt(cur_p) if cur_p else "ESAURITO/N.D."
        prev = old.get(k)
        if prev is None:
            new[k] = [f["rt"], f["date"], GIORNI[datetime.strptime(f["date"], "%Y-%m-%d").weekday()], f["time"],
                      f["cur"], txt, txt, "0", day, f"{day[8:10]}/{day[5:7]}: {txt}", day]
            continue
        row = list(prev)
        row[3] = f["time"] or row[3]
        if row[5] != txt:
            row[5], row[8] = txt, day
            hist = [h for h in row[9].split(" · ") if h] + [f"{day[8:10]}/{day[5:7]}: {txt}"]
            row[9] = " · ".join(hist[-12:])
        try:
            row[7] = f"{(float(row[5]) / float(row[6]) - 1) * 100:.0f}"
        except (ValueError, ZeroDivisionError):
            row[7] = ""
        new[k] = row
    today = datetime.now(ROME_TZ).strftime("%Y-%m-%d")
    rows = sorted((r for r in new.values() if r[1] >= today), key=lambda r: (r[0], r[1]))
    mat = [header] + rows
    if len(mat) > ws.row_count:
        ws.add_rows(len(mat) - ws.row_count + 50)
    ws.update(values=mat, range_name=f"A1:K{len(mat)}", value_input_option="RAW")
    if ws.row_count > len(mat):
        ws.batch_clear([f"A{len(mat) + 1}:K{ws.row_count}"])
    moved = sum(1 for r in rows if r[8] == day and r[10] != day)
    log(f"[OK] Aggiornato '{PRICES_TAB}': {len(rows)} voli, {moved} con prezzo cambiato oggi.")


def main():
    ts_str = datetime.now(ROME_TZ).strftime("%Y-%m-%d %H:%M")
    log(f"[START] Monitoraggio Wizz Air QSR ({ts_str})\n")
    sess = make_session()
    spreadsheet = get_spreadsheet()

    api_base = discover_api_base(sess)
    qsr_present, qsr_routes = fetch_wizz_qsr_routes(sess, api_base)
    schedule_summary, min_price_summary = fetch_summer27_timetables(
        sess, api_base, qsr_routes
    )
    update_sheets_and_diff(
        spreadsheet, ts_str, qsr_present, qsr_routes, schedule_summary, min_price_summary
    )
    try:
        update_price_tab(spreadsheet, ts_str, PER_FLIGHT)
    except Exception as e:
        log(f"[WARN] Registro prezzi non aggiornato: {e}")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc(file=sys.stdout)
        sys.exit(1)
