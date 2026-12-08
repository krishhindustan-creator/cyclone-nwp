#!/usr/bin/env python3
"""
rsrw_global.py - global observations for the 'Global' tab of the RS/RW T-phi page (live, zoomable world map).

Every data set comes from the WMO GTS as received at NOAA's NWS Telecommunication Gateway (tgftp.nws.noaa.gov):
  radiosonde TEMP (parts A/B) and pilot balloon PILOT (parts A/B), land and ship  - text (FM-35/36/32/33) and BUFR
  SYNOP (FM-12), SHIP (FM-13), drifting buoy (FM-18)                               - text
  aircraft AMDAR (FM-42)                                                           - text, plus aircraft BUFR
  METAR                                                                            - hourly collective files
The gateway keeps each kind in files sn.0000 ... sn.0300 (rotating, at least the last 24 hours, updated every 5 minutes).
Each run reads only the files changed since the previous run, decodes them and merges the reports into one small
JSON file per synoptic hour and kind, which the web page draws itself (any zoom, any overlay).

Output (web page, folder global/):
  global/<YYYYMMDD_HH>Z/ua.json   upper air  {id: [lat, lon, src, {level: [dir, kt, z_m, T, Td]}]}  src: T=TEMP P=PILOT B=BUFR sounding
  global/<YYYYMMDD_HH>Z/sf.json   surface    {id: [lat, lon, src, p, t, td, wd, ws, ww, N, dp24, tx, tn, rr24, vis]}
                                             src: S=SYNOP, H=ship, Y=buoy, M=METAR
  global/<YYYYMMDD_HH>Z/ac.json   aircraft   {key: [lat, lon, level, dir, kt, T, p_hPa]}
  global/index.json, global/state.json, global/base.json (map outlines), global/stations.json (WMO positions)
"""
import concurrent.futures as cf, datetime as dt, io, json, math, os, re, time

TG = "https://tgftp.nws.noaa.gov/SL.us008001"
DIRS = {   # name -> (folder, kind)
    'temp':      (TG + '/DF.an/DC.vsndn/DS.raobf/', 'tac'),
    'tempship':  (TG + '/DF.an/DC.vsndn/DS.raobs/', 'tac'),
    'synop':     (TG + '/DF.an/DC.sflnd/DS.synop/', 'tac'),
    'ship':      (TG + '/DF.an/DC.sfmar/DS.ships/', 'tac'),
    'buoy':      (TG + '/DF.an/DC.sfmar/DS.dbuoy/', 'tac'),
    'amdar':     (TG + '/DF.an/DC.sluan/DS.amdar/', 'tac'),
    'airep':     (TG + '/DF.an/DC.sluan/DS.airep/', 'tac'),
    'bufr_th':   (TG + '/DF.bf/DC.vsndn/DS.raobf/RE.high/', 'bufr'),
    'bufr_tl':   (TG + '/DF.bf/DC.vsndn/DS.raobf/RE.low/', 'bufr'),
    'bufr_ts':   (TG + '/DF.bf/DC.vsndn/DS.raobs/', 'bufr'),
}
METAR_CYCLE = "https://tgftp.nws.noaa.gov/data/observations/metar/cycles/{:02d}Z.TXT"
AWC_STATIONS = "https://aviationweather.gov/data/cache/stations.cache.json.gz"
ISD_HISTORY = "https://www.ncei.noaa.gov/pub/data/noaa/isd-history.csv"
LEVELS = [925, 850, 700, 600, 500, 400, 300, 250, 200, 150, 100]
UA_LEVELS = [1000] + LEVELS
LOG = print
_S = None


def session():
    global _S
    if _S is None:
        import requests
        from requests.adapters import HTTPAdapter
        _S = requests.Session(); _S.headers.update({'User-Agent': 'rsrw-global-charts'})
        _S.mount('https://', HTTPAdapter(pool_connections=16, pool_maxsize=16, max_retries=2))
    return _S


def num(v):
    try:
        v = float(v); return v if math.isfinite(v) else None
    except Exception:
        return None


# ------------------------------------------------------------------ gateway folders: list and download new files
_MON = {m: i for i, m in enumerate(['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'], 1)}

def listing(url, now=None):
    """[(name, mtime_utc, bytes)] of the sn.* files in a gateway folder, from its 'ls-lt' file."""
    r = session().get(url + 'ls-lt', timeout=60); r.raise_for_status()
    now = now or dt.datetime.utcnow(); out = []
    for ln in r.text.splitlines():
        f = ln.split()
        if len(f) < 9 or not f[-1].startswith('sn.'): continue
        try:
            mo, d, x = _MON[f[5]], int(f[6]), f[7]
            if ':' in x:
                hh, mi = map(int, x.split(':')); t = dt.datetime(now.year, mo, d, hh, mi)
                if t > now + dt.timedelta(days=2): t = t.replace(year=now.year - 1)
            else:
                t = dt.datetime(int(x), mo, d)
            out.append((f[-1], t, int(f[4])))
        except Exception:
            continue
    return out

def fetch_new(state, now, first_hours=30, max_files=400, log=LOG):
    """Download the gateway files changed since the last run. Returns {name: [bytes, ...]}."""
    jobs = []
    for name, (url, kind) in DIRS.items():
        for u in [url]:
            try: files = listing(u, now)
            except Exception as e:
                log(f"  global: {name}: listing failed ({str(e)[:80]})"); continue
            last = state.get(u)
            limit = now - dt.timedelta(hours=14 if kind == 'bufr' else first_hours)    # BUFR soundings are large: last 14 h at most
            since = max(limit, (dt.datetime.fromisoformat(last) - dt.timedelta(minutes=10)) if last else limit)
            new = [(f, t) for f, t, n in files if t >= since and 0 < n < 30_000_000]
            if files: state[u] = max(t for _, t, _ in files).isoformat()
            jobs += [(name, u + f) for f, _ in sorted(new, key=lambda x: x[1])][-max_files:]
            log(f"  global: {name:9s} {u.split('SL.us008001/')[-1]:38s} {len(files):4d} files, {len(new):4d} new")
    out = {}
    def get(job):
        n, u = job
        try:
            r = session().get(u, timeout=90)
            return n, (r.content if r.status_code == 200 else b'')
        except Exception:
            return n, b''
    with cf.ThreadPoolExecutor(8) as ex:
        for n, b in ex.map(get, jobs):
            if b: out.setdefault(n, []).append(b)
    log(f"  global: downloaded {sum(len(v) for v in out.values())} files, "
        f"{sum(len(x) for v in out.values() for x in v) / 1e6:.1f} MB")
    return out


# ------------------------------------------------------------------ text bulletins
def bulletins(raw):
    """Split a gateway text file into WMO bulletins: [(TTAAii, CCCC, YYGGgg, text)]."""
    txt = raw.decode('latin-1', 'ignore').replace('\r', '')
    out = []
    for part in re.split(r'####\d+####|\x01|\x03', txt):
        m = re.search(r'^\s*([A-Z]{4}\d{2}) ([A-Z]{4}) (\d{6})[^\n]*\n', part, re.M)
        if m: out.append((m[1], m[2], m[3], part[m.end():]))
    return out

def reports(text, marker=None):
    """Reports of a bulletin, split at '='; a leading marker line (AAXX YYGGi / BBXX) is carried into each report."""
    body = re.sub(r'\s+', ' ', text)
    reps = [r.strip() for r in body.split('=') if r.strip()]
    if marker:
        head = None; out = []
        for r in reps:
            m = re.match(rf'({marker} \S+)\s+(.*)', r) if marker == 'AAXX' else re.match(rf'({marker})\s+(.*)', r)
            if m: head, r = m[1], m[2]
            if head: out.append(head + ' ' + r)
        return out
    return reps


def obs_time(day, hour, minute, ref):
    """datetime of an observation given day/hour/minute and a reference time (the bulletin is at most ~25 days old)."""
    for back in range(0, 3):
        y, mo = ref.year, ref.month - back
        while mo < 1: mo += 12; y -= 1
        try:
            t = dt.datetime(y, mo, day, hour, minute)
        except ValueError:
            continue
        if t <= ref + dt.timedelta(hours=3): return t
    return None


# ------------------------------------------------------------------ TEMP / PILOT (text)
STD_A = {'00': 1000, '92': 925, '85': 850, '70': 700, '50': 500, '40': 400, '30': 300, '25': 250, '20': 200,
         '15': 150, '10': 100}
ORDER = ['00', '92', '85', '70', '50', '40', '30', '25', '20', '15', '10']

def _height(code, hhh):
    if not hhh.isdigit(): return None
    h = int(hhh)
    if code == '00': return -(h - 500) if h >= 500 else h
    if code == '92': return h
    if code == '85': return 1000 + h
    if code == '70': return (3000 + h) if h < 500 else (2000 + h)
    if code in ('50', '40'): return h * 10
    if code == '30': return (h + 1000) * 10 if h < 300 else h * 10
    if code == '25': return (h + 1000) * 10 if h < 500 else h * 10
    return (h + 1000) * 10                                       # 200, 150, 100

def _temp(g):
    """TTTaDD -> (T, Td)"""
    if len(g) != 5 or not g[:3].isdigit(): return None, None
    t = int(g[:2]) + int(g[2]) / 10
    if int(g[2]) % 2: t = -t
    dd = g[3:]
    if not dd.isdigit(): return t, None
    d = int(dd); dep = d / 10 if d <= 50 else (d - 50 if d >= 56 else None)
    return t, (round(t - dep, 1) if dep is not None else None)

def _wind(g, knots):
    """dddff -> (dir, kt)"""
    if len(g) != 5 or not g.isdigit(): return None, None
    ddd, ff = int(g[:3]), int(g[3:])
    sp = ff + (ddd % 5) * 100; dr = ddd - ddd % 5
    if dr > 360: return None, None
    kt = sp if knots else sp * 1.94384
    return dr % 360, round(kt)

def decode_ttaa(rep):
    """FM-35/36 TEMP part A. Returns (id, lat, lon, time_parts, {level: [dir, kt, z, T, Td]}) or None."""
    tk = rep.split()
    if len(tk) < 4 or tk[0] not in ('TTAA', 'UUAA', 'IIAA', 'XXAA'): return None
    yy, gg, idw = tk[1][:2], tk[1][2:4], tk[1][4]
    if not (yy.isdigit() and gg.isdigit()): return None
    day = int(yy); knots = day > 50; day = day - 50 if knots else day
    i = 2; lat = lon = None
    if tk[0] == 'TTAA':
        sid = tk[2]; i = 3
        if not re.fullmatch(r'\d{5}', sid): return None
    else:                                                          # ship / mobile: call sign? then 99LaLaLa QcLoLoLoLo MMMULaULo
        sid = None
        j = 2
        if not tk[j].startswith('99'): sid = tk[j]; j += 1
        if len(tk) <= j + 2 or not re.fullmatch(r'99\d{3}', tk[j]) or not re.fullmatch(r'[1357]\d{4}', tk[j + 1]): return None
        la = int(tk[j][2:]) / 10; q = tk[j + 1][0]; lo = int(tk[j + 1][1:]) / 10
        lat = la if q in '17' else -la; lon = lo if q in '13' else -lo
        sid = sid or f"S{lat:+.1f}{lon:+.1f}"; i = j + 3
    if 'NIL' in tk[i:i + 2]: return None
    last_wind = {'1': '10', '2': '20', '3': '30', '4': '40', '5': '50', '6': '60', '7': '70', '8': '85', '0': '00'}.get(idw)
    winds_on = last_wind is not None
    lev = {}; sfc = None
    while i < len(tk):
        g = tk[i]
        if len(g) != 5: i += 1; continue
        code = g[:2]
        if code in ('88', '77', '66', '31', '51', '21'): break
        if code == '99':                                           # surface
            p = g[2:]
            if p.isdigit():
                p = int(p); sfc = p + 1000 if p < 100 else p
            i += 3 if winds_on else 2
            continue
        if code not in STD_A: break
        L = STD_A[code]; z = _height(code, g[2:])
        t, td = _temp(tk[i + 1]) if i + 1 < len(tk) else (None, None)
        has_w = winds_on and ORDER.index(code) <= ORDER.index(last_wind)
        d, k = _wind(tk[i + 2], knots) if has_w and i + 2 < len(tk) else (None, None)
        i += 3 if has_w else 2
        if sfc is not None and L > sfc: continue                   # below ground
        if z is None and t is None and k is None: continue
        lev[L] = [d, k, z, t, td]
    return sid, lat, lon, (day, int(gg), 0), lev

def decode_ppbb(rep):
    """FM-32 PILOT part B (winds at heights): groups 9tnu1u2u3 (units of 300 m; '1' = 500 m) each followed by
    one dddff group per height. Returns (id, time_parts, [(height_m, dir, kt)])"""
    tk = rep.split()
    if len(tk) < 4 or tk[0] != 'PPBB': return None
    yy, gg = tk[1][:2], tk[1][2:4]
    if not (yy.isdigit() and gg.isdigit()): return None
    day = int(yy); knots = day > 50; day = day - 50 if knots else day
    sid = tk[2]
    if not re.fullmatch(r'\d{5}', sid) or 'NIL' in tk[3:4]: return None
    out = []; i = 3
    while i < len(tk):
        g = tk[i]
        if g in ('21212', '31313', '41414') or len(g) != 5 or g[0] not in '19' or not g[1].isdigit(): break
        unit = 300 if g[0] == '9' else 500; tens = int(g[1])
        hs = []
        for k, u in enumerate(g[2:]):
            if u.isdigit(): hs.append((tens * 10 + int(u)) * unit)
            elif u == '/' and k == 0 and tens == 0 and any(c.isdigit() for c in g[3:]): hs.append(0)   # surface
        for k, h in enumerate(hs):
            if i + 1 + k >= len(tk): break
            d, kt = _wind(tk[i + 1 + k], knots)
            if kt is not None: out.append((h, d, kt))
        i += 1 + len(hs)
    return sid, (day, int(gg), 0), out

def decode_ppaa(rep):
    """FM-32 PILOT part A (winds at standard levels): 44nP1P1 / 55nP1P1 then n dddff groups."""
    tk = rep.split()
    if len(tk) < 4 or tk[0] != 'PPAA': return None
    yy, gg = tk[1][:2], tk[1][2:4]
    if not (yy.isdigit() and gg.isdigit()): return None
    day = int(yy); knots = day > 50; day = day - 50 if knots else day
    sid = tk[2]
    if not re.fullmatch(r'\d{5}', sid): return None
    lev = {}; i = 3
    while i < len(tk):
        m = re.fullmatch(r'(?:44|55)(\d)(\d\d)', tk[i])
        if not m: break
        n, p1 = int(m[1]), m[2]
        if p1 not in ORDER: break
        k0 = ORDER.index(p1)
        for k in range(n):
            if i + 1 + k >= len(tk) or k0 + k >= len(ORDER): break
            d, kt = _wind(tk[i + 1 + k], knots)
            if kt is not None: lev[STD_A[ORDER[k0 + k]]] = [d, kt, None, None, None]
        i += 1 + n
    return sid, (day, int(gg), 0), lev


# ------------------------------------------------------------------ SHIP / BUOY / AMDAR (text)
def decode_ship(rep, decode_synop):
    """FM-13 SHIP: 'BBXX D....  YYGGiw 99LaLaLa QcLoLoLoLo iRiXhVV Nddff ...' -> (id, lat, lon, time_parts, rec)"""
    tk = rep.split()
    if len(tk) < 7 or tk[0] != 'BBXX': return None
    sid, yg = tk[1], tk[2]
    if not re.fullmatch(r'\d{4}[\d/]', yg) or not re.fullmatch(r'99\d{3}', tk[3]) or not re.fullmatch(r'[1357]\d{4}', tk[4]):
        return None
    la = int(tk[3][2:]) / 10; q = tk[4][0]; lo = int(tk[4][1:]) / 10
    lat = la if q in '17' else -la; lon = lo if q in '13' else -lo
    idx, rec = decode_synop('AAXX ' + yg + ' 99999 ' + ' '.join(tk[5:]))
    if not rec: return None
    return sid, lat, lon, (int(yg[:2]), int(yg[2:4]), 0), rec

def decode_buoy(rep):
    """FM-18 BUOY: 'ZZYY A1bwnbnbnb YYMMJ GGggiw QcLaLaLaLaLa LoLoLoLoLoLo ... 111QdQx 0ddff 1snTTT 2snTdTdTd 3PoPoPoPo 4PPPP'"""
    tk = rep.split()
    if len(tk) < 6 or tk[0] != 'ZZYY': return None
    sid, ymj, gg = tk[1], tk[2], tk[3]
    if not (re.fullmatch(r'\d{5}', ymj) and re.fullmatch(r'\d{4}[\d/]', gg)): return None
    if not (re.fullmatch(r'[1357]\d{5}', tk[4]) and re.fullmatch(r'\d{6}', tk[5])): return None
    q = tk[4][0]; la = int(tk[4][1:]) / 1000; lo = int(tk[5]) / 1000
    lat = la if q in '17' else -la; lon = lo if q in '13' else -lo
    iw = gg[4]; rec = {}
    if '111' not in ' '.join(tk): return None
    try: k = next(j for j, g in enumerate(tk) if g.startswith('111') and len(g) == 5)
    except StopIteration: return None
    for g in tk[k + 1:]:
        if len(g) != 5 or g[0] not in '012345': break
        b = g[1:]
        if g[0] == '0' and b.isdigit():
            dd, ff = int(b[:2]), int(b[2:])
            if dd <= 36: rec['wd'] = dd * 10 % 360; rec['ws'] = round(ff if iw in '34' else ff * 1.94384)
        elif g[0] in '12' and b[0] in '01' and b[1:].isdigit():
            rec['t' if g[0] == '1' else 'td'] = (-1 if b[0] == '1' else 1) * int(b[1:]) / 10
        elif g[0] == '4' and b.isdigit():
            v = int(b) / 10; rec['p'] = round(v + 1000 if v < 500 else v, 1)
    if not rec: return None
    return sid, lat, lon, (int(ymj[:2]), int(gg[:2]), int(gg[2:4])), rec

_AMDAR = re.compile(r'(?:ASC|DES|LVR|LVW|UNS|///)\s+(\S+)\s+(\d{4})([NS])\s+(\d{5})([EW])\s+(\d{2})(\d{2})(\d{2})\s+'
                    r'([FA])(\d{3})\s+([MP]S)(\d{3})\s+(?:\S+\s+)?(\d{3})/(\d{3})')
_AIREP = re.compile(r'(?:ARP|ARS)\s+(\S+)\s+(\d{2})(\d{2})([NS])\s*(\d{3})(\d{2})([EW])\s+(\d{2})(\d{2})\s+F(\d{3})\b(.*?)'
                    r'([MP]S)(\d{2,3})\s+(\d{3})/(\d{2,3})(KT|KMH)?', re.S)

def fl_to_hpa(fl):
    """flight level (hundreds of feet, standard atmosphere) -> hPa"""
    h = fl * 30.48
    if h <= 11000: return 1013.25 * (1 - 2.25577e-5 * h) ** 5.25588
    return 226.32 * math.exp(-(h - 11000) / 6341.6)

def _dm(v, deg_digits):
    s = str(v).zfill(deg_digits + 2); return int(s[:deg_digits]) + int(s[deg_digits:]) / 60

def decode_amdar(text):
    """FM-42 AMDAR (and the AMDAR-style 'ARP' lines) -> [(lat, lon, (day, hh, mm), p_hPa, T, dir, kt, id)]"""
    out = []
    for m in _AMDAR.finditer(re.sub(r'\s+', ' ', text)):
        la = _dm(m[2], 2) * (1 if m[3] == 'N' else -1); lo = _dm(m[4], 3) * (1 if m[5] == 'E' else -1)
        fl = int(m[10]) if m[9] == 'F' else -int(m[10])
        t = int(m[12]) / 10 * (1 if m[11] == 'PS' else -1)
        d, f = int(m[13]), int(m[14])
        if d > 360 or f > 400 or fl < 0: continue
        out.append((round(la, 2), round(lo, 2), (int(m[6]), int(m[7]), int(m[8])), fl_to_hpa(fl), t, d % 360, f, m[1]))
    return out

def decode_airep(text, day):
    """AIREP 'ARP <id> ddmmNdddmmW hhmm Ffff ... MSnn ddd/ff KT' -> same tuples as decode_amdar"""
    out = []
    for m in _AIREP.finditer(re.sub(r'\s+', ' ', text)):
        if len(m[11]) > 80: continue
        la = (int(m[2]) + int(m[3]) / 60) * (1 if m[4] == 'N' else -1)
        lo = (int(m[5]) + int(m[6]) / 60) * (1 if m[7] == 'E' else -1)
        t = int(m[13]) * (1 if m[12] == 'PS' else -1); t = t / 10 if len(m[13]) == 3 else t
        d, f = int(m[14]), int(m[15])
        if m[16] == 'KMH': f = round(f / 1.852)
        if d > 360 or f > 400 or abs(la) > 90 or abs(lo) > 180: continue
        out.append((round(la, 2), round(lo, 2), (day, int(m[8]), int(m[9])), fl_to_hpa(int(m[10])), t, d % 360, f, m[1]))
    return out


# ------------------------------------------------------------------ BUFR (ecCodes)
def _ecc():
    try:
        import eccodes
    except ImportError:
        import subprocess, sys
        subprocess.run([sys.executable, '-m', 'pip', 'install', '-q', 'eccodes'], check=False)
        import eccodes
    return eccodes

def _arr(ec, h, key):
    try:
        v = ec.codes_get_array(h, key)
        return [None if (x is None or (isinstance(x, float) and (not math.isfinite(x) or abs(x) > 1e30)) or x == ec.CODES_MISSING_DOUBLE or x == ec.CODES_MISSING_LONG) else x for x in v]
    except Exception:
        return None

def bufr_messages(raw, log=LOG):
    """Yield decoded dicts from all BUFR messages in a gateway file."""
    ec = _ecc(); pos = 0; n = 0
    while True:
        i = raw.find(b'BUFR', pos)
        if i < 0: break
        try:
            ln = int.from_bytes(raw[i + 4:i + 7], 'big')
            msg = raw[i:i + ln] if 8 < ln < 5_000_000 else None
        except Exception:
            msg = None
        pos = i + 4
        if not msg or not msg.endswith(b'7777'): continue
        pos = i + ln
        h = None
        try:
            h = ec.codes_new_from_message(msg)
            ec.codes_set(h, 'skipExtraKeyAttributes', 1)
            ec.codes_set(h, 'unpack', 1)
            cat, nsub = ec.codes_get(h, 'dataCategory'), ec.codes_get(h, 'numberOfSubsets')
            keys = ('year', 'month', 'day', 'hour', 'minute', 'blockNumber', 'stationNumber', 'latitude', 'longitude',
                    'pressure', 'airTemperature', 'dewpointTemperature', 'nonCoordinateGeopotentialHeight', 'windDirection',
                    'windSpeed', 'pressureReducedToMeanSeaLevel', 'presentWeather', 'cloudCoverTotal', 'horizontalVisibility',
                    'flightLevel', 'height', 'heightOrAltitude', 'shipOrMobileLandStationIdentifier', 'nonCoordinatePressure',
                    'airTemperatureAt2M')
            per = cat == 2 and nsub > 1 and not ec.codes_get(h, 'compressedData')
            for sub in (range(1, nsub + 1) if per else [0]):
                d = {'cat': cat, 'nsub': 1 if per else nsub}
                for k in keys:
                    v = _arr(ec, h, f'/subsetNumber={sub}/{k}' if per else k)
                    if v is not None: d[k] = v
                n += 1
                yield d
        except Exception:
            continue
        finally:
            if h is not None:
                try: ec.codes_release(h)
                except Exception: pass

def _first(d, k):
    v = d.get(k); return v[0] if v else None

def _kt(ms): return None if ms is None else round(ms * 1.94384)
def _c(k): return None if k is None else round(k - 273.15, 1)


# ------------------------------------------------------------------ station positions (WMO index -> lat, lon)
def isd_world():
    """{wmo_id: (lat, lon)} for all WMO stations in NOAA's station list."""
    import csv
    r = session().get(ISD_HISTORY, timeout=120); r.raise_for_status()
    best = {}
    for row in csv.DictReader(io.StringIO(r.text)):
        u = row.get('USAF', '')
        if not re.fullmatch(r'\d{5}0', u) or u.startswith('99'): continue
        la, lo = num(row.get('LAT')), num(row.get('LON'))
        if la is None or lo is None or (la == 0 and lo == 0): continue
        idx, end = u[:5], row.get('END', '')
        if idx not in best or end > best[idx][0]: best[idx] = (end, round(la, 2), round(lo, 2))
    return {k: (v[1], v[2]) for k, v in best.items()}

def awc_stations():
    """{ICAO: (lat, lon)} for METAR stations (AWC station cache)."""
    import gzip
    r = session().get(AWC_STATIONS, timeout=120); r.raise_for_status()
    raw = r.content
    try: raw = gzip.decompress(raw)
    except Exception: pass
    out = {}
    for s in json.loads(raw):
        ic = s.get('icaoId'); la, lo = num(s.get('lat')), num(s.get('lon'))
        if ic and la is not None and lo is not None: out[ic] = (round(la, 3), round(lo, 3))
    return out


# ------------------------------------------------------------------ METAR (hourly collectives)
def metar_cycle(hour, when, pos, metar_decode, log=LOG):
    """{ICAO: rec} for the METARs of one synoptic hour from the gateway's hourly METAR collective."""
    r = session().get(METAR_CYCLE.format(hour), timeout=120)
    if r.status_code != 200: raise RuntimeError(f"METAR cycle {r.status_code}")
    out = {}; t0 = when
    blocks = re.split(r'\n(?=\d{4}/\d{2}/\d{2} \d{2}:\d{2}\n)', '\n' + r.text)
    for b in blocks:
        m = re.match(r'\s*(\d{4})/(\d{2})/(\d{2}) (\d{2}):(\d{2})\n(.*)', b, re.S)
        if not m: continue
        t = dt.datetime(int(m[1]), int(m[2]), int(m[3]), int(m[4]), int(m[5]))
        if not (-35 * 60 <= (t - t0).total_seconds() <= 10 * 60): continue
        raw = ' '.join(m[6].split())
        ic = raw.split()[0] if raw else ''
        if ic in ('METAR', 'SPECI'): ic = raw.split()[1]
        if ic not in pos: continue
        rec = metar_decode(raw)
        if not rec: continue
        if ic in out and abs((out[ic][1] - t0).total_seconds()) <= abs((t - t0).total_seconds()): continue
        out[ic] = (rec, t)
    res = {}
    for ic, (rec, t) in out.items():
        la, lo = pos[ic]; rec['lat'], rec['lon'] = la, lo; res[ic] = rec
    log(f"  global METAR {when:%Y-%m-%d %H} UTC: {len(res)} stations")
    return res

_WXM = [(r'\+TS(RA|SH|GR|GS)', 97), (r'TS(RA|SH|GR|GS)', 95), (r'TS', 17), (r'\+SHRA', 82), (r'SHRA', 80),
        (r'\+RA', 65), (r'-RA', 61), (r'RA', 63), (r'\+DZ', 55), (r'-DZ', 51), (r'DZ', 53), (r'\+SN', 75), (r'-SN', 71),
        (r'SHSN', 85), (r'SN', 73), (r'GR|GS', 89), (r'SQ', 18), (r'FC', 19), (r'(DS|SS)', 31), (r'(MI|BC|PR)FG', 11),
        (r'FZFG|FG', 45), (r'BR', 10), (r'DU|SA', 6), (r'HZ', 5), (r'FU', 4)]
_COV = {'SKC': 0, 'CLR': 0, 'NSC': 0, 'NCD': 0, 'FEW': 2, 'SCT': 4, 'BKN': 6, 'OVC': 8, 'VV': 9}

def metar_decode(raw):
    """Small METAR decoder: wind, temperature/dew point, QNH, weather, cloud."""
    raw = re.sub(r'(\d)\s+(KT|MPS|KMH)\b', r'\1\2', raw.replace('=', ' '))
    tk = raw.split()
    if tk and tk[0] in ('METAR', 'SPECI'): tk = tk[1:]
    if len(tk) < 3 or 'NIL' in tk[:4]: return None
    rec = {}
    for g in tk[2:]:
        if g in ('RMK', 'TEMPO', 'BECMG', 'NOSIG'): break
        m = re.fullmatch(r'(\d{3}|VRB)(\d{2,3})(?:G\d{2,3})?(KT|MPS|KMH)', g)
        if m:
            sp = int(m[2]); sp = sp * 1.94384 if m[3] == 'MPS' else (sp / 1.852 if m[3] == 'KMH' else sp)
            if m[1] != 'VRB': rec['wd'] = int(m[1]) % 360; rec['ws'] = round(sp)
            elif sp < 3: rec['wd'] = 0; rec['ws'] = 0
            continue
        m = re.fullmatch(r'(M?\d{2})/(M?\d{2})?', g)
        if m:
            rec['t'] = int(m[1].replace('M', '-'))
            if m[2]: rec['td'] = int(m[2].replace('M', '-'))
            continue
        m = re.fullmatch(r'Q(\d{4})', g)
        if m: rec['p'] = int(m[1]); continue
        m = re.fullmatch(r'A(\d{4})', g)
        if m: rec['p'] = round(int(m[1]) / 100 * 33.8639, 1); continue
        m = re.fullmatch(r'(FEW|SCT|BKN|OVC|VV)(\d{3}|///)\S*|(SKC|CLR|NSC|NCD)', g)
        if m: rec['N'] = max(rec.get('N', 0), _COV[m[1] or m[3]]); continue
        if g == 'CAVOK': rec['N'] = 0; rec['vis'] = 10; continue
        m = re.fullmatch(r'M?(\d{1,2})(?:/(\d))?SM', g)
        if m and 'vis' not in rec:
            v = int(m[1]) / (int(m[2]) if m[2] else 1); rec['vis'] = min(10, round(v * 1.609, 2)); continue
        if re.fullmatch(r'\d{4}', g) and 'vis' not in rec: rec['vis'] = round(int(g) / 1000, 2) if g != '9999' else 10; continue
        if 'ww' not in rec and re.fullmatch(r'[+-]?(VC)?(MI|BC|PR|DR|BL|SH|TS|FZ)?(DZ|RA|SN|SG|IC|PL|GR|GS|UP|BR|FG|FU|VA|DU|SA|HZ|PO|SQ|FC|SS|DS)+', g):
            if g.startswith('VC'): continue
            for pat, code in _WXM:
                if re.search(pat, g): rec['ww'] = code; break
    if 'wd' in rec and rec.get('ws') == 0: rec['wd'] = 0
    return rec or None


# ------------------------------------------------------------------ standard heights for pilot balloons
def std_heights(lat):
    """approximate height (m) of the standard levels at a latitude (tropical / mid-latitude / polar winter-ish)"""
    a = abs(lat)
    trop = {1000: 110, 925: 790, 850: 1500, 700: 3150, 600: 4400, 500: 5850, 400: 7550, 300: 9650, 250: 10900,
            200: 12400, 150: 14200, 100: 16600}
    mid = {1000: 110, 925: 760, 850: 1450, 700: 3000, 600: 4200, 500: 5560, 400: 7180, 300: 9160, 250: 10360,
           200: 11780, 150: 13610, 100: 16180}
    pol = {1000: 100, 925: 700, 850: 1350, 700: 2850, 600: 3980, 500: 5300, 400: 6880, 300: 8830, 250: 10050,
           200: 11500, 150: 13400, 100: 16000}
    if a <= 25: return trop
    if a >= 55: return pol
    f = (a - 25) / 30 if a < 40 else (a - 40) / 15
    lo, hi = (trop, mid) if a < 40 else (mid, pol)
    return {k: lo[k] + (hi[k] - lo[k]) * (f if a >= 40 else (a - 25) / 15) for k in trop}

def heights_to_levels(obs, lat):
    z = std_heights(lat); out = {}
    obs = sorted(o for o in obs if o[2] is not None)
    if not obs: return out
    H = [o[0] for o in obs]
    for L in UA_LEVELS:
        zz = z[L]
        if zz < H[0] - 150 or zz > H[-1] + 150: continue
        j = min(range(len(H)), key=lambda k: abs(H[k] - zz))
        if abs(H[j] - zz) > 600: continue
        out[L] = [obs[j][1], obs[j][2], None, None, None]
    return out


# ------------------------------------------------------------------ slot helpers
def slot_of(t, step=3, tol_min=90):
    """nearest synoptic slot (every `step` hours) within tol_min minutes, as 'YYYYMMDD_HH'"""
    if t is None: return None
    base = t.replace(minute=0, second=0, microsecond=0)
    h = int(round((t.hour + t.minute / 60) / step) * step)
    s = base.replace(hour=0) + dt.timedelta(hours=h)
    if abs((t - s).total_seconds()) > tol_min * 60: return None
    return s.strftime('%Y%m%d_%H')


def ua_level_for_pressure(p):
    tol = {1000: 25, 925: 25, 850: 30, 700: 35, 600: 35, 500: 35, 400: 30, 300: 25, 250: 20, 200: 20, 150: 15, 100: 10}
    best = min(UA_LEVELS, key=lambda L: abs(L - p))
    return best if abs(best - p) <= tol[best] else None


# ------------------------------------------------------------------ decode everything into slot buckets
def decode_all(files, now, decode_synop, wmo_pos, log=LOG):
    """files: {source_name: [bytes]} -> {slot: {'ua': {...}, 'sf': {...}, 'ac': {...}}}"""
    B = {}
    def bucket(slot, kind):
        return B.setdefault(slot, {'ua': {}, 'sf': {}, 'ac': {}})[kind]
    stats = {}
    def count(k, n=1): stats[k] = stats.get(k, 0) + n
    pilots_b = {}
    t0 = time.time()
    for name, blobs in files.items():
        for raw in blobs:
            if DIRS[name][1] == 'tac':
                for tt, cccc, yygggg, text in bulletins(raw):
                    try: ref = obs_time(int(yygggg[:2]), int(yygggg[2:4]), int(yygggg[4:]), now) or now
                    except Exception: ref = now
                    if name in ('temp', 'tempship', 'tempmob'):
                        for rep in reports(text):
                            rep = rep.strip()
                            try:
                                if rep.startswith(('TTAA', 'UUAA', 'IIAA')):
                                    r = decode_ttaa(rep)
                                    if not r: continue
                                    sid, la, lo, (d, h, mi), lev = r
                                    if la is None:
                                        p = wmo_pos.get(sid)
                                        if not p: count('temp_nopos'); continue
                                        la, lo = p
                                    t = obs_time(d, h, mi, ref); s = slot_of(t, 6, 180)
                                    if not s or not lev: continue
                                    e = bucket(s, 'ua').setdefault(sid, [la, lo, 'T', {}])
                                    for L, v in lev.items():
                                        old = e[3].get(str(L))
                                        if old: v = [a if a is not None else b for a, b in zip(v, old)]
                                        e[3][str(L)] = v
                                    e[2] = 'T'; count('temp')
                                elif rep.startswith('PPAA'):
                                    r = decode_ppaa(rep)
                                    if not r: continue
                                    sid, (d, h, mi), lev = r
                                    p = wmo_pos.get(sid)
                                    if not p: count('pilot_nopos'); continue
                                    t = obs_time(d, h, mi, ref); s = slot_of(t, 6, 180)
                                    if not s or not lev: continue
                                    e = bucket(s, 'ua').setdefault(sid, [p[0], p[1], 'P', {}])
                                    for L, v in lev.items():
                                        o = e[3].get(str(L))
                                        if not o or o[1] is None: e[3][str(L)] = (o[:0] if o else []) or v
                                    count('pilot')
                                elif rep.startswith('PPBB'):
                                    r = decode_ppbb(rep)
                                    if not r: continue
                                    sid, (d, h, mi), obs = r
                                    p = wmo_pos.get(sid)
                                    if not p: count('pilot_nopos'); continue
                                    t = obs_time(d, h, mi, ref); s = slot_of(t, 6, 180)
                                    if not s or not obs: continue
                                    e = bucket(s, 'ua').setdefault(sid, [p[0], p[1], 'P', {}])
                                    for L, v in heights_to_levels(obs, p[0]).items():
                                        o = e[3].get(str(L))
                                        if not o: e[3][str(L)] = v
                                        elif o[1] is None: o[0], o[1] = v[0], v[1]
                                    count('pilot')
                            except Exception:
                                count('temp_err')
                    elif name == 'synop':
                        for rep in reports(text, 'AAXX'):
                            try:
                                idx, rec = decode_synop(rep)
                                if not idx or not rec: continue
                                p = wmo_pos.get(idx)
                                if not p: count('synop_nopos'); continue
                                yg = rep.split()[1]
                                t = obs_time(int(yg[:2]), int(yg[2:4]), 0, ref)
                                if t is None or t.hour % 3: continue
                                rec['lat'], rec['lon'] = p
                                bucket(t.strftime('%Y%m%d_%H'), 'sf')[idx] = _sf(rec, 'S'); count('synop')
                            except Exception:
                                count('synop_err')
                    elif name == 'ship':
                        for rep in reports(text, 'BBXX'):
                            try:
                                r = decode_ship(rep, decode_synop)
                                if not r: continue
                                sid, la, lo, (d, h, mi), rec = r
                                t = obs_time(d, h, mi, ref); s = slot_of(t, 3, 45)
                                if not s: continue
                                rec['lat'], rec['lon'] = la, lo
                                bucket(s, 'sf')['H' + sid] = _sf(rec, 'H'); count('ship')
                            except Exception:
                                count('ship_err')
                    elif name == 'buoy':
                        for rep in reports(text):
                            try:
                                r = decode_buoy(rep)
                                if not r: continue
                                sid, la, lo, (d, h, mi), rec = r
                                t = obs_time(d, h, mi, ref); s = slot_of(t, 3, 45)
                                if not s: continue
                                rec['lat'], rec['lon'] = la, lo
                                bucket(s, 'sf')['Y' + (sid if '/' not in sid else f'{la:.1f},{lo:.1f}')] = _sf(rec, 'Y'); count('buoy')
                            except Exception:
                                count('buoy_err')
                    elif name in ('amdar', 'airep'):
                        rows = decode_amdar(text) if name == 'amdar' else decode_airep(text, ref.day)
                        for la, lo, (d, h, mi), p, tc, wd, kt, fid in rows:
                            t = obs_time(d, h, mi, ref); s = slot_of(t, 3, 90); L = ua_level_for_pressure(p)
                            if not s or not L: continue
                            bucket(s, 'ac')[f"{fid}@{h:02d}{mi:02d}"] = [la, lo, L, wd, kt, tc, round(p)]
                            count(name)
            else:                                                   # BUFR
                try:
                    for d in bufr_messages(raw):
                        try: _bufr_one(d, bucket, count, now)
                        except Exception: count('bufr_err')
                except Exception:
                    count('bufr_file_err')
        if time.time() - t0 > G_MAX_SECONDS * 0.7:
            log("  global: decoding time is up, the rest is skipped this run"); break
    log("  global decoded: " + ", ".join(f"{k} {v}" for k, v in sorted(stats.items())))
    return B

def _sf(rec, src):
    return [round(rec['lat'], 2), round(rec['lon'], 2), src] + [rec.get(k) for k in
            ('p', 't', 'td', 'wd', 'ws', 'ww', 'N', 'dp24', 'tx', 'tn', 'rr24', 'vis')]

def _bufr_one(d, bucket, count, now):
    cat, nsub = d.get('cat'), d.get('nsub') or 1
    def tm(i=0):
        try:
            g = lambda k: int(d[k][min(i, len(d[k]) - 1)])
            return dt.datetime(g('year'), g('month'), g('day'), g('hour'), g('minute') if d.get('minute') else 0)
        except Exception:
            return None
    if cat == 2 and nsub == 1:                                      # sounding (TEMP / PILOT in BUFR)
        P = d.get('pressure') or []
        if len(P) < 3: return
        la, lo = _first(d, 'latitude'), _first(d, 'longitude')
        if la is None or lo is None: return
        b, s = _first(d, 'blockNumber'), _first(d, 'stationNumber')
        sid = f"{int(b):02d}{int(s):03d}" if b is not None and s is not None else None
        if not sid:
            sh = d.get('shipOrMobileLandStationIdentifier')
            sid = str(sh[0]).strip() if sh and sh[0] else f"B{la:+.1f}{lo:+.1f}"
        t = tm(); sl = slot_of(t, 6, 180)
        if not sl: return
        T, TD, Z = d.get('airTemperature') or [], d.get('dewpointTemperature') or [], d.get('nonCoordinateGeopotentialHeight') or []
        WD, WS = d.get('windDirection') or [], d.get('windSpeed') or []
        n = max(len(T), len(WS)) or len(P)              # extra pressures after the levels belong to the wind-shear part
        get = lambda a, i: a[i] if i < len(a) and len(a) >= n - 1 else None
        lev = {}
        for i, p in enumerate(P[:n]):
            if p is None: continue
            L = round(p / 100)
            if L not in UA_LEVELS or abs(p / 100 - L) > 0.6: continue
            v = [get(WD, i), _kt(get(WS, i)), get(Z, i), _c(get(T, i)), _c(get(TD, i))]
            if v[0] is not None: v[0] = round(v[0]) % 360
            if v[2] is not None: v[2] = round(v[2])
            if all(x is None for x in v): continue
            old = lev.get(L)
            lev[L] = [a if a is not None else c for a, c in zip(v, old)] if old else v
        if not lev: return
        e = bucket(sl, 'ua').setdefault(sid, [round(la, 2), round(lo, 2), 'B', {}])
        for L, v in lev.items():
            o = e[3].get(str(L))
            e[3][str(L)] = [a if a is not None else c for a, c in zip(v, o)] if o else v
        count('bufr_sounding')
    elif cat == 4:                                                   # aircraft
        la, lo = d.get('latitude') or [], d.get('longitude') or []
        P = d.get('pressure') or d.get('nonCoordinatePressure') or []
        FL = d.get('flightLevel') or d.get('height') or d.get('heightOrAltitude') or []
        T, WD, WS = d.get('airTemperature') or [], d.get('windDirection') or [], d.get('windSpeed') or []
        n = len(la)
        for i in range(n):
            a, o = la[i], lo[i] if i < len(lo) else None
            if a is None or o is None: continue
            p = (P[i] / 100 if i < len(P) and P[i] else None)
            if p is None and i < len(FL) and FL[i] is not None: p = fl_to_hpa(FL[i] / 30.48)
            if p is None: continue
            L = ua_level_for_pressure(p); t = tm(i); sl = slot_of(t, 3, 90)
            if not L or not sl: continue
            wd = WD[i] if i < len(WD) else None; ws = WS[i] if i < len(WS) else None
            tc = _c(T[i]) if i < len(T) else None
            if ws is None and tc is None: continue
            bucket(sl, 'ac')[f"{a:.2f},{o:.2f},{L},{t:%H%M}"] = [round(a, 2), round(o, 2), L,
                                                                 None if wd is None else round(wd) % 360, _kt(ws), tc, round(p)]
            count('bufr_aircraft')
    elif cat in (0, 1):                                              # surface land / sea in BUFR
        la, lo = d.get('latitude') or [], d.get('longitude') or []
        for i in range(min(len(la), nsub)):
            a, o = la[i], lo[i] if i < len(lo) else None
            if a is None or o is None: continue
            t = tm(i)
            if t is None: continue
            sl = slot_of(t, 3, 0 if cat == 0 else 45)
            if not sl: continue
            g = lambda k: (d.get(k) or [None] * (i + 1))[i] if len(d.get(k) or []) > i else None
            b, s = g('blockNumber'), g('stationNumber')
            sid = f"{int(b):02d}{int(s):03d}" if b is not None and s is not None else ('H' + str(g('shipOrMobileLandStationIdentifier') or f"{a:.1f}{o:.1f}").strip())
            rec = {'lat': a, 'lon': o, 'p': (round(g('pressureReducedToMeanSeaLevel') / 100, 1) if g('pressureReducedToMeanSeaLevel') else None),
                   't': _c(g('airTemperature') or g('airTemperatureAt2M')), 'td': _c(g('dewpointTemperature')),
                   'wd': (round(g('windDirection')) % 360 if g('windDirection') is not None else None), 'ws': _kt(g('windSpeed')),
                   'N': (min(8, round(g('cloudCoverTotal') / 12.5)) if g('cloudCoverTotal') is not None else None),
                   'vis': (round(g('horizontalVisibility') / 1000, 2) if g('horizontalVisibility') is not None else None),
                   'ww': (int(g('presentWeather')) if g('presentWeather') is not None and g('presentWeather') < 100 else None)}
            if rec['t'] is None and rec['p'] is None and rec['ws'] is None: continue
            bucket(sl, 'sf').setdefault(sid, _sf(rec, 'S' if cat == 0 else 'H'))
            count('bufr_surface')


# ------------------------------------------------------------------ web page files
GDIR = 'global'
G_KEEP_DAYS = 10                 # days of global data on the web page
G_MAX_SECONDS = 720              # time for the global step in one run
G_LOCAL = 'global_web'           # local folder (inside the output folder)
BASE_VERSION = 'b1'
TOUCHED_G = set()

def _cut(): return (dt.datetime.utcnow() - dt.timedelta(days=G_KEEP_DAYS)).strftime('%Y%m%d')

def keep_remote(path):
    if not path.startswith(GDIR + '/'): return False
    if path in (f'{GDIR}/index.json', f'{GDIR}/state.json', f'{GDIR}/base.json', f'{GDIR}/names.json'): return True
    m = re.fullmatch(GDIR + r'/(\d{8})_\d\dZ/[a-z]+\.json', path)
    return bool(m) and m[1] >= _cut()


def base_map(log=LOG):
    """World outlines for the page: India's official view of borders (Natural Earth 10 m 'admin_0_countries_ind'),
    simplified; Indian states in more detail. Coordinates as integer hundredths of a degree, delta coded."""
    import rsrw_winds as W
    _, Reader = W._cartopy()
    def rings(geom, tol, min_area):
        g = geom.simplify(tol, preserve_topology=True); out = []
        for p in getattr(g, 'geoms', [g]):
            if p.is_empty or p.area < min_area: continue
            for ring in [p.exterior] + list(p.interiors):
                pts = [(round(x * 100), round(y * 100)) for x, y in ring.coords]
                dd = [pts[0][0], pts[0][1]]
                for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
                    if (x1, y1) != (x0, y0): dd += [x1 - x0, y1 - y0]
                if len(dd) >= 6: out.append(dd)
        return out
    ctry, st = [], []
    for r in Reader(W._ne('cultural/ne_10m_admin_0_countries_ind')).records():
        if r.geometry is not None: ctry += rings(r.geometry, 0.04, 0.02)
    for r in Reader(W._ne('cultural/ne_10m_admin_1_states_provinces')).records():
        if r.attributes.get('adm0_a3') == 'IND' and r.geometry is not None: st += rings(r.geometry, 0.02, 0.005)
    log(f"  global: base map {len(ctry)} country outlines, {len(st)} Indian state outlines")
    return {'v': BASE_VERSION, 'c': ctry, 's': st}


def names_and_positions(remote_names, log=LOG):
    """WMO and ICAO station positions (refreshed weekly). Returns (wmo_pos, icao_pos, names_doc)."""
    doc = remote_names or {}
    fresh = doc.get('_t', '') >= (dt.datetime.utcnow() - dt.timedelta(days=7)).isoformat()
    if not fresh:
        try:
            import csv
            r = session().get(ISD_HISTORY, timeout=120); r.raise_for_status()
            best = {}
            for row in csv.DictReader(io.StringIO(r.text)):
                u = row.get('USAF', '')
                if not re.fullmatch(r'\d{5}0', u) or u.startswith('99'): continue
                la, lo = num(row.get('LAT')), num(row.get('LON'))
                if la is None or lo is None or (la == 0 and lo == 0): continue
                idx, end = u[:5], row.get('END', '')
                if idx not in best or end > best[idx][0]:
                    best[idx] = (end, round(la, 2), round(lo, 2), (row.get('STATION NAME') or '').title()[:28], row.get('CTRY', ''))
            wmo = {k: [v[1], v[2], v[3], v[4]] for k, v in best.items()}
            icao = {}
            try:
                for k, v in awc_stations_full().items(): icao[k] = v
            except Exception as e:
                log(f"  global: METAR station list not read ({str(e)[:80]})"); icao = doc.get('icao', {})
            try:                                                    # Indian positions from the India charts win
                import rsrw_winds as W
                for k, (la, lo) in W.COORDS.items(): 
                    if k in wmo: wmo[k][0], wmo[k][1] = la, lo
                    else: wmo[k] = [la, lo, '', 'IN']
            except Exception: pass
            doc = {'_t': dt.datetime.utcnow().isoformat(), 'wmo': wmo, 'icao': icao}
            log(f"  global: station lists refreshed: {len(wmo)} WMO, {len(icao)} ICAO")
        except Exception as e:
            log(f"  global: station list not refreshed ({str(e)[:80]})")
    wmo_pos = {k: (v[0], v[1]) for k, v in (doc.get('wmo') or {}).items()}
    icao_pos = {k: (v[0], v[1]) for k, v in (doc.get('icao') or {}).items()}
    return wmo_pos, icao_pos, doc

def awc_stations_full():
    import gzip
    r = session().get(AWC_STATIONS, timeout=120); r.raise_for_status()
    raw = r.content
    try: raw = gzip.decompress(raw)
    except Exception: pass
    out = {}
    for s in json.loads(raw):
        ic = s.get('icaoId'); la, lo = num(s.get('lat')), num(s.get('lon'))
        if ic and la is not None and lo is not None:
            out[ic] = [round(la, 3), round(lo, 3), (s.get('site') or '')[:28], s.get('country') or '']
    return out


def _merge_ua(old, new):
    for sid, e in new.items():
        o = old.get(sid)
        if not o: old[sid] = e; continue
        if e[2] == 'I' or o[2] != 'I': o[0], o[1] = e[0], e[1]
        if e[2] == 'I' or (e[2] == 'T' and o[2] in 'PB'): o[2] = e[2]
        for L, v in e[3].items():
            w = o[3].get(L)
            o[3][L] = v if not w else [a if a is not None else b for a, b in zip(v, w)]
    return old

def imd_upper_air(out, gh, branch, slot, remote):
    """IMD CLIMS RS/RW (and pilot balloon) ascents of the India charts for one slot, as global 'ua' entries."""
    import rsrw_winds as W
    d = W._load(W._data_path(out, slot))
    web = f"winds/{slot}Z/winds.json"
    if not d and web in remote:
        try: d = W._remote_json(gh, branch, web) or {}
        except Exception: d = {}
    res = {}
    for idx, r in d.items():
        p = W.position(idx) if hasattr(W, 'position') else None
        if r.get('pos'): p = r['pos']
        if not p: continue
        lev = {}
        if r.get('L'): lev = {L: v for L, v in r['L'].items()}
        elif r.get('Hw'):
            lev = heights_to_levels([tuple(x) for x in r['Hw']], p[0])
            lev = {str(k): v for k, v in lev.items()}
        if lev: res[idx] = [round(p[0], 2), round(p[1], 2), 'I' if r.get('src', 'RSRW') == 'RSRW' else 'P', lev]
    return res


def run(out, gh, branch, remote, decode_synop, log=LOG):
    """Fetch, decode and write the global data; returns {web path: local file}."""
    t0 = time.time(); now = dt.datetime.utcnow(); files = {}
    rj = lambda p: (_remote_json(gh, branch, p) if p in remote else None)
    try: state = rj(f'{GDIR}/state.json') or {}
    except Exception: state = {}
    try: index = rj(f'{GDIR}/index.json') or {}
    except Exception: index = {}
    loc = os.path.join(out, G_LOCAL); os.makedirs(loc, exist_ok=True)
    def put(web, obj):
        p = os.path.join(loc, web.replace('/', '_'))
        json.dump(obj, open(p, 'w', encoding='utf-8'), separators=(',', ':')); files[web] = p
    # base map and station names
    if f'{GDIR}/base.json' not in remote or state.get('base') != BASE_VERSION:
        try: put(f'{GDIR}/base.json', base_map(log)); state['base'] = BASE_VERSION
        except Exception as e: log(f"  global: base map not made ({e})")
    try: names = rj(f'{GDIR}/names.json')
    except Exception: names = None
    wmo_pos, icao_pos, names2 = names_and_positions(names, log)
    if names2 is not names and names2: put(f'{GDIR}/names.json', names2)
    # gateway files
    lst = state.setdefault('lst', {})
    raw = fetch_new(lst, now, log=log)
    B = decode_all(raw, now, decode_synop, wmo_pos, log=log) if raw else {}
    # METAR: hourly collectives, synoptic hours of the last 24 h (re-read the latest two for late reports)
    md = state.setdefault('metar', {})
    for back in range(0, 22, 3):
        if time.time() - t0 > G_MAX_SECONDS * 0.8: break
        t = (now - dt.timedelta(minutes=50, hours=back)).replace(minute=0, second=0, microsecond=0)
        t -= dt.timedelta(hours=t.hour % 3)
        s = t.strftime('%Y%m%d_%H')
        if md.get(s, 0) >= 2: continue
        try:
            recs = metar_cycle(t.hour, t, icao_pos, metar_decode, log)
            sf = B.setdefault(s, {'ua': {}, 'sf': {}, 'ac': {}})['sf']
            for ic, r in recs.items(): sf['M' + ic] = _sf(r, 'M')
            md[s] = md.get(s, 0) + (1 if (now - t).total_seconds() < 4 * 3600 else 2)
        except Exception as e:
            log(f"  global METAR {s}: {str(e)[:80]}")
    state['metar'] = {k: v for k, v in md.items() if k >= _cut()}
    # India charts' RS/RW ascents go into the global upper-air data too
    try:
        import rsrw_winds as W
        for s in W.TOUCHED: B.setdefault(s, {'ua': {}, 'sf': {}, 'ac': {}})
    except Exception: W = None
    slots = dict(index.get('slots') or {})
    for s in sorted(B):
        if s[:8] < _cut() or s > (now + dt.timedelta(hours=3)).strftime('%Y%m%d_%H'): continue
        kinds = B[s]
        if s[9:] in ('00', '06', '12', '18'):
            try: kinds['ua'] = _merge_ua(kinds['ua'], imd_upper_air(out, gh, branch, s, remote))
            except Exception as e: log(f"  global {s}: IMD ascents not added ({str(e)[:80]})")
        info = slots.setdefault(s, {})
        for k in ('ua', 'sf', 'ac'):
            new = kinds.get(k) or {}
            if not new: continue
            web = f'{GDIR}/{s}Z/{k}.json'
            try: old = rj(web) or {}
            except Exception: old = {}
            if k == 'ua': old = _merge_ua(old, new)
            else: old.update(new)
            put(web, old); info[k] = len(old)
            if k == 'ua': info['ui'] = sum(1 for v in old.values() if v[2] == 'I')
    slots = {k: v for k, v in sorted(slots.items()) if k[:8] >= _cut() and v}
    put(f'{GDIR}/index.json', {'slots': slots, 'levels': UA_LEVELS, 'made': now.strftime('%Y-%m-%d %H:%M UTC'),
                               'keep': G_KEEP_DAYS})
    put(f'{GDIR}/state.json', state)
    log(f"  global: {len([f for f in files if f.endswith(('ua.json','sf.json','ac.json'))])} data files written "
        f"in {time.time() - t0:.0f} s")
    return files


def _remote_json(gh, branch, path):
    import rsrw_winds as W
    return W._remote_json(gh, branch, path)


def extra_files(out, gh, branch, prev=None):
    files = {}
    if prev:
        try: files.update(prev(out, gh, branch) or {})
        except Exception as e: print(f"  extra files (India charts) not added: {e}")
    try:
        remote = {}
        ref = gh.call('GET', gh.rp(f'/git/ref/heads/{branch}'))
        tsha = gh.call('GET', gh.rp(f"/git/commits/{ref['object']['sha']}"))['tree']['sha']
        remote = {t['path']: t['sha'] for t in gh.call('GET', gh.rp(f'/git/trees/{tsha}?recursive=1')).get('tree', [])
                  if t['type'] == 'blob' and t['path'].startswith((GDIR + '/', 'winds/'))}
    except Exception as e:
        print(f"  global: web page not listed ({e})")
    try:
        import rsrw_surface as SF
        files.update(run(out, gh, branch, remote, SF.decode_synop))
    except Exception as e:
        import traceback; traceback.print_exc()
        print(f"  global charts skipped this time ({e})")
    return files


# ------------------------------------------------------------------ page: 'Global Charts' tab
def patch_page(html):
    edits = [
        ('</style></head><body>', GCSS + '</style></head><body>', 1),
        ('<button id="t_metar">METAR</button>', '<button id="t_metar">METAR</button><button id="t_glob">Global Charts</button>', 1),
        ('<main id="nwp" hidden>', GMAIN + '<main id="nwp" hidden>', 1),
        ('<script src="archive.js"></script>', '<script src="archive.js"></script>\n' + GJS, 1),
        ("metar:'METAR: surface observations',", "metar:'METAR: surface observations',glob:'Global Charts: surface to upper troposphere',", 1),
        ("['tphi','delhi','wind','metar','ens','mme','adeck']", "['tphi','delhi','wind','metar','glob','ens','mme','adeck']", 2),
        ("g('wind').hidden=!(t==='wind'||t==='metar');", "g('wind').hidden=!(t==='wind'||t==='metar'); g('glob').hidden=t!=='glob';", 1),
        ("else if(t==='wind'||t==='metar') window.WIND_SHOW(t);", "else if(t==='wind'||t==='metar') window.WIND_SHOW(t); else if(t==='glob') window.GLOB_SHOW();", 1),
    ]
    bad = [o[:60] for o, _, n in edits if html.count(o) != n]
    if bad:
        print("  Global Charts tab NOT added - anchors not found:", bad)
        return html
    for o, n, _ in edits: html = html.replace(o, n)
    return html


def install(R):
    """R = globals() of rsrw_tphigrams.py; call after rsrw_winds.install(R)."""
    R['ARCHIVE_HTML'] = patch_page(R['ARCHIVE_HTML'])
    prev_files, prev_keep = R.get('EXTRA_FILES'), R.get('EXTRA_KEEP')
    R['EXTRA_FILES'] = lambda out, gh, branch: extra_files(out, gh, branch, prev_files)
    R['EXTRA_KEEP'] = lambda p: keep_remote(p) or bool(prev_keep and prev_keep(p))


GCSS = r"""
main#glob{scroll-margin-top:100vh;max-width:none}
main#glob [hidden]{display:none!important}
.glbar{display:flex;flex-wrap:wrap;gap:8px 12px;align-items:center;margin:0 0 8px}
.glbar .grp{display:inline-flex;flex-wrap:wrap;gap:4px;align-items:center}
.gllay{display:flex;flex-direction:column;gap:4px;margin:0 0 8px;background:var(--card);border:1px solid var(--line);border-radius:8px;padding:6px 8px}
.gllay .row{display:flex;flex-wrap:wrap;gap:6px;align-items:center}
.gllay .row select{padding:3px 6px}.gllay input[type=color]{width:34px;height:28px;padding:1px;border-radius:6px}
.gllay .row button{padding:3px 9px}
.glsrc{display:inline-flex;flex-wrap:wrap;gap:4px 10px;align-items:center}
.glsrc label{display:inline-flex;gap:4px;align-items:center;cursor:pointer;font-size:13px}
.gltools{position:sticky;top:64px;z-index:4;display:flex;flex-wrap:wrap;gap:4px 10px;align-items:center;background:var(--card);
  border:1px solid var(--line);border-radius:8px;padding:6px 8px;margin:0 0 8px}
.gltools button{padding:4px 8px;font-size:13px;line-height:1.2}.gltools .sep{width:1px;height:24px;background:var(--line)}
.glsw{width:22px;height:22px;border-radius:50%;padding:0!important;border:2px solid var(--line)}
.glsw[aria-pressed=true]{outline:2px solid var(--acc);outline-offset:1px}
#glview{position:relative;height:74vh;min-height:420px;border:1px solid var(--line);border-radius:6px;overflow:hidden;background:#dfeaf3;touch-action:none;cursor:grab}
#glview.pan{cursor:grabbing}#glview.draw{cursor:crosshair}#glview.erase{cursor:not-allowed}
#glbox:fullscreen{background:var(--bg);padding:10px;overflow:auto}#glbox:fullscreen #glview{height:calc(100vh - 150px)}
#glcv{display:block;width:100%;height:100%}
.glzoom{position:absolute;top:8px;right:8px;z-index:3;display:flex;flex-direction:column;gap:2px}
.glzoom button{width:34px;height:34px;padding:0;font-size:18px;line-height:1;background:var(--card);border:1px solid var(--line);border-radius:6px}
.glll{position:absolute;left:8px;bottom:8px;z-index:3;font:12px/1.4 ui-monospace,Consolas,monospace;background:rgba(255,255,255,.88);color:#223;
  padding:2px 8px;border-radius:4px;border:1px solid #ccd;pointer-events:none}.glll:empty{display:none}
.glleg{position:absolute;left:8px;top:8px;z-index:3;font-size:12px;background:rgba(255,255,255,.9);color:#223;padding:4px 8px;border-radius:6px;border:1px solid #ccd;max-width:60%}
.glleg span{display:inline-flex;align-items:center;gap:4px;margin-right:10px;white-space:nowrap}.glleg i{display:inline-block;width:16px;height:4px;border-radius:2px}
.glpop{position:absolute;z-index:6;background:var(--card);color:var(--fg);border:1px solid var(--line);border-radius:8px;box-shadow:0 4px 18px rgba(0,0,0,.25);
  padding:8px 10px;font-size:12.5px;max-width:min(430px,92%);max-height:70%;overflow:auto}
.glpop table{border-collapse:collapse;margin:4px 0}.glpop td,.glpop th{border:1px solid var(--line);padding:2px 6px;text-align:center}
.glpop .x{float:right;padding:0 7px;margin-left:8px}
.glpop svg{display:block;margin:6px auto 0;background:#fff;border-radius:4px}
.glnote{font-size:12px;color:var(--mut);margin:6px 0 0}
"""

GMAIN = r"""<main id="glob" hidden><div id="glbox">
<div class="glbar">
 <span class="grp"><b>Time (UTC)</b> <button id="glprev" title="Earlier">&#9664;</button><select id="glslot"></select><button id="glnext" title="Later">&#9654;</button></span>
 <span class="grp"><b>Region</b> <select id="glreg"><option value="world">World</option><option value="india" selected>India</option><option value="sasia">South Asia &amp; Indian Ocean</option><option value="asia">Asia</option><option value="mideast">Middle East &amp; Arabia</option><option value="europe">Europe</option><option value="africa">Africa</option><option value="namer">North America</option><option value="samer">South America</option><option value="austr">Australia</option><option value="pacific">West Pacific</option></select></span>
 <span class="grp"><b>Quick</b> <select id="glpre"><option value="">choose a set of layers…</option>
  <option value="veer">Winds 925 → 100 hPa together (veering / backing)</option>
  <option value="low">Winds 925, 850, 700 hPa (lower levels)</option>
  <option value="jet">Winds 300, 250, 200 hPa (jet level)</option>
  <option value="sfc">Surface station plot</option>
  <option value="sfcp">Surface pressure + wind</option>
  <option value="sfct">Surface temperature + wind</option>
  <option value="tmax">Maximum temperature</option>
  <option value="tmin">Minimum temperature</option>
  <option value="rain">24-h rainfall</option>
  <option value="vis">Visibility + weather</option>
  <option value="s850">850 hPa wind over surface temperature</option>
  <option value="h500">500 hPa height + 200 hPa wind</option>
  <option value="ua850">850 hPa station plot</option>
  <option value="ua500">500 hPa station plot</option>
  <option value="ua200">200 hPa station plot</option>
  <option value="air">Aircraft winds (all levels)</option></select></span>
 <span class="mut" id="glinfo"></span>
</div>
<div class="gllay"><div class="row"><b>Layers drawn one over another</b> <button id="gladd">+ Add layer</button> <button id="glclr">Remove all</button>
 <span class="glsrc"><b>Data:</b>
  <label><input type="checkbox" id="gsI" checked>IMD RS/RW (CLIMS)</label><label><input type="checkbox" id="gsT" checked>Radiosonde (GTS)</label>
  <label><input type="checkbox" id="gsP" checked>Pilot balloon</label><label><input type="checkbox" id="gsA" checked>Aircraft</label>
  <label><input type="checkbox" id="gsS" checked>SYNOP</label><label><input type="checkbox" id="gsM" checked>METAR</label>
  <label><input type="checkbox" id="gsH" checked>Ships &amp; buoys</label></span>
 <label class="glsrc"><input type="checkbox" id="gldense">more stations</label></div>
 <div id="glrows"></div></div>
<div class="gltools">
 <span class="grp"><button id="gtpan" aria-pressed="true" title="Move / zoom the map; click a station for details">&#9995; Move / info</button>
 <button id="gtpen" title="Free-hand line">&#9998; Pen</button><button id="gtline" title="Straight line">&#8212; Line</button>
 <button id="gtarr" title="Arrow">&#10140; Arrow</button><button id="gttxt" title="Text (H, L, notes)">T Text</button>
 <button id="gtera" title="Rub out one drawing">&#9003; Eraser</button></span><span class="sep"></span>
 <span class="grp" id="gtcols"></span>
 <span class="grp"><select id="gtw"><option value="1.5">thin</option><option value="2.5" selected>medium</option><option value="4">thick</option></select>
 <label class="mut"><input type="checkbox" id="gtdash"> dashed</label></span><span class="sep"></span>
 <span class="grp"><button id="gtundo">&#8630; Undo</button><button id="gtclear">Clear drawing</button><button id="gtsave">&#128190; Save picture</button><button id="gtfull">&#9974; Full screen</button></span>
</div>
<div id="glview"><canvas id="glcv"></canvas>
 <div class="glzoom"><button id="glzi" title="Zoom in">+</button><button id="glzo" title="Zoom out">&minus;</button><button id="glzr" title="Back to the region">&#8634;</button></div>
 <div class="glleg" id="glleg"></div><div class="glll" id="glll"></div><div class="glpop" id="glpop" hidden></div></div>
<p class="glnote">Observations from the WMO Global Telecommunication System as received at NOAA's NWS Telecommunication Gateway
(radiosonde TEMP and pilot balloon PILOT in text and BUFR, SYNOP, ships, drifting buoys, aircraft AMDAR and AIREP, METAR), plus the IMD RS/RW ascents from CLIMS used on the India charts.
Drag to move, mouse wheel or pinch to zoom; more stations appear as you zoom in. Click a station to see all its levels and a hodograph (veering / backing).
The last <span id="glkeep">10</span> days are kept. Borders: Survey of India view.</p>
</div></main>
"""

GJS = r"""<script>
(function(){
const g=id=>document.getElementById(id), D='global/';
const LEV=['sfc','1000','925','850','700','600','500','400','300','250','200','150','100'];
const LNAME=l=>l==='sfc'?'Surface':l+' hPa';
const SPRM=[['stn','Station plot'],['wind','Wind'],['p','MSL pressure / QNH'],['t','Temperature'],['td','Dew point'],['tx','Max temperature'],['tn','Min temperature'],
  ['rr24','24-h rainfall'],['vis','Visibility'],['N','Total cloud (okta)'],['dp24','24-h pressure change'],['ww','Present weather']];
const UPRM=[['stn','Station plot'],['wind','Wind'],['t','Temperature'],['td','Dew point'],['dd','T − Td (dryness)'],['z','Height (dam)']];
const RAMP={'1000':'#8c510a','925':'#d7191c','850':'#f46d43','700':'#e6a100','600':'#a6c400','500':'#1a9850','400':'#0aa1a1','300':'#2c7bb6','250':'#3f48cc','200':'#7b3294','150':'#c51b7d','100':'#111111','sfc':'#111111'};
const REG={world:[-180,180,-62,80],india:[60,100,4,38],sasia:[40,110,-15,40],asia:[25,150,-12,70],mideast:[25,75,5,45],europe:[-25,45,33,72],
  africa:[-22,55,-37,38],namer:[-135,-55,12,62],samer:[-85,-30,-56,14],austr:[105,180,-48,-5],pacific:[95,180,-10,50]};
const WW={4:'FU',5:'HZ',6:'DU',7:'DU',10:'BR',11:'MIFG',17:'TS',18:'SQ',19:'FC',31:'DS',45:'FG',51:'-DZ',53:'DZ',55:'+DZ',61:'-RA',63:'RA',65:'+RA',
  71:'-SN',73:'SN',75:'+SN',80:'SHRA',82:'+SHRA',85:'SHSN',89:'GR',95:'TS',97:'+TS'};
const wwTxt=w=>{if(w==null)return '';if(WW[w])return WW[w];if(w>=95)return 'TS';if(w>=80)return 'SH';if(w>=70)return 'SN';if(w>=60)return 'RA';if(w>=50)return 'DZ';if(w>=40)return 'FG';if(w>=30)return 'DS';if(w>=20)return '';if(w>=13&&w<=19)return 'TS';return ''};
// surface record: [lat,lon,src,p,t,td,wd,ws,ww,N,dp24,tx,tn,rr24,vis]
const SI={p:3,t:4,td:5,wd:6,ws:7,ww:8,N:9,dp24:10,tx:11,tn:12,rr24:13,vis:14};
let IDX=null,BASE=null,NAMES=null,slot=null,DATA={},cv,cx,W=0,H=0,dpr=1;
let view={cx:80,cy:21,s:20}, layers=[], drawn=[], tool='pan', col='#d62728', strokes=[], cur=null, popAt=null, wanted=false;
const COLS=['#d62728','#1f5fa8','#2ca02c','#111111','#ff7f0e','#9467bd','#8c564b','#e377c2'];
const LS={get:k=>{try{return localStorage.getItem(k)}catch(e){return null}},set:(k,v)=>{try{localStorage.setItem(k,v)}catch(e){}}};
const fmt=(v,d)=>v==null?'':(+v).toFixed(d);

// ---------------------------------------------------------------- loading
async function getJSON(p,nc){const r=await fetch(p+(nc?'?t='+Date.now():'?v='+encodeURIComponent(IDX&&IDX.made||'')),{cache:nc?'no-store':'default'});if(!r.ok)throw new Error(r.status);return r.json()}
async function loadIndex(){
  try{IDX=await getJSON(D+'index.json',1)}catch(e){g('glinfo').textContent='Global data not available yet (it appears after the next T-phi run).';return}
  g('glkeep').textContent=IDX.keep||10;
  const ks=Object.keys(IDX.slots||{}).sort().reverse(), sel=g('glslot'); sel.innerHTML='';
  ks.forEach(k=>{const v=IDX.slots[k],o=document.createElement('option');o.value=k;
    o.textContent=`${k.slice(6,8)}-${k.slice(4,6)}-${k.slice(0,4)} ${k.slice(9,11)} UTC`+(v.ua?`  · ${v.ua} soundings`:'')+(v.ac?`  · ${v.ac} aircraft`:'');sel.appendChild(o)});
  const best=ks.find(k=>(IDX.slots[k].ua||0)>50&&(IDX.slots[k].sf||0)>1000)||ks[0];
  slot=(LS.get('glslot')&&ks.includes(LS.get('glslot')))?LS.get('glslot'):best; sel.value=slot;
  if(!BASE){try{const b=await getJSON(D+'base.json');BASE={c:dec(b.c),s:dec(b.s)}}catch(e){BASE={c:[],s:[]}}}
  await loadSlot();
}
function dec(rs){return rs.map(a=>{const o=new Float32Array(a.length);let x=a[0],y=a[1];o[0]=x/100;o[1]=y/100;for(let i=2;i<a.length;i+=2){x+=a[i];y+=a[i+1];o[i]=x/100;o[i+1]=y/100}return o})}
async function loadSlot(){
  const v=(IDX.slots||{})[slot]||{}; LS.set('glslot',slot);
  if(!DATA[slot]){DATA[slot]={};g('glinfo').textContent='loading…';
    await Promise.all(['ua','sf','ac'].map(async k=>{if(v[k]){try{DATA[slot][k]=await getJSON(D+slot+'Z/'+k+'.json')}catch(e){DATA[slot][k]={}}}else DATA[slot][k]={}}))}
  info(); loadStrokes(); draw();
}
function info(){const d=DATA[slot]||{},c={};
  const cnt=(o,f)=>Object.values(o||{}).forEach(r=>{const k=f(r);c[k]=(c[k]||0)+1});
  cnt(d.ua,r=>r[2]==='I'?'IMD RS/RW':(r[2]==='P'?'pilot balloon':'radiosonde'));cnt(d.sf,r=>({S:'SYNOP',M:'METAR',H:'ship',Y:'buoy'})[r[2]]||'other');
  if(d.ac)c.aircraft=Object.keys(d.ac).length;
  g('glinfo').textContent=Object.entries(c).map(([k,n])=>`${n} ${k}`).join(' · ')+(IDX.made?`  (updated ${IDX.made})`:'')}

// ---------------------------------------------------------------- layers
function rowsUI(){const box=g('glrows');box.innerHTML='';
  layers.forEach((L,i)=>{const r=document.createElement('div');r.className='row';
    const lv=document.createElement('select');LEV.forEach(l=>lv.add(new Option(LNAME(l),l)));lv.value=L.lev;
    const pr=document.createElement('select');const fill=()=>{pr.innerHTML='';(L.lev==='sfc'?SPRM:UPRM).forEach(([k,t])=>pr.add(new Option(t,k)));
      if(![...pr.options].some(o=>o.value===L.prm))L.prm='wind';pr.value=L.prm};fill();
    const c=document.createElement('input');c.type='color';c.value=L.col;
    const sh=document.createElement('label');sh.className='glsrc';sh.innerHTML='<input type="checkbox"'+(L.on!==false?' checked':'')+'>show';
    const up=document.createElement('button');up.textContent='↑';up.title='Draw later (on top)';const rm=document.createElement('button');rm.textContent='✕';rm.title='Remove layer';
    lv.onchange=()=>{L.lev=lv.value;fill();save();draw()};pr.onchange=()=>{L.prm=pr.value;save();draw()};c.oninput=()=>{L.col=c.value;save();draw()};
    sh.firstChild.onchange=e=>{L.on=e.target.checked;save();draw()};
    up.onclick=()=>{if(i>0){[layers[i-1],layers[i]]=[layers[i],layers[i-1]];rowsUI();save();draw()}};
    rm.onclick=()=>{layers.splice(i,1);rowsUI();save();draw()};
    r.append(`${i+1}.`,lv,pr,c,sh,up,rm);box.appendChild(r)});
  legend()}
function save(){LS.set('gllayers',JSON.stringify(layers));legend()}
function legend(){g('glleg').innerHTML=layers.filter(L=>L.on!==false).map(L=>`<span><i style="background:${L.col}"></i>${LNAME(L.lev)} ${((L.lev==='sfc'?SPRM:UPRM).find(p=>p[0]===L.prm)||['',''])[1]}</span>`).join('')||'<span>add a layer</span>'}
function preset(k){const W=(lv)=>lv.map(l=>({lev:l,prm:'wind',col:RAMP[l]}));
  const P={veer:W(['925','850','700','500','300','200','100']),low:W(['925','850','700']),jet:W(['300','250','200']),
    sfc:[{lev:'sfc',prm:'stn',col:'#111111'}],sfcp:[{lev:'sfc',prm:'p',col:'#1f5fa8'},{lev:'sfc',prm:'wind',col:'#111111'}],
    sfct:[{lev:'sfc',prm:'t',col:'#d62728'},{lev:'sfc',prm:'wind',col:'#111111'}],tmax:[{lev:'sfc',prm:'tx',col:'#d62728'}],tmin:[{lev:'sfc',prm:'tn',col:'#1f5fa8'}],
    rain:[{lev:'sfc',prm:'rr24',col:'#2ca02c'}],vis:[{lev:'sfc',prm:'vis',col:'#7b3294'},{lev:'sfc',prm:'ww',col:'#d62728'}],
    s850:[{lev:'sfc',prm:'t',col:'#d62728'},{lev:'850',prm:'wind',col:'#1f5fa8'}],h500:[{lev:'500',prm:'z',col:'#1f5fa8'},{lev:'200',prm:'wind',col:'#7b3294'}],
    ua850:[{lev:'850',prm:'stn',col:'#111111'}],ua500:[{lev:'500',prm:'stn',col:'#111111'}],ua200:[{lev:'200',prm:'stn',col:'#111111'}],
    air:[{lev:'300',prm:'wind',col:RAMP['300'],ac:1},{lev:'250',prm:'wind',col:RAMP['250']},{lev:'200',prm:'wind',col:RAMP['200']},{lev:'500',prm:'wind',col:RAMP['500']},{lev:'700',prm:'wind',col:RAMP['700']},{lev:'850',prm:'wind',col:RAMP['850']}]}[k];
  if(!P)return; layers=P.map(o=>Object.assign({on:true},o)); if(k==='air'){['I','T','P','S','M','H'].forEach(s=>g('gs'+s).checked=false);g('gsA').checked=true}
  else ['I','T','P','A','S','M','H'].forEach(s=>g('gs'+s).checked=true);
  rowsUI();save();draw()}

// ---------------------------------------------------------------- projection
const X=lon=>(lon-view.cx)*view.s+W/2, Y=lat=>(view.cy-lat)*view.s+H/2;
const LON=x=>(x-W/2)/view.s+view.cx, LAT=y=>view.cy-(y-H/2)/view.s;
function fit(r){const [a,b,c,d]=REG[r]||REG.india;view.cx=(a+b)/2;view.cy=(c+d)/2;view.s=Math.min(W/(b-a),H/(d-c));clamp();LS.set('glreg',r)}
function clamp(){view.s=Math.max(Math.min(W/360,H/150)*0.9,Math.min(view.s,900));view.cy=Math.max(-85,Math.min(85,view.cy));
  if(view.cx>180)view.cx-=360;if(view.cx<-180)view.cx+=360}
function shifts(){const out=[];for(const k of[-360,0,360]){const a=X(-180+k),b=X(180+k);if(b>=0&&a<=W)out.push(k)}return out}

// ---------------------------------------------------------------- drawing the map
function size(){const r=g('glview').getBoundingClientRect();dpr=window.devicePixelRatio||1;W=r.width;H=r.height;cv.width=Math.round(W*dpr);cv.height=Math.round(H*dpr);cx.setTransform(dpr,0,0,dpr,0,0)}
let raf=0;function draw(){if(!raf)raf=requestAnimationFrame(()=>{raf=0;render(cx,W,H,true)})}
function render(c,w,h,live){
  c.save();c.fillStyle='#dfeaf3';c.fillRect(0,0,w,h);
  const ks=shifts();
  if(BASE){c.lineJoin='round';
    const ring=(a,k)=>{c.moveTo(X(a[0]+k),Y(a[1]));for(let i=2;i<a.length;i+=2)c.lineTo(X(a[i]+k),Y(a[i+1]))};
    c.beginPath();for(const k of ks)for(const a of BASE.c)ring(a,k);c.fillStyle='#fbfaf3';c.fill('evenodd');
    if(view.s>12){c.beginPath();for(const k of ks)for(const a of BASE.s)ring(a,k);c.strokeStyle='#a9a9a9';c.lineWidth=.6;c.stroke()}
    c.beginPath();for(const k of ks)for(const a of BASE.c)ring(a,k);c.strokeStyle='#5b5b5b';c.lineWidth=.8;c.stroke()}
  // graticule
  const st=view.s>60?2:view.s>25?5:view.s>8?10:20;c.strokeStyle='rgba(60,80,110,.22)';c.lineWidth=.6;c.setLineDash([3,4]);c.beginPath();
  const lo0=Math.floor(LON(0)/st)*st,lo1=LON(w),la0=Math.floor(LAT(h)/st)*st,la1=LAT(0);
  for(let lo=lo0;lo<=lo1;lo+=st){c.moveTo(X(lo),0);c.lineTo(X(lo),h)}for(let la=la0;la<=la1;la+=st){c.moveTo(0,Y(la));c.lineTo(w,Y(la))}c.stroke();c.setLineDash([]);
  c.fillStyle='rgba(40,60,90,.75)';c.font='10px system-ui,sans-serif';
  for(let lo=lo0;lo<=lo1;lo+=st){const L=((lo+540)%360)-180;c.fillText(Math.abs(L)+(L<0?'W':L>0&&L<180?'E':''),X(lo)+2,h-3)}
  for(let la=la0;la<=la1;la+=st)if(la>-90&&la<90)c.fillText(Math.abs(la)+(la<0?'S':la>0?'N':''),2,Y(la)-2);
  drawn=[];
  const d=DATA[slot]||{};
  // upper-air stations chosen once for all upper layers (the same stations at every level: veering / backing)
  const uaL=layers.filter(L=>L.on!==false&&L.lev!=='sfc'), dense=g('gldense').checked;
  const okU=r=>r[2]==='I'?g('gsI').checked:r[2]==='P'?g('gsP').checked:g('gsT').checked;
  let uaSel=[];
  if(uaL.length){const cell=(uaL.some(L=>L.prm==='stn')?62:uaL.length>2?46:38)*(dense?.6:1);
    const cand=Object.entries(d.ua||{}).filter(([k,r])=>okU(r)&&uaL.some(L=>r[3][L.lev]));
    cand.sort((a,b)=>pri(a[1])-pri(b[1]));uaSel=declutter(cand,cell,ks)}
  for(const L of layers){if(L.on===false)continue;
    if(L.lev==='sfc'){const okS=r=>r[2]==='S'?g('gsS').checked:r[2]==='M'?g('gsM').checked:g('gsH').checked;
      const cell=(L.prm==='stn'?64:L.prm==='wind'?34:30)*(dense?.6:1);
      const cand=Object.entries(d.sf||{}).filter(([k,r])=>okS(r)&&hasS(r,L.prm));cand.sort((a,b)=>'SMHY'.indexOf(a[1][2])-'SMHY'.indexOf(b[1][2]));
      for(const [k,r,x,y] of declutter(cand,cell,ks)){drawSfc(c,r,L,x,y);if(live)drawn.push({x,y,k,r,t:'sf'})}}
    else{for(const [k,r,x,y] of uaSel){const v=r[3][L.lev];if(!v)continue;drawUa(c,v,L,x,y,r[0]);if(live)drawn.push({x,y,k,r,t:'ua'})}
      if(g('gsA').checked&&(L.prm==='wind'||L.prm==='t'||L.prm==='stn')){
        const cand=Object.entries(d.ac||{}).filter(([k,r])=>String(r[2])===L.lev);
        for(const [k,r,x,y] of declutter(cand,(L.prm==='stn'?50:30)*(dense?.6:1),ks)){
          drawUa(c,[r[3],r[4],null,r[5],null],L,x,y,r[0],1);if(live)drawn.push({x,y,k,r,t:'ac'})}}}}
  // annotations
  drawStrokes(c);
  c.restore()}
const pri=r=>r[2]==='I'?0:r[2]==='T'?1:r[2]==='B'?2:3;
function declutter(cand,cell,ks){const occ=new Set(),out=[];
  for(const [k,r] of cand){for(const s of ks){const x=X(r[1]+s),y=Y(r[0]);if(x<-20||y<-20||x>W+20||y>H+20)continue;
    const key=Math.floor(x/cell)+','+Math.floor(y/cell);if(occ.has(key))continue;occ.add(key);out.push([k,r,x,y])}}return out}
function hasS(r,p){if(p==='stn')return r[SI.t]!=null||r[SI.ws]!=null||r[SI.p]!=null;if(p==='wind')return r[SI.ws]!=null;return r[SI[p]]!=null&&!(p==='ww'&&!wwTxt(r[SI.ww]))}
function txt(c,s,x,y,col,al,size,bold){if(s===''||s==null)return;c.font=(bold?'600 ':'')+(size||11)+'px system-ui,sans-serif';c.textAlign=al||'center';c.textBaseline='middle';
  c.lineWidth=3;c.strokeStyle='rgba(255,255,255,.92)';c.strokeText(s,x,y);c.fillStyle=col;c.fillText(s,x,y)}
function dot(c,x,y,col,sq){c.fillStyle=col;c.beginPath();if(sq)c.rect(x-2.2,y-2.2,4.4,4.4);else c.arc(x,y,2.3,0,7);c.fill()}
function barb(c,x,y,dir,kt,col,lat,len){if(kt==null)return;const zf=Math.max(1,Math.min(1.7,view.s/45));len=(len||24)*zf;c.strokeStyle=col;c.fillStyle=col;c.lineWidth=1.3;
  if(kt<2.5||dir==null){c.beginPath();c.arc(x,y,4,0,7);c.stroke();return}
  const a=dir*Math.PI/180,sx=Math.sin(a),sy=-Math.cos(a),sg=lat<0?-1:1,fx=-sy*sg,fy=sx*sg;
  c.beginPath();c.moveTo(x,y);c.lineTo(x+sx*len,y+sy*len);c.stroke();
  let k=Math.round(kt/5)*5,p=len;const sp=4*zf,fl=9*zf;
  while(k>=50){c.beginPath();c.moveTo(x+sx*p,y+sy*p);c.lineTo(x+sx*(p-sp*1.3)+fx*fl,y+sy*(p-sp*1.3)+fy*fl);c.lineTo(x+sx*(p-sp*1.6),y+sy*(p-sp*1.6));c.fill();p-=sp*1.9;k-=50}
  let first=true;while(k>=10){c.beginPath();c.moveTo(x+sx*p,y+sy*p);c.lineTo(x+sx*(p+2.5)+fx*fl,y+sy*(p+2.5)+fy*fl);c.stroke();p-=sp;k-=10;first=false}
  if(k>=5){if(p===len)p-=sp;c.beginPath();c.moveTo(x+sx*p,y+sy*p);c.lineTo(x+sx*(p+1.3)+fx*fl/2,y+sy*(p+1.3)+fy*fl/2);c.stroke()}}
function drawSfc(c,r,L,x,y){const col=L.col,v=i=>r[i],src=r[2],sq=src==='M';
  if(L.prm==='stn'){dot(c,x,y,'#333',sq);barb(c,x,y,v(SI.wd),v(SI.ws),col,r[0],22);
    txt(c,fmt(v(SI.t),0),x-9,y-8,'#c0392b','right',11,1);txt(c,fmt(v(SI.td),0),x-9,y+9,'#1e8449','right',11);
    if(v(SI.p)!=null)txt(c,String(Math.round(v(SI.p)*10)%1000).padStart(3,'0'),x+9,y-8,'#1f3f8a','left',11);
    const w=wwTxt(v(SI.ww));if(w)txt(c,w,x+9,y+9,'#7b3294','left',10,1);return}
  if(L.prm==='wind'){dot(c,x,y,col,sq);barb(c,x,y,v(SI.wd),v(SI.ws),col,r[0]);return}
  const map={p:[1,0],t:[0,0],td:[0,0],tx:[0,0],tn:[0,0],rr24:[0,1],vis:[0,1],N:[0,0],dp24:[0,1]};
  if(L.prm==='ww'){txt(c,wwTxt(v(SI.ww)),x,y,col,'center',11,1);return}
  let val=v(SI[L.prm]);if(val==null)return;dot(c,x,y,col,sq);
  let s=L.prm==='p'?val.toFixed(1):L.prm==='rr24'?(val<0.05?'tr':(val>=10?val.toFixed(0):val.toFixed(1))):L.prm==='vis'?(val>=10?'10+':val<1?(val*1000).toFixed(0)+'m':val.toFixed(val<5?1:0)):L.prm==='dp24'?(val>0?'+':'')+val.toFixed(1):(+val).toFixed(map[L.prm]?map[L.prm][0]:0);
  txt(c,s,x,y-9,col,'center',11,1)}
function drawUa(c,v,L,x,y,lat,ac){const col=L.col;
  if(L.prm==='wind'){if(v[1]==null)return;dot(c,x,y,col,ac);barb(c,x,y,v[0],v[1],col,lat);return}
  if(L.prm==='stn'){dot(c,x,y,'#333',ac);barb(c,x,y,v[0],v[1],col,lat,22);txt(c,fmt(v[3],0),x-9,y-8,'#c0392b','right',11,1);
    if(v[3]!=null&&v[4]!=null)txt(c,fmt(v[3]-v[4],0),x-9,y+9,'#1e8449','right',11);if(v[2]!=null)txt(c,Math.round(v[2]/10),x+9,y-8,'#1f3f8a','left',11);return}
  const s=L.prm==='t'?fmt(v[3],0):L.prm==='td'?fmt(v[4],0):L.prm==='dd'?(v[3]!=null&&v[4]!=null?fmt(v[3]-v[4],0):''):L.prm==='z'?(v[2]!=null?Math.round(v[2]/10):''):'';
  if(s==='')return;dot(c,x,y,col,ac);txt(c,s,x,y-9,col,'center',11,1)}

// ---------------------------------------------------------------- station details (click)
async function popup(hit){const P=g('glpop');
  if(!NAMES){try{NAMES=await getJSON(D+'names.json')}catch(e){NAMES={}}}
  const {k,r,t}=hit;let h='<button class="x" id="glpx">✕</button>';
  const nm=t==='ac'?'Aircraft '+k.split('@')[0]:(()=>{const id=k.replace(/^[MHY]/,''),n=(t==='sf'&&k[0]==='M'?(NAMES.icao||{})[id]:(NAMES.wmo||{})[id]);return `${id}${n&&n[2]?' '+n[2]:''}${n&&n[3]?' ('+n[3]+')':''}`})();
  const lat=r[0],lon=r[1];h+=`<b>${nm}</b><br><span class="mut">${Math.abs(lat).toFixed(2)}°${lat<0?'S':'N'} ${Math.abs(lon).toFixed(2)}°${lon<0?'W':'E'} · ${slot.slice(9,11)} UTC ${slot.slice(6,8)}-${slot.slice(4,6)}-${slot.slice(0,4)}</span>`;
  if(t==='sf'){const S={S:'SYNOP',M:'METAR',H:'ship',Y:'drifting buoy'}[r[2]]||'';h+=`<br><i>${S}</i><table>`;
    [['Wind',r[SI.ws]!=null?(r[SI.wd]??'')+'° / '+r[SI.ws]+' kt':''],['Pressure (hPa)',r[SI.p]],['Temperature (°C)',r[SI.t]],['Dew point (°C)',r[SI.td]],['Max / min temp (°C)',(r[SI.tx]??'–')+' / '+(r[SI.tn]??'–')],
     ['24-h rain (mm)',r[SI.rr24]],['Visibility (km)',r[SI.vis]],['Cloud (okta)',r[SI.N]],['Weather',wwTxt(r[SI.ww])||(r[SI.ww]??'')],['24-h pressure change',r[SI.dp24]]]
     .forEach(([a,b])=>{if(b!==null&&b!==undefined&&b!==''&&b!=='– / –')h+=`<tr><th>${a}</th><td>${b}</td></tr>`});h+='</table>'}
  else if(t==='ac'){h+=`<table><tr><th>Level</th><td>${r[2]} hPa (${r[6]} hPa)</td></tr><tr><th>Wind</th><td>${r[3]??''}° / ${r[4]??''} kt</td></tr><tr><th>Temperature</th><td>${r[5]??''} °C</td></tr></table>`}
  else{const S={I:'IMD RS/RW (CLIMS)',T:'radiosonde TEMP (GTS)',B:'radiosonde BUFR (GTS)',P:'pilot balloon'}[r[2]]||'';
    h+=`<br><i>${S}</i><table><tr><th>hPa</th><th>wind</th><th>T °C</th><th>Td °C</th><th>height m</th></tr>`;
    const L=Object.keys(r[3]).map(Number).sort((a,b)=>b-a);
    L.forEach(l=>{const v=r[3][l];h+=`<tr><td>${l}</td><td>${v[1]!=null?(v[0]??'')+'°/'+v[1]:''}</td><td>${v[3]??''}</td><td>${v[4]??''}</td><td>${v[2]??''}</td></tr>`});h+='</table>';
    const pts=L.map(l=>[l,r[3][l]]).filter(([l,v])=>v[1]!=null&&v[0]!=null);
    if(pts.length>=2){const uv=pts.map(([l,v])=>{const a=v[0]*Math.PI/180;return[l,-v[1]*Math.sin(a),-v[1]*Math.cos(a),v[0]]});
      const m=Math.max(20,...uv.map(p=>Math.hypot(p[1],p[2])))*1.1,S=110,f=S/m;
      let s=`<svg width="${2*S+20}" height="${2*S+20}" viewBox="${-S-10} ${-S-10} ${2*S+20} ${2*S+20}"><g stroke="#ccd" fill="none">`;
      for(const q of[.25,.5,.75,1])s+=`<circle r="${S*q}"/>`;s+=`<path d="M${-S} 0H${S}M0 ${-S}V${S}"/></g>`;
      s+=`<text x="${S*.25+2}" y="-2" font-size="9" fill="#889">${Math.round(m*.25)} kt</text>`;
      for(let i=1;i<uv.length;i++){const a=uv[i-1],b=uv[i];s+=`<line x1="${a[1]*f}" y1="${-a[2]*f}" x2="${b[1]*f}" y2="${-b[2]*f}" stroke="${RAMP[b[0]]||'#333'}" stroke-width="2.2"/>`}
      uv.forEach(p=>s+=`<circle cx="${p[1]*f}" cy="${-p[2]*f}" r="3" fill="${RAMP[p[0]]||'#333'}"/><text x="${p[1]*f+4}" y="${-p[2]*f-4}" font-size="9" fill="#333">${p[0]}</text>`);
      s+='</svg>';h+=s+'<div class="mut" style="text-align:center">Hodograph (u, v in kt), points labelled in hPa</div>';
      const tv=[];for(let i=1;i<uv.length;i++){const a=uv[i-1],b=uv[i];if(a[0]<400&&b[0]<400)break;let dd=((b[3]-a[3]+540)%360)-180;
        if(Math.abs(dd)>=10)tv.push(`${a[0]}→${b[0]}: ${dd>0?'veers':'backs'} ${Math.abs(dd)}°`)}
      if(tv.length)h+=`<div style="margin-top:4px"><b>Turning with height</b> (${lat<0?'S. hemisphere: backing = warm advection':'veering = warm advection, backing = cold advection'}):<br>${tv.join('<br>')}</div>`}}
  P.innerHTML=h;P.hidden=false;const vb=g('glview').getBoundingClientRect();
  P.style.left=Math.min(Math.max(4,hit.x+12),vb.width-Math.min(430,vb.width*.92)-4)+'px';P.style.top=Math.max(4,Math.min(hit.y-20,vb.height*.3))+'px';
  g('glpx').onclick=()=>{P.hidden=true}}

// ---------------------------------------------------------------- annotation (stored in lon/lat, per time)
const skey=()=>'gldraw:'+slot;
function loadStrokes(){try{strokes=JSON.parse(LS.get(skey())||'[]')}catch(e){strokes=[]}}
function saveStrokes(){LS.set(skey(),JSON.stringify(strokes))}
function drawStrokes(c){for(const s of strokes.concat(cur?[cur]:[])){c.strokeStyle=s.c;c.fillStyle=s.c;c.lineWidth=s.w;c.lineCap='round';c.lineJoin='round';c.setLineDash(s.d?[8,6]:[]);
  if(s.k==='txt'){c.setLineDash([]);txt(c,s.s,X(s.p[0]),Y(s.p[1]),s.c,'center',Math.round(12+s.w*3),1);continue}
  c.beginPath();s.p.forEach(([lo,la],i)=>i?c.lineTo(X(lo),Y(la)):c.moveTo(X(lo),Y(la)));c.stroke();c.setLineDash([]);
  if(s.k==='arr'&&s.p.length>1){const [a,b]=[s.p[0],s.p[s.p.length-1]],x1=X(a[0]),y1=Y(a[1]),x2=X(b[0]),y2=Y(b[1]),t=Math.atan2(y2-y1,x2-x1),L=8+s.w*2;
    c.beginPath();c.moveTo(x2,y2);c.lineTo(x2-L*Math.cos(t-.45),y2-L*Math.sin(t-.45));c.lineTo(x2-L*Math.cos(t+.45),y2-L*Math.sin(t+.45));c.closePath();c.fill()}}}
function nearStroke(x,y){let best=-1,bd=12;strokes.forEach((s,i)=>{const P=s.p.map(([lo,la])=>[X(lo),Y(la)]);
  if(s.k==='txt'){const d=Math.hypot(P[0][0]-x,P[0][1]-y);if(d<bd+10){bd=d;best=i}return}
  for(let j=1;j<P.length;j++){const [ax,ay]=P[j-1],[bx,by]=P[j],dx=bx-ax,dy=by-ay,l=dx*dx+dy*dy||1,t=Math.max(0,Math.min(1,((x-ax)*dx+(y-ay)*dy)/l)),d=Math.hypot(ax+t*dx-x,ay+t*dy-y);if(d<bd){bd=d;best=i}}});return best}
function setTool(t){tool=t;['pan','pen','line','arr','txt','era'].forEach(k=>g('gt'+k).setAttribute('aria-pressed',k===t));
  g('glview').className=t==='pan'?'':t==='era'?'erase':'draw'}

// ---------------------------------------------------------------- pointer: pan, pinch, wheel, draw
const ptr=new Map();let drag=null,pinch=null,moved=false;
function pos(e){const r=cv.getBoundingClientRect();return[e.clientX-r.left,e.clientY-r.top]}
function zoomAt(f,x,y){const lo=LON(x),la=LAT(y);view.s*=f;clamp();view.cx+=lo-LON(x);view.cy+=la-LAT(y);clamp();draw()}
function bind(){
  cv.addEventListener('pointerdown',e=>{cv.setPointerCapture(e.pointerId);const [x,y]=pos(e);ptr.set(e.pointerId,[x,y]);moved=false;
    if(ptr.size===2){const [a,b]=[...ptr.values()];pinch={d:Math.hypot(a[0]-b[0],a[1]-b[1]),s:view.s,m:[(a[0]+b[0])/2,(a[1]+b[1])/2]};cur=null;drag=null;return}
    if(tool==='pan'){drag={x,y,cx:view.cx,cy:view.cy};g('glview').classList.add('pan')}
    else if(tool==='era'){const i=nearStroke(x,y);if(i>=0){strokes.splice(i,1);saveStrokes();draw()}}
    else if(tool==='txt'){const s=prompt('Text to place (e.g. H, L, W, C, a note):');if(s){strokes.push({k:'txt',s,p:[[LON(x),LAT(y)]],c:col,w:+g('gtw').value});saveStrokes();draw()}}
    else cur={k:tool,p:[[LON(x),LAT(y)]],c:col,w:+g('gtw').value,d:g('gtdash').checked}});
  cv.addEventListener('pointermove',e=>{const [x,y]=pos(e);const la=LAT(y),lo=((LON(x)+540)%360)-180;
    g('glll').textContent=Math.abs(la)<=90?`${Math.abs(la).toFixed(2)}°${la<0?'S':'N'}  ${Math.abs(lo).toFixed(2)}°${lo<0?'W':'E'}`:'';
    if(!ptr.has(e.pointerId))return;ptr.set(e.pointerId,[x,y]);
    if(pinch&&ptr.size===2){const [a,b]=[...ptr.values()],d=Math.hypot(a[0]-b[0],a[1]-b[1]);const f=pinch.s*d/pinch.d/view.s;zoomAt(f,pinch.m[0],pinch.m[1]);return}
    if(drag){if(Math.abs(x-drag.x)+Math.abs(y-drag.y)>3)moved=true;view.cx=drag.cx-(x-drag.x)/view.s;view.cy=drag.cy+(y-drag.y)/view.s;clamp();draw()}
    else if(cur){const p=[LON(x),LAT(y)];if(cur.k==='pen')cur.p.push(p);else cur.p[1]=p;draw()}});
  const up=e=>{const [x,y]=pos(e);ptr.delete(e.pointerId);if(ptr.size<2)pinch=null;g('glview').classList.remove('pan');
    if(drag&&!moved&&tool==='pan'){let best=null,bd=14;for(const h of drawn){const d=Math.hypot(h.x-x,h.y-y);if(d<bd){bd=d;best=h}}if(best)popup(best);else g('glpop').hidden=true}
    drag=null;if(cur){if(cur.p.length>1){strokes.push(cur);saveStrokes()}cur=null;draw()}};
  cv.addEventListener('pointerup',up);cv.addEventListener('pointercancel',up);
  cv.addEventListener('pointerleave',()=>{g('glll').textContent=''});
  cv.addEventListener('wheel',e=>{e.preventDefault();const [x,y]=pos(e);zoomAt(Math.exp(-e.deltaY*0.0015),x,y)},{passive:false})}

// ---------------------------------------------------------------- save picture
function savePic(){const w=Math.max(1200,Math.round(W)),sc=w/W,h=Math.round(H*sc),cap=46+18*Math.ceil(layers.length/3);
  const c2=document.createElement('canvas');c2.width=w;c2.height=h+cap;const c=c2.getContext('2d');
  const keep={...view},oW=W,oH=H;W=w;H=h;view.s*=sc;c.save();render(c,w,h,false);c.restore();W=oW;H=oH;Object.assign(view,keep);
  c.fillStyle='#fff';c.fillRect(0,h,w,cap);c.fillStyle='#14202b';c.font='600 16px system-ui,sans-serif';c.textBaseline='top';
  c.fillText(`Observations ${slot.slice(6,8)}-${slot.slice(4,6)}-${slot.slice(0,4)} ${slot.slice(9,11)} UTC — WMO GTS (NOAA gateway) and IMD RS/RW`,10,h+8);
  c.font='13px system-ui,sans-serif';layers.filter(L=>L.on!==false).forEach((L,i)=>{const x=10+(i%3)*Math.floor((w-20)/3),y=h+30+18*Math.floor(i/3);
    c.fillStyle=L.col;c.fillRect(x,y+5,16,4);c.fillStyle='#14202b';c.fillText(`${LNAME(L.lev)} ${((L.lev==='sfc'?SPRM:UPRM).find(p=>p[0]===L.prm)||['',''])[1]}`,x+22,y)});
  c2.toBlob(b=>{const a=document.createElement('a');a.href=URL.createObjectURL(b);a.download=`global_${slot}Z.png`;a.click();setTimeout(()=>URL.revokeObjectURL(a.href),4000)},'image/png')}

// ---------------------------------------------------------------- start
let ready=false;
function init(){if(ready)return;ready=true;cv=g('glcv');cx=cv.getContext('2d');size();
  try{layers=JSON.parse(LS.get('gllayers')||'null')}catch(e){layers=null}
  if(!Array.isArray(layers)||!layers.length)layers=[{lev:'850',prm:'wind',col:RAMP['850'],on:true},{lev:'200',prm:'wind',col:RAMP['200'],on:true}];
  rowsUI();fit(LS.get('glreg')||'india');g('glreg').value=LS.get('glreg')||'india';bind();
  COLS.forEach((c,i)=>{const b=document.createElement('button');b.className='glsw';b.style.background=c;b.title=c;b.setAttribute('aria-pressed',i===0);
    b.onclick=()=>{col=c;[...g('gtcols').children].forEach(x=>x.setAttribute('aria-pressed',x===b))};g('gtcols').appendChild(b)});
  g('glslot').onchange=e=>{slot=e.target.value;g('glpop').hidden=true;loadSlot()};
  const step=d=>{const s=g('glslot');const i=s.selectedIndex+d;if(i>=0&&i<s.options.length){s.selectedIndex=i;slot=s.value;loadSlot()}};
  g('glprev').onclick=()=>step(1);g('glnext').onclick=()=>step(-1);
  g('glreg').onchange=e=>{fit(e.target.value);draw()};g('glzr').onclick=()=>{fit(g('glreg').value);draw()};
  g('glzi').onclick=()=>zoomAt(1.5,W/2,H/2);g('glzo').onclick=()=>zoomAt(1/1.5,W/2,H/2);
  g('glpre').onchange=e=>{preset(e.target.value);e.target.value=''};
  g('gladd').onclick=()=>{const used=new Set(layers.map(L=>L.lev));const lv=LEV.slice(1).find(l=>!used.has(l))||'500';layers.push({lev:lv,prm:'wind',col:RAMP[lv],on:true});rowsUI();save();draw()};
  g('glclr').onclick=()=>{layers=[];rowsUI();save();draw()};
  ['I','T','P','A','S','M','H'].forEach(s=>g('gs'+s).onchange=draw);g('gldense').onchange=draw;
  ['pan','pen','line','arr','txt','era'].forEach(t=>g('gt'+t).onclick=()=>setTool(t));
  g('gtundo').onclick=()=>{strokes.pop();saveStrokes();draw()};g('gtclear').onclick=()=>{if(strokes.length&&confirm('Clear the drawing on this chart?')){strokes=[];saveStrokes();draw()}};
  g('gtsave').onclick=savePic;
  g('gtfull').onclick=()=>{const b=g('glbox');if(document.fullscreenElement)document.exitFullscreen();else if(b.requestFullscreen)b.requestFullscreen()};
  new ResizeObserver(()=>{if(!g('glob').hidden){size();draw()}}).observe(g('glview'));
  loadIndex()}
window.GLOB_DRAWN=()=>drawn.map(h=>[h.x,h.y,h.k,h.t]);
window.GLOB_SHOW=function(){g('glob').hidden=false;if(!ready)requestAnimationFrame(init);else{size();draw()}};
})();
</script>
"""
