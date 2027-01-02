#!/usr/bin/env python3
"""Put one run of a Delhi IGI (VIDP) visibility model on the web site (tab "Delhi IGI Visibility").

    python vis_publish.py det 2026122512 --chart RMCGram.png    --bulletin bulletin.txt
    python vis_publish.py ens 2026122512 --chart RMCENSGram.png --bulletin bulletin.txt

det = Deterministic Model (RMC Gram), ens = Ensemble Model (RMC ENSGram), mix = Combined forecast; the run is YYYYMMDDHH in UTC.
Files go to the branch vis-archive (kept for ever) as <model>/<run>.png and .txt, plus index.json, which the
page reads. Publishing a run again replaces it. Needs only git, with push access to the repository.
"""
import argparse, datetime, hashlib, json, pathlib, re, shutil, subprocess, sys, tempfile

REPO = "https://github.com/krishhindustan-creator/cyclone-nwp"
BRANCH = "vis-archive"
MODELS = ("det", "ens", "mix")


def git(d, *a, check=True):
    r = subprocess.run(["git", "-C", str(d), *a], capture_output=True, text=True)
    if check and r.returncode:
        sys.exit(f"git {a[0]} failed: {r.stderr.strip()}")
    return r


def write_index(d):
    """index.json is always rebuilt from the files, so it cannot disagree with them."""
    idx = {}
    for m in MODELS:
        runs = {}
        for f in sorted((d / m).glob("*")):
            if re.fullmatch(r"\d{10}\.(png|txt)", f.name):
                runs.setdefault(f.stem, {})[f.suffix[1:]] = f.read_bytes()
        idx[m] = [{"ic": ic, "png": "png" in x, "txt": "txt" in x,
                   "v": hashlib.sha1(b"".join(x[e] for e in sorted(x))).hexdigest()[:8]}
                  for ic, x in sorted(runs.items(), reverse=True)]
    (d / "index.json").write_text(json.dumps(idx, indent=1) + "\n")


def add(d, model, run, chart, bulletin):
    (d / model).mkdir(parents=True, exist_ok=True)
    if chart:
        shutil.copyfile(chart, d / model / f"{run}.png")
    if bulletin:
        shutil.copyfile(bulletin, d / model / f"{run}.txt")
    write_index(d)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("model", choices=MODELS)
    p.add_argument("run", help="YYYYMMDDHH (UTC)")
    p.add_argument("--chart", type=pathlib.Path)
    p.add_argument("--bulletin", type=pathlib.Path)
    p.add_argument("--repo", default=REPO)
    a = p.parse_args()
    try:
        if not re.fullmatch(r"\d{10}", a.run):
            raise ValueError
        datetime.datetime.strptime(a.run, "%Y%m%d%H")
    except ValueError:
        p.error("run must be YYYYMMDDHH")
    if not (a.chart or a.bulletin):
        p.error("give --chart, --bulletin or both")
    if a.chart and a.chart.read_bytes()[:4] != b"\x89PNG":
        p.error("--chart must be a PNG file")
    if a.bulletin and not a.bulletin.read_text(encoding="utf-8").strip():
        p.error("--bulletin is empty")

    for attempt in range(4):                       # again from a fresh copy if another run was pushed meanwhile
        with tempfile.TemporaryDirectory() as t:
            d = pathlib.Path(t) / "a"
            heads = subprocess.run(["git", "ls-remote", "--heads", a.repo, BRANCH], capture_output=True, text=True)
            if heads.returncode:
                sys.exit("cannot reach the repository: " + heads.stderr.strip())
            if heads.stdout.strip():
                git(t, "clone", "-q", "--depth", "1", "-b", BRANCH, a.repo, str(d))
            else:
                git(t, "init", "-q", "-b", BRANCH, str(d))
            add(d, a.model, a.run, a.chart, a.bulletin)
            git(d, "add", "-A")
            if git(d, "diff", "--cached", "--quiet", check=False).returncode == 0:
                print("already published, nothing changed")
                return
            git(d, "-c", "user.name=nwp-bot", "-c", "user.email=nwp-bot@users.noreply.github.com",
                "commit", "-q", "-m", f"Visibility {a.model} {a.run}")
            r = git(d, "push", "-q", a.repo, f"HEAD:refs/heads/{BRANCH}", check=False)
            if r.returncode == 0:
                print(f"published {a.model} {a.run}")
                return
            if not re.search(r"rejected|fetch first|cannot lock ref", r.stderr):
                break
    sys.exit("push failed: " + r.stderr.strip())


if __name__ == "__main__":
    main()
