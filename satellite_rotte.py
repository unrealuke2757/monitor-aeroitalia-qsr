"""Una volta sola: immagini satellitari lungo le rotte di Salerno, per la vista in 3D di Info voli.
Fonte: Sentinel-2 cloudless 2016 di EOX IT Services GmbH, CC BY 4.0 (contiene dati Copernicus Sentinel 2016 e 2017).
Scrive <uscita>/{z}/{x}/{y}.webp (tasselli da 512 punti: ognuno unisce i quattro dello zoom successivo)."""
import io
import math
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import requests
from PIL import Image, ImageFilter

URL = "https://tiles.maps.eox.at/wmts/1.0.0/s2cloudless_3857/default/g/{z}/{y}/{x}.jpg"
QSR = (40.62, 14.91)
METE = {"MXP": (45.63, 8.72), "TRN": (45.20, 7.65), "GOA": (44.41, 8.84), "TRS": (45.83, 13.47), "BGY": (45.67, 9.70),
        "ORY": (48.73, 2.36), "BSL": (47.59, 7.53), "LGW": (51.15, -0.19), "TIA": (41.41, 19.72), "BUD": (47.44, 19.26), "WMI": (52.45, 20.65)}
SES = requests.Session()


def tx(la, lo, z):
    n = 2 ** z
    r = math.radians(la)
    return (lo + 180) / 360 * n, (1 - math.log(math.tan(r) + 1 / math.cos(r)) / math.pi) / 2 * n


def km(a, b):
    p = math.radians((a[0] + b[0]) / 2)
    return math.hypot((a[0] - b[0]) * 111.2, (a[1] - b[1]) * 111.2 * math.cos(p))


def corridoio(z, raggio, estremi):
    """Tasselli dello zoom z entro 'raggio' km da una rotta, piu' larghi attorno agli aeroporti."""
    S = set()

    def cerchio(la, lo, r):
        d1, d2 = r / 111.2, r / 111.2 / math.cos(math.radians(la))
        x0, y0 = tx(la + d1, lo - d2, z)
        x1, y1 = tx(la - d1, lo + d2, z)
        for x in range(int(x0), int(x1) + 1):
            for y in range(int(y0), int(y1) + 1):
                S.add((x, y))

    for q in METE.values():
        n = int(km(QSR, q) / 5) + 1
        for i in range(n + 1):
            cerchio(QSR[0] + (q[0] - QSR[0]) * i / n, QSR[1] + (q[1] - QSR[1]) * i / n, raggio)
        cerchio(*q, estremi)
    cerchio(*QSR, estremi)
    return S


def tutto(z, la0, lo0, la1, lo1):
    x0, y0 = tx(la1, lo0, z)
    x1, y1 = tx(la0, lo1, z)
    return {(x, y) for x in range(int(x0), int(x1) + 1) for y in range(int(y0), int(y1) + 1)}


def piano():
    P = {z: tutto(z, 33, -13, 59, 33) for z in (3, 4, 5, 6)}
    P[7] = tutto(7, 36, -6, 55, 27)
    P[8] = corridoio(8, 70, 90)
    P[9] = corridoio(9, 40, 55)
    P[10] = corridoio(10, 24, 38)
    P[11] = corridoio(11, 9, 22)
    return P


def prendi(z, x, y):
    for t in range(4):
        try:
            r = SES.get(URL.format(z=z, x=x, y=y), timeout=30, headers={"user-agent": "InfoVoli (flysalerno.net), una volta sola"})
            if r.status_code == 200:
                return Image.open(io.BytesIO(r.content)).convert("RGB")
        except (requests.RequestException, OSError):
            pass
        time.sleep(1 + 2 * t)
    raise RuntimeError(f"tassello {z}/{x}/{y} non letto")


def colore(im):
    """Mare di un solo blu (nell'originale cambia di colpo lontano dalla costa) e terra piu' luminosa."""
    a = np.asarray(im).astype(np.float32)
    r, g, b = a[..., 0], a[..., 1], a[..., 2]
    mare = np.clip((b - np.maximum(r, g * .92) - 4) / 9, 0, 1) * np.clip((118 - (r + g + b) / 3) / 30, 0, 1)
    # le ombre dei monti sono macchie piccole: resta mare solo dove lo e' anche tutt'intorno
    largo = np.asarray(Image.fromarray((mare * 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(9))).astype(np.float32) / 255
    mare = mare * np.clip((largo - .38) / .2, 0, 1)
    m = np.asarray(Image.fromarray((mare * 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(1.6))).astype(np.float32)[..., None] / 255
    t = 255 * np.power(np.clip(a / 255, 0, 1), .80) * 1.04
    t = t + (t - t.mean(2, keepdims=True)) * .12
    blu = np.array([19., 55., 95.])
    return Image.fromarray(np.clip(t * (1 - m) + blu * m, 0, 255).astype(np.uint8))


def fai(a):
    z, x, y, uscita = a
    im = Image.new("RGB", (512, 512))
    for i in (0, 1):
        for j in (0, 1):
            im.paste(prendi(z + 1, 2 * x + i, 2 * y + j), (256 * i, 256 * j))
    p = f"{uscita}/{z}/{x}"
    os.makedirs(p, exist_ok=True)
    colore(im).save(f"{p}/{y}.webp", quality=38 if z > 8 else 60, method=6)
    return os.path.getsize(f"{p}/{y}.webp")


if __name__ == "__main__":
    P = piano()
    # tutto insieme sotto i 50 MB: oltre, la rete di distribuzione non lo accetta
    L = [(z, x, y, sys.argv[1]) for z in sorted(P) for x, y in sorted(P[z])]
    print({z: len(v) for z, v in P.items()}, len(L))
    if len(sys.argv) > 2:
        sys.exit()
    with ThreadPoolExecutor(8) as ex:
        tot = 0
        for i, n in enumerate(ex.map(fai, L)):
            tot += n
            if i % 200 == 0:
                print(i, round(tot / 1e6, 1), "MB", flush=True)
    print("fatto", round(tot / 1e6, 1), "MB")
