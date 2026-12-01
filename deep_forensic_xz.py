import json
import os
import sys
import traceback
from datetime import datetime
from zoneinfo import ZoneInfo

import gspread
import requests
from google.oauth2.service_account import Credentials
from requests.adapters import HTTPAdapter

ROME_TZ = ZoneInfo("Europe/Rome")
SUB_KEY = "67d318c9d50e453f93860a7600bcb910"
BASE_DOTREZ = "https://aeroitalia-gateway.azure-api.net/dotrezprod/api"
BASE_MOBILE = "https://aeroitalia-gateway.azure-api.net/mobileappprod-api/api"
ANON_TOKEN_URL = f"{BASE_MOBILE}/user/v1/website/anonymousToken"

SHEET_NAME = "Monitoraggio_Aeroitalia_QSR"
TRACE_TAB = "Tracce_Caricamento_XZ"

INTERLINE_HUBS = {
    "DOH", "AUH", "ATL", "BOS", "DTW", "JFK", "MSP",
}


def log(msg):
    print(msg, flush=True)


def make_session(token=None):
    sess = requests.Session()
    adapter = HTTPAdapter(pool_connections=15, pool_maxsize=15, max_retries=1)
    sess.mount("https://", adapter)
    headers = {
        "ocp-apim-subscription-key": SUB_KEY,
        "content-type": "application/json",
        "accept": "*/*",
        "user-agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "origin": "https://www.aeroitalia.com",
        "referer": "https://www.aeroitalia.com/",
    }
    if token:
        headers["authorization"] = token
    sess.headers.update(headers)
    return sess


def get_token(sess):
    for path in ("/nsk/v1/token", "/nsk/v2/token"):
        r = sess.post(f"{BASE_DOTREZ}{path}", json={}, timeout=20)
        if r.status_code in (200, 201):
            d = r.json()
            tok = d.get("data", {}).get("token") or d.get("token")
            if tok:
                return tok

    r_anon = sess.post(ANON_TOKEN_URL, json={}, timeout=20)
    if r_anon.ok:
        d = r_anon.json()
        for k in ("dotrezToken", "nskToken", "accessToken", "token"):
            val = d.get(k) or (
                d.get("data", {}).get(k)
                if isinstance(d.get("data"), dict)
                else None
            )
            if val:
                return val
    raise RuntimeError("Token DotRez non ottenuto.")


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


def step1_audit_residual_configured_markets(sess):
    """Estrae tutte le rotte inActive=True che conservano parametri XZ."""
    log("=== 1. AUDIT TRACCE RESIDUE IN TABELLA MARKETS (PARAMETRI XZ) ===")
    r = sess.get(f"{BASE_DOTREZ}/nsk/v2/resources/markets", timeout=15)
    configured_drafts = []
    if r.status_code != 200:
        log(f"[WARN] markets HTTP {r.status_code}")
        return configured_drafts

    raw = r.json()
    items = raw.get("data") if isinstance(raw, dict) else raw
    for it in items or []:
        if not isinstance(it, dict):
            continue
        o = str(it.get("locationCode") or "").upper()
        d = str(it.get("travelLocationCode") or "").upper()
        if len(o) != 3 or len(d) != 3:
            continue
        if o in INTERLINE_HUBS or d in INTERLINE_HUBS:
            continue
        if it.get("inActive") is not True:
            continue

        eci_from = int(it.get("earliestCheckInFrom") or 0)
        eci_to = int(it.get("earliestCheckInTo") or 0)
        lci_from = int(it.get("latestCheckInFrom") or 0)
        lci_to = int(it.get("latestCheckInTo") or 0)
        tax_flag = int(it.get("includesTaxesAndFees") or 0)

        # Se almeno uno dei parametri check-in/tasse e' valorizzato,
        # la rotta e' stata configurata manualmente prima di essere disattivata
        if any(v != 0 for v in (eci_from, eci_to, lci_from, lci_to, tax_flag)):
            sig = f"ECI={eci_from}/{eci_to} | LCI={lci_from}/{lci_to} | Tax={tax_flag}"
            configured_drafts.append([f"{o}-{d}", o, d, sig])
            log(f"   [TRACCIA DB] {o}-{d} -> {sig}")

    configured_drafts.sort(key=lambda x: x[0])
    log(f"Totale rotte disattivate con parametri residui: {len(configured_drafts)}")
    return configured_drafts


def step2_wayback_october_2026_urls():
    """Interroga Wayback Machine CDX per gli URL aeroitalia.com di Ott-Nov 2026."""
    log("\n=== 2. ARCHIVIO STORICO URL AEROITALIA.COM (OTT - NOV 2026) ===")
    cdx_url = "https://web.archive.org/cdx/search/cdx"
    params = {
        "url": "aeroitalia.com/*",
        "output": "json",
        "from": "20261001",
        "to": "20261130",
        "fl": "timestamp,original,statuscode,mimetype",
        "collapse": "urlkey",
        "limit": "500",
    }
    archived_rows = []
    try:
        r = requests.get(cdx_url, params=params, timeout=20)
        log(f"   [WAYBACK CDX] HTTP {r.status_code}")
        if r.status_code == 200:
            rows = r.json()
            for row in rows[1:]:
                if len(row) < 4:
                    continue
                ts, orig_url, st_code, mime = row[0], row[1], row[2], row[3]
                if any(
                    ext in orig_url.lower()
                    for ext in (".png", ".jpg", ".svg", ".css", ".woff", ".ico")
                ):
                    continue
                dt_fmt = f"{ts[:4]}-{ts[4:6]}-{ts[6:8]} {ts[8:10]}:{ts[10:12]}"
                archived_rows.append([dt_fmt, st_code, orig_url[:140]])
                if any(
                    kw in orig_url.lower()
                    for kw in (
                        "salerno", "qsr", "madrid", "praga", "prague",
                        "londra", "london", "stansted", "atene", "voli",
                        "destin", "route", "sitemap",
                    )
                ):
                    log(f"   [ARCHIVE HIT] {dt_fmt} ({st_code}) -> {orig_url}")
    except Exception as e:
        log(f"   [WARN wayback] {e}")

    log(f"Totale URL archiviati Ott-Nov 2026: {len(archived_rows)}")
    return archived_rows


def step3_inspect_searchmask_structure(sess):
    """Analizza le chiavi radice e i MAC (Multi-Airport City) di searchMask."""
    log("\n=== 3. STRUTTURA INTERNA SEARCHMASK (MAC & METADATI) ===")
    url = f"{BASE_MOBILE}/ClientConfigurations/v2/searchMask"
    r = sess.post(url, json={}, timeout=15)
    meta_rows = []
    if r.status_code != 200:
        return meta_rows

    raw = r.json()
    data = raw.get("data") if isinstance(raw, dict) else raw
    if isinstance(data, dict):
        log(f"   Chiavi radice searchMask: {list(data.keys())}")
        for k, v in data.items():
            if isinstance(v, list):
                log(f"   - {k}: lista di {len(v)} elementi")
                meta_rows.append([k, f"Lista ({len(v)} item)", str(v[:2])[:140]])
            else:
                meta_rows.append([k, type(v).__name__, str(v)[:140]])
    return meta_rows


def write_traces_sheet(
    spreadsheet, ts_str, configured_drafts, archived_rows, meta_rows
):
    if spreadsheet is None:
        log("[INFO] GOOGLE_CREDENTIALS_JSON non impostato.")
        return

    try:
        ws = spreadsheet.worksheet(TRACE_TAB)
    except gspread.WorksheetNotFound:
        ws = spreadsheet.add_worksheet(title=TRACE_TAB, rows=1200, cols=5)

    def pad(row):
        r = list(row)
        while len(r) < 5:
            r.append("")
        return r[:5]

    qsr_drafts = [r for r in configured_drafts if "QSR" in (r[1], r[2])]
    qsr_arch = [
        r for r in archived_rows
        if "salerno" in r[2].lower() or "qsr" in r[2].lower()
    ]

    mat = [
        pad([f"1. QSR - TRACCE CARICAMENTO & ARCHIVIO ({ts_str})"]),
        pad(["Fonte", "Elemento", "Dettaglio_1", "Dettaglio_2"]),
    ]
    for qd in qsr_drafts:
        mat.append(pad(["DB_Market_Disattivato", qd[0], qd[3], ""]))
    for qa in qsr_arch:
        mat.append(pad(["Archivio_Web_2026", qa[0], qa[2], qa[1]]))
    if not qsr_drafts and not qsr_arch:
        mat.append(
            pad(["Nessuna bozza QSR disattivata in DB", "Solo 18 attive note", "-", "-"])
        )

    mat.extend([pad([]), pad(["2. ROTTE DISATTIVATE IN DB CON PARAMETRI CHECK-IN/TASSE RESIDUI"])])
    mat.append(pad(["Rotta", "Origine", "Destinazione", "Parametri_Residui_XZ"]))
    for cd in (configured_drafts or [["Nessuna rotta disattivata con parametri", "-", "-", "-"]]):
        mat.append(pad(cd))

    mat.extend([pad([]), pad(["3. URL STORICI AEROITALIA.COM ARCHIVIATI (OTT - NOV 2026)"])])
    mat.append(pad(["Timestamp_Archivio", "HTTP_Status", "URL_Originale"]))
    for ar in (archived_rows or [["Nessun snapshot Wayback trovato", "-", "-"]]):
        mat.append(pad(ar))

    mat.extend([pad([]), pad(["4. STRUTTURA INTERNA SEARCHMASK (51 KB)"])])
    mat.append(pad(["Chiave", "Tipo", "Campione"]))
    for mr in (meta_rows or [["Nessun dato", "-", "-"]]):
        mat.append(pad(mr))

    ws.clear()
    if len(mat) > ws.row_count:
        ws.add_rows(len(mat) - ws.row_count + 50)
    ws.update(
        values=mat,
        range_name=f"A1:E{len(mat)}",
        value_input_option="USER_ENTERED",
    )
    log(f"[OK] Scritta indagine completa nella scheda '{TRACE_TAB}'.")


def main():
    ts_str = datetime.now(ROME_TZ).strftime("%Y-%m-%d %H:%M")
    sess = make_session()
    token = get_token(sess)
    sess.headers.update({"authorization": token})
    log(f"[OK] Token ottenuto ({ts_str})\n")

    spreadsheet = get_spreadsheet()
    configured_drafts = step1_audit_residual_configured_markets(sess)
    archived_rows = step2_wayback_october_2026_urls()
    meta_rows = step3_inspect_searchmask_structure(sess)

    write_traces_sheet(
        spreadsheet,
        ts_str,
        configured_drafts,
        archived_rows,
        meta_rows,
    )


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc(file=sys.stdout)
        sys.exit(1)
