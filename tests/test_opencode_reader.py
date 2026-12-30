# SPDX-License-Identifier: FSL-1.1-MIT
"""The reader of opencode's history against a real HTTP server with opencode's answers."""
import asyncio
import importlib.util
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from mnemostroma.integration import opencode_reader as module
from mnemostroma.integration.opencode_reader import OpencodeReader, ServerGone, Unreadable


class Opencode:
    """Conversations as the server of opencode 2.6.7 shows them (pages of three)."""

    def __init__(self, folder):
        self.sessions, self.messages, self.active, self.requests = {}, {}, {}, []
        self.clock = int(time.time() * 1000) + 1000
        self.broken = None
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                outer.requests.append((self.path, self.headers.get("Authorization")))
                code, body = outer.answer(self.path)
                data = json.dumps(body).encode()
                self.send_response(code)
                if code == 302:
                    self.send_header("Location", outer.elsewhere)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        self.file = folder / "service.json"
        self.register()

    def register(self, **changes):
        self.file.write_text(json.dumps({"url": self.url, "password": "pass-word", "pid": 1, **changes}))
        self.file.chmod(0o600)

    def answer(self, path):
        if self.broken:
            return self.broken
        url, size = urlsplit(path), 3
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        start = int(query.get("cursor", 0))
        if url.path == "/api/session/active":
            return 200, {"data": self.active}
        if url.path == "/api/session":
            rows = sorted(self.sessions.values(), key=lambda s: -s["time"]["updated"])
        elif url.path.endswith("/message"):
            rows = self.messages[url.path.split("/")[3]]
            rows = rows[::-1] if query.get("order") == "desc" or "cursor" in query else rows
        else:
            session = self.sessions.get(url.path.split("/")[3])
            return (200, {"data": session}) if session else (404, {"error": "no such session"})
        cursor = {"next": str(start + size)} if start + size < len(rows) else {}
        return 200, {"data": rows[start:start + size], "cursor": cursor}

    def tick(self):
        self.clock += 10
        return self.clock

    def session(self, sid, folder="/work/app", **extra):
        now = self.tick()
        self.sessions[sid] = {"id": sid, "projectID": "prj", "location": {"directory": folder},
                              "time": {"created": now, "updated": now}, **extra}
        self.messages[sid] = []

    def add(self, sid, kind, text=None, parts=()):
        now, n = self.tick(), len(self.messages[sid])
        message = {"id": f"m{n}", "type": kind, "time": {"created": now}}
        if text is not None:
            message["text"] = text
        if kind == "assistant":
            message["content"] = [{"type": "text", "text": p} if isinstance(p, str) else p for p in parts]
        self.messages[sid].append(message)
        self.sessions[sid]["time"].update(updated=now, busy=now)

    def idle(self, sid):
        now = self.tick()
        self.sessions[sid]["time"].update(updated=now, idle=now)

    def exchange(self, sid, question, *answer):
        self.add(sid, "user", question)
        self.add(sid, "assistant", parts=answer)
        self.idle(sid)


@pytest.fixture
def opencode(tmp_path):
    server = Opencode(tmp_path)
    yield server
    server.http.shutdown()


@pytest.fixture
def memory(monkeypatch):
    """Stands for the observer: what was stored, and a switch to make it fail."""
    class Memory(dict):
        calls, fails = 0, ()

        async def observe(self, key, text, **fields):
            self.calls += 1
            if self.fails == "all" or key in self.fails:
                raise OSError("disk full")
            self[key] = (text, fields)
    monkeypatch.setattr(module, "_INTERVAL_SEC", 0)  # no pause before the next attempt
    return Memory()


@pytest.fixture
def reader(opencode, memory, tmp_path):
    def make(**options):
        return OpencodeReader(memory.observe, tmp_path / "mark.json", registration=opencode.file, **options)
    return make


def texts(memory):
    return {key: text for key, (text, _) in memory.items()}


async def test_one_record_per_line_of_the_user(opencode, memory, reader):
    r = reader()
    opencode.session("s1")
    opencode.add("s1", "user", "read the file")
    asked = opencode.clock
    opencode.add("s1", "assistant", parts=["I look ", {"type": "tool", "name": "shell", "state": {"output": "SECRET"}},
                                           {"type": "reasoning", "text": "THINKING"}])
    opencode.add("s1", "synthetic", "<background-result>")
    opencode.add("s1", "assistant", parts=["Done."])
    opencode.add("s1", "user", "sent while it was answering")
    opencode.add("s1", "assistant", parts=[])
    opencode.idle("s1")

    await r.read_new()

    assert texts(memory) == {
        "opencode-s1-m0": "[user]\nread the file\n[assistant]\nI look\n\nDone.",
        "opencode-s1-m4": "[user]\nsent while it was answering",
    }
    assert memory["opencode-s1-m0"][1] == {"project_id": "prj", "observed_at": asked / 1000}
    assert r.status()["recorded"] == 2 and r.status()["behind"] == 0


async def test_nothing_is_stored_twice_and_nothing_is_reread(opencode, memory, reader):
    r = reader()
    for n in range(5):
        opencode.session(f"s{n}")
        opencode.exchange(f"s{n}", f"question {n}", "answer")
    await r.read_new()
    assert memory.calls == 5

    opencode.requests.clear()
    await r.read_new()
    await reader().read_new()  # after a restart too
    assert memory.calls == 5
    assert not [p for p, _ in opencode.requests if "/message" in p]

    opencode.exchange("s0", "one more", "answer")
    await r.read_new()
    assert memory.calls == 6 and "opencode-s0-m2" in memory


async def test_an_exchange_that_grew_replaces_its_record(opencode, memory, reader):
    r = reader()
    opencode.session("s1")
    opencode.exchange("s1", "start the helper", "started")
    await r.read_new()
    opencode.add("s1", "synthetic", "<background-result>")
    opencode.add("s1", "assistant", parts=["the helper is ready"])
    opencode.idle("s1")
    await r.read_new()
    assert texts(memory) == {"opencode-s1-m0": "[user]\nstart the helper\n[assistant]\nstarted\n\nthe helper is ready"}


async def test_what_happened_while_the_daemon_was_off_is_caught_up(opencode, memory, reader):
    reader()  # first start sets the mark
    opencode.session("s1")
    for n in range(12):  # several pages of history
        opencode.exchange("s1", f"question {n}", "answer")
    await reader().read_new()
    assert len(memory) == 12


async def test_history_older_than_the_first_start_is_not_loaded(opencode, memory, reader):
    opencode.clock -= 3_600_000
    opencode.session("s1")
    opencode.exchange("s1", "long ago", "answer")
    r = reader()
    opencode.clock += 3_700_000
    opencode.add("s1", "user", "now")  # on one page with the old exchange
    opencode.idle("s1")
    await r.read_new()
    assert list(texts(memory).values()) == ["[user]\nnow"]


async def test_a_long_answer_is_waited_for_and_not_forgotten(opencode, memory, reader):
    r = reader()
    opencode.session("long")
    opencode.add("long", "user", "a task for two hours")
    opencode.active["long"] = {"type": "running"}
    await r.read_new()
    assert not memory and r.status()["behind"] == 1

    for n in range(5):  # others finish meanwhile and push it off the first page
        opencode.session(f"s{n}")
        opencode.exchange(f"s{n}", "quick", "answer")
    await r.read_new()
    assert len(memory) == 5

    opencode.active.clear()
    opencode.add("long", "assistant", parts=["finished"])
    opencode.idle("long")
    await r.read_new()
    assert texts(memory)["opencode-long-m0"].endswith("finished") and r.status()["behind"] == 0


async def test_a_conversation_of_a_killed_server_is_stored_after_a_while(opencode, memory, reader, monkeypatch):
    r = reader()
    opencode.session("s1")
    opencode.add("s1", "user", "the server dies now")
    await r.read_new()
    assert not memory
    monkeypatch.setattr(module, "_ABANDONED_MS", -60_000)
    opencode.active["s1"] = {"type": "running"}  # silent for long, but alive
    await r.read_new()
    assert not memory
    opencode.active.clear()
    await r.read_new()
    assert texts(memory) == {"opencode-s1-m0": "[user]\nthe server dies now"}


async def test_helpers_and_excluded_folders_are_not_stored(opencode, memory, reader):
    r = reader(exclude=["/work/robots"])
    for sid, folder, extra in [("child", "/work/app", {"parentID": "s1"}), ("robot", "/work/robots/a", {}),
                               ("similar", "/work/robots2", {})]:
        opencode.session(sid, folder, **extra)
        opencode.exchange(sid, "a task", "answer")
    await r.read_new()
    assert list(memory) == ["opencode-similar-m0"]


async def test_a_full_disk_loses_nothing(opencode, memory, reader):
    r = reader()
    for n in range(3):
        opencode.session(f"s{n}")
        opencode.exchange(f"s{n}", f"question {n}", "answer")
    memory.fails = "all"
    for _ in range(6):
        await r.read_new()
    assert not memory and r.status()["failed"] == 0 and r.status()["behind"] == 3
    memory.fails = ()
    await reader().read_new()
    assert len(memory) == 3


async def test_one_bad_exchange_does_not_stop_the_others(opencode, memory, reader):
    r = reader()
    memory.fails = {"opencode-bad-m0"}
    opencode.session("bad")
    opencode.exchange("bad", "poison", "answer")
    opencode.exchange("bad", "after the poison", "answer")
    for n in range(4):
        opencode.session(f"s{n}")
        opencode.exchange(f"s{n}", "fine", "answer")
        await r.read_new()
    assert "opencode-bad-m2" in memory and len(memory) == 5
    assert r.status()["failed"] == 1 and r.status()["behind"] == 0


@pytest.mark.parametrize("change", [
    {"url": "http://evil.example:80"}, {"url": "https://127.0.0.1:1"}, {"url": "http://x@127.0.0.1:1"}, {"url": 5},
])
async def test_the_password_stays_on_this_computer(opencode, memory, reader, change):
    opencode.register(**change)
    with pytest.raises(ServerGone):
        await reader().read_new()
    assert not opencode.requests


async def test_a_registration_open_to_others_is_not_used(opencode, reader):
    opencode.file.chmod(0o644)
    with pytest.raises(ServerGone):
        await reader().read_new()
    assert not opencode.requests


async def test_neither_a_proxy_nor_a_redirect_gets_the_password(opencode, reader, monkeypatch, tmp_path):
    (tmp_path / "other").mkdir()
    other = Opencode(tmp_path / "other")
    monkeypatch.setenv("HTTP_PROXY", other.url)
    monkeypatch.setenv("http_proxy", other.url)
    spec = importlib.util.spec_from_file_location("reader_with_proxy", module.__file__)
    fresh = importlib.util.module_from_spec(spec)  # proxies are looked up on import
    monkeypatch.setitem(sys.modules, spec.name, fresh)
    spec.loader.exec_module(fresh)
    await fresh.Server.registered(opencode.file).get("/api/session/active")
    assert opencode.requests and not other.requests

    opencode.elsewhere, opencode.broken = other.url, (302, {})
    with pytest.raises(Unreadable):
        await reader().read_new()
    assert not other.requests
    other.http.shutdown()


async def test_an_unknown_answer_moves_nothing_and_is_visible(opencode, memory, reader, caplog):
    r = reader()
    opencode.session("s1")
    opencode.exchange("s1", "question", "answer")
    for broken in [(500, {}), (200, []), (200, {"data": [{"id": "s1"}]}), (200, {"items": []})]:
        opencode.broken = broken
        with pytest.raises(Unreadable):
            await r.read_new()
    opencode.broken = None
    odd = opencode.messages["s1"][1].pop("type")  # one conversation of an unknown form
    opencode.session("s2")
    opencode.exchange("s2", "other", "answer")
    with pytest.raises(Unreadable):
        await r.read_new()
    assert list(memory) == ["opencode-s2-m0"]
    opencode.messages["s1"][1]["type"] = odd
    await r.read_new()
    assert len(memory) == 2


async def test_the_words_and_the_password_do_not_get_into_the_log(opencode, memory, reader, caplog):
    caplog.set_level("DEBUG")
    r = reader()
    memory.fails = "all"
    opencode.session("s1")
    opencode.exchange("s1", "MARKER question", "MARKER answer")
    await r.read_new()
    opencode.broken = (500, {"error": "MARKER"})
    with pytest.raises(Unreadable) as e:
        await r.read_new()
    assert "MARKER" not in caplog.text + str(e.value) and "pass-word" not in caplog.text


async def test_a_damaged_mark_starts_from_now(opencode, memory, reader, tmp_path, caplog):
    for content in ["{", "[]", '{"since": 1}', '{"since": 1, "scanned_to": 1, "sessions": {"a": 5}, "pending": []}']:
        (tmp_path / "mark.json").write_text(content)
        r = reader()
        await r.read_new()
        assert not memory
    assert (tmp_path / "mark.json").stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("address", ["/message", "/api/session?"])
async def test_pages_that_repeat_do_not_hold_the_reader(opencode, memory, reader, address):
    r = reader()
    opencode.session("s1")
    opencode.exchange("s1", "question", "answer")
    answer = opencode.answer

    def looping(path):
        code, body = answer(path)
        return code, {**body, "cursor": {"next": "0"}} if address in path else body
    opencode.answer = looping
    with pytest.raises(Unreadable):
        await asyncio.wait_for(r.read_new(), 3)
    opencode.answer = answer
    await r.read_new()
    assert len(memory) == 1


async def test_a_history_that_grows_between_pages(opencode, memory, reader):
    r = reader()
    opencode.session("s1")
    opencode.exchange("s1", "first", "a")
    opencode.add("s1", "user", "second")
    for part in ("one", "two", "three"):
        opencode.add("s1", "assistant", parts=[part])
    opencode.idle("s1")
    answer, grown = opencode.answer, []

    def growing(path):
        result = answer(path)
        if "/message" in path and not grown:
            grown.append(1)
            opencode.exchange("s1", "third", "b")
        return result
    opencode.answer = growing
    await r.read_new()
    assert texts(memory)["opencode-s1-m2"] == "[user]\nsecond\n[assistant]\none\n\ntwo\n\nthree"
    await r.read_new()
    assert texts(memory) == {
        "opencode-s1-m0": "[user]\nfirst\n[assistant]\na",
        "opencode-s1-m2": "[user]\nsecond\n[assistant]\none\n\ntwo\n\nthree",
        "opencode-s1-m6": "[user]\nthird\n[assistant]\nb",
    }


async def test_a_clock_set_back_does_not_hide_a_conversation(opencode, memory, reader):
    r = reader()
    opencode.session("s1")
    opencode.clock += 300_000
    opencode.exchange("s1", "before", "a")
    await r.read_new()
    opencode.clock -= 200_000
    opencode.session("s2")
    opencode.exchange("s2", "after", "b")
    await r.read_new()
    assert len(memory) == 2


async def test_one_odd_unfinished_conversation_does_not_block_the_others(opencode, memory, reader):
    r = reader()
    opencode.session("odd")
    opencode.add("odd", "user", "question")
    await r.read_new()
    whole, opencode.sessions["odd"] = opencode.sessions.pop("odd"), {"id": "odd"}
    listed = opencode.answer

    def without_odd(path):
        if path.startswith("/api/session?"):
            session = opencode.sessions.pop("odd")
            try:
                return listed(path)
            finally:
                opencode.sessions["odd"] = session
        return listed(path)
    opencode.answer = without_odd
    opencode.session("s1")
    opencode.exchange("s1", "fine", "answer")
    with pytest.raises(Unreadable):
        await r.read_new()
    assert list(memory) == ["opencode-s1-m0"] and r.status()["behind"] == 1
    opencode.answer, opencode.sessions["odd"] = listed, whole
    opencode.idle("odd")
    await r.read_new()
    assert len(memory) == 2


async def test_a_mark_that_cannot_be_written_stops_nothing(opencode, memory, tmp_path):
    folder = tmp_path / "missing"
    r = OpencodeReader(memory.observe, folder / "mark.json", registration=opencode.file)
    for n in range(3):
        opencode.session(f"s{n}")
        opencode.exchange(f"s{n}", "question", "answer")
    for _ in range(2):
        with pytest.raises(OSError):  # and the tray shows it
            await r.read_new()
    assert len(memory) == memory.calls == 3
    folder.mkdir()
    await r.read_new()
    assert (folder / "mark.json").exists()


async def test_a_history_the_server_cannot_show_does_not_block_the_others(opencode, memory, reader):
    r = reader()
    for sid in ("broken", "s1"):
        opencode.session(sid)
        opencode.exchange(sid, "question", "answer")
    answer = opencode.answer
    opencode.answer = lambda path: (500, {}) if "/broken/message" in path else answer(path)
    with pytest.raises(Unreadable):
        await r.read_new()
    assert list(memory) == ["opencode-s1-m0"] and r.status()["behind"] == 1
    opencode.answer = answer
    await r.read_new()
    assert len(memory) == 2


def test_only_the_daemon_reads_the_history():
    """Another conductor would move the mark of the daemon."""
    import inspect

    from mnemostroma.conductor import Conductor
    from mnemostroma.core import bootstrap
    assert "start_readers()" in inspect.getsource(bootstrap.bootstrap)
    assert "eader" not in inspect.getsource(Conductor.start)


# ── Results of tools ──────────────────────────────────────────────────

LONG = "a line of output, long enough to be kept"


def call(opencode, name, words=LONG, ident="call_1", inside=(), error=None, when=0, **asked):
    """A finished call in the form of opencode 2.6.7."""
    state = {"status": "error" if error else "completed", "input": asked,
             "content": [{"type": "text", "text": words}], "metadata": {"toolCalls": [{"tool": t} for t in inside]}}
    if error:
        state = {"status": "error", "input": asked, "error": {"type": "unknown", "message": error}}
    return {"type": "tool", "id": ident, "name": name, "state": state, "time": {"completed": when or opencode.clock}}


def results(memory):
    return {key: text for key, (text, fields) in memory.items() if fields.get("role") == "tool"}


async def test_a_result_is_a_record_of_its_own(opencode, memory, reader):
    r = reader()
    opencode.session("s1")
    opencode.add("s1", "user", "look")
    opencode.add("s1", "assistant", parts=["I look", call(opencode, "shell", command="date")])
    opencode.add("s1", "assistant", parts=[call(opencode, "webfetch", error="the site does not answer at all", url="u")])
    opencode.add("s1", "assistant", parts=["Done."])
    opencode.idle("s1")
    await r.read_new()
    assert list(memory) == ["opencode-s1-m0/m1-call_1", "opencode-s1-m0/m2-call_1", "opencode-s1-m0"]
    assert list(results(memory).values()) == [
        f'shell {{"command": "date"}}\n\n{LONG}', 'webfetch {"url": "u"}\n\nthe site does not answer at all']
    assert memory["opencode-s1-m0"][0] == "[user]\nlook\n[assistant]\nI look\n\nDone."
    assert r.status()["results"] == 2 and r.status()["recorded"] == 1


async def test_of_files_only_the_names_are_kept(opencode, memory, reader):
    r = reader()
    opencode.session("s1")
    opencode.exchange("s1", "work", call(opencode, "read", path="/a.py"), call(opencode, "edit", path="/b.py"),
                      call(opencode, "read", path="/a.py"), call(opencode, "write", path="/c.py", content="SECRET"),
                      call(opencode, "skill", id="x"), "Done.")
    await r.read_new()
    assert texts(memory) == {"opencode-s1-m0": "[user]\nwork\n[assistant]\nDone.\n\nFiles: /a.py, /b.py, /c.py"}


@pytest.mark.parametrize("part, kept", [
    ({"name": "mnemostroma_ctx_recent"}, False), ({"name": "execute", "inside": ["ctx_semantic"]}, False),
    ({"name": "execute", "inside": ["search", "mnemostroma.content_raw"]}, False),
    ({"name": "execute", "inside": ["gitnexus.impact"]}, True), ({"name": "shell", "words": "short"}, False),
    ({"name": "shell", "when": 1}, False),  # finished before results were recorded at all
])
async def test_which_results_are_kept(opencode, memory, reader, part, kept):
    r = reader()
    opencode.session("s1")
    opencode.exchange("s1", "work", call(opencode, **part), "Done.")
    await r.read_new()
    assert bool(results(memory)) is kept and "opencode-s1-m0" in memory


async def test_an_unfinished_call_is_left_out(opencode, memory, reader):
    r = reader()
    opencode.session("s1")
    running = call(opencode, "shell")
    running["state"]["status"] = "running"
    del running["time"]["completed"]
    opencode.exchange("s1", "work", running, "Done.")
    await r.read_new()
    assert list(memory) == ["opencode-s1-m0"]


async def test_only_a_result_was_added(opencode, memory, reader):
    r = reader()
    opencode.session("s1")
    opencode.exchange("s1", "work", "Done.")
    await r.read_new()
    opencode.add("s1", "assistant", parts=[call(opencode, "shell")])
    opencode.idle("s1")
    await r.read_new()
    assert len(results(memory)) == 1


async def test_a_result_that_is_not_stored_holds_the_mark(opencode, memory, reader):
    r = reader()
    opencode.session("s1")
    opencode.exchange("s1", "work", call(opencode, "shell"), "Done.")
    memory.fails = "all"
    await r.read_new()
    assert not memory and r.status()["behind"] == 1
    memory.fails = ()
    await reader().read_new()  # after a restart as well
    assert len(memory) == 2


async def test_a_helper_gives_results_only(opencode, memory, reader):
    r = reader()
    opencode.session("child", parentID="s1")
    opencode.exchange("child", "a task", call(opencode, "shell"), "answer")
    await r.read_new()
    assert list(memory) == ["opencode-child-m0/m1-call_1"] and r.status()["behind"] == 0


async def test_a_mark_of_an_earlier_release(opencode, memory, reader, tmp_path):
    opencode.session("s1")
    old = call(opencode, "shell", when=int(time.time() * 1000) - 60_000)
    opencode.exchange("s1", "work", old, "Done.")
    (tmp_path / "mark.json").write_text(json.dumps({"since": 1, "scanned_to": 1, "sessions": {}, "pending": []}))
    r = reader()
    await r.read_new()
    assert list(memory) == ["opencode-s1-m0"]
    kept = json.loads((tmp_path / "mark.json").read_text())["results_since"]
    assert abs(kept - time.time() * 1000) < 60_000 and kept > old["time"]["completed"]


async def test_one_result_that_fails_is_tried_again(opencode, memory, reader):
    r = reader()
    opencode.session("s1")
    opencode.exchange("s1", "work", call(opencode, "shell"), "Done.")
    memory.fails = ("opencode-s1-m0/m1-call_1",)
    await r.read_new()
    assert r.status()["behind"] == 1
    memory.fails = ()
    await r.read_new()
    assert len(results(memory)) == 1 and "opencode-s1-m0" in memory and r.status()["behind"] == 0
