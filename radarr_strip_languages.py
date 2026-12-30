#!/usr/bin/env python3
"""Script 3: remove non-English audio and subtitle tracks without re-encoding.

Needs ffmpeg, plus the other two scripts and their files in the same folder.

Usage:
    python3 radarr_strip_languages.py --dry-run    # check and preview only
    python3 radarr_strip_languages.py --limit 1    # change one movie
    python3 radarr_strip_languages.py              # multi-language, non-English films
    python3 radarr_strip_languages.py --all        # every "Available" film on the list
    python3 radarr_strip_languages.py --library --drop-commentary
                             # every movie file in Radarr; also remove commentary
"""

import argparse
import configparser
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from radarr_find_non_english import DEFAULT_OUTPUT, HERE, RadarrError
from radarr_replace_non_english import (
    Replacer, Skip, connect, copy_with_progress, get_movies_dir, gigabytes,
    read_report)

LOG_FILE = HERE / "radarr_strip_languages.log"
ENGLISH = {"eng", "en", "english"}
RADARR_ENGLISH = {"id": 1, "name": "English"}
FORMATS = {".mkv": "matroska", ".mp4": "mp4", ".m4v": "mp4", ".mov": "mov",
           ".avi": "avi", ".webm": "webm", ".ts": "mpegts", ".wmv": "asf"}

log = logging.getLogger("replace")  # shared with the functions reused from script 2


# --- Reading tracks ----------------------------------------------------------

def probe(path):
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json",
         str(path)], capture_output=True, text=True, errors="replace")
    if result.returncode != 0:
        raise Skip(f"ffprobe couldn't read the file: {result.stderr.strip()[:300]}")
    return json.loads(result.stdout)


def tags(stream):
    return {k.lower(): v for k, v in stream.get("tags", {}).items()}


def is_english(stream):
    language = tags(stream).get("language", "").lower()
    return language.replace("_", "-").split("-")[0] in ENGLISH


class NothingToDo(Skip):
    """The file already has only the tracks we want."""


def is_commentary(stream):
    names = f"{tags(stream).get('title', '')} {tags(stream).get('handler_name', '')}"
    return bool(stream.get("disposition", {}).get("comment")
                or "commentary" in names.lower())


def is_extra(stream):
    """Commentary and audio-description tracks aren't a substitute for dialogue."""
    disposition = stream.get("disposition", {})
    title = tags(stream).get("title", "").lower()
    return (is_commentary(stream) or bool(disposition.get("visual_impaired"))
            or "descri" in title)


def describe(stream):
    title = tags(stream).get("title")
    text = (f"{stream.get('codec_type')} {tags(stream).get('language') or 'untagged'} "
            f"({stream.get('codec_name', 'unknown')})")
    return f'{text} "{title}"' if title else text


def track_list(streams):
    found = [describe(s) for s in streams if s.get("codec_type") in ("audio", "subtitle")]
    return "; ".join(found) or "none"


def choose_tracks(streams, drop_commentary=False):
    """Return (tracks to keep, tracks to remove), or raise Skip."""
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    english = [s for s in audio if is_english(s)]
    if not english:
        raise Skip(f"no English audio track. Tracks: {track_list(streams)}")
    if all(is_extra(s) for s in english):
        raise Skip("the only English audio is commentary or description. "
                   f"Tracks: {track_list(streams)}")
    remove = [s for s in streams
              if s.get("codec_type") in ("audio", "subtitle")
              and (not is_english(s) or (drop_commentary and is_commentary(s)))]
    if not remove:
        raise NothingToDo(f"nothing to remove. Tracks: {track_list(streams)}")
    # Data streams (e.g. MP4 chapter text) are left out; chapters are copied separately.
    keep = [s for s in streams if s not in remove and s.get("codec_type") != "data"]
    return keep, remove


# --- Remuxing ----------------------------------------------------------------

def signature(streams):
    """What must be identical before and after the remux."""
    return sorted(
        (s["codec_type"], s.get("codec_name", "")) for s in streams
        if s.get("codec_type") in ("video", "audio", "subtitle")
        and not s.get("disposition", {}).get("attached_pic"))


def build_command(source, target, keep):
    command = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y"]
    if source.suffix.lower() == ".avi":
        command += ["-fflags", "+genpts"]
    command += ["-i", str(source)]
    for stream in keep:
        command += ["-map", f"0:{stream['index']}"]
    command += ["-c", "copy", "-map_metadata", "0", "-map_chapters", "0"]

    # If the default audio track was removed, make the main English one default.
    audio = [s for s in keep if s.get("codec_type") == "audio"]
    main = [s for s in audio if not is_extra(s)]
    if not any(s.get("disposition", {}).get("default") for s in main):
        for number, stream in enumerate(audio):
            if stream is main[0]:
                command += [f"-disposition:a:{number}", "default"]
            elif stream.get("disposition", {}).get("default"):
                command += [f"-disposition:a:{number}", "0"]

    return command + ["-strict", "-2", "-max_muxing_queue_size", "4096",
                      "-progress", "pipe:1", "-nostats",
                      "-f", FORMATS[source.suffix.lower()], str(target)]


def run_ffmpeg(command, duration):
    show = sys.stdout.isatty() and duration > 0
    with tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=errors, text=True)
        try:
            for line in process.stdout:
                key, _, value = line.strip().partition("=")
                if show and key == "out_time_us" and value.isdigit():
                    percent = min(100, int(int(value) / 10_000 / duration))
                    print(f"\r     remuxed {percent}%", end="", flush=True)
            process.wait()
        finally:
            if process.poll() is None:
                process.kill()
            process.stdout.close()
            if show:
                print()
        errors.seek(0)
        message = errors.read().decode(errors="replace").strip()
    if process.returncode != 0:
        raise OSError(f"ffmpeg failed: {message[-500:]}")
    if message:
        log.warning("     ffmpeg warnings: %s", message[-500:])


def remux(source, keep, info):
    """Write a new file, verify it, and only then replace the original."""
    target = source.with_name(source.name + ".remux.tmp")
    duration = float(info.get("format", {}).get("duration") or 0)
    try:
        run_ffmpeg(build_command(source, target, keep), duration)
        result = probe(target)
        new_duration = float(result.get("format", {}).get("duration") or 0)
        if signature(result["streams"]) != signature(keep):
            raise OSError("new file doesn't have the expected tracks; original kept")
        if abs(new_duration - duration) > 10:
            raise OSError("new file's length differs from the original; original kept")

        original = source.stat()
        try:
            os.chmod(target, original.st_mode & 0o7777)
            os.chown(target, -1, original.st_gid)
            os.chown(target, original.st_uid, -1)  # usually only works as root
        except OSError:
            pass
        os.replace(target, source)
    finally:
        if target.exists():
            target.unlink()


# --- Per-movie processing ----------------------------------------------------

class Stripper:
    # Reuse script 2's path mapping, access checks and reporting.
    local_path = Replacer.local_path
    check_access = Replacer.check_access
    act = Replacer.act
    report_problem = Replacer.report_problem

    def __init__(self, radarr, movies_dir, dry_run, drop_commentary):
        self.drop_commentary = drop_commentary
        self.announced = False
        self.radarr = radarr
        self.movies_dir = movies_dir
        self.dry_run = dry_run
        self.counts = {"files remuxed": 0, "skipped": 0, "errors": 0}
        self.backup_space = {}  # filesystem id -> [backup bytes, largest file, folder]

    def announce(self, entry):
        if not self.announced:
            log.info("\n%s (%s)", entry.get("title"), entry.get("year"))
            self.announced = True

    def process(self, entry):
        self.announced = False
        movie = self.radarr.get(f"movie/{int(entry['movie_id'])}")
        if str(movie.get("tmdbId")) != entry.get("tmdb_id"):
            raise Skip("movie ID no longer matches the report; run script 1 again")
        movie_file = movie.get("movieFile")
        if not movie.get("hasFile") or not movie_file:
            raise Skip("Radarr no longer has a file for this movie")

        source = self.local_path(movie, movie_file)
        if source.suffix.lower() not in FORMATS:
            raise Skip(f"unsupported container: {source.name}")
        size = self.check_access(source, movie_file.get("size"))

        # Inspect first (read-only), so skipped movies don't get needless backups.
        info = probe(source)
        keep, remove = choose_tracks(info["streams"], self.drop_commentary)
        self.announce(entry)
        log.info("  File: %s", source)

        backup = source.with_name(source.name + ".backup")
        if backup.exists() and backup.stat().st_size != size:
            raise Skip(f"{backup.name} exists but is a different file; move or "
                       "delete it first")
        backup_needed = 0 if backup.exists() else size
        if shutil.disk_usage(source.parent).free < backup_needed + size:
            raise Skip(f"not enough free space (need {gigabytes(backup_needed + size)})")
        totals = self.backup_space.setdefault(
            source.parent.stat().st_dev, [0, 0, source.parent])
        totals[0] += backup_needed
        totals[1] = max(totals[1], size)

        log.info("  Keep:   %s", track_list(keep))
        log.info("  Remove: %s", track_list(remove))
        if backup_needed:
            self.act(f"back up {gigabytes(size)} to {backup.name}",
                     lambda: copy_with_progress(source, backup))
        else:
            log.info("  Backup already exists: %s", backup.name)
        self.act("remux without the removed tracks", lambda: remux(source, keep, info))
        self.counts["files remuxed"] += 1

        # A Radarr failure here doesn't undo the remux, so report it and carry on.
        try:
            self.act("set the file's language to English in Radarr",
                     lambda: self.radarr.send(
                         "PUT", "moviefile/editor",
                         {"movieFileIds": [movie_file["id"]],
                          "languages": [RADARR_ENGLISH]}))
            self.act("refresh the movie in Radarr",
                     lambda: self.radarr.send(
                         "POST", "command",
                         {"name": "RefreshMovie", "movieIds": [movie["id"]]}))
        except RadarrError as e:
            self.report_problem(e)
            log.error("  The file WAS remuxed. Refresh this movie in Radarr by hand.")

    def summarize(self):
        log.info("\n--- %s ---", "Dry run: nothing was changed" if self.dry_run else "Summary")
        for name, count in self.counts.items():
            log.info("%s: %d", name, count)
        if self.dry_run:
            for backups, largest, folder in self.backup_space.values():
                needed = backups + largest
                free = shutil.disk_usage(folder).free
                log.info("Space needed: about %s; %s free%s", gigabytes(needed),
                         gigabytes(free), "  <-- NOT ENOUGH" if needed > free else "")


def select(entries, everything):
    available = [e for e in entries if e.get("status") == "Available"]
    if everything:
        return available
    return [e for e in available
            if e.get("language", "").startswith("Multi-Language")
            and e.get("original_language") != "English"]


def run(args):
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            raise OSError(f"{tool} is not installed. Run: sudo apt install ffmpeg")
    movies_dir = get_movies_dir()
    radarr = connect()
    if args.library:
        entries = selected = [
            {"title": m.get("title"), "year": m.get("year"), "movie_id": m["id"],
             "tmdb_id": str(m.get("tmdbId"))}
            for m in radarr.get("movie") if m.get("hasFile")]
        scope = "whole library"
    else:
        entries = read_report(args.input)
        selected = select(entries, args.all)
        scope = "all Available" if args.all else "multi-language, non-English original"
    log.info("\n=== %s started (%s). Movies folder: %s ===",
             "DRY RUN" if args.dry_run else "LIVE RUN",
             scope,
             movies_dir)
    log.info("%d entries; %d selected", len(entries), len(selected))

    if not args.dry_run and not args.yes and selected:
        limit = f"up to {args.limit}" if args.limit else "all"
        answer = input(f"This rewrites {limit} of these movie files. Type yes to continue: ")
        if answer.strip().lower() != "yes":
            log.info("Cancelled; nothing was changed.")
            return

    stripper = Stripper(radarr, movies_dir, args.dry_run, args.drop_commentary)
    for entry in selected:
        if args.limit and stripper.counts["files remuxed"] >= args.limit:
            break
        try:
            stripper.process(entry)
        except (Skip, RadarrError, OSError, ValueError, KeyError) as e:
            # A library scan stays quiet about the many files needing no change.
            if args.library and isinstance(e, NothingToDo):
                stripper.counts["skipped"] += 1
                continue
            stripper.announce(entry)
            stripper.report_problem(e)
    stripper.summarize()
    log.info("Log saved to %s", LOG_FILE)


def main():
    parser = argparse.ArgumentParser(
        description="Strip non-English tracks from movies listed by script 1.")
    parser.add_argument("--dry-run", action="store_true",
                        help="check access and show changes without making them")
    parser.add_argument("--limit", type=int, default=0,
                        help="stop after remuxing this many movies")
    parser.add_argument("--all", action="store_true",
                        help="check every Available movie on the list")
    parser.add_argument("--library", action="store_true",
                        help="check every movie file in Radarr, not just the list")
    parser.add_argument("--drop-commentary", action="store_true",
                        help="also remove English commentary tracks")
    parser.add_argument("--yes", action="store_true", help="don't ask for confirmation")
    parser.add_argument("--input", type=Path, default=DEFAULT_OUTPUT,
                        help=f"report file (default: {DEFAULT_OUTPUT.name} beside this script)")
    args = parser.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    log.setLevel(logging.INFO)
    try:
        console = logging.StreamHandler(sys.stdout)
        console.setFormatter(logging.Formatter("%(message)s"))
        logfile = logging.FileHandler(LOG_FILE, encoding="utf-8")
        logfile.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        log.addHandler(console)
        log.addHandler(logfile)
        run(args)
    except (RadarrError, OSError, ValueError, KeyError, configparser.Error) as e:
        log.error("Error: %s", e)
        sys.exit(1)
    except (KeyboardInterrupt, EOFError):
        log.error("\nInterrupted. Check the log to see what had already been done.")
        sys.exit(130)


if __name__ == "__main__":
    main()
