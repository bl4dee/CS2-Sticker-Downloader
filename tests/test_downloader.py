"""Tests for cs2_stickers_downloader.

Offline by default: a local threaded HTTP server stands in for GitHub and the
Steam CDN. Set CS2_LIVE=1 to also validate the real CSGO-API sticker list.

    pip install pytest
    pytest -q
"""
from __future__ import annotations

import gzip
import io
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PureWindowsPath

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import cs2_stickers_downloader as dl  # noqa: E402

PNG = dl.PNG_SIGNATURE + b"\x00" * 200

# Helpers

WIN_FORBIDDEN = set('<>:"/\\|?*') | {chr(i) for i in range(32)}


def assert_windows_valid(rel: Path) -> None:
    """Fail if any part of rel is not a valid Windows name."""
    for part in rel.parts:
        assert part, rel
        assert not (set(part) & WIN_FORBIDDEN), f"forbidden char in {part!r}"
        assert part == part.rstrip(". "), f"trailing dot/space in {part!r}"
        assert part.split(".")[0].upper() not in dl._WINDOWS_RESERVED, f"reserved name {part!r}"
        assert len(part) <= 255
    assert len(PureWindowsPath(*rel.parts).parts) == len(rel.parts)


class Server:
    """Local test server. routes[path] = handler(hit_number, headers) -> (status, headers, body)."""

    def __init__(self):
        self.routes = {}
        self.hits = {}
        self.headers_seen = {}
        self.lock = threading.Lock()
        self.delay = 0.0
        self.active = 0
        self.max_active = 0
        self.connections = 0
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self):
                super().setup()
                with outer.lock:
                    outer.connections += 1

            def log_message(self, *a):
                pass

            def do_GET(self):
                path = self.path.split("?", 1)[0]
                with outer.lock:
                    outer.hits[path] = outer.hits.get(path, 0) + 1
                    n = outer.hits[path]
                    outer.headers_seen[path] = dict(self.headers)
                    outer.active += 1
                    outer.max_active = max(outer.max_active, outer.active)
                try:
                    if outer.delay:
                        time.sleep(outer.delay)
                    handler = outer.routes.get(path)
                    status, headers, body = (404, {}, b"not found") if handler is None else handler(n, self.headers)
                    self.send_response(status)
                    headers = dict(headers)
                    headers.setdefault("Content-Length", str(len(body)))
                    for k, v in headers.items():
                        self.send_header(k, v)
                    self.end_headers()
                    self.wfile.write(body)
                finally:
                    with outer.lock:
                        outer.active -= 1

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def png(self, path, body=PNG):
        self.routes[path] = lambda n, h: (200, {"Content-Type": "image/png"}, body)

    def json(self, path, obj, etag=None):
        body = json.dumps(obj).encode()

        def handler(n, h):
            if etag and h.get("If-None-Match") == etag:
                return 304, {"ETag": etag, "Content-Length": "0"}, b""
            return 200, ({"ETag": etag} if etag else {}), body
        self.routes[path] = handler

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def server():
    s = Server()
    yield s
    s.close()


@pytest.fixture
def client():
    c = dl.Http()
    c.backoff = 0.01  # keep retry tests fast
    yield c
    c.close()


def no_part_files(root: Path) -> bool:
    return not list(root.rglob("*.part"))


def task(url, dest, version=None):
    return dl.Task(url, dest, version or url, "")


# sanitize_component


@pytest.mark.parametrize("raw, expected", [
    # The exact name from issue #1.
    ("Gold ESL Wolf (Foil) | Katowice 2014", "Gold ESL Wolf (Foil) - Katowice 2014"),
    ("s1mple | Cologne 2026", "s1mple - Cologne 2026"),
    ("a|b", "a-b"),
    ('a<b>c:d"e/f\\g?h*i', "a_b_c_d_e_f_g_h_i"),
    ("tab\there\x01", "tab here_"),
    ("trailing dots...", "trailing dots"),
    ("trailing space   ", "trailing space"),
    ("CON", "_CON"),
    ("con.png", "_con.png"),
    ("Com1", "_Com1"),
    ("LPT9.txt", "_LPT9.txt"),
    ("CONSOLE", "CONSOLE"),  # only exact reserved stems are special
    ("", "_"),
    ("...", "_"),
    ("Ünïcödé 龍", "Ünïcödé 龍"),
])
def test_sanitize_component(raw, expected):
    assert dl.sanitize_component(raw) == expected
    assert_windows_valid(Path(dl.sanitize_component(raw)))


def test_sanitize_spaces_and_length():
    assert dl.sanitize_component("2014 EMS One Katowice", spaces="_") == "2014_EMS_One_Katowice"
    assert len(dl.sanitize_component("x" * 500)) == dl.MAX_COMPONENT_LEN
    # Truncation must not leave a trailing dot/space behind.
    assert dl.sanitize_component("a" * (dl.MAX_COMPONENT_LEN - 1) + " b") == "a" * (dl.MAX_COMPONENT_LEN - 1)


# plan_api / filtering


def sticker(name, image="http://x/img.png", **kw):
    d = {"id": kw.pop("id", f"sticker-{abs(hash(name)) % 10**6}"), "name": name, "image": image,
         "crates": [], "type": "Other"}
    d.update(kw)
    return d


def test_issue_1_sticker_gets_valid_tournament_path(tmp_path):
    s = sticker("Sticker | Gold ESL Wolf (Foil) | Katowice 2014",
                tournament={"id": 3, "name": "2014 EMS One Katowice"}, type="Event")
    [t] = dl.plan_api([s], tmp_path)
    assert t.dest == tmp_path / "tournaments" / "2014_EMS_One_Katowice" / "Gold ESL Wolf (Foil) - Katowice 2014.png"
    assert_windows_valid(t.dest.relative_to(tmp_path))


def test_folder_rules(tmp_path):
    entries = [
        sticker("Sticker | A", tournament={"id": 1, "name": "IEM Cologne 2026"}),
        sticker("Sticker | B", tournament_event="Paris 2023"),  # old schema
        sticker("Sticker | C", crates=[{"name": "MLG Columbus 2016 Challengers (Holo/Foil)"}]),
        sticker("Sticker | D", type="Team"),
        sticker("Sticker | E", type=None),
        sticker("Sticker | F", image=None),  # no image -> skipped
    ]
    got = [t.dest.relative_to(tmp_path).as_posix() for t in dl.plan_api(entries, tmp_path)]
    assert got == [
        "tournaments/IEM_Cologne_2026/A.png",
        "tournaments/Paris_2023/B.png",
        "collections/MLG_Columbus_2016_Challengers_(Holo_Foil)/C.png",
        "types/team/D.png",
        "unknown/E.png",
    ]


def test_case_insensitive_collisions_are_disambiguated_order_independently(tmp_path):
    a = sticker("Sticker | Mirage (Gold)", def_index="100")
    b = sticker("Sticker | mirage (gold)", def_index="200")
    c = sticker("Sticker | Unique", def_index="300")
    fwd = {t.dest.name for t in dl.plan_api([a, b, c], tmp_path)}
    rev = {t.dest.name for t in dl.plan_api([c, b, a], tmp_path)}
    assert fwd == rev == {"Mirage (Gold) [100].png", "mirage (gold) [200].png", "Unique.png"}


def test_search_matches_all_words_across_fields(tmp_path):
    entries = [
        sticker("Sticker | s1mple (Gold) | Cologne 2026", tournament={"name": "IEM Cologne 2026"},
                rarity={"name": "Extraordinary"}),
        sticker("Sticker | s1mple | Paris 2023", tournament={"name": "BLAST.tv Paris 2023"}),
        sticker("Sticker | Howl", crates=[{"name": "Community Sticker Capsule 1"}]),
    ]
    tasks = dl.plan_api(entries, tmp_path)
    names = lambda ws: [t.dest.stem for t in dl.filter_tasks(tasks, ws)]  # noqa: E731
    assert names(["S1MPLE"]) == ["s1mple (Gold) - Cologne 2026", "s1mple - Paris 2023"]
    assert names(["s1mple", "gold"]) == ["s1mple (Gold) - Cologne 2026"]
    assert names(["extraordinary"]) == ["s1mple (Gold) - Cologne 2026"]  # rarity
    assert names(["community", "capsule"]) == ["Howl"]  # capsule name
    assert names(["blast.tv"]) == ["s1mple - Paris 2023"]  # event name
    assert names(["nope"]) == []


# Raw (tracker repo) method


def test_plan_repo_quotes_urls_and_filters(tmp_path):
    tasks = dl.plan_repo([("cologne2026/a b.png", "s1"), ("x/readme.md", "s2"), ("top.PNG", "s3")], tmp_path)
    assert [t.url for t in tasks] == [f"{dl.RAW_BASE_URL}/cologne2026/a%20b.png", f"{dl.RAW_BASE_URL}/top.PNG"]
    assert tasks[0].dest == tmp_path / "cologne2026" / "a b.png"
    assert tasks[0].version == "s1"  # git blob sha: changes when the image changes


def test_list_repo_pngs_single_request(server, client, monkeypatch):
    monkeypatch.setattr(dl, "TREES_API", server.url + "/trees")
    server.json(f"/trees/{dl.TRACKER_BRANCH}:{dl.STICKERS_PATH}", {"sha": "root", "truncated": False, "tree": [
        {"path": "d", "type": "tree"}, {"path": "d/a.png", "type": "blob", "sha": "A"},
        {"path": "b.png", "type": "blob", "sha": "B"}]})
    assert dl.list_repo_pngs(client) == [("d/a.png", "A"), ("b.png", "B")]
    assert sum(server.hits.values()) == 1


def test_list_repo_pngs_truncated_fallback(server, client, monkeypatch):
    monkeypatch.setattr(dl, "TREES_API", server.url + "/trees")
    server.json(f"/trees/{dl.TRACKER_BRANCH}:{dl.STICKERS_PATH}", {"sha": "R", "truncated": True, "tree": []})
    server.json("/trees/R", {"sha": "R", "tree": [
        {"path": "top.png", "type": "blob", "sha": "1"}, {"path": "sub", "type": "tree", "sha": "S"}]})
    server.json("/trees/S", {"sha": "S", "truncated": False, "tree": [{"path": "x.png", "type": "blob", "sha": "2"}]})
    assert sorted(dl.list_repo_pngs(client)) == [("sub/x.png", "2"), ("top.png", "1")]


def test_github_rate_limit_message(server, client):
    server.routes["/limited"] = lambda n, h: (403, {"X-RateLimit-Remaining": "0",
                                                     "X-RateLimit-Reset": str(int(time.time()) + 600)}, b"{}")
    with pytest.raises(RuntimeError, match="GITHUB_TOKEN"):
        dl.github_api_get(client, server.url + "/limited")


def test_token_only_sent_to_github_api(server, client, monkeypatch, tmp_path):
    monkeypatch.setenv("GITHUB_TOKEN", "secret123")
    server.routes["/api"] = lambda n, h: (200, {}, b"{}")
    server.png("/img.png")
    dl.github_api_get(client, server.url + "/api")
    dl.run_downloads(client, [task(server.url + "/img.png", tmp_path / "i.png")], tmp_path, {})
    assert server.headers_seen["/api"].get("Authorization") == "Bearer secret123"
    assert "Authorization" not in server.headers_seen["/img.png"]


# HTTP client


def test_keep_alive_reuses_connections(server, client, tmp_path):
    for i in range(200):
        server.png(f"/{i}.png")
    tasks = [task(f"{server.url}/{i}.png", tmp_path / f"{i}.png") for i in range(200)]
    stats = dl.run_downloads(client, tasks, tmp_path, {}, workers=8)
    assert stats.downloaded == 200
    assert server.connections <= 8, f"{server.connections} TCP connections for 200 files"


def test_gzip_bodies_are_decoded(server, client):
    payload = json.dumps({"ok": True}).encode()
    server.routes["/gz"] = lambda n, h: (200, {"Content-Encoding": "gzip"}, gzip.compress(payload))
    assert client.get(server.url + "/gz", {"Accept-Encoding": "gzip"}).body == payload


def test_redirects_followed_and_auth_dropped_cross_host(server, client):
    other = Server()
    try:
        other.png("/final.png")
        server.routes["/r1"] = lambda n, h: (302, {"Location": "/r2"}, b"")
        server.routes["/r2"] = lambda n, h: (301, {"Location": other.url + "/final.png"}, b"")
        resp = client.get(server.url + "/r1", {"Authorization": "Bearer x"})
        assert resp.status == 200 and resp.body == PNG and resp.url == other.url + "/final.png"
        assert server.headers_seen["/r2"].get("Authorization") == "Bearer x"  # same host keeps it
        assert "Authorization" not in other.headers_seen["/final.png"]  # other host never sees it
    finally:
        other.close()


def test_retry_after_is_honoured(server, client):
    server.routes["/slow"] = lambda n, h: (429, {"Retry-After": "1"}, b"") if n == 1 else (200, {}, PNG)
    t0 = time.monotonic()
    assert client.get(server.url + "/slow").status == 200
    assert time.monotonic() - t0 >= 0.9


# Download engine


def test_downloads_skip_existing_and_report(server, client, tmp_path):
    for i in range(5):
        server.png(f"/{i}.png")
    tasks = [task(f"{server.url}/{i}.png", tmp_path / "sub" / f"{i}.png") for i in range(5)]
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "0.png").write_bytes(PNG)
    stats = dl.run_downloads(client, tasks, tmp_path, {})
    assert (stats.downloaded, stats.skipped, stats.failed) == (4, 1, [])
    assert server.hits.get("/0.png") is None
    assert all((tmp_path / "sub" / f"{i}.png").read_bytes() == PNG for i in range(5))
    assert stats.bytes == 4 * len(PNG)


def test_404_fails_cleanly_without_leftovers(server, client, tmp_path):
    stats = dl.run_downloads(client, [task(server.url + "/missing.png", tmp_path / "m.png")], tmp_path, {})
    assert len(stats.failed) == 1 and "404" in stats.failed[0][1]
    assert not (tmp_path / "m.png").exists() and no_part_files(tmp_path)
    assert server.hits["/missing.png"] == 1  # 404 is not retried


def test_transient_503_is_retried(server, client, tmp_path):
    server.routes["/flaky.png"] = lambda n, h: (503, {}, b"busy") if n < 3 else (200, {}, PNG)
    stats = dl.run_downloads(client, [task(server.url + "/flaky.png", tmp_path / "f.png")], tmp_path, {})
    assert stats.ok and (tmp_path / "f.png").read_bytes() == PNG
    assert server.hits["/flaky.png"] == 3


def test_persistent_5xx_gives_up(server, client, tmp_path):
    server.routes["/down.png"] = lambda n, h: (502, {}, b"")
    stats = dl.run_downloads(client, [task(server.url + "/down.png", tmp_path / "d.png")], tmp_path, {})
    assert "502" in stats.failed[0][1] and server.hits["/down.png"] == dl.ATTEMPTS


# Server promises more bytes than it sends, then drops the connection.
TRUNCATED = (200, {"Content-Length": str(len(PNG) + 50), "Connection": "close"}, PNG)


def test_truncated_body_retried_then_succeeds(server, client, tmp_path):
    server.routes["/t.png"] = lambda n, h: TRUNCATED if n == 1 else (200, {}, PNG)
    stats = dl.run_downloads(client, [task(server.url + "/t.png", tmp_path / "t.png")], tmp_path, {})
    assert stats.ok and (tmp_path / "t.png").read_bytes() == PNG
    assert server.hits["/t.png"] == 2


def test_persistently_truncated_never_leaves_partial_file(server, client, tmp_path):
    server.routes["/t.png"] = lambda n, h: TRUNCATED
    stats = dl.run_downloads(client, [task(server.url + "/t.png", tmp_path / "t.png")], tmp_path, {})
    assert len(stats.failed) == 1
    assert not (tmp_path / "t.png").exists() and no_part_files(tmp_path)


def test_non_png_response_rejected(server, client, tmp_path):
    server.routes["/html.png"] = lambda n, h: (200, {"Content-Type": "text/html"}, b"<html>error</html>")
    stats = dl.run_downloads(client, [task(server.url + "/html.png", tmp_path / "h.png")], tmp_path, {})
    assert "not return a PNG" in stats.failed[0][1]
    assert not (tmp_path / "h.png").exists()


def test_rerun_resumes_only_missing(server, client, tmp_path):
    server.png("/ok.png")
    server.routes["/later.png"] = lambda n, h: (404, {}, b"") if n == 1 else (200, {}, PNG)
    tasks = [task(server.url + "/ok.png", tmp_path / "ok.png"), task(server.url + "/later.png", tmp_path / "later.png")]
    manifest: dict = {}
    first = dl.run_downloads(client, tasks, tmp_path, manifest)
    assert (first.downloaded, len(first.failed)) == (1, 1)
    assert set(manifest) == {"ok.png"}  # failures are not recorded
    second = dl.run_downloads(client, tasks, tmp_path, manifest)
    assert (second.downloaded, second.skipped, len(second.failed)) == (1, 1, 0)
    assert server.hits["/ok.png"] == 1


def test_changed_upstream_image_is_redownloaded(server, client, tmp_path):
    server.png("/a.png")
    manifest: dict = {}
    dl.run_downloads(client, [task(server.url + "/a.png", tmp_path / "a.png", "v1")], tmp_path, manifest)
    again = dl.run_downloads(client, [task(server.url + "/a.png", tmp_path / "a.png", "v1")], tmp_path, manifest)
    assert (again.downloaded, again.skipped) == (0, 1)
    changed = dl.run_downloads(client, [task(server.url + "/a.png", tmp_path / "a.png", "v2")], tmp_path, manifest)
    assert (changed.downloaded, changed.updated) == (1, 1) and manifest["a.png"] == "v2"


def test_files_from_older_versions_are_adopted_not_redownloaded(server, client, tmp_path):
    (tmp_path / "old.png").write_bytes(PNG)
    manifest: dict = {}
    stats = dl.run_downloads(client, [task(server.url + "/old.png", tmp_path / "old.png", "v9")], tmp_path, manifest)
    assert stats.skipped == 1 and manifest == {"old.png": "v9"} and "/old.png" not in server.hits


def test_cancel_stops_new_requests(server, client):
    server.png("/x.png")
    client.stop.set()
    with pytest.raises(dl.Cancelled):
        client.get(server.url + "/x.png")
    assert "/x.png" not in server.hits


def test_cancel_interrupts_retry_backoff(server, client):
    client.backoff = 30  # would sleep 30s+ without cancellation
    server.routes["/busy"] = lambda n, h: (503, {}, b"")
    threading.Timer(0.3, client.stop.set).start()
    t0 = time.monotonic()
    with pytest.raises(dl.Cancelled):
        client.get(server.url + "/busy")
    assert time.monotonic() - t0 < 5


def test_downloads_run_in_parallel(server, client, tmp_path):
    n, delay = 64, 0.1
    server.delay = delay
    for i in range(n):
        server.png(f"/{i}.png")
    tasks = [task(f"{server.url}/{i}.png", tmp_path / f"{i}.png") for i in range(n)]
    t0 = time.monotonic()
    stats = dl.run_downloads(client, tasks, tmp_path, {}, workers=16)
    elapsed = time.monotonic() - t0
    assert stats.downloaded == n
    assert server.max_active >= 8, server.max_active
    assert elapsed < n * delay / 4, f"{elapsed:.2f}s is not parallel (serial would be {n * delay:.1f}s)"


def test_progress_line_renders_on_tty():
    class Tty(io.StringIO):
        def isatty(self):
            return True
    out = Tty()
    p = dl.Progress(4, out)
    p.advance(1048576)
    p.render(force=True)
    p.message("  [FAIL] x")
    p.close()
    text = out.getvalue()
    assert "1/4" in text and "25%" in text and "[FAIL] x" in text and text.endswith("\n")


# Sticker list caching


def test_sticker_list_etag_and_offline_fallback(server, client, tmp_path, monkeypatch):
    entries = [sticker("Sticker | A")]
    server.json("/stickers.json", entries, etag='"v1"')
    monkeypatch.setattr(dl, "STICKERS_API_URL", server.url + "/stickers.json")
    data, status = dl.fetch_sticker_list(client, tmp_path)
    assert data == entries and status == "downloaded latest list"
    data, status = dl.fetch_sticker_list(client, tmp_path)
    assert data == entries and "no changes" in status
    assert server.headers_seen["/stickers.json"].get("If-None-Match") == '"v1"'
    monkeypatch.setattr(dl, "STICKERS_API_URL", "http://127.0.0.1:1/stickers.json")  # nothing listens
    data, status = dl.fetch_sticker_list(client, tmp_path)
    assert data == entries and status.startswith("offline")


# CLI end to end


@pytest.fixture
def api(server, monkeypatch):
    entries = [
        sticker("Sticker | Gold ESL Wolf (Foil) | Katowice 2014", image=server.url + "/1.png",
                tournament={"id": 3, "name": "2014 EMS One Katowice"}),
        sticker("Sticker | s1mple | Cologne 2026", image=server.url + "/2.png",
                tournament={"id": 30, "name": "IEM Cologne 2026"}),
    ]
    server.json("/stickers.json", entries, etag='"e1"')
    server.png("/1.png")
    server.png("/2.png")
    monkeypatch.setattr(dl, "STICKERS_API_URL", server.url + "/stickers.json")
    return server


def test_cli_no_arguments_downloads_everything(api, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert dl.main([]) == 0
    root = tmp_path / dl.API_DIR_NAME
    files = sorted(p.relative_to(root).as_posix() for p in root.rglob("*.png"))
    assert files == ["tournaments/2014_EMS_One_Katowice/Gold ESL Wolf (Foil) - Katowice 2014.png",
                     "tournaments/IEM_Cologne_2026/s1mple - Cologne 2026.png"]
    # Second run: one conditional request, nothing downloaded.
    before = dict(api.hits)
    assert dl.main([]) == 0
    assert api.hits["/1.png"] == before["/1.png"] and api.hits["/2.png"] == before["/2.png"]
    assert "Up to date: all 2 stickers" in capsys.readouterr().out


def test_cli_search_downloads_only_matches(api, tmp_path):
    assert dl.main(["s1mple", "-o", str(tmp_path)]) == 0
    assert [p.name for p in tmp_path.rglob("*.png")] == ["s1mple - Cologne 2026.png"]
    assert "/1.png" not in api.hits


def test_cli_list_downloads_nothing(api, tmp_path, capsys):
    assert dl.main(["--list", "katowice", "-o", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "tournaments/2014_EMS_One_Katowice" in out and "1 sticker in 1 folder." in out
    assert not list(tmp_path.rglob("*.png"))


def test_cli_no_match(api, tmp_path, capsys):
    assert dl.main(["zzzz", "-o", str(tmp_path)]) == 1
    assert "Nothing matched" in capsys.readouterr().out


def test_cli_exit_code_reflects_failures(server, tmp_path, monkeypatch):
    server.json("/stickers.json", [sticker("Sticker | gone", image=server.url + "/gone.png")])
    monkeypatch.setattr(dl, "STICKERS_API_URL", server.url + "/stickers.json")
    assert dl.main(["-o", str(tmp_path)]) == 1


def test_cli_network_error_is_friendly(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(dl, "STICKERS_API_URL", "http://127.0.0.1:1/stickers.json")
    monkeypatch.setattr(dl, "ATTEMPTS", 1)
    assert dl.main(["-o", str(tmp_path)]) == 1
    assert "Error:" in capsys.readouterr().out


def test_cli_raw_method(server, tmp_path, monkeypatch):
    monkeypatch.setattr(dl, "TREES_API", server.url + "/trees")
    monkeypatch.setattr(dl, "RAW_BASE_URL", server.url + "/raw")
    server.json(f"/trees/{dl.TRACKER_BRANCH}:{dl.STICKERS_PATH}", {"sha": "r", "truncated": False, "tree": [
        {"path": "ev/a.png", "type": "blob", "sha": "1"}, {"path": "b.png", "type": "blob", "sha": "2"}]})
    server.png("/raw/ev/a.png")
    server.png("/raw/b.png")
    assert dl.main(["--raw", "-o", str(tmp_path)]) == 0
    assert sorted(p.name for p in (tmp_path / dl.REPO_DIR_NAME).rglob("*.png")) == ["a.png", "b.png"]


def test_double_click_detection(monkeypatch):
    class Tty:
        def isatty(self):
            return True
    monkeypatch.setattr(dl.sys, "stdin", Tty())
    for var in ("PROMPT", "WT_SESSION", "TERM_PROGRAM", "PYCHARM_HOSTED", "VSCODE_PID"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(dl.os, "name", "nt")
    try:
        explorer = dl.launched_by_double_click([])
        with_args = dl.launched_by_double_click(["s1mple"])
        monkeypatch.setenv("PROMPT", "$P$G")  # cmd.exe sets this
        from_cmd = dl.launched_by_double_click([])
    finally:
        monkeypatch.undo()
    assert (explorer, with_args, from_cmd) == (True, False, False)
    if os.name != "nt":
        assert dl.launched_by_double_click([]) is False


# Live data (set CS2_LIVE=1)


@pytest.mark.skipif(not os.environ.get("CS2_LIVE"), reason="set CS2_LIVE=1 to hit the real API")
def test_live_api_paths_are_windows_valid_and_unique(tmp_path):
    client = dl.Http()
    data, _ = dl.fetch_sticker_list(client, tmp_path / "state")
    tasks = dl.plan_api(data, tmp_path)
    assert len(tasks) == sum(1 for s in data if s.get("image")) > 10000
    rels = [t.dest.relative_to(tmp_path) for t in tasks]
    for rel in rels:
        assert_windows_valid(rel)
    keys = [str(r).casefold() for r in rels]
    assert len(keys) == len(set(keys)), "two stickers map to the same file"
