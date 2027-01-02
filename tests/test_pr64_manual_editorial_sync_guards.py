"""PR #64 — narrow editorial, manual script and deterministic QA guards."""
from pathlib import Path
from unittest.mock import Mock, patch

from core import pipeline as pipeline_core
from core.candidate_selection import _fact_lock_contradiction
from core.controlled_pipeline import ControlledPipeline


def test_pr64_fact_lock_veto_only_catches_explicit_opposite_state():
    fact = {"facts": [{"status": "VERIFIED", "fact": "Kapı açık."}]}
    assert _fact_lock_contradiction(
        {"segments": [{"text": "Kapı kapalı."}]}, fact,
    ) is True
    assert _fact_lock_contradiction(
        {"segments": [{"text": "Kapı açık."}]}, fact,
    ) is False
    assert _fact_lock_contradiction(
        {"segments": [{"text": "Kapı kapalı mı?"}]}, fact,
    ) is False


def test_pr64_fact_lock_veto_ignores_unverified_or_conflicting_sources():
    unverified = {"facts": [{"status": "INFERENCE", "fact": "Kapı açık."}]}
    conflicting = {"facts": [
        {"status": "VERIFIED", "fact": "Kapı açık."},
        {"status": "OBSERVED", "fact": "Kapı kapalı."},
    ]}
    script = {"segments": [{"text": "Kapı kapalı."}]}
    assert _fact_lock_contradiction(script, unverified) is False
    assert _fact_lock_contradiction(script, conflicting) is False


def test_pr64_manual_social_normalizers_keep_deterministic_limits():
    caption = pipeline_core._caption_state_normalize({
        "reels_aciklamasi": "x" * (pipeline_core.CAPTION_AZAM_KARAKTER + 80),
        "reels_hashtagleri": ["#Oto", "#oto", "#Test", "#Araba"],
    })
    threads = pipeline_core._threads_state_normalize("x" * 700)
    assert len(caption["reels_aciklamasi"]) <= pipeline_core.CAPTION_AZAM_KARAKTER
    assert len(caption["reels_hashtagleri"]) == 3
    assert len(threads["threads_aciklamasi"]) == 500


def test_pr64_manual_word_count_warning_is_visible_but_not_a_block():
    from telegram.controlled_pipeline_worker import _script_text

    rendered = _script_text({
        "duo_plan": {"mode": "DUO"},
        "duo_script": {"segments": [
            {"speaker": "female", "text": "Kısa metin.", "tts_tag": ""},
        ]},
        "checkpoint": {
            "manual_word_count_warning": {
                "word_count": 2, "target": 150, "minimum": 135, "maximum": 165,
            },
        },
    })
    assert "MANUEL METİN UZUNLUK BİLGİSİ" in rendered
    assert "2 kelime" in rendered
    assert "onayı engellemez" in rendered


def test_pr64_selected_story_angle_reaches_script_agent_unchanged(tmp_path):
    editorial = {
        "core_story": "Kullanıcının seçtiği ana açı",
        "discussion_territory": "Kullanıcının tartışma ekseni",
        "selection_rationale": "Kullanıcı seçimi",
    }
    story = {"editorial_state": editorial, "context_hashes": {"locked": "hash"}}
    manifest = {
        "session_id": "pr64-angle",
        "revision": 9,
        "status": "METIN_ONAYI_BEKLIYOR",
        "metadata": {
            "controlled_pipeline": True, "production_notes": "Fiyat iddiası ekleme.",
            "sure_saniye": 30, "legacy_voice": "Autonoe",
        },
        "approvals": {"story": {"approved": True}},
        "artifacts": {},
    }
    store = Mock()
    store.read.return_value = manifest
    store.invalidate_artifacts.return_value = manifest
    store.register_artifact.return_value = {
        **manifest, "artifacts": {"text": {"sha256": "text-hash"}},
    }
    flow = ControlledPipeline(store)
    flow._require_artifact_approval = Mock()
    flow._verify_story_context = Mock()
    flow._load_json = Mock(side_effect=lambda _sid, name: {
        "story": story,
        "video_state": {"video": "evidence"},
        "fact_state": {"facts": []},
        "editorial_state": editorial,
    }[name])
    flow._register_json = Mock(return_value=manifest)
    flow._store_bytes = Mock(return_value=tmp_path / "text.txt")

    generated = (
        {"seslendirme_metni": "Kullanıcının seçtiği açı."},
        "writer-model",
        {"mode": "DUO"},
        {"segments": [{"speaker": "female", "text": "Kullanıcının seçtiği açı."}]},
        False, None, "DUO", "",
        {"controlled_pending": True, "checkpoint": {"critic": {"approved": True}}},
    )
    with patch("core.controlled_pipeline.agentic_icerik_uretimi", return_value=generated) as agentic:
        result = flow.run_script("pr64-angle", object(), force=True)

    assert result["text_hash"] == "text-hash"
    assert agentic.call_args.args[3] is editorial
    assert agentic.call_args.kwargs["production_notes"].startswith("Fiyat iddiası ekleme.")
    assert agentic.call_args.kwargs["defer_tts"] is True
