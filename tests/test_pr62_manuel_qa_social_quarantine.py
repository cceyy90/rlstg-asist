"""PR #62 — MANUEL QA gate: social-only findings cannot masquerade as core failures."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456789:test-only-token-value")
os.environ.setdefault("TELEGRAM_CHAT_ID", "42")
os.environ.setdefault("GEMINI_API_KEY", "test-only-not-a-real-key")

from core.controlled_pipeline import ControlledPipeline  # noqa: E402
from core import pipeline as pipeline_core  # noqa: E402


def _qa(**overrides):
    state = {
        "overall": "PASS",
        "regeneration_targets": [],
        "qa_unavailable": False,
    }
    state.update(overrides)
    return state


def test_pr62_manuel_qa_pass_core_pass_oldugunda_sosyal_hedefi_kabul_eder():
    state = _qa(
        overall="FAIL",
        regeneration_targets=["CAPTION_FAIL", "THREADS_FAIL", "COVER_FAIL"],
        caption_check="FAIL: caption format is outside the allowed length",
        threads_check="FAIL: Threads text repeats the opening",
        cover_check="FAIL: selected cover title is not suitable",
        social_asset_status={
            "caption": {"status": "QUARANTINE_ASSET"},
            "threads": {"status": "QUARANTINE_ASSET"},
        },
        cover_asset_status={"status": "UNVERIFIED"},
    )
    assert ControlledPipeline._qa_state_passed(state) is True


def test_pr62_manuel_qa_eksik_sosyal_kontrolleri_karantina_kapsaminda_tutar():
    state = _qa(
        missing_required_checks={
            "caption": ["caption_check", "hashtag_check"],
            "threads": ["threads_check"],
        },
        overall="FAIL",
        overall_model="PASS",
        social_asset_status={
            "caption": {"status": "QUARANTINE_ASSET"},
            "threads": {"status": "QUARANTINE_ASSET"},
        },
    )
    assert ControlledPipeline._qa_state_passed(state) is True


def test_pr62_manuel_qa_sosyal_hedef_listesi_cekirdek_faili_gizleyemez():
    state = _qa(
        overall="FAIL",
        regeneration_targets=["CAPTION_FAIL"],
        caption_check="FAIL: caption format",
        fact_check="FAIL: unsupported factual claim",
    )
    assert ControlledPipeline._qa_state_passed(state) is False


def test_pr62_manuel_qa_qa_unavailable_sosyal_hedef_ile_atlanamaz():
    state = _qa(
        overall="FAIL",
        regeneration_targets=["THREADS_FAIL"],
        threads_check="FAIL: format",
        qa_unavailable=True,
    )
    assert ControlledPipeline._qa_state_passed(state) is False


def test_pr62_manuel_qa_bilinmeyen_hedef_fail_closed_kalir():
    state = _qa(
        overall="FAIL",
        regeneration_targets=["CAPTION_FAIL", "VOICEOVER_FAIL"],
        caption_check="FAIL: caption format",
    )
    assert ControlledPipeline._qa_state_passed(state) is False

def test_pr62_manuel_qa_kapak_only_fail_dogrulanmamis_kapakla_devam_eder():
    state = _qa(
        overall="PASS",
        regeneration_targets=["COVER_FAIL"],
        cover_check="FAIL: cover title is unsuitable",
        cover_asset_status={"status": "UNVERIFIED"},
    )
    assert ControlledPipeline._qa_state_passed(state) is True


def test_pr62_manuel_qa_sosyal_fail_karantina_kaniti_olmadan_kabul_edilmez():
    state = _qa(
        overall="FAIL",
        regeneration_targets=["THREADS_FAIL"],
        threads_check="FAIL: Threads format",
    )
    assert ControlledPipeline._qa_state_passed(state) is False


def test_pr67_gerekcesiz_genel_fail_sadece_bos_sosyal_karantinayla_gecemez():
    state = _qa(
        overall="FAIL",
        regeneration_targets=[],
        social_asset_status={
            "threads": {"status": "QUARANTINE_ASSET", "reason": "empty_social_output"},
        },
    )
    assert ControlledPipeline._qa_state_passed(state) is False


def test_pr69_empty_threads_quarantine_after_pre_quarantine_pass_is_nonblocking():
    state, _caption, threads = ControlledPipeline._quarantine_social_qa_outputs(
        _qa(overall="PASS"),
        {"reels_aciklamasi": "Geçerli caption", "reels_hashtagleri": []},
        {"threads_aciklamasi": ""},
    )
    assert threads == {"threads_aciklamasi": ""}
    assert state["overall_model"] == "PASS"
    assert state["overall"] == "FAIL"
    assert state["social_asset_status"]["threads"]["checks"] == ["threads_check"]
    assert ControlledPipeline._qa_state_passed(state) is True


def test_pr69_missing_social_check_cannot_hide_pre_quarantine_general_fail():
    state = _qa(
        overall="FAIL",
        overall_model="FAIL",
        regeneration_targets=[],
        missing_required_checks={"threads": ["threads_check"]},
        social_asset_status={
            "threads": {"status": "QUARANTINE_ASSET", "checks": ["threads_check"]},
        },
    )
    assert ControlledPipeline._qa_state_passed(state) is False


def test_pr69_empty_social_quarantine_cannot_hide_pre_quarantine_core_fail():
    state = _qa(
        overall="FAIL",
        overall_model="FAIL",
        regeneration_targets=[],
        social_asset_status={
            "threads": {
                "status": "QUARANTINE_ASSET",
                "checks": ["threads_check"],
            },
        },
    )
    assert ControlledPipeline._qa_state_passed(state) is False


def test_pr62_manuel_qa_reddedilen_sosyal_metni_karantinaya_alir():
    state = {
        "overall": "FAIL",
        "regeneration_targets": ["CAPTION_FAIL", "THREADS_FAIL"],
        "caption_check": "FAIL: caption length is invalid",
        "hashtag_check": "FAIL: hashtag format is invalid",
        "threads_check": "FAIL: Threads repeats the caption",
    }
    pending = {"caption": set(), "threads": set()}
    pipeline_core._qa_sosyal_retleri_guncelle(
        pending, state, state["regeneration_targets"],
    )
    state, caption, threads = pipeline_core._qa_sosyal_karantinayi_uygula(
        state, pending,
        {"reels_aciklamasi": "rejected caption", "reels_hashtagleri": ["#bad"]},
        {"threads_aciklamasi": "rejected Threads"},
    )
    assert caption == {"reels_aciklamasi": "", "reels_hashtagleri": []}
    assert threads == {"threads_aciklamasi": ""}
    assert state["social_asset_status"]["caption"]["status"] == "QUARANTINE_ASSET"
    assert state["social_asset_status"]["threads"]["status"] == "QUARANTINE_ASSET"

def test_pr62_manuel_qa_format_fail_hedefi_acik_karantinaya_alir():
    state = _qa(
        overall="PASS",
        regeneration_targets=["CAPTION_FAIL"],
        caption_check="FAIL: caption format is invalid",
    )
    state, caption, threads = ControlledPipeline._quarantine_social_qa_outputs(
        state,
        {"reels_aciklamasi": "rejected", "reels_hashtagleri": ["#bad"]},
        {"threads_aciklamasi": "still valid"},
    )
    assert caption == {"reels_aciklamasi": "", "reels_hashtagleri": []}
    assert threads == {"threads_aciklamasi": "still valid"}
    assert state["social_asset_status"]["caption"]["status"] == "QUARANTINE_ASSET"
