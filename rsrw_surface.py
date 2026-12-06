#!/usr/bin/env python3
"""
rsrw_surface.py - surface (SYNOP) charts for the 'Upper-air Winds' tab of the RS/RW T-phi page.

Data, in this order:
  1. WMO WIS2 node of IMD (wis2box.imd.gov.in), collection 'surface-based-observations.synop'
     - decoded SYNOP values with station positions;
  2. if that gives nothing: the same SYNOP reports from the WMO GTS through Ogimet (raw FM-12 text, decoded here).
  3. METARs of India and neighbours from NOAA's Aviation Weather Center (decoded, with positions).
SYNOP and METAR are drawn as two see-through layers over one base map, so the page can show either or both.
Station plot (standard layout): wind barb (kt), total cloud (circle), present weather symbol (left),
temperature upper left, dew point lower left, MSL pressure upper right (last 3 digits, tenths of hPa),
24-hour pressure change right (hPa).
"""
import datetime as dt, json, math, re, time

WIS2_ITEMS = "https://wis2box.imd.gov.in/oapi/collections/urn:wmo:md:in-imd:surface-based-observations.synop/items"
WIS2_STATIONS = "https://wis2box.imd.gov.in/oapi/collections/stations/items"
OGIMET = "https://www.ogimet.com/cgi-bin/getsynop"
BLOCKS = ("42", "43")                       # India
HOURS = ("00", "03", "06", "09", "12", "15", "18", "21")
WIS2_NAMES = {                              # WIS2 parameter name -> our key
    'pressure_reduced_to_mean_sea_level': 'p', 'air_temperature': 't', 'dewpoint_temperature': 'td',
    'wind_direction': 'wd', 'wind_speed': 'ws', 'present_weather': 'ww', 'cloud_cover_total': 'cc',
    '24hour_pressure_change': 'dp24', 'horizontal_visibility': 'vis'}
_S = None


def _session():
    global _S
    if _S is None:
        import requests
        _S = requests.Session(); _S.headers.update({'User-Agent': 'rsrw-upper-air-charts (IMD RWFC New Delhi)'})
    return _S


def _num(v):
    try:
        v = float(v); return v if math.isfinite(v) else None
    except Exception:
        return None


# ------------------------------------------------------------------ 1. WIS2 (IMD node)
def _conv(key, val, units):
    u = (units or '').lower(); v = _num(val)
    if v is None: return None
    if key in ('t', 'td'):
        if u in ('k', 'kelvin') or v > 150: v -= 273.15
        return round(v, 1)
    if key in ('p', 'dp24'):
        if u == 'pa' or abs(v) > 2000 or (key == 'dp24' and u == 'pa'): v /= 100
        return round(v, 1)
    if key == 'ws':
        if u in ('m/s', 'm s-1', 'ms-1', 'm s**-1'): v *= 1.94384
        elif 'km' in u: v /= 1.852
        return round(v)
    if key == 'wd': return round(v) % 360 if v != 0 else 0
    if key == 'ww': return int(v)
    if key == 'cc': return v                      # per cent
    if key == 'vis': return v
    return v


def wis2_hour(when, log=print, max_seconds=240):
    """{idx: rec} for one synoptic hour from IMD's WIS2 node (empty dict if the node has nothing)."""
    t0 = time.time(); stn = {}
    iso = when.strftime('%Y-%m-%dT%H:00:00Z')
    for name, key in WIS2_NAMES.items():
        url, params = WIS2_ITEMS, {'f': 'json', 'datetime': iso, 'name': name, 'limit': 2000}
        while url and time.time() - t0 < max_seconds:
            r = _session().get(url, params=params, timeout=90)
            if r.status_code != 200: raise RuntimeError(f"WIS2 {r.status_code} {r.text[:120]}")
            j = r.json()
            for f in j.get('features', []):
                pr = f.get('properties', {}); wsi = str(pr.get('wigos_station_identifier', ''))
                idx = wsi.split('-')[-1]
                if not re.fullmatch(r'\d{5}', idx): continue
                rec = stn.setdefault(idx, {})
                if key in rec: continue                        # first value of a name only (lowest index)
                val = _conv(key, pr.get('value'), pr.get('units'))
                if val is not None: rec[key] = val
                if 'lat' not in rec:
                    c = (f.get('geometry') or {}).get('coordinates') or []
                    if len(c) >= 2: rec['lon'], rec['lat'] = round(float(c[0]), 3), round(float(c[1]), 3)
                    for m in pr.get('metadata') or []:
                        if isinstance(m, dict) and m.get('description') and not rec.get('n'):
                            rec['n'] = str(m['description']).strip(); break
            nxt = [l.get('href') for l in j.get('links', []) if l.get('rel') == 'next']
            url, params = (nxt[0], None) if nxt and j.get('features') else (None, None)
    out = {}
    for idx, rec in stn.items():
        if 'lat' not in rec or not any(k in rec for k in ('p', 't', 'ws')): continue
        if 'cc' in rec: rec['N'] = min(8, round(rec.pop('cc') / 12.5))
        rec['src'] = 'WIS2'; out[idx] = rec
    log(f"  surface {when:%Y-%m-%d %H} UTC: {len(out)} stations from WIS2 (IMD node)")
    return out


def wis2_positions():
    """{idx: (lat, lon, name)} of all IMD stations on the WIS2 node."""
    out = {}; url, params = WIS2_STATIONS, {'f': 'json', 'limit': 3000}
    while url:
        j = _session().get(url, params=params, timeout=90).json()
        for f in j.get('features', []):
            pr = f.get('properties', {}); idx = str(pr.get('wigos_station_identifier', f.get('id', ''))).split('-')[-1]
            c = (f.get('geometry') or {}).get('coordinates') or []
            if re.fullmatch(r'\d{5}', idx) and len(c) >= 2:
                out[idx] = (round(float(c[1]), 3), round(float(c[0]), 3), str(pr.get('name', idx)))
        nxt = [l.get('href') for l in j.get('links', []) if l.get('rel') == 'next']
        url, params = (nxt[0], None) if nxt and j.get('features') else (None, None)
    return out


ISD_HISTORY = "https://www.ncei.noaa.gov/pub/data/noaa/isd-history.csv"

def isd_positions():
    """{idx: (lat, lon, name)} of WMO stations in India from NOAA's station list (isd-history.csv)."""
    import csv, io
    r = _session().get(ISD_HISTORY, timeout=120); r.raise_for_status()
    best = {}
    for row in csv.DictReader(io.StringIO(r.text)):
        usaf, ctry = row.get('USAF', ''), row.get('CTRY', '')
        if ctry != 'IN' or not re.fullmatch(r'4[23]\d{3}0', usaf): continue
        try: la, lo = float(row['LAT']), float(row['LON'])
        except Exception: continue
        if not (5 <= la <= 38 and 66 <= lo <= 98): continue
        idx, end = usaf[:5], row.get('END', '')
        if idx not in best or end > best[idx][0]:
            best[idx] = (end, round(la, 3), round(lo, 3), row.get('STATION NAME', idx).strip().title())
    return {k: (v[1], v[2], v[3]) for k, v in best.items()}


OSCAR = "https://oscar.wmo.int/surface/rest/api/search/station"

def oscar_positions(territories=('IND',)):
    """{idx: (lat, lon, name)} from WMO OSCAR/Surface (stations with a WIGOS id 0-20000-0-<WMO index>)."""
    out = {}
    for ter in territories:
        r = _session().get(OSCAR, params={'territoryName': ter}, timeout=120); r.raise_for_status()
        j = r.json()
        rows = j if isinstance(j, list) else next((v for v in j.values() if isinstance(v, list)), [])
        for st in rows:
            if not isinstance(st, dict): continue
            ids = re.findall(r'0-20000-0-(\d{5})\b', json.dumps(st))
            la, lo = _num(st.get('latitude')), _num(st.get('longitude'))
            if not ids or la is None or lo is None or not (4 <= la <= 40 and 60 <= lo <= 100): continue
            for idx in set(ids): out.setdefault(idx, (round(la, 3), round(lo, 3), str(st.get('name', idx)).strip().title()))
    return out


# ------------------------------------------------------------------ 2. GTS via Ogimet: FM-12 SYNOP decoder
def decode_synop(text):
    """Decode one FM-12 land SYNOP ('AAXX YYGGi IIiii ...'). Returns (idx, rec) or (None, None)."""
    tk = text.replace('=', ' ').split()
    if 'AAXX' in tk: tk = tk[tk.index('AAXX'):]
    if len(tk) < 5 or tk[0] != 'AAXX' or not re.fullmatch(r'\d{4}[\d/]', tk[1]): return None, None
    iw = tk[1][4]; idx = tk[2]
    if not re.fullmatch(r'\d{5}', idx) or 'NIL' in tk[3:5]: return None, None
    end = len(tk)
    for k in ('333', '444', '555'):
        if k in tk[3:]: end = min(end, tk.index(k, 3))
    s1, s3 = tk[3:end], (tk[tk.index('333', 3) + 1:] if '333' in tk[3:] else [])
    if len(s1) < 2: return None, None
    rec = {}; ix = s1[0][1] if len(s1[0]) == 5 else '/'
    vv = s1[0][3:5] if len(s1[0]) == 5 else '//'
    if vv.isdigit():                                               # horizontal visibility, km
        v = int(vv)
        km = v / 10 if v <= 50 else (v - 50 if 56 <= v <= 80 else (30 + (v - 80) * 5 if 81 <= v <= 88 else
             (70 if v == 89 else {90: 0.04, 91: 0.05, 92: 0.2, 93: 0.5, 94: 1, 95: 2, 96: 4, 97: 10, 98: 20, 99: 50}.get(v))))
        if km is not None: rec['vis'] = round(km, 2)
    g = s1[1]
    if len(g) == 5:
        if g[0].isdigit(): rec['N'] = int(g[0])
        dd, ff = g[1:3], g[3:5]
        if dd.isdigit() and ff.isdigit():
            ff = int(ff); i = 2
            if ff == 99 and len(s1) > 2 and s1[2].startswith('00') and s1[2][2:].isdigit(): ff = int(s1[2][2:])
            if dd != '99':
                kt = ff if iw in '34' else ff * 1.94384
                rec['wd'] = int(dd) * 10 % 360 if int(dd) != 0 else 0; rec['ws'] = round(kt)
                if int(dd) > 36: rec.pop('wd'); rec.pop('ws')
    last = 0
    for g in s1[2:]:
        if len(g) != 5 or not g[0].isdigit(): continue
        k = int(g[0])
        if k <= last: continue                                     # groups come in order 1..9
        last = k; b = g[1:]
        if k == 1 and b[0] in '01' and b[1:].isdigit():
            rec['t'] = (-1 if b[0] == '1' else 1) * int(b[1:]) / 10
        elif k == 2 and b[0] in '01' and b[1:].isdigit():
            rec['td'] = (-1 if b[0] == '1' else 1) * int(b[1:]) / 10
        elif k == 4 and b[0] in '09' and b.isdigit():
            v = int(b) / 10; rec['p'] = round(v + 1000 if v < 500 else v, 1)
        elif k == 6 and b[:3].isdigit() and b[3] in '123456789':
            rr = _rain(b[:3])
            if rr is not None: rec['rr'], rec['rr_h'] = rr, {'1': 6, '2': 12, '3': 18, '4': 24, '5': 1, '6': 2, '7': 3, '8': 9, '9': 15}[b[3]]
        elif k == 7 and ix in '14' and b[:2].isdigit():
            rec['ww'] = int(b[:2])
    last = 0
    for g in s3:                                                   # section 3: max / min temperature, 24-h rainfall
        if g == '555': break
        if len(g) != 5 or not g[0].isdigit(): continue
        k = int(g[0])
        if k <= last: continue
        last = k; b = g[1:]
        if k == 1 and b[0] in '01' and b[1:].isdigit():
            rec['tx'] = (-1 if b[0] == '1' else 1) * int(b[1:]) / 10
        elif k == 2 and b[0] in '01' and b[1:].isdigit():
            rec['tn'] = (-1 if b[0] == '1' else 1) * int(b[1:]) / 10
        elif k == 6 and b[:3].isdigit() and b[3] in '123456789' and 'rr' not in rec:
            rr = _rain(b[:3])
            if rr is not None: rec['rr'], rec['rr_h'] = rr, {'1': 6, '2': 12, '3': 18, '4': 24, '5': 1, '6': 2, '7': 3, '8': 9, '9': 15}[b[3]]
        elif k == 7 and b.isdigit():
            rec['rr24'] = 0.0 if b == '9999' else int(b) / 10
    for g in s3:
        if g == '555': break
        if re.fullmatch(r'5[89]\d{3}', g):
            rec['dp24'] = (1 if g[1] == '8' else -1) * int(g[2:]) / 10; break
    if 'rr24' not in rec and rec.get('rr_h') == 24: rec['rr24'] = rec['rr']
    if 't' in rec and 'td' in rec and rec['td'] > rec['t'] + 0.5: rec.pop('td')      # obvious coding error
    return idx, rec


def _rain(rrr):
    v = int(rrr)
    if v <= 988: return float(v)
    if v == 990: return 0.0                                        # trace
    if v >= 991: return round((v - 990) / 10, 1)
    return None


def ogimet_hour(when, positions, log=print):
    """{idx: rec} for one hour from Ogimet (WMO GTS reports), blocks 42 and 43."""
    out = {}; nopos = set(); stamp = when.strftime('%Y%m%d%H00')
    for blk in BLOCKS:
        r = _session().get(OGIMET, params={'block': blk, 'begin': stamp, 'end': stamp}, timeout=120)
        if r.status_code != 200 or 'Status' in r.text[:20]:
            raise RuntimeError(f"Ogimet {r.status_code} {r.text[:120]}")
        for line in r.text.splitlines():
            parts = line.split(',', 6)
            if len(parts) < 7: continue
            idx, rec = decode_synop(parts[6])
            if not idx or not rec: continue
            pos = positions.get(idx)
            if not pos: nopos.add(idx); continue
            rec['lat'], rec['lon'] = pos[0], pos[1]; rec['n'] = pos[2] if len(pos) > 2 else idx
            rec['src'] = 'GTS'; out[idx] = rec
        time.sleep(3)                                              # be polite to Ogimet
    log(f"  surface {when:%Y-%m-%d %H} UTC: {len(out)} stations from the WMO GTS (Ogimet)"
        + (f"; {len(nopos)} more without a known position ({', '.join(sorted(nopos)[:12])}{' ...' if len(nopos) > 12 else ''})" if nopos else ""))
    return out


def fetch_hour(when, positions, log=print):
    """Surface observations of one synoptic hour; WIS2 first, then GTS/Ogimet."""
    try:
        d = wis2_hour(when, log)
        if len(d) >= 20: return d, 'WMO WIS2 (IMD node)'
    except Exception as e:
        log(f"  surface {when:%Y-%m-%d %H} UTC: WIS2 not available ({str(e)[:120]})")
    try:
        d = ogimet_hour(when, positions, log)
        if d: return d, 'WMO GTS (via Ogimet)'
    except Exception as e:
        log(f"  surface {when:%Y-%m-%d %H} UTC: GTS/Ogimet not available ({str(e)[:120]})")
    return {}, ''


# ------------------------------------------------------------------ 3. METAR (NOAA Aviation Weather Center, decoded)
AWC_METAR = "https://aviationweather.gov/api/data/metar"
METAR_BBOX = "4,60,38,100"                   # minLat,minLon,maxLat,maxLon: India and neighbours
_METAR_CACHE = {}

def metar_around(when):
    """METAR/SPECI in the box for the hour ending 10 min after `when` (one request per synoptic hour)."""
    key = when.strftime('%Y%m%d%H')
    if key not in _METAR_CACHE:
        end = when + dt.timedelta(minutes=10)
        r = _session().get(AWC_METAR, params={'bbox': METAR_BBOX, 'format': 'json', 'hours': 1,
                                              'date': end.strftime('%Y%m%d_%H%M')}, timeout=120)
        if r.status_code == 204: _METAR_CACHE[key] = []
        elif r.status_code != 200: raise RuntimeError(f"AWC {r.status_code} {r.text[:120]}")
        else: _METAR_CACHE[key] = r.json() if r.text.strip() else []
    return _METAR_CACHE[key]

_WX = [  # METAR weather group -> WMO present weather code (ww) for the symbol; first match wins
    (r'\+TS(RA|SH|GR|GS)', 97), (r'TS(RA|SH|GR|GS)', 95), (r'TS', 17), (r'\+SHRA', 82), (r'SHRA', 80), (r'\+RA', 65),
    (r'-RA', 61), (r'RA', 63), (r'\+DZ', 55), (r'-DZ', 51), (r'DZ', 53), (r'\+SN|SN', 71), (r'GR|GS', 89),
    (r'SQ', 18), (r'FC', 19), (r'(DS|SS)', 31), (r'(MI|BC|PR)FG', 11), (r'FZFG|FG', 45), (r'BR', 10),
    (r'DU|SA', 6), (r'HZ', 5), (r'FU', 4)]
def metar_ww(wx):
    if not wx: return None
    for w in str(wx).split():
        if w.startswith('VC') or w.startswith('RE'): continue
        for pat, code in _WX:
            if re.search(pat, w): return code
    return None

_COVER = {'SKC': 0, 'CLR': 0, 'NSC': 0, 'NCD': 0, 'CAVOK': 0, 'FEW': 2, 'SCT': 4, 'BKN': 6, 'OVC': 8, 'VV': 9}
def metar_hour(when, log=print):
    """{ICAO: rec} for one synoptic hour: each station's METAR nearest to HH:00 (from HH-35 min to HH+10 min)."""
    t0 = when.replace(tzinfo=dt.timezone.utc).timestamp(); best = {}
    allm = metar_around(when)
    for m in allm:
        try: ot = float(m.get('obsTime'))
        except Exception: continue
        if not (-35 * 60 <= ot - t0 <= 10 * 60): continue
        ic = m.get('icaoId')
        if not ic or m.get('lat') is None: continue
        if ic not in best or abs(ot - t0) < abs(float(best[ic]['obsTime']) - t0): best[ic] = m
    out = {}
    for ic, m in best.items():
        rec = {'lat': round(float(m['lat']), 3), 'lon': round(float(m['lon']), 3), 'n': ic, 'src': 'METAR'}
        for k, kk in (('temp', 't'), ('dewp', 'td')):
            v = _num(m.get(k))
            if v is not None: rec[kk] = round(v, 1)
        p = _num(m.get('slp')) or _num(m.get('altim'))
        if p is not None and 850 < p < 1080: rec['p'] = round(p, 1)
        wd, ws = m.get('wdir'), _num(m.get('wspd'))
        if ws is not None and (_num(wd) is not None or ws == 0):          # variable (VRB) wind: no barb
            rec['ws'] = round(ws); rec['wd'] = int(_num(wd)) % 360 if _num(wd) is not None else 0
        ww = metar_ww(m.get('wxString'))
        if ww is not None: rec['ww'] = ww
        raw = str(m.get('rawOb', ''))
        covers = [_COVER.get(str(c.get('cover', '')).upper()) for c in (m.get('clouds') or []) if isinstance(c, dict)]
        covers = [c for c in covers if c is not None]
        if 'CAVOK' in raw: covers.append(0)
        if covers: rec['N'] = max(covers)
        rec['raw'] = raw[:200]
        out[ic] = rec
    log(f"  METAR {when:%Y-%m-%d %H} UTC: {len(out)} stations (NOAA Aviation Weather Center; {len(allm)} reports received)")
    return out


# ------------------------------------------------------------------ maps: one base map + see-through station layers
FIGSIZE, DPI, AX_RECT = (16, 15.4), 160, [0.035, 0.085, 0.93, 0.85]

def _save(fig, png, transparent=False):
    import io, os
    import matplotlib.pyplot as plt
    os.makedirs(os.path.dirname(png), exist_ok=True)
    buf = io.BytesIO(); fig.savefig(buf, format='png', dpi=DPI, transparent=transparent); plt.close(fig)
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(buf.getvalue()))
        if transparent: im.convert('RGBA').quantize(256, method=Image.Quantize.FASTOCTREE).save(png, optimize=True)
        else: im.convert('RGB').quantize(256, method=Image.Quantize.MEDIANCUT).save(png, optimize=True)
    except Exception:
        open(png, 'wb').write(buf.getvalue())

def draw_base(png, base, extent):
    """The map under the surface station layers: land, sea, borders, grid, legend (same frame as the layers)."""
    import matplotlib; matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    import cartopy.crs as ccrs
    pc = ccrs.PlateCarree()
    fig = plt.figure(figsize=FIGSIZE, dpi=DPI)
    ax = fig.add_axes(AX_RECT, projection=pc)
    ax.set_extent(extent, pc); ax.set_facecolor('#e3eff8')
    ax.add_geometries(base['land'], pc, fc='#f7f4ec', ec='none', zorder=0)
    ax.add_geometries(base['state'], pc, fc='none', ec='#c4bfb3', lw=0.35, zorder=1)
    ax.add_geometries(base['ctry'], pc, fc='none', ec='#555555', lw=0.8, zorder=1)
    ax.add_geometries(base['coast'], pc, fc='none', ec='#4a6a85', lw=0.6, zorder=1)
    gl = ax.gridlines(draw_labels=True, xlocs=range(60, 101, 5), ylocs=range(5, 40, 5),
                      lw=0.4, color='#8899aa', alpha=0.5, ls='--')
    gl.top_labels = gl.right_labels = False
    gl.xlabel_style = gl.ylabel_style = {'size': 8, 'color': '#445566'}
    fig.text(0.035, 0.962, "Surface chart", fontsize=17, fontweight='bold', color='#14202b')
    fig.text(0.965, 0.962, "RWFC New Delhi, IMD", fontsize=9, color='#778899', ha='right')
    fig.text(0.035, 0.06, "Station plot:  wind barb in knots (half barb 5 kt, full barb 10 kt, pennant 50 kt);  circle = total cloud (oktas);  "
             "present weather symbol to the left (red).   SYNOP: round station, black barb.   METAR: square station, orange barb, ICAO code below.",
             fontsize=8.3, color='#334455')
    fig.text(0.035, 0.045, "Temperature °C upper left (red);  dew point °C lower left (green);  "
             "pressure upper right (blue, last 3 digits in tenths of hPa: 123 = 1012.3, 987 = 998.7; SYNOP: MSL pressure, METAR: sea-level "
             "pressure or QNH);  24-hour pressure change hPa right (purple, SYNOP).", fontsize=8.3, color='#334455')
    _save(fig, png)

def draw_layer(data, png, extent, kind='SYNOP'):
    """Transparent layer with the station plots only (kind 'SYNOP' or 'METAR'); lies exactly on the base map."""
    import matplotlib; matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    import cartopy.crs as ccrs
    try:
        from metpy.plots.wx_symbols import current_weather, sky_cover, wx_symbol_font
    except ImportError:
        import subprocess, sys
        subprocess.run([sys.executable, '-m', 'pip', 'install', '-q', 'metpy'], check=False)
        from metpy.plots.wx_symbols import current_weather, sky_cover, wx_symbol_font   # WMO weather symbol font
    met = kind == 'METAR'
    pc = ccrs.PlateCarree()
    fig = plt.figure(figsize=FIGSIZE, dpi=DPI); fig.patch.set_alpha(0)
    ax = fig.add_axes(AX_RECT, projection=pc)
    ax.set_extent(extent, pc); ax.patch.set_alpha(0); ax.spines['geo'].set_visible(False)
    recs = [r for r in data.values() if r.get('lat') is not None and
            extent[0] <= r['lon'] <= extent[1] and extent[2] <= r['lat'] <= extent[3]]
    fs = 5.6
    def txt(r, dx, dy, s, col, ha, va, **k):
        size = k.pop('size', fs); fp = k.pop('fontproperties', None)
        if fp is not None: fp = fp.copy(); fp.set_size(size); k['fontproperties'] = fp
        else: k['fontsize'] = size
        ax.annotate(s, (r['lon'], r['lat']), xytext=(dx, dy), textcoords='offset points', ha=ha, va=va,
                    color=col, zorder=7, annotation_clip=True, **k)
    u, v, bx, by = [], [], [], []
    for r in recs:
        N = r.get('N')
        if met:
            ax.plot(r['lon'], r['lat'], 's', ms=3.6 if N is None else 4.6, mfc='white', mec='#c0560f', mew=0.8,
                    transform=pc, zorder=6)
            if N is not None and N >= 6: ax.plot(r['lon'], r['lat'], 's', ms=2.4, color='#c0560f', transform=pc, zorder=6)
            txt(r, 0, -5.5, r.get('n', ''), '#c0560f', 'center', 'top', size=4.6)
        elif N is not None and 0 <= N <= 9:
            txt(r, 0, 0, sky_cover(int(N)), '#222', 'center', 'center', size=7.5, fontproperties=wx_symbol_font)
        else:
            ax.plot(r['lon'], r['lat'], 'o', ms=1.4, color='#333', transform=pc, zorder=6)
        if r.get('t') is not None: txt(r, -3.5, 2.5, f"{r['t']:.0f}", '#c0392b', 'right', 'bottom')
        if r.get('td') is not None: txt(r, -3.5, -2.5, f"{r['td']:.0f}", '#1a7a3a', 'right', 'top')
        if r.get('p') is not None and 850 < r['p'] < 1080:
            txt(r, 3.5, 2.5, format(10 * r['p'], '.0f')[-3:], '#1f4e9a', 'left', 'bottom')
        if r.get('dp24') is not None and abs(r['dp24']) < 30:
            txt(r, 4.5, -1.5, f"{r['dp24']:+.1f}", '#7b1fa2', 'left', 'top', size=5.0)
        ww = r.get('ww')
        if ww is not None and 4 <= ww <= 99:                       # 00-03 (no significant weather) are not plotted
            txt(r, -9.5, 0, current_weather(int(ww)), '#b03a2e', 'right', 'center', size=8,
                fontproperties=wx_symbol_font)
        if r.get('ws') is not None:
            d = math.radians(r.get('wd', 0)); bx.append(r['lon']); by.append(r['lat'])
            u.append(-r['ws'] * math.sin(d)); v.append(-r['ws'] * math.cos(d))
    if bx:
        ax.barbs(bx, by, u, v, length=5.0, linewidth=0.75, color='#c0560f' if met else '#111',
                 sizes=dict(emptybarb=0.0, spacing=0.16, height=0.42), transform=pc, zorder=5)
    _save(fig, png, transparent=True)
    return len(recs)


def recent_hours(now=None, back_hours=30, delay_minutes=50):
    """Synoptic hours of the last `back_hours` whose reports should be in (newest last)."""
    now = now or dt.datetime.utcnow(); out = []
    t = (now - dt.timedelta(minutes=delay_minutes)).replace(minute=0, second=0, microsecond=0)
    t -= dt.timedelta(hours=t.hour % 3)
    while now - t <= dt.timedelta(hours=back_hours):
        out.append(t); t -= dt.timedelta(hours=3)
    return sorted(out)
