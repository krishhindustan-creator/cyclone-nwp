#!/usr/bin/env python3
"""
rsrw_winds.py - 'Upper-air Winds' tab for the IMD RS/RW T-phi page.

For every ascent (00 and 12 UTC) one India map per standard pressure level
(925, 850, 700, 500, 400, 300, 250, 200, 150, 100 hPa) with every RS/RW station plotted:
    wind barb (kt)            at the station
    temperature (deg C)       upper left, red
    geopotential height (dam) upper right, blue
    dew-point depression (C)  lower left, green
for manual chart analysis (streamlines, troughs/ridges, jets, LLJ).

How it works (hooked into rsrw_tphigrams.py by rsrw_winds.install(globals()), like rsrw_delhi.py):
  1. Every sounding that is read for a T-phi gram is also interpolated to the standard levels
     (wind as u/v in log-pressure) and saved in <out>/winds_data/<YYYYMMDD_HH>.json.
  2. When the web page is published, that is merged with the copy already on the web page
     (stations that reported in an earlier run are kept), the maps are drawn and uploaded to
     winds/<YYYYMMDD_HH>Z/<level>.png, with winds/index.json listing what is there.
  3. The page gets a tab 'Upper-air Winds': pick date, 00/12 UTC and level. Link: #wind-500.
If anything here fails, the normal T-phi pipeline carries on without the tab.
"""
import base64, datetime as dt, hashlib, io, json, math, os, re, subprocess, sys, time, zipfile

LEVELS = [925, 850, 700, 600, 500, 400, 300, 250, 200, 150, 100]   # hPa
KEEP_DAYS = 45                    # days of maps viewable on the web page (GitHub pages hold ~1 GB); older months become zip downloads
ARCHIVE_TAG = 'upper-air-winds-archive'   # GitHub release holding the monthly zip files
EXTENT = [60, 100, 4, 38]         # lon0, lon1, lat0, lat1
DATA_DIR = 'winds_data'           # inside the output folder
WEB_DIR = 'winds_web'             # local copies of the maps
NE_DIR = 'ne_data'                # Natural Earth map outlines (downloaded once)

# Station positions (WMO index -> lat, lon). Positions found in the data files are added automatically.
COORDS = {
 "42027": (34.08, 74.83), "42071": (31.63, 74.87), "42079": (31.53, 76.90), "42101": (30.33, 76.47),
 "42111": (30.32, 78.03), "42123": (29.92, 73.88), "42165": (28.00, 73.30), "42182": (28.58, 77.20),
 "42309": (27.23, 94.12), "42314": (27.48, 95.02), "42339": (26.30, 73.02), "42348": (26.82, 75.80),
 "42361": (26.23, 78.25), "42369": (26.75, 80.88), "42379": (26.75, 83.37), "42399": (26.53, 88.72),
 "42410": (26.10, 91.58), "42452": (25.15, 75.85), "42475": (25.45, 81.73), "42492": (25.60, 85.10),
 "42587": (24.05, 84.07), "42591": (24.75, 84.95), "42619": (24.82, 92.80), "42623": (24.77, 93.90),
 "42634": (23.25, 69.67), "42647": (23.07, 72.63), "42667": (23.28, 77.35), "42675": (23.20, 79.95),
 "42701": (23.32, 85.32), "42724": (23.88, 91.25), "42809": (22.65, 88.45), "42840": (21.20, 72.83),
 "42867": (21.10, 79.05), "42875": (21.22, 81.67), "42886": (21.92, 84.08), "42895": (21.52, 86.93),
 "42971": (20.25, 85.83), "43003": (19.12, 72.85), "43014": (19.85, 75.40), "43041": (19.08, 82.03),
 "43063": (18.53, 73.85), "43110": (16.98, 73.33), "43117": (17.67, 75.90), "43128": (17.45, 78.47),
 "43150": (17.72, 83.23), "43185": (16.20, 81.15), "43192": (15.48, 73.82), "43243": (14.90, 79.98),
 "43279": (13.00, 80.18), "43285": (12.92, 74.88), "43295": (12.97, 77.58), "43311": (11.12, 72.73),
 "43333": (11.67, 92.72), "43346": (10.92, 79.83), "43353": (9.95, 76.27), "43369": (8.30, 73.15),
 "43371": (8.48, 76.95),
 "42056": (32.78, 74.83), "42516": (25.57, 91.88), "42706": (23.14, 87.04), "42726": (23.73, 92.76),
 "43049": (19.26, 84.90),
}
LEARNED = 'stations_coords_learned.json'

# barb colour by type of observation
SRC_STYLE = {'RSRW': dict(col='#111111', mk='o', ms=2.6, lab='RS/RW (radiosonde / radiowind)'),
             'PB':   dict(col='#c2185b', mk='^', ms=4.2, lab='Pilot balloon (PB)')}
# approximate heights of the levels (m, tropical atmosphere) - used for pilot balloons when no RS/RW height is near
STD_Z = {925: 800, 850: 1500, 700: 3150, 600: 4450, 500: 5850, 400: 7550, 300: 9650, 250: 10900, 200: 12400, 150: 14200, 100: 16600}

TOUCHED = set()        # 'YYYYMMDD_HH' slots that got new data in this run
_DRAWN = {}            # slot -> hash of the data last drawn (no redraw if nothing changed)
ARCHIVED = {}          # 'YYYY_MM' -> download link of that month's zip (filled from the GitHub release)


# ------------------------------------------------------------------ positions
def _learned():
    try: return {k: tuple(v) for k, v in json.load(open(LEARNED)).items()}
    except Exception: return {}

def position(idx):
    if idx in COORDS: return COORDS[idx]
    return _learned().get(idx)

def learn_position(idx, data):
    """Look for 'Latitude 28.58 / Longitude 77.20' style lines inside the downloaded file (unknown stations only)."""
    if idx in COORDS or not data: return
    texts = []
    try:
        if data[:2] == b'PK':
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                for n in z.namelist():
                    if n.lower().endswith('.txt'): texts.append(z.read(n)[:4000].decode('utf-8', 'ignore'))
        else:
            texts.append(data[:4000].decode('utf-8', 'ignore'))
    except Exception:
        return
    for t in texts:
        a = re.search(r'Lat(?:itude)?[^0-9\-\n]{0,15}(-?\d{1,2}(?:\.\d+)?)\s*([NS])?', t, re.I)
        b = re.search(r'Lon(?:gitude)?[^0-9\-\n]{0,15}(-?\d{2,3}(?:\.\d+)?)\s*([EW])?', t, re.I)
        if a and b:
            la, lo = float(a[1]), float(b[1])
            if 4 <= la <= 40 and 65 <= lo <= 100:
                d = _learned(); d[idx] = (round(la, 2), round(lo, 2))
                json.dump(d, open(LEARNED, 'w'), indent=0)
                print(f"  winds: position of {idx} read from its file: {la:.2f}N {lo:.2f}E")
            return


# ------------------------------------------------------------------ sounding -> standard levels
def levels_from_sounding(S):
    """{level: [dir_deg, speed_kt, height_gpm, T_C, Td_C]} for the standard levels inside the ascent.
    Wind is interpolated as u/v in log-pressure, using only levels with a real wind report."""
    import numpy as np
    P, T, Td, Z, D, Sp = (np.asarray(S[k], float) for k in ('p', 't', 'td', 'z', 'd', 's'))
    lnP = np.log(P)
    # parse_sounding() turns missing winds into 0/0: above 850 hPa a 0/0 wind is treated as missing
    wok = np.isfinite(D) & np.isfinite(Sp) & (Sp < 120) & ~((D == 0) & (Sp == 0) & (P < 850))
    u = -Sp * np.sin(np.radians(D)); v = -Sp * np.cos(np.radians(D))
    out = {}
    for L in LEVELS:
        if L > P.max() or L < P.min(): continue                        # below the surface or above the burst
        lnL = math.log(L)
        at = lambda arr, m=None: float(np.interp(lnL, lnP[::-1] if m is None else lnP[m][::-1],
                                                 arr[::-1] if m is None else arr[m][::-1]))
        rec = [None, None, None, None, None]
        if wok.sum() >= 2 and np.min(np.abs(lnP[wok] - lnL)) <= 0.08:   # a wind report within ~8 % of p
            uu, vv = at(u, wok), at(v, wok)
            spd = math.hypot(uu, vv) * 1.94384
            rec[0] = round(math.degrees(math.atan2(-uu, -vv)) % 360) if spd >= 0.5 else 0
            rec[1] = round(spd)
        if np.isfinite(Z).sum() >= 2: rec[2] = round(at(Z))
        rec[3] = round(at(T), 1); rec[4] = round(at(Td), 1)
        out[str(L)] = rec
    return out


# ------------------------------------------------------------------ local data files
def _slot(date, hour): return f"{date.replace('-', '')}_{hour}"

def _data_path(out, slot):
    os.makedirs(os.path.join(out, DATA_DIR), exist_ok=True)
    return os.path.join(out, DATA_DIR, slot + '.json')

def _load(path):
    try:
        d = json.load(open(path, encoding='utf-8'))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}

def save_station(out, date, hour, idx, name, S):
    slot = _slot(date, hour); p = _data_path(out, slot); d = _load(p)
    d[idx] = {'n': name, 'L': levels_from_sounding(S)}
    json.dump(d, open(p, 'w', encoding='utf-8'), separators=(',', ':'))
    TOUCHED.add(slot)


# ------------------------------------------------------------------ map drawing
def _cartopy():
    try:
        import cartopy  # noqa
    except ImportError:
        print("  winds: installing cartopy (map library) ...")
        subprocess.run([sys.executable, '-m', 'pip', 'install', '-q', 'cartopy'], check=False)
    import cartopy.crs as ccrs
    from cartopy.io.shapereader import Reader
    return ccrs, Reader

def _ne(kind_name):
    """Natural Earth 10 m shapefile (India's view of borders: admin_0_countries_ind), downloaded once."""
    import urllib.request
    os.makedirs(NE_DIR, exist_ok=True)
    name = kind_name.split('/')[1]; shp = os.path.join(NE_DIR, name + '.shp')
    if not os.path.exists(shp):
        z = os.path.join(NE_DIR, name + '.zip')
        for attempt in range(3):
            try:
                urllib.request.urlretrieve(f"https://naciscdn.org/naturalearth/10m/{kind_name}.zip", z); break
            except Exception:
                if attempt == 2: raise
        with zipfile.ZipFile(z) as f: f.extractall(NE_DIR)
    return shp

_BASE = {}
def _geoms():
    if not _BASE:
        from shapely.geometry import box
        ccrs, Reader = _cartopy(); bb = box(EXTENT[0] - 2, EXTENT[2] - 2, EXTENT[1] + 2, EXTENT[3] + 2)
        for key, nm in (('land', 'physical/ne_10m_land'), ('coast', 'physical/ne_10m_coastline'),
                        ('ctry', 'cultural/ne_10m_admin_0_countries_ind'),
                        ('state', 'cultural/ne_10m_admin_1_states_provinces')):
            geoms = []
            for rec in Reader(_ne(nm)).records():
                if key == 'state' and rec.attributes.get('adm0_a3') not in ('IND',): continue
                g = rec.geometry
                if g is not None and g.intersects(bb): geoms.append(g.intersection(bb))
            _BASE[key] = geoms
    return _BASE

def _level_height(data, level, la, lo):
    """Height (m) of a pressure level at (la, lo): inverse-distance mean of the 4 nearest RS/RW heights, else STD_Z."""
    near = []
    for idx, rec in data.items():
        if rec.get('src', 'RSRW') != 'RSRW': continue
        lv = (rec.get('L') or {}).get(str(level)); pos = position(idx)
        if lv is None or lv[2] is None or pos is None: continue
        dd = math.hypot(pos[0] - la, (pos[1] - lo) * math.cos(math.radians(la)))
        near.append((dd, lv[2]))
    near.sort()
    if near and near[0][0] < 8:
        w = [(1 / max(d, 0.3) ** 2, z) for d, z in near[:4]]
        return sum(a * z for a, z in w) / sum(a for a, _ in w)
    return STD_Z[level]

def pilot_levels(data, rec, la, lo):
    """Pilot balloon winds (heights) -> {level: [dir, kt, None, None, None]} at the height of each pressure level."""
    obs = sorted((h, d, s) for h, d, s in rec.get('Hw', []) if h is not None and d is not None and s is not None)
    out = {}
    if len(obs) < 1: return out
    H = [o[0] for o in obs]
    for L in LEVELS:
        z = _level_height(data, L, la, lo)
        if z < H[0] - 150 or z > H[-1] + 150: continue                 # below the first / above the last report
        j = min(range(len(H)), key=lambda k: abs(H[k] - z))
        if abs(H[j] - z) > 600: continue                               # no report within 600 m of the level
        k = j + 1 if (H[j] < z and j + 1 < len(H)) else (j - 1 if (H[j] > z and j > 0) else j)
        a, b = obs[min(j, k)], obs[max(j, k)]
        f = 0 if b[0] == a[0] else min(1, max(0, (z - a[0]) / (b[0] - a[0])))
        ua, va = -a[2] * math.sin(math.radians(a[1])), -a[2] * math.cos(math.radians(a[1]))
        ub, vb = -b[2] * math.sin(math.radians(b[1])), -b[2] * math.cos(math.radians(b[1]))
        u, v = ua + f * (ub - ua), va + f * (vb - va); spd = math.hypot(u, v)
        out[str(L)] = [round(math.degrees(math.atan2(-u, -v)) % 360) if spd >= 0.5 else 0, round(spd), None, None, None]
    return out

def add_pilot(out, date, hour, idx, name, obs, lat=None, lon=None):
    """Store one pilot balloon ascent. obs = [(height_m above MSL, direction_deg, speed_kt), ...].
    (Called by the pilot balloon reader once the data source is known.)"""
    slot = _slot(date, hour); p = _data_path(out, slot); d = _load(p)
    rec = {'n': name, 'src': 'PB', 'Hw': [[round(h), round(dd), round(s)] for h, dd, s in obs]}
    if lat is not None and lon is not None: rec['pos'] = [round(lat, 2), round(lon, 2)]
    if idx in d and d[idx].get('src', 'RSRW') == 'RSRW': return       # an RS/RW ascent of the same station wins
    d[idx] = rec
    json.dump(d, open(p, 'w', encoding='utf-8'), separators=(',', ':'))
    TOUCHED.add(slot)

def draw_level(data, slot, level, png):
    import numpy as np
    import matplotlib; matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from matplotlib.lines import Line2D
    ccrs, _ = _cartopy(); G = _geoms(); pc = ccrs.PlateCarree()
    d = dt.datetime.strptime(slot, '%Y%m%d_%H')
    fig = plt.figure(figsize=(12, 11.6), dpi=150)
    ax = fig.add_axes([0.04, 0.10, 0.92, 0.82], projection=pc)
    ax.set_extent(EXTENT, pc); ax.set_facecolor('#e3eff8')
    ax.add_geometries(G['land'], pc, fc='#f7f4ec', ec='none', zorder=0)
    ax.add_geometries(G['state'], pc, fc='none', ec='#b9b4a8', lw=0.35, zorder=1)
    ax.add_geometries(G['ctry'], pc, fc='none', ec='#555555', lw=0.8, zorder=1)
    ax.add_geometries(G['coast'], pc, fc='none', ec='#4a6a85', lw=0.6, zorder=1)
    gl = ax.gridlines(draw_labels=True, xlocs=range(60, 101, 5), ylocs=range(5, 40, 5),
                      lw=0.4, color='#8899aa', alpha=0.6, ls='--')
    gl.top_labels = gl.right_labels = False
    gl.xlabel_style = gl.ylabel_style = {'size': 8, 'color': '#445566'}

    plotted, nowind, nopos = [], [], []
    groups = {}                                                   # source -> lists for barbs
    for idx, rec in sorted(data.items()):
        src = rec.get('src', 'RSRW') if rec.get('src') in SRC_STYLE else 'RSRW'; st = SRC_STYLE[src]
        pos = tuple(rec['pos']) if rec.get('pos') else position(idx)
        if src == 'PB':
            lv = pilot_levels(data, rec, *pos).get(str(level)) if pos else (['?'] if rec.get('Hw') else None)
        else:
            lv = (rec.get('L') or {}).get(str(level))
        if lv is None: continue                                   # level not reached by this ascent
        if pos is None: nopos.append(rec.get('n', idx)); continue
        la, lo = pos
        if not (EXTENT[0] <= lo <= EXTENT[1] and EXTENT[2] <= la <= EXTENT[3]): continue
        wd, ws, z, t, td = lv
        ax.plot(lo, la, st['mk'], ms=st['ms'], color=st['col'], zorder=6, transform=pc)
        if ws is None:
            nowind.append(rec.get('n', idx))
            ax.plot(lo, la, 'x', ms=5, mew=0.9, color='#888', zorder=6, transform=pc)
        elif ws < 2.5:
            ax.plot(lo, la, 'o', ms=7, mfc='none', mec=st['col'], mew=0.9, zorder=6, transform=pc)   # calm
        else:
            u = -ws * math.sin(math.radians(wd)); v = -ws * math.cos(math.radians(wd))
            g = groups.setdefault(st['col'], [[], [], [], []])
            g[0].append(lo); g[1].append(la); g[2].append(u); g[3].append(v)
        kw = dict(textcoords='offset points', fontsize=6.6, zorder=7, fontweight='bold',
                  bbox=dict(boxstyle='square,pad=0.05', fc='#ffffff', ec='none', alpha=0.55))
        if t is not None: ax.annotate(f"{t:.0f}", (lo, la), xytext=(-5, 3), ha='right', va='bottom', color='#c0392b', **kw)
        if z is not None: ax.annotate(f"{z / 10:.0f}", (lo, la), xytext=(5, 3), ha='left', va='bottom', color='#1f4e9a', **kw)
        if t is not None and td is not None and t > -40:
            ax.annotate(f"{t - td:.0f}", (lo, la), xytext=(-5, -3), ha='right', va='top', color='#1a7a3a', **kw)
        ax.annotate(re.sub(r'\s*\(.*', '', rec.get('n', idx)).title(), (lo, la), xytext=(4, -4), ha='left', va='top',
                    textcoords='offset points', fontsize=5.2, color='#666' if src == 'RSRW' else st['col'], zorder=7)
        plotted.append((idx, src))
    for col, (x, y, u, v) in groups.items():
        ax.barbs(x, y, u, v, length=5.8, linewidth=0.95, barbcolor=col, flagcolor=col,
                 sizes=dict(emptybarb=0.0, spacing=0.16, height=0.42), transform=pc, zorder=5)

    fig.text(0.04, 0.955, f"Upper-air chart  {level} hPa", fontsize=17, fontweight='bold', color='#14202b')
    n_pb = sum(1 for _, s in plotted if s == 'PB')
    fig.text(0.04, 0.932, f"IMD upper-air observations, {d:%H} UTC {d.day} {d:%B %Y}  ·  {len(plotted) - n_pb} RS/RW"
             + (f" + {n_pb} pilot balloon" if n_pb else "") + " stations plotted", fontsize=11, color='#445566')
    fig.text(0.96, 0.955, "RWFC New Delhi, IMD", fontsize=9, color='#778899', ha='right')
    handles = [Line2D([], [], color=v['col'], marker=v['mk'], ms=6, lw=2.2, label=v['lab']) for v in SRC_STYLE.values()]
    handles += [Line2D([], [], marker='o', ls='none', mfc='none', mec='#222', ms=7, label='calm'),
                Line2D([], [], marker='x', ls='none', color='#888', ms=6, label='no wind report')]
    fig.legend(handles=handles, loc='lower left', bbox_to_anchor=(0.04, 0.045), ncol=4, fontsize=8.5, frameon=False,
               handlelength=1.6, columnspacing=1.2)
    fig.text(0.04, 0.03, "Barbs in knots (half barb 5 kt, full barb 10 kt, pennant 50 kt).   Around each station:  "
             "temperature °C upper left (red),  height in dam upper right (blue),  dew-point depression °C lower left (green).",
             fontsize=8, color='#334455')
    miss = []
    if nowind: miss.append("no wind at this level: " + ", ".join(n.title() for n in nowind))
    if nopos: miss.append("position unknown (not plotted): " + ", ".join(n.title() for n in nopos))
    if miss: fig.text(0.04, 0.012, ";  ".join(miss)[:260], fontsize=7, color='#996633')
    os.makedirs(os.path.dirname(png), exist_ok=True)
    buf = io.BytesIO(); fig.savefig(buf, format='png', dpi=150); plt.close(fig)
    try:                                                          # 256-colour PNG: ~4x smaller, barbs stay sharp
        from PIL import Image
        Image.open(io.BytesIO(buf.getvalue())).convert('RGB').quantize(256, method=Image.Quantize.MEDIANCUT) \
             .save(png, optimize=True)
    except Exception:
        open(png, 'wb').write(buf.getvalue())
    return len(plotted)


# ------------------------------------------------------------------ web page files
def _remote_json(gh, branch, path):
    try:
        r = gh.call('GET', gh.rp('/contents/' + path), params={'ref': branch})
    except RuntimeError as e:
        if ' 404 ' in str(e): return None
        raise
    raw = base64.b64decode(r['content']) if r.get('content') else \
          base64.b64decode(gh.call('GET', gh.rp('/git/blobs/' + r['sha']))['content'])
    return json.loads(raw.decode('utf-8'))

def _cutoff(): return (dt.date.today() - dt.timedelta(days=KEEP_DAYS)).strftime('%Y%m%d')

def keep_remote(path):
    """What stays on the web page (GitHub Actions starts empty, so this decides what is kept):
    winds.json (the plotted numbers) of every ascent - always, they are tiny;
    maps - inside KEEP_DAYS, and also older ones until their month is safely in a zip download."""
    if path in ('winds/sfc_stations.json', 'winds/sfc_base.png'): return True
    m = re.fullmatch(r'winds/(\d{8})_\d\dZ/([^/]+)', path)
    if not m: return False
    if m[2] == 'winds.json': return True
    return m[1] >= _cutoff() or f"{m[1][:4]}_{m[1][4:6]}" not in ARCHIVED


# ------------------------------------------------------------------ monthly zip downloads (GitHub release)
def _release(gh, create=False):
    try:
        return gh.call('GET', gh.rp(f'/releases/tags/{ARCHIVE_TAG}'))
    except RuntimeError as e:
        if ' 404 ' not in str(e) or not create: return None if ' 404 ' in str(e) else _raise(e)
    # the tag points at a tiny commit of its own, so it never holds old web-page files in the repository
    blob = gh.call('POST', gh.rp('/git/blobs'), json={'content': 'Monthly zip files of the upper-air wind maps '
                   '(IMD RS/RW and pilot balloon), one zip per month.\n', 'encoding': 'utf-8'})
    tree = gh.call('POST', gh.rp('/git/trees'), json={'tree': [{'path': 'README.md', 'mode': '100644',
                                                                'type': 'blob', 'sha': blob['sha']}]})
    c = gh.call('POST', gh.rp('/git/commits'), json={'message': 'Upper-air wind maps: monthly archive',
                                                      'tree': tree['sha'], 'parents': []})
    gh.call('POST', gh.rp('/git/refs'), json={'ref': f'refs/tags/{ARCHIVE_TAG}', 'sha': c['sha']})
    return gh.call('POST', gh.rp('/releases'), json={
        'tag_name': ARCHIVE_TAG, 'name': 'Upper-air wind maps: monthly archive',
        'body': 'One zip per month with every upper-air wind map (all levels, 00 and 12 UTC) and the plotted '
                'values of each chart. The most recent weeks are also on the web page, tab "Upper-air Winds".'})

def _raise(e): raise e

def _load_archived(gh):
    ARCHIVED.clear()
    rel = _release(gh)
    for a in (rel or {}).get('assets', []):
        m = re.fullmatch(r'upper_air_winds_(\d{4})_(\d\d)\.zip', a.get('name', ''))
        if m and a.get('state', 'uploaded') == 'uploaded': ARCHIVED[f"{m[1]}_{m[2]}"] = a['browser_download_url']

def _blob(gh, sha):
    return base64.b64decode(gh.call('GET', gh.rp('/git/blobs/' + sha))['content'])

def archive_months(gh, remote):
    """Zip every month that has left the KEEP_DAYS window and upload it to the release.
    remote = {path: sha} of winds/ files on the web page. Maps of a month are only removed after its zip is uploaded."""
    cut = _cutoff(); months = {}
    for path in remote:
        m = re.fullmatch(r'winds/(\d{8})_\d\dZ/[^/]+', path)
        if m: months.setdefault(f"{m[1][:4]}_{m[1][4:6]}", []).append(path)
    for mon, paths in sorted(months.items()):
        y, mo = int(mon[:4]), int(mon[5:])
        last = (dt.date(y + (mo == 12), mo % 12 + 1, 1) - dt.timedelta(days=1)).strftime('%Y%m%d')
        if last >= cut or mon in ARCHIVED or not any(p.endswith('.png') for p in paths): continue
        try:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, 'w') as z:
                for p in sorted(paths):
                    z.writestr(p[len('winds/'):], _blob(gh, remote[p]),
                               compress_type=zipfile.ZIP_STORED if p.endswith('.png') else zipfile.ZIP_DEFLATED)
            rel = _release(gh, create=True)
            name = f"upper_air_winds_{mon}.zip"
            for a in rel.get('assets', []):                            # a broken earlier upload of the same month
                if a.get('name') == name: gh.call('DELETE', gh.rp(f"/releases/assets/{a['id']}"), ok=(204,))
            up = gh.s.post(f"https://uploads.github.com/repos/{gh.owner}/{gh.repo}/releases/{rel['id']}/assets",
                           params={'name': name, 'label': f"Upper-air wind maps, {dt.date(y, mo, 1):%B %Y}"},
                           data=buf.getvalue(), headers={'Content-Type': 'application/zip'}, timeout=900)
            if up.status_code not in (200, 201): raise RuntimeError(f"upload {up.status_code} {up.text[:200]}")
            ARCHIVED[mon] = up.json()['browser_download_url']
            print(f"  winds: {dt.date(y, mo, 1):%B %Y} zipped ({len(buf.getvalue()) / 1e6:.0f} MB) -> {ARCHIVED[mon]}")
        except Exception as e:
            print(f"  winds: {mon} not zipped yet, its maps stay on the page ({e})")

_SFC_FILES = {}          # web path -> local file of surface charts made in this run
_SFC_DONE = set()
SFC_MAX_SECONDS = 600    # time for the surface step in one run

def _sfc_positions(out, gh, branch, remote):
    """{idx: (lat, lon, name)} for SYNOP stations: the list kept on the web page (refreshed weekly) built from
    WMO OSCAR/Surface, IMD's WIS2 node and NOAA's station list; plus the RS/RW positions."""
    import rsrw_surface as SF
    p = os.path.join(out, WEB_DIR, 'sfc_stations.json'); pos, t = {}, 0
    try: raw = json.load(open(p))
    except Exception:
        try: raw = (_remote_json(gh, branch, 'winds/sfc_stations.json') or {}) if 'winds/sfc_stations.json' in remote else {}
        except Exception: raw = {}
    t = raw.pop('_t', 0) if isinstance(raw, dict) else 0
    pos = {k: tuple(v) for k, v in raw.items() if isinstance(v, (list, tuple)) and len(v) >= 2}
    if len(pos) < 100 or time.time() - float(t or 0) > 7 * 86400:
        got = {}
        for name, fn in (('NOAA station list', SF.isd_positions), ('IMD WIS2 node', SF.wis2_positions),
                         ('WMO OSCAR/Surface', SF.oscar_positions)):          # later sources win
            try:
                new = fn(); got.update(new); print(f"  surface: {len(new)} station positions from {name}")
            except Exception as e:
                print(f"  surface: station positions from {name} not available ({str(e)[:90]})")
        if len(got) >= 100:
            pos.update(got); os.makedirs(os.path.dirname(p), exist_ok=True)
            json.dump(dict(pos, _t=time.time()), open(p, 'w'), separators=(',', ':'))
            _SFC_FILES['winds/sfc_stations.json'] = p
    for k, (la, lo) in COORDS.items(): pos.setdefault(k, (la, lo, k))
    return pos

_GEO = {}
def geo_boxes():
    """Where the map lies inside each kind of picture (figure fractions x0, y0, x1, y1) - for the lat/lon readout."""
    if not _GEO:
        import matplotlib; matplotlib.use('Agg')
        import matplotlib.pyplot as plt
        import rsrw_surface as SF
        ccrs, _ = _cartopy()
        for k, (fs, dpi, rect) in {'up': ((12, 11.6), 150, [0.04, 0.10, 0.92, 0.82]),
                                   'sfc': (SF.FIGSIZE, SF.DPI, SF.AX_RECT)}.items():
            fig = plt.figure(figsize=fs, dpi=dpi); ax = fig.add_axes(rect, projection=ccrs.PlateCarree())
            ax.set_extent(EXTENT, ccrs.PlateCarree()); fig.canvas.draw(); q = ax.get_position(); plt.close(fig)
            _GEO[k] = [round(float(v), 5) for v in (q.x0, q.y0, q.x1, q.y1)]
        _GEO['ext'] = EXTENT
    return _GEO

SFC_VERSION = 'layers-1'   # change to redraw every surface layer

def _layer(out, gh, branch, remote, slot, kind, data, source):
    """Draw one see-through station layer (kind 'sfc' = SYNOP or 'metar') unless the same data is already on the page."""
    import rsrw_surface as SF
    h = hashlib.md5((SFC_VERSION + json.dumps(data, sort_keys=True)).encode()).hexdigest()
    jweb, pweb = f"winds/{slot}Z/{kind}.json", f"winds/{slot}Z/{kind}.png"
    if jweb in remote and pweb in remote:
        try:
            if (_remote_json(gh, branch, jweb) or {}).get('h') == h: return None          # nothing new
        except Exception: pass
    png = os.path.join(out, WEB_DIR, slot + 'Z', kind + '.png')
    n = SF.draw_layer(data, png, EXTENT, 'METAR' if kind == 'metar' else 'SYNOP')
    jp = os.path.join(out, WEB_DIR, slot + 'Z', kind + '.json')
    json.dump({'h': h, 'source': source, 'stations': data}, open(jp, 'w'), separators=(',', ':'))
    _SFC_FILES[pweb] = png; _SFC_FILES[jweb] = jp
    return n

def surface_files(out, gh, branch, remote, files, slots):
    """Surface charts of the last 30 h of synoptic hours: one base map and two see-through layers per hour
    (SYNOP = sfc.png, METAR = metar.png); a layer is redrawn only when its reports changed."""
    import rsrw_surface as SF
    t0 = time.time(); pos = None
    if 'winds/sfc_base.png' not in remote and 'winds/sfc_base.png' not in _SFC_FILES:
        bp = os.path.join(out, WEB_DIR, 'sfc_base.png'); SF.draw_base(bp, _geoms(), EXTENT)
        _SFC_FILES['winds/sfc_base.png'] = bp
    for when in SF.recent_hours():
        slot = when.strftime('%Y%m%d_%H')
        if slot in _SFC_DONE or slot[:8] < _cutoff(): continue
        if time.time() - t0 > SFC_MAX_SECONDS: print("  surface: time is up for this run, the rest next run"); break
        _SFC_DONE.add(slot)
        if pos is None: pos = _sfc_positions(out, gh, branch, remote)
        e = slots.setdefault(slot, {'lv': [], 'n': 0, 'pb': 0})
        data, source = SF.fetch_hour(when, pos)
        if len(data) >= 20:
            try:
                n = _layer(out, gh, branch, remote, slot, 'sfc', data, source)
                if n is not None: e['sy'] = n; print(f"  surface {slot}: SYNOP layer with {n} stations ({source})")
            except Exception as ex: print(f"  surface {slot}: SYNOP layer not drawn ({ex})")
        try:
            met = SF.metar_hour(when)
            if len(met) >= 10:
                n = _layer(out, gh, branch, remote, slot, 'metar', met, 'NOAA Aviation Weather Center')
                if n is not None: e['me'] = n; print(f"  surface {slot}: METAR layer with {n} stations")
        except Exception as ex: print(f"  surface {slot}: METARs not available ({str(ex)[:120]})")
    files.update(_SFC_FILES)
    for k, e in slots.items():                                           # station counts for the page
        for kind, key in (('sfc', 'sy'), ('metar', 'me')):
            if key not in e and f"winds/{k}Z/{kind}.json" in _SFC_FILES:
                e[key] = len((_load(_SFC_FILES[f"winds/{k}Z/{kind}.json"]) or {}).get('stations', {}))
    for pth in remote:                                                   # surface-only hours already on the page
        m = re.fullmatch(r'winds/(\d{8}_\d\d)Z/(sfc|metar)\.png', pth)
        if m and keep_remote(pth): slots.setdefault(m[1], {'lv': [], 'n': 0, 'pb': 0})

def extra_files(out, gh, branch):
    """Draw the maps of the ascents that got new data; zip old months; return {web path: local file} to upload."""
    files = {}
    remote = {}
    try:
        ref = gh.call('GET', gh.rp(f'/git/ref/heads/{branch}'))
        tsha = gh.call('GET', gh.rp(f"/git/commits/{ref['object']['sha']}"))['tree']['sha']
        remote = {t['path']: t['sha'] for t in gh.call('GET', gh.rp(f'/git/trees/{tsha}?recursive=1')).get('tree', [])
                  if t['type'] == 'blob' and t['path'].startswith('winds/')}
    except Exception as e:
        print(f"  winds: could not list the web page ({e}); earlier stations of an ascent may be missing")
    try:
        _load_archived(gh); archive_months(gh, remote)
    except Exception as e:
        print(f"  winds: monthly archive skipped this time ({e}); no maps are removed")
        ARCHIVED.clear()                                                 # keep every map until it works
    index = {}
    try: index = (_remote_json(gh, branch, 'winds/index.json') or {}) if 'winds/index.json' in remote else {}
    except Exception: index = {}
    slots = dict(index.get('slots') or {})
    for slot in sorted(TOUCHED):
        if slot[:8] < _cutoff(): continue
        p = _data_path(out, slot); local = _load(p)
        web_json = f"winds/{slot}Z/winds.json"
        if web_json in remote:
            try:
                merged = _remote_json(gh, branch, web_json) or {}
                merged.update(local); local = merged                     # this run's stations win
                json.dump(local, open(p, 'w', encoding='utf-8'), separators=(',', ':'))
            except Exception as e:
                print(f"  winds {slot}: earlier stations not merged ({e})")
        if not local: continue
        h = hashlib.md5(json.dumps(local, sort_keys=True).encode()).hexdigest()
        lv_done = []
        for L in LEVELS:
            png = os.path.join(out, WEB_DIR, slot + 'Z', f"{L}.png")
            if any(str(L) in (r.get('L') or {}) for r in local.values()):
                if _DRAWN.get(slot) != h or not os.path.exists(png):
                    try: draw_level(local, slot, L, png)
                    except Exception as e: print(f"  winds {slot} {L} hPa: map not drawn ({e})"); continue
                files[f"winds/{slot}Z/{L}.png"] = png; lv_done.append(L)
        if lv_done:
            _DRAWN[slot] = h
            files[web_json] = p
            npb = sum(1 for r in local.values() if r.get('src') == 'PB')
            slots.setdefault(slot, {}).update({'lv': lv_done, 'n': len(local), 'pb': npb})
            print(f"  winds {slot}: {len(local)} stations ({npb} pilot balloon), maps for {len(lv_done)} levels")
    try: surface_files(out, gh, branch, remote, files, slots)
    except Exception as e: print(f"  surface charts skipped this time ({e})")
    def on_page(k):                                                      # the slot still has maps on the page
        return any(f"winds/{k}Z/" in f for f in files) or \
               any(pth.startswith(f"winds/{k}Z/") and pth.endswith('.png') and keep_remote(pth) for pth in remote)
    slots = {k: v for k, v in sorted(slots.items()) if on_page(k)}
    for k, v in slots.items():                                           # levels with a map, surface first
        have = lambda name: f"winds/{k}Z/{name}.png" in files or \
            (f"winds/{k}Z/{name}.png" in remote and keep_remote(f"winds/{k}Z/{name}.png"))
        v['syn'], v['met'] = have('sfc'), have('metar')
        v['lv'] = (['sfc'] if v['syn'] or v['met'] else []) + [L for L in LEVELS if have(str(L))]
    ip = os.path.join(out, WEB_DIR, 'index.json'); os.makedirs(os.path.dirname(ip), exist_ok=True)
    try: geo = geo_boxes()
    except Exception as e: geo = {}; print(f"  map frame for the lat/lon readout not worked out ({e})")
    json.dump({'levels': LEVELS, 'slots': slots, 'archive': dict(sorted(ARCHIVED.items())), 'keep': KEEP_DAYS, 'geo': geo},
              open(ip, 'w'), separators=(',', ':'))
    files['winds/index.json'] = ip
    return files


# ------------------------------------------------------------------ page: tab
CSS = r"""
main#wind{scroll-margin-top:100vh}
main#wind [hidden]{display:none!important}
.wdbar{display:flex;flex-wrap:wrap;gap:8px 14px;align-items:center;margin:0 0 8px}
.wdlev{display:flex;flex-wrap:wrap;gap:4px}.wdlev button{min-width:52px}
.wddl{color:var(--acc);text-decoration:none;border:1px solid var(--line);border-radius:6px;padding:6px 10px;background:var(--card)}
#wdbox{background:var(--bg)}
#wdbox:fullscreen{overflow:auto;padding:10px}
.wdtools{position:sticky;top:64px;z-index:4;display:flex;flex-wrap:wrap;gap:4px 10px;align-items:center;background:var(--card);
  border:1px solid var(--line);border-radius:8px;padding:6px 8px;margin:0 0 8px}
#wdbox:fullscreen .wdtools{top:0}
.wdtools .grp{display:flex;flex-wrap:wrap;gap:3px;align-items:center}
.wdtools button{padding:4px 8px;font-size:13px;line-height:1.2}
.wdtools .sep{width:1px;height:24px;background:var(--line)}
.wdsw{width:22px;height:22px;border-radius:50%;padding:0!important;border:2px solid var(--line)}
.wdsw[aria-pressed=true]{outline:2px solid var(--acc);outline-offset:1px}
.wdarch{margin:14px auto 0;max-width:1300px;font-size:14px;color:var(--mut)}.wdarch a{color:var(--acc);margin-right:12px;white-space:nowrap}
.wdhelp{font-size:12px;color:var(--mut);margin:0 0 8px;min-height:1.2em}
#wdview{position:relative;overflow:hidden;max-width:1300px;margin:0 auto;border-radius:6px;touch-action:pan-y}
#wdview.zoomed{touch-action:none;cursor:grab}#wdview.panning{cursor:grabbing}
#wdbox:fullscreen #wdview{max-width:none}
#wdwrap{position:relative;max-width:1300px;margin:0 auto;line-height:0;transform-origin:0 0}
.wdzoom{position:absolute;top:8px;right:8px;z-index:3;display:flex;flex-direction:column;gap:2px}
.wdzoom button{width:34px;height:34px;padding:0;font-size:18px;line-height:1;background:var(--card);border:1px solid var(--line);border-radius:6px}
.wdll{position:absolute;left:8px;bottom:8px;z-index:3;font:12px/1.4 ui-monospace,Consolas,monospace;background:rgba(255,255,255,.85);color:#223;
  padding:2px 8px;border-radius:4px;border:1px solid var(--line);pointer-events:none}.wdll:empty{display:none}
#wdbox:fullscreen #wdwrap{max-width:none}
#wdimg{display:block;width:100%;background:#fff;border:1px solid var(--line);border-radius:6px;user-select:none;-webkit-user-drag:none}
#wdsvg{position:absolute;inset:0;width:100%;height:100%;overflow:visible}
.wdlayer{position:absolute;left:0;top:0;width:100%;pointer-events:none;border:1px solid transparent}
svg.wdlayer{height:100%;overflow:visible}
.wdsfc{display:inline-flex;gap:12px;align-items:center;border:1px solid var(--line);border-radius:6px;padding:4px 10px;background:var(--card)}
.wdsfc label{display:inline-flex;gap:5px;align-items:center;cursor:pointer;font-weight:600}
#wdsvg.draw{cursor:crosshair;touch-action:none}
#wdsvg.erase{cursor:not-allowed;touch-action:none}
#wdsvg .hit{stroke:transparent;fill:none;pointer-events:none}
#wdsvg.erase .hit{pointer-events:stroke}
#wdsvg.erase g:hover{opacity:.45}
#wdsvg text{pointer-events:none}#wdsvg.erase text{pointer-events:auto}
"""

MAIN = r"""<main id="wind" hidden><div id="wdbox"><div class="wdbar"><b>Charts for analysis</b>
<select id="wdday" aria-label="Date"></select>
<span class="seg" style="display:inline-flex" id="wdhrs"></span>
<span class="wdlev" id="wdlev"></span>
<span class="wdsfc" id="wdsfcopt" hidden><select id="wdprm" aria-label="Parameter" title="Show one parameter for analysis (isobars, isotherms ...)"></select><label><input type="checkbox" id="wdsyn"> SYNOP <span class="mut" id="wdsynn"></span></label><label><input type="checkbox" id="wdmet"> METAR <span class="mut" id="wdmetn"></span></label></span>
<a class="wddl" id="wdopen" target="_blank" rel="noopener">Open map</a></div>
<div class="mut" id="wdinfo" style="margin-bottom:8px"></div>
<div class="wdtools" id="wdtools">
 <span class="grp" id="wdtoolbtns">
  <button data-t="none" title="No drawing: scroll and look">✋ View</button>
  <button data-t="stream" title="Streamline: drag along the flow, arrows are added">➶ Streamline</button>
  <button data-t="trough" title="Trough line (dashed)">┅ Trough</button>
  <button data-t="ridge" title="Ridge line (zig-zag)">⋀⋁ Ridge</button>
  <button data-t="jet" title="Jet axis (thick, arrow); you can type the core speed">⇒ Jet axis</button>
  <button data-t="shear" title="Shear line / wind discontinuity (dash-dot)">−·− Shear line</button>
  <button data-t="iso" title="Isoline (isotach / contour); you type its value">〰 Isoline</button>
  <button data-t="pen" title="Free pen">✏ Pen</button>
  <button data-t="text" title="Text: click where it should go">T Text</button>
  <button data-t="C" title="Cyclonic circulation (red C)">C</button>
  <button data-t="A" title="Anticyclone (blue A)">A</button>
  <button data-t="L" title="Low (red L)">L</button>
  <button data-t="H" title="High (blue H)">H</button>
  <button data-t="erase" title="Eraser: click a drawn line or symbol to remove it">⌫ Eraser</button>
 </span><span class="sep"></span>
 <span class="grp" id="wdcols"></span><span class="sep"></span>
 <span class="grp"><select id="wdw" aria-label="Line thickness" title="Line thickness"><option value="2">Thin</option><option value="3.5" selected>Medium</option><option value="6">Thick</option></select></span>
 <span class="sep"></span>
 <span class="grp">
  <button id="wdundo" title="Undo (Ctrl+Z)">↶ Undo</button><button id="wdredo" title="Redo (Ctrl+Y)">↷ Redo</button>
  <button id="wdclear" title="Remove the whole drawing of this map">🗑 Clear</button>
  <button id="wdhide" title="Show / hide your drawing">👁 Hide</button>
  <button id="wdcopy" title="Copy the drawing of the level shown before (or the same level of the previous ascent) onto this map">⧉ Copy from…</button>
 </span><span class="sep"></span>
 <span class="grp">
  <button id="wdsave" title="Download this map with your drawing as PNG">⬇ Save PNG</button>
  <button id="wdexp" title="Save the drawings of all maps as a file (to keep or move to another computer)">⇩ Export</button>
  <button id="wdimp" title="Load drawings from an exported file">⇧ Import</button><input type="file" id="wdfile" accept=".json" hidden>
  <button id="wdfull" title="Full screen">⛶ Full screen</button>
 </span>
</div>
<div class="wdhelp" id="wdhelp"></div>
<div id="wdview"><div class="wdzoom"><button id="wdzin" title="Zoom in (or mouse wheel / pinch)">＋</button><button id="wdzout" title="Zoom out">−</button><button id="wdzfit" title="Whole map">⤢</button></div><div class="wdll" id="wdll"></div>
<div id="wdwrap"><img id="wdimg" alt="Chart" draggable="false"><img id="wdl_sfc" class="wdlayer" alt="" draggable="false" hidden><img id="wdl_met" class="wdlayer" alt="" draggable="false" hidden><svg id="wdpar" class="wdlayer" xmlns="http://www.w3.org/2000/svg" hidden></svg><svg id="wdsvg" xmlns="http://www.w3.org/2000/svg"></svg></div></div>
<div class="empty" id="wdempty" hidden>No wind charts yet. They appear after the next scheduled T-phi update.</div>
<div class="wdarch" id="wdarch"></div></div></main>
"""

JS = r"""<script>
(function(){
  const g=id=>document.getElementById(id), MON=['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
  const NS='http://www.w3.org/2000/svg';
  let I=null, day=null, hr='00', lev=null, busy=false, prevKey=null, mode='wind'; const HRS=['00','03','06','09','12','15','18','21'];
  let SF={syn:true,met:true}; try{SF=Object.assign(SF,JSON.parse(localStorage.getItem('rsrwsfc')||'{}'))}catch(e){}
  const PRMS=[['full','Full station plot'],['wind','Wind'],['p','MSL pressure'],['dp24','24-h pressure change'],['t','Temperature'],
    ['tx','Maximum temperature'],['tn','Minimum temperature'],['td','Dew point'],['rh','Relative humidity'],['rr24','24-h rainfall'],
    ['vis','Visibility'],['N','Total cloud']];
  const prmName=k=>(PRMS.find(x=>x[0]===k)||[k,k])[1];
  let PRM='full'; try{PRM=localStorage.getItem('rsrwprm')||'full'}catch(e){} if(!PRMS.some(x=>x[0]===PRM)) PRM='full';
  const fmt=d=>(+d.slice(6))+' '+MON[+d.slice(4,6)-1]+' '+d.slice(0,4);
  const slot=()=>day+'_'+hr, S=()=>(I&&I.slots)||{};
  function levels(){const s=S()[slot()]; return s?s.lv.map(String):[]}
  const LVNAME=l=>l==='sfc'?'Surface':l;

  // ------------------------------------------------------------ drawing state
  const COLS=['#111111','#d32f2f','#1565c0','#8b4513','#2e7d32','#7b1fa2','#ef6c00'];
  const DEF={stream:'#111111',trough:'#8b4513',ridge:'#1565c0',jet:'#7b1fa2',shear:'#ef6c00',iso:'#2e7d32',pen:'#111111',text:'#111111',
             C:'#d32f2f',A:'#1565c0',L:'#d32f2f',H:'#1565c0'};
  const HELP={none:'View mode: drawing is off. Choose a tool to draw on the map.',
    stream:'Streamline: press and drag along the flow. Arrows point in the direction you drag.',
    trough:'Trough: drag along the trough axis.', ridge:'Ridge: drag along the ridge axis.',
    jet:'Jet axis: drag along the jet core in the flow direction; then type the core speed (or leave empty).',
    shear:'Shear line / wind discontinuity: drag along it.',
    iso:'Isoline: drag the line, then type its value (e.g. 40 kt or 588).',
    pen:'Pen: free drawing.', text:'Text: click on the map, then type.',
    C:'Click to place a cyclonic circulation (C).',A:'Click to place an anticyclone (A).',L:'Click to place a Low (L).',H:'Click to place a High (H).',
    erase:'Eraser: click any line, symbol or text you drew to remove it.'};
  let tool='none', col='#111111', objs=[], undo=[], redo=[], hidden=false, cur=null;
  const W=()=>g('wdimg').naturalWidth||1800, H=()=>g('wdimg').naturalHeight||1740;
  const key=()=>'wdann:'+slot()+':'+lev+(lev==='sfc'&&PRM!=='full'?'~'+PRM:'');
  const load=k=>{try{return JSON.parse(localStorage.getItem(k)||'[]')}catch(e){return []}};
  function store(){try{objs.length?localStorage.setItem(key(),JSON.stringify(objs)):localStorage.removeItem(key())}catch(e){}}
  function change(fn){undo.push(JSON.stringify(objs)); if(undo.length>100) undo.shift(); redo=[]; fn(); store(); render()}

  // ------------------------------------------------------------ geometry helpers
  function simplify(p,d){const o=[p[0]]; for(const q of p){const l=o[o.length-1]; if(Math.hypot(q[0]-l[0],q[1]-l[1])>=d) o.push(q)}
    const e=p[p.length-1], l=o[o.length-1]; if(o.length>1&&(e[0]!==l[0]||e[1]!==l[1])) o.push(e); return o}
  function smooth(p){                      // Catmull-Rom through the points -> cubic Bezier path
    if(p.length<2) return ''; let d='M'+p[0][0].toFixed(1)+' '+p[0][1].toFixed(1);
    if(p.length===2) return d+'L'+p[1][0].toFixed(1)+' '+p[1][1].toFixed(1);
    for(let i=0;i<p.length-1;i++){const a=p[i-1]||p[i], b=p[i], c=p[i+1], e=p[i+2]||c;
      d+='C'+(b[0]+(c[0]-a[0])/6).toFixed(1)+' '+(b[1]+(c[1]-a[1])/6).toFixed(1)+' '+(c[0]-(e[0]-b[0])/6).toFixed(1)+' '+(c[1]-(e[1]-b[1])/6).toFixed(1)+' '+c[0].toFixed(1)+' '+c[1].toFixed(1)}
    return d}
  function resample(p,step){              // points every `step` px along the line, with direction
    const o=[]; let acc=0;
    for(let i=1;i<p.length;i++){const a=p[i-1], b=p[i], L=Math.hypot(b[0]-a[0],b[1]-a[1]); if(!L) continue;
      while(acc<=L){const t=acc/L; o.push([a[0]+(b[0]-a[0])*t,a[1]+(b[1]-a[1])*t,(b[0]-a[0])/L,(b[1]-a[1])/L]); acc+=step} acc-=L}
    return o}
  const length=p=>p.reduce((s,q,i)=>i?s+Math.hypot(q[0]-p[i-1][0],q[1]-p[i-1][1]):0,0);
  function arrow(x,y,ux,uy,s,c){const px=-uy, py=ux;
    return '<polygon fill="'+c+'" points="'+(x+ux*s).toFixed(1)+','+(y+uy*s).toFixed(1)+' '+(x-ux*s*.6+px*s*.6).toFixed(1)+','+(y-uy*s*.6+py*s*.6).toFixed(1)+' '+(x-ux*s*.6-px*s*.6).toFixed(1)+','+(y-uy*s*.6-py*s*.6).toFixed(1)+'"/>'}
  const esc=s=>String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/"/g,'&quot;');
  function label(x,y,t,c,size){return '<text x="'+x.toFixed(1)+'" y="'+y.toFixed(1)+'" font-size="'+size+'" font-family="Segoe UI,Arial,sans-serif" font-weight="700" fill="'+c+'" stroke="#fff" stroke-width="'+(size/5).toFixed(1)+'" paint-order="stroke" text-anchor="middle" dominant-baseline="central">'+esc(t)+'</text>'}

  // ------------------------------------------------------------ one object -> SVG
  function svgOf(o,i){
    const c=o.c, w=o.w||3.5, p=o.p||[]; let s='', hit='';
    const ln=(d,extra,ww)=>'<path d="'+d+'" fill="none" stroke="'+c+'" stroke-width="'+(ww||w)+'" stroke-linecap="round" stroke-linejoin="round" '+(extra||'')+'/>';
    if(['stream','trough','jet','shear','iso','pen'].includes(o.t)&&p.length>1){
      const d=smooth(p); hit='<path class="hit" d="'+d+'" stroke-width="16"/>';
      if(o.t==='stream'){ s+=ln(d); const L=length(p), r=resample(p,Math.max(160,L/3));
        r.slice(1).forEach(q=>s+=arrow(q[0],q[1],q[2],q[3],7+w*2,c));
        const e=p[p.length-1], f=p[Math.max(0,p.length-3)], u=Math.hypot(e[0]-f[0],e[1]-f[1])||1; s+=arrow(e[0],e[1],(e[0]-f[0])/u,(e[1]-f[1])/u,7+w*2,c)}
      if(o.t==='trough') s+=ln(d,'stroke-dasharray="'+(w*5)+' '+(w*3)+'"');
      if(o.t==='shear')  s+=ln(d,'stroke-dasharray="'+(w*5)+' '+(w*2.5)+' '+(w*.8)+' '+(w*2.5)+'"');
      if(o.t==='pen')    s+=ln(d);
      if(o.t==='iso'){ s+=ln(d); if(o.txt){const m=resample(p,Math.max(1,length(p)/2))[1]||p[0]; s+=label(m[0],m[1],o.txt,c,16+w*2)}}
      if(o.t==='jet'){ s+='<path d="'+d+'" fill="none" stroke="'+c+'" stroke-opacity=".25" stroke-width="'+(w*4)+'" stroke-linecap="round"/>'+ln(d,'',(w*1.6).toFixed(1));
        const e=p[p.length-1], f=p[Math.max(0,p.length-3)], u=Math.hypot(e[0]-f[0],e[1]-f[1])||1; s+=arrow(e[0],e[1],(e[0]-f[0])/u,(e[1]-f[1])/u,10+w*3,c);
        if(o.txt){const m=resample(p,Math.max(1,length(p)/2))[1]||p[0]; s+=label(m[0],m[1]-18-w*2,o.txt,c,16+w*2)}}
    }
    if(o.t==='ridge'&&p.length>1){
      const r=resample(p,8+w*2); let z='';
      r.forEach((q,k)=>{const a=(k%2?1:-1)*(5+w*1.5); z+=(k?'L':'M')+(q[0]-q[3]*a).toFixed(1)+' '+(q[1]+q[2]*a).toFixed(1)});
      s+=ln(z); hit='<path class="hit" d="'+smooth(p)+'" stroke-width="18"/>'}
    if(o.t==='text') s+=label(p[0][0],p[0][1],o.txt||'',c,16+w*3);
    if('CALH'.includes(o.t)&&o.t.length===1){const x=p[0][0], y=p[0][1], R=17+w*3;
      if(o.t==='C') s+='<circle cx="'+x+'" cy="'+y+'" r="'+R+'" fill="#fff" fill-opacity=".7" stroke="'+c+'" stroke-width="'+(w*.8)+'"/>';
      s+=label(x,y,o.t,c,R*1.5); hit='<circle class="hit" cx="'+x+'" cy="'+y+'" r="'+R+'" stroke-width="'+R+'"/>'}
    return '<g data-i="'+i+'">'+s+hit+'</g>'}
  function render(){
    const sv=g('wdsvg'); sv.setAttribute('viewBox','0 0 '+W()+' '+H());
    sv.innerHTML=hidden?'':objs.map(svgOf).join('')+(cur?svgOf(cur,-1):'');
    g('wdundo').disabled=!undo.length; g('wdredo').disabled=!redo.length; g('wdhide').textContent=hidden?'👁 Show':'👁 Hide';
    g('wdclear').disabled=!objs.length}

  // ------------------------------------------------------------ pointer input
  function pt(e){const r=g('wdsvg').getBoundingClientRect(); return [(e.clientX-r.left)/r.width*W(),(e.clientY-r.top)/r.height*H()]}
  const sv=g('wdsvg');
  sv.addEventListener('pointerdown',e=>{
    if(tool==='none') return;
    if(hidden){hidden=false; render()}
    if(tool==='erase'){const gg=e.target.closest('g[data-i]'); if(gg){const i=+gg.dataset.i; change(()=>objs.splice(i,1))} return}
    e.preventDefault(); const w=+g('wdw').value, q=pt(e);
    if(tool==='text'){const t=prompt('Text to put on the map:',''); if(t) change(()=>objs.push({t:'text',c:col,w:w,p:[q],txt:t})); return}
    if('CALH'.includes(tool)){change(()=>objs.push({t:tool,c:col,w:w,p:[q]})); return}
    cur={t:tool,c:col,w:w,p:[q]}; sv.setPointerCapture(e.pointerId)});
  sv.addEventListener('pointermove',e=>{if(!cur) return; e.preventDefault();
    const evs=e.getCoalescedEvents?e.getCoalescedEvents():[e]; evs.forEach(v=>cur.p.push(pt(v))); render()});
  function finish(){if(!cur) return; const o=cur; cur=null;
    o.p=simplify(o.p,o.t==='pen'?3:9).map(q=>[+q[0].toFixed(1),+q[1].toFixed(1)]);
    if(o.p.length<2||length(o.p)<12){render(); return}
    if(o.t==='iso'){const v=prompt('Value of this isoline (e.g. 40 kt, 588), or leave empty:',''); if(v) o.txt=v}
    if(o.t==='jet'){const v=prompt('Jet core speed (e.g. 120 kt), or leave empty:',''); if(v) o.txt=v}
    change(()=>objs.push(o))}
  sv.addEventListener('pointerup',finish); sv.addEventListener('pointercancel',finish);

  // ------------------------------------------------------------ toolbar
  function setTool(t){tool=t; if(DEF[t]) setCol(DEF[t]);
    [...g('wdtoolbtns').children].forEach(b=>b.setAttribute('aria-pressed',b.dataset.t===t));
    sv.setAttribute('class',t==='none'?'':t==='erase'?'erase':'draw'); g('wdhelp').textContent=HELP[t]+'  ·  Drawings are kept in this browser for each map.'}
  function setCol(c){col=c; [...g('wdcols').children].forEach(b=>b.setAttribute('aria-pressed',b.dataset.c===c))}
  g('wdcols').innerHTML=COLS.map(c=>'<button class="wdsw" data-c="'+c+'" style="background:'+c+'" title="Colour"></button>').join('');
  g('wdcols').onclick=e=>{const b=e.target.closest('button'); if(b) setCol(b.dataset.c)};
  g('wdtoolbtns').onclick=e=>{const b=e.target.closest('button'); if(b) setTool(b.dataset.t)};
  g('wdundo').onclick=()=>{if(!undo.length) return; redo.push(JSON.stringify(objs)); objs=JSON.parse(undo.pop()); store(); render()};
  g('wdredo').onclick=()=>{if(!redo.length) return; undo.push(JSON.stringify(objs)); objs=JSON.parse(redo.pop()); store(); render()};
  g('wdclear').onclick=()=>{if(objs.length&&confirm('Remove the whole drawing from this map?')) change(()=>objs=[])};
  g('wdhide').onclick=()=>{hidden=!hidden; render()};
  g('wdcopy').onclick=()=>{
    const ks=Object.keys(S()).sort(), i=ks.indexOf(slot());
    let pk=null; for(let j=i-1;j>=0;j--){if(S()[ks[j]].lv.map(String).includes(lev)){pk=ks[j]; break}}
    const prevAsc=pk?'wdann:'+pk+':'+lev+(lev==='sfc'&&PRM!=='full'?'~'+PRM:''):null, nm=k=>{const q=k.split(':'); return (q[2].startsWith('sfc')?'surface'+(q[2].includes('~')?' '+prmName(q[2].split('~')[1]):''):q[2]+' hPa')+', '+q[1].replace('_',' ')+' UTC'};
    const opts=[]; if(prevKey&&prevKey!==key()&&load(prevKey).length) opts.push(['1',prevKey,'the map you looked at before ('+nm(prevKey)+')']);
    if(prevAsc&&load(prevAsc).length) opts.push([String(opts.length+1),prevAsc,'the same level of the previous chart ('+nm(prevAsc)+')']);
    if(!opts.length){alert('Nothing to copy: the map you looked at before and the previous ascent at this level have no drawing.'); return}
    const a=opts.length===1?(confirm('Copy the drawing of '+opts[0][2]+' onto this map?')?'1':null)
      :prompt('Copy from:\n'+opts.map(o=>o[0]+' = '+o[2]).join('\n')+'\nType the number:','1');
    const o=opts.find(x=>x[0]===String(a||'').trim()); if(o) change(()=>objs=objs.concat(load(o[1])))};
  g('wdsave').onclick=()=>{
    const img=g('wdimg'), cv=document.createElement('canvas'); cv.width=W(); cv.height=H(); const x=cv.getContext('2d');
    x.drawImage(img,0,0);
    if(lev==='sfc'){['wdl_sfc','wdl_met'].forEach(id=>{const el=g(id); if(!el.hidden&&el.complete&&el.naturalWidth) x.drawImage(el,0,0,W(),H())});
      x.fillStyle='#445566'; x.font=Math.round(W()/107)+'px "Segoe UI",Arial,sans-serif'; x.fillText(caption(),Math.round(W()*0.035),Math.round(H()*0.062))}
    const pv=(lev==='sfc'&&!g('wdpar').hasAttribute('hidden'))?g('wdpar').innerHTML:'';
    const src='<svg xmlns="'+NS+'" width="'+W()+'" height="'+H()+'" viewBox="0 0 '+W()+' '+H()+'">'+pv+objs.map(svgOf).join('').replace(/<path class="hit"[^>]*\/>|<circle class="hit"[^>]*\/>/g,'')+'</svg>';
    const im=new Image(); im.onload=()=>{x.drawImage(im,0,0); cv.toBlob(b=>{const a=document.createElement('a'); a.href=URL.createObjectURL(b);
      a.download=(lev==='sfc'?'surface_'+(PRM!=='full'?PRM+'_':'')+(SF.syn&&!SF.met?'synop_':!SF.syn&&SF.met?'metar_':''):'upper_air_'+lev+'hPa_')+slot()+'UTC'+(objs.length?'_analysed':'')+'.png'; document.body.appendChild(a); a.click(); a.remove(); setTimeout(()=>URL.revokeObjectURL(a.href),4000)},'image/png')};
    im.onerror=()=>alert('Sorry, the drawing could not be added to the PNG.');
    im.src='data:image/svg+xml;charset=utf-8,'+encodeURIComponent(src)};
  g('wdexp').onclick=()=>{const all={}; for(let i=0;i<localStorage.length;i++){const k=localStorage.key(i); if(k&&k.startsWith('wdann:')) all[k]=load(k)}
    if(!Object.keys(all).length){alert('No drawings saved yet.'); return}
    const a=document.createElement('a'); a.href=URL.createObjectURL(new Blob([JSON.stringify(all)],{type:'application/json'}));
    a.download='upper_air_drawings.json'; document.body.appendChild(a); a.click(); a.remove()};
  g('wdimp').onclick=()=>g('wdfile').click();
  g('wdfile').onchange=()=>{const f=g('wdfile').files[0]; if(!f) return; f.text().then(t=>{let n=0;
    try{const d=JSON.parse(t); Object.keys(d).forEach(k=>{if(k.startsWith('wdann:')&&Array.isArray(d[k])){localStorage.setItem(k,JSON.stringify(d[k])); n++}})}catch(e){alert('Not a drawings file.'); return}
    alert(n+' map drawing(s) loaded.'); objs=load(key()); undo=[]; redo=[]; render(); g('wdfile').value=''})};
  g('wdfull').onclick=()=>{const b=g('wdbox'); if(document.fullscreenElement) document.exitFullscreen(); else if(b.requestFullscreen) b.requestFullscreen()};
  document.addEventListener('fullscreenchange',()=>g('wdfull').textContent=document.fullscreenElement?'⛶ Exit full screen':'⛶ Full screen');

  // ------------------------------------------------------------ map selection
  function arch(){const A=(I&&I.archive)||{}, ks=Object.keys(A).sort().reverse();
    g('wdarch').innerHTML=ks.length?'<b>Older months</b> (zip download, every map of the month): '+ks.map(k=>'<a href="'+A[k]+'">⬇ '+MON[+k.slice(5)-1]+' '+k.slice(0,4)+'</a>').join(''):
      'The page keeps the last '+((I&&I.keep)||45)+' days of maps. Each older month is kept as one zip download, listed here.'}
  function draw(){
    arch();
    const keys=Object.keys(S()).sort().reverse(), days=[...new Set(keys.map(k=>k.slice(0,8)))];
    if(!keys.length){g('wdempty').hidden=false; g('wdwrap').hidden=true; g('wdtools').hidden=true; g('wdinfo').textContent=''; return}
    g('wdempty').hidden=true; g('wdwrap').hidden=false; g('wdtools').hidden=false;
    if(!day||!days.includes(day)){const k=(lev&&keys.find(k=>S()[k].lv.map(String).includes(String(lev))))||keys[0]; day=k.slice(0,8); hr=k.slice(9,11)}
    if(mode==='metar'&&!(S()[slot()]||{}).met){const k=keys.find(k=>S()[k].met); if(k){day=k.slice(0,8); hr=k.slice(9,11)}}
    if(!S()[slot()]){const hs=HRS.filter(h=>S()[day+'_'+h]&&S()[day+'_'+h].lv.map(String).includes(lev)); hr=(hs.length?hs:HRS.filter(h=>S()[day+'_'+h])).slice(-1)[0]}
    g('wdday').innerHTML=days.map(d=>'<option value="'+d+'">'+fmt(d)+'</option>').join(''); g('wdday').value=day;
    g('wdhrs').innerHTML=HRS.map(h=>'<button data-h="'+h+'" '+(S()[day+'_'+h]?'':'disabled ')+'aria-pressed="'+(h===hr)+'" title="'+
      (S()[day+'_'+h]?S()[day+'_'+h].lv.map(x=>LVNAME(String(x))).join(', '):'no chart')+'">'+h+'</button>').join('')+'<span class="mut" style="align-self:center;margin-left:4px">UTC</span>';
    const L=levels(); if(!L.includes(lev)) lev=L.includes('850')?'850':L[0];
    g('wdlev').innerHTML=L.map(l=>'<button data-l="'+l+'" aria-pressed="'+(l===lev)+'">'+LVNAME(l)+'</button>').join('');
    const sfc=lev==='sfc', s0=S()[slot()]||{}, v='?v='+(I.v||'');
    const f=sfc?'winds/sfc_base.png'+v:'winds/'+slot()+'Z/'+lev+'.png'+v;
    g('wdlev').hidden=mode==='metar'; g('wdsfcopt').hidden=!sfc;
    g('wdsyn').checked=SF.syn; g('wdmet').checked=SF.met; g('wdsyn').disabled=!s0.syn; g('wdmet').disabled=!s0.met;
    g('wdsynn').textContent=s0.syn?'('+(s0.sy||'?')+')':'(none)'; g('wdmetn').textContent=s0.met?'('+(s0.me||'?')+')':'(none)';
    const full=PRM==='full';
    [['wdl_sfc','sfc',s0.syn&&SF.syn],['wdl_met','metar',s0.met&&SF.met]].forEach(([id,k,on])=>{const el=g(id);
      el.hidden=!(sfc&&on&&full); if(sfc&&on&&full){const u='winds/'+slot()+'Z/'+k+'.png'+v; if(el.getAttribute('src')!==u) el.src=u}});
    g('wdprm').value=PRM; g('wdpar').toggleAttribute('hidden',!(sfc&&!full)); if(sfc&&!full) paramView();
    if(g('wdimg').dataset.k!==key()){ if(g('wdimg').dataset.k) prevKey=g('wdimg').dataset.k;
      g('wdimg').dataset.k=key(); objs=load(key()); undo=[]; redo=[]; cur=null}
    if(g('wdimg').getAttribute('src')!==f){g('wdimg').src=f} g('wdopen').href=f; g('wdopen').hidden=sfc;
    const s=s0; g('wdinfo').textContent=(sfc?caption():
      lev+' hPa · '+hr+' UTC '+fmt(day)+' · '+(s.n||'?')+' stations'+(s.pb?' ('+s.pb+' pilot balloon)':''))+(mode==='metar'?'':' · ◀ ▶ keys change level');
    render();
    try{localStorage.setItem('rsrwwind',JSON.stringify({l:lev}))}catch(e){}
    setTimeout(()=>{if(!g('wind').hidden) try{history.replaceState(null,'',mode==='metar'?'#metar':'#wind-'+lev)}catch(e){}},0);
  }
  g('wdimg').addEventListener('load',render);
  // ------------------------------------------------------------ GIS-like viewer: zoom, pan, lat/lon
  const Z={s:1,x:0,y:0}, view=g('wdview'), wrap=g('wdwrap');
  function clampZ(){const w=wrap.offsetWidth, h=wrap.offsetHeight;
    Z.s=Math.min(8,Math.max(1,Z.s)); if(Z.s===1){Z.x=0; Z.y=0}
    Z.x=Math.min(0,Math.max(w*(1-Z.s),Z.x)); Z.y=Math.min(0,Math.max(h*(1-Z.s),Z.y));
    wrap.style.transform=Z.s===1?'':'translate('+Z.x+'px,'+Z.y+'px) scale('+Z.s+')'; view.classList.toggle('zoomed',Z.s>1)}
  function zoomAt(f,cx,cy){const r=view.getBoundingClientRect(), ox=wrap.offsetLeft, oy=wrap.offsetTop;
    if(cx==null){cx=r.left+r.width/2; cy=r.top+r.height/2}
    const lx=(cx-r.left-ox-Z.x)/Z.s, ly=(cy-r.top-oy-Z.y)/Z.s; Z.s*=f; Z.s=Math.min(8,Math.max(1,Z.s));
    Z.x=cx-r.left-ox-lx*Z.s; Z.y=cy-r.top-oy-ly*Z.s; clampZ()}
  g('wdzin').onclick=()=>zoomAt(1.6); g('wdzout').onclick=()=>zoomAt(1/1.6); g('wdzfit').onclick=()=>{Z.s=1; clampZ()};
  view.addEventListener('wheel',e=>{if(g('wdwrap').hidden) return; e.preventDefault(); zoomAt(e.deltaY<0?1.25:0.8,e.clientX,e.clientY)},{passive:false});
  const P=new Map(); let pan=null, pinch=null;
  view.addEventListener('pointerdown',e=>{if(tool!=='none'||e.target.closest('.wdzoom')) return;
    P.set(e.pointerId,[e.clientX,e.clientY]);
    if(P.size===2){const [a,b]=[...P.values()]; pinch={d:Math.hypot(a[0]-b[0],a[1]-b[1]),s:Z.s}; pan=null}
    else if(Z.s>1){pan={x:e.clientX-Z.x,y:e.clientY-Z.y}; view.classList.add('panning'); view.setPointerCapture(e.pointerId)}});
  view.addEventListener('pointermove',e=>{
    if(P.has(e.pointerId)) P.set(e.pointerId,[e.clientX,e.clientY]);
    if(pinch&&P.size===2){const [a,b]=[...P.values()], d=Math.hypot(a[0]-b[0],a[1]-b[1]); zoomAt(pinch.s*d/pinch.d/Z.s,(a[0]+b[0])/2,(a[1]+b[1])/2)}
    else if(pan){Z.x=e.clientX-pan.x; Z.y=e.clientY-pan.y; clampZ()}
    latlon(e)});
  const endP=e=>{P.delete(e.pointerId); if(P.size<2) pinch=null; if(!P.size){pan=null; view.classList.remove('panning')}};
  view.addEventListener('pointerup',endP); view.addEventListener('pointercancel',endP);
  view.addEventListener('pointerleave',()=>{g('wdll').textContent=''});
  function latlon(e){const G=I&&I.geo, b=G&&G[lev==='sfc'?'sfc':'up'], r=g('wdimg').getBoundingClientRect();
    if(!b||!r.width){g('wdll').textContent=''; return}
    const fx=(e.clientX-r.left)/r.width, fy=1-(e.clientY-r.top)/r.height, E=G.ext;
    if(fx<b[0]||fx>b[2]||fy<b[1]||fy>b[3]){g('wdll').textContent=''; return}
    const lo=E[0]+(fx-b[0])/(b[2]-b[0])*(E[1]-E[0]), la=E[2]+(fy-b[1])/(b[3]-b[1])*(E[3]-E[2]);
    g('wdll').textContent=la.toFixed(2)+'°N  '+lo.toFixed(2)+'°E'+(Z.s>1?'  ·  zoom ×'+Z.s.toFixed(1):'')}
  new ResizeObserver(()=>clampZ()).observe(view);
  // ------------------------------------------------------------ one surface parameter, drawn here from the observations
  g('wdprm').innerHTML=PRMS.map(x=>'<option value="'+x[0]+'">'+x[1]+'</option>').join('');
  g('wdprm').onchange=()=>{PRM=g('wdprm').value; try{localStorage.setItem('rsrwprm',PRM)}catch(e){} draw()};
  const OBS={};
  function obs(k){const u='winds/'+slot()+'Z/'+k+'.json?v='+(I.v||'');
    if(!OBS[u]) OBS[u]=fetch(u).then(r=>r.ok?r.json():{stations:{}}).then(j=>j.stations||{}).catch(()=>({}));
    return OBS[u]}
  const rh=(t,td)=>Math.round(100*Math.exp(17.625*td/(243.04+td))/Math.exp(17.625*t/(243.04+t)));
  function val(r,k){
    if(k==='rh') return (r.t!=null&&r.td!=null)?rh(r.t,r.td):null;
    const v=r[k]; return v==null?null:v}
  function fmtv(k,v){
    if(k==='p') return v.toFixed(1);
    if(k==='dp24') return (v>0?'+':'')+v.toFixed(1);
    if(k==='tx'||k==='tn') return v.toFixed(1);
    if(k==='t'||k==='td') return v.toFixed(0);
    if(k==='rh') return v+'%';
    if(k==='rr24') return v===0?'0':v<1?v.toFixed(1):v.toFixed(0);
    if(k==='vis') return v<1?(v*1000).toFixed(0)+'m':v<10?v.toFixed(1):v.toFixed(0);
    return String(v)}
  const PCOL={p:'#1f4e9a',dp24:'#7b1fa2',t:'#c0392b',tx:'#b71c1c',tn:'#0d47a1',td:'#1a7a3a',rh:'#00695c',rr24:'#1565c0',vis:'#5d4037',N:'#333'};
  function barb(x,y,wd,ws,c){
    if(ws<2.5) return '<circle cx="'+x.toFixed(1)+'" cy="'+y.toFixed(1)+'" r="7" fill="none" stroke="'+c+'" stroke-width="2"/>';
    const L=44, a=wd*Math.PI/180, sx=Math.sin(a), sy=-Math.cos(a), px=-sy, py=sx; let o='', d=L, n=Math.round(ws/5)*5;
    const P=(t)=>[x+sx*t,y+sy*t], f=v=>v.toFixed(1);
    let e=P(L); o+='<line x1="'+f(x)+'" y1="'+f(y)+'" x2="'+f(e[0])+'" y2="'+f(e[1])+'" stroke="'+c+'" stroke-width="2.4"/>';
    while(n>=50){const a1=P(d), a2=P(d-11); o+='<polygon fill="'+c+'" points="'+f(a1[0])+','+f(a1[1])+' '+f(a1[0]+px*19)+','+f(a1[1]+py*19)+' '+f(a2[0])+','+f(a2[1])+'"/>'; d-=14; n-=50}
    while(n>=10){const a1=P(d); o+='<line x1="'+f(a1[0])+'" y1="'+f(a1[1])+'" x2="'+f(a1[0]+px*19+sx*6)+'" y2="'+f(a1[1]+py*19+sy*6)+'" stroke="'+c+'" stroke-width="2.4"/>'; d-=7; n-=10}
    if(n>=5){if(d===L) d-=7; const a1=P(d); o+='<line x1="'+f(a1[0])+'" y1="'+f(a1[1])+'" x2="'+f(a1[0]+px*10+sx*3)+'" y2="'+f(a1[1]+py*10+sy*3)+'" stroke="'+c+'" stroke-width="2.4"/>'}
    return o}
  let PV=0;
  function paramView(){
    const my=++PV, Gb=I&&I.geo&&I.geo.sfc, E=I&&I.geo&&I.geo.ext, sv=g('wdpar'), W0=g('wdimg').naturalWidth||2560, H0=g('wdimg').naturalHeight||2464, s0=S()[slot()]||{};
    sv.setAttribute('viewBox','0 0 '+W0+' '+H0);
    if(!Gb){sv.innerHTML=''; return}
    const xy=r=>[(Gb[0]+(r.lon-E[0])/(E[1]-E[0])*(Gb[2]-Gb[0]))*W0,(1-(Gb[1]+(r.lat-E[2])/(E[3]-E[2])*(Gb[3]-Gb[1])))*H0];
    const want=[]; if(s0.syn&&SF.syn) want.push(['sfc','#111']); if(s0.met&&SF.met) want.push(['metar','#c0560f']);
    Promise.all(want.map(([k])=>obs(k))).then(sets=>{ if(my!==PV) return; let o='', n=0;
      sets.forEach((st,i)=>{const met=want[i][0]==='metar', dot=want[i][1];
        Object.values(st).forEach(r=>{ if(r.lat==null) return; const [x,y]=xy(r);
          if(x<Gb[0]*W0||x>Gb[2]*W0||y<(1-Gb[3])*H0||y>(1-Gb[1])*H0) return;
          if(PRM==='wind'){ if(r.ws==null) return; o+=barb(x,y,r.wd||0,r.ws,met?'#c0560f':'#111'); n++; return}
          const v=val(r,PRM); if(v==null) return; n++;
          o+=(met?'<rect x="'+(x-3.5).toFixed(1)+'" y="'+(y-3.5).toFixed(1)+'" width="7" height="7" fill="'+dot+'"/>':'<circle cx="'+x.toFixed(1)+'" cy="'+y.toFixed(1)+'" r="3" fill="'+dot+'"/>')+
             '<text x="'+(x+5).toFixed(1)+'" y="'+(y-4).toFixed(1)+'" font-size="20" font-family="Segoe UI,Arial,sans-serif" font-weight="600" fill="'+(met?'#c0560f':(PCOL[PRM]||'#111'))+
             '" stroke="#fff" stroke-width="4.5" paint-order="stroke" stroke-linejoin="round">'+fmtv(PRM,v)+'</text>'})});
      sv.innerHTML=o; g('wdinfo').textContent=caption()+' · '+n+' values'+(mode==='metar'?'':' · ◀ ▶ keys change level')});
  }
  function caption(){const s=S()[slot()]||{}, parts=[];
    if(s.syn&&SF.syn) parts.push('SYNOP '+(s.sy||'?')+' stations'); if(s.met&&SF.met) parts.push('METAR '+(s.me||'?')+' stations');
    return 'Surface'+(PRM!=='full'?' · '+prmName(PRM):'')+' · '+hr+' UTC '+fmt(day)+' · '+(parts.join(' + ')||'no station layer selected')}
  g('wdsyn').onchange=()=>{SF.syn=g('wdsyn').checked; try{localStorage.setItem('rsrwsfc',JSON.stringify(SF))}catch(e){} draw()};
  g('wdmet').onchange=()=>{SF.met=g('wdmet').checked; try{localStorage.setItem('rsrwsfc',JSON.stringify(SF))}catch(e){} draw()};
  g('wdday').onchange=()=>{day=g('wdday').value; draw()};
  g('wdhrs').onclick=e=>{const b=e.target.closest('button'); if(b&&!b.disabled){hr=b.dataset.h; draw()}};
  g('wdlev').onclick=e=>{const b=e.target.closest('button'); if(b){lev=b.dataset.l; draw()}};
  document.addEventListener('keydown',e=>{
    if(g('wind').hidden||!I||/INPUT|SELECT|TEXTAREA/.test((e.target||{}).tagName||'')) return;
    if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==='z'){e.preventDefault(); g('wdundo').onclick(); return}
    if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==='y'){e.preventDefault(); g('wdredo').onclick(); return}
    if(e.key==='Escape'&&cur){cur=null; render(); return}
    const L=levels(), i=L.indexOf(lev); if(i<0) return;
    if(e.key==='ArrowRight'&&i<L.length-1){lev=L[i+1]; draw()} if(e.key==='ArrowLeft'&&i>0){lev=L[i-1]; draw()}});
  setTool('none');
  window.WIND_SHOW=function(t){
    mode=t==='metar'?'metar':'wind';
    if(mode==='metar'){lev='sfc'; SF={syn:false,met:true}}
    else{SF={syn:true,met:true}; try{SF=Object.assign(SF,JSON.parse(localStorage.getItem('rsrwsfc')||'{}'))}catch(e){}}
    const m=location.hash.match(/^#wind-(\d+|sfc)/); if(m&&mode==='wind') lev=m[1];
    else if(lev==null){try{const v=JSON.parse(localStorage.getItem('rsrwwind')||'{}').l; lev=v==null?null:String(v)}catch(e){}}
    if(I) return draw(); if(busy) return; busy=true;
    fetch('winds/index.json?t='+Date.now()).then(r=>{if(!r.ok) throw 0; return r.json()})
      .then(j=>{I=j; I.v=Date.now().toString(36); busy=false; draw()})
      .catch(()=>{I={slots:{}}; busy=false; draw()});
  };
})();
</script>
"""

def patch_page(html):
    """Add the 'Upper-air Winds' tab. All anchors must be found, otherwise the page is left as it was."""
    tabs = "['tphi','delhi','ens','mme','adeck']"
    edits = [
        ('</style></head><body>', CSS + '</style></head><body>', 1),
        ('<button id="t_delhi">Station Indices (7 days)</button>',
         '<button id="t_delhi">Station Indices (7 days)</button><button id="t_wind">Upper-air Winds</button><button id="t_metar">METAR</button>', 1),
        ('<main id="nwp" hidden>', MAIN + '<main id="nwp" hidden>', 1),
        ('<script src="archive.js"></script>', '<script src="archive.js"></script>\n' + JS, 1),
        ("delhi:'Station Indices: Past 7 Days',", "delhi:'Station Indices: Past 7 Days',wind:'Surface and Upper-air Charts',metar:'METAR: surface observations',", 1),
        (tabs, "['tphi','delhi','wind','metar','ens','mme','adeck']", 2),
        ("g('delhi').hidden=t!=='delhi';", "g('delhi').hidden=t!=='delhi'; g('wind').hidden=!(t==='wind'||t==='metar');", 1),
        ("if(t==='delhi') window.DELHI_SHOW(); else if(t!=='tphi')",
         "if(t==='delhi') window.DELHI_SHOW(); else if(t==='wind'||t==='metar') window.WIND_SHOW(t); else if(t!=='tphi')", 1),
    ]
    bad = [o[:60] for o, _, n in edits if html.count(o) != n]
    if bad:
        print("  Upper-air Winds tab NOT added - the page template changed; anchors not found:", bad)
        return html
    for o, n, _ in edits: html = html.replace(o, n)
    return html


# ------------------------------------------------------------------ hook into rsrw_tphigrams.py
def install(R):
    """R = globals() of rsrw_tphigrams.py (called from its last lines, after rsrw_delhi.install)."""
    ctx = {}
    R['ARCHIVE_HTML'] = patch_page(R['ARCHIVE_HTML'])

    orig_process = R['process']
    def process(src, date, hour, out):
        ctx.update(date=date, hour=hour, out=out)
        def peek(src):
            for item in src:
                try:
                    if not item[2]: learn_position(item[0], item[1])
                except Exception: pass
                yield item
        return orig_process(peek(src), date, hour, out)
    R['process'] = process

    orig_chart = R['make_chart']
    def make_chart(S, station, idx, when, out_png):
        try: save_station(ctx['out'], ctx['date'], ctx['hour'], idx, station, S)
        except Exception as e: print(f"  winds not saved for {idx}: {e}")
        return orig_chart(S, station, idx, when, out_png)
    R['make_chart'] = make_chart

    R['EXTRA_FILES'] = extra_files
    R['EXTRA_KEEP'] = keep_remote
