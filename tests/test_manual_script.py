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


def test_duo_manual_script_supports_multiline_closing_question():
    result = parse_manual_script(
        "KADIN [meraklı]:\nİlk replik.\n"
        "ERKEK [şaşırarak]:\nİkinci replik.\n"
        "KADIN [duraksayarak]:\nÜçüncü replik.\n"
        "SORU:\nSizce mantıklı mı?",
        "DUO",
    )
    assert result["duo_script"]["yorum_tetikleyici_soru"] == "Sizce mantıklı mı?"
    assert len(result["duo_script"]["segments"]) == 3


def test_duo_manual_script_rejects_duplicate_empty_question_block():
    with pytest.raises(ManualScriptError, match="yalnız bir kez"):
        parse_manual_script("KADIN: A\nERKEK: B\nSORU:\nSORU: ikinci", "DUO")


def test_duo_manual_script_rejects_speaker_after_closing_question():
    with pytest.raises(ManualScriptError, match="sonunda"):
        parse_manual_script("KADIN: A\nERKEK: B\nSORU:\nSoru\nKADIN: son", "DUO")


def test_solo_manual_script_extracts_multiline_question_without_speaker_guessing():
    result = parse_manual_script("Ana metin.\nSORU:\nSizce doğru mu?", "SOLO_FEMALE")
    assert result["script_state"]["segments"] == [
        {"speaker": "female", "tts_tag": "", "text": "Ana metin."}
    ]
    assert result["script_state"]["yorum_tetikleyici_soru"] == "Sizce doğru mu?"


def test_manual_checkpoint_bypasses_writer_critic_and_selector_but_keeps_fact_gate(monkeypatch):
    import hashlib
    from unittest.mock import patch
    from core import agentic

    state = {
        "segments": [
            {"speaker": "female", "tts_tag": "meraklı", "style": "continue with a softer reflective emphasis", "text": "İlk konu hakkında birkaç önemli ayrıntıyı birlikte değerlendirelim. Çünkü bu değişiklik sürücüler için gerçekten önemli olabilir."},
            {"speaker": "male", "tts_tag": "şaşırarak", "text": "Evet, özellikle maliyet tarafında dikkat edilmesi gereken noktalar var. Bunları doğru kaynaklarla karşılaştırmak gerekiyor."},
            {"speaker": "female", "tts_tag": "düşünceli", "text": "Bir başka önemli ayrıntı da kullanım koşulları ve uzun vadeli etkileri. Herkesin ihtiyacı aynı olmayabilir."},
            {"speaker": "male", "tts_tag": "vurgulu", "text": "Bu nedenle yalnızca başlığa bakarak karar vermek doğru olmaz. Gerçek verileri de mutlaka incelemeliyiz."},
        ],
        "yorum_tetikleyici_soru": "Sizce bu tercih mantıklı mı?",
        "yorum_tetikleyici_soru_speaker": "male",
    }
    text = agentic._senaryo_metni(state)
    checkpoint = {
        "script_state": state,
        "critic": {"status": "manual_user_supplied", "approved": True},
        "selection": None,
        "mode": "DUO",
        "manual_user_supplied": True,
        "manual_script_hash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        # Missing rhythm metadata must trigger the deterministic DUO rhythm gate.
        "detective_state": {"summary": "existing"},
        "hook_state": {"kapak_basliklari": [{"ust": "Başlık", "alt": "Alt başlık"}]},
    }
    with patch.object(agentic, "_script_writer_calistir", side_effect=AssertionError("Writer çağrılmamalı")), \
         patch.object(agentic, "_critic_kontrolu", side_effect=AssertionError("Critic çağrılmamalı")), \
         patch("core.candidate_selection.select_candidates", side_effect=AssertionError("Selector çağrılmamalı")):
        result = agentic.agentic_icerik_uretimi(
            object(), {}, {}, {}, 30, "dengeli", "Autonoe", lambda *_: None,
            approved_checkpoint=checkpoint, defer_tts=True,
        )
    assert result[8]["controlled_pending"] is True
    assert result[8]["checkpoint"]["script_state"] == state
    assert result[3]["status"] == "ready"
    assert result[3]["segments"][-1]["speaker"] == "male"
    assert "softer reflective emphasis" in result[3]["segments"][0]["style"]


def test_manual_solo_checkpoint_also_bypasses_writer_and_critic():
    import hashlib
    from unittest.mock import patch
    from core import agentic

    state = {
        "segments": [{
            "speaker": "female", "tts_tag": "", "text": (
                "Bu modelin kullanım maliyetini değerlendirirken yalnızca ilk satın alma fiyatına bakmamak gerekir. "
                "Bakım giderleri, yakıt tüketimi ve garanti koşulları da toplam maliyeti etkiler. "
                "Bu nedenle karar vermeden önce doğrulanmış verileri karşılaştırmak önemlidir."
            ),
        }],
        "yorum_tetikleyici_soru": "Siz bu tercihi yapar mıydınız?",
    }
    text = agentic._senaryo_metni(state)
    checkpoint = {
        "script_state": state,
        "critic": {"status": "manual_user_supplied", "approved": True},
        "selection": None, "mode": "SOLO_FEMALE", "manual_user_supplied": True,
        "manual_script_hash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "rhythm_check": {"passed": True, "reason": "not_duo"},
        "detective_state": {"summary": "existing"},
        "hook_state": {"kapak_basliklari": [{"ust": "Başlık", "alt": "Alt başlık"}]},
    }
    with patch.object(agentic, "_script_writer_calistir", side_effect=AssertionError("Writer çağrılmamalı")), \
         patch.object(agentic, "_critic_kontrolu", side_effect=AssertionError("Critic çağrılmamalı")):
        result = agentic.agentic_icerik_uretimi(
            object(), {}, {}, {}, 30, "dengeli", "Autonoe", lambda *_: None,
            approved_checkpoint=checkpoint, defer_tts=True,
        )
    assert result[8]["controlled_pending"] is True
    assert result[2]["mode"] == "SOLO_FEMALE"
    assert result[3]["status"] == "ready"


def test_manual_checkpoint_still_fails_closed_on_fact_lock_contradiction():
    import hashlib
    from unittest.mock import patch
    from core import agentic

    state = {
        "segments": [
            {"speaker": "female", "text": "Bu aracın doğrulanmış teknik özelliklerini dikkatle inceleyelim."},
            {"speaker": "male", "text": "Karar vermeden önce kaynaklardaki kesin bilgileri karşılaştıralım."},
        ],
        "yorum_tetikleyici_soru": "Siz ne düşünüyorsunuz?",
    }
    text = agentic._senaryo_metni(state)
    checkpoint = {
        "script_state": state,
        "critic": {"status": "manual_user_supplied", "approved": True},
        "selection": None, "mode": "DUO", "manual_user_supplied": True,
        "manual_script_hash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "rhythm_check": {"passed": True, "reason": "manual_prechecked"},
        "detective_state": {"summary": "existing"},
        "hook_state": {"kapak_basliklari": [{"ust": "Başlık", "alt": "Alt başlık"}]},
    }
    with patch("core.candidate_selection._fact_lock_contradiction", return_value=True), \
         patch.object(agentic, "_script_writer_calistir", side_effect=AssertionError("Writer çağrılmamalı")), \
         patch.object(agentic, "_critic_kontrolu", side_effect=AssertionError("Critic çağrılmamalı")):
        result = agentic.agentic_icerik_uretimi(
            object(), {}, {"facts": []}, {}, 30, "dengeli", "Autonoe", lambda *_: None,
            approved_checkpoint=checkpoint, defer_tts=True,
        )
    assert result[8] == {}
    assert result[3]["status"] == "quality_failed"
    assert result[3]["quality_failure"]["reason"] == "fact_lock_contradiction"


def test_duo_manual_script_preserves_explicit_closing_question_reader():
    result = parse_manual_script(
        "KADIN: İlk replik.\nERKEK: İkinci replik.\nSORU: Sizce doğru mu?\nSORU_OKUYUCU: KADIN",
        "DUO",
    )
    assert result["script_state"]["yorum_tetikleyici_soru_speaker"] == "female"
    assert result["duo_script"]["yorum_tetikleyici_soru_speaker"] == "female"


def test_solo_manual_script_rejects_other_speaker_for_closing_question():
    with pytest.raises(ManualScriptError, match="yalnız mevcut SOLO"):
        parse_manual_script("Ana metin.\nSORU: Sizce doğru mu?\nSORU_OKUYUCU: ERKEK", "SOLO_FEMALE")


def test_manual_script_rejects_closing_question_duplicated_in_a_spoken_turn():
    with pytest.raises(ManualScriptError, match="yalnız SORU bölümünde"):
        parse_manual_script(
            "KADIN: Ana metin.\nERKEK: Sizce doğru mu?\nSORU: Sizce doğru mu?",
            "DUO",
        )


def test_manual_script_parser_preserves_explicit_tts_style_metadata():
    result = parse_manual_script(
        "KADIN [meraklı]: İlk replik.\nTTS_STYLE: continue with a softer reflective emphasis\n"
        "ERKEK [şaşırarak]: İkinci replik.\nSORU: Sizce doğru mu?",
        "DUO",
    )
    assert result["script_state"]["segments"][0]["style"] == "continue with a softer reflective emphasis"


def test_solo_manual_script_accepts_only_its_explicit_matching_preview_speaker():
    result = parse_manual_script(
        "KADIN [meraklı]: Ana metin.\nTTS_STYLE: continue with a softer emphasis\n"
        "SORU: Sizce doğru mu?\nSORU_OKUYUCU: KADIN",
        "SOLO_FEMALE",
    )
    assert result["script_state"]["segments"][0]["speaker"] == "female"
    assert result["script_state"]["segments"][0]["tts_tag"] == "meraklı"
    assert result["script_state"]["segments"][0]["style"] == "continue with a softer emphasis"


def test_explicit_solo_female_mode_overrides_legacy_charon_voice():
    result = parse_manual_script(
        "KADIN: Bu metin kadın sesiyle okunmalı.",
        "SOLO_FEMALE",
        legacy_voice="Charon",
    )
    assert result["script_state"]["segments"][0]["speaker"] == "female"


def test_empty_manual_checkpoint_fails_closed_without_writer_fallback():
    import hashlib
    from unittest.mock import patch
    from core import agentic

    state = {"segments": [], "yorum_tetikleyici_soru": ""}
    text = agentic._senaryo_metni(state)
    checkpoint = {
        "script_state": state,
        "critic": {"status": "manual_user_supplied", "approved": True},
        "selection": None, "mode": "DUO", "manual_user_supplied": True,
        "manual_script_hash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "rhythm_check": {"passed": True, "reason": "manual_prechecked"},
        "detective_state": {"summary": "existing"},
        "hook_state": {"kapak_basliklari": [{"ust": "Başlık", "alt": "Alt başlık"}]},
    }
    with patch.object(agentic, "_script_writer_calistir", side_effect=AssertionError("Writer çağrılmamalı")), \
         patch.object(agentic, "_critic_kontrolu", side_effect=AssertionError("Critic çağrılmamalı")):
        result = agentic.agentic_icerik_uretimi(
            object(), {}, {}, {}, 30, "dengeli", "Autonoe", lambda *_: None,
            approved_checkpoint=checkpoint, defer_tts=True,
        )
    assert result[3]["status"] == "quality_failed"
    assert result[3]["quality_failure"]["reason"] == "manual_script_empty"
