"""
Monitoraggio Aeroitalia su Salerno (QSR) — Summer 2027.

Cosa fa (ogni 3 ore, da GitHub Actions):
  1. chiede un token anonimo al sito di prenotazione Aeroitalia (lo stesso che usa il sito pubblico);
  2. legge l'elenco delle stazioni e dei mercati: quali scali sono attivi, quali solo inseriti (BOZZA);
  3. per ogni mercato che tocca QSR controlla la stagione estiva giorno per giorno:
     - IN VENDITA  = volo con posti in vendita,
     - ESAURITO    = volo caricato con posti tutti venduti,
     - CHIUSO      = volo caricato ma con capienza 0 (LID=0, non ancora in vendita);
  4. confronta con la lettura precedente e scrive SOLO le variazioni vere nel foglio (e via mail).

Cosa è cambiato rispetto alla versione precedente:
  - una rotta letta male (troppe richieste fallite) NON viene più scritta come "CHIUSO":
    resta il valore precedente, così non partono più variazioni e mail false;
  - se stazioni o mercati non si leggono, il giro si ferma senza toccare il foglio;
  - i valori salvati non contengono più etichette variabili (prima "Mag-Set" / "Mar-Ott" facevano
    scattare decine di variazioni finte tutte insieme);
  - "esaurito" e "chiuso (LID=0)" sono distinti leggendo capienza e venduti della tratta;
  - una sola sessione riusata e poche richieste in parallelo; niente più verify=False;
  - il blocco di Cloudflare non scrive più una riga nel Changelog a ogni giro: aggiorna solo lo stato;
  - il Changelog viene ripulito dalle righe doppie.
  Non c'è nessun tentativo di aggirare Cloudflare: se il sito blocca, il giro si ferma e riprova al successivo.
"""
import json
import os
import smtplib
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from email.mime.text import MIMEText
from zoneinfo import ZoneInfo

import gspread
import requests
from google.oauth2.service_account import Credentials

ROME = ZoneInfo("Europe/Rome")
SHEET_NAME = "Monitoraggio_Aeroitalia_QSR"
TRACCE_TAB = "Tracce_Caricamento_XZ"
CHANGELOG_TAB = "Changelog_Live_XZ"
SNAPSHOT_TAB = "Snapshot_Stato_XZ"
ALERT_EMAIL = "unrealuke2757@gmail.com"

SUMMER_START = date(2027, 3, 28)
SUMMER_END = date(2027, 10, 30)

# stesso indirizzo usato dal sito book.aeroitalia.com e da monitor_qsr_navitaire.py
# (booking.aeroitalia.com ha il certificato scaduto: la vecchia versione andava avanti solo con verify=False)
SUB_KEY = "67d318c9d50e453f93860a7600bcb910"
BASE = "https://aeroitalia-gateway.azure-api.net/dotrezprod/api/nsk"
TOKEN_URLS = (f"{BASE}/v1/token", f"{BASE}/v2/token")
ANON_TOKEN_URL = "https://aeroitalia-gateway.azure-api.net/mobileappprod-api/api/user/v1/website/anonymousToken"
STATIONS_URL = f"{BASE}/v1/resources/stations"
MARKETS_URL = f"{BASE}/v2/resources/markets"   # sul gateway la v1 non esiste (404)
AVAIL_URL = f"{BASE}/v4/availability/search/simple"

WORKERS = 4                 # richieste in parallelo: poche, per non stressare il sito
MAX_FAIL_RATIO = 0.10       # oltre il 10% di giorni non letti la rotta si considera "non letta"
CHANGELOG_HEADER = ["Timestamp", "Ambito", "Tipo", "Target", "Prima", "Dopo"]

WATCH_STATIONS = sorted({
    "QSR", "SJJ", "NCE", "MRS", "LYS", "PAR", "ORY", "CDG", "BVA", "NTE",
    "BOD", "TLS", "LIL", "SXB", "MXP", "BGY", "LIN", "FCO", "CIA", "NAP",
    "CTA", "PMO", "TPS", "CIY", "OLB", "CAG", "AHO", "BRI", "BDS", "BLQ",
    "FLR", "PSA", "VCE", "TSF", "VRN", "TRN", "GOA", "AOI", "PSR", "SUF",
    "REG", "PEG", "CUF", "BCN", "MAD", "PMI", "IBZ", "VLC", "AGP", "SVQ",
    "LGW", "STN", "LTN", "LHR", "BRU", "CRL", "AMS", "BER", "MUC", "FRA",
    "VIE", "ZRH", "GVA", "BSL", "PRG", "BUD", "OTP", "BCM", "TIA", "ATH",
    "JMK", "JTR", "TRS", "FRL", "LMP", "PNL", "CRV", "EBA",
})

HEADERS = {
    "accept": "application/json, text/plain, */*",
    "accept-language": "it-IT,it;q=0.9",
    "content-type": "application/json",
    "ocp-apim-subscription-key": SUB_KEY,
    "origin": "https://book.aeroitalia.com",
    "referer": "https://book.aeroitalia.com/",
    "user-agent": "InfoVoli-FlySalerno/1.0 (monitoraggio operativo QSR)",
}


class Blocked(Exception):
    """Il sito ha risposto con la pagina di protezione di Cloudflare."""


def log(msg):
    print(msg, flush=True)


def now_str():
    return datetime.now(ROME).strftime("%Y-%m-%d %H:%M")


# ---------------------------------------------------------------- Aeroitalia

def is_blocked(r):
    return r.status_code in (403, 429, 503) and ("Just a moment" in (r.text or "") or "cf-" in str(r.headers).lower())


def new_session(token=None):
    s = requests.Session()
    s.headers.update(HEADERS)
    if token:
        s.headers["authorization"] = token
    return s


def get_token():
    """Stessa sequenza di monitor_qsr_navitaire.py: token DotRez, altrimenti token anonimo del sito."""
    s = new_session()
    for url in TOKEN_URLS:
        r = s.post(url, json={}, timeout=20)
        log(f"token {url.rsplit('/', 2)[-2]} -> HTTP {r.status_code}")
        if is_blocked(r):
            raise Blocked("token")
        if r.status_code in (200, 201):
            body = r.json()
            tok = (body.get("data") or {}).get("token") or body.get("token")
            if tok:
                return tok
    r = s.post(ANON_TOKEN_URL, json={}, timeout=20)
    log(f"token anonimo -> HTTP {r.status_code}")
    if is_blocked(r):
        raise Blocked("token")
    if r.ok:
        body = r.json()
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        for k in ("dotrezToken", "nskToken", "accessToken", "token"):
            tok = body.get(k) or data.get(k)
            if tok:
                return tok
    raise RuntimeError("nessun token valido")


def get_values(sess, url):
    r = sess.get(url, timeout=25)
    log(f"GET {url.rsplit('/', 1)[-1]} -> HTTP {r.status_code}")
    if is_blocked(r):
        raise Blocked(url)
    r.raise_for_status()
    data = r.json().get("data")
    if isinstance(data, dict):
        data = data.get("values")
    if not isinstance(data, list) or not data:
        raise RuntimeError(f"risposta vuota da {url}")
    return data


# se l'elenco dei mercati non è disponibile si prova QSR con tutti gli scali della lista:
# un mercato che non esiste risponde subito "InvalidMarket", quindi costa una sola richiesta
QSR_ROUTES_FALLBACK = [(a, b) for x in WATCH_STATIONS if x != "QSR" for a, b in (("QSR", x), (x, "QSR"))]


NETWORK_TAB = "Rete_Aeroitalia"
NET = {}        # stato di tutta la rete: XZ_NET|O-D (mercati) e XZ_STA|COD (scali attivi), riempito da read_radar
NET_ROWS = []   # righe per la scheda Rete_Aeroitalia


def read_radar(sess):
    try:
        stations = get_values(sess, STATIONS_URL)
        markets = get_values(sess, MARKETS_URL)
    except Blocked:
        raise
    except Exception as e:
        log(f"elenco stazioni/mercati non leggibile ({e}): radar saltato, si controllano le rotte QSR note")
        return None, QSR_ROUTES_FALLBACK
    known = {str(s.get("stationCode") or s.get("code") or "").upper() for s in stations if isinstance(s, dict)}
    # ---- tutta la rete Aeroitalia: ogni mercato (attivo o spento) e ogni scalo attivo
    names = {str(s.get("stationCode") or "").upper(): str(s.get("shortName") or s.get("fullName") or "").strip()
             for s in stations if isinstance(s, dict)}
    NET.clear()
    NET_ROWS.clear()
    for s in stations:
        if isinstance(s, dict) and s.get("stationCode") and not s.get("inActive"):
            c = str(s["stationCode"]).upper()
            NET[f"XZ_STA|{c}"] = f"ATTIVA ({names.get(c, '')})"
    for m in markets:
        if not isinstance(m, dict):
            continue
        o, d = str(m.get("locationCode") or "").upper(), str(m.get("travelLocationCode") or "").upper()
        if len(o) == 3 and len(d) == 3:
            st = "INATTIVO" if m.get("inActive") else "ATTIVO"
            NET[f"XZ_NET|{o}-{d}"] = st
            NET_ROWS.append([o, d, names.get(o, ""), names.get(d, ""), st])
    NET_ROWS.sort(key=lambda r: (r[4] != "ATTIVO", r[0], r[1]))
    n_act = sum(1 for r in NET_ROWS if r[4] == "ATTIVO")
    log(f"rete Aeroitalia: {sum(1 for k in NET if k.startswith('XZ_STA|'))} scali attivi, "
        f"{n_act} mercati attivi su {len(NET_ROWS)}")
    active, qsr, qsr_state = set(), set(), {}
    for m in markets:
        if not isinstance(m, dict):
            continue
        o = str(m.get("origin") or m.get("locationCode") or "").upper()
        d = str(m.get("destination") or m.get("travelLocationCode") or "").upper()
        if len(o) == 3 and len(d) == 3:
            off = bool(m.get("inActive"))
            if not off:
                active.update((o, d))
            if "QSR" in (o, d):
                qsr.add((o, d))
                # mercato attivo = prenotabile; inattivo = creato ma spento (bozza o rotta chiusa)
                qsr_state[f"MKT {o}-{d}"] = "BOZZA (inattivo)" if off else "ATTIVO"
    radar = {c: ("ATTIVA" if c in active else "BOZZA" if c in known else "ASSENTE") for c in WATCH_STATIONS}
    radar.update(qsr_state)
    log(f"stazioni attive: {sum(v == 'ATTIVA' for v in radar.values())} · in bozza: {[c for c, v in radar.items() if v == 'BOZZA']}")
    log(f"mercati QSR: {', '.join(f'{k[4:]} {v}' for k, v in sorted(qsr_state.items()))}")
    return radar, (sorted(qsr) or QSR_ROUTES_FALLBACK)


def leg_states(node, ctx=None, out=None):
    """Cerca nei dati di disponibilità i nodi della tratta (quelli con 'sold' e 'lid'/'capacity'),
    come fa monitor_qsr_navitaire.py, portandosi dietro volo, orari e se il viaggio ha tariffe."""
    ctx = dict(ctx or {})
    out = [] if out is None else out
    if isinstance(node, dict):
        if "fares" in node and node.get("journeyKey"):
            ctx["fares"] = bool(node.get("fares"))
        des = node.get("designator")
        if isinstance(des, dict):
            ctx["std"] = str(des.get("departure") or ctx.get("std", ""))
            ctx["sta"] = str(des.get("arrival") or ctx.get("sta", ""))
        ident = node.get("identifier")
        if isinstance(ident, dict) and ident.get("identifier"):
            ctx["flight"] = f"{ident.get('carrierCode') or 'XZ'}{ident['identifier']}"
        if "sold" in node and any(k in node for k in ("lid", "capacity")):
            out.append(dict(ctx, lid=node.get("lid", node.get("capacity")), sold=node.get("sold")))
            return out
        for v in node.values():
            leg_states(v, ctx, out)
    elif isinstance(node, list):
        for v in node:
            leg_states(v, ctx, out)
    return out


LAST_ERROR = {}


def probe_day(sess, o, d, day):
    """Ritorna (ok, voli). ok=False se la richiesta non è andata a buon fine."""
    payload = {   # stessa richiesta di monitor_qsr_navitaire.py
        "origin": o, "destination": d, "beginDate": day,
        "passengers": {"types": [{"type": "ADT", "count": 1}]},
        "codes": {"currencyCode": "EUR"},
        "taxesAndFees": 2,
    }
    for attempt in range(2):
        try:
            r = sess.post(AVAIL_URL, json=payload, timeout=20)
            if is_blocked(r):
                raise Blocked(AVAIL_URL)
            if r.status_code == 400 and "InvalidMarket" in (r.text or ""):
                return None, []   # il mercato non esiste in Aeroitalia
            if r.status_code != 200:
                LAST_ERROR["msg"] = f"HTTP {r.status_code}: {(r.text or '')[:200]}"
                time.sleep(1 + attempt)
                continue
            flights, seen = [], set()
            for leg in leg_states(r.json()):
                lid, sold = leg.get("lid"), leg.get("sold")
                if lid == 0:
                    state = "CHIUSO"
                elif leg.get("fares"):
                    state = "IN VENDITA"
                elif isinstance(lid, int) and isinstance(sold, int) and sold >= lid > 0:
                    state = "ESAURITO"
                else:
                    state = "CHIUSO"
                f = {"date": day, "route": f"{o}-{d}", "flight": leg.get("flight", "XZ"),
                     "std": leg.get("std", "")[11:16], "sta": leg.get("sta", "")[11:16], "state": state}
                k = (f["flight"], f["std"])
                if k not in seen:
                    seen.add(k)
                    flights.append(f)
            return True, flights
        except Blocked:
            raise
        except Exception as e:
            LAST_ERROR["msg"] = f"{type(e).__name__}: {e}"[:200]
            time.sleep(1 + attempt)
    return False, []


def scan_summer(token, markets):
    days = []
    cur = SUMMER_START
    while cur <= SUMMER_END:
        days.append(cur.isoformat())
        cur += timedelta(days=1)
    summary, rows, unread = {}, [], []
    sess = new_session(token)
    for o, d in markets:
        rt = f"{o}-{d}"
        # prova veloce sui primi giorni: se non risponde nessuno è inutile insistere su tutta la stagione
        test = [probe_day(sess, o, d, days[0])]
        if test[0][0] is None:
            summary[rt] = "MERCATO NON ESISTENTE"
            continue
        test += [probe_day(sess, o, d, day) for day in days[1:3]]
        if not any(ok for ok, _ in test):
            log(f"[{rt}] richieste rifiutate ({LAST_ERROR.get('msg', '?')}): rotta saltata")
            unread.append(rt)
            if len(unread) >= 2 and not summary:
                log("Le prime rotte non si leggono: giro interrotto, il foglio resta com'era.")
                break
            continue
        with ThreadPoolExecutor(max_workers=WORKERS) as ex:
            results = list(ex.map(lambda day: probe_day(sess, o, d, day), days))
        failed = sum(1 for ok, _ in results if not ok)
        if failed > len(days) * MAX_FAIL_RATIO:
            log(f"[{rt}] {failed}/{len(days)} giorni non letti ({LAST_ERROR.get('msg', '?')}): rotta saltata, resta il valore precedente")
            unread.append(rt)
            continue
        by_state = {}
        for ok, fl in results:
            for f in fl:
                by_state.setdefault(f["state"], set()).add(f["date"])
                rows.append([f["route"], f["date"], f["flight"], f"{f['std']}->{f['sta']}", f["state"]])
        if not by_state:
            summary[rt] = "NESSUN VOLO"
        else:
            parts = []
            for st in ("IN VENDITA", "ESAURITO", "CHIUSO"):
                ds = sorted(by_state.get(st, ()))
                if ds:
                    parts.append(f"{st}: {len(ds)} gg ({ds[0]} → {ds[-1]})")
            summary[rt] = " | ".join(parts)
        log(f"[{rt}] {summary[rt]}" + (f" ({failed} giorni non letti)" if failed else ""))
    rows.sort(key=lambda r: (r[0], r[1], r[2]))
    return summary, rows, unread


# ---------------------------------------------------------------- Google Sheets

def spreadsheet():
    raw = os.environ.get("GOOGLE_CREDENTIALS_JSON", "").strip()
    if not raw:
        return None
    creds = Credentials.from_service_account_info(json.loads(raw), scopes=[
        "https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"])
    return gspread.authorize(creds).open(SHEET_NAME)


def ws_get(sh, title, rows=1000, cols=6):
    try:
        return sh.worksheet(title)
    except gspread.WorksheetNotFound:
        return sh.add_worksheet(title=title, rows=rows, cols=cols)


def ws_write(ws, mat):
    """Scrive prima i dati nuovi e poi toglie le righe in più (niente foglio vuoto a metà scrittura)."""
    ncols = max(len(r) for r in mat)
    mat = [list(r) + [""] * (ncols - len(r)) for r in mat]
    for attempt in range(3):
        try:
            if ws.row_count < len(mat):
                ws.add_rows(len(mat) - ws.row_count + 20)
            ws.update(values=mat, range_name="A1", value_input_option="USER_ENTERED")
            if ws.row_count > len(mat):
                ws.batch_clear([f"A{len(mat) + 1}:{gspread.utils.rowcol_to_a1(ws.row_count, max(ncols, ws.col_count))}"])
            return True
        except Exception as e:
            log(f"[Sheets] tentativo {attempt + 1}/3: {e}")
            time.sleep(4 * (attempt + 1))
    return False


def clean_changelog(ws):
    """Toglie le righe doppie (stessi valori in tutte le colonne) e mette l'intestazione a 6 colonne."""
    vals = ws.get_all_values()
    body = vals[1:] if vals and vals[0] and vals[0][0] == "Timestamp" else vals
    seen, out = set(), []
    for r in body:
        r = (r + [""] * 6)[:6]
        if not any(r):
            continue
        k = tuple(r)
        if k in seen:
            continue
        seen.add(k)
        out.append(r)
    if len(out) != len(body) or not vals or vals[0][:6] != CHANGELOG_HEADER:
        ws_write(ws, [CHANGELOG_HEADER] + out)
        log(f"[Changelog] ripulito: {len(body) - len(out)} righe doppie tolte")


import re


# ---------------------------------------------------------------- testo della mail (in italiano chiaro)
STATO_IT = {
    "ATTIVO": "ATTIVO (aperto)", "ATTIVA": "ATTIVO", "BOZZA": "in BOZZA (non aperto)",
    "INATTIVO": "in BOZZA (non aperto)", "INATTIVA": "non più attivo",
    "RIMOSSO": "SPARITO dall'elenco", "ASSENTE": "non presente",
}


def _nome(code):
    for r in NET_ROWS:
        if r[0] == code:
            return r[2]
        if r[1] == code:
            return r[3]
    return code


def _tratta(rt):
    a, _, b = rt.partition("-")
    return f"{_nome(a)} → {_nome(b)} ({a}-{b})"


def _breve(rt):
    a, _, b = rt.partition("-")
    return f"{_nome(a)} → {_nome(b)}"


def _data(iso):
    try:
        y, m, d = iso.split("-")
        return f"{d}/{m}/{y}"
    except Exception:
        return iso


def _stati(v):
    out = {}
    for part in (v or "").split("|"):
        m = re.match(r"\s*(IN VENDITA|ESAURITO|CHIUSO): (\d+) gg \((\S+) → (\S+)\)", part)
        if m:
            out[m.group(1)] = (int(m.group(2)), m.group(3), m.group(4))
    return out


def _tot(st):
    return sum(v[0] for v in st.values())


def _estremi(st):
    if not st:
        return "", ""
    return _data(min(v[1] for v in st.values())), _data(max(v[2] for v in st.values()))


def _desc_voli(rt, a, b):
    """(titolo breve, frase) per un cambio nei voli estivi di una tratta di Salerno."""
    sa, sb = _stati(a), _stati(b)
    ta, tb = _tot(sa), _tot(sb)
    nome = _tratta(rt)
    if not sa and not sb:
        return (f"{_breve(rt)}: {b.lower()}", f"{nome}: prima «{a or 'niente'}», ora «{b}».")
    if not sa:
        da, a2 = _estremi(sb)
        return (f"{_breve(rt)}: NUOVI VOLI ({tb} gg)",
                f"NUOVI VOLI caricati su {nome}: {tb} giorni di voli, dal {da} al {a2}.")
    if not sb:
        da, a2 = _estremi(sa)
        return (f"{_breve(rt)}: VOLI SPARITI",
                f"VOLI TOLTI su {nome}: c'erano {ta} giorni di voli (dal {da} al {a2}), ora «{b.lower()}».")
    ua, ub = _estremi(sa)[1], _estremi(sb)[1]
    if tb < ta:
        return (f"{_breve(rt)}: VOLI TOLTI ({ta}→{tb} gg)",
                f"VOLI TOLTI su {nome}: giorni con voli da {ta} a {tb} ({tb - ta}). Ultimo giorno: {ua} → {ub}.")
    if tb > ta:
        return (f"{_breve(rt)}: voli aggiunti ({ta}→{tb} gg)",
                f"Voli AGGIUNTI su {nome}: giorni con voli da {ta} a {tb} (+{tb - ta}). Ultimo giorno: {ua} → {ub}.")
    diff = []
    for st in ("IN VENDITA", "ESAURITO", "CHIUSO"):
        x, y = sa.get(st, (0,))[0], sb.get(st, (0,))[0]
        if x != y:
            diff.append(f"{st.lower()}: {x} → {y} giorni")
    return (f"{_breve(rt)}: stato voli cambiato",
            f"{nome}: stesso numero di giorni ({tb}), cambia lo stato: " + "; ".join(diff) + ".")


def _desc_scalo(c):
    """Scalo acceso/spento in anagrafica (XZ_STA): NON vuol dire che ci siano voli, quindi si dice
    subito quali rotte sono collegate e se sono aperte."""
    _, _, _, cod, a, b = c
    m = re.search(r"\((.+)\)", b) or re.search(r"\((.+)\)", a)
    nome = f"{m.group(1) if m else _nome(cod)} ({cod})"
    if a.startswith("ATTIVA") and b.startswith("ATTIVA"):
        return (f"{cod}: cambiato solo il nome dello scalo", f"{nome}: Aeroitalia ha cambiato solo il nome dello scalo, prima «{a[8:-1]}».")
    if not b.startswith("ATTIVA"):
        return (f"scalo {cod} SPENTO", f"{nome}: aeroporto SPENTO nel sistema Aeroitalia. Prima era acceso.")
    aperte, spente = {}, {}
    for o, d, no, nd, st in NET_ROWS:
        if cod in (o, d):
            x, n = (d, nd) if o == cod else (o, no)
            (aperte if st == "ATTIVO" else spente)[x] = f"{n or x} ({x})"
    for x in aperte:
        spente.pop(x, None)
    f = f"{nome}: aeroporto ACCESO nel sistema Aeroitalia. Prima non lo era."
    if aperte:
        f += f"\n      Rotte aperte: {', '.join(sorted(aperte.values()))}"
    if spente:
        f += f"\n      Rotte preparate ma ancora chiuse: {', '.join(sorted(spente.values()))}"
    if not aperte:
        f += ("\n      Nessuna rotta aperta: per ora non c'è niente da prenotare." if spente else
              "\n      Nessuna rotta collegata: per ora c'è solo la scheda dell'aeroporto, niente da prenotare.")
    return (f"scalo {cod} acceso, " + ("rotte aperte" if aperte else "nessuna rotta aperta"), f)


def _desc(c):
    """(sezione, titolo breve, frase) per una variazione."""
    _, amb, tipo, target, a, b = c
    if tipo == "XZ_QSR":
        t, f = _desc_voli(target, a, b)
        return ("SALERNO (QSR)", t, f)
    if tipo == "XZ_NET":
        sez = "SALERNO (QSR)" if "QSR" in target else "RETE AEROITALIA (altre rotte)"
        nome = _tratta(target)
        if b == "ATTIVO":
            return (sez, f"{_breve(target)}: NUOVA ROTTA APERTA", f"NUOVA ROTTA APERTA: {nome} era {STATO_IT.get(a, a)}, ora è ATTIVO.")
        if a == "ATTIVO":
            return (sez, f"{_breve(target)}: rotta CHIUSA", f"ROTTA CHIUSA: {nome} era ATTIVO, ora {STATO_IT.get(b, b)}.")
        if a == "ASSENTE":
            return (sez, f"{_breve(target)}: nuovo mercato", f"NUOVO MERCATO in elenco: {nome}, stato {STATO_IT.get(b, b)}.")
        return (sez, f"{_breve(target)}: {b.lower()}", f"{nome}: {STATO_IT.get(a, a)} → {STATO_IT.get(b, b)}.")
    if tipo in ("XZ_STA", "XZ_RADAR"):
        if target.startswith("MKT "):
            rt = target[4:]
            sez = "SALERNO (QSR)" if "QSR" in rt else "RETE AEROITALIA (altre rotte)"
            return (sez, f"{_breve(rt)}: mercato {STATO_IT.get(b, b).split(' ')[0].lower()}",
                    f"Mercato {_tratta(rt)}: {STATO_IT.get(a, a)} → {STATO_IT.get(b, b)}.")
        sez = "SALERNO (QSR)" if target == "QSR" else "SCALI (aeroporti)"
        if tipo == "XZ_STA":
            return (sez, *_desc_scalo(c))
        if b == "ATTIVA":
            return (sez, f"scalo {target}: prima rotta aperta", f"Scalo {_nome(target)} ({target}): ora ha almeno una rotta aperta, prima nessuna.")
        if a == "ATTIVA":
            return (sez, f"scalo {target}: nessuna rotta aperta", f"Scalo {_nome(target)} ({target}): non ha più rotte aperte.")
        return (sez, f"scalo {target}: {STATO_IT.get(b, b)}",
                f"Scalo {_nome(target)} ({target}): {STATO_IT.get(a, a)} → {STATO_IT.get(b, b)}.")
    return ("ALTRO", f"{target}", f"{tipo} {target}: {a} → {b}")


def build_mail(ts, changes, tag):
    righe = [_desc(c) for c in changes]
    ordine = ["SALERNO (QSR)", "RETE AEROITALIA (altre rotte)", "SCALI (aeroporti)", "ALTRO"]
    testa = righe[0][1] if len(righe) == 1 else None
    if testa is None:
        qsr = [r for r in righe if r[0].startswith("SALERNO")]
        testa = (qsr or righe)[0][1]
        resto = len(righe) - 1
        if resto:
            testa += f" (+{resto} {'altra' if resto == 1 else 'altre'})"
    subject = f"{tag} {testa} · {ts}"
    parti = [f"Aeroitalia · {len(changes)} variazioni rilevate il {ts}", ""]
    for sez in ordine:
        ss = [r for r in righe if r[0] == sez]
        if ss:
            parti.append(sez)
            parti += [f"  • {r[2]}" for r in ss]
            parti.append("")
    parti += ["Come leggere: SCALO acceso = Aeroitalia ha attivato la scheda di quell'aeroporto, non vuol dire che ci siano voli;",
              "ROTTA «ATTIVO» = aperta in prenotazione; «in BOZZA» = inserita nel sistema ma non aperta;",
              "i «giorni di voli» sono i giorni della stagione estiva 2027 (28/03–30/10) in cui il sistema mostra un volo.", "",
              "Dettaglio tecnico:"]
    parti += [f"  [{c[2]}] {c[3]}: {c[4]} -> {c[5]}" for c in changes]
    return subject, "\n".join(parti)


def send_mail(ts, changes):
    pw = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    if not changes or not pw:
        return
    activation = any(c[4] == "BOZZA" and c[5] == "ATTIVA" for c in changes)
    new_route = any(c[2] == "XZ_NET" and c[5] == "ATTIVO" for c in changes)
    # idee annunciate da Intrieri per Salerno: Marsiglia/Nizza, Olbia, Bucarest
    hot = [c[3] for c in changes if (c[2] == "XZ_NET" and "QSR" in c[3]
           and any(x in c[3] for x in ("MRS", "NCE", "OLB", "OTP"))) or (c[2] == "XZ_STA" and c[3] in ("MRS", "NCE"))]
    qsr_new = any(c[2] == "XZ_NET" and "QSR" in c[3] for c in changes)
    # voli tolti o rotta chiusa su Salerno: mercato QSR da attivo a inattivo/rimosso, oppure meno giorni con voli
    import re
    def _gg(v):
        return sum(int(n) for n in re.findall(r"(\d+) gg", v or ""))
    cut = sorted({c[3] for c in changes
                  if (c[2] == "XZ_NET" and "QSR" in c[3] and c[4] == "ATTIVO" and c[5] in ("INATTIVO", "RIMOSSO"))
                  or (c[2] == "XZ_QSR" and _gg(c[4]) > _gg(c[5]))})
    tag = (f"[!!! SALERNO: VOLI TOLTI {', '.join(cut)} !!!]" if cut
           else f"[!!! SALERNO: {', '.join(sorted(set(hot)))} !!!]" if hot
           else "[!!! NUOVO MERCATO SU SALERNO !!!]" if qsr_new
           else "[!!! NUOVA ROTTA AEROITALIA !!!]" if new_route
           else "[!!! ATTIVAZIONE AEROITALIA !!!]" if activation else "[ALERT AEROITALIA]")
    subject, text = build_mail(ts, changes, tag)
    msg = MIMEText(text, "plain", "utf-8")
    msg["From"] = msg["To"] = ALERT_EMAIL
    msg["Subject"] = subject
    try:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=20) as s:
            s.starttls()
            s.login(ALERT_EMAIL, pw)
            s.send_message(msg)
        log(f"mail inviata ({len(changes)} variazioni)")
    except Exception as e:
        log(f"mail non inviata: {e}")


def save(sh, ts, status, radar=None, summary=None, rows=None, unread=()):
    snap = ws_get(sh, SNAPSHOT_TAB, 500, 3)
    prev = {r[0]: r[1] for r in snap.get_all_values()[1:] if len(r) >= 2 and r[0]}
    FORMATO = "v3"
    # si tengono solo le chiavi di questo script (le vecchie FLT|, MKT|, QSR_DAILY| ecc. erano della versione
    # precedente e non vengono più aggiornate); se il formato è cambiato si riparte da zero anche con le XZ_
    cur = {k: v for k, v in prev.items()
           if k.startswith("_STATO") or (k.startswith("XZ_") and prev.get("_STATO|formato") == FORMATO)}
    cur["_STATO|ultimo_giro"] = f"{status} · {ts}"
    changes = []
    if summary:   # giro senza rotte lette: non si tocca niente
        if radar:
            cur.update({f"XZ_RADAR|{c}": v for c, v in radar.items()})
        cur.update({f"XZ_QSR|{rt}": v for rt, v in summary.items()})
        if NET:
            # mercati spariti dall'elenco e scali non più attivi
            for k in list(cur):
                if k.startswith("XZ_NET|") and k not in NET:
                    cur[k] = "RIMOSSO"
                elif k.startswith("XZ_STA|") and k not in NET:
                    cur[k] = "INATTIVA"
            cur.update(NET)
        net_base = {pre: any(k.startswith(pre) for k in prev) for pre in ("XZ_NET|", "XZ_STA|")}
        # le rotte non lette restano col valore precedente (nessuna variazione)
        cur["_STATO|formato"] = FORMATO
        if prev.get("_STATO|formato") == FORMATO:   # al primo giro col formato nuovo non si segnala nulla
            for k in sorted(set(cur) | set(prev)):
                if k.startswith("_STATO") or not k.startswith("XZ_"):
                    continue
                if k not in prev and not net_base.get(k[:7]):
                    continue   # prima lettura (scalo appena aggiunto alla lista o rete letta la prima volta): nessuna variazione
                a, b = prev.get(k, "ASSENTE"), cur.get(k, "ASSENTE")
                if a != b:
                    tipo, target = k.split("|", 1)
                    amb = "QSR" if tipo == "XZ_QSR" or "QSR" in target else "RETE" if tipo in ("XZ_NET", "XZ_STA") else "RADAR"
                    changes.append([ts, amb, tipo, target, a, b])
    ws_write(snap, [["Chiave", "Valore", "Aggiornato"]] + [[k, v, ts] for k, v in sorted(cur.items())])
    chg = ws_get(sh, CHANGELOG_TAB)
    clean_changelog(chg)
    if changes:
        chg.append_rows(changes, value_input_option="USER_ENTERED")
        log(f"{len(changes)} variazioni scritte nel Changelog")
        send_mail(ts, changes)
    if NET_ROWS:
        ws_write(ws_get(sh, NETWORK_TAB, 1600, 5),
                 [[f"RETE AEROITALIA · {sum(1 for r in NET_ROWS if r[4] == 'ATTIVO')} mercati attivi · ultimo giro {ts}", "", "", "", ""],
                  ["Da", "A", "Scalo partenza", "Scalo arrivo", "Stato"]] + NET_ROWS)
    if rows is not None:
        ws_write(ws_get(sh, TRACCE_TAB, 2000, 5),
                 [[f"TRACCE CARICAMENTO AEROITALIA QSR · SUMMER 2027 · ultimo giro {ts}", "", "", "", ""],
                  ["Rotta", "Data", "Volo", "Orario", "Stato"]] + (rows or [["Nessun volo Summer 2027 su QSR", "", "", "", ""]]))


def main():
    ts = now_str()
    log(f"[START] Aeroitalia QSR Summer 2027 · {ts}")
    sh = spreadsheet()
    try:
        token = get_token()
        sess = new_session(token)
        radar, markets = read_radar(sess)
        summary, rows, unread = scan_summer(token, markets)
    except Blocked:
        log("Il sito Aeroitalia ha bloccato la richiesta (Cloudflare): nessuna modifica, si riprova al prossimo giro.")
        if sh:
            save(sh, ts, "BLOCCATO DA CLOUDFLARE")
        return
    if sh is None:
        log("GOOGLE_CREDENTIALS_JSON non impostato: niente da scrivere.")
        return
    save(sh, ts, "OK" if not unread else f"OK, {len(unread)} rotte non lette", radar, summary, rows, unread)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc(file=sys.stdout)
        sys.exit(1)
