"""Prezzo di ogni data, andata e ritorno, per il calendario di Info voli. Gira ogni ora.
Aeroitalia: stessa ricerca del monitoraggio; ogni ora i prossimi 30 giorni e un sesto delle altre date (tutte in 6 ore).
Ryanair: tariffe per giorno pubbliche. easyJet e WizzAir: dal foglio (prezzi.json).
Al prezzo della compagnia si aggiunge lo scarto medio del partner che vende il biglietto (SCARTO), cosi' il sito mostra
una cifra vicina a quella del checkout.
Scrive giorni.json: {"aggiornato", "p": {"QSR-TRN": {"2027-02-22": 48.99}}, "letto": {"Aeroitalia": "2026-12-27 16:00"}}.
Se una compagnia non risponde restano i prezzi letti prima, al massimo per 3 giorni."""
import json
import os
import sys
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import requests

import monitor_qsr_navitaire as xz

ROMA = ZoneInfo("Europe/Rome")
ROTTE_XZ = ["MXP", "GOA", "TRS", "TRN"]
# euro in piu' sul prezzo della compagnia, confronto del 27/12/2026: Trip.com per Aeroitalia, Ryanair e WizzAir,
# Kiwi.com per easyJet (415 voli, quasi sempre fra 14 e 17)
SCARTO = {"Aeroitalia": 1.0, "Ryanair": 2.0, "easyJet": 16.0, "WizzAir": 0.0}
UA = {"user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36", "accept": "application/json"}


def piu_basso(j):
    """Il totale piu' basso per un adulto in una risposta di disponibilita'."""
    tot = []

    def giro(n):
        if isinstance(n, dict):
            t = n.get("totals")
            if isinstance(t, dict) and isinstance(t.get("fareTotal"), (int, float)) and t["fareTotal"] > 0:
                tot.append(float(t["fareTotal"]))
            for v in n.values():
                giro(v)
        elif isinstance(n, list):
            for v in n:
                giro(v)

    giro(j)
    return min(tot) if tot else None


def aeroitalia(orari, oggi, prima):
    tok, falliti, letti = xz.get_dotrez_token(), 0, 0
    vicino = (date.fromisoformat(oggi) + timedelta(days=30)).isoformat()
    turno = datetime.now(ROMA).hour % 6
    date_rotta = {}
    for d, L in orari.items():
        for q in L:
            altro = q[1] if q[0] == "QSR" else q[0]
            if d >= oggi and altro in ROTTE_XZ:
                date_rotta.setdefault((q[0], q[1]), set()).add(d)
    # si parte dai prezzi gia' letti: le date rilette oggi li sostituiscono, quelle senza piu' voli spariscono
    out = {f"{a}-{b}": {d: x for d, x in prima.get(f"{a}-{b}", {}).items() if d in g} for (a, b), g in date_rotta.items()}
    n = 0
    for (a, b), giorni in sorted(date_rotta.items()):
        for d in sorted(giorni):
            if prima and d > vicino and date.fromisoformat(d).toordinal() % 6 != turno:
                continue
            j = xz.search_availability(tok, a, b, d)
            n += 1
            if j is None:
                falliti += 1
                if falliti > 15:
                    print("[AVVISO] Aeroitalia non risponde: mi fermo")
                    return out if letti > 20 else {}
                time.sleep(2)
                continue
            p = piu_basso(j)
            letti += 1
            if p:
                out[f"{a}-{b}"][d] = round(p + SCARTO["Aeroitalia"], 2)
            else:
                out[f"{a}-{b}"].pop(d, None)
            time.sleep(0.25)
    print(f"[OK] Aeroitalia: {n} ricerche, {falliti} fallite, {sum(map(len, out.values()))} prezzi")
    return {k: v for k, v in out.items() if v} if letti else {}


def ryanair(oggi, fine):
    out = {}
    for a, b in (("QSR", "BGY"), ("BGY", "QSR")):
        m = date.fromisoformat(oggi).replace(day=1)
        while m.isoformat() <= fine:
            try:
                r = requests.get(f"https://www.ryanair.com/api/farfnd/v4/oneWayFares/{a}/{b}/cheapestPerDay",
                                 params={"outboundMonthOfDate": m.isoformat(), "currency": "EUR"}, headers=UA, timeout=20)
                for f in (r.json().get("outbound") or {}).get("fares") or []:
                    if f.get("price") and not f.get("soldOut") and not f.get("unavailable") and f["day"] >= oggi:
                        out.setdefault(f"{a}-{b}", {})[f["day"]] = round(float(f["price"]["value"]) + SCARTO["Ryanair"], 2)
            except (requests.RequestException, ValueError, KeyError) as e:
                print(f"[AVVISO] Ryanair {a}-{b} {m:%Y-%m}: {e}")
            m = (m + timedelta(days=32)).replace(day=1)
            time.sleep(0.5)
    print(f"[OK] Ryanair: {sum(map(len, out.values()))} prezzi")
    return out


def cambi():
    try:
        return requests.get("https://open.er-api.com/v6/latest/EUR", timeout=15).json()["rates"]
    except (requests.RequestException, ValueError, KeyError) as e:
        print(f"[AVVISO] cambi non letti: {e}")
        return {}


def dal_foglio(voli, oggi):
    c, out = {"EUR": 1, **cambi()}, {"easyJet": {}, "WizzAir": {}}
    for f in voli:
        if f["d"] >= oggi and f["p"] and c.get(f["v"]):
            r = out[f["c"]].setdefault(f["rt"], {}) if f["c"] in out else {}
            p = round(f["p"] / c[f["v"]] + SCARTO[f["c"]], 2)
            r[f["d"]] = min(p, r.get(f["d"], p))
    return out


def main(cartella):
    leggi = lambda n: json.load(open(os.path.join(cartella, n), encoding="utf-8"))
    ora = datetime.now(ROMA).strftime("%Y-%m-%d %H:%M")
    oggi = ora[:10]
    try:
        prima = leggi("giorni.json")
    except (OSError, ValueError):
        prima = {"p": {}, "letto": {}}
    orari = leggi("orari.json")["voli"]
    nuovi = dal_foglio(leggi("prezzi.json")["voli"], oggi)
    for nome, fn in (("Aeroitalia", lambda: aeroitalia(orari, oggi, prima["p"] if prima.get("letto", {}).get("Aeroitalia") else {})), ("Ryanair", lambda: ryanair(oggi, max(orari)))):
        try:
            nuovi[nome] = fn()
        except Exception as e:  # una compagnia che non va non ferma le altre
            print(f"[AVVISO] {nome}: {e}")
            nuovi[nome] = {}
    p, letto, limite = {}, {}, (datetime.now(ROMA) - timedelta(days=3)).strftime("%Y-%m-%d %H:%M")
    for nome, R in nuovi.items():
        if R:
            letto[nome] = ora
            p.update({k: dict(sorted(v.items())) for k, v in R.items()})
        elif prima.get("letto", {}).get(nome, "") > limite:
            letto[nome] = prima["letto"][nome]
            mie = {"Aeroitalia": ROTTE_XZ, "Ryanair": ["BGY"], "easyJet": ["BSL", "LGW", "ORY"], "WizzAir": ["TIA", "BUD", "WMI"]}[nome]
            p.update({k: {d: x for d, x in v.items() if d >= oggi} for k, v in prima["p"].items() if set(k.split("-")) & set(mie)})
    with open(os.path.join(cartella, "giorni.json"), "w", encoding="utf-8") as fh:
        json.dump({"aggiornato": ora, "letto": letto, "p": p}, fh, separators=(",", ":"))
    for k, v in sorted(p.items()):
        print(f"     {k}: {len(v)} date, da {min(v.values())}")


if __name__ == "__main__":
    main(sys.argv[1])
