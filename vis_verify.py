#!/usr/bin/env python3
"""Verification of the Delhi IGI (VIDP) visibility models (tab "Delhi IGI Visibility", sub-tab Verification).

    python vis_verify.py                          # uses the token-free public address, needs push access
    python vis_verify.py --dir ../vis-archive     # work on a local copy of the branch, nothing is pushed

Reads every bulletin on the branch vis-archive (det/*.txt, ens/*.txt, mix/*.txt), downloads the VIDP METARs from the Iowa
Environmental Mesonet and writes, on the same branch:
    verif/metar.csv    every METAR / SPECI used, kept for ever
    verif/verif.json   observed nights and the forecasts for them; delhi-visibility.html computes the scores

Night = 18Z-06Z (23:30-11:30 IST), named by its morning. The observed minimum is that of the hourly visibility
(report nearest to each hour, within 20 min; at least 8 of the 13 hours), which is the definition both models were
trained on. Needs only Python and git.
"""
import argparse, csv, datetime as dt, io, json, pathlib, re, subprocess, sys, tempfile, time, urllib.parse, urllib.request

REPO = "https://github.com/krishhindustan-creator/cyclone-nwp"
BRANCH = "vis-archive"
HERE = pathlib.Path(__file__).resolve().parent
H = dt.timedelta(hours=1)
EVENTS = ("le50", "lt200", "lt500", "lt1000")
# Alert probabilities of the ensemble's night outlook (NIGHT_ALERT_PROB in ensemble/palam_wx/config.py of
# vidp-visibility-models; keep the same). The deterministic bulletin marks its own alerts.
ENS_ALERT = {"le50": 25, "lt200": 30, "lt500": 45, "lt1000": 55}
ENS_LEVEL = (("VERY DENSE", 0), ("DENSE", 1), ("MODERATE", 2), ("FOG", 3))
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


# ---------------------------------------------------------------- bulletins
def night_index(init, morning):
    """0 = the coming night, 1 = the one after ..."""
    return (morning - init.date()).days - 1


def parse_det(txt, init):
    f = {}
    for e, label in zip(EVENTS, (r"Very dense fog \(0-50 m\)", r"Dense fog or worse \(<200 m\)",
                                 r"Moderate fog or worse \(<500 m\)", r"Any fog \(<1000 m\)")):
        f[e] = re.search(rf"^\s*{label}\s+(\d+) %\s+\(alert at (\d+) %\)(\s+ALERT)?", txt, re.M)
        if not f[e]:
            raise ValueError(f"no probability for {e}")
    q = re.search(r"Ensemble night minimum: (\d+) m \(10-90 %: (\d+)-(\d+) m\)", txt)
    n = re.search(r"Night 18Z \d+ \w+ - 06Z (\d+) (\w{3}) (\d{4})", txt)
    if not (q and n):
        raise ValueError("no night minimum or night")
    morning = dt.date(int(n[3]), MONTHS.index(n[2]) + 1, int(n[1]))
    hrs = [None] * 13
    start = dt.datetime.combine(morning, dt.time()) - 6 * H
    for d, mon, hh, v in re.findall(r"^\s*(\d\d) (\w{3}) (\d\d)Z\s+T .*?/\s*(\d+) m\s*$", txt, re.M):
        for i in range(13):
            t = start + i * H
            if (t.day, t.month, t.hour) == (int(d), MONTHS.index(mon) + 1, int(hh)):
                hrs[i] = int(v)
    return [dict(morning=morning, p=[int(f[e][1]) for e in EVENTS], a=[int(bool(f[e][3])) for e in EVENTS],
                 q=[int(q[2]), int(q[1]), int(q[3])], h=hrs)]


def parse_ens(txt, init):
    vis = {}
    for lead, v in re.findall(r"^\s*\d\d/\d{4}Z\s+\d\d/\d{4}\s+(\d+)\s+(\d+)\s", txt, re.M):
        vis[init + int(lead) * H] = int(v)
    out = []
    for d, mon, p, q, level in re.findall(
            r"^\s*\d\d/(\d\d) (\w{3})((?:\s+\d+%){4})\s+(\d+ \(\d+-\d+\))\s+[\d.]+\s+[\d.]+\s+(\S.*?)\s*$", txt, re.M):
        morning = next((x for x in (init.date() + dt.timedelta(days=k) for k in range(1, 5))
                        if (x.day, x.month) == (int(d), MONTHS.index(mon) + 1)), None)
        if not morning:
            raise ValueError(f"night {d} {mon} does not belong to this run")
        p = [int(x) for x in re.findall(r"\d+", p)]
        # printed probabilities are rounded, so the printed level decides wherever it can
        a = [int(x >= ENS_ALERT[e]) for x, e in zip(p, EVENTS)]
        top = next((i for word, i in ENS_LEVEL if level.startswith(word)), 4)
        a = [0 if i < top else 1 if i == top else x for i, x in enumerate(a)]
        q50, q10, q90 = (int(x) for x in re.findall(r"\d+", q))
        start = dt.datetime.combine(morning, dt.time()) - 6 * H
        h = [vis.get(start + i * H) for i in range(13)]
        out.append(dict(morning=morning, p=p, a=a, q=[q10, q50, q90], h=h if any(h) else None))
    if not out:
        raise ValueError("no night outlook")
    return out


def parse_mix(txt, init):
    """Combined forecast: 12Z run and the 18Z, 21Z, 00Z updates, all for the same night."""
    f = re.findall(r"^  \S.*?\s(\d+) %\s+\(alert at \d+ %\)(\s+ALERT)?", txt, re.M)
    q = re.search(r"^Night minimum: (\d+) m \(10-90 %: (\d+)-(\d+) m\)", txt, re.M)
    n = re.search(r"^Night 18Z \d+ \w+ - 06Z (\d+) (\w{3}) (\d{4})", txt, re.M)
    if not (len(f) == 4 and q and n):
        raise ValueError("no probabilities, night minimum or night")
    return [dict(morning=dt.date(int(n[3]), MONTHS.index(n[2]) + 1, int(n[1])), p=[int(x) for x, _ in f],
                 a=[int(bool(x)) for _, x in f], q=[int(q[2]), int(q[1]), int(q[3])], h=None)]


# ---------------------------------------------------------------- observations
def vis_m(metar):
    """Prevailing visibility (m) of a METAR, 10000 = 10 km or more; None if absent (same rules as the models)."""
    t = re.split(r"\s(?:TEMPO|BECMG|NOSIG|RMK)\b", metar)[0].split()
    for i, x in enumerate(t):
        if re.fullmatch(r"(\d{3}|VRB)\d{2,3}(G\d{2,3})?(KT|MPS)", x):
            for u in t[i + 1:i + 3]:
                if u == "CAVOK":
                    return 10000
                m = re.fullmatch(r"(\d{4})(NDV|[NSEW]{1,2})?", u)
                if m:
                    return 10000 if int(m[1]) >= 9999 else int(m[1])
                if not re.fullmatch(r"\d{3}V\d{3}", u):
                    break
            break
    return None


def get(url):
    for k in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "vis-verify"}), timeout=120) as r:
                return r.read().decode()
        except Exception as e:                                    # noqa: BLE001
            err = e
            time.sleep(10 * (k + 1))
    raise RuntimeError(f"{url.split('?')[0]}: {err}")


def fetch_iem(start, end):
    end = end + dt.timedelta(days=1)
    q = dict(station="VIDP", data="metar", tz="Etc/UTC", format="onlycomma", latlon="no", missing="M", trace="T",
             year1=start.year, month1=start.month, day1=start.day, year2=end.year, month2=end.month, day2=end.day)
    txt = get("https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py?" + urllib.parse.urlencode(q)
              + "&report_type=3&report_type=4")
    if not txt.startswith("station,valid,metar"):
        raise RuntimeError("IEM: unexpected answer: " + txt[:100])
    return {r["valid"]: r["metar"] for r in csv.DictReader(io.StringIO(txt))}   # a correction replaces the first report


def fetch_awc(start, end):
    hours = min(int((end - start) / H) + 24, 360)
    j = json.loads(get(f"https://aviationweather.gov/api/data/metar?ids=VIDP&format=json&hours={hours}"))
    return {f"{dt.datetime.fromtimestamp(m['obsTime'], dt.timezone.utc):%Y-%m-%d %H:%M}": m["rawOb"] for m in j}


def update_metars(path, first, now):
    old = {}
    if path.exists():
        with path.open(newline="") as f:
            old = {r["valid"]: r["metar"] for r in csv.DictReader(f)}
    start = first
    if old and min(old) <= f"{first + dt.timedelta(days=1):%Y-%m-%d %H:%M}":
        start = max(first, dt.datetime.strptime(max(old), "%Y-%m-%d %H:%M") - dt.timedelta(days=5))
    try:
        new = fetch_iem(start, now)
    except Exception as e:                                        # noqa: BLE001
        print(f"::warning::{e}; using aviationweather.gov")
        new = fetch_awc(start, now)
    old.update(new)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["valid", "metar"])
        w.writerows(sorted(old.items()))
    return old


def observed_nights(metars, now):
    hourly, every = {}, []
    for s, m in sorted(metars.items()):
        t, v = dt.datetime.strptime(s, "%Y-%m-%d %H:%M"), vis_m(m)
        if v is None:
            continue
        every.append((t, v))
        h = (t + H / 2).replace(minute=0)
        off = abs(t - h)
        if off <= dt.timedelta(minutes=20) and (h not in hourly or off < hourly[h][0]):
            hourly[h] = (off, v)
    out = []
    if not every:
        return out
    day = every[0][0].date()
    while dt.datetime.combine(day, dt.time(6, 25)) <= now:        # the 06Z report has had time to arrive
        s = dt.datetime.combine(day, dt.time()) - 6 * H
        h = [hourly.get(s + i * H, (0, None))[1] for i in range(13)]
        got = [v for v in h if v is not None]
        low = [v for t, v in every if s <= t <= s + 12 * H]
        if got:
            out.append(dict(n=str(day), h=h, min=min(got) if len(got) >= 8 else None, low=min(low)))
        day += dt.timedelta(days=1)
    return out


# ---------------------------------------------------------------- the archive
def git(d, *a, check=True):
    r = subprocess.run(["git", "-C", str(d), *a], capture_output=True, text=True)
    if check and r.returncode:
        sys.exit(f"git {a[0]} failed: {r.stderr.strip()}")
    return r


def published(d):
    """{(model, run): time its bulletin last changed}, from the commits of vis_publish.py."""
    out = {}
    for line in git(d, "log", "--format=%ct %s").stdout.splitlines():
        m = re.fullmatch(r"(\d+) Visibility (det|ens|mix) (\d{10})", line)
        if m:
            out.setdefault((m[2], m[3]), f"{dt.datetime.fromtimestamp(int(m[1]), dt.timezone.utc):%Y-%m-%dT%H:%MZ}")
    return out


def build(d, now):
    pub, fc, bad = published(d), [], []
    for m, parse in (("det", parse_det), ("ens", parse_ens), ("mix", parse_mix)):
        for f in sorted((d / m).glob("*.txt")):
            if not re.fullmatch(r"\d{10}", f.stem):
                continue
            try:
                init = dt.datetime.strptime(f.stem, "%Y%m%d%H")
                for r in parse(f.read_text(encoding="utf-8"), init):
                    fc.append(dict(m=m, ic=f.stem, k=0 if m == "mix" else night_index(init, r["morning"]), n=str(r["morning"]), p=r["p"],
                                   a=r["a"], q=r["q"], h=r["h"], pub=pub.get((m, f.stem))))
            except (ValueError, IndexError) as e:
                bad.append(f"{m} {f.stem}")
                print(f"::warning::bulletin {m}/{f.name} not understood: {e}")
    if not fc:
        sys.exit("no bulletin could be read")
    first = dt.datetime.strptime(min(x["ic"] for x in fc)[:8], "%Y%m%d") - dt.timedelta(days=2)
    nights = observed_nights(update_metars(d / "verif" / "metar.csv", first, now), now)
    clim = json.loads((HERE / "vis_clim.json").read_text())["doy"]
    for x in nights:
        x["c"] = clim[str(min(dt.date.fromisoformat(x["n"]).timetuple().tm_yday, 365))]
    old = d / "verif" / "verif.json"
    body = dict(events=EVENTS, bad=bad, nights=nights, fc=fc)
    prev = json.loads(old.read_text()) if old.exists() else {}
    if {k: v for k, v in prev.items() if k != "updated"} != json.loads(json.dumps(body)):
        rows = lambda a: "[\n" + ",\n".join(json.dumps(x, separators=(",", ":")) for x in a) + "]"
        old.write_text(f'{{"updated":"{now:%Y-%m-%dT%H:%MZ}","events":{json.dumps(EVENTS)},"bad":{json.dumps(bad)},\n'
                       f'"nights":{rows(nights)},\n"fc":{rows(fc)}}}\n')
    done = {x["n"] for x in nights if x["min"] is not None}
    print(f"{len(fc)} night forecasts, {sum(x['n'] in done for x in fc)} verified, latest night {max(done, default='none')}")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--repo", default=REPO)
    p.add_argument("--dir", type=pathlib.Path, help="local copy of the branch; nothing is pushed")
    a = p.parse_args()
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    if a.dir:
        return build(a.dir, now)
    for _ in range(4):                             # again from a fresh copy if a run was published meanwhile
        with tempfile.TemporaryDirectory() as t:
            d = pathlib.Path(t) / "a"
            # the bulletins only: the charts (many MB) stay on the server
            git(t, "clone", "-q", "--filter=blob:none", "--no-checkout", "--single-branch", "-b", BRANCH, a.repo, str(d))
            git(d, "sparse-checkout", "set", "--no-cone", "/det/*.txt", "/ens/*.txt", "/mix/*.txt", "/verif/")
            git(d, "checkout", "-q", BRANCH)
            build(d, now)
            git(d, "add", "verif")
            if git(d, "diff", "--cached", "--quiet", check=False).returncode == 0:
                return print("nothing new")
            git(d, "-c", "user.name=nwp-bot", "-c", "user.email=nwp-bot@users.noreply.github.com",
                "commit", "-q", "-m", f"Visibility verification {now:%Y-%m-%d %H:%M} UTC")
            r = git(d, "push", "-q", a.repo, f"HEAD:refs/heads/{BRANCH}", check=False)
            if r.returncode == 0:
                return print("published")
            if not re.search(r"rejected|fetch first|cannot lock ref", r.stderr):
                break
    sys.exit("push failed: " + r.stderr.strip())


if __name__ == "__main__":
    main()
