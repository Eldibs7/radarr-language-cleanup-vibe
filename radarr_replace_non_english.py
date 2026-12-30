#!/usr/bin/env python3
"""Script 2 of 2: replace non-English releases of English-language movies.

Reads radarr_non_english.txt (written by radarr_find_non_english.py, which
must be in the same folder as this script).

Usage:
    python3 radarr_replace_non_english.py --dry-run    # check and preview only
    python3 radarr_replace_non_english.py --limit 1    # do one movie
    python3 radarr_replace_non_english.py              # do everything
"""

import argparse
import configparser
import getpass
import json
import logging
import os
import shutil
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path, PurePosixPath

from radarr_find_non_english import (
    DEFAULT_OUTPUT, DEFAULT_URL, HERE, Radarr, RadarrError, find_grab,
    is_english_only, language_label, language_names, load_config, save_config)

MOVIES_CONFIG = HERE / "radarr_movies_folder.json"
LOG_FILE = HERE / "radarr_replace_non_english.log"
PROFILE_1080_OR_LOWER = "Any Non-Cam"
PROFILE_2160 = "Ultra-HD"

log = logging.getLogger("replace")


class Skip(Exception):
    """This item can't or shouldn't be processed; the message says why."""


class RadarrRW(Radarr):
    def send(self, method, endpoint, body=None, **params):
        url = f"{self.base}/api/v3/{endpoint}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {"X-Api-Key": self.api_key}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                response.read()
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:300]
            raise RadarrError(f"{method} {endpoint} failed: HTTP {e.code} {detail}")
        except OSError as e:
            raise RadarrError(f"{method} {endpoint} failed: {e}")


def copy_with_progress(source, backup):
    """Copy to a temporary name first, so a .backup file is always complete."""
    partial = backup.with_name(backup.name + ".partial")
    total = source.stat().st_size
    show = sys.stdout.isatty()
    try:
        with open(source, "rb") as src, open(partial, "wb") as dst:
            done, last = 0, -1
            while True:
                chunk = src.read(8 * 1024 * 1024)
                if not chunk:
                    break
                dst.write(chunk)
                done += len(chunk)
                percent = done * 100 // max(total, 1)
                if show and percent != last:
                    print(f"\r     copied {percent}%", end="", flush=True)
                    last = percent
            dst.flush()
            os.fsync(dst.fileno())
        if partial.stat().st_size != total:
            raise OSError("backup size does not match the original")
        os.replace(partial, backup)
    finally:
        if show:
            print()
        if partial.exists():
            partial.unlink()


def gigabytes(size):
    return f"{size / 1024**3:.1f} GB"


class Replacer:
    def __init__(self, radarr, movies_dir, dry_run):
        self.radarr = radarr
        self.movies_dir = movies_dir
        self.dry_run = dry_run
        self.counts = {"files replaced": 0, "downloads blocked": 0,
                       "searches": 0, "skipped": 0, "errors": 0}
        self.space_needed = {}  # filesystem id -> [bytes, folder]

        profiles = {p["name"].casefold(): p for p in radarr.get("qualityprofile")}
        missing = [n for n in (PROFILE_1080_OR_LOWER, PROFILE_2160)
                   if n.casefold() not in profiles]
        if missing:
            names = ", ".join(p["name"] for p in profiles.values())
            raise RadarrError(f"Quality profile(s) not found: {', '.join(missing)}. "
                              f"Radarr has: {names}")
        self.profiles = profiles
        self.profiles_by_id = {p["id"]: p for p in profiles.values()}
        for name in (PROFILE_1080_OR_LOWER, PROFILE_2160):
            self.check_profile_language(profiles[name.casefold()])
        self.download_config = radarr.get("config/downloadclient")
        self.queue = radarr.queue()

    def check_profile_language(self, profile):
        language = (profile.get("language") or {}).get("name")
        if language not in (None, "English", "Original"):
            log.warning("WARNING: profile '%s' has language '%s', so a search could "
                        "grab a non-English release again. Set it to Original or "
                        "English in Radarr first.", profile["name"], language)

    def act(self, description, function):
        """Show one change, and make it unless this is a dry run."""
        if self.dry_run:
            log.info("  WOULD %s", description)
            return
        log.info("  -> %s", description)
        function()
        log.info("     done")

    # --- Checks (read-only apart from a temporary write test) ----------------

    def local_path(self, movie, movie_file):
        full = PurePosixPath(movie_file["path"].replace("\\", "/"))
        root = (movie.get("rootFolderPath") or "").replace("\\", "/")
        try:
            if not root:
                raise ValueError
            relative = full.relative_to(PurePosixPath(root))
        except ValueError:
            folder = PurePosixPath(movie["path"].replace("\\", "/")).name
            relative = PurePosixPath(folder, movie_file["relativePath"].replace("\\", "/"))
        if relative.is_absolute() or ".." in relative.parts:
            raise Skip(f"unsafe file path from Radarr: {full}")
        return self.movies_dir.joinpath(*relative.parts)

    def check_access(self, source, expected_size):
        if not source.is_file():
            raise Skip(f"file not found: {source}")
        size = source.stat().st_size
        if expected_size and size != expected_size:
            raise Skip(f"size differs from Radarr's record, may be the wrong file: {source}")
        try:
            with open(source, "rb") as f:
                f.read(1)
            with tempfile.NamedTemporaryFile(dir=source.parent, prefix=".rw-test-") as f:
                f.write(b"test")
                f.flush()
        except OSError as e:
            raise Skip(f"no read/write access: {e}")
        return size

    def find_release(self, movie_id, movie_file):
        """Find the grab that produced the current file, so it can be blocklisted."""
        history = self.radarr.get("history/movie", movieId=movie_id)
        for record in sorted(history, key=lambda h: h.get("date", ""), reverse=True):
            if record.get("eventType") != "downloadFolderImported":
                continue
            data = {k.lower(): v for k, v in (record.get("data") or {}).items()}
            if (str(data.get("fileid")) == str(movie_file["id"])
                    or data.get("importedpath") == movie_file.get("path")):
                grabs = [h for h in history if h.get("eventType") == "grabbed"]
                return find_grab(grabs, record.get("downloadId"))
        return None

    def radarr_will_search(self, grab):
        """True if marking this grab as failed makes Radarr search on its own."""
        if not self.download_config.get("autoRedownloadFailed"):
            return False
        data = {k.lower(): v for k, v in (grab.get("data") or {}).items()}
        if data.get("releasesource") == "InteractiveSearch":
            return bool(self.download_config.get("autoRedownloadFailedFromInteractiveSearch"))
        return True

    def plan_replacement(self, movie, entry):
        movie_file = movie.get("movieFile")
        if not movie.get("hasFile") or not movie_file:
            raise Skip("Radarr no longer has a file for this movie")
        if str(movie_file["id"]) != entry.get("movie_file_id"):
            raise Skip("the file has changed since the report; run script 1 again")
        names = language_names(movie_file.get("languages"))
        if is_english_only(names):
            raise Skip("the file is now marked English")

        quality = (movie_file.get("quality") or {}).get("quality") or {}
        resolution = quality.get("resolution", 0)
        wanted = PROFILE_2160 if resolution >= 2160 else PROFILE_1080_OR_LOWER

        source = self.local_path(movie, movie_file)
        size = self.check_access(source, movie_file.get("size"))
        backup = source.with_name(source.name + ".backup")
        if backup.exists():
            if backup.stat().st_size != size:
                raise Skip(f"a different backup already exists, not overwriting: {backup}")
            needed = 0
        else:
            needed = size
            if shutil.disk_usage(source.parent).free < needed:
                raise Skip(f"not enough free space for a {gigabytes(needed)} backup")

        log.info("  Current file: %s, %s, %s", quality.get("name", "Unknown"),
                 language_label(names), source)
        return {"file": movie_file, "source": source, "backup": backup,
                "needed": needed, "profile": self.profiles[wanted.casefold()],
                "grab": self.find_release(movie["id"], movie_file)}

    # --- Changes -------------------------------------------------------------

    def make_backup(self, plan):
        source, backup, needed = plan["source"], plan["backup"], plan["needed"]
        if not needed:
            log.info("  Backup already exists: %s", backup)
            return
        device = source.parent.stat().st_dev
        self.space_needed.setdefault(device, [0, source.parent])[0] += needed
        self.act(f"back up {gigabytes(needed)} to {backup.name}",
                 lambda: copy_with_progress(source, backup))

    def block_download(self, movie, entry):
        wanted = entry.get("download_id", "").lower()
        items = [q for q in self.queue if q.get("movieId") == movie["id"] and (
            (q.get("downloadId") or "").lower() == wanted if wanted
            else str(q["id"]) == entry.get("queue_id"))]
        if not items:
            raise Skip("that download is no longer in the queue (if it has been "
                       "imported, run script 1 again)")
        item = items[0]
        self.act(f"blocklist and remove from queue and download client: "
                 f"{item.get('title', entry.get('release_name', ''))}",
                 lambda: self.radarr.send(
                     "DELETE", f"queue/{item['id']}", removeFromClient="true",
                     blocklist="true", skipRedownload="true"))
        self.counts["downloads blocked"] += 1

    def process(self, movie_id, entries):
        """Handle every report entry for one movie. Returns True if it acted."""
        first = entries[0]
        log.info("\n%s (%s)", first.get("title"), first.get("year"))
        movie = self.radarr.get(f"movie/{movie_id}")
        if str(movie.get("tmdbId")) != first.get("tmdb_id"):
            raise Skip("movie ID no longer matches the report; run script 1 again")

        acted = need_search = False
        plan = None

        # The backup comes before any change to an Available movie.
        for entry in entries:
            if entry["status"] != "Available":
                continue
            try:
                plan = self.plan_replacement(movie, entry)
                self.make_backup(plan)
            except (Skip, RadarrError, OSError) as e:
                self.report_problem(e)
                plan = None

        for entry in entries:
            if entry["status"] != "Downloading":
                continue
            try:
                self.block_download(movie, entry)
                acted = need_search = True
            except (Skip, RadarrError) as e:
                self.report_problem(e)

        if plan:
            try:
                profile, grab = plan["profile"], plan["grab"]
                self.act(f"set quality profile to '{profile['name']}'",
                         lambda: self.radarr.send(
                             "PUT", "movie/editor",
                             {"movieIds": [movie_id], "qualityProfileId": profile["id"]}))
                acted = True
                self.act("delete the movie file through Radarr",
                         lambda: self.radarr.send(
                             "DELETE", f"moviefile/{plan['file']['id']}"))
                need_search = True
                self.counts["files replaced"] += 1
                self.restore_monitoring(movie)
                if grab:
                    self.act(f"blocklist the old release: {grab.get('sourceTitle')}",
                             lambda: self.radarr.send("POST", f"history/failed/{grab['id']}"))
                    if self.radarr_will_search(grab):
                        log.info("  Radarr's 'Redownload Failed' setting starts the search")
                        need_search = False
                        self.counts["searches"] += 1
                else:
                    log.warning("  No download history for this file, so it can't be "
                                "blocklisted")
            except (RadarrError, OSError) as e:
                self.report_problem(e)
        elif need_search:
            current = self.profiles_by_id.get(movie.get("qualityProfileId"))
            if current:
                self.check_profile_language(current)

        if need_search:
            try:
                self.act("search for a different release",
                         lambda: self.radarr.send(
                             "POST", "command",
                             {"name": "MoviesSearch", "movieIds": [movie_id]}))
                self.counts["searches"] += 1
            except RadarrError as e:
                self.report_problem(e)
        return acted

    def restore_monitoring(self, movie):
        """Radarr can unmonitor a movie when its file is deleted; undo that."""
        if self.dry_run or not movie.get("monitored"):
            return
        if not self.radarr.get(f"movie/{movie['id']}").get("monitored"):
            self.act("turn monitoring back on",
                     lambda: self.radarr.send(
                         "PUT", "movie/editor",
                         {"movieIds": [movie["id"]], "monitored": True}))

    def report_problem(self, error):
        if isinstance(error, Skip):
            self.counts["skipped"] += 1
            log.warning("  SKIPPED: %s", error)
        else:
            self.counts["errors"] += 1
            log.error("  ERROR: %s", error)

    def summarize(self):
        log.info("\n--- %s ---", "Dry run: nothing was changed" if self.dry_run else "Summary")
        for name, count in self.counts.items():
            log.info("%s: %d", name, count)
        for needed, folder in self.space_needed.values():
            if self.dry_run:
                free = shutil.disk_usage(folder).free
                log.info("Backups need %s; %s free on that drive%s", gigabytes(needed),
                         gigabytes(free), "  <-- NOT ENOUGH" if needed > free else "")


# --- Setup -------------------------------------------------------------------

def read_report(path):
    parser = configparser.ConfigParser(interpolation=None)
    with open(path, encoding="utf-8") as f:
        parser.read_file(f)
    return [dict(parser[section]) for section in parser.sections()]


def get_movies_dir():
    if MOVIES_CONFIG.exists():
        folder = Path(json.loads(MOVIES_CONFIG.read_text(encoding="utf-8"))["movies_dir"])
        if not folder.is_dir():
            raise OSError(f"Saved Movies folder {folder} doesn't exist. "
                          f"Delete {MOVIES_CONFIG.name} to be asked again.")
        return folder
    while True:
        answer = input("Folder your Movies are stored in (as seen on this machine): ").strip()
        folder = Path(answer).expanduser()
        if answer and folder.is_dir():
            folder = folder.resolve()
            MOVIES_CONFIG.write_text(json.dumps({"movies_dir": str(folder)}, indent=2),
                                     encoding="utf-8")
            return folder
        print("That folder doesn't exist. Try again, or press Ctrl+C to quit.")


def connect():
    config = load_config()
    url = os.environ.get("RADARR_URL") or config.get("url")
    api_key = os.environ.get("RADARR_API_KEY") or config.get("api_key")
    if not url or not api_key:
        url = input(f"Radarr URL [{DEFAULT_URL}]: ").strip() or DEFAULT_URL
        api_key = getpass.getpass("Radarr API key (input hidden): ").strip()
        radarr = RadarrRW(url, api_key)
        radarr.get("system/status")
        save_config(radarr.base, api_key)
        return radarr
    return RadarrRW(url, api_key)


def setup_logging():
    log.setLevel(logging.INFO)
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(logging.Formatter("%(message)s"))
    logfile = logging.FileHandler(LOG_FILE, encoding="utf-8")
    logfile.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    log.addHandler(console)
    log.addHandler(logfile)


def run(args):
    entries = read_report(args.input)
    movies = {}
    for entry in entries:
        if entry.get("original_language") == "English":
            movies.setdefault(int(entry["movie_id"]), []).append(entry)

    movies_dir = get_movies_dir()
    radarr = connect()
    log.info("\n=== %s started. Radarr: %s  Movies folder: %s ===",
             "DRY RUN" if args.dry_run else "LIVE RUN", radarr.base, movies_dir)
    log.info("%d report entries; %d English-language movies to check",
             len(entries), len(movies))
    replacer = Replacer(radarr, movies_dir, args.dry_run)

    if not args.dry_run and not args.yes and movies:
        limit = f"up to {args.limit}" if args.limit else "all"
        answer = input(f"This deletes files and downloads for {limit} of these movies. "
                       "Type yes to continue: ")
        if answer.strip().lower() != "yes":
            log.info("Cancelled; nothing was changed.")
            return

    done = 0
    for movie_id, movie_entries in movies.items():
        if args.limit and done >= args.limit:
            break
        try:
            acted = replacer.process(movie_id, movie_entries)
            # Skipped movies don't count toward --limit.
            done += bool(acted)
        except (Skip, RadarrError, OSError) as e:
            replacer.report_problem(e)
    replacer.summarize()
    log.info("Log saved to %s", LOG_FILE)


def main():
    parser = argparse.ArgumentParser(
        description="Replace non-English releases listed by script 1.")
    parser.add_argument("--dry-run", action="store_true",
                        help="check access and show changes without making them")
    parser.add_argument("--limit", type=int, default=0,
                        help="stop after this many movies have been acted on")
    parser.add_argument("--yes", action="store_true", help="don't ask for confirmation")
    parser.add_argument("--input", type=Path, default=DEFAULT_OUTPUT,
                        help=f"report file (default: {DEFAULT_OUTPUT.name} beside this script)")
    args = parser.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    try:
        setup_logging()
        run(args)
    except (RadarrError, OSError, ValueError, KeyError, configparser.Error) as e:
        log.error("Error: %s", e)
        sys.exit(1)
    except (KeyboardInterrupt, EOFError):
        log.error("\nInterrupted. Check the log to see what had already been done.")
        sys.exit(130)


if __name__ == "__main__":
    main()
