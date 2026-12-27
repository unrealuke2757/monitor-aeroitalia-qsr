"""Archivio degli aerei visti a Salerno (QSR).
Comanda il tabellone: ogni volo previsto ha la sua riga, e a quella si aggancia l'aereo visto sulla rete
aperta adsb.lol (dati ODbL). Stati: atteso, visto, dedotto (stesso aereo dell'altra meta' della rotazione),
da verificare (le due meta' non coincidono), non rilevato, cancellato. Nessun volo fuori tabellone.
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
INIZIO = "2026-12-27"  # primo giorno dell'archivio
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
# flotte: un modello che la compagnia non ha vuol dire aereo sbagliato
FLOTTE = {"Aeroitalia": {"AT72", "AT75", "AT76", "E190", "E195", "B738"}, "Ryanair": {"B738", "B38M", "B737", "A320"},
          "easyJet": {"A319", "A320", "A20N", "A321", "A21N"}, "WizzAir": {"A320", "A20N", "A321", "A21N"}, "Volotea": {"A319", "A320"}}
COLONNE = ["Data", "Orario", "Volo", "Verso", "Altro_aeroporto", "Compagnia", "Stato", "Marche", "Modello", "Tipo", "Ora_vista", "Quota_ft", "Hex"]


def leggi(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=20) as r:
        return json.load(r)


def miglia(a, b):
    la, lo, lb, lp = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lb - la) / 2) ** 2 + math.cos(la) * math.cos(lb) * math.sin((lp - lo) / 2) ** 2
    return 3440.065 * 2 * math.asin(math.sqrt(h))


def tabellone(live):
    """Tutti i voli del tabellone, uno per volo (i codeshare valgono uno), con l'orario piu' aggiornato."""
    out = {}
    for verso in ("dep", "arr"):
        for v in live.get(verso) or []:
            sched = v.get("sched") or ""
            ora = v.get("act") or v.get("est") or sched
            if not v.get("codes") or (v.get("date") or "") < INIZIO or not re.fullmatch(r"\d{2}:\d{2}", sched) or not re.fullmatch(r"\d{2}:\d{2}", ora):
                continue
            quando = datetime.fromisoformat(f"{v['date']}T{ora}").replace(tzinfo=ROMA)
            if int(sched[:2]) - int(ora[:2]) > 12:
                quando += timedelta(days=1)  # volo della sera finito dopo mezzanotte
            x = {"d": v["date"], "volo": v["codes"][0], "verso": verso, "altro": v.get("other") or "", "sched": sched,
                 "quando": quando, "canc": v.get("st") == "cancel" or v.get("status") == "cancelled"}
            out[chiave(x)] = x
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
        if a.get("t") not in FLOTTE.get(COMPAGNIE.get(sigla), {a.get("t")}):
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


def riga(v):
    return {"d": v["d"], "sched": v["sched"], "volo": v["volo"], "verso": v["verso"], "altro": v["altro"],
            "comp": COMPAGNIE.get(v["volo"][:2], v["volo"][:2]), "stato": "atteso"}


def aggancia(x, a, adesso):
    tipo = a.get("t") or ""
    x.update(stato="visto", reg=a["r"], mod=MODELLI.get(tipo, tipo), tipo=tipo, ora=adesso.strftime("%H:%M"), ft=quota(a), hex=a.get("hex", ""))


def aggiorna(righe, tab, adesso):
    """Allinea le righe al tabellone e chiude i voli passati. righe: {chiave: riga}."""
    for k, v in tab.items():
        x = righe.setdefault(k, riga(v))
        if v["canc"]:
            for c in ("reg", "mod", "tipo", "ora", "ft", "hex"):
                x.pop(c, None)
            x["stato"] = "cancellato"
        elif x["stato"] == "cancellato":
            x["stato"] = "atteso"  # rimesso in programma
        if x["stato"] == "atteso" and (adesso - v["quando"]).total_seconds() > (FINESTRA + 20) * 60:
            x["stato"] = "non rilevato"
    for x in righe.values():
        if x["stato"] == "atteso" and x["d"] < (adesso - timedelta(hours=6)).strftime("%Y-%m-%d"):
            x["stato"] = "non rilevato"
    rotazioni(righe)


def rotazioni(righe):
    """Andata e ritorno (numeri consecutivi, stesso giorno e stesso scalo) sono lo stesso aereo: si controllano a vicenda."""
    per = {}
    for x in righe.values():
        n = re.sub(r"\D", "", x["volo"][2:])
        if n:
            per[(x["d"], x["volo"][:2], x["altro"], int(n))] = x
    for (d, c, o, n), x in per.items():
        y = per.get((d, c, o, n + 1))
        if not y or x["verso"] == y["verso"]:
            continue
        for a, b in ((x, y), (y, x)):
            if a["stato"] == "visto" and b["stato"] in ("non rilevato", "dedotto"):
                b.update(stato="dedotto", reg=a["reg"], mod=a["mod"], tipo=a["tipo"], hex=a["hex"])
        if x["stato"] == y["stato"] == "visto" and x["reg"] != y["reg"]:
            x["stato"] = y["stato"] = "da verificare"


def chiave(x):
    return f"{x['d']}|{x['verso']}|{x['volo']}"


def riepilogo(voli):
    """Per ogni aereo: quante volte e' atterrato o partito, giorni diversi, prima e ultima volta."""
    out = {}
    for v in sorted(voli, key=lambda v: (v["d"], v["sched"])):
        if v["stato"] not in ("visto", "dedotto"):
            continue
        r = out.setdefault(v["reg"], {"mod": v["mod"], "comp": v["comp"], "voli": 0, "giorni": [], "prima": v["d"], "ultima": v["d"]})
        r["voli"] += 1
        r["ultima"] = v["d"]
        if v["d"] not in r["giorni"]:
            r["giorni"].append(v["d"])
    for r in out.values():
        r["giorni"] = len(r["giorni"])
    return out


def pari(voli):
    """Giorno per giorno: previsti = visti + dedotti + da verificare + non rilevati + cancellati + ancora attesi."""
    out = {}
    for v in voli:
        g = out.setdefault(v["d"], {"previsti": 0})
        g["previsti"] += 1
        g[v["stato"]] = g.get(v["stato"], 0) + 1
    return out


def nel_foglio(voli):
    import gspread
    from google.oauth2.service_account import Credentials
    creds = Credentials.from_service_account_info(
        json.loads(os.environ["GOOGLE_CREDENTIALS_JSON"]),
        scopes=["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"])
    foglio = gspread.authorize(creds).open("Monitoraggio_Aeroitalia_QSR")
    tab = [COLONNE] + [[x["d"], x["sched"], x["volo"], "Partenza" if x["verso"] == "dep" else "Arrivo", x["altro"], x["comp"], x["stato"],
                        x.get("reg", ""), x.get("mod", ""), x.get("tipo", ""), x.get("ora", ""), x.get("ft", ""), x.get("hex", "")]
                       for x in reversed(voli)]  # i piu' recenti in alto
    try:
        ws = foglio.worksheet("Aerei_QSR")
    except gspread.WorksheetNotFound:
        ws = foglio.add_worksheet("Aerei_QSR", rows=len(tab) + 500, cols=len(COLONNE))
    if ws.row_count < len(tab):
        ws.resize(rows=len(tab) + 500)
    ws.update(range_name="A1", values=tab)


def main(path):
    try:
        with open(path, encoding="utf-8") as fh:
            righe = {chiave(v): v for v in json.load(fh)["voli"]}
    except FileNotFoundError:
        righe = {}
    prima, fine = json.dumps(righe, sort_keys=True), time.time() + DURATA
    if os.environ.get("PROVA") == "1":
        c = leggi(CIELO).get("ac") or []
        print(f"[PROVA] aerei entro 45 miglia: {len(c)}", [(a.get("flight", "").strip(), a.get("r"), a.get("t"), a.get("alt_baro")) for a in c][:10])
    ultimo = 0
    while True:
        adesso = datetime.now(ROMA)
        if time.time() - ultimo > 150:
            try:
                tab = tabellone(leggi(ORARI))
            except (OSError, ValueError) as e:
                print(f"[AVVISO] tabellone non letto: {e}")
                break
            ultimo = time.time()
            aggiorna(righe, tab, adesso)
        attesi = [v for k, v in tab.items() if righe[k]["stato"] == "atteso" and abs((v["quando"] - adesso).total_seconds()) <= FINESTRA * 60]
        if not attesi:
            break
        try:
            cielo = leggi(CIELO).get("ac") or []
        except (OSError, ValueError) as e:
            print(f"[AVVISO] adsb.lol: {e}")
            cielo = []
        presi = {}
        for v in attesi:
            a = riconosci(v, cielo)
            if a:
                presi.setdefault(a["r"], []).append((v, a))
        for reg, L in presi.items():
            if len(L) > 1:  # lo stesso aereo andrebbe bene per due voli: vince solo il numero di volo uguale
                L = [(v, a) for v, a in L if (a.get("flight") or "").strip()[3:].lstrip("0") == re.sub(r"\D", "", v["volo"][2:]).lstrip("0")]
            for v, a in L[:1]:
                aggancia(righe[chiave(v)], a, adesso)
                print(f"[OK] {v['volo']} {v['verso']}: {a['r']} {a.get('t')} a {quota(a)} ft")
        if time.time() + PASSO > fine:
            print("[INFO] ancora da riconoscere:", [v["volo"] for v in attesi if righe[chiave(v)]["stato"] == "atteso"])
            break
        time.sleep(PASSO)
    rotazioni(righe)
    voli = sorted(righe.values(), key=lambda v: (v["d"], v["sched"], v["volo"]))
    conti = pari(voli)
    for g in sorted(conti)[-2:]:
        print(f"[PARI] {g}: {conti[g]}")
    cambiato = json.dumps(righe, sort_keys=True) != prima
    if cambiato:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"fonte": "adsb.lol (ODbL)", "aggiornato": datetime.now(ROMA).strftime("%Y-%m-%d %H:%M"), "giorni": conti,
                       "aerei": riepilogo(voli), "voli": voli}, fh, ensure_ascii=False, indent=0)
        try:
            nel_foglio(voli)
        except Exception as e:  # il foglio e' una copia: l'archivio resta comunque nel file
            print(f"[AVVISO] foglio non aggiornato: {e}")
    with open(os.environ.get("GITHUB_OUTPUT", os.devnull), "a", encoding="utf-8") as fh:
        fh.write(f"nuovi={int(cambiato)}\n")


if __name__ == "__main__":
    main(sys.argv[1])
