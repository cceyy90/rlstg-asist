"""Validated user-authored voiceover input for controlled production sessions.

This adapter only converts a human-readable script into the existing script
checkpoint shape. It does not call models, TTS, QA, or rendering.
"""
from __future__ import annotations

import re
from typing import Any


_SPEAKER = re.compile(r"^\s*(KADIN|ERKEK)\s*(?:\[([^\]]{1,48})\])?\s*:\s*(.*)$", re.I)
_QUESTION = re.compile(r"^\s*SORU\s*:\s*(.*)$", re.I)
_QUESTION_SPEAKER = re.compile(r"^\s*SORU_OKUYUCU\s*:\s*(KADIN|ERKEK)\s*$", re.I)
_TTS_STYLE = re.compile(r"^\s*TTS_STYLE\s*:\s*(.+)$", re.I)


class ManualScriptError(ValueError):
    """The supplied script cannot be mapped safely to the current voice mode."""


def parse_manual_script(text: str, mode: str, *, legacy_voice: str = "Autonoe") -> dict[str, Any]:
    raw = str(text or "").strip()
    if not raw:
        raise ManualScriptError("Seslendirme metni boş olamaz.")
    mode = str(mode or "").strip().upper()
    if mode in {"SOLO", "SOLO_FEMALE", "SOLO_MALE"}:
        # An explicit SOLO mode always wins over the legacy voice fallback.
        speaker = "male" if mode == "SOLO_MALE" else (
            "female" if mode == "SOLO_FEMALE" else
            ("male" if str(legacy_voice).lower() == "charon" else "female")
        )
        spoken_lines: list[str] = []
        question_lines: list[str] = []
        question_seen = False
        question_active = False
        question_speaker = speaker
        solo_style = ""
        solo_tag = ""
        for line_no, line in enumerate(raw.splitlines(), 1):
            qmatch = _QUESTION.match(line)
            if qmatch:
                if question_seen:
                    raise ManualScriptError("SORU bölümü yalnız bir kez kullanılabilir.")
                question_seen = True
                question_active = True
                if qmatch.group(1).strip():
                    question_lines.append(qmatch.group(1).strip())
                continue
            style_match = _TTS_STYLE.match(line)
            if style_match:
                if question_active or not spoken_lines:
                    raise ManualScriptError("TTS_STYLE yalnız ana SOLO repliğinden sonra kullanılabilir.")
                solo_style = "; ".join(filter(None, [solo_style, style_match.group(1).strip()]))
                continue
            if line.strip().upper().startswith("TTS_STYLE:"):
                raise ManualScriptError("TTS_STYLE boş olamaz.")
            if line.strip().upper().startswith("SORU_OKUYUCU:") and not _QUESTION_SPEAKER.match(line):
                raise ManualScriptError("SORU_OKUYUCU yalnız KADIN veya ERKEK olabilir.")
            speaker_match = _QUESTION_SPEAKER.match(line)
            if speaker_match:
                if not question_active:
                    raise ManualScriptError("SORU_OKUYUCU yalnız SORU bölümünden sonra kullanılabilir.")
                requested = "female" if speaker_match.group(1).upper() == "KADIN" else "male"
                if requested != speaker:
                    raise ManualScriptError("SOLO kapanış sorusunu yalnız mevcut SOLO konuşmacısı okuyabilir.")
                question_speaker = requested
                continue
            speaker_match = _SPEAKER.match(line)
            if speaker_match:
                labelled_speaker = "female" if speaker_match.group(1).upper() == "KADIN" else "male"
                if labelled_speaker != speaker:
                    raise ManualScriptError("SOLO konuşmacı etiketi seçili SOLO moduyla uyuşmuyor.")
                if question_active:
                    raise ManualScriptError("SORU bölümünden sonra yeni SOLO repliği başlayamaz.")
                tag = (speaker_match.group(2) or "").strip()
                if tag and solo_tag and tag != solo_tag:
                    raise ManualScriptError("SOLO metninde tek bir konuşma etiketi kullanın.")
                solo_tag = tag or solo_tag
                if speaker_match.group(3).strip():
                    spoken_lines.append(speaker_match.group(3).strip())
                continue
            if question_active:
                question_lines.append(line.strip())
            elif line.strip():
                # SOLO remains a single exact speaker turn; no speaker inference.
                spoken_lines.append(line.strip())
        spoken = "\n".join(spoken_lines).strip()
        question = " ".join(item for item in question_lines if item).strip()
        if not spoken and not question:
            raise ManualScriptError("Seslendirilecek metin boş olamaz.")
        if question and not question.endswith(("?", "؟")):
            question += "?"
        if question and any(" ".join(item["text"].split()).casefold() == " ".join(question.split()).casefold()
                            for item in ([{"text": spoken}] if spoken else [])):
            raise ManualScriptError("Kapanış sorusu ana metinde tekrar edilmemeli; yalnız SORU bölümünde bulunmalı.")
        solo_segment = {"speaker": speaker, "tts_tag": solo_tag, "text": spoken}
        if solo_style:
            solo_segment["style"] = solo_style
        segments = [solo_segment] if spoken else []
        script_state = {"segments": segments, "yorum_tetikleyici_soru": question,
                        "yorum_tetikleyici_soru_speaker": question_speaker}
        full_text = f"{spoken} {question}".strip()
        return {"mode": "SOLO_MALE" if speaker == "male" else "SOLO_FEMALE",
                "script_state": script_state,
                "duo_script": {"segments": segments, "yorum_tetikleyici_soru": question,
                               "yorum_tetikleyici_soru_speaker": question_speaker},
                "text": full_text}
    if mode != "DUO":
        raise ManualScriptError("Mevcut ses modu doğrulanamadı; güvenli biçimde devam edilemiyor.")

    segments: list[dict[str, str]] = []
    question_lines: list[str] = []
    question_seen = False
    question_active = False
    question_speaker = None
    active = None
    for line_no, line in enumerate(raw.splitlines(), 1):
        if not line.strip():
            continue
        qmatch = _QUESTION.match(line)
        if qmatch:
            if question_seen:
                raise ManualScriptError("SORU bölümü yalnız bir kez kullanılabilir.")
            question_seen = True
            question_active = True
            active = None
            if qmatch.group(1).strip():
                question_lines.append(qmatch.group(1).strip())
            continue
        style_match = _TTS_STYLE.match(line)
        if style_match:
            if question_active or active is None:
                raise ManualScriptError("TTS_STYLE yalnız konuşmacı repliğinden sonra kullanılabilir.")
            active["style"] = "; ".join(filter(None, [str(active.get("style") or "").strip(), style_match.group(1).strip()]))
            continue
        if line.strip().upper().startswith("TTS_STYLE:"):
            raise ManualScriptError("TTS_STYLE boş olamaz.")
        if line.strip().upper().startswith("SORU_OKUYUCU:") and not _QUESTION_SPEAKER.match(line):
            raise ManualScriptError("SORU_OKUYUCU yalnız KADIN veya ERKEK olabilir.")
        question_speaker_match = _QUESTION_SPEAKER.match(line)
        if question_speaker_match:
            if not question_active:
                raise ManualScriptError("SORU_OKUYUCU yalnız SORU bölümünden sonra kullanılabilir.")
            question_speaker = "female" if question_speaker_match.group(1).upper() == "KADIN" else "male"
            continue
        match = _SPEAKER.match(line)
        if match:
            if question_active:
                raise ManualScriptError("SORU bölümü DUO metninin sonunda bulunmalıdır.")
            speaker = "female" if match.group(1).upper() == "KADIN" else "male"
            tag = (match.group(2) or "").strip()
            body = match.group(3).strip()
            active = {"speaker": speaker, "tts_tag": tag, "text": body}
            segments.append(active)
            continue
        if question_active:
            question_lines.append(line.strip())
            continue
        if active is None:
            raise ManualScriptError(
                f"{line_no}. satır konuşmacı etiketi olmadan başladı. DUO metninde her bölüm KADIN: veya ERKEK: ile başlamalı."
            )
        active["text"] = (active["text"] + " " + line.strip()).strip()

    segments = [item for item in segments if item["text"].strip()]
    question = " ".join(item for item in question_lines if item).strip()
    if not segments:
        raise ManualScriptError("DUO metninde seslendirilecek replik bulunamadı.")
    speakers = {item["speaker"] for item in segments}
    if speakers != {"female", "male"}:
        raise ManualScriptError("DUO metninde hem KADIN hem ERKEK konuşmacı bulunmalı.")
    if question and not question.endswith(("?", "؟")):
        question += "?"
    normalized_question = " ".join(question.split()).casefold()
    if normalized_question and any(
        " ".join(item["text"].split()).casefold() == normalized_question for item in segments
    ):
        raise ManualScriptError("Kapanış sorusu bir replikte tekrar edilmemeli; yalnız SORU bölümünde bulunmalı.")
    spoken = " ".join(item["text"] for item in segments)
    if question and question_speaker is None:
        last_speaker = segments[-1]["speaker"]
        question_speaker = "male" if last_speaker == "female" else "female"
    full_text = f"{spoken} {question}".strip()
    duo_script = {"segments": segments, "yorum_tetikleyici_soru": question,
                  "yorum_tetikleyici_soru_speaker": question_speaker}
    return {"mode": "DUO", "script_state": {"segments": segments, "yorum_tetikleyici_soru": question,
                                               "yorum_tetikleyici_soru_speaker": question_speaker},
            "duo_script": duo_script, "text": full_text}
