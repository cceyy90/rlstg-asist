"""PR #63 — direct MANUEL social text edits and package integrity."""
import os
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456789:test-only-token-value")
os.environ.setdefault("TELEGRAM_CHAT_ID", "42")
os.environ.setdefault("GEMINI_API_KEY", "test-only-not-a-real-key")

from core.controlled_pipeline import ControlledPipeline  # noqa: E402


def _flow():
    store = Mock()
    store.read.return_value = {
        "session_id": "session-63",
        "revision": 7,
        "status": "THREADS_BEKLIYOR",
        "metadata": {"controlled_pipeline": True},
    }
    store.update_stage_feedback.return_value = {"revision": 8}
    flow = ControlledPipeline(store)
    flow._load_json = Mock(return_value={"model_threads": "gemini-2.5"})
    flow._apply_threads_candidate = Mock(return_value={"qa_pass": True})
    return flow, store


def test_pr63_manual_caption_is_normalized_and_keeps_hashtags_separate():
    flow, store = _flow()

    result = flow.set_manual_caption(
        "session-63", object(), "Güçlü açıklama metni #Otomobil #Test",
        task_id="caption-task-63",
    )

    assert result["qa_pass"] is True
    store.update_stage_feedback.assert_called_once_with(
        "session-63", 7, "caption", "Güçlü açıklama metni #Otomobil #Test",
    )
    call = flow._apply_threads_candidate.call_args
    assert call.args[2] is None
    assert call.kwargs["candidate_caption"] == {
        "reels_aciklamasi": "Güçlü açıklama metni",
        "reels_hashtagleri": ["#Otomobil", "#Test"],
    }
    assert call.kwargs["task_id"] == "caption-task-63"


def test_pr63_manual_threads_is_normalized_and_does_not_touch_tts():
    flow, store = _flow()

    result = flow.set_manual_threads(
        "session-63", object(), "Threads için benim yazdığım metin",
        task_id="threads-task-63",
    )

    assert result["qa_pass"] is True
    store.update_stage_feedback.assert_called_once_with(
        "session-63", 7, "threads", "Threads için benim yazdığım metin",
    )
    call = flow._apply_threads_candidate.call_args
    assert call.args[2]["threads_aciklamasi"] == "Threads için benim yazdığım metin"
    assert call.args[3] == "manual"
    assert call.kwargs["task_id"] == "threads-task-63"


@pytest.mark.parametrize("method", ["set_manual_caption", "set_manual_threads"])
def test_pr63_manual_social_text_rejects_empty_input(method):
    flow, store = _flow()
    with pytest.raises(ValueError, match="boş"):
        getattr(flow, method)("session-63", object(), "   ")
    store.update_stage_feedback.assert_not_called()

def test_pr69_untouched_quarantined_threads_preserves_existing_text_on_caption_edit():
    previous_caption = {"reels_aciklamasi": "Eski caption", "reels_hashtagleri": ["#eski"]}
    previous_threads = {"threads_aciklamasi": "Önceden onaylanmış Threads"}
    qa = {
        "social_asset_status": {
            "threads": {"status": "QUARANTINE_ASSET", "checks": ["threads_check"]},
        },
    }
    assert ControlledPipeline._untouched_social_quarantine_assets(
        qa, previous_caption, previous_threads, {"caption"},
    ) == ["threads"]


def test_pr69_untouched_quarantined_caption_preserves_existing_text_on_threads_edit():
    previous_caption = {"reels_aciklamasi": "Önceden onaylanmış caption", "reels_hashtagleri": ["#eski"]}
    previous_threads = {"threads_aciklamasi": "Eski Threads"}
    qa = {
        "social_asset_status": {
            "caption": {"status": "QUARANTINE_ASSET", "checks": ["caption_check"]},
        },
    }
    assert ControlledPipeline._untouched_social_quarantine_assets(
        qa, previous_caption, previous_threads, {"threads"},
    ) == ["caption"]


def test_pr69_caption_with_hashtags_only_is_still_prior_content():
    qa = {
        "social_asset_status": {
            "caption": {"status": "QUARANTINE_ASSET", "checks": ["caption_check"]},
        },
    }
    assert ControlledPipeline._untouched_social_quarantine_assets(
        qa, {"reels_aciklamasi": "", "reels_hashtagleri": ["#Otomobil"]},
        {"threads_aciklamasi": "Eski Threads"}, {"threads"},
    ) == ["caption"]


def test_pr69_already_empty_quarantined_sibling_does_not_count_as_lost_content():
    qa = {
        "social_asset_status": {
            "threads": {"status": "QUARANTINE_ASSET", "checks": ["threads_check"]},
        },
    }
    assert ControlledPipeline._untouched_social_quarantine_assets(
        qa, {"reels_aciklamasi": "Yeni caption"}, {"threads_aciklamasi": ""}, {"caption"},
    ) == []


def test_pr63_manual_cover_title_is_qa_checked_and_creates_new_preview():
    flow, store = _flow()
    manifest = {
        "session_id": "session-63",
        "revision": 7,
        "status": "KAPAK_BEKLIYOR",
        "metadata": {"controlled_pipeline": True, "sure_saniye": 30},
        "artifacts": {
            "threads_state": {"sha256": "threads-old"},
            "qa_state": {"sha256": "qa-old"},
        },
    }
    store.read.return_value = manifest
    store.update_stage_feedback.return_value = {**manifest, "revision": 8}
    flow._verify_cover_binding = Mock(return_value={"visual_preview": {"jpg_sha256": "j", "png_sha256": "p"}})
    flow._require_cover_preview_approved = Mock()
    values = {
        "video_state": {}, "fact_state": {}, "editorial_state": {},
        "reels_state": {"kapak_basliklari": [], "hook_families": []},
        "duo_plan": {}, "duo_script": {},
        "caption_state": {"reels_aciklamasi": "Caption", "reels_hashtagleri": []},
        "threads_state": {"threads_aciklamasi": "Threads"},
        "production_context": {"social_asset_provenance": {}},
        "qa_state": {"overall": "PASS", "qa_unavailable": False, "regeneration_targets": []},
    }
    flow._load_json = Mock(side_effect=lambda _sid, name: values[name])
    flow._artifact_path = Mock(return_value=Path("unused.wav"))
    picked = {"ust": "YENİ ÜST", "alt": "YENİ ALT", "vurgu": ""}
    flow._build_and_stage_cover_package = Mock(
        return_value=({"selected": picked, "visual_preview": {"jpg_sha256": "new"}}, {"qa_state": {"sha256": "qa-new"}}),
    )
    flow._commit_cover_package = Mock(return_value={"revision": 9})

    with patch("core.controlled_pipeline.pipeline_core._qa_calistir",
               return_value=(values["qa_state"], "qa-model")), \
         patch("core.controlled_pipeline.pipeline_core._otv_qa_zorla",
               side_effect=lambda state, *_args: state), \
         patch("core.controlled_pipeline.pipeline_core._beklenen_gercek_mod", return_value="SOLO_FEMALE"), \
         patch("core.controlled_pipeline.pipeline_core._solo_duo_qa_korumasini_uygula",
               side_effect=lambda state, *_args: state), \
         patch("core.controlled_pipeline.pipeline_core._qa_sonucunu_coz",
               return_value=("PASS", [], [])), \
         patch("core.controlled_pipeline.pipeline_core._kapak_qa_durumunu_uygula",
               side_effect=lambda reels, state: (reels, state)), \
         patch("core.controlled_pipeline.pipeline_core._kapak_qa_adayi", return_value=picked):
        result = flow.set_manual_cover_title(
            "session-63", object(), "YENİ ÜST | YENİ ALT",
            task_id="cover-task-63",
        )

    assert result["qa_pass"] is True
    assert result["title_changed"] is True
    flow._build_and_stage_cover_package.assert_called_once()
    flow._commit_cover_package.assert_called_once()
    assert flow._commit_cover_package.call_args.kwargs["stage_owner"] == "cover-task-63"


def test_pr63_social_preview_contains_caption_and_threads():
    from telegram.controlled_pipeline_worker import _threads_text

    preview = _threads_text({
        "qa_pass": True,
        "caption_state": {
            "reels_aciklamasi": "Reels açıklaması",
            "reels_hashtagleri": ["#Otomobil", "#Test"],
        },
        "threads_state": {"threads_aciklamasi": "Threads metni"},
    })

    assert "Reels açıklaması" in preview
    assert "#Otomobil #Test" in preview
    assert "Threads metni" in preview

def test_pr67_cover_qa_recheck_blocks_general_fail_without_social_evidence():
    qa = {
        "overall": "FAIL",
        "regeneration_targets": [],
        "qa_unavailable": False,
    }
    previous_qa = {
        "social_asset_status": {
            "caption": {"status": "QUARANTINE_ASSET", "reason": "prior_caption_fail"},
            "threads": {"status": "QUARANTINE_ASSET", "reason": "prior_threads_fail"},
        },
    }
    qa = ControlledPipeline._carry_empty_social_quarantine(
        qa, previous_qa, {"reels_aciklamasi": "", "reels_hashtagleri": []},
        {"threads_aciklamasi": ""},
    )
    assert qa["social_asset_status"]["caption"]["status"] == "QUARANTINE_ASSET"
    assert qa["social_asset_status"]["threads"]["status"] == "QUARANTINE_ASSET"
    assert ControlledPipeline._qa_state_passed(qa) is False


def test_pr67_manual_social_rejection_message_shows_specific_qa_reason():
    from telegram.controlled_pipeline_worker import _manual_social_qa_rejection_message

    message = _manual_social_qa_rejection_message({
        "failing_checks": {
            "caption_check": "FAIL: açıklama izin verilen karakter sınırını aşıyor",
        },
        "qa_state": {},
    })
    assert "caption_check" in message
    assert "karakter sınırını aşıyor" in message
    assert "önceki onaylı metin" in message.lower()
    assert "yeni aday kaydedilmedi" in message.lower()


def test_pr69_qa_unavailable_message_is_not_misreported_as_content_rejection():
    from telegram.controlled_pipeline_worker import _manual_social_qa_rejection_message

    message = _manual_social_qa_rejection_message({
        "qa_state": {"qa_unavailable": True, "qa_error_type": "api_error"},
        "failing_checks": [],
    })
    assert "içerik reddi değildir" in message.lower()
    assert "önceki onaylı sosyal paket korundu" in message.lower()


def test_pr69_rejection_and_review_messages_use_distinct_delivery_keys(monkeypatch):
    from telegram import controlled_pipeline_worker as worker

    sent = []
    monkeypatch.setattr(worker, "_tracked_send", lambda *_args, **_kwargs: sent.append(("rejection", _args[3])))
    monkeypatch.setattr(worker, "_send_threads_review", lambda *_args, **kwargs: sent.append(("review", kwargs["delivery_key"])))
    worker._send_manual_social_qa_rejection_and_review(
        42,
        {"qa_state": {"qa_unavailable": False}, "failing_checks": ["threads_check: FAIL"]},
        {"qa_pass": False, "threads_quarantined": True},
        "session-69",
        store=object(),
        delivery_key="controlled_stage_C",
    )
    assert sent == [
        ("rejection", "controlled_stage_C_qa_rejection"),
        ("review", "controlled_stage_C_social_review"),
    ]


def test_pr63_manual_social_and_title_actions_are_bound_to_their_stage():
    from telegram import vds_bot

    assert vds_bot._CALLBACK_STATUSES["caption_manual"] == {"THREADS_BEKLIYOR"}
    assert vds_bot._CALLBACK_STATUSES["threads_manual"] == {"THREADS_BEKLIYOR"}
    assert vds_bot._CALLBACK_STATUSES["cov_title_manual"] == {"KAPAK_BEKLIYOR"}
    assert vds_bot._STAGE_ACTION_REVISION_STAGE["caption_manual"] == "caption"
    assert vds_bot._STAGE_ACTION_REVISION_STAGE["threads_manual"] == "threads"
    assert vds_bot._STAGE_ACTION_REVISION_STAGE["cover_title_manual"] == "cover"


def test_pr63_quarantined_threads_review_offers_skip_not_approval(monkeypatch):
    from telegram import controlled_pipeline_worker as worker

    sent = {}
    monkeypatch.setattr(
        worker, "_tracked_send",
        lambda chat_id, text, keyboard, delivery_key, **_kwargs: sent.update(
            {"text": text, "keyboard": keyboard},
        ),
    )
    worker._send_threads_review(
        42,
        {
            "qa_pass": False,
            "threads_quarantined": True,
            "caption_state": {"reels_aciklamasi": "Caption", "reels_hashtagleri": []},
            "threads_state": {"threads_aciklamasi": ""},
            "qa_state": {
                "social_asset_status": {
                    "threads": {"status": "QUARANTINE_ASSET"},
                },
            },
        },
        "session-63",
        store=Mock(read=Mock(return_value={"artifacts": {"threads_state": {"sha256": "a" * 64}}})),
    )
    callbacks = [
        button["callback_data"]
        for row in sent["keyboard"]["inline_keyboard"]
        for button in row
    ]
    assert any(value.startswith("ctl:threads_skip:") for value in callbacks)
    assert not any(value.startswith("ctl:threads_ok:") for value in callbacks)
