import pytest

from core.manual_script import ManualScriptError, parse_manual_script


def test_solo_manual_script_is_kept_as_one_exact_turn():
    text = "Fiyatı 1.250.000 TL olarak düzelt."
    result = parse_manual_script(text, "SOLO_FEMALE")
    assert result["text"] == text
    assert result["script_state"]["segments"] == [
        {"speaker": "female", "tts_tag": "", "text": text}
    ]


def test_duo_manual_script_preserves_speakers_tags_and_closing_question():
    result = parse_manual_script(
        "KADIN [meraklı]:\nBu araç gerçekten bu fiyata mı?\n"
        "ERKEK [şaşırarak]:\nEvet, ama önemli bir ayrıntı var.\n"
        "SORU: Sizce mantıklı mı",
        "DUO",
    )
    assert result["duo_script"]["segments"] == [
        {"speaker": "female", "tts_tag": "meraklı", "text": "Bu araç gerçekten bu fiyata mı?"},
        {"speaker": "male", "tts_tag": "şaşırarak", "text": "Evet, ama önemli bir ayrıntı var."},
    ]
    assert result["duo_script"]["yorum_tetikleyici_soru"] == "Sizce mantıklı mı?"
    assert result["text"].endswith("Sizce mantıklı mı?")


@pytest.mark.parametrize("text", [
    "Sadece etiketsiz DUO metni", "KADIN: Tek konuşmacı var.",
    "KADIN: Merhaba.\nERKEK: Selam.\nSORU: Bir?\nSORU: İki?",
])
def test_duo_rejects_ambiguous_or_incomplete_structure(text):
    with pytest.raises(ManualScriptError):
        parse_manual_script(text, "DUO")


def test_manual_script_requires_explicit_duo_speaker_labels():
    with pytest.raises(ManualScriptError, match="KADIN: veya ERKEK:"):
        parse_manual_script("Merhaba, bu araç çok iyi.", "DUO")
