import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456789:test-only-token-value")

from telegram.vds_bot import chat_allowed, parse_message


def test_video_with_caption():
    msg = {"video": {"file_id": "F1"}, "caption": " Kia EV3 "}
    assert parse_message(msg, 5) == {"type": "video", "file_id": "F1", "filename": "telegram_5.mp4", "note": "Kia EV3"}


def test_video_document():
    msg = {"document": {"file_id": "F2", "mime_type": "video/mp4", "file_name": "a.mp4"}}
    assert parse_message(msg, 6)["filename"] == "a.mp4"


def test_text_and_start():
    assert parse_message({"text": "merhaba"}, 7) == {"type": "text", "text": "merhaba"}
    assert parse_message({"text": "/start"}, 8) is None
    assert parse_message({"document": {"file_id": "x", "mime_type": "application/pdf"}}, 9) is None


def test_allowlist(monkeypatch):
    monkeypatch.delenv("ALLOWED_CHAT_IDS", raising=False)
    assert chat_allowed(1)
    monkeypatch.setenv("ALLOWED_CHAT_IDS", "42, 99")
    assert chat_allowed(42) and not chat_allowed(7)
