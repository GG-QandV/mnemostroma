# SPDX-License-Identifier: FSL-1.1-MIT
"""What is taken from requests of the form Claude Code 2.1.332 and 2.1.358 send."""
import copy
import json

import pytest

from mnemostroma.integration import claude_capture
from mnemostroma.integration.claude_capture import Answer, Capture

ENVIRONMENT = {"role": "system", "content": "# Environment\n - Primary working directory: /work/app\n - Is a git repository"}
MEANWHILE = ("The user sent a new message while you were working:\n{}\n\n"
             "This is how Claude Code surfaces messages the user sends mid-turn — within the running turn")
SUGGEST = "[SUGGESTION MODE: Suggest what the user might naturally type next into Claude Code.]\n\nFIRST: Look"
COMPACT = "CRITICAL: Respond with TEXT ONLY. Do NOT call any tools."


class Talk:
    """A conversation as Claude Code keeps it, sent whole every time."""

    def __init__(self, capture, session="s1", thread=False):
        self.capture, self.calls, self.thread = capture, 0, thread
        self.headers = {"x-claude-code-session-id": session, "user-agent": "claude-cli/2.1.358 (external, claude-desktop)"}
        self.messages = [{"role": "user", "content": [
            {"type": "text", "text": "<system-reminder>\nSERVICE\n</system-reminder>"}]}, ENVIRONMENT]

    def user(self, *texts):
        self.messages.append({"role": "user", "content": [{"type": "text", "text": t} for t in texts]})

    def send(self, *extra, tools=("Read",), **headers):
        body = {"messages": copy.deepcopy([*self.messages, *extra]), "tools": [{"name": t} for t in tools]}
        answered = [i for i, m in enumerate(body["messages"]) if m["role"] == "assistant"]
        if self.thread and answered and tools:  # the server knows the rest
            body = {"messages": [{"role": "system", "content": "SERVICE"}, *body["messages"][answered[-1] + 1:]],
                    "thread": {"id": "t1"}}
        return self.capture.request({**self.headers, **headers}, body)

    def reply(self, turn, *texts, tool=None, stop=None, **given):
        content = [{"type": "text", "text": t} for t in texts]
        if tool:
            self.calls += 1
            content.append({"type": "tool_use", "id": f"toolu_{self.calls}", "name": tool, "input": given})
        if turn:
            turn.answered(copy.deepcopy(content), stop or ("tool_use" if tool else "end_turn"))
        self.messages.append({"role": "assistant", "content": content})

    def result(self, text, *more):
        self.messages.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": f"toolu_{self.calls}", "content": text},
            *({"type": "text", "text": t} for t in more)]})

    def ask(self, question, *answer):
        self.user(question)
        self.reply(self.send(), *answer)


@pytest.fixture
def records():
    return {}


@pytest.fixture
def capture(records):
    return Capture(lambda r: records.__setitem__(r["session_id"], r))


@pytest.fixture(params=["history", "thread"])
def talk(capture, request):
    """With an API key every request carries the history; with an account, only what is new."""
    return Talk(capture, thread=request.param == "thread")


def said(records):
    return [r["text"] for r in records.values() if r.get("role") != "tool"]


def tools(records):
    return [r["text"] for r in records.values() if r.get("role") == "tool"]


def test_one_exchange_with_tools_is_one_record(talk, records):
    talk.user("<system-reminder>x</system-reminder>read and look")
    talk.reply(talk.send(), "I read", tool="Read", file_path="/work/app/a.py")
    talk.result("SECRETCONTENT of the file, long enough")
    talk.reply(talk.send(), "I look", tool="WebFetch", url="https://x.example/doc")
    talk.result([{"type": "text", "text": "The page says: use port 5433"}, {"type": "image"}])
    talk.reply(talk.send(), "Done.")
    assert said(records) == ["[user]\nread and look\n[assistant]\nI read\n\nI look\n\nDone.\n\nFiles: /work/app/a.py"]
    assert tools(records) == ['WebFetch {"url": "https://x.example/doc"}\n\nThe page says: use port 5433']
    exchange, = [r for r in records.values() if r.get("role") != "tool"]
    result, = [r for r in records.values() if r.get("role") == "tool"]
    assert result["session_id"] == exchange["session_id"] + "/toolu_2"
    assert exchange["project_id"] == result["project_id"] == "/work/app" and exchange["observed_at"] > 1e9


def test_each_line_has_its_own_record_even_the_same_words(talk, records):
    for _ in range(3):
        talk.ask("да", "ok")
    assert said(records) == ["[user]\nда\n[assistant]\nok"] * 3


def test_a_line_sent_while_claude_works(talk, records):
    talk.user("a long task")
    talk.reply(talk.send(), "I begin", tool="Bash", command="make")
    talk.result("built without a single error", MEANWHILE.format("and\n\nthe second thing"))
    talk.reply(talk.send(), "Both done.")
    assert said(records) == ["[user]\na long task\n[assistant]\nI begin", "[user]\nand\n\nthe second thing\n[assistant]\nBoth done."]
    assert tools(records) == ['Bash {"command": "make"}\n\nbuilt without a single error']


def test_a_line_sent_meanwhile_may_come_as_a_system_message(talk, records):
    talk.user("task")
    talk.reply(talk.send(), "I begin", tool="Bash", command="x")
    talk.result("ok")
    talk.messages.append({"role": "system", "content": [
        {"type": "text", "text": f"<system-reminder>\n{MEANWHILE.format('more')}\n</system-reminder>"},
        {"type": "text", "text": "other instructions"}]})
    talk.reply(talk.send(), "Done.")
    assert said(records)[1] == "[user]\nmore\n[assistant]\nDone."


def test_words_of_the_user_about_that_phrase_stay(talk, records):
    talk.ask("why: The user sent a new message while you were working:\nhi", "because")
    assert said(records)[0].startswith("[user]\nwhy: The user sent")


def test_two_lines_glued_after_an_interruption(talk, records):
    talk.user("stop me")
    talk.send().answered([], None)
    talk.messages[-1]["content"][0]["text"] = "stop meafter it"
    talk.reply(talk.send(), "ok")
    assert said(records) == ["[user]\nstop me", "[user]\nafter it\n[assistant]\nok"]


def test_interrupted_during_a_tool(talk, records):
    talk.user("build")
    talk.reply(talk.send(), "I build", tool="Bash", command="make")
    talk.result("[Request interrupted by user for tool use]", "[Request interrupted by user for tool use]", "other thing")
    talk.reply(talk.send(), "ok")
    assert said(records) == ["[user]\nbuild\n[assistant]\nI build", "[user]\nother thing\n[assistant]\nok"]


def test_a_request_sent_again_after_an_error_doubles_nothing(talk, records):
    talk.user("question")
    talk.send()  # 529, no answer
    talk.send().answered([{"type": "text", "text": "the first ha"}], None)  # cut off
    talk.reply(talk.send(), "the first half", tool="WebSearch", query="q")
    talk.result("found something interesting")
    talk.send().answered([{"type": "text", "text": "the sec"}], None)
    talk.reply(talk.send(), "the second half")
    assert said(records) == ["[user]\nquestion\n[assistant]\nthe first half\n\nthe second half"]
    assert len(tools(records)) == 1


def test_requests_of_the_program_itself_are_not_the_user(talk, records):
    talk.ask("question", "answer")
    before = copy.deepcopy(records)
    for extra, used in [("<session>\nquestion\n</session>\n\nWrite the title", ()), (SUGGEST, ("Read",)), (COMPACT, ("Read",))]:
        turn = talk.send({"role": "user", "content": extra}, tools=used)
        assert turn is None
    talk.reply(None)
    assert records == before
    talk.messages.pop()
    talk.ask("next", "yes")
    assert len(said(records)) == 2


@pytest.mark.parametrize("text", [
    "<task-notification>done</task-notification>", "<system-reminder>\n[SYSTEM NOTIFICATION]\n</system-reminder>",
    "<command-name>/compact</command-name>", "<local-command-stdout>x</local-command-stdout>",
    "Another Claude session sent a message: hi", "<bash-stdout>OUT</bash-stdout><bash-stderr></bash-stderr>",
])
def test_words_after_a_notification_belong_to_the_exchange(talk, records, text):
    talk.ask("start the helper", "started")
    talk.user(text)
    talk.reply(talk.send(), "the helper is ready")
    assert said(records) == ["[user]\nstart the helper\n[assistant]\nstarted\n\nthe helper is ready"]


def test_a_command_of_the_user_without_its_output(talk, records):
    talk.user("<bash-input>git status</bash-input>\n", "<bash-stdout>OUTPUT</bash-stdout><bash-stderr></bash-stderr>")
    talk.reply(talk.send(), "clean")
    assert said(records) == ["[user]\n! git status\n[assistant]\nclean"]


def test_history_compacted_in_the_middle_of_a_task(talk, records):
    talk.user("a long task")
    talk.reply(talk.send(), "part one", tool="Bash", command="x")
    talk.messages = [{"role": "user", "content": [
        {"type": "text", "text": "This session is being continued from a previous conversation that ran out of context."}]}]
    talk.reply(talk.send(), "part two")
    assert said(records) == ["[user]\na long task\n[assistant]\npart one\n\npart two"]


def test_nothing_is_given_twice_or_too_early():
    given = []
    talk = Talk(Capture(given.append))
    talk.user("one")
    talk.reply(talk.send(), "I look", tool="WebSearch", query="q")
    assert not given
    talk.result("found something interesting")
    for _ in range(2):
        turn = talk.send()
    assert len(given) == 1
    talk.reply(turn, "1")
    talk.ask("two", "2")
    assert [r["text"] for r in given if "role" not in r] == ["[user]\none\n[assistant]\nI look\n\n1", "[user]\ntwo\n[assistant]\n2"]


def test_the_proxy_was_restarted_in_the_middle_of_a_task(capture, records):
    talk = Talk(capture)
    talk.ask("an earlier line", "an earlier answer")
    talk.user("a long task")
    talk.reply(talk.send(), "part one", tool="Edit", file_path="/work/app/b.py")
    talk.result("The file has been updated successfully")
    records.clear()
    talk.capture = Capture(lambda r: records.__setitem__(r["session_id"], r))
    talk.reply(talk.send(), "part two")
    assert said(records) == ["[user]\na long task\n[assistant]\npart one\n\npart two\n\nFiles: /work/app/b.py"]
    assert not tools(records)  # nor are the results of the history sent once more


def test_helpers_give_their_results_and_not_their_task(talk, capture, records):
    talk.user("ask the helper")
    talk.reply(talk.send(), "I ask", tool="Agent", prompt="CHILD")
    child = Talk(capture)
    child.user("CHILD do it")
    child.calls = 100
    agent = {"x-claude-code-agent-id": "a1"}
    before = dict(records)
    child.send(**agent).answered([{"type": "text", "text": "SERVICE"}], "end_turn")
    assert records == before
    child.reply(None, "child speaks", tool="Grep", pattern="port")
    child.result("config.py:5: port = 5433 # chosen")
    child.send(**agent)
    talk.result("The helper says: port 5433 it is")
    talk.reply(talk.send(), "Port 5433.")
    assert said(records) == ["[user]\nask the helper\n[assistant]\nI ask\n\nPort 5433."]
    assert len(tools(records)) == 2


def test_a_helper_in_the_background_answers_later(talk, records):
    talk.user("ask the helper")
    talk.reply(talk.send(), tool="Agent", description="child")
    talk.result([{"type": "text", "text": "Async agent launched successfully. (This tool result is internal metadata"}])
    talk.reply(talk.send(), "It works.")
    for answer in ("The port must be 5433", "No, the port must be 5434"):  # it may be resumed
        talk.user("<system-reminder>\n[SYSTEM NOTIFICATION - NOT USER INPUT]\n<task-notification>\n<task-id>a2</task-id>\n"
                  f"<tool-use-id>toolu_1</tool-use-id>\n<status>completed</status>\n<result>{answer}</result>\n"
                  "<usage></usage>\n</task-notification>\n</system-reminder>")
        talk.reply(talk.send(), "Noted.")
    assert tools(records) == ['Agent {"description": "child"}\n\nThe port must be 5433',
                              'Agent {"description": "child"}\n\nNo, the port must be 5434']
    assert said(records) == ["[user]\nask the helper\n[assistant]\nIt works.\n\nNoted.\n\nNoted."]


@pytest.mark.parametrize("tool, text, kept", [
    ("Read", "a long content of some file", False), ("Write", "a long content of some file", False),
    ("mcp__mnemostroma__ctx_search", "a long memory of an earlier day", False), ("Bash", "ok", False),
    ("Bash", "a long output of some command", True), ("mcp__other__get", "a long answer of some server", True),
    ("Grep", "a long list of the lines found", True),
])
def test_which_results_are_kept(talk, records, tool, text, kept):
    talk.user("go")
    talk.reply(talk.send(), tool=tool, file_path="x")
    talk.result(text)
    talk.reply(talk.send(), "done")
    assert bool(tools(records)) is kept


def test_scripts_and_excluded_folders(records):
    capture = Capture(lambda r: records.__setitem__(r["session_id"], r), exclude=["/work"])
    Talk(capture).ask("secret", "answer")
    other = Talk(Capture(lambda r: records.__setitem__(r["session_id"], r), exclude=["/work/ap"]))
    other.headers["user-agent"] = "claude-cli/2.1.332 (external, sdk-cli)"
    other.ask("a script", "answer")
    assert not records
    other.headers["user-agent"] = "claude-cli/2.1.332 (external, cli)"
    other.ask("a person", "answer")
    assert len(records) == 1


def test_conversations_do_not_mix(capture, records):
    a, b = Talk(capture, "a"), Talk(capture, "b")
    a.user("one")
    b.user("two")
    first, second = a.send(), b.send()
    b.reply(second, "2")
    a.reply(first, "1")
    assert sorted(said(records)) == ["[user]\none\n[assistant]\n1", "[user]\ntwo\n[assistant]\n2"]


def test_glued_line_after_a_partial_answer_is_split(talk, records):
    talk.user("stop me")
    talk.send().answered([{"type": "text", "text": "half"}], None)  # interrupted mid-answer
    talk.messages[-1]["content"][0]["text"] = "stop meafter it"     # F7 glued
    talk.reply(talk.send(), "ok")
    assert said(records) == ["[user]\nstop me\n[assistant]\nhalf",
                             "[user]\nafter it\n[assistant]\nok"]


def test_an_unclosed_system_reminder_is_not_a_user_line(talk, records):
    talk.user("<system-reminder>\nSERVICE INSTRUCTION ONLY")
    talk.reply(talk.send(), "ok")
    talk.ask("real question", "answer")
    assert said(records) == ["[user]\nreal question\n[assistant]\nanswer"]


def test_a_suggestion_in_an_earlier_block_is_still_a_service_request(talk, records):
    talk.ask("q", "a")
    extra = {"role": "user", "content": [
        {"type": "text", "text": SUGGEST},
        {"type": "text", "text": "<system-reminder>hint</system-reminder>"}]}
    turn = talk.send(extra)
    assert turn is None
    assert said(records) == ["[user]\nq\n[assistant]\na"]


def test_a_retry_does_not_keep_files_of_the_discarded_first_attempt(talk, records):
    talk.user("question")
    talk.send().answered(
        [{"type": "text", "text": "reading"},
         {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "/work/app/a.py"}}],
        "tool_use")
    talk.reply(talk.send(), "done")  # the same request, sent again after an error
    assert said(records) == ["[user]\nquestion\n[assistant]\ndone"]


def test_a_compaction_request_does_not_eat_a_pending_tool_result(talk, records):
    talk.user("long task")
    talk.reply(talk.send(), "part", tool="Bash", command="make")
    talk.result("built successfully without errors at all")
    turn = talk.send({"role": "user", "content": COMPACT})
    assert turn is None  # a service request: no exchange, but the result is in its history
    talk.messages = [{"role": "user", "content": [
        {"type": "text", "text": "This session is being continued from a previous conversation."}]}]
    talk.reply(talk.send(), "continued")
    assert tools(records) == ['Bash {"command": "make"}\n\nbuilt successfully without errors at all']


def test_an_unknown_call_after_compaction_is_not_stored_as_a_result(talk, records):
    # The assistant message with the call was compacted away (F9); only the
    # tool_result is left, and nobody can prove it was not a file read (C5).
    talk.messages = [
        {"role": "user", "content": [
            {"type": "text", "text": "This session is being continued from a previous conversation."}]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_old",
             "content": "SECRET FILE BODY that is definitely long enough"}]}]
    talk.reply(talk.send(), "done")
    assert tools(records) == []


def test_a_helper_result_containing_a_closing_tag_is_not_truncated(talk, records):
    talk.user("ask the helper")
    talk.reply(talk.send(), tool="Agent", description="child")
    talk.result([{"type": "text", "text": "Async agent launched successfully."}])
    talk.reply(talk.send(), "It works.")
    answer = "the sample output uses a closing tag </result> and then the actual conclusion about port 5433"
    talk.user("<system-reminder>\n<task-notification>\n<task-id>a2</task-id>\n"
              f"<tool-use-id>toolu_1</tool-use-id>\n<status>completed</status>\n"
              f"<result>{answer}</result>\n</task-notification>\n</system-reminder>")
    talk.reply(talk.send(), "Noted.")
    assert tools(records) == [f'Agent {{"description": "child"}}\n\n{answer}']


EVENTS = [
    {"type": "message_start", "message": {"content": []}}, {"type": "ping"},
    {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "HM"}},
    {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
    {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Решили: "}},
    {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "порт 5433"}},
    {"type": "content_block_start", "index": 2, "content_block": {"type": "tool_use", "id": "t", "name": "Read", "input": {}}},
    {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '{"file_'}},
    {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": 'path": "a"}'}},
    {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {}}, {"type": "message_stop"},
]


@pytest.mark.parametrize("size", [1, 7, 57, 10_000])
def test_a_streamed_answer_cut_anywhere(size):
    data = "".join(f"event: {e['type']}\ndata: {json.dumps(e, ensure_ascii=False)}\n\n" for e in EVENTS).encode()
    answer = Answer(stream=True)
    for start in range(0, len(data), size):
        answer.feed(data[start:start + size])
    content = answer.content()
    assert [b.get("text") for b in content if b["type"] == "text"] == ["Решили: порт 5433"]
    assert content[2]["input"] == {"file_path": "a"} and answer.stop_reason == "tool_use"


def test_a_whole_answer():
    answer = Answer(stream=False)
    answer.feed(b'{"content": [{"type": "text", "text": "hi"}], "stop_')
    answer.feed(b'reason": "end_turn"}')
    assert answer.content() == [{"type": "text", "text": "hi"}] and answer.stop_reason == "end_turn"


# ── A thread the server keeps ─────────────────────────────────────────

def test_the_same_short_words_twice_in_a_thread(capture, records):
    talk = Talk(capture, thread=True)
    talk.ask("start", "Ready.")
    talk.ask("yes", "One.")
    talk.ask("yes", "Two.")
    talk.ask("yes, and more", "Three.")
    assert said(records)[1:] == ["[user]\nyes\n[assistant]\nOne.", "[user]\nyes\n[assistant]\nTwo.",
                                 "[user]\nyes, and more\n[assistant]\nThree."]


def test_a_thread_keeps_the_folder_and_what_was_called(capture, records):
    talk = Talk(capture, thread=True)
    talk.user("look")
    talk.reply(talk.send(), tool="Bash", command="date")
    talk.result("the date is a long line of words")
    talk.reply(talk.send(), "Done.")
    talk.ask("next", "Fine.")
    assert {r["project_id"] for r in records.values()} == {"/work/app"} and len(records) == 3
    assert tools(records) == ['Bash {"command": "date"}\n\nthe date is a long line of words']


def test_a_file_read_in_a_thread_is_only_named(capture, records):
    talk = Talk(capture, thread=True)
    talk.user("look")
    talk.reply(talk.send(), tool="Read", file_path="/work/app/a.py")
    talk.result("the content of the file, a long one")
    talk.reply(talk.send(), "Done.")
    assert not tools(records) and said(records) == ["[user]\nlook\n[assistant]\nDone.\n\nFiles: /work/app/a.py"]


@pytest.mark.parametrize("excluded, kept", [((), True), (("/secret",), False)])
def test_a_thread_begun_before_the_proxy(records, excluded, kept):
    """Its folder is not known: it is recorded only if no folder is to be left out."""
    capture = Capture(lambda r: records.__setitem__(r["session_id"], r), excluded)
    talk = Talk(capture, thread=True)
    talk.messages += [{"role": "user", "content": "old"}, {"role": "assistant", "content": [
        {"type": "tool_use", "id": "toolu_9", "name": "Read", "input": {}}]}]
    talk.calls = 9
    talk.result("maybe a file, so it is not kept")
    turn = talk.send()
    if turn:
        talk.reply(turn, "SERVICE")
    else:
        talk.messages.append({"role": "assistant", "content": []})
    talk.user("new line")
    turn = talk.send()
    assert bool(turn) is kept
    if kept:
        talk.reply(turn, "Yes.")
    assert said(records)[-1:] == (["[user]\nnew line\n[assistant]\nYes."] if kept else [])
    assert not tools(records)


def test_an_excluded_folder_stays_excluded_in_a_thread(records):
    capture = Capture(lambda r: records.__setitem__(r["session_id"], r), ["/work"])
    talk = Talk(capture, thread=True)
    for question in ("one", "two"):
        talk.user(question)
        assert talk.send() is None
        talk.reply(None, "Yes.")
    assert not records and capture.seen == {"excluded folder": 2}


def test_a_request_for_a_name_is_not_a_conversation(capture, records):
    body = {"messages": [{"role": "user", "content": "PRIVATE words"}], "tools": [], "system": "Name it"}
    assert capture.request({"user-agent": "claude-cli/2.1.358 (external, claude-desktop)"}, body) is None
    assert capture.seen == {"service": 1} and "PRIVATE" not in str(capture._forms)


def test_the_folder_of_a_thread_outlives_the_proxy(records, tmp_path):
    kept = tmp_path / "folders.json"

    def proxy(*excluded):
        return Capture(lambda r: records.__setitem__(r["session_id"], r), excluded, kept)

    talk = Talk(proxy(), thread=True)
    talk.ask("one", "Yes.")
    assert kept.stat().st_mode & 0o777 == 0o600 and json.loads(kept.read_text()) == {"s1": "/work/app"}
    talk.capture = proxy()
    talk.ask("two", "Yes.")
    assert [r["project_id"] for r in records.values()] == ["/work/app"] * 2
    talk.capture = proxy("/work")  # and stays left out
    talk.user("three")
    assert talk.send() is None and len(records) == 2


@pytest.mark.parametrize("content", ["{", "[]", '{"s1": 5}'])
def test_a_broken_file_of_folders_does_not_stop_recording(records, tmp_path, content):
    kept = tmp_path / "folders.json"
    kept.write_text(content)
    capture = Capture(lambda r: records.__setitem__(r["session_id"], r), (), kept)
    Talk(capture, thread=True).ask("one", "Yes.")
    assert len(said(records)) == 1 and json.loads(kept.read_text()) == {"s1": "/work/app"}


def test_folders_that_cannot_be_written_do_not_stop_recording(records, tmp_path):
    capture = Capture(lambda r: records.__setitem__(r["session_id"], r), (), tmp_path / "missing" / "folders.json")
    Talk(capture, thread=True).ask("one", "Yes.")
    assert len(said(records)) == 1


def test_only_the_latest_folders_are_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(claude_capture, "_FOLDERS", 2)
    folders = claude_capture.Folders(tmp_path / "f.json")
    for name in "abc":
        folders.put(name, "/x")
    assert json.loads((tmp_path / "f.json").read_text()) == {"b": "/x", "c": "/x"}


def test_a_folder_told_late_is_added_to_earlier_exchanges(capture, records):
    talk = Talk(capture, thread=True)
    environment = talk.messages.pop()
    talk.messages.append({"role": "assistant", "content": []})
    talk.ask("one", "First.")
    talk.ask("two", "Second.")
    assert [r["project_id"] for r in records.values()] == [None, None]
    talk.user("three")
    turn = talk.send(environment)
    assert [r["project_id"] for r in records.values()] == ["/work/app"] * 2
    talk.reply(turn, "Third.")
    assert said(records) == [f"[user]\n{q}\n[assistant]\n{a}." for q, a in
                             (("one", "First"), ("two", "Second"), ("three", "Third"))]
    assert {r["project_id"] for r in records.values()} == {"/work/app"}


def test_a_folder_told_during_the_exchange(capture, records):
    talk = Talk(capture, thread=True)
    environment = talk.messages.pop()
    talk.messages.append({"role": "assistant", "content": []})
    talk.user("one")
    talk.reply(talk.send(), "I look.", tool="Bash", command="ls")
    talk.result("a long enough line of output")
    talk.reply(talk.send(environment), "Done.")
    assert len(said(records)) == 1 and {r["project_id"] for r in records.values()} == {"/work/app"}
