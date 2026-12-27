"""Posti occupati sui voli easyJet da e per Salerno, letti dalla mappa posti come per Ryanair.
Il check-in easyJet apre 30 giorni prima e chiude 2 ore prima: chi fa il check-in riceve un posto, quindi la mappa si
riempie man mano e l'ultima lettura prima della chiusura e' il dato dei passeggeri.
Mettere un volo nel carrello tiene fermo un posto per qualche minuto: per questo si legge solo in alcuni momenti
(30, 21, 14, 7, 3, 1 giorni prima e poco prima della chiusura) e a fine lettura il carrello si svuota sempre.
Passeggero di prova, nessun accesso, mai oltre la mappa posti. Se easyJet blocca o chiede una verifica, ci si ferma.
Uso: python posti_u2_qsr.py out/posti.json     (PROVA=QSR-ORY:2027-04-30 legge solo quel volo e non salva)"""
import json
import os
import re
import sys
import time
import urllib.request
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

ROMA = ZoneInfo("Europe/Rome")
ORARI = "https://raw.githubusercontent.com/unrealuke2757/monitor-aeroitalia-qsr/dati/orari.json"
SCALI = {"LGW", "BSL", "ORY"}
MOMENTI = [30, 21, 14, 7, 3, 1]      # giorni prima della partenza
FINALE = (2 * 60 + 10, 3 * 60 + 40)  # minuti prima della partenza: ultima lettura, poco prima che chiuda il check-in
OGGI = 7 * 60                        # lettura di riserva, se GitHub salta il giro finale
MASSIMO = 12                         # voli per giro
SCHEDA = "EasyJet_Voli"
FERMO = re.compile(r"access denied|captcha|verify you are human|unusual traffic|pardon our interruption", re.I)


class Bloccato(Exception):
    pass


def partenza(d, ora, da):
    """Ora di partenza in Italia: Londra e' un'ora indietro."""
    return datetime.fromisoformat(f"{d}T{ora}").replace(tzinfo=ZoneInfo("Europe/London") if da == "LGW" else ROMA)


def momento(quando, adesso):
    """Il momento di lettura in cui siamo, oppure None. 'fine' = ultima lettura."""
    minuti = (quando - adesso).total_seconds() / 60
    if minuti < FINALE[0]:
        return None
    if minuti <= FINALE[1]:
        return "fine"
    if minuti <= OGGI:
        return "oggi"
    giorni = minuti / 1440
    passati = [m for m in MOMENTI if giorni <= m]
    return f"g{min(passati)}" if passati else None


def da_leggere(orari, letti, adesso):
    out = []
    for d, voli in orari.items():
        if not adesso.date() - timedelta(days=1) <= date.fromisoformat(d) <= adesso.date() + timedelta(days=31):
            continue
        for q in voli:
            altro = q[1] if q[0] == "QSR" else q[0]
            if altro not in SCALI:
                continue
            quando = partenza(d, q[3], q[0])
            m = momento(quando, adesso)
            k = f"{d}|{q[0]}-{q[1]}"
            if m and m not in letti.get(k, {}).get("momenti", []):
                out.append(((0 if m in ("fine", "oggi") else 1, quando), k, q[0], q[1], d, q[3], m))
    return [x[1:] for x in sorted(out)][:MASSIMO]


def controlla(page):
    testo = page.title() + " " + (page.locator("body").inner_text(timeout=8000)[:3000] if page.locator("body").count() else "")
    if FERMO.search(testo):
        raise Bloccato(testo[:120].replace("\n", " "))


def cookie(page):
    """Rifiuta i cookie facoltativi, se il riquadro c'e'."""
    for no in page.get_by_role("button", name=re.compile("Rifiuta tutto|Reject all", re.I)).all():
        try:
            if no.is_visible():
                no.click(timeout=4000)
                page.wait_for_timeout(1200)
                return
        except Exception:
            try:
                no.dispatch_event("click")
                page.wait_for_timeout(1200)
                return
            except Exception:
                pass


def leggi_volo(page, da, a, d):
    risposte = []
    page.on("response", lambda q: risposte.append(f"{q.status} {q.url.split('?')[0].replace('https://www.easyjet.com', '')[:80]}")
            if "easyjet.com" in q.url and q.request.resource_type in ("xhr", "fetch") else None)
    page.goto(f"https://www.easyjet.com/deeplink?lang=IT&dep={da}&dest={a}&dd={d}&apax=1&cpax=0&ipax=0&isOneWay=on",
              wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(5000)
    controlla(page)
    cookie(page)
    nel_carrello = False
    try:
        volo = page.get_by_role("button", name=re.compile(r"Seleziona volo", re.I)).first
        for _ in range(12):  # la finestra "Ti diamo il benvenuto" copre i voli finche' non si preme Continua
            if volo.is_visible():
                break
            if page.get_by_text(re.compile("Ti diamo il benvenuto", re.I)).first.is_visible():
                for b in page.get_by_role("button", name=re.compile(r"^\s*Continua\s*$")).all():
                    try:
                        if b.is_visible() and b.is_enabled():
                            b.click(timeout=2000)
                    except Exception:
                        pass
            page.wait_for_timeout(2500)
        volo.wait_for(state="visible", timeout=8000)
        cookie(page)
        volo.click(timeout=15000)
        nel_carrello = True
        page.wait_for_timeout(3000)
        page.locator("button:visible", has_text=re.compile(r"^\s*Continua\s*$")).first.click(timeout=15000)
        page.locator("button:visible", has_text=re.compile(r"Tariffa Light", re.I)).first.click(timeout=20000)
        page.wait_for_url(re.compile("passenger-details"), timeout=30000)
        page.wait_for_timeout(2500)
        controlla(page)
        page.get_by_label(re.compile(r"^Nome", re.I)).first.fill("TEST")
        page.get_by_label(re.compile(r"^Cognome", re.I)).first.fill("PROVA")
        page.get_by_label(re.compile(r"^Titolo", re.I)).first.click()
        page.get_by_text(re.compile(r"^\s*Sig\.\s*$")).first.click()
        page.get_by_label(re.compile(r"^Et", re.I)).first.click()
        page.get_by_text(re.compile(r"^\s*18\+\s*$")).first.click()
        page.locator("button:visible", has_text=re.compile("Continua", re.I)).first.click()
        page.wait_for_selector("button.seat", timeout=35000)
        page.wait_for_timeout(2500)
        r = page.evaluate("() => { const t = document.querySelectorAll('.seat-wrapper').length,"
                          " b = [...document.querySelectorAll('button.seat')]; return {posti: t || b.length, tasti: b.length,"
                          " occupati: b.filter(x => x.classList.contains('unavailable')).length}; }")
        if not 140 <= r["posti"] <= 240 or r["tasti"] != r["posti"]:
            raise ValueError(f"mappa posti non riconosciuta: {r}")
        return r["posti"], r["occupati"]
    except Exception:
        print("   passo fallito sulla pagina:", page.url.split("?")[0], "|", page.title())
        print("   tasti:", [b.strip()[:40] for b in page.locator("button:visible").all_inner_texts() if b.strip()][:14])
        for q in risposte[-25:]:
            print("   ", q)
        print("   testo:", re.sub(r"\s+", " ", page.locator("body").inner_text(timeout=8000))[:900])
        if any(q.startswith(("403", "429")) and "avail" in q for q in risposte):
            raise Bloccato("la ricerca voli risponde 403/429")
        controlla(page)
        raise
    finally:
        if nel_carrello:
            svuota(page)


def svuota(page):
    """Toglie il volo dal carrello, cosi' il posto torna subito in vendita."""
    try:
        page.goto("https://www.easyjet.com/it/buy/flights", wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(5000)
        for nome in (r"(rimuovi|elimina).*(volo|carrello)|^elimina", r"S.,? elimina volo"):
            b = page.locator("button:visible").filter(has_text=re.compile(nome, re.I)).first
            if not b.count():
                b = page.get_by_role("button", name=re.compile(nome, re.I)).first
            b.click(timeout=8000)
            page.wait_for_timeout(2500)
        print("   carrello svuotato")
    except Exception as e:
        print("   carrello non svuotato a mano, scade da solo:", str(e).splitlines()[0][:90])


def nel_foglio(letti):
    import gspread
    from google.oauth2.service_account import Credentials
    creds = Credentials.from_service_account_info(json.loads(os.environ["GOOGLE_CREDENTIALS_JSON"]),
                                                  scopes=["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"])
    foglio = gspread.authorize(creds).open("Monitoraggio_Aeroitalia_QSR")
    tab = [["Data_Volo", "Mese", "Rotta", "STD", "Capacity", "Occupati", "Liberi", "LF_%", "Lettura_finale", "Storico", "Ultimo_Aggiornamento"]]
    for k in sorted(letti):
        x = letti[k]
        d, rotta = k.split("|")
        occ = x["l"][-1][1]
        tab.append([d, d[:7], rotta, x["std"], x["cap"], occ, x["cap"] - occ, round(occ / x["cap"] * 100, 1),
                    "si" if "fine" in x["momenti"] else "", " → ".join(str(q[1]) for q in x["l"]), x["l"][-1][0]])
    try:
        ws = foglio.worksheet(SCHEDA)
    except gspread.WorksheetNotFound:
        ws = foglio.add_worksheet(SCHEDA, rows=len(tab) + 300, cols=len(tab[0]))
    if ws.row_count < len(tab):
        ws.resize(rows=len(tab) + 300)
    ws.update(range_name="A1", values=tab)


def main(path):
    from playwright.sync_api import sync_playwright
    prova = os.environ.get("PROVA", "").strip()
    try:
        with open(path, encoding="utf-8") as fh:
            letti = json.load(fh)["voli"]
    except (OSError, ValueError, KeyError):
        letti = {}
    adesso = datetime.now(ROMA)
    if prova:
        rotta, d = prova.split(":")
        coda = [(f"{d}|{rotta}", *rotta.split("-"), d, "", "prova")]
    else:
        with urllib.request.urlopen(ORARI, timeout=30) as r:
            coda = da_leggere(json.load(r)["voli"], letti, adesso)
    print(f"[INFO] voli da leggere: {len(coda)}")
    fatti = 0
    if coda:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            for k, da, a, d, std, m in coda:
                ctx = browser.new_context(locale="it-IT", timezone_id="Europe/Rome", viewport={"width": 1366, "height": 900})
                try:
                    cap, occ = leggi_volo(ctx.new_page(), da, a, d)
                    print(f"[OK] {k} ({m}): {occ} occupati su {cap}")
                    if not prova:
                        x = letti.setdefault(k, {"cap": cap, "std": std, "momenti": [], "l": []})
                        x["cap"], x["std"] = cap, std
                        x["momenti"].append(m)
                        x["l"].append([datetime.now(ROMA).strftime("%Y-%m-%d %H:%M"), occ])
                        fatti += 1
                except Bloccato as e:
                    print(f"[BLOCCO] easyJet non fa passare questo computer: {e}. Mi fermo.")
                    break
                except Exception as e:
                    print(f"[ERRORE] {k}: {str(e).splitlines()[0][:200]}")
                finally:
                    ctx.close()
                time.sleep(12)
            browser.close()
    if fatti:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"aggiornato": datetime.now(ROMA).strftime("%Y-%m-%d %H:%M"), "voli": letti}, fh, separators=(",", ":"))
        try:
            nel_foglio(letti)
        except Exception as e:
            print(f"[AVVISO] foglio non aggiornato: {e}")
    with open(os.environ.get("GITHUB_OUTPUT", os.devnull), "a", encoding="utf-8") as fh:
        fh.write(f"nuovi={fatti}\n")


if __name__ == "__main__":
    main(sys.argv[1])
