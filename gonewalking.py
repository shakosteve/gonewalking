"""Download workout history and GPS tracks from MapMyFitness / MapMyWalk.

Usage:
    python gonewalking.py sync              # refresh stats CSV, download any missing TCX files
    python gonewalking.py sync --limit 5    # only download up to 5 new TCX files
    python gonewalking.py stats             # refresh the stats CSV only
    python gonewalking.py process           # rebuild tracks, clean stats CSV, KML and share pages from downloads
    python gonewalking.py places            # look up park/city for new walks, list unnamed spots
    python gonewalking.py photos            # match photos (PHOTOS_DIR in .env) to walks, publish albums
    python gonewalking.py token             # test the login token and show when it expires
    python gonewalking.py token --new       # paste a renewed token and its expiry date into .env
    python gonewalking.py token --expires 2027-01-28   # just record the token's expiry date

Authentication comes from MMF_AUTH_TOKEN in .env (the "auth-token" cookie from
a logged-in browser session on mapmyfitness.com).
"""

import argparse
import csv
import json
import os
import re
import sys
import time
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import unquote

import requests

import exports
import music
import photos
import places
import previews
import tracks

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
TCX_DIR = DATA_DIR / "tcx"
TRACKS_DIR = DATA_DIR / "tracks"
SITE_DATA_DIR = ROOT / "docs" / "data"
PLACE_OVERRIDES = ROOT / "place_overrides.csv"
PLACE_LINKS = ROOT / "place_links.csv"
PHOTO_OVERRIDES = ROOT / "photo_overrides.csv"
PHOTO_CONTENT = ROOT / "photo_content.csv"
SITE_DIR = ROOT / "docs"
ENV_FILE = ROOT / ".env"
STATS_CSV = DATA_DIR / "workouts.csv"
MANIFEST = DATA_DIR / "manifest.json"

BASE_URL = "https://www.mapmyfitness.com"
CSV_URL = f"{BASE_URL}/workout/export/csv"
TCX_URL = BASE_URL + "/workout/export/{workout_id}/tcx"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
)
WORKOUT_ID_RE = re.compile(r"/workout/(\d+)")


class AuthError(Exception):
    pass


def load_env(path=ROOT / ".env"):
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


def make_session(token=None):
    token = token or os.environ.get("MMF_AUTH_TOKEN")
    if not token:
        sys.exit("MMF_AUTH_TOKEN is not set. Add it to .env (see README).")
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    session.cookies.set("auth-token", token, domain=".mapmyfitness.com")
    return session


def token_expiry():
    """The token's expiry date from MMF_TOKEN_EXPIRES in .env (after load_env), or None if it isn't
    recorded. MapMyFitness itself never says."""
    text = os.environ.get("MMF_TOKEN_EXPIRES") or ""
    try:
        return date.fromisoformat(text.strip()) if text.strip() else None
    except ValueError:
        return None


def parse_expiry(text):
    """A date from what the person pasted: 2027-01-28, DevTools' 2027-01-28T18:04:11.000Z, the
    auth-token-expiry cookie's value (a date, possibly %-encoded) or a Unix timestamp."""
    text = unquote(text.strip().strip('"'))
    m = re.match(r"\d{4}-\d{2}-\d{2}", text)
    if m:
        return date.fromisoformat(m.group(0))
    if text.isdigit():
        seconds = int(text) / (1000 if len(text) > 11 else 1)
        return datetime.fromtimestamp(seconds, timezone.utc).date()
    try:
        return parsedate_to_datetime(text).date()
    except (TypeError, ValueError):
        raise ValueError(f"Couldn't read a date from {text!r}; type it as YYYY-MM-DD.")


def token_works(token):
    """True if MapMyFitness accepts the token, False if it sends us to the login page."""
    with make_session(token).get(CSV_URL, timeout=60, stream=True) as resp:
        if "/auth/login" in resp.url:
            return False
        resp.raise_for_status()
        return True


def update_env(token=None, expires=None, path=ENV_FILE):
    """Write a new token and/or expiry date into .env, keeping everything else as it was."""
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    lines = text.splitlines(keepends=True)
    newline = "\r\n" if "\r\n" in text else "\n"
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += newline
    wanted = {k: v for k, v in (("MMF_AUTH_TOKEN", token), ("MMF_TOKEN_EXPIRES", expires)) if v}
    token_line = None
    for i, line in enumerate(lines):
        body = line.rstrip("\r\n")
        key = body.split("=", 1)[0].strip() if "=" in body and not body.lstrip().startswith("#") else None
        if key == "MMF_AUTH_TOKEN":
            token_line = i
        if key in wanted:
            lines[i] = f"{key}={wanted.pop(key)}{line[len(body):]}"
    for key, value in wanted.items():
        # A new expiry line goes just below the token, where it's easy to find.
        at = token_line + 1 if key == "MMF_TOKEN_EXPIRES" and token_line is not None else len(lines)
        lines.insert(at, f"{key}={value}{newline}")
    tmp = path.with_name(path.name + ".part")
    tmp.write_text("".join(lines), encoding="utf-8", newline="")
    tmp.replace(path)


def describe_expiry(expiry):
    if expiry is None:
        return "Expiry date not recorded: run python gonewalking.py token --expires YYYY-MM-DD"
    days = (expiry - date.today()).days
    when = f"{expiry:%B} {expiry.day}, {expiry.year}"
    if days < 0:
        return f"Expired on {when} ({-days} days ago)."
    return f"Expires {when}, in {days} day{'s' if days != 1 else ''}."


def token_command(new=False, expires=None):
    """Check the login token, or record a renewed one and its expiry date, so the scheduled
    report's "token expires soon" warning starts counting from the new date."""
    load_env()
    token = os.environ.get("MMF_AUTH_TOKEN")
    if new:
        print("In your browser: log in at https://www.mapmyfitness.com, press F12, then Application >\n"
              "Cookies > https://www.mapmyfitness.com.")
        pasted = input("Paste the value of auth-token (Enter keeps the current one): ").strip().strip('"')
        token = pasted or token
        if not expires:
            expires = input("Paste the value or Expires date of auth-token-expiry: ").strip() or None
    if not token:
        sys.exit("MMF_AUTH_TOKEN is not set. Run: python gonewalking.py token --new")
    try:
        expiry = parse_expiry(expires) if expires else None
    except ValueError as exc:
        sys.exit(str(exc))

    print("Testing the token with MapMyFitness...")
    try:
        ok = token_works(token)
    except requests.RequestException as exc:
        sys.exit(f"Couldn't reach MapMyFitness to test the token ({exc}). Nothing was changed.")
    if not ok:
        sys.exit("MapMyFitness rejected this token (it sent us to the login page). Nothing was changed.")
    print("The token works.")

    changed_token = token != os.environ.get("MMF_AUTH_TOKEN")
    if changed_token or expiry:
        update_env(token if changed_token else None, expiry.isoformat() if expiry else None)
        saved = [s for s, on in (("the new token", changed_token), ("the expiry date", expiry)) if on]
        print(f"Saved {' and '.join(saved)} to .env.")
    elif new:
        print("Nothing changed in .env.")
    print(describe_expiry(expiry or token_expiry()))
    if changed_token and not expiry:
        print("Remember to record the new token's expiry date: python gonewalking.py token --expires YYYY-MM-DD")


def fetch(session, url, retries=4):
    """GET a URL, retrying transient failures. Raises AuthError if bounced to login."""
    for attempt in range(retries):
        try:
            resp = session.get(url, timeout=120)
        except requests.RequestException as exc:
            error = exc
        else:
            if "/auth/login" in resp.url:
                raise AuthError(
                    "MapMyFitness redirected to the login page: the auth token in .env "
                    "has expired or is wrong. Copy a fresh auth-token cookie from your browser."
                )
            if resp.status_code == 200:
                return resp
            if resp.status_code not in (429, 500, 502, 503, 504):
                resp.raise_for_status()
            error = requests.HTTPError(f"HTTP {resp.status_code} for {url}")
        wait = 5 * 2**attempt
        print(f"  {error}; retrying in {wait}s", file=sys.stderr)
        time.sleep(wait)
    raise error


def write_atomic(path, content):
    tmp = path.with_suffix(path.suffix + ".part")
    tmp.write_bytes(content)
    tmp.replace(path)


def load_manifest():
    if MANIFEST.exists():
        return json.loads(MANIFEST.read_text(encoding="utf-8"))
    return {"workouts": {}}


def save_manifest(manifest):
    manifest["updated_at"] = now_iso()
    write_atomic(MANIFEST, json.dumps(manifest, indent=1, sort_keys=True).encode("utf-8"))


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def refresh_stats(session):
    print(f"Downloading workout history CSV -> {STATS_CSV.relative_to(ROOT)}")
    resp = fetch(session, CSV_URL)
    if not resp.content.startswith(b"Date Submitted"):
        raise RuntimeError("Unexpected response for workout CSV (not a MapMyFitness export).")
    write_atomic(STATS_CSV, resp.content)
    workouts = read_workouts()
    print(f"  {len(workouts)} workouts in history")
    return workouts


def read_workouts():
    with STATS_CSV.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    workouts = []
    for row in rows:
        match = WORKOUT_ID_RE.search(row.get("Link", ""))
        if match:
            workouts.append({
                "id": match.group(1),
                "date": row["Workout Date"],
                "activity": row["Activity Type"],
                "distance_mi": row["Distance (mi)"],
            })
    return workouts


def download_tracks(session, workouts, manifest, limit=None, delay=2.0):
    pending = [
        w for w in workouts
        if w["id"] not in manifest["workouts"] or not (TCX_DIR / f"{w['id']}.tcx").exists()
    ]
    # Skip workouts we already know have no GPS track, unless retried explicitly.
    pending = [w for w in pending if manifest["workouts"].get(w["id"], {}).get("status") != "no_gps"]
    if limit is not None:
        pending = pending[:limit]
    print(f"{len(pending)} track(s) to download")

    for i, w in enumerate(pending, 1):
        path = TCX_DIR / f"{w['id']}.tcx"
        print(f"[{i}/{len(pending)}] {w['date']:>15}  {w['activity']:<10} {w['id']}", end="", flush=True)
        entry = {**w, "downloaded_at": now_iso()}
        try:
            content = fetch(session, TCX_URL.format(workout_id=w["id"])).content
            if b"<TrainingCenterDatabase" not in content[:1000]:
                raise RuntimeError("response is not a TCX file")
        except (requests.RequestException, RuntimeError) as exc:
            entry.update(status="error", error=str(exc))
            print(f"  FAILED: {exc}")
            manifest["workouts"][w["id"]] = entry
            save_manifest(manifest)
            continue
        points = content.count(b"<Position>")
        entry["gps_points"] = points
        if points:
            write_atomic(path, content)
            entry.update(status="ok", file=f"tcx/{path.name}")
            print(f"  {points} GPS points, {len(content) / 1e6:.1f} MB")
        else:
            entry["status"] = "no_gps"
            print("  no GPS points (skipped)")
        manifest["workouts"][w["id"]] = entry
        save_manifest(manifest)
        if i < len(pending):
            time.sleep(delay)


def process(force=False, fetch_places=False):
    tracks.process_all(STATS_CSV, TCX_DIR, TRACKS_DIR, force=force)
    found = places.update_places(TRACKS_DIR, DATA_DIR, PLACE_OVERRIDES, fetch_missing=fetch_places, links_path=PLACE_LINKS)
    exports.export_all(STATS_CSV, TRACKS_DIR, DATA_DIR, SITE_DATA_DIR)
    load_env()  # MUSIC_DATA, if the listening history isn't in the usual place
    music.update_music(ROOT, TRACKS_DIR, SITE_DATA_DIR)
    previews.update_previews(SITE_DIR, DATA_DIR)
    return found


def print_unknown_places(found):
    clusters = places.unknown_clusters(found)
    if not clusters:
        print("Every workout has a place name.")
        return
    print(f"\n{sum(len(c['walks']) for c in clusters)} workouts in {len(clusters)} spots have no park name.")
    print(f"Add names to {PLACE_OVERRIDES.name} (name,lat,lon,radius_m) and run process again.\n")
    for c in clusters:
        lat, lon = c["center"]
        p = c["walks"][0][1]
        where = ", ".join(x for x in (p["city"], p["county"], p["state"] or p["country"]) if x)
        dates = ", ".join(w[1]["date"] for w in c["walks"][:4]) + (" ..." if len(c["walks"]) > 4 else "")
        print(f"{len(c['walks']):>3}  {lat:.5f},{lon:.5f}  {where}")
        print(f"     https://www.google.com/maps/search/?api=1&query={lat:.5f},{lon:.5f}   ({dates})")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sync = sub.add_parser("sync", help="refresh stats and download missing GPS tracks")
    sync.add_argument("--limit", type=int, help="download at most N new tracks")
    sync.add_argument("--delay", type=float, default=2.0, help="seconds between downloads (default 2)")
    sync.add_argument("--retry-no-gps", action="store_true", help="re-check workouts previously found to have no GPS")
    sub.add_parser("stats", help="refresh the workout stats CSV only")
    process_cmd = sub.add_parser("process", help="rebuild tracks, clean stats CSV and KML from downloads")
    process_cmd.add_argument("--force", action="store_true", help="reprocess every track, even if up to date")
    sub.add_parser("places", help="look up park/city names for new walks and list walks without one")
    photos_cmd = sub.add_parser("photos", help="match your photos to walks and publish them as albums")
    photos_cmd.add_argument("folders", nargs="*", help="photo folders or files (default: PHOTOS_DIR in .env)")
    photos_cmd.add_argument("--sheets", action="store_true", help="also make contact sheets of photos whose content isn't checked yet")
    photos_cmd.add_argument("--review", action="store_true", help="also write data/photo_review.html, to approve or reject photos")
    token_cmd = sub.add_parser("token", help="test the login token and show or record when it expires")
    token_cmd.add_argument("--new", action="store_true", help="paste a renewed token and its expiry date into .env")
    token_cmd.add_argument("--expires", metavar="DATE", help="record the token's expiry date (YYYY-MM-DD)")
    args = parser.parse_args()

    if args.command == "token":
        token_command(new=args.new, expires=args.expires)
        return
    if args.command == "process":
        process(force=args.force)
        return
    if args.command == "places":
        print_unknown_places(process(fetch_places=True))
        return
    if args.command == "photos":
        load_env()
        folders = args.folders or [str(ROOT / f.strip()) for f in os.environ.get("PHOTOS_DIR", "").split(";") if f.strip()]
        if not folders:
            sys.exit("Say where your photos are: python gonewalking.py photos <folder>, or PHOTOS_DIR=<folder> in .env "
                     "(several folders separated by ;).")
        missing = [f for f in folders if not Path(f).exists()]
        if missing:
            sys.exit(f"Not found: {', '.join(missing)}")
        # Photos dropped in PHOTOS_DIR are only parked there: once published, they're cleared out.
        # Folders named on the command line are never touched.
        clear = None if args.folders else folders
        photos.update_photos(folders, TRACKS_DIR, DATA_DIR, SITE_DIR, PHOTO_OVERRIDES, PHOTO_CONTENT,
                             sheets=args.sheets, review=args.review, clear_from=clear)
        previews.update_previews(SITE_DIR, DATA_DIR)
        return

    load_env()
    session = make_session()
    TCX_DIR.mkdir(parents=True, exist_ok=True)

    try:
        workouts = refresh_stats(session)
        if args.command == "sync":
            manifest = load_manifest()
            if args.retry_no_gps:
                for entry in manifest["workouts"].values():
                    if entry.get("status") == "no_gps":
                        entry["status"] = "retry"
            download_tracks(session, workouts, manifest, args.limit, args.delay)
            process(fetch_places=True)
    except AuthError as exc:
        sys.exit(str(exc))
    print("Done.")


if __name__ == "__main__":
    main()
