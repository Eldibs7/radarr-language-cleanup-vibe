#!/usr/bin/env python3
"""Offer to delete movie backups once Radarr has an English-only file again.

Needs the first two scripts (and their config files) in the same folder.

Usage:
    python3 radarr_cleanup_backups.py --dry-run    # list only, delete nothing
    python3 radarr_cleanup_backups.py --limit 5    # ask about at most 5 backups
    python3 radarr_cleanup_backups.py              # ask about every eligible one
"""

import argparse
import logging
import sys
from pathlib import Path

from radarr_find_non_english import HERE, RadarrError, is_english_only, language_names
from radarr_replace_non_english import Replacer, Skip, connect, get_movies_dir, gigabytes

LOG_FILE = HERE / "radarr_cleanup_backups.log"
VIDEO = {".mkv", ".mp4", ".m4v", ".mov", ".avi", ".webm", ".ts", ".m2ts", ".wmv",
         ".mpg", ".mpeg", ".iso"}

log = logging.getLogger("replace")  # shared with the functions reused from script 2


class Cleaner:
    # Reuse script 2's path mapping and access checks.
    local_path = Replacer.local_path
    check_access = Replacer.check_access

    def __init__(self, radarr, movies_dir):
        self.radarr = radarr
        self.movies_dir = movies_dir
        self.folders = {}  # local movie folder -> list of Radarr movie IDs
        for movie in radarr.get("movie"):
            try:
                placeholder = {"path": movie["path"] + "/x", "relativePath": "x"}
                folder = self.local_path(movie, placeholder).parent
            except (Skip, KeyError):
                continue
            self.folders.setdefault(folder, []).append(movie["id"])

    def verify(self, backup):
        """Return (movie, current file) if the backup is safe to offer, else raise Skip."""
        ids = self.folders.get(backup.parent, [])
        if len(ids) != 1:
            raise Skip("no single Radarr movie matches this folder")
        movie = self.radarr.get(f"movie/{ids[0]}")
        movie_file = movie.get("movieFile")
        if not movie.get("hasFile") or not movie_file:
            raise Skip("Radarr doesn't have a file for this movie yet")
        names = language_names(movie_file.get("languages"))
        if not is_english_only(names):
            raise Skip(f"current file isn't English only ({', '.join(names) or 'Unknown'})")
        # Confirms the new file is really on disk and is the one Radarr describes.
        current = self.local_path(movie, movie_file)
        self.check_access(current, movie_file.get("size"))
        return movie, current


def find_backups(movies_dir):
    """Only <video file>.backup, so unrelated .backup files are left alone."""
    return sorted(p for p in movies_dir.rglob("*.backup")
                  if p.is_file() and not p.is_symlink()
                  and Path(p.stem).suffix.lower() in VIDEO)


def run(args):
    movies_dir = get_movies_dir()
    radarr = connect()
    log.info("\n=== Backup cleanup%s. Movies folder: %s ===",
             " (DRY RUN)" if args.dry_run else "", movies_dir)
    backups = find_backups(movies_dir)
    log.info("%d backup file(s) found", len(backups))
    if not backups:
        return
    cleaner = Cleaner(radarr, movies_dir)

    offered = deleted = kept = skipped = errors = 0
    freed = 0
    for backup in backups:
        if args.limit and offered >= args.limit:
            break
        name = backup.relative_to(movies_dir)
        try:
            movie, current = cleaner.verify(backup)
            size = backup.stat().st_size
            offered += 1
            log.info("\n%s (%s)", movie.get("title"), movie.get("year"))
            log.info("  Current: %s (%s, English)", current.name,
                     gigabytes(current.stat().st_size))
            log.info("  Backup:  %s (%s)", name, gigabytes(size))
            if args.dry_run:
                log.info("  WOULD ask to delete the backup")
                freed += size
                continue
            answer = input("  Delete this backup? [y/N/q to quit]: ").strip().lower()
            if answer == "q":
                log.info("  Quit; backup kept")
                break
            if answer not in ("y", "yes"):
                kept += 1
                log.info("  Kept")
                continue
            backup.unlink()
            deleted += 1
            freed += size
            log.info("  DELETED %s", backup)
        except Skip as e:
            skipped += 1
            log.info("\nSKIPPED %s: %s", name, e)
        except (RadarrError, OSError) as e:
            errors += 1
            log.error("\nERROR %s: %s", name, e)

    if args.dry_run:
        log.info("\n--- Dry run: nothing was deleted ---")
        log.info("eligible: %d (%s)  skipped: %d  errors: %d",
                 offered, gigabytes(freed), skipped, errors)
    else:
        log.info("\n--- Summary ---")
        log.info("deleted: %d (%s freed)  kept: %d  skipped: %d  errors: %d",
                 deleted, gigabytes(freed), kept, skipped, errors)
    log.info("Log saved to %s", LOG_FILE)


def main():
    parser = argparse.ArgumentParser(description="Delete movie backups, one at a time.")
    parser.add_argument("--dry-run", action="store_true",
                        help="list what would be offered, without deleting")
    parser.add_argument("--limit", type=int, default=0,
                        help="ask about at most this many backups")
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
        log.error("\nInterrupted; any backup not marked DELETED was kept.")
        sys.exit(130)


if __name__ == "__main__":
    main()
