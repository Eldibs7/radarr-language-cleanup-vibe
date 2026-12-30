#!/usr/bin/env python3
"""Log the listed movies that have no usable English audio track.

Read-only: the only thing it writes is radarr_no_english.log, which is replaced
on every run. Needs ffmpeg and the first three scripts in the same folder.

Usage:
    python3 radarr_report_no_english.py
"""

import configparser
import sys
from datetime import datetime

from radarr_find_non_english import DEFAULT_OUTPUT, HERE, RadarrError
from radarr_replace_non_english import (
    Replacer, Skip, connect, get_movies_dir, read_report)
from radarr_strip_languages import is_english, is_extra, probe, tags

LOG_FILE = HERE / "radarr_no_english.log"


class Finder:
    local_path = Replacer.local_path  # same path mapping as the other scripts

    def __init__(self, radarr, movies_dir):
        self.radarr = radarr
        self.movies_dir = movies_dir

    def check(self, entry):
        """Return log lines for a movie lacking English audio, otherwise None."""
        movie = self.radarr.get(f"movie/{int(entry['movie_id'])}")
        if str(movie.get("tmdbId")) != entry.get("tmdb_id"):
            raise Skip("movie ID no longer matches the list; run script 1 again")
        movie_file = movie.get("movieFile")
        if not movie.get("hasFile") or not movie_file:
            raise Skip("Radarr no longer has a file for this movie")
        path = self.local_path(movie, movie_file)
        if not path.is_file():
            raise Skip(f"file not found: {path}")

        streams = probe(path)["streams"]
        audio = [s for s in streams if s.get("codec_type") == "audio"]
        english = [s for s in audio if is_english(s)]
        if any(not is_extra(s) for s in english):
            return None
        reason = ("English audio is commentary/description only" if english
                  else "No audio track tagged English")

        quality = (movie_file.get("quality") or {}).get("quality") or {}
        subtitles = [s for s in streams if s.get("codec_type") == "subtitle"]
        lines = [
            f"{movie.get('title')} ({movie.get('year')})",
            f"  Reason:  {reason}",
            f"  Quality: {quality.get('name', 'Unknown')}",
            f"  Path:    {path}",
        ]
        for heading, found in (("Audio tracks", audio), ("Subtitle tracks", subtitles)):
            lines.append(f"  {heading}:")
            lines += [f"    {n}. {track(s)}" for n, s in enumerate(found, 1)] or ["    none"]
        return lines


def track(stream):
    details = [stream.get("codec_name", "unknown")]
    if stream.get("channels"):
        details.append(f"{stream['channels']} channels")
    text = f"{tags(stream).get('language') or 'untagged'} ({', '.join(details)})"
    title = tags(stream).get("title")
    return f'{text} "{title}"' if title else text


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")

    # Remove the old log first, so a failed run can't leave stale results.
    if LOG_FILE.exists():
        LOG_FILE.unlink()

    entries = [e for e in read_report(DEFAULT_OUTPUT) if e.get("status") == "Available"]
    movies_dir = get_movies_dir()
    finder = Finder(connect(), movies_dir)
    show = sys.stdout.isatty()
    found, problems = 0, []

    with open(LOG_FILE, "w", encoding="utf-8") as log:
        log.write(f"Movies without English audio, {datetime.now():%Y-%m-%d %H:%M}\n\n")
        for number, entry in enumerate(entries, 1):
            if show:
                print(f"\rChecking {number} of {len(entries)}...", end="", flush=True)
            try:
                lines = finder.check(entry)
            except (Skip, RadarrError, OSError, ValueError, KeyError) as e:
                problems.append(f"  {entry.get('title')} ({entry.get('year')}): {e}")
                continue
            if lines:
                found += 1
                log.write("\n".join(lines) + "\n\n")
                log.flush()

        if problems:
            log.write("Could not be checked:\n" + "\n".join(problems) + "\n\n")
        summary = (f"Checked {len(entries) - len(problems)} movies: {found} without "
                   f"English audio, {len(problems)} could not be checked.")
        log.write(summary + "\n")

    if show:
        print()
    print(summary)
    print(f"Log saved to {LOG_FILE}")


if __name__ == "__main__":
    try:
        main()
    except (RadarrError, OSError, ValueError, KeyError, configparser.Error) as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    except (KeyboardInterrupt, EOFError):
        print("\nInterrupted; the log is incomplete.", file=sys.stderr)
        sys.exit(130)
