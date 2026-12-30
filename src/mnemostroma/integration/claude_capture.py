# SPDX-License-Identifier: FSL-1.1-MIT
"""What of Claude Code's requests and answers is given to the Observer.

No network here. A request carries the whole conversation, and what is new in it stands after
the last message of the assistant; or it names a ``thread`` the server keeps, and carries only
what is new. Then the tools called before and the folder are known only from earlier. An exchange is one line of the user with all the words
that answered it; the result of a tool is a record of its own.

"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import uuid
from collections import Counter, OrderedDict, deque
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger("mnemostroma.claude_capture")

_SESSIONS = 200
_FORMS = 20
_CALLS = 1000
_HOMELESS = 20
_FOLDERS = 1000
_RESULTS = 10_000
_SHORTEST_RESULT = 20
_LONGEST_INPUT = 2000

# The files stay on the disk: only their names are kept.
_FILE_TOOLS = {"Read", "Edit", "MultiEdit", "Write", "NotebookEdit", "NotebookRead"}
_OWN_TOOLS = "mcp__mnemostroma__"

_REMINDER = re.compile(r"\s*<system-reminder>.*?</system-reminder>", re.DOTALL)
_COMMAND = re.compile(r"\s*<bash-input>(.*?)</bash-input>", re.DOTALL)
_PASTED = re.compile(r"</?pasted_content[^>]*>")
_FOLDER = re.compile(r"Primary working directory: (.+)")
# A line sent while Claude was working, and the explanation around it.
_MEANWHILE = re.compile(
    r"\s*(?:<system-reminder>\s*)?The user sent (?:a new|their latest) message while you were working[^\n]*\n(.*?)"
    r"(?:\n\nThis is how Claude Code surfaces.*|\s*</system-reminder>.*|\Z)", re.DOTALL)
# Written by the program in the user's name.
_NOT_THE_USER = (
    "<task-notification", "<bash-stdout", "<bash-stderr", "<local-command", "<command-", "<agent-message",
    "<user-prompt-submit-hook", "<system-reminder", "[Request interrupted", "Another Claude session sent",
    "This session is being continued",
)
_SERVICE_REQUEST = ("[SUGGESTION MODE:", "CRITICAL: Respond with TEXT ONLY")

_HELPER = re.compile(
    r"<task-notification>.{0,2000}?<tool-use-id>([\w-]+)</tool-use-id>.*?<result>(.*?)</result>"
    r"\s*(?:<usage>|</task-notification>)", re.DOTALL)
_LAUNCHED = "Async agent launched"

Record = dict[str, Any]
Call = tuple[str, str]  # the tool, and its name with what it was asked


@dataclass
class Exchange:
    question: str
    folder: str | None
    created: float = field(default_factory=time.time)
    key: str = field(default_factory=lambda: f"claude-{uuid.uuid4().hex}")
    answers: list[str] = field(default_factory=list)
    files: dict[str, None] = field(default_factory=dict)
    given: tuple[str, str | None] | None = None  # the text and the folder

    @property
    def text(self) -> str:
        parts = list(self.answers)
        if self.files:
            parts.append("Files: " + ", ".join(self.files))
        text = f"[user]\n{self.question}"
        return text + "\n[assistant]\n" + "\n\n".join(parts) if parts else text


@dataclass
class _Session:
    current: Exchange | None = None
    news: str = ""  # what the last request brought, to recognise its repetition
    length: int = 0  # messages in it
    said_then: int = 0  # answers and files the exchange had when it was sent
    files_then: dict[str, None] = field(default_factory=dict)
    finished: int = 0  # answers that came to their end
    folder: str | None = None
    homeless: deque[Exchange] = field(default_factory=lambda: deque(maxlen=_HOMELESS))  # begun before it was told
    calls: OrderedDict[str, Call] = field(default_factory=OrderedDict)

    def called(self, content: Any) -> None:
        for block in content if isinstance(content, list) else ():
            if block.get("type") == "tool_use":
                asked = json.dumps(block["input"], ensure_ascii=False)[:_LONGEST_INPUT]
                self.calls[block["id"]] = block["name"], f"{block['name']} {asked}"
                if len(self.calls) > _CALLS:
                    self.calls.popitem(last=False)


class Turn:
    """One request that is being answered. Without an exchange only its calls are noted."""

    def __init__(self, capture: Capture, session: _Session, exchange: Exchange | None) -> None:
        self._capture, self._session, self._exchange = capture, session, exchange

    def answered(self, content: Iterable[dict], stop_reason: str | None) -> None:
        """``stop_reason`` is None if the answer was cut off."""
        content = list(content)
        self._session.called(content)
        if not self._exchange:
            return
        self._session.finished += stop_reason is not None
        for block in content:
            if block.get("type") == "text" and block["text"].strip():
                self._exchange.answers.append(block["text"].strip())
            elif block.get("type") == "tool_use":
                _note_file(self._exchange, block)
        if stop_reason not in ("tool_use", "pause_turn"):
            self._capture.give(self._exchange)


class Folders:
    """The folder of each conversation, on disk: in a thread it is told only once.

    Nothing but numbers of conversations and paths. Without the file they live in memory.
    """

    def __init__(self, path: Path | None) -> None:
        self._path = path
        self._known: OrderedDict[str, str] = OrderedDict()
        try:
            kept = json.loads(path.read_text(encoding="utf-8")) if path else {}
            self._known.update({k: v for k, v in kept.items() if isinstance(v, str)})
        except FileNotFoundError:
            pass
        except (AttributeError, OSError, ValueError) as e:
            logger.warning("the folders of earlier conversations are not readable: %s", type(e).__name__)

    def get(self, name: str) -> str | None:
        return self._known.get(name)

    def put(self, name: str, folder: str) -> None:
        if not name or self._known.get(name) == folder:
            return
        self._known[name] = folder
        self._known.move_to_end(name)
        if len(self._known) > _FOLDERS:
            self._known.popitem(last=False)
        if not self._path:
            return
        new = self._path.with_name(self._path.name + ".new")
        try:
            with os.fdopen(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
                json.dump(self._known, f, ensure_ascii=False)
            os.replace(new, self._path)
        except OSError as e:
            logger.warning("the folder of a conversation is not kept: %s", type(e).__name__)


class Capture:
    """``put`` takes finished records; it must not wait."""

    def __init__(
        self, put: Callable[[Record], None], exclude: Iterable[str] = (), folders: Path | None = None,
    ) -> None:
        self._put, self._folders = put, Folders(folders)
        self._exclude = [Path(p).expanduser() for p in exclude]
        self._sessions: OrderedDict[str, _Session] = OrderedDict()
        self._results: OrderedDict[str, None] = OrderedDict()
        self._forms: set[str] = set()
        self.seen: Counter[str] = Counter()  # what became of the requests, for /health

    def request(self, headers: dict[str, str], body: dict) -> Turn | None:
        """Take what is new. None: the answer to this request is not for the user."""
        messages = [m for m in body["messages"]
                    if m["role"] != "system" or any(map(_MEANWHILE.match, _texts(m["content"])))]
        if "sdk-cli" in headers.get("user-agent", ""):
            self.seen["script"] += 1
            return None
        if not messages or not _is_conversation(body):
            self.seen["service" if messages else "no messages"] += 1
            self._unknown(body)
            return None
        service = any(t.lstrip().startswith(_SERVICE_REQUEST) for t in _texts(messages[-1]["content"]))
        news = _news(messages)
        name = headers.get("x-claude-code-session-id", "")
        session = self._session(name)
        if told := _folder(body):
            self._folders.put(name, told)
        folder = session.folder = told or session.folder or self._folders.get(name)
        if self._exclude and not folder:  # the proxy was started in the middle of a thread
            self.seen["unknown folder"] += 1
            return None
        if folder and any(Path(folder).is_relative_to(p) for p in self._exclude):
            self.seen["excluded folder"] += 1
            return None

        while folder and session.homeless:
            exchange = session.homeless.popleft()
            exchange.folder = folder
            if exchange.given:  # the daemon adds the folder to the record it has
                self.give(exchange)
        aside = service or "x-claude-code-agent-id" in headers
        self.seen["service" if service else "helper" if aside else "conversation"] += 1
        for message in messages:
            if message["role"] == "assistant":
                session.called(message["content"])
        if not aside:
            self._lines(session, messages, news, folder, body.get("thread"))
            if session.current and not session.current.folder and session.current not in session.homeless:
                session.homeless.append(session.current)
        # A request to compact the history may be the only one to bring the last results.
        self._tool_results(session, news, folder)
        return None if service else Turn(self, session, None if aside else session.current)

    def _unknown(self, body: dict) -> None:
        """Name the form of a request that is not taken, once for each form, without its content."""
        def kinds(content: Any) -> str:
            return "+".join(sorted({str(b.get("type")) for b in content})) if isinstance(content, list) else "text"

        form = f"fields {sorted(body)}, system {kinds(body.get('system'))}, messages " + ", ".join(
            sorted({f"{m['role']}:{kinds(m['content'])}" for m in body["messages"]}))
        if form not in self._forms and len(self._forms) < _FORMS:
            self._forms.add(form)
            logger.info("requests of this form are not recorded: %s", form)

    def give(self, exchange: Exchange) -> None:
        text = exchange.text
        if (text, exchange.folder) != exchange.given and (exchange.question or exchange.answers):
            exchange.given = text, exchange.folder
            self._put({"session_id": exchange.key, "text": text, "project_id": exchange.folder,
                       "observed_at": exchange.created})

    def _session(self, name: str) -> _Session:
        session = self._sessions.pop(name, None) or _Session()
        self._sessions[name] = session
        if len(self._sessions) > _SESSIONS:
            self._sessions.popitem(last=False)
        return session

    def _lines(
        self, session: _Session, messages: list[dict], news: list[dict], folder: str | None, thread: Any,
    ) -> None:
        # In a thread two different requests may bring the same words.
        brought = json.dumps([len(messages), news, thread and [thread, session.finished]], sort_keys=True)
        current = session.current
        if current and brought == session.news:  # sent again after an error
            del current.answers[session.said_then:]
            current.files = dict(session.files_then)
            return
        lines = list(_lines(news))
        if not current and not lines:
            current = session.current = _from_history(messages, folder)
        for line in lines:
            if (current and current.question and line.startswith(current.question)
                    and (not current.answers or not thread and len(messages) == session.length)):
                # Interrupted before the answer was kept: both lines come as one text.
                line = line[len(current.question):].strip()
                if not line:
                    continue
            if current:
                self.give(current)
            current = session.current = Exchange(line, folder)
        session.news, session.length = brought, len(messages)
        session.said_then = len(current.answers) if current else 0
        session.files_then = dict(current.files) if current else {}

    def _tool_results(self, session: _Session, news: list[dict], folder: str | None) -> None:
        exchange = session.current
        for ident, title, words in _results(session.calls, news):
            if ident in self._results or len(words) < _SHORTEST_RESULT:
                continue
            self._results[ident] = None
            if len(self._results) > _RESULTS:
                self._results.popitem(last=False)
            self._put({"session_id": f"{exchange.key if exchange else 'claude'}/{ident}", "role": "tool",
                       "text": f"{title}\n\n{words}", "project_id": folder, "observed_at": time.time()})


def _results(calls: Mapping[str, Call], news: list[dict]) -> Iterator[tuple[str, str, str]]:
    """(name of the call, tool with what it was asked, what it brought)"""
    for message in news:
        for block in message["content"] if isinstance(message["content"], list) else ():
            if block.get("type") == "tool_result":
                ident = block["tool_use_id"]
                if ident not in calls:  # it may be the content of a file
                    continue
                tool, title = calls[ident]
                words = "\n".join(_texts(block.get("content") or [])).strip()
                if tool not in _FILE_TOOLS and not tool.startswith(_OWN_TOOLS) and not words.startswith(_LAUNCHED):
                    yield ident, title, words
        for text in _texts(message["content"]):  # a helper in the background answers later
            for ident, words in _HELPER.findall(text):
                once = hashlib.sha256(words.encode("utf-8", "replace")).hexdigest()[:8]
                yield f"{ident}-{once}", calls.get(ident, ("Agent", "Agent {}"))[1], words.strip()


def _texts(content: Any) -> list[str]:
    if isinstance(content, str):
        return [content]
    return [block["text"] for block in content if block.get("type") == "text"]


def _news(messages: list[dict]) -> list[dict]:
    """The messages after the last words of the assistant."""
    start = len(messages)
    while start and messages[start - 1]["role"] != "assistant":
        start -= 1
    return messages[start:]


def _lines(messages: list[dict]) -> Iterator[str]:
    """The lines of the user, without what the program put around them."""
    for message in messages:
        words, meanwhile = [], []
        for text in _texts(message["content"]):
            if sent := _MEANWHILE.match(text):
                meanwhile.append(sent[1].strip())
                continue
            if message["role"] == "system":
                continue
            while reminder := _REMINDER.match(text):
                text = text[reminder.end():]
            if command := _COMMAND.match(text):
                text = f"! {command[1]}"  # its output is not the user's words
            text = _PASTED.sub("", text).strip()
            if text and not text.startswith(_NOT_THE_USER):
                words.append(text)
        if words:
            yield "\n".join(words)
        yield from filter(None, meanwhile)


def _from_history(messages: list[dict], folder: str | None) -> Exchange | None:
    """The unfinished exchange of a conversation that began before the proxy did."""
    for index in range(len(messages) - 1, -1, -1):
        if messages[index]["role"] != "user" or not (lines := list(_lines([messages[index]]))):
            continue
        exchange = Exchange(lines[-1], folder)
        for message in messages[index + 1:]:
            if message["role"] == "assistant":
                exchange.answers += [t.strip() for t in _texts(message["content"]) if t.strip()]
                for block in message["content"] if isinstance(message["content"], list) else ():
                    if block.get("type") == "tool_use":
                        _note_file(exchange, block)
        return exchange
    return None


def _note_file(exchange: Exchange, call: dict) -> None:
    if call.get("name") in _FILE_TOOLS and isinstance(call.get("input"), dict):
        path = call["input"].get("file_path") or call["input"].get("notebook_path")
        if isinstance(path, str):
            exchange.files[path] = None


def _is_conversation(body: dict) -> bool:
    """A name for the conversation or a summary is asked for with neither."""
    return bool(body.get("tools") or body.get("thread"))


def _folder(body: dict) -> str | None:
    system = _texts(body.get("system") or [])
    for message in body["messages"]:
        if message["role"] == "system":
            system += _texts(message["content"])
    for text in system:
        if found := _FOLDER.search(text):
            return found[1].strip()
    return None


class Answer:
    """Puts an answer together from the bytes of its body."""

    def __init__(self, stream: bool) -> None:
        self._stream, self._rest, self._blocks = stream, b"", {}
        self.stop_reason: str | None = None
        self.odd: Exception | None = None  # a piece that was not understood and left out

    def feed(self, data: bytes) -> None:
        self._rest += data
        if self._stream:
            *lines, self._rest = self._rest.split(b"\n")
            for line in lines:
                if line.startswith(b"data:"):
                    try:
                        self._event(json.loads(line[5:]))
                    except (AttributeError, KeyError, TypeError, ValueError) as e:
                        self.odd = e

    def _event(self, event: dict) -> None:
        kind = event.get("type")
        if kind == "content_block_start":
            self._blocks[event["index"]] = {**event["content_block"], "json": ""}
        elif kind == "content_block_delta":
            block, delta = self._blocks[event["index"]], event["delta"]
            if delta["type"] == "text_delta":
                block["text"] += delta["text"]
            elif delta["type"] == "input_json_delta":
                block["json"] += delta["partial_json"]
        elif kind == "message_delta":
            self.stop_reason = event["delta"].get("stop_reason") or self.stop_reason

    def content(self) -> list[dict]:
        if not self._stream:
            if not self._rest:
                return []
            try:
                message = json.loads(self._rest)
            except ValueError as e:
                self.odd = e
                return []
            self.stop_reason = message.get("stop_reason")
            return message.get("content") or []
        for block in self._blocks.values():
            if block["json"]:
                try:
                    block["input"] = json.loads(block["json"])
                except ValueError:  # cut off
                    block["input"] = {}
        return [self._blocks[index] for index in sorted(self._blocks)]
