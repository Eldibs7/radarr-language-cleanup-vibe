#!/usr/bin/env python3
"""Script 1 of 2: list Radarr movies whose audio language isn't plain English.

Checks downloaded ("Available") movies and movies in the queue ("Downloading").
This script only reads from Radarr; it never changes anything there.

Usage:
    python radarr_find_non_english.py              # prompts for anything missing
    python radarr_find_non_english.py --headless   # no prompts, no terminal output

Settings are taken from (first match wins): command-line options, the
RADARR_URL / RADARR_API_KEY environment variables, radarr_config.json.
Requires Python 3.8+ and nothing outside the standard library.
"""

import argparse
import configparser
import getpass
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG_FILE = HERE / "radarr_config.json"
DEFAULT_OUTPUT = HERE / "radarr_non_english.txt"
DEFAULT_URL = "http://localhost:7878"


class RadarrError(Exception):
    pass


class Radarr:
    def __init__(self, url, api_key):
        if "://" not in url:
            url = "http://" + url
        self.base = url.rstrip("/")
        self.api_key = api_key

    def get(self, endpoint, **params):
        url = f"{self.base}/api/v3/{endpoint}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        request = urllib.request.Request(url, headers={"X-Api-Key": self.api_key})
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                return json.load(response)
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise RadarrError("Radarr rejected the API key (HTTP 401).")
            raise RadarrError(f"Radarr returned HTTP {e.code} for {url}")
        except OSError as e:
            raise RadarrError(f"Could not reach Radarr at {self.base}: {e}")
        except ValueError:
            raise RadarrError(f"Response from {url} wasn't JSON. Check the URL and URL base.")

    def queue(self):
        records, page = [], 1
        while True:
            data = self.get("queue", page=page, pageSize=250)
            records.extend(data["records"])
            if not data["records"] or len(records) >= data["totalRecords"]:
                return records
            page += 1


# --- Language and quality helpers -------------------------------------------

def language_names(languages):
    return [lang.get("name") or "Unknown" for lang in languages or []]


def is_english_only(names):
    return names == ["English"]


def language_label(names):
    if not names:
        return "Unknown"
    if len(names) == 1:
        return names[0]
    return f"Multi-Language ({', '.join(names)})"


def quality_name(item):
    return ((item.get("quality") or {}).get("quality") or {}).get("name", "Unknown")


def find_grab(history, download_id):
    """Return the newest 'grabbed' history record for this download, or None."""
    if not download_id:
        return None
    matches = [h for h in history
               if (h.get("downloadId") or "").lower() == download_id.lower()]
    return max(matches, key=lambda h: h.get("date", ""), default=None)


# --- Scanning ---------------------------------------------------------------

def make_entry(movie, status, names, quality, **extra):
    entry = {
        "title": movie.get("title", "Unknown title"),
        "year": movie.get("year", ""),
        "status": status,
        "language": language_label(names),
        "quality": quality,
        "original_language": (movie.get("originalLanguage") or {}).get("name", "Unknown"),
        "movie_id": movie["id"],
        "tmdb_id": movie.get("tmdbId", ""),
    }
    entry.update(extra)
    return entry


def scan(radarr):
    movies = {m["id"]: m for m in radarr.get("movie")}
    entries = []

    # "Available": the movie has a file on disk.
    for movie in movies.values():
        movie_file = movie.get("movieFile")
        if not movie.get("hasFile") or not movie_file:
            continue
        names = language_names(movie_file.get("languages"))
        if not is_english_only(names):
            entries.append(make_entry(
                movie, "Available", names, quality_name(movie_file),
                movie_file_id=movie_file["id"],
                file=movie_file.get("relativePath", ""),
            ))

    # "Downloading": anything in the queue, judged by its grab history.
    history_cache = {}
    for item in radarr.queue():
        movie = movies.get(item.get("movieId"))
        if not movie:
            continue
        movie_id = movie["id"]
        if movie_id not in history_cache:
            history_cache[movie_id] = radarr.get(
                "history/movie", movieId=movie_id, eventType="grabbed")
        download_id = item.get("downloadId") or ""
        grab = find_grab(history_cache[movie_id], download_id)
        # Manually added downloads have no grab record, so fall back to the queue.
        source = grab or item
        names = language_names(source.get("languages"))
        if is_english_only(names):
            continue
        entries.append(make_entry(
            movie, "Downloading", names, quality_name(source),
            queue_id=item["id"],
            download_id=download_id,
            history_id=grab["id"] if grab else "",
            language_source="history" if grab else "queue",
            queue_state=item.get("trackedDownloadState") or item.get("status", ""),
            release_name=(grab or {}).get("sourceTitle") or item.get("title", ""),
        ))

    entries.sort(key=lambda e: (e["status"], str(e["title"]).lower()))
    return entries


# --- Output -----------------------------------------------------------------

def write_report(entries, path, radarr_url):
    """Write an INI-style file that Python's configparser can read back."""
    lines = [
        "# Radarr movies that are not English-only",
        f"# Generated: {datetime.now():%Y-%m-%d %H:%M:%S}",
        f"# Radarr: {radarr_url}",
        f"# Entries: {len(entries)}",
        "",
    ]
    for number, entry in enumerate(entries, 1):
        lines.append(f"[{number:04d}]")
        for key, value in entry.items():
            clean = " ".join(str(value).splitlines())
            lines.append(f"{key} = {clean}")
        lines.append("")

    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text("\n".join(lines), encoding="utf-8")
    os.replace(temp, path)  # never leaves a half-written report behind


def print_table(entries):
    if not entries:
        print("\nEverything checked is English-only.")
        return
    headers = ("Title", "Status", "Language", "Quality", "Movie ID")
    rows = [(f"{e['title']} ({e['year']})", e["status"], e["language"],
             e["quality"], str(e["movie_id"])) for e in entries]
    widths = [max(len(r[i]) for r in rows + [headers]) for i in range(len(headers))]
    widths[0] = min(widths[0], 50)

    def show(row):
        cells = list(row)
        if len(cells[0]) > widths[0]:
            cells[0] = cells[0][:widths[0] - 3] + "..."
        print("  ".join(c.ljust(w) for c, w in zip(cells, widths)).rstrip())

    print()
    show(headers)
    show(["-" * w for w in widths])
    for row in rows:
        show(row)

    available = sum(e["status"] == "Available" for e in entries)
    print(f"\n{len(entries)} found: {available} Available, "
          f"{len(entries) - available} Downloading.")


# --- Settings and entry point -----------------------------------------------

def load_config():
    if not CONFIG_FILE.exists():
        return {}
    try:
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise RadarrError(f"Could not read {CONFIG_FILE}: {e}")


def save_config(url, api_key):
    fd = os.open(CONFIG_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"url": url, "api_key": api_key}, f, indent=2)


def parse_args():
    parser = argparse.ArgumentParser(
        description="Find Radarr movies that aren't English-only.")
    parser.add_argument("--headless", action="store_true",
                        help="no prompts or terminal output (errors still go to stderr)")
    parser.add_argument("--url", help=f"Radarr URL, e.g. {DEFAULT_URL}")
    parser.add_argument("--api-key", help="Radarr API key (Settings > General)")
    parser.add_argument("-o", "--output", type=Path, default=DEFAULT_OUTPUT,
                        help=f"report file (default: {DEFAULT_OUTPUT.name} beside this script)")
    return parser.parse_args()


def run(args):
    config = load_config()
    url = args.url or os.environ.get("RADARR_URL") or config.get("url")
    api_key = args.api_key or os.environ.get("RADARR_API_KEY") or config.get("api_key")

    prompted = False
    if not args.headless:
        if not url:
            url = input(f"Radarr URL [{DEFAULT_URL}]: ").strip() or DEFAULT_URL
            prompted = True
        if not api_key:
            api_key = getpass.getpass("Radarr API key (input hidden): ").strip()
            prompted = True
    if not url or not api_key:
        raise RadarrError("No URL/API key. Run once without --headless and save "
                          "them, or set RADARR_URL and RADARR_API_KEY.")

    radarr = Radarr(url, api_key)
    radarr.get("system/status")  # fail early on a bad URL or key

    if prompted:
        answer = input(f"Save these to {CONFIG_FILE.name} for next time? [Y/n]: ")
        if answer.strip().lower() not in ("n", "no"):
            save_config(radarr.base, api_key)

    if not args.headless:
        print("Scanning your library...")
    entries = scan(radarr)
    write_report(entries, args.output, radarr.base)

    if not args.headless:
        print_table(entries)
        print(f"Report written to {args.output.resolve()}")


def main():
    # Keep odd characters in titles from crashing older Windows terminals.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    try:
        run(parse_args())
    except (RadarrError, OSError) as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    except (KeyboardInterrupt, EOFError):
        print("\nCancelled.", file=sys.stderr)
        sys.exit(130)


if __name__ == "__main__":
    main()
