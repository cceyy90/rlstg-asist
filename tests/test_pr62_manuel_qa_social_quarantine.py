"""PR #62 — MANUEL QA gate: social-only findings cannot masquerade as core failures."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456789:test-only-token-value")
os.environ.setdefault("TELEGRAM_CHAT_ID", "42")
os.environ.setdefault("GEMINI_API_KEY", "test-only-not-a-real-key")

from core.controlled_pipeline import ControlledPipeline  # noqa: E402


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
