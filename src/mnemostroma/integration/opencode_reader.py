# SPDX-License-Identifier: FSL-1.1-MIT
"""Hands finished exchanges of opencode to the Observer.

opencode keeps every conversation, whoever started it and whichever model answered, and
its server lists them, latest changed first. The daemon reads that history; nothing runs
inside opencode and nothing is written to it. The mark of what has been stored moves only
after the Observer has put an exchange on disk, so the history itself is the queue.

"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import stat
import time
import urllib.error
import urllib.request
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

logger = logging.getLogger("mnemostroma.opencode_reader")

_INTERVAL_SEC = 10
_TIMEOUT_SEC = 10
_SESSIONS_PER_PAGE = 50
_MESSAGES_PER_PAGE = 20
# A killed server leaves its conversation busy for ever.
_ABANDONED_MS = 10 * 60 * 1000
# Look this far behind the last pass: a clock set back must not hide new exchanges.
_OVERLAP_MS = 10 * 60 * 1000
_MAX_PAGES = 5000
_FORGET_MS = 90 * 86400 * 1000
_ATTEMPTS = 3
_LONGEST_PAUSE_SEC = 3600
_SHORTEST_RESULT = 20
_LONGEST_INPUT = 2000
# The files stay on the disk: only their names are kept.
_FILE_TOOLS = {"read", "write", "edit", "multiedit", "patch", "apply_patch"}
_NOT_KEPT = {"skill"}  # the text of a file as well, and not one of the project
_OWN_TOOLS = ("ctx_", "content_", "mnemostroma")
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}


class ServerGone(Exception):
    """There is no server to read from right now."""


class Unreadable(Exception):
    """The server answers something this code does not understand."""


@dataclass
class Result:
    """What a tool brought back."""
    call_id: str
    finished: int  # ms
    text: str


@dataclass
class Exchange:
    message_id: str
    created: int  # ms
    question: str
    answers: list[str] = field(default_factory=list)
    files: dict[str, None] = field(default_factory=dict)
    results: list[Result] = field(default_factory=list)

    @property
    def text(self) -> str:
        parts = list(self.answers)
        if self.files:
            parts.append("Files: " + ", ".join(self.files))
        text = f"[user]\n{self.question}"
        return text + "\n[assistant]\n" + "\n\n".join(parts) if parts else text

    @property
    def digest(self) -> str:
        """Changes with the words and with the results that are to be stored."""
        whole = "\0".join([self.text, *(result.call_id for result in self.results)])
        return hashlib.sha256(whole.encode("utf-8", "replace")).hexdigest()[:16]


def registration_file() -> Path:
    """Where opencode's own clients look for the server."""
    state = os.environ.get("XDG_STATE_HOME")
    return (Path(state) if state else Path.home() / ".local" / "state") / "opencode" / "service.json"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_: Any) -> None:
        return None  # the password must not follow a redirect


# No proxies either: HTTP_PROXY would carry the password out of this computer.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


class Server:
    def __init__(self, url: str, password: str) -> None:
        self._url = url.rstrip("/")
        token = base64.b64encode(f"opencode:{password}".encode()).decode()
        self._headers = {"Authorization": f"Basic {token}", "Accept-Encoding": "identity"}

    @classmethod
    def registered(cls, path: Path) -> Server:
        try:
            with path.open("rb") as f:
                info = os.fstat(f.fileno())
                data = json.loads(f.read())
        except FileNotFoundError:
            raise ServerGone("no server is registered") from None
        except (OSError, ValueError) as e:
            raise ServerGone(f"registration is not readable: {type(e).__name__}") from None
        if hasattr(os, "getuid") and (
            info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077
        ):
            raise ServerGone("registration is open to other users")
        try:
            url, password = data["url"], data.get("password") or ""
            parts = urlsplit(url)
            local = parts.scheme == "http" and parts.hostname in _LOOPBACK and parts.port
        except (AttributeError, KeyError, TypeError, ValueError):
            raise ServerGone("registration has an unknown form") from None
        if not local or parts.username is not None or not isinstance(password, str):
            raise ServerGone("registered server is not on this computer")
        return cls(url, password)

    async def get(self, path: str) -> dict:
        """The answer of the server. Read and parsed in a thread: histories are large."""
        return await asyncio.to_thread(self._get, path)

    def _get(self, path: str) -> dict:
        request = urllib.request.Request(self._url + path, headers=self._headers)
        try:
            with _opener.open(request, timeout=_TIMEOUT_SEC) as reply:
                answer = json.loads(reply.read())
        except urllib.error.HTTPError as e:
            e.close()
            raise Unreadable(f"HTTP {e.code}") from None
        except OSError as e:
            raise ServerGone(type(e).__name__) from None
        except ValueError:
            raise Unreadable("not JSON") from None
        if not isinstance(answer, dict) or "data" not in answer:
            raise Unreadable("no data in the answer")
        return answer

    async def pages(self, first: str, following: str) -> AsyncIterator[list[dict]]:
        """The lists behind ``first`` and the cursors after it, until an empty page."""
        page, seen = first, set[str]()
        while True:
            answer = await self.get(page)
            yield answer["data"]
            cursor = (answer.get("cursor") or {}).get("next")
            if not cursor or not answer["data"]:
                return
            if cursor in seen or len(seen) >= _MAX_PAGES:
                raise Unreadable("pages do not end")
            seen.add(cursor)
            page = f"{following}&cursor={quote(cursor, safe='')}"


def _updated(session: Any) -> int:
    """For sorting only; a conversation of an unknown form is dealt with in its turn."""
    try:
        return int(session["time"]["updated"])
    except (KeyError, TypeError, ValueError):
        return 0


def _own(name: str) -> bool:
    """Memory must not record what it answered itself."""
    return name.rsplit(".", 1)[-1].startswith(_OWN_TOOLS) or name.startswith(_OWN_TOOLS)


def _note_tool(exchange: Exchange, source: dict, part: dict, since: int) -> None:
    name, state = str(part.get("name")), part.get("state") or {}
    asked = state.get("input")
    if name in _FILE_TOOLS:
        path = isinstance(asked, dict) and (asked.get("path") or asked.get("filePath"))
        if isinstance(path, str) and path:
            exchange.files[path] = None
        return
    finished = (part.get("time") or {}).get("completed")
    if name in _NOT_KEPT or state.get("status") not in ("completed", "error") or not finished or finished < since:
        return
    inside = (state.get("metadata") or {}).get("toolCalls") or ()
    if _own(name) or any(_own(str(call.get("tool"))) for call in inside):
        return
    words = [c["text"] for c in state.get("content") or () if c.get("type") == "text" and c.get("text")]
    if error := (state.get("error") or {}).get("message"):
        words.append(str(error))
    text = "\n".join(words).strip()
    if len(text) >= _SHORTEST_RESULT:
        title = f"{name} {json.dumps(asked, ensure_ascii=False)[:_LONGEST_INPUT]}"
        call = f"{source['id']}-{part['id']}".replace("/", "_")  # models may repeat the number of a call
        exchange.results.append(Result(call, finished, f"{title}\n\n{text}"))


def exchanges(messages: Iterable[dict], results_since: int = 0) -> Iterator[Exchange]:
    """Group a history, oldest first, into the user's lines with all that followed."""
    current: Exchange | None = None
    for message in messages:
        if message["type"] == "user":
            if current:
                yield current
            current = Exchange(message["id"], message["time"]["created"], (message.get("text") or "").strip())
        elif message["type"] == "assistant" and current:
            for part in message.get("content") or ():
                if part.get("type") == "text" and (part.get("text") or "").strip():
                    current.answers.append(part["text"].strip())
                elif part.get("type") == "tool":
                    _note_tool(current, message, part, results_since)
    if current:
        yield current


class OpencodeReader:
    """``observe`` returns once the exchange is on disk and raises if it is not."""

    def __init__(
        self,
        observe: Callable[..., Awaitable[None]],
        state_file: Path,
        exclude: Iterable[str] = (),
        registration: Path | None = None,
    ) -> None:
        self._observe = observe
        self._state_file = state_file
        self._exclude = [Path(p).expanduser() for p in exclude]
        self._registration = registration
        self._save_error: OSError | None = None
        self._state = self._load()
        self._retry: dict[str, tuple[int, int, float]] = {}  # attempts, recorded then, not before
        self._said: str | None = None
        self.recorded = self.results = self.failed = self.unparsed = 0
        self.last_recorded_at: float | None = None

    def status(self) -> dict[str, Any]:
        return {
            "recorded": self.recorded, "results": self.results, "failed": self.failed, "unparsed": self.unparsed,
            "behind": len(self._state["pending"]), "last_recorded_at": self.last_recorded_at,
            "problem": self._said,
        }

    async def run(self) -> None:
        while True:
            try:
                await self.read_new()
                self._say(None)
            except ServerGone as e:
                self._say(str(e), logging.INFO)
            except Unreadable as e:
                self.unparsed += 1
                self._say(f"opencode is not readable: {e}")
            except Exception as e:  # the next pass starts from the same mark
                self._say(f"reading opencode failed: {type(e).__name__}")
            await asyncio.sleep(_INTERVAL_SEC)

    def _say(self, problem: str | None, level: int = logging.WARNING) -> None:
        """Log a state once, when it begins; a warning also colours the tray."""
        if problem and problem != self._said:
            logger.log(level, "%s", problem)
        self._said = problem

    async def read_new(self) -> None:
        server = Server.registered(self._registration or registration_file())
        try:
            active = set((await server.get("/api/session/active"))["data"])
            found, newest = await self._changed(server)
        except (AttributeError, KeyError, TypeError) as e:
            raise Unreadable(f"list of conversations: {type(e).__name__}") from None

        problem: Exception | None = None
        for sid, session in sorted(found.items(), key=lambda item: _updated(item[1])):
            try:
                if self._skipped(session):
                    self._settle(sid)
                elif self._finished(session, active):
                    await self._store_new(server, session)
                else:
                    self._postpone(sid)
            except (AttributeError, KeyError, TypeError, Unreadable) as e:
                self._postpone(sid)  # the others are read all the same
                problem = e if isinstance(e, Unreadable) else Unreadable(f"conversation: {type(e).__name__}")
        self._state["scanned_to"] = max(newest, self._state["scanned_to"])
        self._forget_old()
        self._save()
        if problem or self._save_error:
            raise problem or self._save_error

    async def _changed(self, server: Server) -> tuple[dict[str, dict], int]:
        """Conversations changed since the last pass and those left unfinished then."""
        behind, marks = self._state["scanned_to"] - _OVERLAP_MS, self._state["sessions"]
        found: dict[str, dict] = {}
        newest, address = 0, f"/api/session?limit={_SESSIONS_PER_PAGE}"
        async for page in server.pages(address, address):
            for session in page:
                updated = session["time"]["updated"]
                newest = max(newest, updated)
                if updated >= behind and marks.get(session["id"], {}).get("updated") != updated:
                    found[session["id"]] = session
            if page and page[-1]["time"]["updated"] < behind:
                break
        for sid in self._state["pending"]:
            if sid not in found:
                try:
                    found[sid] = (await server.get(f"/api/session/{quote(sid, safe='')}"))["data"]
                except Unreadable as e:
                    if str(e) != "HTTP 404":
                        raise
                    self._settle(sid)  # deleted in opencode
        return found, newest

    def _skipped(self, session: dict) -> bool:
        folder = Path(session["location"]["directory"])
        return any(folder.is_relative_to(p) for p in self._exclude)

    @staticmethod
    def _finished(session: dict, active: set[str]) -> bool:
        times = session["time"]
        busy, idle = times.get("busy"), times.get("idle")
        if busy is None or (idle is not None and idle >= busy):
            return True
        return session["id"] not in active and time.time() * 1000 - times["updated"] > _ABANDONED_MS

    async def _store_new(self, server: Server, session: dict) -> None:
        sid, mark = session["id"], self._state["sessions"].get(session["id"], {})
        since = max(self._state["since"], mark.get("last_at", 0))
        helper = bool(session.get("parentID"))  # its task was written by the agent, not by the user
        for exchange in exchanges(await self._history(server, sid, since), self._state["results_since"]):
            if exchange.created < since or not (exchange.question or exchange.answers or exchange.results):
                continue
            if exchange.digest != mark.get("digest") or exchange.created != mark.get("last_at"):
                key = f"opencode-{sid}-{exchange.message_id}"
                project = session.get("projectID")
                for result in exchange.results:
                    if not await self._store(
                            f"{key}/{result.call_id}", result.text, result.finished, project, role="tool"):
                        self._postpone(sid)
                        return
                if not helper and (exchange.question or exchange.answers) and not await self._store(
                        key, exchange.text, exchange.created, project):
                    self._postpone(sid)
                    return
            mark = {"last_at": exchange.created, "digest": exchange.digest}
            self._state["sessions"][sid] = {**mark, "updated": None}
            self._save()
        self._state["sessions"][sid] = {**mark, "updated": session["time"]["updated"]}
        self._settle(sid)

    async def _history(self, server: Server, sid: str, since: int) -> list[dict]:
        """Messages from ``since`` on, oldest first."""
        base = f"/api/session/{quote(sid, safe='')}/message?limit={_MESSAGES_PER_PAGE}"
        collected: dict[str, dict] = {}  # by id: pages may overlap while the history grows
        async for page in server.pages(f"{base}&order=desc", base):
            for message in page:
                collected.setdefault(message["id"], message)
            if page and page[-1]["time"]["created"] < since:
                break
        return list(collected.values())[::-1]

    async def _store(self, key: str, text: str, when: int, project_id: str | None, **role: str) -> bool:
        """False: try again later. A lasting failure is given up only if others succeed."""
        attempts, recorded_then, not_before = self._retry.get(key, (0, self.recorded + self.results, 0.0))
        if time.monotonic() < not_before:
            return False
        try:
            await self._observe(key, text, project_id=project_id, observed_at=when / 1000, **role)
        except Exception as e:
            attempts += 1
            if attempts >= _ATTEMPTS and self.recorded + self.results > recorded_then:
                self.failed += 1
                self._retry.pop(key, None)
                logger.warning("a record of opencode is given up: %s", type(e).__name__)
                return True
            pause = min(_INTERVAL_SEC * 2 ** attempts, _LONGEST_PAUSE_SEC)
            self._retry[key] = (attempts, recorded_then, time.monotonic() + pause)
            logger.warning("a record of opencode is not stored yet: %s", type(e).__name__)
            return False
        self._retry.pop(key, None)
        if role:
            self.results += 1
            return True
        self.recorded += 1
        self.last_recorded_at = time.time()
        return True

    # ── The mark ──────────────────────────────────────────────────────

    def _postpone(self, sid: str) -> None:
        if sid not in self._state["pending"]:
            self._state["pending"].append(sid)

    def _settle(self, sid: str) -> None:
        self._state["pending"] = [p for p in self._state["pending"] if p != sid]

    def _forget_old(self) -> None:
        oldest = time.time() * 1000 - _FORGET_MS
        self._state["sessions"] = {
            sid: mark for sid, mark in self._state["sessions"].items()
            if (mark.get("updated") or mark.get("last_at", 0)) > oldest
        }

    def _load(self) -> dict[str, Any]:
        try:
            state = json.loads(self._state_file.read_text(encoding="utf-8"))
            if (isinstance(state["since"], int) and isinstance(state["scanned_to"], int)
                    and all(isinstance(mark, dict) for mark in state["sessions"].values())
                    and all(isinstance(sid, str) for sid in state["pending"])):
                state.setdefault("results_since", int(time.time() * 1000))  # a mark of an earlier release
                return state
            raise ValueError("unknown form")
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            logger.warning("mark of the opencode reader is damaged, starting from now: %s", type(e).__name__)
        now = int(time.time() * 1000)
        state = {"since": now, "results_since": now, "scanned_to": now, "sessions": {}, "pending": []}
        self._state = state
        self._save()
        return state

    def _save(self) -> None:
        """A failure is reported at the end of the pass; what is stored twice is harmless."""
        tmp = self._state_file.with_name(self._state_file.name + ".tmp")
        try:
            with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
                json.dump(self._state, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self._state_file)
            self._save_error = None
        except OSError as e:
            self._save_error = e
