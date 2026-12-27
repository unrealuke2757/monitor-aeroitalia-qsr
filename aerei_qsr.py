"""Archivio degli aerei visti a Salerno (QSR).
Quando c'e' un volo di linea intorno a quest'ora, guarda sulla rete aperta adsb.lol (dati ODbL) quale
aereo sta partendo o arrivando e ne salva marche e modello. Una riga per volo, nessun volo privato.
Uso: python aerei_qsr.py out/aerei.json"""
import json
import math
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

ROMA = ZoneInfo("Europe/Rome")
QSR, NAP = (40.6204, 14.9113), (40.8860, 14.2908)
ORARI = "https://flysalerno.net/flights/api.php?action=live"
CIELO = "https://api.adsb.lol/v2/point/40.62/14.91/45"
UA = {"User-Agent": "InfoVoli-QSR/1.0 (flysalerno.net/flights)", "Accept": "application/json"}
FINESTRA = 25      # minuti prima e dopo l'orario del volo
DURATA = 9 * 60    # secondi di osservazione al massimo per ogni giro
PASSO = 40         # secondi tra una lettura e l'altra
PREFISSI = {"XZ": ("AEZ",), "FR": ("RYR", "MAY", "LDA"), "RK": ("RUK",), "U2": ("EZY", "EJU", "EZS"),
            "EC": ("EJU",), "DS": ("EZS",), "W4": ("WMT", "WZZ"), "W6": ("WZZ", "WMT"), "W9": ("WUK",),
            "V7": ("VOE",), "VY": ("VLG",), "HV": ("TRA",), "EW": ("EWG",), "LG": ("LGL",), "BA": ("BAW", "EFW", "CFE")}
COMPAGNIE = {"XZ": "Aeroitalia", "FR": "Ryanair", "RK": "Ryanair", "U2": "easyJet", "EC": "easyJet", "DS": "easyJet",
             "W4": "WizzAir", "W6": "WizzAir", "W9": "WizzAir", "V7": "Volotea", "VY": "Vueling", "HV": "Transavia",
             "EW": "Eurowings", "LG": "Luxair", "BA": "British Airways"}
MODELLI = {"B738": "Boeing 737-800", "B38M": "Boeing 737 MAX 8", "B737": "Boeing 737-700", "A319": "Airbus A319",
           "A320": "Airbus A320", "A321": "Airbus A321", "A20N": "Airbus A320neo", "A21N": "Airbus A321neo",
           "AT76": "ATR 72-600", "AT75": "ATR 72-500", "AT72": "ATR 72", "E190": "Embraer E190", "E195": "Embraer E195",
           "E290": "Embraer E190-E2", "E295": "Embraer E195-E2", "BCS1": "Airbus A220-100", "BCS3": "Airbus A220-300"}
COLONNE = ["Data", "Volo", "Verso", "Altro_aeroporto", "Compagnia", "Marche", "Modello", "Tipo", "Ora_vista", "Quota_ft", "Hex"]


def leggi(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=20) as r:
        return json.load(r)


def miglia(a, b):
    la, lo, lb, lp = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lb - la) / 2) ** 2 + math.cos(la) * math.cos(lb) * math.sin((lp - lo) / 2) ** 2
    return 3440.065 * 2 * math.asin(math.sqrt(h))


def voli_vicini(live, adesso):
    """Voli di oggi (non cancellati) con l'orario piu' aggiornato entro la finestra."""
    out = []
    for verso in ("dep", "arr"):
        for v in live.get(verso) or []:
            ora = v.get("act") or v.get("est") or v.get("sched") or ""
            if v.get("st") == "cancel" or not v.get("codes") or not re.fullmatch(r"\d{2}:\d{2}", ora):
                continue
            quando = datetime.fromisoformat(f"{v['date']}T{ora}").replace(tzinfo=ROMA)
            if v.get("sched") and ora < v["sched"] and int(v["sched"][:2]) - int(ora[:2]) > 12:
                quando += timedelta(days=1)  # volo della sera finito dopo mezzanotte
            if abs((quando - adesso).total_seconds()) <= FINESTRA * 60:
                out.append({"d": v["date"], "volo": v["codes"][0], "verso": verso, "altro": v.get("other") or "", "quando": quando})
    return out


def quota(a):
    q = a.get("alt_baro")
    return 0 if q == "ground" else q if isinstance(q, (int, float)) else None


def riconosci(volo, cielo):
    """L'aereo di quel volo, oppure None. Numero di volo uguale, o compagnia giusta e movimento giusto su Salerno."""
    sigla, numero = volo["volo"][:2], re.sub(r"\D", "", volo["volo"][2:]).lstrip("0")
    prefissi = PREFISSI.get(sigla)
    if not prefissi:
        return None
    buoni = []
    for a in cielo:
        nome, q = (a.get("flight") or "").strip().upper(), quota(a)
        if not a.get("r") or q is None or a.get("lat") is None or not nome.startswith(prefissi):
            continue
        dq, dn = miglia((a["lat"], a["lon"]), QSR), miglia((a["lat"], a["lon"]), NAP)
        sale = a.get("baro_rate") or a.get("geom_rate") or 0
        if nome[3:].lstrip("0") == numero and dq <= 45:
            buoni.append((0, dq, a))
        elif dq <= 10 and q <= 6000:
            buoni.append((1, dq, a))
        elif dq <= 25 and q <= 14000 and dq < dn and (sale > 300 if volo["verso"] == "dep" else sale < -300):
            buoni.append((2, dq, a))
    if not buoni:
        return None
    buoni.sort(key=lambda x: x[:2])
    primo = buoni[0]
    if primo[0] and len({b[2]["r"] for b in buoni if b[0] == primo[0]}) > 1:
        return None  # due aerei possibili: meglio nessun dato che uno sbagliato
    return primo[2]


def riga(volo, a, adesso):
    tipo = a.get("t") or ""
    return {"d": volo["d"], "volo": volo["volo"], "verso": volo["verso"], "altro": volo["altro"],
            "comp": COMPAGNIE.get(volo["volo"][:2], volo["volo"][:2]), "reg": a["r"], "mod": MODELLI.get(tipo, tipo),
            "tipo": tipo, "ora": adesso.strftime("%H:%M"), "ft": quota(a), "hex": a.get("hex", "")}


def chiave(x):
    return f"{x['d']}|{x['verso']}|{x['volo']}"


def riepilogo(voli):
    """Per ogni aereo: quante volte e' atterrato o partito, giorni diversi, prima e ultima volta."""
    out = {}
    for v in sorted(voli, key=lambda v: (v["d"], v["ora"])):
        r = out.setdefault(v["reg"], {"mod": v["mod"], "comp": v["comp"], "voli": 0, "giorni": [], "prima": v["d"], "ultima": v["d"]})
        r["voli"] += 1
        r["ultima"] = v["d"]
        if v["d"] not in r["giorni"]:
            r["giorni"].append(v["d"])
    for r in out.values():
        r["giorni"] = len(r["giorni"])
    return out


def nel_foglio(nuovi):
    import gspread
    from google.oauth2.service_account import Credentials
    creds = Credentials.from_service_account_info(
        json.loads(os.environ["GOOGLE_CREDENTIALS_JSON"]),
        scopes=["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"])
    foglio = gspread.authorize(creds).open("Monitoraggio_Aeroitalia_QSR")
    try:
        ws = foglio.worksheet("Aerei_QSR")
    except gspread.WorksheetNotFound:
        ws = foglio.add_worksheet("Aerei_QSR", rows=2000, cols=len(COLONNE))
        ws.append_row(COLONNE)
    ws.append_rows([[x["d"], x["volo"], "Partenza" if x["verso"] == "dep" else "Arrivo", x["altro"], x["comp"], x["reg"],
                     x["mod"], x["tipo"], x["ora"], x["ft"], x["hex"]] for x in nuovi])


def main(path):
    try:
        with open(path, encoding="utf-8") as fh:
            voli = json.load(fh)["voli"]
    except FileNotFoundError:
        voli = []
    fatti, nuovi, fine = {chiave(v) for v in voli}, [], time.time() + DURATA
    if os.environ.get("PROVA") == "1":
        c, o = leggi(CIELO).get("ac") or [], leggi(ORARI)
        print(f"[PROVA] orari dal sito: {len(o.get('dep') or [])} partenze, {len(o.get('arr') or [])} arrivi")
        print(f"[PROVA] aerei entro 45 miglia: {len(c)}", [(a.get("flight", "").strip(), a.get("r"), a.get("t"), a.get("alt_baro")) for a in c][:10])
    while True:
        adesso = datetime.now(ROMA)
        try:
            live = leggi(ORARI)
        except (OSError, ValueError) as e:
            print(f"[AVVISO] orari del sito non letti: {e}")
            break
        attesi = [v for v in voli_vicini(live, adesso) if chiave(v) not in fatti]
        if not attesi:
            print("[INFO] nessun volo da riconoscere adesso")
            break
        for _ in range(4):  # gli orari si rileggono ogni quattro letture del cielo
            try:
                cielo = leggi(CIELO).get("ac") or []
            except (OSError, ValueError) as e:
                print(f"[AVVISO] adsb.lol: {e}")
                cielo = []
            adesso = datetime.now(ROMA)
            for v in list(attesi):
                a = riconosci(v, cielo)
                if a:
                    x = riga(v, a, adesso)
                    print(f"[OK] {x['volo']} {x['verso']}: {x['reg']} {x['mod']} a {x['ft']} ft")
                    nuovi.append(x)
                    fatti.add(chiave(v))
                    attesi.remove(v)
            if not attesi or time.time() + PASSO > fine:
                break
            time.sleep(PASSO)
        if time.time() + PASSO > fine:
            print("[INFO] ancora da riconoscere:", [v["volo"] for v in attesi])
            break
    voli += nuovi
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"fonte": "adsb.lol (ODbL)", "aggiornato": datetime.now(ROMA).strftime("%Y-%m-%d %H:%M"), "voli": voli, "aerei": riepilogo(voli)},
                  fh, ensure_ascii=False, indent=0)
    if nuovi:
        try:
            nel_foglio(nuovi)
        except Exception as e:  # il foglio e' una copia: l'archivio resta comunque nel file
            print(f"[AVVISO] foglio non aggiornato: {e}")
    with open(os.environ.get("GITHUB_OUTPUT", os.devnull), "a", encoding="utf-8") as fh:
        fh.write(f"nuovi={len(nuovi)}\n")


if __name__ == "__main__":
    main(sys.argv[1])
