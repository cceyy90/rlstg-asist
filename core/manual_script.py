"""Validated user-authored voiceover input for controlled production sessions.

This adapter only converts a human-readable script into the existing script
checkpoint shape. It does not call models, TTS, QA, or rendering.
"""
from __future__ import annotations

import re
from typing import Any


_SPEAKER = re.compile(r"^\s*(KADIN|ERKEK)\s*(?:\[([^\]]{1,48})\])?\s*:\s*(.*)$", re.I)
_QUESTION = re.compile(r"^\s*SORU\s*:\s*(.*)$", re.I)


class ManualScriptError(ValueError):
    """The supplied script cannot be mapped safely to the current voice mode."""


def parse_manual_script(text: str, mode: str, *, legacy_voice: str = "Autonoe") -> dict[str, Any]:
    raw = str(text or "").strip()
    if not raw:
        raise ManualScriptError("Seslendirme metni boş olamaz.")
    mode = str(mode or "").strip().upper()
    if mode in {"SOLO", "SOLO_FEMALE", "SOLO_MALE"}:
        speaker = "male" if mode == "SOLO_MALE" or str(legacy_voice).lower() == "charon" else "female"
        # Plain SOLO input remains plain speech; never guess stage directions.
        segments = [{"speaker": speaker, "tts_tag": "", "text": raw}]
        script_state = {"segments": segments, "yorum_tetikleyici_soru": ""}
        return {"mode": "SOLO_MALE" if speaker == "male" else "SOLO_FEMALE",
                "script_state": script_state, "duo_script": {"segments": segments, "yorum_tetikleyici_soru": ""},
                "text": raw}
    if mode != "DUO":
        raise ManualScriptError("Mevcut ses modu doğrulanamadı; güvenli biçimde devam edilemiyor.")

    segments: list[dict[str, str]] = []
    question = ""
    active = None
    for line_no, line in enumerate(raw.splitlines(), 1):
        if not line.strip():
            continue
        qmatch = _QUESTION.match(line)
        if qmatch:
            if question:
                raise ManualScriptError("SORU bölümü yalnız bir kez kullanılabilir.")
            question = qmatch.group(1).strip()
            active = None
            continue
        match = _SPEAKER.match(line)
        if match:
            speaker = "female" if match.group(1).upper() == "KADIN" else "male"
            tag = (match.group(2) or "").strip()
            body = match.group(3).strip()
            if not body:
                active = {"speaker": speaker, "tts_tag": tag, "text": ""}
                segments.append(active)
            else:
                active = {"speaker": speaker, "tts_tag": tag, "text": body}
                segments.append(active)
            continue
        if active is None:
            raise ManualScriptError(
                f"{line_no}. satır konuşmacı etiketi olmadan başladı. DUO metninde her bölüm KADIN: veya ERKEK: ile başlamalı."
            )
        active["text"] = (active["text"] + " " + line.strip()).strip()

    segments = [item for item in segments if item["text"].strip()]
    if not segments:
        raise ManualScriptError("DUO metninde seslendirilecek replik bulunamadı.")
    speakers = {item["speaker"] for item in segments}
    if speakers != {"female", "male"}:
        raise ManualScriptError("DUO metninde hem KADIN hem ERKEK konuşmacı bulunmalı.")
    if question and not question.endswith(("?", "؟")):
        question += "?"
    spoken = " ".join(item["text"] for item in segments)
    full_text = f"{spoken} {question}".strip()
    duo_script = {"segments": segments, "yorum_tetikleyici_soru": question}
    return {"mode": "DUO", "script_state": {"segments": segments, "yorum_tetikleyici_soru": question},
            "duo_script": duo_script, "text": full_text}
