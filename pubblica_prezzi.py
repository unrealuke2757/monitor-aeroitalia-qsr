"""Mette in prezzi.json i prezzi volo per volo di easyJet e Wizz (dalle schede del foglio), per la
pagina statistiche dell'area riservata del sito. Non interroga le compagnie: legge solo il foglio.
Uso: python pubblica_prezzi.py out/prezzi.json  (se il file esiste, ne conserva l'andamento giorno per giorno)."""
import json
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

SCHEDE = {"easyJet": "EasyJet_Prezzi_QSR", "WizzAir": "WizzAir_Prezzi_QSR"}


def num(s):
    try:
        v = float(str(s).replace(",", "."))
        return v if v > 0 else None
    except ValueError:
        return None


def voli_da_righe(compagnia, righe):
    """Righe: Rotta, Data, Giorno, Ora, Valuta|Volo, Prezzo_oggi, Prezzo_iniziale, Diff, Ultimo_cambio, Storico, Primo."""
    out = []
    for r in righe[1:]:
        if len(r) < 11 or not r[0] or not r[1] or "WSW" in r[0]:  # WSW = "Varsavia, tutti gli scali": doppione di WMI
            continue
        valuta = r[4] if compagnia == "WizzAir" else "EUR"
        out.append({"c": compagnia, "rt": r[0], "d": r[1], "t": r[3], "v": valuta or "EUR",
                    "p": num(r[5]), "p0": num(r[6]), "agg": r[8], "primo": r[10]})
    return out


def andamento(vecchio, voli, giorno):
    """Prezzo medio in euro per compagnia e rotta, un punto al giorno (l'ultimo giro del giorno vince)."""
    serie = dict(vecchio or {})
    somme = {}
    for f in voli:
        if f["p"] and f["v"] == "EUR":
            somme.setdefault(f"{f['c']}|{f['rt']}", []).append(f["p"])
    for k, v in somme.items():
        punti = [x for x in serie.get(k, []) if x[0] != giorno]
        punti.append([giorno, round(sum(v) / len(v), 2), len(v)])
        serie[k] = punti[-400:]
    return serie


def main(path):
    import gspread
    from google.oauth2.service_account import Credentials

    creds = Credentials.from_service_account_info(
        json.loads(os.environ["GOOGLE_CREDENTIALS_JSON"]),
        scopes=["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"])
    foglio = gspread.authorize(creds).open("Monitoraggio_Aeroitalia_QSR")
    voli = []
    for compagnia, scheda in SCHEDE.items():
        try:
            righe = foglio.worksheet(scheda).get_all_values()
        except gspread.WorksheetNotFound:
            print(f"[INFO] scheda {scheda} non ancora presente")
            continue
        nuovi = voli_da_righe(compagnia, righe)
        print(f"[OK] {compagnia}: {len(nuovi)} voli")
        voli += nuovi
    if not voli:
        sys.exit("[ERRORE] nessun prezzo letto: il file pubblicato resta quello di prima")
    try:
        with open(path, encoding="utf-8") as fh:
            vecchio = json.load(fh).get("serie")
    except (OSError, ValueError):
        vecchio = None
    ora = datetime.now(ZoneInfo("Europe/Rome")).strftime("%Y-%m-%d %H:%M")
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"aggiornato": ora, "voli": voli, "serie": andamento(vecchio, voli, ora[:10])},
                  fh, ensure_ascii=False, separators=(",", ":"))


if __name__ == "__main__":
    main(sys.argv[1])
