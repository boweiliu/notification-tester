"""Answers to a chat's notification go back into that chat; nothing here reaches a real chat.

The chat is a stand-in: ``send_to_chat`` is replaced by a recorder in the flow tests, and the script it runs is a
throwaway one in the exit-code tests.
"""

from collections.abc import Callable
from pathlib import Path

import pytest
from flask.testing import FlaskClient

from notification_tester import chat_replies, runner
from notification_tester.store import ChatReplyStatus, Interaction, SendRecord


@pytest.fixture
def client(app_state) -> FlaskClient:
    return runner.app.test_client()


class ChatStandIn:
    """Records what would have been sent into chats, and answers with a chosen outcome."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.outcome: tuple[ChatReplyStatus, str] = ("delivered", "Delivered to the chat")

    def __call__(self, chat_id: str, text: str) -> tuple[ChatReplyStatus, str]:
        self.sent.append((chat_id, text))
        return self.outcome


@pytest.fixture
def chat(monkeypatch: pytest.MonkeyPatch) -> ChatStandIn:
    stand_in = ChatStandIn()
    monkeypatch.setattr(chat_replies, "send_to_chat", stand_in)
    # Deliver inline, so each test sees the outcome as soon as the receipt is answered.
    monkeypatch.setattr(runner, "run_in_background", lambda work: work())
    return stand_in


def chat_send_to_open_page(client: FlaskClient, app_state, body: str = "Your report is ready") -> str:
    stream = app_state.live_hub.stream("tab", "Tab")
    assert next(stream).startswith("event: hello\n")
    response = client.post("/api/chat-notifications", json={"message": body, "chat_id": "chat-1"})
    answer = response.get_json()
    assert response.status_code == 201 and answer is not None
    (send,) = [s for s in answer["sends"] if s["device_id"] == "tab"]
    return send["send_id"]


def receipt(client: FlaskClient, send_id: str, **body: object) -> dict:
    response = client.post(f"/api/sends/{send_id}/receipt", json={"device_id": "tab", **body})
    answer = response.get_json()
    assert response.status_code == 200 and answer is not None, answer
    return answer


def test_a_reply_to_a_chat_notification_goes_into_that_chat_and_its_outcome_is_kept(
    client: FlaskClient, app_state, chat: ChatStandIn
) -> None:
    send_id = chat_send_to_open_page(client, app_state)

    receipt(client, send_id, event="reply", action="reply", reply="  Ship it  ")

    assert chat.sent == [("chat-1", 'Reply from my phone to your notification "Your report is ready": Ship it')]
    record = app_state.store.send(send_id)
    assert [(r.text, r.status, r.detail) for r in record.chat_replies] == [
        (chat.sent[0][1], "delivered", "Delivered to the chat")
    ]
    assert [i.reply for i in record.interactions] == ["  Ship it  "]


def test_a_button_tap_on_a_chat_notification_goes_into_the_chat(
    client: FlaskClient, app_state, chat: ChatStandIn
) -> None:
    send_id = chat_send_to_open_page(client, app_state, body="Deploy now?")

    receipt(client, send_id, event="action", action="yes")

    assert chat.sent == [("chat-1", 'Tapped "yes" on your notification "Deploy now?" (from my phone)')]


def test_showing_tapping_the_body_dismissing_or_an_empty_reply_send_nothing_to_the_chat(
    client: FlaskClient, app_state, chat: ChatStandIn
) -> None:
    send_id = chat_send_to_open_page(client, app_state)

    receipt(client, send_id, event="shown")
    receipt(client, send_id, event="clicked")
    receipt(client, send_id, event="reply", action="reply", reply="   ")
    receipt(client, send_id, event="dismissed")

    assert chat.sent == []
    assert app_state.store.send(send_id).chat_replies == ()


def test_a_reply_to_a_send_page_notification_stays_in_the_tester(
    client: FlaskClient, app_state, chat: ChatStandIn
) -> None:
    stream = app_state.live_hub.stream("tab", "Tab")
    assert next(stream).startswith("event: hello\n")
    response = client.post(
        "/api/sends",
        json={"device_ids": ["tab"], "title": "Test", "body": "Hi", "delay_seconds": 0, "via": "live"},
    )
    answer = response.get_json()
    assert answer is not None
    send_id = answer["sends"][0]["send_id"]

    receipt(client, send_id, event="reply", action="reply", reply="hello")

    assert chat.sent == []


def test_a_failed_delivery_is_recorded_and_a_later_answer_gets_its_own_entry(
    client: FlaskClient, app_state, chat: ChatStandIn
) -> None:
    send_id = chat_send_to_open_page(client, app_state)
    chat.outcome = ("chat gone", "The chat no longer exists")
    receipt(client, send_id, event="reply", action="reply", reply="first")
    chat.outcome = ("delivered", "Delivered to the chat")
    receipt(client, send_id, event="reply", action="reply", reply="second")

    statuses = [(r.text.rsplit(": ", 1)[1], r.status) for r in app_state.store.send(send_id).chat_replies]
    assert statuses == [("first", "chat gone"), ("second", "delivered")]


def test_the_quoted_notification_is_shortened_and_flattened() -> None:
    record = SendRecord(
        send_id="s1", device_id="d", device_name="D", via="live", title="t", body="line one\nline two " + "x" * 300,
        delay_seconds=0, created_at="2026-11-04T00:00:00Z", status="accepted", source="chat", chat_id="chat-1",
    )
    text = chat_replies.message_text(record, Interaction(at="now", kind="reply", reply="ok"))
    quoted = text.split('"')[1]
    assert quoted.startswith("line one line two x") and quoted.endswith("...")
    assert len(quoted) == chat_replies.NOTIFICATION_QUOTE_CHARACTERS
    assert text.endswith(": ok")


@pytest.fixture
def fake_message_script(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[int, str], None]:
    """Point send_to_chat at a throwaway script that exits with the given code (and prints a line to stderr)."""

    def make(exit_code: int, stderr_line: str = "") -> None:
        script = tmp_path / "message_chat.py"
        script.write_text(f"import sys\nsys.stderr.write({stderr_line!r})\nsys.exit({exit_code})\n")
        monkeypatch.setattr(chat_replies, "MESSAGE_CHAT_SCRIPT", script)

    return make


@pytest.mark.parametrize(
    ("exit_code", "status"),
    [(0, "delivered"), (7, "blocked"), (8, "chat gone")],
)
def test_send_to_chat_reads_the_message_scripts_exit_code(
    fake_message_script: Callable[[int, str], None], exit_code: int, status: str
) -> None:
    fake_message_script(exit_code, "")
    assert chat_replies.send_to_chat("chat-1", "hi")[0] == status


def test_send_to_chat_reports_a_refusal_with_the_scripts_last_words(
    fake_message_script: Callable[[int, str], None],
) -> None:
    fake_message_script(1, "warming up\nchat is handing off to another agent\n")
    status, detail = chat_replies.send_to_chat("chat-1", "hi")
    assert status == "failed"
    assert detail == "The chat app refused it (exit 1): chat is handing off to another agent"


def test_send_to_chat_passes_the_chat_and_text_as_arguments(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = tmp_path / "seen.txt"
    script = tmp_path / "message_chat.py"
    script.write_text(f"import sys\nopen({str(seen)!r}, 'w').write(repr(sys.argv[1:]))\n")
    monkeypatch.setattr(chat_replies, "MESSAGE_CHAT_SCRIPT", script)
    chat_replies.send_to_chat("chat-9", 'a "quoted" reply')
    assert seen.read_text() == repr(["chat-9", "-m", 'a "quoted" reply'])
