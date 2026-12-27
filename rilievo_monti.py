"""Rilievo (Terrarium/Tilezen, dati aperti) e satellite (Sentinel-2 cloudless 2016, EOX, CC BY 4.0) dei monti
dietro ai 12 aeroporti della scheda volo. Una volta sola: serve a disegnare gli sfondi."""
import math, os, time, urllib.request
from concurrent.futures import ThreadPoolExecutor
A = {'QSR':(40.62,14.91,18),'TRN':(45.20,7.65,285),'MXP':(45.63,8.72,318),'BGY':(45.67,9.70,8),'GOA':(44.41,8.84,350),'TRS':(45.83,13.47,25),
     'TIA':(41.41,19.72,88),'BSL':(47.59,7.53,60),'ORY':(48.73,2.36,20),'LGW':(51.15,-.19,185),'BUD':(47.44,19.26,300),'WMI':(52.45,20.65,200)}
DEM = 'https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png'
SAT = 'https://tiles.maps.eox.at/wmts/1.0.0/s2cloudless_3857/default/g/{z}/{y}/{x}.jpg'
def tile(la, lo, z):
    n = 2**z; return int((lo+180)/360*n), int((1-math.asinh(math.tan(math.radians(la)))/math.pi)/2*n)
def punto(la, lo, b, d):
    b = math.radians(b); return la+d*math.cos(b)/111.2, lo+d*math.sin(b)/111.2/math.cos(math.radians(la))
L = set()
for k, (la, lo, vb) in A.items():
    for z, d0, d1, p in ((12, 0, 34, 1.5), (10, 24, 150, 5)):
        d = d0
        while d <= d1:
            for g in range(-24, 25, 2):
                x, y = tile(*punto(la, lo, vb+g, d), z); L.add(('dem', z, x, y)); L.add(('sat', z, x, y))
            d += p
def giu(t):
    c, z, x, y = t; u = (DEM if c == 'dem' else SAT).format(z=z, x=x, y=y); f = f'fuori/{c}/{z}/{x}-{y}.' + ('png' if c == 'dem' else 'jpg')
    for i in range(4):
        try:
            b = urllib.request.urlopen(urllib.request.Request(u, headers={'User-Agent': 'InfoVoli/1.0 (flysalerno.net)'}), timeout=30).read()
            os.makedirs(os.path.dirname(f), exist_ok=True); open(f, 'wb').write(b); return 1
        except Exception as e:
            time.sleep(1+2*i); er = e
    print('manca', u, er); return 0
with ThreadPoolExecutor(6) as p: r = list(p.map(giu, sorted(L)))
print(len(L), 'tasselli,', sum(r), 'presi')
