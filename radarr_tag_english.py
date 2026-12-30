#!/usr/bin/env python3
"""Tag a lone untagged audio track as English, asking about each movie.

Reads radarr_no_english.log. Needs ffmpeg and scripts 1-3 plus
radarr_report_no_english.py in the same folder. Video and audio are copied,
never re-encoded. AVI can't store a language tag, so AVI files become MKV.

Usage:
    python3 radarr_tag_english.py --dry-run    # list candidates only
    python3 radarr_tag_english.py              # ask about each one
"""

import argparse
import logging
import os
import re
import shutil
import sys
import time
from pathlib import Path

from radarr_find_non_english import HERE, RadarrError
from radarr_replace_non_english import (
    Replacer, Skip, connect, copy_with_progress, get_movies_dir, gigabytes)
from radarr_report_no_english import LOG_FILE as REPORT_FILE
from radarr_strip_languages import (
    FORMATS, RADARR_ENGLISH, is_english, probe, run_ffmpeg, signature, tags)

LOG_FILE = HERE / "radarr_tag_english.log"
UNTAGGED = {"untagged", "und", "unk"}

log = logging.getLogger("replace")  # shared with the functions reused from script 2


def read_candidates(path):
    """Return (title, file path) for report entries with one untagged audio track."""
    found = []
    for block in path.read_text(encoding="utf-8").split("\n\n"):
        lines = block.strip("\n").split("\n")
        movie_path, audio, in_audio = None, [], False
        for line in lines:
            if line.startswith("  Path:    "):
                movie_path = Path(line[len("  Path:    "):])
            elif line.startswith("  Audio tracks:"):
                in_audio = True
            elif line.startswith("  Subtitle tracks:"):
                in_audio = False
            elif in_audio:
                match = re.match(r"\s+\d+\. (\S+) \(", line)
                if match:
                    audio.append(match.group(1).lower())
        if movie_path and len(audio) == 1 and audio[0] in UNTAGGED:
            found.append((lines[0], movie_path))
    return found


def write_tagged_copy(source, output, info):
    """Copy every stream into output with the audio tagged English, then verify."""
    keep = [s for s in info["streams"] if s.get("codec_type") != "data"]
    avi = source.suffix.lower() == ".avi"
    command = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y"]
    if avi:
        command += ["-fflags", "+genpts"]
    command += ["-i", str(source)]
    for stream in keep:
        command += ["-map", f"0:{stream['index']}"]
    command += ["-c", "copy", "-map_metadata", "0", "-map_chapters", "0",
                "-metadata:s:a:0", "language=eng"]
    if avi and any(s.get("codec_name") == "mpeg4" for s in keep):
        # Fixes the frame packing in old DivX/Xvid files; picture is unchanged.
        command += ["-bsf:v", "mpeg4_unpack_bframes"]
    final_suffix = ".mkv" if avi else source.suffix.lower()
    command += ["-strict", "-2", "-max_muxing_queue_size", "4096",
                "-progress", "pipe:1", "-nostats",
                "-f", FORMATS[final_suffix], str(output)]

    duration = float(info.get("format", {}).get("duration") or 0)
    run_ffmpeg(command, duration)
    result = probe(output)
    audio = [s for s in result["streams"] if s.get("codec_type") == "audio"]
    if signature(result["streams"]) != signature(keep):
        raise OSError("new file doesn't have the expected tracks; original kept")
    if len(audio) != 1 or not is_english(audio[0]):
        raise OSError("new file didn't keep the English tag; original kept")
    if abs(float(result.get("format", {}).get("duration") or 0) - duration) > 10:
        raise OSError("new file's length differs from the original; original kept")


def tag_file(source, target, info):
    temp = source.with_name(source.name + ".remux.tmp")
    try:
        write_tagged_copy(source, temp, info)
        original = source.stat()
        try:
            os.chmod(temp, original.st_mode & 0o7777)
            os.chown(temp, -1, original.st_gid)
            os.chown(temp, original.st_uid, -1)  # usually only works as root
        except OSError:
            pass
        os.replace(temp, target)
        if target != source:
            source.unlink()  # converted from AVI; the .backup still has it
    finally:
        if temp.exists():
            temp.unlink()


class Tagger:
    local_path = Replacer.local_path
    check_access = Replacer.check_access
    act = Replacer.act
    report_problem = Replacer.report_problem

    def __init__(self, radarr, movies_dir, dry_run):
        self.radarr = radarr
        self.movies_dir = movies_dir
        self.dry_run = dry_run
        self.counts = {"tagged": 0, "declined": 0, "skipped": 0, "errors": 0}
        self.by_path = {}  # local file path -> Radarr movie ID
        for movie in radarr.get("movie"):
            if movie.get("hasFile") and movie.get("movieFile"):
                try:
                    self.by_path[self.local_path(movie, movie["movieFile"])] = movie["id"]
                except (Skip, KeyError):
                    continue

    def process(self, title, source):
        """Handle one candidate. Returns False if the user chose to exit."""
        log.info("\n%s", title)
        if source not in self.by_path:
            raise Skip(f"Radarr has no file at {source}; run the report again")
        movie = self.radarr.get(f"movie/{self.by_path[source]}")
        movie_file = movie.get("movieFile")
        if not movie.get("hasFile") or not movie_file:
            raise Skip("Radarr no longer has a file for this movie")
        if source.suffix.lower() not in FORMATS:
            raise Skip(f"unsupported container: {source.name}")
        size = self.check_access(source, movie_file.get("size"))

        info = probe(source)
        audio = [s for s in info["streams"] if s.get("codec_type") == "audio"]
        language = tags(audio[0]).get("language", "untagged").lower() if len(audio) == 1 else ""
        if language not in UNTAGGED:
            raise Skip("the file no longer has a single untagged audio track")

        convert = source.suffix.lower() == ".avi"
        target = source.with_suffix(".mkv") if convert else source
        if convert and target.exists():
            raise Skip(f"{target.name} already exists")
        backup = source.with_name(source.name + ".backup")
        if backup.exists() and backup.stat().st_size != size:
            raise Skip(f"{backup.name} exists but is a different file")
        needed = size if backup.exists() else size * 2
        if shutil.disk_usage(source.parent).free < needed:
            raise Skip(f"not enough free space (need {gigabytes(needed)})")

        original = (movie.get("originalLanguage") or {}).get("name", "Unknown")
        log.info("  File: %s", source)
        log.info("  Original language: %s", original)
        if convert:
            log.info("  NOTE: AVI can't store the tag; this will become %s", target.name)
        if self.dry_run:
            log.info("  WOULD ask to tag the audio as English")
            return True

        while True:
            answer = input("  Tag the audio as English? [yes/no/exit]: ").strip().lower()
            if answer in ("y", "yes", "n", "no", "e", "exit"):
                break
        if answer in ("e", "exit"):
            log.info("  Exit chosen")
            return False
        if answer in ("n", "no"):
            self.counts["declined"] += 1
            log.info("  Left unchanged")
            return True

        if not backup.exists():
            self.act(f"back up to {backup.name}",
                     lambda: copy_with_progress(source, backup))
        self.act("write the file with the audio tagged English",
                 lambda: tag_file(source, target, info))
        self.counts["tagged"] += 1
        try:
            self.update_radarr(movie, movie_file, target if convert else None)
        except RadarrError as e:
            self.report_problem(e)
            log.error("  The file WAS changed. Refresh it in Radarr and check its "
                      "language, quality and monitoring.")
        return True

    def update_radarr(self, movie, old_file, new_path):
        def refresh():
            self.radarr.send("POST", "command",
                             {"name": "RefreshMovie", "movieIds": [movie["id"]]})

        def set_details(file_id, **extra):
            self.radarr.send("PUT", "moviefile/editor", {
                "movieFileIds": [file_id], "languages": [RADARR_ENGLISH], **extra})

        if not new_path:  # same file name: Radarr keeps the same file record
            self.act("set the language to English in Radarr",
                     lambda: set_details(old_file["id"]))
            self.act("refresh the movie in Radarr", refresh)
            return

        # New file name: Radarr has to rescan and import it as a new record.
        self.act("refresh the movie in Radarr and wait for the new file", refresh)
        for _ in range(100):
            current = self.radarr.get(f"movie/{movie['id']}")
            new_file = current.get("movieFile") or {}
            if new_file.get("path", "").replace("\\", "/").endswith("/" + new_path.name):
                break
            time.sleep(3)
        else:
            raise RadarrError(f"Radarr hasn't picked up {new_path.name} after 5 minutes")

        extra = {"quality": old_file["quality"]} if old_file.get("quality") else {}
        self.act("set the language to English and restore the quality in Radarr",
                 lambda: set_details(new_file["id"], **extra))
        if movie.get("monitored") and not current.get("monitored"):
            self.act("turn monitoring back on",
                     lambda: self.radarr.send(
                         "PUT", "movie/editor",
                         {"movieIds": [movie["id"]], "monitored": True}))


def run(args):
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            raise OSError(f"{tool} is not installed. Run: sudo apt install ffmpeg")
    if not REPORT_FILE.exists():
        raise OSError(f"{REPORT_FILE.name} not found. Run radarr_report_no_english.py first.")
    candidates = read_candidates(REPORT_FILE)
    movies_dir = get_movies_dir()
    radarr = connect()
    log.info("\n=== Tag untagged audio%s ===", " (DRY RUN)" if args.dry_run else "")
    log.info("%d movie(s) with a single untagged audio track", len(candidates))
    if not candidates:
        return

    tagger = Tagger(radarr, movies_dir, args.dry_run)
    for title, source in candidates:
        try:
            if not tagger.process(title, source):
                break
        except (Skip, RadarrError, OSError, ValueError, KeyError) as e:
            tagger.report_problem(e)

    log.info("\n--- %s ---", "Dry run: nothing was changed" if args.dry_run else "Summary")
    for name, count in tagger.counts.items():
        log.info("%s: %d", name, count)
    log.info("Log saved to %s", LOG_FILE)


def main():
    parser = argparse.ArgumentParser(description="Tag untagged audio as English.")
    parser.add_argument("--dry-run", action="store_true",
                        help="list candidates without asking or changing anything")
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
    except (RadarrError, OSError, ValueError, KeyError) as e:
        log.error("Error: %s", e)
        sys.exit(1)
    except (KeyboardInterrupt, EOFError):
        log.error("\nInterrupted. Check the log to see what had already been done.")
        sys.exit(130)


if __name__ == "__main__":
    main()
