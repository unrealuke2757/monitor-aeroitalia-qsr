"""
Voli Aeroitalia CARICATI nel sistema, anche se non ancora in vendita (tutta la rete, Salerno in testa).

Perché esiste: la ricerca biglietti mostra solo i voli in vendita. Aeroitalia però carica i voli prima, e in quel
momento si vedono già nell'elenco pubblico dei voli del suo sistema di prenotazione. Questo script legge quell'elenco.

Cosa fa a ogni giro:
  1. legge tutti i voli diretti XZ caricati, scalo per scalo, da oggi a fine marzo 2028;
  2. per ogni rotta e stagione guarda se è IN VENDITA, CARICATA MA NON IN VENDITA, o con la ROTTA ANCORA IN BOZZA;
  3. confronta col giro prima (scheda Voli_Caricati_XZ) e manda una mail sola, in italiano, con le novità.

Per non dare falsi allarmi:
  - uno scalo che non si legge resta com'era; i voli già partiti non contano come tolti;
  - prima di dire «voli tolti» o «non più in vendita» si rilegge una seconda volta;
  - se la rete letta è meno di metà di quella di prima, il giro si ferma con errore e il foglio non si tocca.
Le bozze di rotte e scali (mercati spenti/accesi) le segnala deep_forensic_xz.py.
"""
import os
import smtplib
import sys
import time
import traceback
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from email.mime.text import MIMEText

import gspread

import deep_forensic_xz as df
from deep_forensic_xz import ROME, Blocked, log

TRIP_URL = f"{df.BASE}/v2/trip/info/simple"
TAB = "Voli_Caricati_XZ"
END = date(2028, 3, 25)
PAGE = 100          # il sito dà al massimo 100 voli per richiesta, in ordine di data
HEAD = ["Rotta", "Da", "A", "Stagione", "Volo", "Parte", "Arriva", "Giorni", "Dal", "Al", "Voli", "Stato", "Date"]
SEASONS = [("inverno 2026/27", date(2027, 3, 27)), ("estate 2027", date(2027, 10, 30)), ("inverno 2027/28", END)]
VEND, CHIUSO, BOZZA, IGNOTO = "IN VENDITA", "CARICATO, NON IN VENDITA", "CARICATO, ROTTA IN BOZZA", "DA LEGGERE"
GG = ["lun", "mar", "mer", "gio", "ven", "sab", "dom"]
MAX_ALTRE = 40      # righe di altre rotte in una mail; il resto è nel foglio


def season(d):
    for name, end in SEASONS:
        if d <= end.isoformat():
            return name
    return SEASONS[-1][0]


def it(d):
    return f"{d[8:10]}/{d[5:7]}/{d[:4]}"


def giorni(dates):
    ws = sorted({date.fromisoformat(d).weekday() for d in dates})
    return "tutti i giorni" if len(ws) == 7 else ", ".join(GG[w] for w in ws)


# ---------------------------------------------------------------- lettura

def get_page(sess, params):
    """Voli di una pagina, oppure None se la lettura non riesce."""
    for attempt in range(3):
        try:
            r = sess.get(TRIP_URL, params=params, timeout=30)
            if df.is_blocked(r):
                raise Blocked(TRIP_URL)
            if r.status_code == 200:
                data = r.json().get("data")
                if isinstance(data, list):
                    return [j for x in data for j in (x.get("journeys") or [])]
        except Blocked:
            raise
        except Exception as e:
            log(f"  {params.get('Origin') or params.get('Destination')}: {type(e).__name__}")
        time.sleep(1.5 * (attempt + 1))
    return None


def read_loaded(token, key, code, start):
    """Tutti i voli diretti XZ da (key=Origin) o per (key=Destination) uno scalo. None se non si legge."""
    sess = df.new_session(token)
    out, begin = set(), start.isoformat()
    for _ in range(200):
        js = get_page(sess, {key: code, "CarrierCode": "XZ", "FlightType": "NonStop",
                             "BeginDate": begin, "EndDate": END.isoformat()})
        if js is None:
            return None
        last = begin
        for j in js:
            segs = j.get("segments") or []
            last = max(last, str((j.get("designator") or {}).get("departure") or "")[:10])
            if len(segs) != 1:
                continue
            s = segs[0]
            i, d = s.get("identifier") or {}, s.get("designator") or {}
            if i.get("carrierCode") != "XZ":
                continue
            dep, arr = str(d.get("departure") or ""), str(d.get("arrival") or "")
            if len(dep) >= 16 and dep[:10] >= start.isoformat():
                out.add((d["origin"], d["destination"], f"XZ{i['identifier']}", dep[:10], dep[11:16], arr[11:16]))
        if len(js) < PAGE:
            return out
        if last <= begin:
            log(f"  {code}: più di {PAGE} voli il {begin}, lettura non completa")
            return None
        begin = last     # si riparte dallo stesso giorno: i doppioni li toglie il set
    return None


def read_network(token, codes, start):
    flights, failed = set(), set()
    with ThreadPoolExecutor(max_workers=df.WORKERS) as ex:
        for c, fl in zip(codes, ex.map(lambda c: read_loaded(token, "Origin", c, start), codes)):
            if fl is None:
                failed.add(c)
            else:
                flights |= fl
    # Salerno si legge anche in arrivo: così si vede pure uno scalo che non è ancora nell'elenco delle rotte
    qsr = read_loaded(token, "Destination", "QSR", start)
    if qsr:
        flights |= {f for f in qsr if f[0] not in failed}
    return flights, failed


def on_sale(sess, o, d, day):
    """True = quel giorno il volo si compra (o è esaurito), False = caricato ma chiuso, None = non letto."""
    payload = {"origin": o, "destination": d, "beginDate": day,
               "passengers": {"types": [{"type": "ADT", "count": 1}]},
               "codes": {"currencyCode": "EUR"}, "taxesAndFees": 2,
               "filters": {"maxConnections": 4, "type": "All", "exclusionType": "Default"}}
    for attempt in range(2):
        try:
            r = sess.post(df.AVAIL_URL, json=payload, timeout=20)
            if df.is_blocked(r):
                raise Blocked(df.AVAIL_URL)
            if r.status_code == 400 and "InvalidMarket" in (r.text or ""):
                return False
            if r.status_code == 200:
                found = []

                def walk(x):
                    if isinstance(x, dict):
                        if x.get("journeyKey") and x.get("segments"):
                            if len(x["segments"]) == 1:
                                found.append(x)
                            return
                        for v in x.values():
                            walk(v)
                    elif isinstance(x, list):
                        for v in x:
                            walk(v)
                walk(r.json())
                for j in found:
                    s = j["segments"][0]
                    if (s.get("identifier") or {}).get("carrierCode") != "XZ":
                        continue
                    if j.get("fares"):
                        return True
                    info = ((s.get("legs") or [{}])[0].get("legInfo")) or {}
                    lid, sold = info.get("lid") or 0, info.get("sold") or 0
                    if lid > 0 and sold >= lid:
                        return True
                return False
        except Blocked:
            raise
        except Exception:
            pass
        time.sleep(1 + attempt)
    return None


def campione(dates, n):
    if len(dates) <= n:
        return dates
    return [dates[round(k * (len(dates) - 1) / (n - 1))] for k in range(n)]


def sale_state(token, o, d, dates, prev, market, today):
    """Stato di una rotta in una stagione, guardando alcuni giorni sparsi (non quelli in partenza: chiudono da soli)."""
    lim = (today + timedelta(days=4)).isoformat()
    dates = [x for x in dates if x >= lim]
    if not dates:
        return prev or IGNOTO
    sess = df.new_session(token)
    res = []
    for x in campione(dates, 4):
        v = on_sale(sess, o, d, x)
        if v:
            return VEND
        res.append(v)
    if prev == VEND and None not in res:      # prima era in vendita: si guarda meglio prima di dire che ha chiuso
        for x in campione(dates, 12):
            v = on_sale(sess, o, d, x)
            if v:
                return VEND
            res.append(v)
    if None in res:
        return prev or IGNOTO
    return CHIUSO if market.get(f"{o}-{d}") == "ATTIVO" else BOZZA


# ---------------------------------------------------------------- foglio

def rows_from(flights, states):
    g = defaultdict(set)
    for o, d, n, day, t, a in flights:
        g[(o, d, season(day), n, t, a)].add(day)
    out = []
    for (o, d, s, n, t, a), days in g.items():
        ds = sorted(days)
        out.append([f"{o}-{d}", df._nome(o), df._nome(d), s, n, t, a, giorni(ds), it(ds[0]), it(ds[-1]), str(len(ds)),
                    states.get((o, d, s), IGNOTO), " ".join(x[2:].replace("-", "") for x in ds)])
    ordine = {n: i for i, (n, _) in enumerate(SEASONS)}
    out.sort(key=lambda r: ("QSR" not in r[0], ordine[r[3]], r[0], r[5], r[4]))
    return out


def parse_rows(vals):
    flights, states = set(), {}
    for r in vals:
        if len(r) < 13 or "-" not in r[0] or not r[12]:
            continue
        o, d = r[0].split("-")
        states[(o, d, r[3])] = r[11]
        for x in r[12].split():
            flights.add((o, d, r[4], f"20{x[:2]}-{x[2:4]}-{x[4:6]}", r[5], r[6]))
    return flights, states


def write_tab(ws, mat):
    for attempt in range(3):
        try:
            if ws.row_count < len(mat) + 5:
                ws.add_rows(len(mat) + 50 - ws.row_count)
            ws.update(values=mat, range_name="A1", value_input_option="RAW")
            if ws.row_count > len(mat):
                ws.batch_clear([f"A{len(mat) + 1}:M{ws.row_count}"])
            return True
        except Exception as e:
            log(f"[Sheets] tentativo {attempt + 1}/3: {e}")
            time.sleep(5 * (attempt + 1))
    return False


# ---------------------------------------------------------------- confronto

def coppia(o, d):
    """Le due direzioni insieme; Salerno sempre per primo."""
    return (o, d) if o == "QSR" else (d, o) if d == "QSR" else tuple(sorted((o, d)))


def nome_rotta(p):
    return f"{df._nome(p[0])} – {df._nome(p[1])}"


STATO_FRASE = {VEND: "in vendita", CHIUSO: "non ancora in vendita", BOZZA: "non in vendita, la rotta è ancora in bozza",
               IGNOTO: "stato vendita non letto"}


def stato_coppia(states, p, s):
    v = [states.get((p[0], p[1], s)), states.get((p[1], p[0], s))]
    for x in (VEND, CHIUSO, BOZZA):
        if x in v:
            return x
    return IGNOTO


def descr(fl, p):
    """Riga breve con giorni e orari, per direzione."""
    out = []
    for o, d in (p, p[::-1]):
        g = defaultdict(list)
        for f in fl:
            if (f[0], f[1]) == (o, d):
                g[(f[2], f[4], f[5])].append(f[3])
        for (n, t, a), ds in sorted(g.items(), key=lambda kv: (kv[0][1], kv[0][0]))[:8]:
            ds.sort()
            out.append(f"{o}→{d} {n} {t}–{a}: {giorni(ds)}, dal {it(ds[0])} al {it(ds[-1])} ({len(ds)} voli)")
        if len(g) > 8:
            out.append(f"{o}→{d}: altri {len(g) - 8} orari nel foglio")
    return out


def diff(old, new, old_st, new_st, today):
    """Elenco di (coppia, stagione, titolo, frase, dettagli, prima, dopo)."""
    t0 = today.isoformat()
    old = {f for f in old if f[3] >= t0}
    new = {f for f in new if f[3] >= t0}
    a, b = defaultdict(set), defaultdict(set)
    for src, dst in ((old, a), (new, b)):
        for f in src:
            dst[(coppia(f[0], f[1]), season(f[3]))].add(f)
    out = []
    for k in sorted(set(a) | set(b), key=lambda k: ("QSR" not in k[0], k[1] != "estate 2027", k)):
        p, s = k
        A, B = a.get(k, set()), b.get(k, set())
        sa, sb = stato_coppia(old_st, p, s), stato_coppia(new_st, p, s)
        nome = nome_rotta(p)
        if not A:
            out.append((p, s, f"{nome}, {s}: VOLI CARICATI",
                        f"NUOVI VOLI CARICATI · {nome}, {s}: {len(B)} voli, {STATO_FRASE[sb]}.", descr(B, p), "nessun volo", f"{len(B)} voli, {sb}"))
            continue
        if not B:
            out.append((p, s, f"{nome}, {s}: VOLI SPARITI",
                        f"VOLI SPARITI · {nome}, {s}: c'erano {len(A)} voli, ora nessuno.", descr(A, p), f"{len(A)} voli, {sa}", "nessun volo"))
            continue
        if IGNOTO not in (sa, sb) and sa != sb:
            if sb == VEND:
                tit, fr = "ORA IN VENDITA", f"APERTA LA VENDITA · {nome}, {s}: i {len(B)} voli caricati ora si comprano."
            elif sa == VEND:
                tit, fr = "NON PIÙ IN VENDITA", f"VENDITA CHIUSA · {nome}, {s}: i {len(B)} voli ci sono ancora ma non si comprano più."
            elif sb == CHIUSO:
                tit, fr = "rotta uscita dalla bozza", f"ROTTA ATTIVATA · {nome}, {s}: non è più in bozza, ma i voli non sono ancora in vendita."
            else:
                tit, fr = "rotta tornata in bozza", f"ROTTA IN BOZZA · {nome}, {s}: i voli ci sono, la rotta è stata spenta."
            out.append((p, s, f"{nome}, {s}: {tit}", fr, descr(B, p) if "QSR" in p else [], sa, sb))
        # stesso volo nello stesso giorno con orario diverso = orario cambiato, non tolto e aggiunto
        add, rem = B - A, A - B
        ka, kr = defaultdict(list), defaultdict(list)
        for f in add:
            ka[f[:4]].append(f)
        for f in rem:
            kr[f[:4]].append(f)
        mov = defaultdict(list)
        for q in set(ka) & set(kr):
            for x, y in zip(sorted(kr[q]), sorted(ka[q])):
                mov[(x[0], x[1], x[2], f"{x[4]}–{x[5]}", f"{y[4]}–{y[5]}")].append(x[3])
                rem.discard(x)
                add.discard(y)
        if not (add or rem or mov):
            continue
        parti = []
        if rem:
            parti.append(f"{len(rem)} {'volo tolto' if len(rem) == 1 else 'voli tolti'}")
        if add:
            parti.append(f"{len(add)} {'volo aggiunto' if len(add) == 1 else 'voli aggiunti'}")
        if mov:
            n = sum(map(len, mov.values()))
            parti.append(f"orario cambiato su {n} {'volo' if n == 1 else 'voli'}")
        det = ["TOLTO " + x for x in descr(rem, p)] + ["AGGIUNTO " + x for x in descr(add, p)]
        for (o, d, n, x, y), ds in sorted(mov.items()):
            ds.sort()
            det.append(f"ORARIO {o}→{d} {n}: {x} → {y}, {giorni(ds)}, dal {it(ds[0])} al {it(ds[-1])} ({len(ds)} voli)")
        out.append((p, s, f"{nome}, {s}: {', '.join(parti)}",
                    f"{nome}, {s}: {', '.join(parti)}. Voli in tutto: {len(A)} → {len(B)} ({STATO_FRASE[sb]}).",
                    det, f"{len(A)} voli", f"{len(B)} voli ({', '.join(parti)})"))
    return out


# ---------------------------------------------------------------- mail

LEGGERE = ("Come leggere: «caricati» = i voli sono già nel sistema Aeroitalia; «non ancora in vendita» = non si comprano "
           "ancora e possono cambiare o sparire. Elenco completo nel foglio, scheda Voli_Caricati_XZ.")


def build_mail(ts, ch):
    q = [c for c in ch if "QSR" in c[0]]
    altre = [c for c in ch if "QSR" not in c[0]]
    testa = (q or altre)[0][2]
    n = len(ch) - 1
    subject = ("[!!! SALERNO !!!] " if q else "[Aeroitalia] ") + testa + (f" (+{n} {'altra' if n == 1 else 'altre'})" if n else "")
    t = [f"Aeroitalia, voli caricati nel sistema: novità del {ts}", ""]
    t.append("SALERNO")
    if q:
        for c in q:
            t.append(f"• {c[3]}")
            t += [f"    {x}" for x in c[4]]
    else:
        t.append("Nessuna novità.")
    t.append("")
    if altre:
        t.append("ALTRE ROTTE")
        for c in altre[:MAX_ALTRE]:
            t.append(f"• {c[3]}")
            t += [f"    {x}" for x in c[4][:6]]
        if len(altre) > MAX_ALTRE:
            t.append(f"… e altre {len(altre) - MAX_ALTRE} rotte: sono nel foglio, scheda {df.CHANGELOG_TAB}.")
        t.append("")
    t.append(LEGGERE)
    return subject, "\n".join(t)


def first_mail(ts, flights, states):
    """Al primo giro non c'è niente da confrontare: una fotografia di quello che c'è."""
    g = defaultdict(set)
    for f in flights:
        g[(coppia(f[0], f[1]), season(f[3]))].add(f)
    t = [f"Da oggi il controllo legge anche i voli Aeroitalia caricati ma non in vendita. Situazione del {ts}:", "", "SALERNO"]
    for (p, s), fl in sorted(g.items(), key=lambda kv: (kv[0][1] != "estate 2027", kv[0])):
        if "QSR" in p:
            t.append(f"• {nome_rotta(p)}, {s}: {len(fl)} voli, {STATO_FRASE[stato_coppia(states, p, s)]}")
    t += ["", "ALTRE ROTTE, caricate ma non in vendita"]
    chiuse = [(p, s, fl) for (p, s), fl in sorted(g.items()) if "QSR" not in p and stato_coppia(states, p, s) in (CHIUSO, BOZZA)]
    t += [f"• {nome_rotta(p)}, {s}: {len(fl)} voli, {STATO_FRASE[stato_coppia(states, p, s)]}" for p, s, fl in chiuse] or ["Nessuna."]
    t += ["", "Dal prossimo giro la mail arriva solo se cambia qualcosa.", "", LEGGERE]
    return "[Aeroitalia] Controllo voli caricati attivo", "\n".join(t)


def send(subject, text):
    pw = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    if not pw:
        log("GMAIL_APP_PASSWORD non impostata: mail non inviata")
        return False
    m = MIMEText(text, "plain", "utf-8")
    m["From"] = m["To"] = df.ALERT_EMAIL
    m["Subject"] = subject
    for attempt in range(3):
        try:
            with smtplib.SMTP("smtp.gmail.com", 587, timeout=20) as s:
                s.starttls()
                s.login(df.ALERT_EMAIL, pw)
                s.send_message(m)
            log(f"mail inviata: {subject}")
            return True
        except Exception as e:
            log(f"mail non inviata ({attempt + 1}/3): {e}")
            time.sleep(5)
    return False


# ---------------------------------------------------------------- giro

def main():
    ts, today = df.now_str(), datetime.now(ROME).date()
    log(f"[START] Voli caricati Aeroitalia · {ts}")
    sh = df.spreadsheet()
    if sh is None:
        raise RuntimeError("GOOGLE_CREDENTIALS_JSON non impostato")
    ws = df.ws_get(sh, TAB, 2000, len(HEAD))
    old, old_st = parse_rows(ws.get_all_values()[2:])

    token = df.get_token()
    radar, _ = df.read_radar(df.new_session(token))
    if radar is None:
        raise RuntimeError("elenco rotte non leggibile")
    market = {k[7:]: v for k, v in df.NET.items() if k.startswith("XZ_NET|")}
    codes = sorted({c for k in market for c in k.split("-")} | {k[7:] for k in df.NET if k.startswith("XZ_STA|")}
                   | {f[0] for f in old} | {"QSR"})
    new, failed = read_network(token, codes, today)
    log(f"scali letti: {len(codes) - len(failed)}/{len(codes)} · voli caricati: {len(new)}" + (f" · non letti: {sorted(failed)}" if failed else ""))
    if "QSR" in failed or len(failed) > len(codes) * 0.2:
        raise RuntimeError("troppi scali non letti: il foglio resta com'era")

    t0 = today.isoformat()
    old = {f for f in old if f[3] >= t0}
    # seconda lettura degli scali da cui risulta sparito qualcosa
    dubbi = sorted({f[0] for f in old - new if f[0] not in failed})
    if dubbi:
        log(f"rilettura per conferma: {', '.join(dubbi)}")
        for c in dubbi:
            again = read_loaded(token, "Origin", c, today)
            if again is None:
                failed.add(c)
            else:
                new = {f for f in new if f[0] != c} | again
    new = {f for f in new if f[0] not in failed} | {f for f in old if f[0] in failed}
    if not new or (old and len(new) < len(old) * 0.5):
        raise RuntimeError(f"letti {len(new)} voli contro {len(old)} di prima: lettura non credibile, il foglio resta com'era")

    per = defaultdict(set)
    for f in new:
        per[(f[0], f[1], season(f[3]))].add(f[3])
    keys = sorted(per)
    with ThreadPoolExecutor(max_workers=df.WORKERS) as ex:
        res = list(ex.map(lambda k: sale_state(token, k[0], k[1], sorted(per[k]), old_st.get(k), market, today), keys))
    states = dict(zip(keys, res))
    conta = defaultdict(int)
    for k in keys:
        conta[f"{k[2]}: {states[k]}"] += 1
    log("rotte per stato: " + " · ".join(f"{k} {v}" for k, v in sorted(conta.items())))
    for k in keys:
        if "QSR" in k[:2] or states[k] != VEND:
            log(f"  {k[0]}-{k[1]} {k[2]}: {len(per[k])} giorni, {states[k]}")

    if not old:
        ch, mail = [], first_mail(ts, new, states)
    else:
        ch = diff(old, new, old_st, states, today)
        mail = build_mail(ts, ch) if ch else None
    log(f"novità: {len(ch)}")
    for c in ch:
        log("  " + c[3])
    # prima la mail, poi il foglio: se la mail non parte, al prossimo giro le novità ci sono ancora
    if mail and not send(*mail):
        raise RuntimeError("mail non partita: il foglio resta com'era, le novità tornano al prossimo giro")
    titolo = f"VOLI AEROITALIA CARICATI NEL SISTEMA (anche non in vendita) · {len(new)} voli · ultimo giro {ts}"
    if not write_tab(ws, [[titolo] + [""] * (len(HEAD) - 1), HEAD] + rows_from(new, states)):
        raise RuntimeError("foglio non scritto")
    if ch:
        try:
            chg = df.ws_get(sh, df.CHANGELOG_TAB)
            chg.append_rows([[ts, "QSR" if "QSR" in c[0] else "RETE", "XZ_CARICATI", f"{c[0][0]}-{c[0][1]} {c[1]}", c[5], c[6]] for c in ch],
                            value_input_option="RAW")
        except Exception as e:
            log(f"changelog non scritto: {e}")
    log("[FINE]")


if __name__ == "__main__":
    try:
        main()
    except Blocked:
        log("Il sito Aeroitalia ha bloccato la richiesta (Cloudflare): nessuna modifica, si riprova al prossimo giro.")
    except Exception:
        traceback.print_exc(file=sys.stdout)
        sys.exit(1)
