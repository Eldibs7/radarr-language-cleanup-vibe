#!/usr/bin/env python3
"""Menu for the Radarr language scripts. Keep it in the same folder as them.

Usage:
    python3 radarr_menu.py
"""

import signal
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

# (title, description, script, has a dry run, has a limit), in workflow order
TOOLS = [
    ("Find non-English movies",
     "Scan Radarr and rebuild the movie list. Run this first.",
     "radarr_find_non_english.py", False, False),
    ("Replace with a different release",
     "Deletes non-English releases of English films and searches again.",
     "radarr_replace_non_english.py", True, True),
    ("Strip non-English tracks",
     "Remux movies to keep only English audio and subtitles.",
     "radarr_strip_languages.py", True, True),
    ("Report movies without English audio",
     "Write a log of their paths, quality and tracks.",
     "radarr_report_no_english.py", False, False),
    ("Tag untagged audio as English",
     "Ask about each movie in that log with one untagged track.",
     "radarr_tag_english.py", True, False),
    ("Clean up backups",
     "Ask to delete backups of movies that are now English only.",
     "radarr_cleanup_backups.py", True, True),
]


def show_menu():
    print("\n=== Radarr Language Tools ===")
    for number, (title, description, script, dry_run, _) in enumerate(TOOLS, 1):
        missing = "" if (HERE / script).is_file() else "  [script not found]"
        print(f"\n {number}. {title}{missing}\n    {description}")
        if dry_run:
            print(f"    {number}d. Dry run: preview without changing any movies")
    print("\n q. Quit")


def ask_limit():
    while True:
        answer = input("How many movies at most? [Enter = no limit]: ").strip()
        if not answer or answer == "0":
            return []
        if answer.isdecimal():
            return ["--limit", answer]
        print("Please type a whole number.")


def ask_strip_options():
    print("\nWhich movies?\n"
          " 1. Multi-language films with a non-English original language (default)\n"
          " 2. Every Available movie on the list\n"
          " 3. Every movie file in Radarr")
    while True:
        answer = input("Choice [1]: ").strip() or "1"
        if answer in ("1", "2", "3"):
            break
    options = {"1": [], "2": ["--all"], "3": ["--library"]}[answer]
    if input("Also remove English commentary tracks? [y/N]: ").strip().lower() in ("y", "yes"):
        options.append("--drop-commentary")
    return options


def run_tool(script, arguments):
    """Run a script attached to this terminal, so its prompts work as usual."""
    print(f"\n--- Running {script} {' '.join(arguments)}".rstrip() + " ---\n", flush=True)
    # Ctrl+C should stop the running script, not the menu.
    previous = signal.signal(signal.SIGINT, lambda *_: None)
    try:
        code = subprocess.run([sys.executable, str(HERE / script), *arguments]).returncode
    finally:
        signal.signal(signal.SIGINT, previous)
    if code not in (0, 130):
        print(f"\nThe script ended with an error (exit code {code}).")


def main():
    while True:
        show_menu()
        choice = input("\nChoose an option: ").strip().lower()
        if choice in ("q", "quit", "exit"):
            return
        dry = choice.endswith("d")
        number = choice[:-1] if dry else choice
        if not number.isdecimal() or not 1 <= int(number) <= len(TOOLS):
            print("That isn't one of the options.")
            continue
        _, _, script, has_dry_run, has_limit = TOOLS[int(number) - 1]
        if dry and not has_dry_run:
            print("That tool has no dry run.")
            continue
        if not (HERE / script).is_file():
            print(f"{script} isn't in {HERE}.")
            continue

        arguments = ["--dry-run"] if dry else []
        if script == "radarr_strip_languages.py":
            arguments += ask_strip_options()
        if has_limit:
            arguments += ask_limit()
        run_tool(script, arguments)
        input("\nPress Enter to return to the menu...")


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print()
