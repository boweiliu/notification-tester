"""Answers to a chat's notification, carried back into the chat that sent it.

A chat's notification (``POST /api/chat-notifications``) names its chat. When a device reports a reply or a button
tap on one, the answer is sent into that chat as a message, through the workspace's own
``system/scripts/message_chat.py`` (the chat app's send route), so the agent sees it as the user's next message.
The script can block until the agent's harness accepts the text, so callers run it off the request thread.
"""

import subprocess
from pathlib import Path

from notification_tester.store import ChatReply, ChatReplyStatus, Interaction, SendRecord

# Relative to the repo root, which the app runs from.
# own-process: other-tier -- the sender is the workspace's bare-tier message_chat.py, which
# only runs as python3 <path>; importing it would tie this app to the root venv it is not in,
# and its exit codes are the status this app records.
MESSAGE_CHAT_SCRIPT = Path("system/scripts/message_chat.py")
# The script waits for the harness to accept the text; a chat that takes longer than this is reported as failed.
SEND_TIMEOUT_SECONDS = 180
NOTIFICATION_QUOTE_CHARACTERS = 120

# message_chat.py's exit codes, as the status recorded on the send.
_OUTCOMES: dict[int, tuple[ChatReplyStatus, str]] = {
    0: ("delivered", "Delivered to the chat"),
    7: ("blocked", "Delivered, but the chat is waiting on a dialog"),
    8: ("chat gone", "The chat no longer exists"),
}


def is_answer_for_chat(record: SendRecord, interaction: Interaction) -> bool:
    """Whether this interaction should go back to a chat: a reply or a button tap on a chat's notification."""
    if record.source != "chat" or not record.chat_id:
        return False
    if interaction.kind == "reply":
        return bool(interaction.reply.strip())
    return interaction.kind == "action"


def message_text(record: SendRecord, interaction: Interaction) -> str:
    """What the chat receives: the answer, with the notification it answers so the agent knows what it refers to."""
    quoted = " ".join(record.body.split())
    if len(quoted) > NOTIFICATION_QUOTE_CHARACTERS:
        quoted = quoted[: NOTIFICATION_QUOTE_CHARACTERS - 3].rstrip() + "..."
    on = f'your notification "{quoted}"' if quoted else "your notification"
    if interaction.kind == "reply":
        return f"Reply from my phone to {on}: {interaction.reply.strip()}"
    return f'Tapped "{interaction.action}" on {on} (from my phone)'


def pending_reply(at: str, text: str) -> ChatReply:
    return ChatReply(at=at, text=text, status="sending")


def send_to_chat(chat_id: str, text: str) -> tuple[ChatReplyStatus, str]:
    """Send ``text`` into the chat; answers (status, detail) for the record."""
    try:
        result = subprocess.run(
            ["python3", str(MESSAGE_CHAT_SCRIPT), chat_id, "-m", text],
            capture_output=True,
            text=True,
            timeout=SEND_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return "failed", f"The chat did not take the message within {SEND_TIMEOUT_SECONDS} s"
    except OSError as error:
        return "failed", f"Could not run the chat message script: {error}"
    if result.returncode in _OUTCOMES:
        return _OUTCOMES[result.returncode]
    said = (result.stderr or result.stdout).strip().splitlines()
    return "failed", f"The chat app refused it (exit {result.returncode})" + (f": {said[-1]}" if said else "")
