#!/usr/bin/env python3
"""Look at the page in the user's Chrome tab through the Codee side panel.

Usage: python3 browser.py --link LINK COMMAND [ARGS]

Standard library only, so every coding agent can run it. It queues the command
in Codee's ``browser.db``; the panel gets it from ``GET /voice/api/commands``
and posts the result to ``POST /voice/api/commands/:id/result``. Results the
panel sends, per command (missing keys print as empty):

- screenshot: url, title, width, height, dpr, png (base64; the plugin saves
  it and stores ``path`` instead)
- info: url, title, userAgent, language, platform, width, height,
  captureStart, requests: [{method, url, type, status, mime, size, ms, error}]
- console: entries: [{time (ms since 1970), level, source, text, url, line}]
- query: count, matches: [{tag, selector, visible, box: {x, y, w, h}, text,
  attributes: {name: value}, html}]
- structure: outline (text, one item per line)
- highlight: drawn (numbers of the new boxes)
- clear: removed (number of boxes)

A failed command comes back as an error sentence.
"""
import argparse
import json
import os
import sqlite3
import sys
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

WAIT_SECONDS = 30
NOT_OPEN = "The Codee panel is not open in Chrome. Ask the user to open it."
MAX_REQUESTS = 100
MAX_CONSOLE = 200
MAX_ENTRY = 500
MAX_MATCHES = 20
MAX_TEXT = 300
MAX_HTML = 1000
MAX_URL = 500
MAX_STRUCTURE = 30 * 1024


class Failed(Exception):
    pass


def find_db() -> Path:
    if data_dir := os.environ.get("CODEE_DATA_DIR"):
        return Path(data_dir) / "plugins" / "voice" / "browser.db"
    # Not resolved: the link <project>/.claude/skills/codee-browser/browser.py.
    script = Path(os.path.abspath(__file__))
    if script.parent.parent.name == "skills" and \
            script.parents[2].name == ".claude":
        return script.parents[3] / ".codee" / "plugins" / "voice" / "browser.db"
    raise Failed("Cannot find Codee's browser.db. Run this script from "
                 ".claude/skills/codee-browser or set CODEE_DATA_DIR.")


def connect(db: Path) -> sqlite3.Connection:
    if not db.exists():
        raise Failed(NOT_OPEN)
    return sqlite3.connect(db, timeout=10)


def run(db: Path, link: str, name: str, args: dict, wait: float) -> dict:
    with closing(connect(db)) as conn, conn:
        try:
            row = conn.execute("SELECT last_seen FROM links WHERE id = ?",
                               (link,)).fetchone()
        except sqlite3.OperationalError:
            row = None
        recent = datetime.now(timezone.utc) - timedelta(seconds=WAIT_SECONDS)
        if row is None or datetime.fromisoformat(row[0]) < recent:
            raise Failed(NOT_OPEN)
        command_id = conn.execute(
            "INSERT INTO commands (link, name, args, status, created)"
            " VALUES (?, ?, ?, 'queued', ?)",
            (link, name, json.dumps(args),
             datetime.now(timezone.utc).isoformat())).lastrowid
    deadline = time.monotonic() + wait
    with closing(connect(db)) as conn:
        while time.monotonic() < deadline:
            status, result, error = conn.execute(
                "SELECT status, result, error FROM commands WHERE id = ?",
                (command_id,)).fetchone()
            if status == "done":
                return json.loads(result) or {}
            if status == "failed":
                raise Failed(error or "The browser could not run the command.")
            time.sleep(0.1)
        with conn:
            conn.execute("UPDATE commands SET status = 'failed', error ="
                         " 'timed out' WHERE id = ? AND status IN"
                         " ('queued', 'sent')", (command_id,))
    raise Failed(f"The browser did not answer in {int(wait)} seconds.")


def cut(text, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit] + "…"


def more(count: int) -> list[str]:
    return [f"({count} more not shown)"] if count > 0 else []


def failed_request(request: dict) -> bool:
    return bool(request.get("error")) or (request.get("status") or 0) >= 400


def show_screenshot(result: dict) -> list[str]:
    return [f"Screenshot: {result.get('path', '')}",
            f"URL: {result.get('url', '')}",
            f"Title: {result.get('title', '')}",
            f"Viewport: {result.get('width')}x{result.get('height')}, "
            f"devicePixelRatio {result.get('dpr')}"]


def show_info(result: dict) -> list[str]:
    requests = result.get("requests") or []
    newest = set(range(max(0, len(requests) - MAX_REQUESTS), len(requests)))
    shown = [request for index, request in enumerate(requests)
             if index in newest or failed_request(request)]
    lines = [f"URL: {result.get('url', '')}",
             f"Title: {result.get('title', '')}",
             f"User agent: {result.get('userAgent', '')}",
             f"Language: {result.get('language', '')}",
             f"Platform: {result.get('platform', '')}",
             f"Viewport: {result.get('width')}x{result.get('height')}",
             f"Network capture since: {result.get('captureStart', '')}",
             f"Requests: {len(requests)} (newest {MAX_REQUESTS} and all "
             "failed ones are shown)"]
    lines += more(len(requests) - len(shown))
    for request in shown:
        line = (f"{request.get('method', '')} {request.get('status') or '-'} "
                f"{request.get('type', '')} {request.get('mime', '')} "
                f"{request.get('size') or 0} B {request.get('ms') or 0} ms "
                f"{cut(request.get('url'), MAX_URL)}")
        if request.get("error"):
            line += f" FAILED: {cut(request['error'], MAX_TEXT)}"
        lines.append(line)
    return lines


def show_console(result: dict) -> list[str]:
    entries = result.get("entries") or []
    lines = [f"Console entries: {len(entries)}"]
    lines += more(len(entries) - MAX_CONSOLE)
    for entry in entries[-MAX_CONSOLE:]:
        moment = entry.get("time")
        if isinstance(moment, (int, float)):
            moment = datetime.fromtimestamp(moment / 1000, timezone.utc) \
                .strftime("%H:%M:%S.%f")[:-3]
        line = (f"{moment} {entry.get('level', '')} {entry.get('source', '')}"
                f": {cut(entry.get('text'), MAX_ENTRY)}")
        if entry.get("url"):
            where = cut(entry["url"], MAX_URL)
            if entry.get("line"):
                where += f":{entry['line']}"
            line += f" ({where})"
        lines.append(line)
    return lines


def show_query(result: dict) -> list[str]:
    matches = result.get("matches") or []
    count = result.get("count", len(matches))
    lines = [f"Matches: {count}"]
    for number, match in enumerate(matches[:MAX_MATCHES], 1):
        box = match.get("box") or {}
        attributes = " ".join(
            f'{key}="{cut(value, 100)}"'
            for key, value in (match.get("attributes") or {}).items())
        lines += [
            f"{number}. {match.get('tag', '')} {match.get('selector', '')} "
            f"{'visible' if match.get('visible') else 'hidden'} box "
            f"{box.get('x')},{box.get('y')} {box.get('w')}x{box.get('h')}",
            f"   text: {cut(match.get('text'), MAX_TEXT)}",
            f"   attributes: {attributes}",
            f"   html: {cut(match.get('html'), MAX_HTML)}"]
    return lines + more(count - min(len(matches), MAX_MATCHES))


def show_structure(result: dict) -> list[str]:
    lines, size = [], 0
    outline = str(result.get("outline") or "").splitlines()
    for line in outline:
        size += len(line.encode()) + 1
        if size > MAX_STRUCTURE:
            break
        lines.append(line)
    return lines + more(len(outline) - len(lines))


def show_highlight(result: dict) -> list[str]:
    drawn = result.get("drawn") or []
    return [f"Drew {len(drawn)} boxes, numbers: "
            + ", ".join(str(number) for number in drawn) + "."]


def show_clear(result: dict) -> list[str]:
    return [f"Removed {result.get('removed', 0)} boxes."]


SHOW = {"screenshot": show_screenshot, "info": show_info,
        "console": show_console, "query": show_query,
        "structure": show_structure, "highlight": show_highlight,
        "clear": show_clear}


def rect(value: str) -> list[float]:
    try:
        numbers = [float(part) for part in value.split(",")]
    except ValueError:
        numbers = []
    if len(numbers) != 4 or numbers[2] <= 0 or numbers[3] <= 0:
        raise argparse.ArgumentTypeError("use X,Y,W,H in viewport CSS pixels")
    return numbers


def parser() -> argparse.ArgumentParser:
    main_parser = argparse.ArgumentParser(
        prog="browser.py",
        description="Look at the user's Chrome tab through the Codee panel.")
    main_parser.add_argument("--link", required=True,
                             help="link id from the voice panel message")
    commands = main_parser.add_subparsers(dest="command", required=True)
    commands.add_parser("screenshot", help="PNG of the visible part")
    commands.add_parser("info", help="page data and network requests")
    commands.add_parser("console", help="console messages and errors")
    query = commands.add_parser("query", help="elements of a CSS selector")
    query.add_argument("selector")
    commands.add_parser("structure", help="outline of the page")
    highlight = commands.add_parser("highlight",
                                    help="draw numbered boxes with a note")
    target = highlight.add_mutually_exclusive_group(required=True)
    target.add_argument("--selector")
    target.add_argument("--rect", type=rect, metavar="X,Y,W,H")
    highlight.add_argument("--note", default="")
    commands.add_parser("clear", help="remove all boxes")
    return main_parser


def main(argv=None, wait: float = WAIT_SECONDS) -> int:
    options = parser().parse_args(argv)
    args = {key: value for key, value in vars(options).items()
            if key not in ("link", "command") and value is not None}
    try:
        result = run(find_db(), options.link, options.command, args, wait)
    except Failed as exc:
        print(exc, file=sys.stderr)
        return 1
    print("\n".join(SHOW[options.command](result)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
