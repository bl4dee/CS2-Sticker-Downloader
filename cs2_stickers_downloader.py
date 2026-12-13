#!/usr/bin/env python3
"""Download CS2 stickers as PNG files.

Usage: python cs2_stickers_downloader.py [words...] [--list] [-o DIR] [-j N] [--raw]
"""
from __future__ import annotations

import argparse
import gzip
import http.client
import json
import os
import re
import ssl
import sys
import threading
import time
from collections import Counter, namedtuple
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit

STICKERS_API_URL = "https://raw.githubusercontent.com/ByMykel/CSGO-API/main/public/api/en/stickers.json"
TRACKER_REPO = "ByMykel/counter-strike-image-tracker"
TRACKER_BRANCH = "main"
STICKERS_PATH = "static/panorama/images/econ/stickers"
TREES_API = f"https://api.github.com/repos/{TRACKER_REPO}/git/trees"
RAW_BASE_URL = f"https://raw.githubusercontent.com/{TRACKER_REPO}/{TRACKER_BRANCH}/{STICKERS_PATH}"

API_DIR_NAME = "cs2_stickers_api"
REPO_DIR_NAME = "cs2_stickers"
STATE_DIR_NAME = ".cs2dl"  # cached sticker list and manifest
DEFAULT_WORKERS = 16  # 32+ was slower in testing
USER_AGENT = "CS2-Stickers-Downloader/3.0"
TIMEOUT = 30
ATTEMPTS = 4
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
MAX_COMPONENT_LEN = 120

# version: changes when the image changes upstream. text: what search words match against.
Task = namedtuple("Task", "url dest version text")


class Cancelled(Exception):
    pass


class HttpError(Exception):
    def __init__(self, status: int, url: str):
        super().__init__(f"HTTP {status}")
        self.status = status
        self.url = url


_INVALID_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def sanitize_component(name: str, *, spaces: str = " ", fallback: str = "_") -> str:
    """Make a file or folder name that works on Windows, macOS and Linux."""
    name = re.sub(r"\s+", " ", name)
    name = name.replace(" | ", " - ").replace("|", "-")
    name = _INVALID_CHARS.sub("_", name).strip()
    if spaces != " ":
        name = name.replace(" ", spaces)
    name = name[:MAX_COMPONENT_LEN].rstrip(". ")  # Windows strips trailing dots and spaces
    if not name:
        return fallback
    if name.split(".", 1)[0].upper() in _WINDOWS_RESERVED:
        name = f"_{name}"
    return name


class Response:
    __slots__ = ("status", "headers", "body", "url")

    def __init__(self, status, headers, body, url):
        self.status, self.headers, self.body, self.url = status, headers, body, url


# Fallback certificate files for Python builds that come without any (python.org on macOS).
_CA_BUNDLES = (
    "/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt",
    "/etc/ssl/ca-bundle.pem", "/etc/ssl/cert.pem",
    "/opt/homebrew/etc/openssl@3/cert.pem", "/usr/local/etc/openssl@3/cert.pem",
)


def _ssl_context() -> ssl.SSLContext:
    try:
        import certifi  # type: ignore
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        pass
    ctx = ssl.create_default_context()
    if os.name != "nt" and not ctx.cert_store_stats().get("x509_ca"):
        for bundle in _CA_BUNDLES:
            if os.path.isfile(bundle):
                try:
                    ctx.load_verify_locations(cafile=bundle)
                    break
                except (OSError, ssl.SSLError):
                    continue
    return ctx


class Http:
    """HTTP client that keeps one open connection per thread and host, and retries on errors."""

    def __init__(self, timeout: float = TIMEOUT, attempts: int | None = None):
        self.timeout = timeout
        self.attempts = attempts or ATTEMPTS
        self.stop = threading.Event()
        self.backoff = 0.5
        self._local = threading.local()
        self._all: list = []
        self._lock = threading.Lock()
        self._ssl = None

    def _conn(self, scheme: str, netloc: str):
        conns = getattr(self._local, "conns", None)
        if conns is None:
            conns = self._local.conns = {}
        conn = conns.get((scheme, netloc))
        if conn is None:
            if scheme == "https":
                if self._ssl is None:
                    self._ssl = _ssl_context()
                conn = http.client.HTTPSConnection(netloc, timeout=self.timeout, context=self._ssl)
            else:
                conn = http.client.HTTPConnection(netloc, timeout=self.timeout)
            conns[(scheme, netloc)] = conn
            with self._lock:
                self._all.append(conn)
        return conn

    def _discard(self, scheme: str, netloc: str) -> None:
        conn = getattr(self._local, "conns", {}).pop((scheme, netloc), None)
        if conn is not None:
            conn.close()

    def close(self) -> None:
        with self._lock:
            for conn in self._all:
                conn.close()
            self._all.clear()

    def _sleep(self, seconds: float) -> None:
        if self.stop.wait(seconds):
            raise Cancelled()

    def _once(self, url: str, headers: dict) -> Response:
        for _ in range(6):
            parts = urlsplit(url)
            path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
            conn = self._conn(parts.scheme, parts.netloc)
            try:
                conn.request("GET", path, headers={"User-Agent": USER_AGENT, **headers})
                resp = conn.getresponse()
                body = resp.read()
            except BaseException:
                self._discard(parts.scheme, parts.netloc)
                raise
            location = resp.getheader("Location")
            if resp.status in (301, 302, 303, 307, 308) and location:
                new = urljoin(url, location)
                if urlsplit(new).netloc != parts.netloc:
                    headers = {k: v for k, v in headers.items() if k.lower() != "authorization"}
                url = new
                continue
            if (resp.getheader("Content-Encoding") or "").lower() == "gzip":
                body = gzip.decompress(body)
            return Response(resp.status, resp.headers, body, url)
        raise HttpError(310, url)  # too many redirects

    def get(self, url: str, headers: dict | None = None) -> Response:
        """GET with retries on connection errors, 429 and 5xx."""
        error: Exception = HttpError(0, url)
        for attempt in range(self.attempts):
            if self.stop.is_set():
                raise Cancelled()
            delay = self.backoff * 2 ** attempt
            try:
                resp = self._once(url, dict(headers or {}))
            except ssl.SSLCertVerificationError:
                raise
            except (OSError, http.client.HTTPException) as e:
                error = e
            else:
                if resp.status not in RETRY_STATUSES or attempt == self.attempts - 1:
                    return resp
                error = HttpError(resp.status, url)
                retry_after = resp.headers.get("Retry-After", "")
                if retry_after.isdigit():
                    delay = min(int(retry_after), 60)
            if attempt < self.attempts - 1:
                self._sleep(delay)
        raise error


def github_api_get(client: Http, url: str):
    """GET JSON from the GitHub API, using GITHUB_TOKEN if it is set."""
    headers = {"Accept": "application/vnd.github+json", "Accept-Encoding": "gzip"}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    resp = client.get(url, headers)
    if resp.status in (403, 429) and resp.headers.get("X-RateLimit-Remaining") == "0":
        reset = int(resp.headers.get("X-RateLimit-Reset") or time.time())
        wait_min = max(1, round((reset - time.time()) / 60))
        raise RuntimeError(
            f"GitHub API rate limit hit; resets in ~{wait_min} min. "
            "Set the GITHUB_TOKEN environment variable to raise the limit."
        )
    if resp.status != 200:
        raise HttpError(resp.status, url)
    return json.loads(resp.body)


def write_atomic(path: Path, data: bytes) -> None:
    """Write to <name>.part first, then rename, so an interrupted write leaves no broken file."""
    tmp = path.with_name(path.name + ".part")
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def load_json(path: Path, default):
    try:
        return json.loads(path.read_bytes())
    except (OSError, ValueError):
        return default


class Stats:
    def __init__(self) -> None:
        self.downloaded = 0
        self.skipped = 0
        self.updated = 0
        self.failed: list = []  # (relative path, error)
        self.bytes = 0
        self.elapsed = 0.0

    @property
    def ok(self) -> bool:
        return not self.failed


def download_file(client: Http, url: str, dest: Path) -> int:
    resp = client.get(url)
    if resp.status != 200:
        raise HttpError(resp.status, url)
    if not resp.body.startswith(PNG_SIGNATURE):
        raise IOError("server did not return a PNG image")
    write_atomic(dest, resp.body)
    return len(resp.body)


class Progress:
    """Progress bar, shown only in a terminal."""

    def __init__(self, total: int, stream=None):
        self.total = total
        self.stream = stream or sys.stderr
        self.enabled = hasattr(self.stream, "isatty") and self.stream.isatty()
        self.done = 0
        self.bytes = 0
        self.start = time.monotonic()
        self._last = 0.0
        self._width = 0

    def advance(self, nbytes: int = 0) -> None:
        self.done += 1
        self.bytes += nbytes

    def render(self, force: bool = False) -> None:
        now = time.monotonic()
        if not self.enabled or (not force and now - self._last < 0.1):
            return
        self._last = now
        elapsed = max(now - self.start, 1e-6)
        frac = self.done / self.total if self.total else 1.0
        rate = self.bytes / elapsed / 1048576
        eta = (elapsed / self.done * (self.total - self.done)) if self.done else 0
        bar = "#" * int(frac * 24)
        line = (f"  [{bar:<24}] {self.done}/{self.total} {frac:4.0%}  "
                f"{self.bytes / 1048576:.0f} MB  {rate:.1f} MB/s  ETA {int(eta) // 60}:{int(eta) % 60:02d}")
        self._width = max(self._width, len(line))
        self.stream.write("\r" + line.ljust(self._width))
        self.stream.flush()

    def message(self, text: str) -> None:
        if self.enabled:
            self.stream.write("\r" + " " * self._width + "\r")
        print(text, file=self.stream)
        self.render(force=True)

    def close(self) -> None:
        if self.enabled and self._width:
            self.render(force=True)
            self.stream.write("\n")
            self.stream.flush()


def run_downloads(client: Http, tasks: list, root: Path, manifest: dict,
                  workers: int = DEFAULT_WORKERS) -> Stats:
    """Download tasks in parallel. Skips files already on disk unless their version changed.
    manifest maps relative path to version and is updated in place."""
    stats = Stats()
    start = time.monotonic()
    # One scandir per folder is much faster than a stat per file on Windows.
    sizes = {}
    for folder in {t.dest.parent for t in tasks}:
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    if entry.is_file():
                        sizes[(folder, entry.name)] = entry.stat().st_size
        except OSError:
            pass
    pending = []
    for task in tasks:
        rel = task.dest.relative_to(root).as_posix()
        known = manifest.get(rel)
        if sizes.get((task.dest.parent, task.dest.name)) and known in (None, task.version):
            stats.skipped += 1
            manifest[rel] = task.version
        else:
            if known is not None and known != task.version:
                stats.updated += 1
            pending.append((rel, task))

    if pending:
        for parent in {t.dest.parent for _, t in pending}:
            parent.mkdir(parents=True, exist_ok=True)
        progress = Progress(len(pending))
        pool = ThreadPoolExecutor(max_workers=max(1, workers))
        futures = {}
        try:
            futures = {pool.submit(download_file, client, t.url, t.dest): (rel, t) for rel, t in pending}
            not_done = set(futures)
            while not_done:
                done, not_done = wait(not_done, timeout=0.2, return_when=FIRST_COMPLETED)
                for fut in done:
                    rel, task = futures[fut]
                    try:
                        nbytes = fut.result()
                    except Exception as e:  # noqa: BLE001
                        stats.failed.append((rel, str(e) or type(e).__name__))
                        progress.message(f"  [FAIL] {rel}: {e or type(e).__name__}")
                        nbytes = 0
                    else:
                        stats.downloaded += 1
                        stats.bytes += nbytes
                        manifest[rel] = task.version
                    progress.advance(nbytes)
                progress.render()
        except KeyboardInterrupt:
            client.stop.set()
            for fut in futures:
                fut.cancel()
            progress.message("\nStopping. Finished files are kept.")
            raise
        finally:
            pool.shutdown(wait=True)
            progress.close()
    stats.elapsed = time.monotonic() - start
    return stats


def fetch_sticker_list(client: Http, state_dir: Path):
    """Return (stickers, status). Uses an ETag cache and falls back to the cached list when offline."""
    cache, etag_file = state_dir / "stickers.json", state_dir / "stickers.etag"
    headers = {"Accept-Encoding": "gzip"}
    if cache.is_file() and etag_file.is_file():
        headers["If-None-Match"] = etag_file.read_text().strip()
    try:
        resp = client.get(STICKERS_API_URL, headers)
    except (OSError, http.client.HTTPException) as e:
        cached = load_json(cache, None)
        if cached is None:
            raise
        return cached, f"offline ({e}), using the list from your last run"
    if resp.status == 304:
        cached = load_json(cache, None)
        if cached is not None:
            return cached, "no changes since your last run"
        resp = client.get(STICKERS_API_URL, {"Accept-Encoding": "gzip"})
    if resp.status != 200:
        raise HttpError(resp.status, STICKERS_API_URL)
    stickers = json.loads(resp.body)
    state_dir.mkdir(parents=True, exist_ok=True)
    write_atomic(cache, resp.body)
    etag = resp.headers.get("ETag")
    if etag:
        write_atomic(etag_file, etag.encode())
    return stickers, "downloaded latest list"


def _tournament_name(sticker: dict) -> str | None:
    tournament = sticker.get("tournament")
    name = tournament.get("name") if isinstance(tournament, dict) else None
    return name or sticker.get("tournament_event")  # old API format


def sticker_folder(sticker: dict) -> tuple:
    event = _tournament_name(sticker)
    if event:
        return ("tournaments", sanitize_component(event, spaces="_"))
    crates = sticker.get("crates") or []
    if crates and crates[0].get("name"):
        return ("collections", sanitize_component(crates[0]["name"], spaces="_"))
    if sticker.get("type"):
        return ("types", sanitize_component(sticker["type"].lower(), spaces="_"))
    return ("unknown",)


def sticker_filename(sticker: dict) -> str:
    name = sticker.get("name") or sticker.get("id") or "sticker"
    if name.startswith("Sticker | "):
        name = name[len("Sticker | "):]
    return sanitize_component(name)


def sticker_search_text(sticker: dict) -> str:
    parts = [sticker.get("name") or "", _tournament_name(sticker) or "", sticker.get("type") or "",
             (sticker.get("rarity") or {}).get("name") or "", sticker.get("effect") or ""]
    parts += [c.get("name") or "" for c in (sticker.get("crates") or []) + (sticker.get("collections") or [])]
    return " ".join(parts).lower()


def plan_api(stickers: list, out_dir: Path) -> list:
    """Turn API entries into download tasks. Names that clash in a folder (ignoring case)
    get their def_index added."""
    entries = []
    counts: Counter = Counter()
    for s in stickers:
        if not s.get("image"):
            continue
        folder, name = sticker_folder(s), sticker_filename(s)
        key = (folder, name.casefold())
        counts[key] += 1
        entries.append((s, folder, name, key))

    tasks = []
    for s, folder, name, key in entries:
        if counts[key] > 1:
            name = f"{name} [{s.get('def_index') or s.get('id')}]"
        dest = out_dir.joinpath(*folder, f"{name}.png")
        text = f"{sticker_search_text(s)} {'/'.join(folder).lower()}"
        tasks.append(Task(s["image"], dest, s["image"], text))
    return tasks


def list_repo_pngs(client: Http, tree: str = f"{TRACKER_BRANCH}:{STICKERS_PATH}", prefix: str = "") -> list:
    """Return (path, sha) for every file in the tracker's sticker folder."""
    data = github_api_get(client, f"{TREES_API}/{tree}?recursive=1")
    if not data.get("truncated"):
        return [(prefix + e["path"], e.get("sha", "")) for e in data["tree"] if e["type"] == "blob"]
    level = github_api_get(client, f"{TREES_API}/{data['sha']}")
    files = []
    for e in level["tree"]:
        if e["type"] == "blob":
            files.append((prefix + e["path"], e.get("sha", "")))
        elif e["type"] == "tree":
            files.extend(list_repo_pngs(client, e["sha"], prefix + e["path"] + "/"))
    return files


def plan_repo(files: list, out_dir: Path) -> list:
    tasks = []
    for path, sha in sorted(files):
        if not path.lower().endswith(".png"):
            continue
        dest = out_dir.joinpath(*(sanitize_component(part) for part in path.split("/")))
        tasks.append(Task(f"{RAW_BASE_URL}/{quote(path)}", dest, sha or path, path.lower()))
    return tasks


def filter_tasks(tasks: list, words: list) -> list:
    words = [w.lower() for w in words if w.strip()]
    return [t for t in tasks if all(w in t.text for w in words)]


def print_listing(tasks: list, root: Path) -> None:
    groups = Counter(t.dest.parent.relative_to(root).as_posix() for t in tasks)
    width = max((len(g) for g in groups), default=10)
    for group in sorted(groups):
        print(f"  {group:<{width}}  {groups[group]:>5}")
    stickers = "sticker" if len(tasks) == 1 else "stickers"
    folders = "folder" if len(groups) == 1 else "folders"
    print(f"\n{len(tasks)} {stickers} in {len(groups)} {folders}.")


def launched_by_double_click(argv: list) -> bool:
    """True if started by double-clicking in Windows Explorer."""
    if os.name != "nt" or argv or not (sys.stdin and sys.stdin.isatty()):
        return False
    shells = ("PROMPT", "WT_SESSION", "TERM_PROGRAM", "PYCHARM_HOSTED", "VSCODE_PID")
    return not any(var in os.environ for var in shells)


def parse_args(argv: list) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="cs2_stickers_downloader.py",
        description="Download CS2 stickers as PNG files. Re-running only downloads new ones.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="examples:\n"
               "  %(prog)s                       every sticker\n"
               "  %(prog)s s1mple                every s1mple autograph\n"
               "  %(prog)s cologne 2026 gold     all words must match\n"
               "  %(prog)s --list katowice       show matches, download nothing\n"
               "  %(prog)s -o D:\\CS2             choose where to save\n",
    )
    p.add_argument("search", nargs="*", help="only download stickers matching all of these words")
    p.add_argument("-l", "--list", action="store_true", help="show matches, download nothing")
    p.add_argument("-o", "--output", type=Path, default=Path("."),
                   help="where to save (default: current folder)")
    p.add_argument("-j", "-w", "--workers", type=int, default=DEFAULT_WORKERS,
                   help=f"parallel downloads (default {DEFAULT_WORKERS})")
    p.add_argument("--raw", action="store_true",
                   help="raw game files from the image tracker repo (about 1,600, not all stickers)")
    p.add_argument("--limit", type=int, help=argparse.SUPPRESS)
    return p.parse_args(argv)


def run(args: argparse.Namespace) -> int:
    client = Http()
    try:
        root = args.output / (REPO_DIR_NAME if args.raw else API_DIR_NAME)
        state_dir = root / STATE_DIR_NAME
        print("CS2 Sticker Downloader")
        if args.raw:
            print("Listing image tracker files...")
            tasks = plan_repo(list_repo_pngs(client), root)
        else:
            stickers, status = fetch_sticker_list(client, state_dir)
            print(f"Sticker list: {len(stickers)} stickers - {status}")
            tasks = plan_api(stickers, root)

        if args.search:
            tasks = filter_tasks(tasks, args.search)
            print(f"{len(tasks)} match: {' '.join(args.search)}")
            if not tasks:
                print("Nothing matched. Try fewer words.")
                return 1
        if args.list:
            print_listing(tasks, root)
            return 0
        tasks = tasks[: args.limit] if args.limit else tasks

        manifest_path = state_dir / "manifest.json"
        manifest = load_json(manifest_path, {})
        print(f"Saving to: {root.resolve()}")
        try:
            stats = run_downloads(client, tasks, root, manifest, args.workers)
        finally:
            state_dir.mkdir(parents=True, exist_ok=True)
            write_atomic(manifest_path, json.dumps(manifest, separators=(",", ":"), sort_keys=True).encode())

        if not stats.downloaded and not stats.failed:
            print(f"Up to date: all {stats.skipped} stickers already downloaded.")
        else:
            mb = stats.bytes / 1048576
            rate = mb / stats.elapsed if stats.elapsed else 0.0
            extra = f", {stats.updated} updated" if stats.updated else ""
            print(f"Done: {stats.downloaded} downloaded{extra}, {stats.skipped} already had, "
                  f"{len(stats.failed)} failed - {mb:.0f} MB in {stats.elapsed:.1f}s ({rate:.1f} MB/s)")
        if stats.failed:
            print("Some downloads failed. Run again to retry them.")
            return 1
        return 0
    finally:
        client.close()


def main(argv: list | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    double_clicked = launched_by_double_click(argv)
    args = parse_args(argv)
    try:
        code = run(args)
    except KeyboardInterrupt:
        print("Stopped. Run again to resume where you left off.")
        code = 130
    except ssl.SSLCertVerificationError as e:
        print(f"\nError: {e}\nOn macOS, run 'Install Certificates.command' in your Python folder.")
        code = 1
    except (OSError, http.client.HTTPException, HttpError, RuntimeError, ValueError) as e:
        print(f"\nError: {e}")
        code = 1
    if double_clicked:
        folder = (args.output / (REPO_DIR_NAME if args.raw else API_DIR_NAME)).resolve()
        if code == 0 and folder.is_dir():
            os.startfile(folder)  # type: ignore[attr-defined]
        input("\nPress Enter to close...")
    return code


if __name__ == "__main__":
    sys.exit(main())
