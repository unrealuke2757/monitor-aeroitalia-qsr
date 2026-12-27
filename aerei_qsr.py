"""Archivio degli aerei visti a Salerno (QSR).
Comanda il tabellone: ogni volo previsto ha la sua riga, e a quella si aggancia l'aereo visto sulla rete
aperta adsb.lol (dati ODbL). Stati: atteso, visto, dedotto (stesso aereo dell'altra meta' della rotazione),
da verificare (le fonti non coincidono), non rilevato, cancellato. Nessun volo fuori tabellone.
Controprova delle marche ("conf"): true = due fonti indipendenti uguali, oppure andata e ritorno con lo stesso aereo;
null = una sola fonte ma col numero di volo esatto; false = indizio debole o fonti discordi, il sito non le mostra.
Fonti: transponder (adsb.lol) e AirLabs (numero di volo e tratta, letta dal sito).
Uso: python aerei_qsr.py out/aerei.json"""
import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

ROMA = ZoneInfo("Europe/Rome")
QSR, NAP = (40.6204, 14.9113), (40.8860, 14.2908)
ORARI = "https://flysalerno.net/flights/api.php?action=live"
CIELO = "https://api.adsb.lol/v2/point/40.62/14.91/45"
PER_NOME = "https://api.adsb.lol/v2/callsign/"
POSIZIONE = "https://flysalerno.net/flights/aereo.php?hex="  # il sito salva ogni posizione: cosi' la rotta vera e' completa
AIRLABS = "https://flysalerno.net/flights/marche.php"
TIPI = "https://raw.githubusercontent.com/unrealuke2757/monitor-aeroitalia-qsr/dati/orari.json"
SCALI = {"GOA": (44.413, 8.838), "TRN": (45.200, 7.650), "TRS": (45.827, 13.472), "MXP": (45.630, 8.723), "LIN": (45.445, 9.277),
         "BGY": (45.669, 9.704), "LGW": (51.148, -0.190), "BSL": (47.599, 7.529), "ORY": (48.723, 2.379), "TIA": (41.415, 19.721),
         "BUD": (47.437, 19.256), "WMI": (52.451, 20.652)}
UA = {"User-Agent": "InfoVoli-QSR/1.0 (flysalerno.net/flights)", "Accept": "application/json"}
INIZIO = "2026-12-27"  # primo giorno dell'archivio
FINESTRA = 25      # minuti prima e dopo l'orario del volo
DURATA = 90 * 60   # secondi al massimo per ogni giro: GitHub parte anche ogni ora, quindi si resta svegli finche' c'e' un volo vicino
ATTESA = 130       # si aspetta se un volo arriva o parte entro questi minuti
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
COLONNE = ["Data", "Orario", "Volo", "Verso", "Altro_aeroporto", "Compagnia", "Stato", "Marche", "Modello", "Tipo", "Ora_vista", "Quota_ft", "Hex", "Controprova"]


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


def numero(volo):
    return re.sub(r"\D", "", volo[2:]).lstrip("0")


def uguali(a, b):
    return re.sub(r"[^A-Z0-9]", "", (a or "").upper()) == re.sub(r"[^A-Z0-9]", "", (b or "").upper())


def aggancia(x, a, adesso, forte=None):
    """Aereo letto dal transponder. forte = il numero di volo trasmesso e' proprio quello."""
    if forte is None:
        forte = (a.get("flight") or "").strip()[3:].lstrip("0") == numero(x["volo"])
    x.setdefault("p", {})["adsb"] = {"reg": a["r"], "tipo": a.get("t") or "", "hex": a.get("hex", ""), "ft": quota(a),
                                     "ora": adesso.strftime("%H:%M"), "forte": bool(forte)}
    decidi(x)


def da_airlabs(x, m):
    x.setdefault("p", {})["airlabs"] = {"reg": m["r"], "tipo": m.get("t", ""), "hex": m.get("h", ""), "ora": m.get("ora", "")}
    decidi(x)


def decidi(x):
    """Mette insieme le fonti. Due uguali: confermato. Diverse: da verificare, e le marche non escono."""
    a, b = x.get("p", {}).get("adsb"), x.get("p", {}).get("airlabs")
    if not a and not b:
        return
    f = a or b
    tipo = f["tipo"] or (b or {}).get("tipo", "")
    x.update(stato="visto", reg=f["reg"], tipo=tipo, mod=MODELLI.get(tipo, tipo), hex=f["hex"], ora=f["ora"], ft=f.get("ft"))
    if a and b:
        x["conf"] = uguali(a["reg"], b["reg"])
        if not x["conf"]:
            x["stato"] = "da verificare"
    else:
        x["conf"] = None if (b or a["forte"]) else False
        att = x.get("previsto")  # una sola fonte e modello diverso da quello della compagnia: serve la seconda
        if att and tipo and att != tipo and not {att, tipo} <= {"B738", "B38M"}:
            x["conf"] = False


def per_hex(v, codice):
    """L'aereo indicato da AirLabs: il transponder conferma se lo vede davvero su quella tratta (a volte senza numero di volo)."""
    scalo = SCALI.get(v["altro"])
    if not codice or not scalo:
        return None
    for a in leggi("https://api.adsb.lol/v2/hex/" + codice).get("ac") or []:
        nome = (a.get("flight") or "").strip()
        if not a.get("r") or a.get("lat") is None or (quota(a) or 0) < 500 or (nome and nome[3:].lstrip("0") != numero(v["volo"])):
            continue
        qui = (a["lat"], a["lon"])
        if miglia(scalo, qui) + miglia(qui, QSR) <= 1.35 * miglia(scalo, QSR) + 25:
            return a
    return None


def in_volo(v, x, adesso):
    """Il volo e' in aria adesso, a giudicare dall'orario: gli si chiede la posizione per disegnare la rotta."""
    if v["canc"] or not x.get("hex") or x.get("conf") is False or v["altro"] not in SCALI:
        return False
    dura = 35 + miglia(SCALI[v["altro"]], QSR) / 5.5
    m = (adesso - v["quando"]).total_seconds() / 60
    return -5 <= m <= dura + 15 if v["verso"] == "dep" else -dura - 10 <= m <= 20


def cerca_presto(v, adesso):
    """Arrivi ancora lontani: si cerca il numero di volo appena l'aereo decolla dall'altra citta'."""
    sigla, n, scalo = v["volo"][:2], numero(v["volo"]), SCALI.get(v["altro"])
    if sigla not in PREFISSI or not scalo:
        return None
    for a in leggi(PER_NOME + PREFISSI[sigla][0] + n).get("ac") or []:
        if not a.get("r") or a.get("lat") is None or quota(a) is None or a.get("t") not in FLOTTE.get(COMPAGNIE.get(sigla), {a.get("t")}):
            continue
        qui = (a["lat"], a["lon"])
        if miglia(scalo, qui) + miglia(qui, QSR) <= 1.35 * miglia(scalo, QSR) + 25:  # sta davvero facendo quella tratta
            return a
    return None


def aggiorna(righe, tab, adesso):
    """Allinea le righe al tabellone e chiude i voli passati. righe: {chiave: riga}."""
    for k, v in tab.items():
        x = righe.setdefault(k, riga(v))
        if v["canc"]:
            for c in ("reg", "mod", "tipo", "ora", "ft", "hex", "conf", "p"):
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
        visti = [z for z in (x, y) if z["stato"] in ("visto", "da verificare") and z.get("reg")]
        if len(visti) == 2:
            if uguali(x["reg"], y["reg"]):
                if x["stato"] == y["stato"] == "visto":
                    x["conf"] = y["conf"] = True  # andata e ritorno con lo stesso aereo
            else:
                for z, w in ((x, y), (y, x)):  # una meta' provata da due fonti resta; l'altra va controllata
                    if z.get("conf") is not True or len(z.get("p", {})) < 2:
                        z["stato"], z["conf"] = "da verificare", False
        elif visti and visti[0]["stato"] == "visto" and visti[0].get("conf") is not False:
            a = visti[0]
            b = y if a is x else x
            if b["stato"] in ("atteso", "non rilevato", "dedotto") and abs(minuti(x["sched"]) - minuti(y["sched"])) <= 300:
                b.update(stato="dedotto", reg=a["reg"], mod=a["mod"], tipo=a["tipo"], hex=a["hex"], conf=None)  # confermato solo quando lo si vede


def minuti(t):
    return int(t[:2]) * 60 + int(t[3:5])


def chiave(x):
    return f"{x['d']}|{x['verso']}|{x['volo']}"


def riepilogo(voli):
    """Per ogni aereo: quante volte e' atterrato o partito, giorni diversi, prima e ultima volta."""
    out = {}
    for v in sorted(voli, key=lambda v: (v["d"], v["sched"])):
        if v["stato"] not in ("visto", "dedotto") or v.get("conf", None) is False:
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


def prova(x):
    if not x.get("reg"):
        return ""
    if x["stato"] == "da verificare":
        return "fonti discordi: " + ", ".join(f"{k} {q['reg']}" for k, q in x.get("p", {}).items())
    if x.get("conf") is True:
        return "due fonti" if len(x.get("p", {})) > 1 else "andata e ritorno"
    return "una fonte" if x.get("conf") is None else "da confermare"


def nel_foglio(voli):
    import gspread
    from google.oauth2.service_account import Credentials
    creds = Credentials.from_service_account_info(
        json.loads(os.environ["GOOGLE_CREDENTIALS_JSON"]),
        scopes=["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"])
    foglio = gspread.authorize(creds).open("Monitoraggio_Aeroitalia_QSR")
    tab = [COLONNE] + [[x["d"], x["sched"], x["volo"], "Partenza" if x["verso"] == "dep" else "Arrivo", x["altro"], x["comp"], x["stato"],
                        x.get("reg", ""), x.get("mod", ""), x.get("tipo", ""), x.get("ora", ""), x.get("ft") if x.get("ft") is not None else "", x.get("hex", ""), prova(x)]
                       for x in reversed(voli)]  # i piu' recenti in alto
    try:
        ws = foglio.worksheet("Aerei_QSR")
    except gspread.WorksheetNotFound:
        ws = foglio.add_worksheet("Aerei_QSR", rows=len(tab) + 500, cols=len(COLONNE))
    if ws.row_count < len(tab) or ws.col_count < len(COLONNE):
        ws.resize(rows=max(ws.row_count, len(tab) + 500), cols=max(ws.col_count, len(COLONNE)))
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
    ultimo, tipi, presto, passi = 0, {}, 0, {}
    try:
        for d, L in leggi(TIPI)["voli"].items():
            for q in L:
                if len(q) > 5 and q[5] and d >= INIZIO:
                    verso, altro = ("dep", q[1]) if q[0] == "QSR" else ("arr", q[0])
                    tipi[(d, verso, altro, q[2])] = q[5]
    except (OSError, ValueError, KeyError) as e:
        print(f"[AVVISO] tipi previsti non letti: {e}")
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
            for x in righe.values():
                t = tipi.get((x["d"], x["verso"], x["altro"], numero(x["volo"]))) or tipi.get((x["d"], x["verso"], x["altro"], ""))
                if t:
                    x["previsto"] = t
            try:  # seconda fonte: numero di volo e tratta
                for k, m in (leggi(AIRLABS).get("v") or {}).items():
                    for x in righe.values():
                        if k == f"{x['d']}|{x['verso']}|{numero(x['volo'])}" and x["stato"] != "cancellato" and "airlabs" not in x.get("p", {}):
                            da_airlabs(x, m)
                            print(f"[AIRLABS] {x['volo']} {x['verso']}: {m['r']}, controprova: {prova(x)}")
            except (OSError, ValueError, AttributeError) as e:
                print(f"[AVVISO] controprova non letta: {e}")
            rotazioni(righe)
        if time.time() - presto > 240:  # ogni 4 minuti
            presto = time.time()
            for k, v in tab.items():
                manca = (v["quando"] - adesso).total_seconds() / 60
                if v["verso"] == "arr" and FINESTRA < manca <= 170 and "adsb" not in righe[k].get("p", {}) and not v["canc"]:
                    try:
                        a = cerca_presto(v, adesso) or per_hex(v, righe[k].get("p", {}).get("airlabs", {}).get("hex"))
                    except (OSError, ValueError) as e:
                        print(f"[AVVISO] {v['volo']}: {e}")
                        continue
                    if a:
                        aggancia(righe[k], a, adesso, True)
                        print(f"[PRESTO] {v['volo']}: {a['r']} {a.get('t')} a {manca:.0f} minuti dall'arrivo")
                    time.sleep(1)
            rotazioni(righe)
        attesi = [v for k, v in tab.items() if righe[k]["stato"] != "cancellato" and "adsb" not in righe[k].get("p", {}) and abs((v["quando"] - adesso).total_seconds()) <= FINESTRA * 60]
        # voli vicini ancora senza due prove: per questi vale la pena restare
        vicini = [v for k, v in tab.items() if righe[k]["stato"] != "cancellato" and righe[k].get("conf") is not True
                  and -FINESTRA <= (v["quando"] - adesso).total_seconds() / 60 <= ATTESA]
        volanti = [k for k, v in tab.items() if in_volo(v, righe[k], adesso)]
        if not attesi and not vicini and not volanti:
            break
        for k in volanti:
            if time.time() - passi.get(k, 0) >= 55:
                passi[k] = time.time()
                try:
                    tr = leggi(POSIZIONE + righe[k]["hex"]).get("tr") or []
                    print(f"[ROTTA] {righe[k]['volo']}: {len(tr)} punti")
                except (OSError, ValueError, AttributeError) as e:
                    print(f"[AVVISO] rotta {righe[k]['volo']}: {e}")
        try:
            cielo = (leggi(CIELO).get("ac") or []) if attesi else []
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
                L = [(v, a) for v, a in L if (a.get("flight") or "").strip()[3:].lstrip("0") == numero(v["volo"])]
            for v, a in L[:1]:
                aggancia(righe[chiave(v)], a, adesso)
                print(f"[OK] {v['volo']} {v['verso']}: {a['r']} {a.get('t')} a {quota(a)} ft, controprova: {prova(righe[chiave(v)])}")
        rotazioni(righe)
        if json.dumps(righe, sort_keys=True) != prima:
            prima = json.dumps(righe, sort_keys=True)
            salva(path, righe)
        if time.time() + 60 > fine:
            print("[INFO] ancora da riconoscere:", [v["volo"] for v in attesi if "adsb" not in righe[chiave(v)].get("p", {})])
            break
        time.sleep(PASSO if attesi else 60)
    rotazioni(righe)
    if json.dumps(righe, sort_keys=True) != prima:
        salva(path, righe)
    conti = pari(righe.values())
    for g in sorted(conti)[-2:]:
        print(f"[PARI] {g}: {conti[g]}")


def salva(path, righe):
    """Scrive l'archivio e lo pubblica subito nel ramo aerei, cosi' il sito lo vede in pochi minuti."""
    voli = sorted(righe.values(), key=lambda v: (v["d"], v["sched"], v["volo"]))
    cart = os.path.dirname(path) or "."
    os.makedirs(cart, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"fonte": "adsb.lol (ODbL), AirLabs", "aggiornato": datetime.now(ROMA).strftime("%Y-%m-%d %H:%M"), "giorni": pari(voli),
                   "aerei": riepilogo(voli), "voli": voli}, fh, ensure_ascii=False, indent=0)
    try:
        nel_foglio(voli)
    except Exception as e:  # il foglio e' una copia: l'archivio resta comunque nel file
        print(f"[AVVISO] foglio non aggiornato: {e}")
    if os.environ.get("PUBBLICA"):
        c = subprocess.run(["bash", "-c", os.environ["PUBBLICA"]], cwd=cart, capture_output=True, text=True)
        print("[PUBBLICATO]" if c.returncode == 0 else f"[AVVISO] non pubblicato: {c.stderr.splitlines()[-1:] or c.returncode}")


if __name__ == "__main__":
    main(sys.argv[1])
