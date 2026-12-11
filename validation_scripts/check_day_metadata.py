r"""Daily metadata / sanity checks for UCoMP L0 data.

Automates the "did today's data have any metadata issues?" question.

Checks
------
FITS files (every *.l0.fts in the day directory):
  F1  Beam configuration matches DATATYPE
        dark -> DARKSHUT=in
        flat -> DIFFUSR=in, OCCLTR=out, DARKSHUT=out, COVER=out
        sci  -> OCCLTR=in, DIFFUSR=out, DARKSHUT=out, COVER=out
  F2  Standa "dead read" signature: POLANGLE == -110.21 (raw position 0),
      or OCCLTR-X / OCCLTR-Y outside the sane in-beam range.
  F3  Flats: image centre is darker than the surrounding field
      (= occulter physically in the beam, whatever the header says).
  F4  FILTER keyword matches the wavelength token in the file name.
  F5  Keywords that should be constant across extensions really are
      (DATATYPE, OCCLTR, DIFFUSR, DARKSHUT, COVER, CALOPTIC).

Logs (YYYYMMDD.log and YYYYMMDDmech.log):
  L1  Error / failure lines (move errors, rejected requests, recipes that exited early,
      Standa stages stuck busy > 120 s).
  L2  No "Mech Controller Init done" before the day's first data
      (controller left running overnight: the 11-28 / 11-30 failure mode).

Config:
  C1  [Mech In Beam Pos] Occ X / Occ Y in instrument_config.ini are sane.

Usage
-----
  python check_day_metadata.py                 # check today (local date), once
  python check_day_metadata.py 20261130        # check a given day
  python check_day_metadata.py --watch         # keep running, check new files as they arrive
  python check_day_metadata.py --watch --interval 120

Findings are printed and appended to D:\data\metadata-checks\<YYYYMMDD>_metadata_check.log.
In --watch mode each finding is reported only once.
"""

from __future__ import annotations

import argparse
import configparser
import datetime as dt
import re
import sys
import time
from pathlib import Path

import numpy as np
from astropy.io import fits

# ----------------------------------------------------------------------------- settings
DATA_ROOT = Path(r"D:\data\obs-code")
INSTRUMENT_CONFIG = Path(r"C:\ucomp-configuration\config\instrument_config.ini")
REPORT_DIR = Path(r"D:\data\metadata-checks")  # kept out of the day dirs that get copied

OCC_X_MIN, OCC_X_MAX = 50.0, 70.0   # mm, sane in-beam range (real values ~62.3)
OCC_Y_MIN, OCC_Y_MAX = 3.0, 7.0     # mm (real values ~4.5-4.9)
POLANGLE_DEAD = -110.21             # Cal Pol value produced by a raw Standa read of 0
FLAT_CENTRE_RATIO_MIN = 0.9         # centre/off-centre below this => occulter in beam

EXPECTED = {
    "dark": {"DARKSHUT": "in"},
    "flat": {"DIFFUSR": "in", "OCCLTR": "out", "DARKSHUT": "out", "COVER": "out"},
    "sci": {"OCCLTR": "in", "DIFFUSR": "out", "DARKSHUT": "out", "COVER": "out"},
}
CONSTANT_KEYS = ("DATATYPE", "OCCLTR", "DIFFUSR", "DARKSHUT", "COVER", "CALOPTIC")
# Files whose extensions legitimately mix DATATYPEs (keys allowed to differ in them).
# Pol-cal files end with flat extensions taken with the cal optics out.
ALLOWED_MIXES = {frozenset({"cal", "flat"}): {"DATATYPE", "CALOPTIC"}}
# Cookbooks whose flats are taken with the occulter in on purpose.
# For these, flats expect OCCLTR=in and the occulter-shadow image check (F3) is skipped.
OCCULTER_IN_FLAT_PLANS = {"eng_flat_occulter.cbk"}

LOG_PATTERNS = [
    (re.compile(r"Error occurred at", re.I), "error"),
    (re.compile(r"An error prevented", re.I), "move failed"),
    (re.compile(r"Invalid Mech request", re.I), "rejected mech request"),
    (re.compile(r"Recipe exited early", re.I), "recipe exited early"),
    # Standa reconnect / reconnect-skipped lines are deliberately not reported: they are
    # troubleshooting noise. A Standa outage that matters shows up in the data as F2.
    # The exception is the stuck-claim warning from the reconnect controller: it is only
    # logged when the same stage(s) have stayed busy on every check for > 120 s.
    (re.compile(r"Standa stage\(s\) busy > \d+ s", re.I), "Standa stage stuck busy"),
    (re.compile(r"DROPPED|rejected", re.I), "dropped/rejected"),
    (re.compile(r"Waiting over", re.I), "long mech wait"),
]
LOG_TIME = re.compile(r"^(\d{1,2}/\d{1,2}/\d{4} \d{1,2}:\d{2}:\d{2} [AP]M):")


# ----------------------------------------------------------------------------- helpers
class Report:
    """Collects findings; each (key) is reported once per run."""

    def __init__(self, out_file: Path):
        self.out_file = out_file
        self.seen: set[str] = set()
        self.count = 0
        self.by_check: dict[tuple[str, str], int] = {}

    def summary(self) -> str:
        names = {"F1": "beam config vs DATATYPE", "F2": "Standa dead read / occulter pos",
                 "F3": "flat with occulter shadow", "F4": "FILTER vs file name",
                 "F5": "keyword changes inside file", "L2": "controller not restarted",
                 "C1": "in-beam config", "LOG": "log lines", "other": "other"}
        return "\n".join(f"   {n:5d} {lvl:5s} {chk:5s} {names.get(chk, chk)}"
                         for (chk, lvl), n in sorted(self.by_check.items()))

    def add(self, key: str, level: str, msg: str) -> None:
        if key in self.seen:
            return
        self.seen.add(key)
        self.count += 1
        m = re.search(r":(F\d|L\d|C\d)(?::|$)", ":" + key)
        check = m.group(1) if m else ("LOG" if level == "LOG" else "other")
        self.by_check[(check, level)] = self.by_check.get((check, level), 0) + 1
        line = f"{level:5s} {msg}"
        print(line, flush=True)
        try:
            with self.out_file.open("a", encoding="utf-8") as fh:
                fh.write(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {line}\n")
        except OSError as exc:
            print(f"WARN  could not write {self.out_file}: {exc}", flush=True)


def hdr_get(h0, h1, key):
    return h0.get(key, h1.get(key))


def norm(v):
    return str(v).strip().lower() if v is not None else None


def first_plane(data) -> np.ndarray:
    d = np.asarray(data, dtype=float)
    while d.ndim > 2:
        d = d[0]
    return d


# ----------------------------------------------------------------------------- FITS checks
def check_fits(path: Path, rep: Report) -> dict | None:
    name = path.name
    try:
        # memmap=False: L0 files use BZERO, which astropy can't memory-map
        with fits.open(path, memmap=False) as hdul:
            h0 = hdul[0].header
            exts = hdul[1:]
            if not exts:
                rep.add(f"{name}:noext", "ERROR", f"{name}: no image extensions")
                return None
            h1 = exts[0].header
            dtype = norm(hdr_get(h0, h1, "DATATYPE"))
            info = {"name": name, "datatype": dtype}
            plan = str(h0.get("OBS_PLAN", "")).strip()
            occ_in_flat = plan.lower() in {p.lower() for p in OCCULTER_IN_FLAT_PLANS}
            testing = h0.get("TESTING") is True
            beam_level = "INFO" if testing else "ERROR"
            note = " [TESTING=T]" if testing else ""

            # F1 beam configuration vs DATATYPE
            expected = dict(EXPECTED.get(dtype, {}))
            if dtype == "flat" and occ_in_flat:
                expected["OCCLTR"] = "in"
            for key, want in expected.items():
                got = norm(hdr_get(h0, h1, key))
                if got != want:
                    rep.add(f"{name}:F1:{key}", beam_level,
                            f"{name}: {dtype} but {key}={got} (expected {want}){note}")

            # F2 Standa dead-read signature
            pol = hdr_get(h0, h1, "POLANGLE")
            if pol is not None and abs(float(pol) - POLANGLE_DEAD) < 0.01:
                rep.add(f"{name}:F2:pol", "ERROR",
                        f"{name}: POLANGLE={pol} -> Standa stages not responding (raw read 0)")
            occx, occy = hdr_get(h0, h1, "OCCLTR-X"), hdr_get(h0, h1, "OCCLTR-Y")
            if occx is not None and occy is not None:
                if not (OCC_X_MIN <= float(occx) <= OCC_X_MAX and OCC_Y_MIN <= float(occy) <= OCC_Y_MAX):
                    rep.add(f"{name}:F2:occ", "ERROR",
                            f"{name}: OCCLTR-X/Y = {occx}/{occy} outside sane in-beam range")

            # F4 FILTER vs file name wavelength token
            m = re.search(r"\.ucomp\.(\d+)\.l0", name)
            filt = hdr_get(h0, h1, "FILTER")
            if m and filt is not None and str(filt).strip() != m.group(1):
                rep.add(f"{name}:F4", "ERROR",
                        f"{name}: FILTER={filt} but file name says {m.group(1)}")

            # F5 constant keywords across extensions
            #    (e.g. dark shutter closing part way through a science file)
            dtypes = frozenset(norm(e.header.get("DATATYPE")) for e in exts)
            allowed = ALLOWED_MIXES.get(dtypes, set())
            for key in CONSTANT_KEYS:
                if key in allowed:
                    continue
                per_ext = [norm(e.header.get(key, h0.get(key))) for e in exts]
                if len(set(per_ext)) > 1:
                    first = per_ext[0]
                    odd = [i for i, v in enumerate(per_ext, 1) if v != first]
                    rep.add(f"{name}:F5:{key}", "ERROR",
                            f"{name}: {key}={first} in ext 1 but differs in ext "
                            f"{odd[0]}-{odd[-1]} ({len(odd)} of {len(per_ext)}): "
                            f"{sorted(set(map(str, per_ext)))}")

            # F3 flats: occulter shadow in the image
            if dtype == "flat" and not occ_in_flat:
                d = first_plane(exts[0].data)
                ny, nx = d.shape
                c = d[ny // 2 - 50: ny // 2 + 50, nx // 2 - 50: nx // 2 + 50].mean()
                r = d[ny // 2 - 50: ny // 2 + 50, nx // 2 + 300: nx // 2 + 400].mean()
                ratio = c / r if r else float("nan")
                if ratio < FLAT_CENTRE_RATIO_MIN:
                    rep.add(f"{name}:F3", beam_level,
                            f"{name}: flat centre/off-centre = {ratio:.2f} -> occulter physically in beam{note}")
            return info
    except Exception as exc:  # file still being written, corrupt, ...
        rep.add(f"{name}:read", "WARN", f"{name}: could not read ({exc.__class__.__name__}: {exc})")
        return None


# ----------------------------------------------------------------------------- log checks
def parse_time(line: str):
    m = LOG_TIME.match(line)
    if m:
        try:
            return dt.datetime.strptime(m.group(1), "%m/%d/%Y %I:%M:%S %p")
        except ValueError:
            pass
    return None


def check_logs(day_dir: Path, day: str, rep: Report, first_data_time: dt.datetime | None) -> None:
    init_times = []
    for log in (day_dir / f"{day}.log", day_dir / f"{day}mech.log"):
        if not log.exists():
            continue
        for line in log.read_text(errors="replace").splitlines():
            t = parse_time(line)
            if t is None:
                continue  # continuation lines of multi-line errors
            if "Init done" in line:
                init_times.append(t)
            for pat, label in LOG_PATTERNS:
                if pat.search(line):
                    rep.add(f"{log.name}:{line}", "LOG", f"{log.name} [{label}] {line.strip()[:200]}")
                    break

    # L2 controller not restarted before the first data of the day
    if first_data_time is not None:
        if not any(t <= first_data_time for t in init_times):
            rep.add("L2", "WARN",
                    f"No 'Mech Controller Init done' before first data "
                    f"({first_data_time:%H:%M:%S}); mech controller was left running overnight")


# ----------------------------------------------------------------------------- config check
def check_config(rep: Report) -> None:
    if not INSTRUMENT_CONFIG.exists():
        rep.add("C1:missing", "WARN", f"{INSTRUMENT_CONFIG} not found")
        return
    cp = configparser.ConfigParser(inline_comment_prefixes=("#",), strict=False)
    cp.optionxform = str
    try:
        cp.read(INSTRUMENT_CONFIG)
        sec = next(s for s in cp.sections() if s.strip() == "Mech In Beam Pos")
        x = float(cp[sec]["Occ X"])
        y = float(cp[sec]["Occ Y"])
    except Exception as exc:
        rep.add("C1:parse", "WARN", f"could not read [Mech In Beam Pos] Occ X/Y: {exc}")
        return
    if not (OCC_X_MIN <= x <= OCC_X_MAX and OCC_Y_MIN <= y <= OCC_Y_MAX):
        rep.add(f"C1:{x}:{y}", "ERROR",
                f"instrument_config.ini [Mech In Beam Pos] Occ X/Y = {x}/{y} not sane")


# ----------------------------------------------------------------------------- driver
def file_time(day: str, name: str) -> dt.datetime | None:
    """L0 file names are UT: YYYYMMDD.HHMMSS... ; convert to local (HST, UTC-10)."""
    m = re.match(r"(\d{8})\.(\d{6})", name)
    if not m:
        return None
    ut = dt.datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S")
    return ut - dt.timedelta(hours=10)


def run_once(day: str, rep: Report, done: set[str]) -> None:
    day_dir = DATA_ROOT / day
    if not day_dir.is_dir():
        print(f"no data directory {day_dir}", flush=True)
        return
    files = sorted(day_dir.glob("*.l0.fts"))
    now = time.time()
    for f in files:
        if f.name in done:
            continue
        if now - f.stat().st_mtime < 30:  # probably still being written
            continue
        check_fits(f, rep)
        done.add(f.name)
    first = file_time(day, files[0].name) if files else None
    check_logs(day_dir, day, rep, first)
    check_config(rep)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("day", nargs="?", help="YYYYMMDD (default: today, local time)")
    ap.add_argument("--watch", action="store_true", help="keep running and check new files")
    ap.add_argument("--interval", type=int, default=60, help="seconds between checks in --watch")
    args = ap.parse_args()

    done: set[str] = set()
    rep = None
    while True:
        day = args.day or dt.date.today().strftime("%Y%m%d")
        if rep is None or not rep.out_file.name.startswith(day):  # new day in watch mode
            REPORT_DIR.mkdir(parents=True, exist_ok=True)
            out = REPORT_DIR / f"{day}_metadata_check.log"
            rep, done = Report(out), set()
            print(f"== UCoMP metadata check {day}  (report: {out})", flush=True)
        run_once(day, rep, done)
        if not args.watch:
            print(f"== {rep.count} finding(s), {len(done)} file(s) checked", flush=True)
            if rep.count:
                print(rep.summary(), flush=True)
            return 1 if rep.count else 0
        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main())
