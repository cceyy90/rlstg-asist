"""Durable, approval-gated orchestration for explicitly controlled Reels sessions.

This module is opt-in. AUTO continues to use pipeline_calistir unchanged.
Telegram/UI integration is intentionally left to a later PR.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

from core import pipeline as pipeline_core
from core.agentic import (
    agentic_icerik_uretimi, _duo_ritim_kontrolu,
    _kelime_sayisi, _reels_kelime_ayarlarini_hazirla,
    _scripti_tts_icin_hazirla, _senaryo_metni,
)
from core.session_manifest import (
    InvalidTransition,
    RevisionConflict,
    SessionError,
    SessionManifestStore,
    sha256_file,
)


class ControlledPipeline:
    """Runs A/B/C/E stages with durable story, text and cover approval gates."""

    _SCRIPT_DERIVED_ARTIFACTS = (
        "script_checkpoint", "reels_state", "duo_plan", "duo_script", "text",
        "tts_audio", "metadata_state", "post_tts_reels_state", "post_tts_duo_plan",
        "post_tts_duo_script", "agentic_context", "caption_state", "threads_state",
        "production_context", "qa_state", "cover", "cover_preview_jpg",
        "cover_preview_png", "final_video", "payload",
    )

    def __init__(self, store: SessionManifestStore | None = None):
        self.store = store or SessionManifestStore()

    @staticmethod
    def _log(log):
        return log if callable(log) else (lambda *_args, **_kwargs: None)

    def _require_controlled(self, manifest: dict[str, Any]) -> None:
        if (manifest.get("metadata") or {}).get("controlled_pipeline") is not True:
            raise InvalidTransition("Bu oturum kontrollü üretim oturumu değil.")

    def _session_dir(self, session_id: str) -> Path:
        return self.store._session_dir(session_id)

    def _store_bytes(self, session_id: str, name: str, content: bytes, suffix: str) -> Path:
        """Persist immutable, content-addressed bytes before manifest registration."""
        session_dir = self._session_dir(session_id)
        session_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(content).hexdigest()
        destination = session_dir / f"{name}-{digest}{suffix}"
        fd, temporary_name = tempfile.mkstemp(
            prefix=f".{name}.", suffix=".tmp", dir=str(session_dir),
        )
        temporary = Path(temporary_name)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, destination)
            directory_fd = os.open(session_dir, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            temporary.unlink(missing_ok=True)
        return destination

    def _store_file(self, session_id: str, name: str, source: str | Path,
                    suffix: str | None = None) -> Path:
        """Copy a file to an immutable content-addressed path without loading it in memory."""
        source_path = Path(source)
        if not source_path.is_file() or source_path.is_symlink():
            raise SessionError(f"Artifact kaynak dosyası geçersiz: {name}")
        session_dir = self._session_dir(session_id)
        session_dir.mkdir(parents=True, exist_ok=True)
        extension = suffix if suffix is not None else source_path.suffix.lower()
        digest = hashlib.sha256()
        fd, temporary_name = tempfile.mkstemp(
            prefix=f".{name}.", suffix=".tmp", dir=str(session_dir),
        )
        temporary = Path(temporary_name)
        try:
            with source_path.open("rb") as source_stream, os.fdopen(fd, "wb") as target:
                for chunk in iter(lambda: source_stream.read(1024 * 1024), b""):
                    digest.update(chunk)
                    target.write(chunk)
                target.flush()
                os.fsync(target.fileno())
            destination = session_dir / f"{name}-{digest.hexdigest()}{extension}"
            os.replace(temporary, destination)
            directory_fd = os.open(session_dir, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            temporary.unlink(missing_ok=True)
        return destination

    def _register_file(self, session_id: str, name: str, source: str | Path,
                       suffix: str | None = None) -> dict[str, Any]:
        manifest = self.store.read(session_id)
        path = self._store_file(session_id, name, source, suffix)
        return self.store.register_artifact(
            session_id, manifest["revision"], name, path,
        )

    def _write_json(self, session_id: str, name: str, value: Any) -> Path:
        content = json.dumps(
            value, ensure_ascii=False, default=str, separators=(",", ":"),
        ).encode("utf-8")
        return self._store_bytes(session_id, name, content, ".json")

    def _register_json(self, session_id: str, name: str, value: Any) -> dict[str, Any]:
        manifest = self.store.read(session_id)
        path = self._write_json(session_id, name, value)
        return self.store.register_artifact(
            session_id, manifest["revision"], name, path,
        )

    @staticmethod
    def _carry_empty_social_quarantine(
        qa_state: dict[str, Any], previous_qa: Any,
        caption_state: Any, threads_state: Any,
    ) -> dict[str, Any]:
        """Carry only prior quarantine for assets that remain empty.

        Cover/title-only QA rechecks the full package. An intentionally
        skipped social asset stays quarantined across that recheck; a
        non-empty asset never inherits an old quarantine decision.
        """
        previous = (
            previous_qa.get("social_asset_status")
            if isinstance(previous_qa, dict) else None
        )
        if not isinstance(previous, dict):
            return qa_state
        raw_current = qa_state.get("social_asset_status")
        current = dict(raw_current) if isinstance(raw_current, dict) else {}
        for asset, state in (
            ("caption", caption_state), ("threads", threads_state),
        ):
            text = (
                (state or {}).get("reels_aciklamasi" if asset == "caption" else "threads_aciklamasi")
                if isinstance(state, dict) else ""
            )
            record = previous.get(asset)
            if not str(text or "").strip():
                current[asset] = (
                    dict(record) if isinstance(record, dict)
                    and record.get("status") == "QUARANTINE_ASSET"
                    else {
                        "status": "QUARANTINE_ASSET",
                        "reason": "empty_social_output",
                        "checks": [],
                    }
                )
        if current:
            qa_state["social_asset_status"] = current
        return qa_state

    @staticmethod
    def _normalize_qa_unavailable(qa_state: dict[str, Any]) -> bool:
        """Missing means legacy-compatible available; only literal False is explicit availability."""
        return not (
            "qa_unavailable" not in qa_state
            or qa_state["qa_unavailable"] is False
        )

    @staticmethod
    def _qa_state_passed(qa_state: Any) -> bool:
        """Accept a safe core QA result while quarantining social-only failures.

        A social target is not a video/audio failure. The corresponding asset
        must be quarantined separately; no unknown or failed core check may
        pass through this gate.
        """
        if not isinstance(qa_state, dict) or qa_state.get("qa_unavailable") is not False:
            return False
        targets = qa_state.get("regeneration_targets")
        if type(targets) is not list:
            return False
        allowed = set(pipeline_core.QA_SOCIAL_NONBLOCKING_TARGETS)
        normalized = {str(target).strip().upper().replace(" ", "_") for target in targets}
        if not normalized <= allowed:
            return False
        overall = str(qa_state.get("overall") or "").strip().upper()
        if overall not in {"PASS", "FAIL"}:
            return False
        # Do not let a social target list hide an independently failed core
        # check. The authoritative check-to-target map is shared with AUTO QA.
        for check, target in pipeline_core.QA_CHECK_TARGETS.items():
            if pipeline_core._qa_check_fail_mi(qa_state.get(check)):
                if target not in allowed:
                    return False
        missing = qa_state.get("missing_required_checks") or {}
        if not isinstance(missing, dict):
            return False
        allowed_missing = {
            "caption": {"caption_check", "hashtag_check"},
            "threads": {"threads_check"},
        }
        if any(
            asset not in allowed_missing
            or not isinstance(checks, list)
            or not set(checks) <= allowed_missing[asset]
            for asset, checks in missing.items()
        ):
            return False
        social_status = qa_state.get("social_asset_status")
        if social_status is None:
            social_status = {}
        elif not isinstance(social_status, dict):
            return False
        for asset, record in social_status.items():
            if (
                asset not in {"caption", "threads"}
                or not isinstance(record, dict)
                or record.get("status") != "QUARANTINE_ASSET"
            ):
                return False
        # The quarantine helper changes overall=PASS to overall=FAIL after
        # preserving the pre-quarantine decision in overall_model. An empty
        # social asset is therefore safe to quarantine only when the actual
        # pre-quarantine QA decision was PASS and the quarantine carries
        # explicit check evidence. A model/core FAIL without a target remains
        # blocking; a quarantine marker alone is never sufficient.
        if overall == "FAIL" and not normalized:
            model_overall = str(qa_state.get("overall_model") or "").strip().upper()
            explicit_quarantine = any(
                isinstance(record, dict)
                and record.get("status") == "QUARANTINE_ASSET"
                and (
                    (isinstance(record.get("checks"), list) and bool(record["checks"]))
                    or (isinstance(record.get("rejections"), list) and bool(record["rejections"]))
                )
                for record in social_status.values()
            )
            # Missing social checks can explain a quarantine only when the
            # pre-quarantine QA decision was PASS. A separate/general FAIL
            # cannot be hidden by also carrying a missing social field.
            if model_overall != "PASS":
                return False
            if not any(missing.values()) and not explicit_quarantine:
                return False
        for asset in set(missing) | {
            asset for target, asset in (
                ("CAPTION_FAIL", "caption"), ("THREADS_FAIL", "threads"),
            ) if target in normalized
        }:
            record = social_status.get(asset)
            if not isinstance(record, dict) or record.get("status") != "QUARANTINE_ASSET":
                return False
        if "COVER_FAIL" in normalized:
            cover_status = qa_state.get("cover_asset_status")
            if not isinstance(cover_status, dict) or cover_status.get("status") != "UNVERIFIED":
                return False
        return True

    @staticmethod
    def _quarantine_social_qa_outputs(qa_state: dict[str, Any], caption_state: Any, threads_state: Any):
        """Quarantine every explicitly rejected social target in MANUEL.

        The shared AUTO helper tracks detailed rejection history across its
        bounded regeneration rounds. MANUEL has one Final QA decision here,
        so every still-active social target must be quarantined immediately,
        including concise format/length FAIL reasons.
        """
        pending = {"caption": set(), "threads": set()}
        targets = qa_state.get("regeneration_targets") or []
        if isinstance(targets, str):
            targets = [part for part in targets.replace(",", " ").split() if part]
        pipeline_core._qa_sosyal_retleri_guncelle(pending, qa_state, targets)
        normalized_targets = {
            str(item).strip().upper().replace(" ", "_") for item in targets
        }
        for target, asset, check in (
            ("CAPTION_FAIL", "caption", "caption_check"),
            ("THREADS_FAIL", "threads", "threads_check"),
        ):
            if target in normalized_targets:
                pending[asset].add((check, "qa_target"))
        if not str((caption_state or {}).get("reels_aciklamasi") or "").strip():
            pending["caption"].add(("caption_check", "empty"))
        if not str((threads_state or {}).get("threads_aciklamasi") or "").strip():
            pending["threads"].add(("threads_check", "empty"))
        qa_state, caption_state, threads_state = pipeline_core._qa_sosyal_karantinayi_uygula(
            qa_state, pending, caption_state, threads_state,
        )
        return qa_state, caption_state, threads_state

    def _load_verified_qa_package(self, session_id: str, manifest: dict[str, Any]):
        """Return a complete QA checkpoint only when every dependency hash matches."""
        try:
            qa_state = self._load_json(session_id, "qa_state")
            context = self._load_json(session_id, "production_context")
        except SessionError:
            return None
        dependencies = context.get("qa_dependencies") if isinstance(context, dict) else None
        required = (
            "tts_audio", "reels_state", "duo_plan", "duo_script",
            "caption_state", "threads_state",
        )
        if not isinstance(dependencies, dict):
            return None
        for name in required:
            expected = dependencies.get(name)
            record = (manifest.get("artifacts") or {}).get(name)
            if (
                not isinstance(record, dict)
                or record.get("sha256") != expected
                or self.store._verified_named_artifact(manifest, name, expected) != name
            ):
                return None
        return context, qa_state

    def _artifact_path(self, manifest: dict[str, Any], name: str) -> Path:
        record = (manifest.get("artifacts") or {}).get(name)
        if not isinstance(record, dict):
            raise SessionError(f"Gerekli artifact bulunamadı: {name}")
        if self.store._verified_named_artifact(manifest, name, record.get("sha256")) != name:
            raise SessionError(f"Artifact hash doğrulaması başarısız: {name}")
        return self._session_dir(manifest["session_id"]) / record["path"]

    def _verified_render_audio_path(self, manifest: dict[str, Any]) -> Path:
        """Verify the hash-bound WAV is non-empty without an extra decode pass.

        WAV duration/voice-to-video ratio is already measured and gated when
        TTS is created; render preflight only repeats the cheap artifact/hash
        check and rejects an impossible empty file.
        """
        path = self._artifact_path(manifest, "tts_audio")
        try:
            if not path.is_file() or path.stat().st_size <= 0:
                raise SessionError("Onaylı TTS ses dosyası boş veya eksik; render başlatılmadı.")
        except OSError as exc:
            raise SessionError("Onaylı TTS ses dosyasının boyutu doğrulanamadı.") from exc
        return path

    def _load_json(self, session_id: str, name: str) -> Any:
        manifest = self.store.read(session_id)
        path = self._artifact_path(manifest, name)
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            raise SessionError(f"Artifact JSON okunamadı: {name}") from exc

    def _load_text(self, session_id: str, name: str) -> str:
        manifest = self.store.read(session_id)
        path = self._artifact_path(manifest, name)
        try:
            return path.read_text(encoding="utf-8")
        except OSError as exc:
            raise SessionError(f"Artifact metni okunamadı: {name}") from exc

    def _verify_story_context(self, manifest: dict[str, Any], story: dict[str, Any]) -> None:
        expected = story.get("context_hashes")
        if not isinstance(expected, dict):
            raise SessionError("Onaylı hikâyenin kaynak bağları eksik.")
        for name in ("video_state", "fact_state", "editorial_state"):
            record = (manifest.get("artifacts") or {}).get(name)
            if (
                not isinstance(record, dict)
                or record.get("sha256") != expected.get(name)
                or self.store._verified_named_artifact(manifest, name, expected.get(name)) != name
            ):
                raise SessionError(f"Onaylı hikâye bağlamı değişmiş: {name}")

    def _require_artifact_approval(
        self, manifest: dict[str, Any], approval_key: str, artifact_name: str,
    ) -> None:
        approval = (manifest.get("approvals") or {}).get(approval_key)
        artifact_hash = approval.get("artifact_hash") if isinstance(approval, dict) else None
        record = (manifest.get("artifacts") or {}).get(artifact_name)
        if (
            not approval
            or approval.get("approved") is not True
            or approval.get("input_hash") != manifest.get("input_hash")
            or approval.get("artifact_name") != artifact_name
            or not isinstance(record, dict)
            or record.get("sha256") != artifact_hash
            or self.store._verified_named_artifact(manifest, artifact_name, artifact_hash) != artifact_name
        ):
            raise SessionError(f"Güncel {approval_key} onayı doğrulanamadı.")

    def _require_threads_approval(self, manifest: dict[str, Any]) -> None:
        """Require a Threads approval bound to the current threads/QA artifacts."""
        approval = (manifest.get("approvals") or {}).get("threads")
        artifact_hash = approval.get("artifact_hash") if isinstance(approval, dict) else None
        record = (manifest.get("artifacts") or {}).get("threads_state")
        qa_record = (manifest.get("artifacts") or {}).get("qa_state")
        if (
            not approval
            or approval.get("approved") is not True
            or approval.get("input_hash") != manifest.get("input_hash")
            or approval.get("artifact_name") != "threads_state"
            or not isinstance(record, dict)
            or record.get("sha256") != artifact_hash
            or approval.get("qa_state_hash") != (qa_record or {}).get("sha256")
            or self.store._verified_named_artifact(manifest, "threads_state", artifact_hash) != "threads_state"
            or self.store._verified_named_artifact(
                manifest, "qa_state", approval.get("qa_state_hash")
            ) != "qa_state"
        ):
            raise SessionError("Güncel Threads onayı doğrulanamadı.")

    def _has_valid_threads_approval(self, manifest: dict[str, Any]) -> bool:
        try:
            self._require_threads_approval(manifest)
        except SessionError:
            return False
        return True

    def _rebind_threads_approval(
        self, manifest: dict[str, Any], *, threads_hash: str | None,
        previous_qa_hash: str | None, new_qa_hash: str | None,
        new_qa_passed: bool,
    ) -> None:
        """Move an existing Threads approval onto a new cover-only QA record.

        Runs inside the caller's manifest mutation (the atomic cover-package
        commit in ``select_cover_title``/``reevaluate_cover``), so the
        ``qa_state`` artifact, the cover artifacts and this rebind land in
        one revision or not at all. Every prerequisite is verified here,
        against the live manifest being committed:

        - the approval exists, is ``approved``, and was recorded for the
          current input with ``artifact_name == "threads_state"``;
        - its ``artifact_hash`` and the current ``threads_state`` record
          both equal the expected Threads hash, and that artifact's bytes
          still verify;
        - it is currently bound to the explicitly supplied previous QA
          hash (not merely to whatever QA record is present);
        - the replacement QA passed and has a distinct hash.

        A session with no Threads approval record (pre-gate legacy) is a
        no-op: this helper only ever *moves* an existing approval, it never
        creates one and never touches any other approval. When an approval
        record exists but any prerequisite fails, ``SessionError`` aborts
        the surrounding commit so the previous package stays intact.
        """
        approval = (manifest.get("approvals") or {}).get("threads")
        if approval is None:
            return
        threads_record = (manifest.get("artifacts") or {}).get("threads_state")
        qa_record = (manifest.get("artifacts") or {}).get("qa_state")
        if (
            not isinstance(approval, dict)
            or approval.get("approved") is not True
            or approval.get("input_hash") != manifest.get("input_hash")
            or approval.get("artifact_name") != "threads_state"
            or not threads_hash
            or approval.get("artifact_hash") != threads_hash
            or not isinstance(threads_record, dict)
            or threads_record.get("sha256") != threads_hash
            or threads_record.get("input_hash") != manifest.get("input_hash")
            or self.store._verified_named_artifact(
                manifest, "threads_state", threads_hash,
            ) != "threads_state"
            or not previous_qa_hash
            or approval.get("qa_state_hash") != previous_qa_hash
            or not isinstance(qa_record, dict)
            or qa_record.get("sha256") != previous_qa_hash
            or not new_qa_passed
            or not new_qa_hash
            or new_qa_hash == previous_qa_hash
        ):
            raise SessionError(
                "Threads onayı yeni QA kaydına taşınamadı; önceki kapak paketi korundu."
            )
        approval["qa_state_hash"] = new_qa_hash

    def _threads_gate_satisfied(self, manifest: dict[str, Any]) -> bool:
        """Threads gate for cover/render, with a bounded legacy migration path.

        Sessions created after this gate require a hash-bound Threads
        approval. A session that already reached the cover stage before the
        gate existed has no Threads approval record at all; the store-level
        transition guards make it impossible for a post-gate session to
        re-enter KAPAK_BEKLIYOR/E_* without an approval, so only those
        pre-gate sessions are grandfathered here.
        """
        approval = (manifest.get("approvals") or {}).get("threads")
        if approval:
            self._require_threads_approval(manifest)
            return True
        return manifest.get("status") in {"KAPAK_BEKLIYOR", "E_KUYRUKTA", "E_CALISIYOR"}

    # Sessions created (or re-packaged) under the preview-first MANUEL flow
    # carry this marker; pre-existing sessions without it predate the gate.
    _COVER_PREVIEW_GATE_VERSION = 2

    def _is_legacy_cover_gate(self, manifest: dict[str, Any]) -> bool:
        return (manifest.get("metadata") or {}).get(
            "cover_preview_gate_version",
        ) != self._COVER_PREVIEW_GATE_VERSION

    def _legacy_cover_continuation_ok(self, manifest: dict[str, Any]) -> bool:
        """True only for a pre-gate session whose old approval chain verifies.

        Legacy continuation is deliberately narrow: the session predates the
        preview gate and is already past it (``E_KUYRUKTA``/``E_CALISIYOR`` --
        the normal pre-gate flow produced a real ``visual_preview`` JPG/PNG
        pair and recorded the final cover approval before render was
        queued, so a present preview must not by itself disqualify the
        session). The final cover approval recorded back then must still
        bind to the current cover artifact and input, the text approval
        and Threads gate (or its pre-gate grandfathering) must verify, and
        the full QA/reels binding -- including JPG/PNG hash verification
        whenever a preview exists -- must pass. Only the two *new* gate
        artifacts (the preview-delivery record and the ``cover_visual``
        approval, neither of which existed pre-gate) are not required, and
        they are never fabricated here. Anything else -- a current-version
        session, a session still awaiting cover approval, a mismatched or
        corrupt artifact -- returns False and the strict preview gate
        applies unchanged.
        """
        if not self._is_legacy_cover_gate(manifest):
            return False
        if manifest.get("status") not in {"E_KUYRUKTA", "E_CALISIYOR"}:
            return False
        record = (manifest.get("artifacts") or {}).get("cover")
        if not isinstance(record, dict):
            return False
        approval = (manifest.get("approvals") or {}).get("cover")
        if (
            not isinstance(approval, dict)
            or approval.get("approved") is not True
            or approval.get("input_hash") != manifest.get("input_hash")
            or approval.get("artifact_name") != "cover"
            or approval.get("artifact_hash") != record.get("sha256")
            or self.store._verified_named_artifact(
                manifest, "cover", record.get("sha256"),
            ) != "cover"
        ):
            return False
        try:
            self._require_text_approval(manifest)
            self._verify_cover_binding(manifest, allow_legacy=True)
        except SessionError:
            return False
        return True

    def _verify_cover_binding(
        self, manifest: dict[str, Any], *, allow_legacy: bool = False,
    ) -> dict[str, Any]:
        if not self._threads_gate_satisfied(manifest):
            raise SessionError("Kapak onayı öncesi Threads onayı doğrulanamadı.")
        cover = self._load_json(manifest["session_id"], "cover")
        qa_record = (manifest.get("artifacts") or {}).get("qa_state")
        qa_hash = cover.get("qa_state_hash")
        qa_package = self._load_verified_qa_package(manifest["session_id"], manifest)
        if (
            not isinstance(qa_record, dict)
            or qa_record.get("sha256") != qa_hash
            or self.store._verified_named_artifact(manifest, "qa_state", qa_hash) != "qa_state"
            or qa_package is None
            or not self._qa_state_passed(qa_package[1])
        ):
            raise SessionError("Kapak onayının bağlı olduğu QA paketi doğrulanamadı.")
        reels_record = (manifest.get("artifacts") or {}).get("reels_state")
        if (
            not isinstance(reels_record, dict)
            or cover.get("reels_state_hash") != reels_record.get("sha256")
            or self.store._verified_named_artifact(
                manifest, "reels_state", cover.get("reels_state_hash")
            ) != "reels_state"
        ):
            raise SessionError("Onaylanan kapak, render edilecek reels_state ile eşleşmiyor.")
        reels_state = self._load_json(manifest["session_id"], "reels_state")
        if not cover.get("selected"):
            raise SessionError("Onaylanacak doğrulanmış kapak başlığı yok; kapaksız onay/render kapalı.")
        if cover.get("selected") != pipeline_core._kapak_qa_adayi(reels_state):
            raise SessionError("Render kapak seçimi, onaylanan kapak artifact'iyle aynı değil.")
        # MANUEL flow is preview-first: the exact generated JPG/PNG pair the
        # user approved later must still exist and hash-match. A cover
        # artifact without a real visual preview can neither be approved
        # nor rendered in a controlled session (AUTO is unaffected). The
        # only exception is a verified pre-gate legacy package (see
        # ``_legacy_cover_continuation_ok``), which render continuation --
        # never a fresh approval -- may pass through. Even then a present
        # preview is hash-verified below; only its absence (the old
        # generation-failure shape) is tolerated for legacy sessions.
        preview = cover.get("visual_preview")
        if allow_legacy and preview is None:
            return cover
        if not isinstance(preview, dict):
            raise SessionError("Gerçek kapak görseli (önizleme) olmadan kapak onaylanamaz veya render edilemez.")
        for name, key in (
            ("cover_preview_jpg", "jpg_sha256"),
            ("cover_preview_png", "png_sha256"),
        ):
            record = (manifest.get("artifacts") or {}).get(name)
            expected_hash = preview.get(key)
            if (
                not isinstance(record, dict)
                or record.get("sha256") != expected_hash
                or self.store._verified_named_artifact(manifest, name, expected_hash) != name
            ):
                raise SessionError(f"Onaylanan kapak görseli doğrulanamadı: {name}")
        return cover

    # Payload key that records which approved cover package a render embedded.
    _RENDER_COVER_BINDING = "cover_binding"

    @staticmethod
    def _cover_render_binding(manifest: dict[str, Any], cover: Any) -> dict[str, str]:
        """Hash binding of the cover package a render is allowed to embed."""
        record = (manifest.get("artifacts") or {}).get("cover")
        preview = (cover.get("visual_preview") if isinstance(cover, dict) else None) or {}
        return {
            "cover_sha256": str((record or {}).get("sha256") or ""),
            "jpg_sha256": str(preview.get("jpg_sha256") or ""),
            "png_sha256": str(preview.get("png_sha256") or ""),
        }

    def _render_used_approved_cover(self, manifest: dict[str, Any], payload: Any) -> bool:
        """True only when an existing render provably embedded the approved cover.

        Renders record the cover binding in their payload. Reusing a finished
        video without that proof would let a render produced for a superseded
        cover (re-selected or re-evaluated afterwards) be delivered as if it
        showed the newly approved one. Payloads written before the binding
        existed are only reused when their recorded cover titles still equal
        the approved preview exactly.
        """
        record = (manifest.get("artifacts") or {}).get("cover")
        cover_hash = str((record or {}).get("sha256") or "") if isinstance(record, dict) else ""
        if not cover_hash:
            # No cover package is recorded at all: there is nothing to bind the
            # render to, and the caller's cover gate stays the only authority
            # (every controlled session carries a cover artifact before Stage E).
            return True
        try:
            cover = self._load_json(manifest["session_id"], "cover")
        except SessionError:
            return False
        expected = self._cover_render_binding(manifest, cover)
        if not expected["cover_sha256"]:
            return False
        binding = payload.get(self._RENDER_COVER_BINDING) if isinstance(payload, dict) else None
        if isinstance(binding, dict) and binding:
            return all(
                str(binding.get(key) or "") == value for key, value in expected.items()
            )
        title = payload.get("kapak") if isinstance(payload, dict) else None
        preview = cover.get("visual_preview") or {}
        if not isinstance(title, dict) or not title:
            return False
        if (
            str(title.get("ust") or "") != str(preview.get("ust") or "")
            or str(title.get("alt") or "") != str(preview.get("alt") or "")
        ):
            return False
        # C-5 (PR #55): legacy payloads carry no cover binding, so title
        # equality is the only available proof. Tighten it with every other
        # recorded preview field the payload actually carries (dimensions /
        # cover second): a re-rendered cover with the same titles but a
        # different frame must not reuse the old video. Fields absent from
        # an old payload keep the previous title-only fallback (no bulk
        # migration of historical data).
        for key in ("genislik", "yukseklik", "saniye"):
            if title.get(key) is not None and preview.get(key) is not None:
                if str(title.get(key)) != str(preview.get(key)):
                    return False
        return True

    @staticmethod
    def _cover_preview_hashes(cover: Any) -> tuple[str | None, str | None]:
        preview = cover.get("visual_preview") if isinstance(cover, dict) else None
        if not isinstance(preview, dict):
            return None, None
        return preview.get("jpg_sha256"), preview.get("png_sha256")

    def _cover_preview_delivered(self, manifest: dict[str, Any], cover: dict[str, Any]) -> bool:
        """True only when the delivered-preview record matches this preview."""
        jpg_hash, png_hash = self._cover_preview_hashes(cover)
        if not jpg_hash or not png_hash:
            return False
        delivery = (manifest.get("metadata") or {}).get("cover_preview_delivery") or {}
        return (
            delivery.get("jpg_sha256") == jpg_hash
            and delivery.get("png_sha256") == png_hash
        )

    def _has_valid_cover_visual_approval(
        self, manifest: dict[str, Any], cover_hash: str | None = None,
    ) -> bool:
        record = (manifest.get("artifacts") or {}).get("cover")
        current_hash = record.get("sha256") if isinstance(record, dict) else None
        approval = (manifest.get("approvals") or {}).get("cover_visual")
        return bool(
            current_hash
            and (cover_hash is None or cover_hash == current_hash)
            and isinstance(approval, dict)
            and approval.get("approved") is True
            and approval.get("input_hash") == manifest.get("input_hash")
            and approval.get("artifact_name") == "cover"
            and approval.get("artifact_hash") == current_hash
            and self.store._verified_named_artifact(
                manifest, "cover", current_hash
            ) == "cover"
        )

    def _require_cover_preview_approved(
        self, manifest: dict[str, Any], cover: dict[str, Any],
    ) -> None:
        """Require the delivered-preview record and visual approval for *this* cover."""
        if not self._cover_preview_delivered(manifest, cover):
            raise SessionError("Kapak görseli kullanıcıya gönderilmeden onay verilemez.")
        if not self._has_valid_cover_visual_approval(manifest):
            raise SessionError("Güncel kapak görseli onayı doğrulanamadı.")

    @staticmethod
    def _pending_revision(manifest: dict[str, Any], stage: str) -> dict[str, Any] | None:
        """Return the durable revision request recorded for ``stage``, if any."""
        pending = (manifest.get("metadata") or {}).get("pending_revisions")
        if not isinstance(pending, dict):
            return None
        entry = pending.get(str(stage))
        return entry if isinstance(entry, dict) and entry else None

    def _require_no_pending_revision(self, manifest: dict[str, Any], stage: str) -> None:
        """Fail closed while a replacement package for ``stage`` is in flight."""
        if self._pending_revision(manifest, stage):
            raise SessionError(
                "Bu aşama için yeni bir düzeltme işi kayıtlı; eski onay geçersiz. "
                "Yeni paket hazır olduğunda güncel düğmeyle onayla."
            )

    def _require_text_approval(self, manifest: dict[str, Any]) -> None:
        approval = (manifest.get("approvals") or {}).get("text")
        text_hash = approval.get("text_hash") if isinstance(approval, dict) else None
        checkpoint = (manifest.get("artifacts") or {}).get("script_checkpoint")
        if (
            not approval
            or approval.get("artifact_name") != "text"
            or approval.get("input_hash") != manifest.get("input_hash")
            or not isinstance(checkpoint, dict)
            or approval.get("checkpoint_hash") != checkpoint.get("sha256")
            or self.store._verified_named_artifact(
                manifest, "script_checkpoint", checkpoint.get("sha256")
            ) != "script_checkpoint"
            or self.store._verified_text_artifact(manifest, text_hash) != "text"
        ):
            raise SessionError("TTS için güncel, hash-doğrulanmış metin onayı bulunamadı.")

    def _mark_recoverable(self, session_id: str, exc: Exception) -> None:
        try:
            manifest = self.store.read(session_id)
            if manifest.get("status") in {"A_CALISIYOR", "B_CALISIYOR", "C_CALISIYOR", "E_CALISIYOR"}:
                self.store.transition(
                    session_id, manifest["revision"], "HATA_KURTARILABILIR",
                    error=f"{type(exc).__name__}: {str(exc)[:300]}",
                )
        except Exception:
            # Preserve the original stage error; manifest state remains inspectable.
            return

    def create_session(
        self,
        chat_id: str | int,
        source_path: str | Path,
        *,
        mime_type: str = "video/mp4",
        sure_saniye: float,
        content_tone: str = "dengeli",
        production_notes: str = "",
        legacy_voice: str = "Autonoe",
        dikey_kompozisyon: bool = False,
        owner_user_id: str | int = "",
        reserve_bytes: int,
    ) -> dict[str, Any]:
        if float(sure_saniye) <= 0:
            raise ValueError("Video süresi pozitif olmalı.")
        metadata = {
            "controlled_pipeline": True,
            # Sessions created now are bound by the preview-first cover gate;
            # only sessions without this marker may use legacy continuation.
            "cover_preview_gate_version": self._COVER_PREVIEW_GATE_VERSION,
            "mime_type": str(mime_type or "video/mp4"),
            "sure_saniye": float(sure_saniye),
            "content_tone": str(content_tone or "dengeli").strip().lower(),
            "production_notes": str(production_notes or ""),
            "legacy_voice": str(legacy_voice or "Autonoe"),
            "dikey_kompozisyon": bool(dikey_kompozisyon),
        }
        if str(owner_user_id or "").strip():
            metadata["owner_user_id"] = str(owner_user_id).strip()
        return self.store.create_session(
            chat_id, source_path=source_path, metadata=metadata,
            reserve_bytes=reserve_bytes,
        )

    def resume(self, session_id: str, expected_revision: int) -> dict[str, Any]:
        manifest = self.store.read(session_id)
        self._require_controlled(manifest)
        if manifest.get("status") != "HATA_KURTARILABILIR":
            raise InvalidTransition("Yalnız kurtarılabilir hata durumundaki oturum devam ettirilebilir.")
        return self.store.transition(
            session_id, expected_revision, manifest.get("resume_state"),
        )

    def run_story(
        self, session_id: str, router, *, video_bytes: bytes | None = None,
        gemini_dosya_yolu: str | Path | None = None, log=None,
    ) -> dict[str, Any]:
        log = self._log(log)
        manifest = self.store.read(session_id)
        self._require_controlled(manifest)
        if manifest["status"] == "A_KUYRUKTA":
            manifest = self.store.transition(session_id, manifest["revision"], "A_CALISIYOR")
        elif manifest["status"] != "A_CALISIYOR":
            raise InvalidTransition("Hikâye aşaması yalnız A_KUYRUKTA/A_CALISIYOR durumunda çalışır.")

        try:
            # A previous worker may have completed the artifacts before crashing.
            try:
                existing_story = self._load_json(session_id, "story")
            except SessionError:
                existing_story = None
            if existing_story is not None:
                self._verify_story_context(manifest, existing_story)
                manifest = self.store.transition(session_id, manifest["revision"], "HIKAYE_BEKLIYOR")
                return {"manifest": manifest, "story": existing_story}

            source = self.store.verify_source(session_id)
            if source is None:
                raise SessionError("Oturumun doğrulanmış kaynak videosu yok.")
            metadata = manifest.get("metadata") or {}
            duration = float(metadata["sure_saniye"])
            notes = str(metadata.get("production_notes") or "")
            tone = str(metadata.get("content_tone") or "dengeli")
            analysis_path = gemini_dosya_yolu
            if video_bytes is None:
                video_bytes = source.read_bytes()
                analysis_path = analysis_path or source

            video_state, forensic_model = pipeline_core._forensic_analiz_calistir(
                router, video_bytes,
                metadata.get("mime_type") or "video/mp4", notes, duration, log,
                dosya_yolu=str(analysis_path) if analysis_path else None,
            )
            fact_state, research_model = pipeline_core._research_calistir(
                router, video_state, log, kullanici_notu=notes,
            )
            axis = pipeline_core.bilgi_yogunlugunu_olc(video_state, fact_state)
            editorial_state, editorial_model = pipeline_core._editorial_calistir(
                router, video_state, fact_state, notes, log, tone,
            )
            if not isinstance(editorial_state, dict) or not editorial_state:
                raise SessionError("Editorial Brain doğrulanabilir bir hikâye üretemedi.")

            manifest = self._register_json(session_id, "video_state", video_state)
            manifest = self._register_json(session_id, "fact_state", fact_state)
            manifest = self._register_json(session_id, "editorial_state", editorial_state)
            context_hashes = {
                name: manifest["artifacts"][name]["sha256"]
                for name in ("video_state", "fact_state", "editorial_state")
            }
            story = {
                "editorial_state": editorial_state,
                "anlati_ekseni": axis,
                "content_tone": tone,
                "context_hashes": context_hashes,
            }
            manifest = self._register_json(session_id, "story", story)
            manifest = self.store.transition(session_id, manifest["revision"], "HIKAYE_BEKLIYOR")
            return {
                "manifest": manifest, "story": story, "video_state": video_state,
                "fact_state": fact_state, "forensic_model": forensic_model,
                "research_model": research_model, "editorial_model": editorial_model,
            }
        except Exception as exc:
            self._mark_recoverable(session_id, exc)
            raise

    def approve_story(self, session_id: str, expected_revision: int) -> dict[str, Any]:
        # C-2 (PR #55): a queued story correction makes the previous story
        # approval stale, exactly like the script gate (F3). The bot clears
        # markers of finished corrections via ``_stage_revision_state``
        # before calling this; a marker still present here blocks fail-closed.
        manifest = self.store.read(session_id)
        self._require_no_pending_revision(manifest, "story")
        manifest = self.store.approve_story(session_id, expected_revision)
        return self.store.transition(session_id, manifest["revision"], "B_KUYRUKTA")

    def _stage_feedback(self, manifest: dict[str, Any], stage: str) -> str:
        feedback = (manifest.get("metadata") or {}).get("stage_feedback") or {}
        return str(feedback.get(stage) or "").strip()

    def reevaluate_story(self, session_id: str, router, note: str, log=None) -> dict[str, Any]:
        """Re-run only editorial selection; reuse verified forensic and research artifacts."""
        log = self._log(log)
        manifest = self.store.read(session_id)
        self._require_controlled(manifest)
        if manifest.get("status") != "HIKAYE_BEKLIYOR":
            raise InvalidTransition("Hikâye notu yalnız hikâye onay aşamasında gönderilebilir.")
        note = str(note or "").strip()
        if not note:
            raise ValueError("Yeniden değerlendirme notu boş olamaz.")
        metadata = manifest.get("metadata") or {}
        manifest = self.store.update_stage_feedback(session_id, manifest["revision"], "story", note)
        manifest = self.store.invalidate_artifacts(
            session_id, manifest["revision"], self._SCRIPT_DERIVED_ARTIFACTS,
            approvals=["text", "cover", "cover_visual", "threads"],
        )
        video_state = self._load_json(session_id, "video_state")
        fact_state = self._load_json(session_id, "fact_state")
        editorial_notes = "\n\n".join(filter(None, [
            str(metadata.get("production_notes") or ""),
            "KULLANICININ HİKÂYE YENİDEN DEĞERLENDİRME NOTU:\n" + note,
        ]))
        editorial_state, model = pipeline_core._editorial_calistir(
            router, video_state, fact_state, editorial_notes, log,
            metadata.get("content_tone") or "dengeli",
        )
        if not isinstance(editorial_state, dict) or not editorial_state:
            raise SessionError("Editorial Brain yeni bir hikâye üretemedi.")
        previous_editorial_path = self._artifact_path(manifest, "editorial_state")
        manifest = self._register_json(session_id, "editorial_state", editorial_state)
        new_editorial_hash = manifest["artifacts"]["editorial_state"]["sha256"]
        axis = pipeline_core.bilgi_yogunlugunu_olc(video_state, fact_state)
        context_hashes = {
            name: manifest["artifacts"][name]["sha256"]
            for name in ("video_state", "fact_state", "editorial_state")
        }
        story = {
            "editorial_state": editorial_state, "anlati_ekseni": axis,
            "content_tone": metadata.get("content_tone") or "dengeli",
            "context_hashes": context_hashes,
        }
        try:
            manifest = self._register_json(session_id, "story", story)
        except Exception:
            # If the story envelope cannot be committed, restore the previous
            # editorial artifact so the old story's context hashes remain valid.
            current = self.store.read(session_id)
            current_editorial = (current.get("artifacts") or {}).get("editorial_state") or {}
            if current_editorial.get("sha256") == new_editorial_hash and previous_editorial_path.is_file():
                self.store.register_artifact(
                    session_id, current["revision"], "editorial_state", previous_editorial_path,
                )
            raise
        return {"manifest": manifest, "story": story, "model": model}

    def set_manual_story(self, session_id: str, topic: str) -> dict[str, Any]:
        """Apply a user-authored story angle without re-running forensic/research."""
        manifest = self.store.read(session_id)
        self._require_controlled(manifest)
        if manifest.get("status") != "HIKAYE_BEKLIYOR":
            raise InvalidTransition("Manuel hikâye yalnız hikâye onay aşamasında girilebilir.")
        topic = str(topic or "").strip()
        if not topic:
            raise ValueError("Hikâye konusu boş olamaz.")
        editorial = self._load_json(session_id, "editorial_state")
        editorial = dict(editorial)
        editorial["core_story"] = topic
        editorial["discussion_territory"] = topic
        editorial["selection_rationale"] = "Kullanıcının manuel hikâye tercihi."
        # These claims belong to the previous AI-selected story, not the new
        # user-authored angle. Research/fact artifacts remain untouched.
        for stale_key in (
            "story_options", "selected_story_index", "selected_story_category",
            "why_it_matters", "primary_facts", "audience_trigger",
            "things_to_avoid", "potential_hook_territories",
        ):
            editorial.pop(stale_key, None)
        metadata = manifest.get("metadata") or {}
        manifest = self.store.update_stage_feedback(
            session_id, manifest["revision"], "story", "MANUEL KONU: " + topic,
        )
        manifest = self.store.invalidate_artifacts(
            session_id, manifest["revision"], self._SCRIPT_DERIVED_ARTIFACTS,
            approvals=["text", "cover", "cover_visual", "threads"],
        )
        previous_editorial_path = self._artifact_path(manifest, "editorial_state")
        manifest = self._register_json(session_id, "editorial_state", editorial)
        new_editorial_hash = manifest["artifacts"]["editorial_state"]["sha256"]
        axis = pipeline_core.bilgi_yogunlugunu_olc(
            self._load_json(session_id, "video_state"), self._load_json(session_id, "fact_state"),
        )
        story = {
            "editorial_state": editorial, "anlati_ekseni": axis,
            "content_tone": metadata.get("content_tone") or "dengeli",
            "context_hashes": {
                name: manifest["artifacts"][name]["sha256"]
                for name in ("video_state", "fact_state", "editorial_state")
            },
        }
        try:
            manifest = self._register_json(session_id, "story", story)
        except Exception:
            current = self.store.read(session_id)
            current_editorial = (current.get("artifacts") or {}).get("editorial_state") or {}
            if current_editorial.get("sha256") == new_editorial_hash and previous_editorial_path.is_file():
                self.store.register_artifact(
                    session_id, current["revision"], "editorial_state", previous_editorial_path,
                )
            raise
        return {"manifest": manifest, "story": story}

    def run_script(self, session_id: str, router, log=None, *, feedback: str = "",
                   force: bool = False, task_id: str = "") -> dict[str, Any]:
        log = self._log(log)
        manifest = self.store.read(session_id)
        self._require_controlled(manifest)
        starting_status = manifest["status"]
        if manifest["status"] == "B_KUYRUKTA":
            manifest = self.store.transition(session_id, manifest["revision"], "B_CALISIYOR")
        elif force and manifest["status"] in {"METIN_ONAYI_BEKLIYOR", "QA_KALDI"}:
            pass
        elif manifest["status"] not in {"B_CALISIYOR", "SENARYO_BEKLIYOR"}:
            raise InvalidTransition("Senaryo aşaması yalnız B_KUYRUKTA/B_CALISIYOR/SENARYO_BEKLIYOR veya notlu yeniden değerlendirme durumunda çalışır.")

        current_manifest = self.store.read(session_id)
        self._require_artifact_approval(current_manifest, "story", "story")
        story = self._load_json(session_id, "story")
        self._verify_story_context(current_manifest, story)

        try:
            if manifest["status"] == "SENARYO_BEKLIYOR" and not force:
                # Recover only from the complete durable package; never call the LLM again.
                text = self._load_text(session_id, "text")
                checkpoint = self._load_json(session_id, "script_checkpoint")
                reels_state = self._load_json(session_id, "reels_state")
                duo_plan = self._load_json(session_id, "duo_plan")
                duo_script = self._load_json(session_id, "duo_script")
                manifest = self.store.transition(session_id, manifest["revision"], "METIN_ONAYI_BEKLIYOR")
                return {
                    "manifest": manifest, "text": text, "checkpoint": checkpoint,
                    "text_hash": manifest["artifacts"]["text"]["sha256"],
                    "reels_state": reels_state, "duo_plan": duo_plan, "duo_script": duo_script,
                }
            try:
                if force:
                    raise SessionError("Notlu yeniden değerlendirme mevcut senaryoyu yenileyecek.")
                text = self._load_text(session_id, "text")
                checkpoint = self._load_json(session_id, "script_checkpoint")
                reels_state = self._load_json(session_id, "reels_state")
                duo_plan = self._load_json(session_id, "duo_plan")
                duo_script = self._load_json(session_id, "duo_script")
                manifest = self.store.transition(session_id, manifest["revision"], "SENARYO_BEKLIYOR")
                manifest = self.store.transition(session_id, manifest["revision"], "METIN_ONAYI_BEKLIYOR")
                return {
                    "manifest": manifest, "text": text, "checkpoint": checkpoint,
                    "text_hash": manifest["artifacts"]["text"]["sha256"],
                    "reels_state": reels_state, "duo_plan": duo_plan, "duo_script": duo_script,
                }
            except SessionError:
                pass

            metadata = manifest.get("metadata") or {}
            video_state = self._load_json(session_id, "video_state")
            fact_state = self._load_json(session_id, "fact_state")
            editorial_state = story.get("editorial_state")
            if editorial_state != self._load_json(session_id, "editorial_state"):
                raise SessionError("Editorial state, onaylanan hikâyeyle eşleşmiyor.")
            stage_note = str(feedback or self._stage_feedback(manifest, "script")).strip()
            production_notes = "\n\n".join(filter(None, [
                str(metadata.get("production_notes") or ""),
                ("KULLANICININ SENARYO YENİDEN DEĞERLENDİRME NOTU:\n" + stage_note) if stage_note else "",
            ]))
            result = agentic_icerik_uretimi(
                router, video_state, fact_state, editorial_state,
                float(metadata["sure_saniye"]), metadata.get("content_tone") or "dengeli",
                metadata.get("legacy_voice") or "Autonoe", log,
                baglam={"dual_format_selection": True},
                production_notes=production_notes,
                defer_tts=True,
            )
            reels_state, model_reels, duo_plan, duo_script = result[:4]
            pending = result[8] if len(result) > 8 else None
            if not isinstance(pending, dict) or pending.get("controlled_pending") is not True:
                raise SessionError(
                    "Script Writer/Critic güvenlik kapıları onaylanabilir bir checkpoint üretmedi."
                )
            text = str((reels_state or {}).get("seslendirme_metni") or "").strip()
            if not text:
                raise SessionError("Onaylanabilir senaryo metni boş.")
            checkpoint = dict(pending["checkpoint"])
            checkpoint["_story_context_hashes"] = dict(story.get("context_hashes") or {})
            if force:
                # Invalidate the previous approved package only after a complete
                # replacement checkpoint exists; failed model calls remain recoverable.
                manifest = self.store.invalidate_artifacts(
                    session_id, manifest["revision"], self._SCRIPT_DERIVED_ARTIFACTS,
                    approvals=["text", "cover", "cover_visual", "threads"],
                    stages=["script"], stage_owner=task_id,
                )
            manifest = self._register_json(session_id, "script_checkpoint", checkpoint)
            manifest = self._register_json(session_id, "reels_state", reels_state)
            manifest = self._register_json(session_id, "duo_plan", duo_plan)
            manifest = self._register_json(session_id, "duo_script", duo_script)
            # The text artifact is the durable completion marker for this stage.
            text_path = self._store_bytes(session_id, "text", text.encode("utf-8"), ".txt")
            manifest = self.store.register_artifact(
                session_id, manifest["revision"], "text", text_path,
            )
            if not force:
                manifest = self.store.transition(session_id, manifest["revision"], "SENARYO_BEKLIYOR")
                manifest = self.store.transition(session_id, manifest["revision"], "METIN_ONAYI_BEKLIYOR")
            elif starting_status == "QA_KALDI":
                # Keep QA_KALDI intact until the replacement package is fully registered.
                manifest = self.store.transition(session_id, manifest["revision"], "METIN_ONAYI_BEKLIYOR")
            return {
                "manifest": manifest, "text": text, "text_hash": manifest["artifacts"]["text"]["sha256"],
                "reels_state": reels_state, "duo_plan": duo_plan, "duo_script": duo_script,
                "model_reels": model_reels,
            }
        except Exception as exc:
            self._mark_recoverable(session_id, exc)
            raise

    def reevaluate_script(self, session_id: str, router, note: str, log=None, *,
                          task_id: str = "") -> dict[str, Any]:
        note = str(note or "").strip()
        if not note:
            raise ValueError("Senaryo yeniden değerlendirme notu boş olamaz.")
        manifest = self.store.read(session_id)
        self._require_controlled(manifest)
        if manifest.get("status") not in {"METIN_ONAYI_BEKLIYOR", "QA_KALDI"}:
            raise InvalidTransition("Senaryo notu yalnız metin onay veya QA düzeltme aşamasında gönderilebilir.")
        manifest = self.store.update_stage_feedback(session_id, manifest["revision"], "script", note)
        return self.run_script(session_id, router, log, feedback=note, force=True, task_id=task_id)

    def set_manual_script(self, session_id: str, text: str, *, task_id: str = "") -> dict[str, Any]:
        """Replace the complete voiceover while preserving the existing TTS/QA gate."""
        from core.manual_script import parse_manual_script

        manifest = self.store.read(session_id)
        self._require_controlled(manifest)
        if manifest.get("status") not in {"METIN_ONAYI_BEKLIYOR", "QA_KALDI"}:
            raise InvalidTransition("Manuel seslendirme metni yalnız metin onay veya QA düzeltme aşamasında girilebilir.")
        metadata = manifest.get("metadata") or {}
        old_plan = self._load_json(session_id, "duo_plan")
        checkpoint = dict(self._load_json(session_id, "script_checkpoint"))
        mode = str(old_plan.get("mode") or checkpoint.get("mode") or "DUO").upper()
        parsed = parse_manual_script(
            text, mode, legacy_voice=metadata.get("legacy_voice") or "Autonoe",
        )
        fact_state = self._load_json(session_id, "fact_state")
        # Run the existing deterministic speech-preparation and Fact Lock pass
        # BEFORE showing the replacement for approval. TTS must not silently
        # rewrite the user's approved words later.
        prepared_script = _scripti_tts_icin_hazirla(
            parsed["script_state"], fact_state, self._log(None), parsed["mode"],
        )
        parsed["script_state"] = prepared_script
        parsed["text"] = _senaryo_metni(prepared_script)
        if not parsed["text"].strip():
            raise SessionError("Fact Lock sonrasında seslendirilecek metin boş kaldı.")
        from core.candidate_selection import _fact_lock_contradiction
        if _fact_lock_contradiction(prepared_script, fact_state):
            raise SessionError("Manuel metin doğrulanmış Fact Lock verileriyle çelişiyor; onaya sunulmadı.")
        rhythm_check = _duo_ritim_kontrolu(prepared_script) if parsed["mode"] == "DUO" else {"passed": True, "reason": "not_duo"}
        if not rhythm_check.get("passed", False):
            raise SessionError(
                "Manuel DUO metni mevcut ritim kapısından geçmedi. "
                "Konuşmacıların düşüncelerini tek cümlelik mekanik paslaşmalar yerine "
                "doğal, birkaç cümlelik bloklarla düzenle veya AI'ye notla yeniden hazırlat."
            )
        checkpoint["rhythm_check"] = rhythm_check
        checkpoint["rhythm_failed"] = False
        checkpoint["script_state"] = parsed["script_state"]
        checkpoint["mode"] = parsed["mode"]
        checkpoint["selection"] = None
        checkpoint["critic"] = {"status": "manual_user_supplied", "approved": True,
                                 "reason": "Kullanıcı tam seslendirme metnini manuel olarak sağladı."}
        checkpoint["manual_user_supplied"] = True
        checkpoint["manual_script_hash"] = hashlib.sha256(parsed["text"].encode("utf-8")).hexdigest()
        target, minimum, maximum, _ratio, _rounding = _reels_kelime_ayarlarini_hazirla(
            float(metadata.get("sure_saniye") or 30),
        )
        manual_word_count = _kelime_sayisi(parsed["text"])
        checkpoint["manual_word_count_warning"] = (
            {
                "word_count": manual_word_count,
                "target": target,
                "minimum": minimum,
                "maximum": maximum,
            }
            if not minimum <= manual_word_count <= maximum else None
        )
        reels_state = self._load_json(session_id, "reels_state")
        reels_state["seslendirme_metni"] = parsed["text"]
        duo_plan = dict(old_plan)
        duo_plan["mode"] = parsed["mode"]
        duo_script = {**parsed["duo_script"], "segments": prepared_script.get("segments") or [],
                      "yorum_tetikleyici_soru": prepared_script.get("yorum_tetikleyici_soru") or ""}
        manifest = self.store.invalidate_artifacts(
            session_id, manifest["revision"], self._SCRIPT_DERIVED_ARTIFACTS,
            approvals=["text", "cover", "cover_visual", "threads"],
            stages=["script"], stage_owner=task_id,
        )
        manifest = self.store.clear_stage_feedback(session_id, manifest["revision"], "script")
        if manifest["status"] == "QA_KALDI":
            manifest = self.store.transition(session_id, manifest["revision"], "METIN_ONAYI_BEKLIYOR")
        manifest = self._register_json(session_id, "script_checkpoint", checkpoint)
        manifest = self._register_json(session_id, "reels_state", reels_state)
        manifest = self._register_json(session_id, "duo_plan", duo_plan)
        manifest = self._register_json(session_id, "duo_script", duo_script)
        text_path = self._store_bytes(session_id, "text", parsed["text"].encode("utf-8"), ".txt")
        manifest = self.store.register_artifact(session_id, manifest["revision"], "text", text_path)
        return {"manifest": manifest, "text": parsed["text"],
                "text_hash": manifest["artifacts"]["text"]["sha256"],
                "reels_state": reels_state, "duo_plan": duo_plan, "duo_script": duo_script,
                "checkpoint": checkpoint,
                "manual_word_count_warning": checkpoint["manual_word_count_warning"],
                "manual": True}

    def approve_script(self, session_id: str, expected_revision: int, text_hash: str) -> dict[str, Any]:
        """Approve the current text package unless a newer revision is pending.

        A "notla yeniden hazırla"/manual edit request keeps the previous
        package committed until the replacement is complete. While such a
        request is durable (``metadata.pending_revisions["script"]``) the old
        package must not be approvable: otherwise the queued correction would
        be skipped and TTS would run on the text the user asked to change.
        """
        manifest = self.store.read(session_id)
        self._require_controlled(manifest)
        self._require_no_pending_revision(manifest, "script")
        manifest = self.store.approve_text(session_id, expected_revision, text_hash)
        return self.store.transition(session_id, manifest["revision"], "C_KUYRUKTA")

    def _generate_cover_asset(
        self, session_id: str, router, manifest: dict[str, Any], log,
        reels_state: Any, *, feedback_note: str = "",
    ) -> dict[str, Any]:
        """Generate the real JPG/PNG preview files without touching the manifest.

        Failures raise ``SessionError`` instead of being swallowed: callers
        that already hold a valid cover package (title change / cover
        re-evaluation) must be able to keep that package untouched, and a
        previewless cover must never be reported as a QA pass.
        """
        metadata = manifest.get("metadata") or {}
        source = self.store.verify_source(session_id)
        if source is None:
            raise SessionError("Kapak önizlemesi için doğrulanmış kaynak video bulunamadı.")
        preview_dir = self._session_dir(session_id) / "cover_preview"
        preview_dir.mkdir(parents=True, exist_ok=True)
        vertical_filter = (
            pipeline_core.dikey_filtresi()
            if metadata.get("dikey_kompozisyon") else None
        )
        note = str(feedback_note or "").strip() or self._stage_feedback(manifest, "cover")
        try:
            cover_asset = pipeline_core._run_timed(
                log, "Kapak sekansı (başlık + kare + görsel)",
                lambda: pipeline_core.kapak_hazirla(
                    router, str(source), float(metadata["sure_saniye"]), reels_state,
                    self._load_json(session_id, "video_state"),
                    self._load_json(session_id, "fact_state"),
                    self._load_json(session_id, "editorial_state"),
                    "\n\n".join(filter(None, [
                        str(metadata.get("production_notes") or ""),
                        ("KULLANICININ KAPAK YENİDEN DEĞERLENDİRME NOTU:\n" + note) if note else "",
                    ])), log, str(preview_dir),
                    kare_filtre=vertical_filter,
                ),
            )
        except SessionError:
            raise
        except Exception as exc:
            raise SessionError(
                f"Kapak görseli üretilemedi; önceki kapak paketi korundu: "
                f"{type(exc).__name__}: {str(exc)[:160]}"
            ) from exc
        if not isinstance(cover_asset, dict):
            raise SessionError("Kapak görseli üretilemedi; önceki kapak paketi korundu.")
        jpg_path = Path(str(cover_asset.get("kapak_jpg") or ""))
        png_path = Path(str(cover_asset.get("katman_png") or ""))
        if not jpg_path.is_file() or not png_path.is_file():
            raise SessionError("Kapak görsel dosyaları doğrulanamadı; önceki kapak paketi korundu.")
        return cover_asset

    @staticmethod
    def _visual_preview_from_asset(cover_asset: dict[str, Any],
                                   jpg_hash: str, png_hash: str) -> dict[str, Any]:
        return {
            "genislik": cover_asset.get("genislik"),
            "yukseklik": cover_asset.get("yukseklik"),
            "saniye": cover_asset.get("saniye"),
            "kare_kaynagi": cover_asset.get("kare_kaynagi"),
            "kare_gerekcesi": cover_asset.get("kare_gerekcesi"),
            "ust": cover_asset.get("ust"),
            "alt": cover_asset.get("alt"),
            "baslik_kaynagi": cover_asset.get("baslik_kaynagi"),
            "jpg_sha256": jpg_hash,
            "png_sha256": png_hash,
        }

    def _artifact_record(self, session_id: str, path: Path) -> dict[str, Any]:
        """Manifest record for an already-stored file (same shape as register)."""
        manifest = self.store.read(session_id)
        session_dir = self._session_dir(session_id).resolve()
        relative = path.resolve().relative_to(session_dir)
        return {
            "path": relative.as_posix(),
            "sha256": sha256_file(path),
            "size_bytes": path.stat().st_size,
            "input_hash": manifest.get("input_hash"),
            "registered_at": time.time(),
        }

    def _commit_cover_package(
        self, session_id: str, expected_revision: int, *, records: dict[str, dict[str, Any]],
        threads_hash: str | None, previous_qa_hash: str | None, new_qa_hash: str | None,
        new_qa_passed: bool, feedback_note: str = "", stage_owner: str = "",
    ) -> dict[str, Any]:
        """Commit a complete new cover package in a single manifest revision.

        ``records`` maps artifact names (reels_state, production_context,
        qa_state, cover_preview_jpg, cover_preview_png, cover) to records
        built from files stored beforehand. The mutation updates those
        artifacts, drops the previous cover/visual approvals and the old
        preview-delivery record, stamps the current preview-gate version,
        optionally persists the cover feedback note, and rebinds any
        existing Threads approval onto the new QA record -- all or
        nothing. A ``RevisionConflict`` (a newer callback landed meanwhile)
        or a failed Threads-rebind prerequisite aborts before any write, so
        the previous package and its approvals remain exactly as they were
        and the caller can safely retry from the current state.
        """
        def mutate(current):
            self._rebind_threads_approval(
                current, threads_hash=threads_hash,
                previous_qa_hash=previous_qa_hash, new_qa_hash=new_qa_hash,
                new_qa_passed=new_qa_passed,
            )
            artifacts = current.setdefault("artifacts", {})
            artifacts.update(records)
            approvals = current.setdefault("approvals", {})
            approvals.pop("cover", None)
            approvals.pop("cover_visual", None)
            metadata = dict(current.get("metadata") or {})
            pending = metadata.get("pending_revisions") or {}
            if not isinstance(pending, dict):
                raise RevisionConflict("Pending revision map is malformed.")
            for stage_name in ("cover", "caption", "threads"):
                pending_entry = pending.get(stage_name)
                if pending_entry is not None and not isinstance(pending_entry, dict):
                    raise RevisionConflict(f"{stage_name} revision marker is malformed.")
                if isinstance(pending_entry, dict) and pending_entry:
                    if stage_name != "cover" or str(
                        pending_entry.get("task_id") or "",
                    ) != str(stage_owner or ""):
                        raise RevisionConflict(
                            f"{stage_name} revision ownership changed before cover package commit.",
                        )
            metadata.pop("cover_preview_delivery", None)
            metadata["cover_preview_gate_version"] = self._COVER_PREVIEW_GATE_VERSION
            if feedback_note:
                feedback = dict(metadata.get("stage_feedback") or {})
                feedback["cover"] = feedback_note
                metadata["stage_feedback"] = feedback
            current["metadata"] = metadata
            if stage_owner:
                self.store._drop_pending_revisions(current, {"cover"}, owner=stage_owner)
            current["last_user_activity_at"] = time.time()

        return self.store._write_update(session_id, expected_revision, mutate)

    def _build_and_stage_cover_package(
        self, session_id: str, router, manifest: dict[str, Any], log,
        reels_state: Any, qa_state: Any, context: Any, *, feedback_note: str = "",
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Generate + store every file of the new package; no manifest writes.

        Returns ``(cover_dict, records)`` where records are ready for
        ``_commit_cover_package``. Raises ``SessionError`` on any generation
        or staging failure, leaving the committed package untouched.
        """
        cover_asset = self._generate_cover_asset(
            session_id, router, manifest, log, reels_state,
            feedback_note=feedback_note,
        )
        jpg_stored = self._store_file(
            session_id, "cover_preview_jpg",
            Path(str(cover_asset.get("kapak_jpg") or "")), ".jpg",
        )
        png_stored = self._store_file(
            session_id, "cover_preview_png",
            Path(str(cover_asset.get("katman_png") or "")), ".png",
        )
        jpg_record = self._artifact_record(session_id, jpg_stored)
        png_record = self._artifact_record(session_id, png_stored)
        reels_record = self._artifact_record(
            session_id, self._write_json(session_id, "reels_state", reels_state),
        )
        qa_record = self._artifact_record(
            session_id, self._write_json(session_id, "qa_state", qa_state),
        )
        context = dict(context) if isinstance(context, dict) else {}
        context["qa_dependencies"] = {
            name: (reels_record["sha256"] if name == "reels_state" else (
                manifest["artifacts"][name]["sha256"]
            ))
            for name in (
                "tts_audio", "reels_state", "duo_plan", "duo_script",
                "caption_state", "threads_state",
            )
        }
        context_record = self._artifact_record(
            session_id, self._write_json(session_id, "production_context", context),
        )
        cover = {
            "selected": pipeline_core._kapak_qa_adayi(reels_state),
            "alternatives": (reels_state or {}).get("kapak_basliklari") or [],
            "qa_status": (qa_state.get("cover_asset_status") or {}).get("status")
            if isinstance(qa_state, dict) else None,
            "qa_state_hash": qa_record["sha256"],
            "reels_state_hash": reels_record["sha256"],
            "visual_preview": self._visual_preview_from_asset(
                cover_asset, jpg_record["sha256"], png_record["sha256"],
            ),
        }
        cover_record = self._artifact_record(
            session_id, self._write_json(session_id, "cover", cover),
        )
        # Hash validation before commit: the staged bytes must hash to the
        # records the manifest is about to claim.
        for name, record in (
            ("cover_preview_jpg", jpg_record), ("cover_preview_png", png_record),
            ("reels_state", reels_record), ("qa_state", qa_record),
            ("production_context", context_record), ("cover", cover_record),
        ):
            stored = self._session_dir(session_id) / record["path"]
            if not stored.is_file() or sha256_file(stored) != record["sha256"]:
                raise SessionError(
                    f"Yeni kapak paketi dosyası doğrulanamadı: {name}; önceki paket korundu.",
                )
        records = {
            "reels_state": reels_record,
            "production_context": context_record,
            "qa_state": qa_record,
            "cover_preview_jpg": jpg_record,
            "cover_preview_png": png_record,
            "cover": cover_record,
        }
        return cover, records

    def _prepare_cover_approval(self, session_id: str, router, manifest: dict[str, Any], log, *, refresh: bool = False):
        """Create the reviewable cover from the already committed QA package."""
        reels_state = self._load_json(session_id, "reels_state")
        qa_state = self._load_json(session_id, "qa_state")
        selected_cover = pipeline_core._kapak_qa_adayi(reels_state)
        visual_preview = None
        if pipeline_core.KAPAK_AKTIF and selected_cover is not None:
            cover_asset = self._generate_cover_asset(
                session_id, router, manifest, log, reels_state,
            )
            manifest = self._register_file(
                session_id, "cover_preview_jpg",
                Path(str(cover_asset.get("kapak_jpg") or "")), ".jpg",
            )
            manifest = self._register_file(
                session_id, "cover_preview_png",
                Path(str(cover_asset.get("katman_png") or "")), ".png",
            )
            visual_preview = self._visual_preview_from_asset(
                cover_asset,
                manifest["artifacts"]["cover_preview_jpg"]["sha256"],
                manifest["artifacts"]["cover_preview_png"]["sha256"],
            )
        cover = {
            "selected": selected_cover,
            "alternatives": (reels_state or {}).get("kapak_basliklari") or [],
            "qa_status": (qa_state.get("cover_asset_status") or {}).get("status"),
            "qa_state_hash": manifest["artifacts"]["qa_state"]["sha256"],
            "reels_state_hash": manifest["artifacts"]["reels_state"]["sha256"],
            "visual_preview": visual_preview,
        }
        manifest = self._register_json(session_id, "cover", cover)
        if visual_preview is not None and self._is_legacy_cover_gate(manifest):
            # A pre-gate session that just produced a real preview package
            # follows the current preview-first gate from here on.
            def stamp_gate(current):
                metadata = dict(current.get("metadata") or {})
                metadata["cover_preview_gate_version"] = self._COVER_PREVIEW_GATE_VERSION
                current["metadata"] = metadata

            manifest = self.store._write_update(
                session_id, manifest["revision"], stamp_gate,
            )
        if not refresh:
            manifest = self.store.transition(session_id, manifest["revision"], "KAPAK_BEKLIYOR")
        return {
            "manifest": manifest, "qa_pass": True, "cover": cover,
            "reels_state": reels_state, "qa_state": qa_state,
        }

    def run_audio_qa_cover(
        self, session_id: str, router, *, reserve_bytes: int, log=None,
    ) -> dict[str, Any]:
        log = self._log(log)
        manifest = self.store.read(session_id)
        self._require_controlled(manifest)
        if manifest["status"] == "C_KUYRUKTA":
            manifest = self.store.transition(session_id, manifest["revision"], "C_CALISIYOR")
        elif manifest["status"] != "C_CALISIYOR":
            raise InvalidTransition("TTS/QA aşaması yalnız C_KUYRUKTA/C_CALISIYOR durumunda çalışır.")

        threads_future = None
        try:
            current_manifest = self.store.read(session_id)
            self._require_artifact_approval(current_manifest, "story", "story")
            story = self._load_json(session_id, "story")
            self._verify_story_context(current_manifest, story)
            self._require_text_approval(current_manifest)

            # QA is the package commit marker. Reuse a complete package without
            # repeating TTS, Threads, captions, cover selection, or QA.
            package = self._load_verified_qa_package(session_id, current_manifest)
            if package is not None:
                _context, recovered_qa = package
                if not self._qa_state_passed(recovered_qa):
                    manifest = self.store.transition(
                        session_id, current_manifest["revision"], "QA_KALDI",
                        error="Kayıtlı QA paketi PASS koşullarını karşılamıyor; render kapalı.",
                    )
                    return {"manifest": manifest, "qa_pass": False, "qa_state": recovered_qa}
                # The recovered QA package is complete and PASS, but the
                # Threads review gate still comes first: never prepare the
                # cover (or render) from a Threads text the user has not
                # seen. Recovery therefore resumes at THREADS_BEKLIYOR with
                # the durable artifacts intact and no TTS/QA re-run.
                manifest = self.store.transition(
                    session_id, current_manifest["revision"], "THREADS_BEKLIYOR",
                )
                threads_quarantined = (
                    isinstance(recovered_qa.get("social_asset_status"), dict)
                    and (recovered_qa["social_asset_status"].get("threads") or {}).get("status") == "QUARANTINE_ASSET"
                )
                return {
                    "manifest": manifest, "qa_pass": True, "threads_review": True,
                    "threads_quarantined": threads_quarantined,
                    "caption_state": self._load_json(session_id, "caption_state"),
                    "threads_state": self._load_json(session_id, "threads_state"),
                    "qa_state": recovered_qa,
                }

            metadata = manifest.get("metadata") or {}
            video_state = self._load_json(session_id, "video_state")
            fact_state = self._load_json(session_id, "fact_state")
            editorial_state = self._load_json(session_id, "editorial_state")
            checkpoint = self._load_json(session_id, "script_checkpoint")
            story = self._load_json(session_id, "story")
            self._verify_story_context(manifest, story)
            self._require_text_approval(manifest)
            reels_state = self._load_json(session_id, "reels_state")
            approved_text = self._load_text(session_id, "text")
            if approved_text != str((reels_state or {}).get("seslendirme_metni") or "").strip():
                raise SessionError("TTS senaryosu, kullanıcının onayladığı metinle aynı değil.")
            checkpoint_context = checkpoint.get("_story_context_hashes")
            if checkpoint_context != story.get("context_hashes"):
                raise SessionError("Script checkpoint'i onaylı hikâye bağlamıyla eşleşmiyor.")
            duo_plan = self._load_json(session_id, "duo_plan")
            duo_script = self._load_json(session_id, "duo_script")

            # Reuse a durable Threads result after interruption; otherwise preserve
            # the existing parallel start alongside TTS.
            try:
                threads_state = self._load_json(session_id, "threads_state")
                model_threads = "recovered"
            except SessionError:
                threads_state = None
                model_threads = None
                threads_future = pipeline_core._arka_planda(
                    pipeline_core._threads_calistir, router, video_state, fact_state,
                    editorial_state, log, metadata.get("content_tone") or "dengeli",
                    kullanici_notu=metadata.get("production_notes") or "",
                )

            # A crash after TTS is recoverable without spending another TTS call.
            try:
                session_audio = self._artifact_path(manifest, "tts_audio")
                metadata_state = self._load_json(session_id, "metadata_state")
                reels_state = self._load_json(session_id, "post_tts_reels_state")
                duo_plan = self._load_json(session_id, "post_tts_duo_plan")
                duo_script = self._load_json(session_id, "post_tts_duo_script")
                agentic_context = self._load_json(session_id, "agentic_context")
                model_reels = agentic_context["model_reels"]
                tts_model = agentic_context.get("tts_model")
                ses_modu = agentic_context["ses_modu"]
                ses_ok = True
                ses_path = str(session_audio)
            except (SessionError, KeyError):
                result = agentic_icerik_uretimi(
                    router, video_state, fact_state, editorial_state,
                    float(metadata["sure_saniye"]), metadata.get("content_tone") or "dengeli",
                    metadata.get("legacy_voice") or "Autonoe", log,
                    production_notes=metadata.get("production_notes") or "",
                    approved_checkpoint=checkpoint,
                )
                (reels_state, model_reels, duo_plan, duo_script, ses_ok, tts_model,
                 ses_modu, ses_path, metadata_state) = result
                if not ses_ok or not ses_path or not Path(ses_path).is_file():
                    raise SessionError("Onaylı senaryo için doğrulanmış TTS dosyası üretilemedi.")

                self.store.check_stage_capacity("C", Path(ses_path).stat().st_size, reserve_bytes)
                session_audio = self._store_file(session_id, "tts_audio", ses_path, ".wav")
                # Register all resume context before the audio marker. If the
                # marker exists, every dependency needed to resume QA exists too.
                manifest = self._register_json(session_id, "metadata_state", metadata_state)
                manifest = self._register_json(session_id, "post_tts_reels_state", reels_state)
                manifest = self._register_json(session_id, "post_tts_duo_plan", duo_plan)
                manifest = self._register_json(session_id, "post_tts_duo_script", duo_script)
                agentic_context = {
                    "model_reels": model_reels, "tts_model": tts_model, "ses_modu": ses_modu,
                }
                manifest = self._register_json(session_id, "agentic_context", agentic_context)
                manifest = self.store.register_artifact(
                    session_id, manifest["revision"], "tts_audio", session_audio,
                )
            try:
                caption_state = self._load_json(session_id, "caption_state")
                model_caption = "recovered"
            except SessionError:
                caption_state = pipeline_core._caption_state_normalize(
                    metadata_state, log, preserve_diagnostics=False,
                )
                caption_state, model_caption = pipeline_core._caption_eksikse_tamamla(
                    router, caption_state, "agentic", reels_state, fact_state,
                    editorial_state, video_state, log, metadata.get("content_tone") or "dengeli",
                    kullanici_notu=metadata.get("production_notes") or "",
                )
            if threads_state is None:
                threads_state, model_threads = pipeline_core._threads_future_sonucu(
                    threads_future, router, video_state, fact_state, editorial_state,
                    log, metadata.get("content_tone") or "dengeli",
                    kullanici_notu=metadata.get("production_notes") or "",
                )
                threads_future = None
            caption_state, threads_state = pipeline_core._otv_sosyal_kilitle(
                reels_state, caption_state, threads_state, fact_state, log,
            )
            baglam = {
                "detective_state": checkpoint.get("detective_state") or {},
                "hook_state": checkpoint.get("hook_state") or {},
                "hook_ajan_basarili": checkpoint.get("hook_ajan_basarili", True),
            }
            reels_state = pipeline_core._kapak_qa_icin_sec(
                router, reels_state, video_state, fact_state, editorial_state,
                metadata.get("content_tone") or "dengeli",
                metadata.get("production_notes") or "", log, baglam,
            )
            social_provenance = {
                "caption": pipeline_core._social_producer_info("caption", model_caption, metadata_state),
                "threads": pipeline_core._social_producer_info("threads", model_threads),
            }
            qa_state, _qa_model = pipeline_core._qa_calistir(
                router, video_state, fact_state, editorial_state, reels_state,
                caption_state, threads_state, float(metadata["sure_saniye"]), log,
                duo_plan, duo_script, metadata.get("content_tone") or "dengeli",
                kullanici_notu=metadata.get("production_notes") or "",
                social_provenance=social_provenance,
            )
            qa_state = pipeline_core._otv_qa_zorla(
                qa_state, reels_state, caption_state, threads_state, fact_state, log,
            )
            expected_mode = pipeline_core._beklenen_gercek_mod(duo_plan, duo_script)
            qa_state = pipeline_core._solo_duo_qa_korumasini_uygula(qa_state, expected_mode, log)
            overall, supported_targets, failing_checks = pipeline_core._qa_sonucunu_coz(
                qa_state, reels_state, float(metadata["sure_saniye"]), log,
                str(session_audio), expected_mode=expected_mode,
            )
            qa_state = dict(pipeline_core._object_state_or_empty(qa_state))
            qa_state.setdefault("social_asset_provenance", social_provenance)
            qa_state["overall"] = overall
            qa_state["regeneration_targets"] = (
                supported_targets if type(supported_targets) is list
                else ["QA_INVALID_REGENERATION_TARGETS"]
            )
            qa_state["qa_unavailable"] = self._normalize_qa_unavailable(qa_state)

            qa_state, caption_state, threads_state = self._quarantine_social_qa_outputs(
                qa_state, caption_state, threads_state,
            )
            reels_state, qa_state = pipeline_core._kapak_qa_durumunu_uygula(
                reels_state, qa_state,
            )
            qa_pass = self._qa_state_passed(qa_state)

            manifest = self.store.read(session_id)
            staged_paths = {
                "reels_state": self._write_json(session_id, "reels_state", reels_state),
                "duo_plan": self._write_json(session_id, "duo_plan", duo_plan),
                "duo_script": self._write_json(session_id, "duo_script", duo_script),
                "caption_state": self._write_json(session_id, "caption_state", caption_state),
                "threads_state": self._write_json(session_id, "threads_state", threads_state),
            }
            context = {
                "model_reels": model_reels, "model_caption": model_caption,
                "model_threads": model_threads, "tts_model": tts_model,
                "ses_modu": ses_modu, "legacy_voice": metadata.get("legacy_voice") or "Autonoe",
                "content_tone": metadata.get("content_tone") or "dengeli",
                "production_notes": metadata.get("production_notes") or "",
                "dikey_kompozisyon": bool(metadata.get("dikey_kompozisyon")),
                "qa_rounds": 0,
            }
            context["qa_dependencies"] = {
                "tts_audio": (manifest.get("artifacts") or {}).get("tts_audio", {}).get("sha256"),
                **{
                    name: sha256_file(staged_paths[name])
                    for name in (
                        "reels_state", "duo_plan", "duo_script",
                        "caption_state", "threads_state",
                    )
                },
            }
            staged_paths["production_context"] = self._write_json(
                session_id, "production_context", context,
            )
            staged_paths["qa_state"] = self._write_json(session_id, "qa_state", qa_state)
            # One compare-and-swap publishes every social/QA dependency and
            # the final QA marker together; an interrupted write cannot
            # expose a mixed package.
            manifest = self.store.register_artifacts_atomic(
                session_id, manifest["revision"], staged_paths,
                input_hash=manifest.get("input_hash"),
            )
            if not qa_pass:
                manifest = self.store.transition(
                    session_id, manifest["revision"], "QA_KALDI",
                    error="Kontrollü tek QA geçişi PASS vermedi; render durduruldu.",
                )
                return {
                    "manifest": manifest, "qa_pass": False, "qa_state": qa_state,
                    "supported_targets": list(supported_targets) if type(supported_targets) is list else [],
                    "failing_checks": failing_checks,
                }
            # QA PASS commits the Threads text to the review gate. The cover
            # is prepared only after the user approves this exact artifact
            # (see prepare_cover_after_threads_approval), so a Threads
            # regeneration never invalidates an already-approved cover.
            manifest = self.store.transition(
                session_id, manifest["revision"], "THREADS_BEKLIYOR",
            )
            threads_quarantined = (
                isinstance(qa_state.get("social_asset_status"), dict)
                and (qa_state["social_asset_status"].get("threads") or {}).get("status") == "QUARANTINE_ASSET"
            )
            return {
                "manifest": manifest, "qa_pass": True, "threads_review": True,
                "threads_quarantined": threads_quarantined,
                "caption_state": caption_state,
                "threads_state": threads_state, "qa_state": qa_state,
            }
        except Exception as exc:
            cancel_future = getattr(threads_future, "cancel", None)
            if callable(cancel_future):
                cancel_future()
            self._mark_recoverable(session_id, exc)
            raise

    def reevaluate_cover(
        self, session_id: str, router, note: str, log=None, *, task_id: str = "",
    ) -> dict[str, Any]:
        """Regenerate only cover titles, then re-run QA against the unchanged audio."""
        log = self._log(log)
        note = str(note or "").strip()
        if not note:
            raise ValueError("Kapak yeniden değerlendirme notu boş olamaz.")
        manifest = self.store.read(session_id)
        self._require_controlled(manifest)
        if manifest.get("status") != "KAPAK_BEKLIYOR":
            raise InvalidTransition("Kapak notu yalnız kapak onay aşamasında gönderilebilir.")
        self._require_no_pending_revision(manifest, "caption")
        self._require_no_pending_revision(manifest, "threads")
        pending = (manifest.get("metadata") or {}).get("pending_revisions") or {}
        pending_cover = pending.get("cover") if isinstance(pending, dict) else None
        if pending_cover and str(pending_cover.get("task_id") or "") != str(task_id or ""):
            raise SessionError("Kapak için başka bir düzeltme işi bekliyor.")
        # The feedback note and the approval invalidation are persisted only
        # inside the atomic package commit below; until then the previous
        # package (artifacts and approvals) stays fully intact.
        metadata = manifest.get("metadata") or {}
        video_state = self._load_json(session_id, "video_state")
        fact_state = self._load_json(session_id, "fact_state")
        editorial_state = self._load_json(session_id, "editorial_state")
        reels_state = self._load_json(session_id, "reels_state")
        duo_plan = self._load_json(session_id, "duo_plan")
        duo_script = self._load_json(session_id, "duo_script")
        caption_state = self._load_json(session_id, "caption_state")
        threads_state = self._load_json(session_id, "threads_state")
        context = self._load_json(session_id, "production_context")
        checkpoint = self._load_json(session_id, "script_checkpoint")
        qa_context = {
            "detective_state": checkpoint.get("detective_state") or {},
            "hook_state": checkpoint.get("hook_state") or {},
            "hook_ajan_basarili": True,
        }
        updated_reels = pipeline_core.kapaklari_yeniden_uret(
            router, reels_state, qa_context, fact_state, editorial_state, log,
            qa_geri_bildirimi=note,
        )
        if not isinstance(updated_reels, dict) or not updated_reels.get("kapak_basliklari"):
            raise SessionError("Kapak yeniden değerlendirmesi doğrulanabilir başlık üretmedi.")
        reels_state = dict(updated_reels)
        reels_state.pop("kapak_secim", None)
        reels_state.pop("secilen_kapak", None)
        qa_notes = "\n\n".join(filter(None, [
            str(metadata.get("production_notes") or ""),
            "KULLANICININ KAPAK YENİDEN DEĞERLENDİRME NOTU:\n" + note,
        ]))
        # Regenerated candidates must receive the same specialist selection used
        # by the normal cover QA path; otherwise _kapak_qa_adayi is unverified.
        reels_state = pipeline_core._kapak_qa_icin_sec(
            router, reels_state, video_state, fact_state, editorial_state,
            metadata.get("content_tone") or "dengeli",
            qa_notes,
            log, qa_context,
        )
        social_provenance = context.get("social_asset_provenance") or {}
        audio_path = self._artifact_path(manifest, "tts_audio")
        qa_state, _qa_model = pipeline_core._qa_calistir(
            router, video_state, fact_state, editorial_state, reels_state,
            caption_state, threads_state, float(metadata["sure_saniye"]), log,
            duo_plan, duo_script, metadata.get("content_tone") or "dengeli",
            kullanici_notu=qa_notes, social_provenance=social_provenance,
        )
        qa_state = pipeline_core._otv_qa_zorla(
            qa_state, reels_state, caption_state, threads_state, fact_state, log,
        )
        expected_mode = pipeline_core._beklenen_gercek_mod(duo_plan, duo_script)
        qa_state = pipeline_core._solo_duo_qa_korumasini_uygula(qa_state, expected_mode, log)
        overall, supported_targets, failing_checks = pipeline_core._qa_sonucunu_coz(
            qa_state, reels_state, float(metadata["sure_saniye"]), log,
            str(audio_path), expected_mode=expected_mode,
        )
        qa_state = dict(pipeline_core._object_state_or_empty(qa_state))
        qa_state.setdefault("social_asset_provenance", social_provenance)
        qa_state["overall"] = overall
        qa_state["regeneration_targets"] = (
            supported_targets if type(supported_targets) is list
            else ["QA_INVALID_REGENERATION_TARGETS"]
        )
        qa_state["qa_unavailable"] = self._normalize_qa_unavailable(qa_state)
        qa_state = self._carry_empty_social_quarantine(
            qa_state, self._load_json(session_id, "qa_state"),
            caption_state, threads_state,
        )
        reels_state, qa_state = pipeline_core._kapak_qa_durumunu_uygula(reels_state, qa_state)
        qa_pass = self._qa_state_passed(qa_state)
        if qa_pass:
            if pipeline_core._kapak_qa_adayi(reels_state) is None:
                qa_pass = False
                failing_checks = list(failing_checks or []) + ["cover_selection_unverified"]
        if not qa_pass:
            # Keep the previously approved/previewable cover package intact:
            # nothing was written, approvals included.
            return {
                "manifest": self.store.read(session_id), "qa_pass": False,
                "qa_state": qa_state,
                "supported_targets": list(supported_targets) if type(supported_targets) is list else [],
                "failing_checks": failing_checks,
            }
        threads_hash = (
            (manifest.get("artifacts") or {}).get("threads_state") or {}
        ).get("sha256")
        previous_qa_hash = (
            (manifest.get("artifacts") or {}).get("qa_state") or {}
        ).get("sha256")
        try:
            cover, records = self._build_and_stage_cover_package(
                session_id, router, manifest, log, reels_state, qa_state, context,
                feedback_note=note,
            )
        except SessionError as exc:
            # QA passed but the new preview could not be generated or
            # validated: the previous valid package stays committed.
            previous_cover = None
            try:
                previous_cover = self._load_json(session_id, "cover")
            except SessionError:
                previous_cover = None
            return {
                "manifest": self.store.read(session_id), "qa_pass": False,
                "qa_state": qa_state, "cover": previous_cover,
                "error": str(exc),
                "failing_checks": list(failing_checks or []) + ["cover_generation_failed"],
            }
        updated = self._commit_cover_package(
            session_id, manifest["revision"], records=records,
            threads_hash=threads_hash, previous_qa_hash=previous_qa_hash,
            new_qa_hash=records["qa_state"]["sha256"], new_qa_passed=True,
            feedback_note=note, stage_owner=task_id,
        )
        return {
            "manifest": updated, "qa_pass": True, "cover": cover,
            "reels_state": reels_state, "qa_state": qa_state,
        }

    @staticmethod
    def _threads_alternatives(threads_state: Any) -> list[str]:
        """Extract selectable alternative texts when the artifact carries any.

        The current Threads producer emits a single ``threads_aciklamasi``
        and no alternatives; this only reads an alternatives list if a
        future/manual artifact provides one. It never invents alternatives.
        """
        if not isinstance(threads_state, dict):
            return []
        raw = threads_state.get("alternatives") or threads_state.get("threads_alternatifleri") or []
        if not isinstance(raw, list):
            return []
        texts: list[str] = []
        for item in raw:
            if isinstance(item, dict):
                value = item.get("threads_aciklamasi") or item.get("text") or ""
            else:
                value = item
            value = str(value or "").strip()
            if value:
                texts.append(value)
        return texts

    def _threads_review_artifacts(self, session_id: str, manifest: dict[str, Any]):
        """Load the durable Threads/QA pair; QA must be bound to this Threads hash."""
        threads_state = self._load_json(session_id, "threads_state")
        try:
            qa_state = self._load_json(session_id, "qa_state")
        except SessionError:
            qa_state = None
        package = self._load_verified_qa_package(session_id, manifest)
        qa_pass = package is not None and self._qa_state_passed(package[1])
        return threads_state, qa_state, qa_pass

    def threads_review_package(self, session_id: str) -> dict[str, Any]:
        """Return the exact durable Threads text awaiting review (no generation)."""
        manifest = self.store.read(session_id)
        self._require_controlled(manifest)
        if manifest.get("status") != "THREADS_BEKLIYOR":
            raise InvalidTransition("Threads inceleme paketi yalnız Threads onay aşamasında açılır.")
        threads_state, qa_state, qa_pass = self._threads_review_artifacts(session_id, manifest)
        caption_state = self._load_json(session_id, "caption_state")
        threads_quarantined = (
            isinstance(qa_state, dict)
            and isinstance(qa_state.get("social_asset_status"), dict)
            and (qa_state["social_asset_status"].get("threads") or {}).get("status") == "QUARANTINE_ASSET"
        )
        return {
            "manifest": manifest, "qa_pass": qa_pass and not threads_quarantined,
            "threads_quarantined": threads_quarantined, "qa_state": qa_state,
            "caption_state": caption_state, "threads_state": threads_state,
            "alternatives": self._threads_alternatives(threads_state),
        }

    @staticmethod
    def _untouched_social_quarantine_assets(
        qa_state: Any, previous_caption: Any, previous_threads: Any,
        edited_assets: set[str],
    ) -> list[str]:
        """Return non-empty prior social assets newly rejected by this edit.

        A targeted edit may replace only the asset the user changed. If QA
        rejects the untouched sibling asset, the whole candidate package must
        remain uncommitted so its previously reviewed text is not erased.
        Already-empty/quarantined assets do not count as lost prior content.
        """
        if not isinstance(qa_state, dict):
            return []
        statuses = qa_state.get("social_asset_status")
        if not isinstance(statuses, dict):
            return []
        previous_caption = previous_caption if isinstance(previous_caption, dict) else {}
        previous_threads = previous_threads if isinstance(previous_threads, dict) else {}
        caption_text = str(previous_caption.get("reels_aciklamasi") or "").strip()
        caption_tags = previous_caption.get("reels_hashtagleri") or []
        previous = {
            "caption": bool(
                caption_text
                or (isinstance(caption_tags, list) and any(str(tag).strip() for tag in caption_tags))
            ),
            "threads": bool(str(previous_threads.get("threads_aciklamasi") or "").strip()),
        }
        return [
            asset for asset in ("caption", "threads")
            if asset not in edited_assets
            and previous[asset]
            and isinstance(statuses.get(asset), dict)
            and statuses[asset].get("status") == "QUARANTINE_ASSET"
        ]

    def _apply_threads_candidate(
        self, session_id: str, router, candidate_threads: Any, model_threads: Any,
        qa_note: str, log, *, candidate_caption: Any = None,
        clear_threads_feedback: bool = False, clear_caption_feedback: bool = False,
        task_id: str = "",
    ) -> dict[str, Any]:
        """QA a targeted social edit against the preserved audio package.

        The candidate caption/Threads text and its QA result are staged as
        immutable files and become visible in one manifest compare-and-swap.
        On QA failure the previously reviewed social package stays intact.
        TTS audio and any render artifact are never regenerated here.
        """
        log = self._log(log)
        manifest = self.store.read(session_id)
        self._require_controlled(manifest)
        if manifest.get("status") != "THREADS_BEKLIYOR":
            raise InvalidTransition("Threads yeniden üretimi yalnız Threads onay aşamasında çalışır.")
        manual_threads_candidate = candidate_threads is not None
        if candidate_threads is None:
            candidate_threads = self._load_json(session_id, "threads_state")
        if manual_threads_candidate and (
            not isinstance(candidate_threads, dict)
            or not str(candidate_threads.get("threads_aciklamasi") or "").strip()
        ):
            raise SessionError("Yeni Threads metni boş; önceki metin korundu.")
        if candidate_caption is not None:
            candidate_caption = pipeline_core._caption_state_normalize(candidate_caption, log)
            if not str(candidate_caption.get("reels_aciklamasi") or "").strip():
                raise SessionError("Manuel caption boş; önceki caption korundu.")
        metadata = manifest.get("metadata") or {}
        video_state = self._load_json(session_id, "video_state")
        fact_state = self._load_json(session_id, "fact_state")
        editorial_state = self._load_json(session_id, "editorial_state")
        reels_state = self._load_json(session_id, "reels_state")
        duo_plan = self._load_json(session_id, "duo_plan")
        duo_script = self._load_json(session_id, "duo_script")
        previous_caption = self._load_json(session_id, "caption_state")
        caption_state = previous_caption
        previous_threads = self._load_json(session_id, "threads_state")
        context = self._load_json(session_id, "production_context")
        if candidate_caption is not None:
            caption_state = candidate_caption
        if not isinstance(candidate_threads, dict):
            candidate_threads = pipeline_core._threads_state_normalize(candidate_threads)
        # The preserved TTS artifact is a hard precondition: Threads work
        # must never fall back to producing audio again.
        audio_path = self._artifact_path(manifest, "tts_audio")
        previous_qa: dict[str, Any] = {}
        try:
            loaded_qa = self._load_json(session_id, "qa_state")
            if isinstance(loaded_qa, dict):
                previous_qa = loaded_qa
        except SessionError:
            previous_qa = {}
        previous_provenance = previous_qa.get("social_asset_provenance") or {}
        caption_state, candidate_threads = pipeline_core._otv_sosyal_kilitle(
            reels_state, caption_state, candidate_threads, fact_state, log,
        )
        if manual_threads_candidate and not str((candidate_threads or {}).get("threads_aciklamasi") or "").strip():
            raise SessionError("Yeni Threads metni ÖTV kilidi sonrasında boş kaldı; önceki metin korundu.")
        social_provenance = {
            "caption": (
                {"source": "manual", "model": "user"}
                if candidate_caption is not None else previous_provenance.get("caption")
                or pipeline_core._social_producer_info("caption", context.get("model_caption") or "agentic")
            ),
            "threads": (
                {"source": "manual", "model": "user"}
                if model_threads == "manual" else pipeline_core._social_producer_info("threads", model_threads)
            ),
        }
        qa_notes = "\n\n".join(filter(None, [
            str(metadata.get("production_notes") or ""),
            (f"KULLANICININ THREADS YENİDEN DEĞERLENDİRME NOTU:\n{qa_note}") if qa_note else "",
            "KULLANICI CAPTION METNİNİ MANUEL GİRDİ." if candidate_caption is not None else "",
            "KULLANICI THREADS METNİNİ MANUEL GİRDİ." if model_threads == "manual" else "",
        ]))
        qa_state, _qa_model = pipeline_core._qa_calistir(
            router, video_state, fact_state, editorial_state, reels_state,
            caption_state, candidate_threads, float(metadata["sure_saniye"]), log,
            duo_plan, duo_script, metadata.get("content_tone") or "dengeli",
            kullanici_notu=qa_notes, social_provenance=social_provenance,
        )
        qa_state = pipeline_core._otv_qa_zorla(
            qa_state, reels_state, caption_state, candidate_threads, fact_state, log,
        )
        expected_mode = pipeline_core._beklenen_gercek_mod(duo_plan, duo_script)
        qa_state = pipeline_core._solo_duo_qa_korumasini_uygula(qa_state, expected_mode, log)
        overall, supported_targets, failing_checks = pipeline_core._qa_sonucunu_coz(
            qa_state, reels_state, float(metadata["sure_saniye"]), log,
            str(audio_path), expected_mode=expected_mode,
        )
        qa_state = dict(pipeline_core._object_state_or_empty(qa_state))
        qa_state.setdefault("social_asset_provenance", social_provenance)
        qa_state["overall"] = overall
        qa_state["regeneration_targets"] = (
            supported_targets if type(supported_targets) is list
            else ["QA_INVALID_REGENERATION_TARGETS"]
        )
        qa_state["qa_unavailable"] = self._normalize_qa_unavailable(qa_state)
        qa_state, caption_state, candidate_threads = self._quarantine_social_qa_outputs(
            qa_state, caption_state, candidate_threads,
        )
        reels_state, qa_state = pipeline_core._kapak_qa_durumunu_uygula(reels_state, qa_state)
        qa_pass = self._qa_state_passed(qa_state)
        social_status = qa_state.get("social_asset_status")
        social_status = social_status if isinstance(social_status, dict) else {}
        rejected_candidate_assets = []
        if (
            candidate_caption is not None
            and isinstance(social_status.get("caption"), dict)
            and social_status["caption"].get("status") == "QUARANTINE_ASSET"
        ):
            rejected_candidate_assets.append("caption")
        if (
            manual_threads_candidate
            and isinstance(social_status.get("threads"), dict)
            and social_status["threads"].get("status") == "QUARANTINE_ASSET"
        ):
            rejected_candidate_assets.append("threads")
        edited_assets = set()
        if candidate_caption is not None:
            edited_assets.add("caption")
        if manual_threads_candidate:
            edited_assets.add("threads")
        untouched_rejected_assets = self._untouched_social_quarantine_assets(
            qa_state, previous_caption, previous_threads,
            edited_assets,
        )
        # A social-only quarantine may let the initial MANUEL production
        # continue, but a rejected replacement must never overwrite either
        # the candidate's previous value or an untouched sibling asset.
        if rejected_candidate_assets or untouched_rejected_assets or not qa_pass:
            return {
                "manifest": self.store.read(session_id), "qa_pass": False,
                "qa_state": qa_state, "caption_state": self._load_json(session_id, "caption_state"),
                "threads_state": previous_threads,
                "alternatives": self._threads_alternatives(previous_threads),
                "supported_targets": list(supported_targets) if type(supported_targets) is list else [],
                "failing_checks": failing_checks,
                "rejected_assets": sorted(set(rejected_candidate_assets + untouched_rejected_assets)),
            }
        context = dict(context) if isinstance(context, dict) else {}
        context["model_threads"] = model_threads
        context["social_asset_provenance"] = social_provenance
        staged_paths = {
            "reels_state": self._write_json(session_id, "reels_state", reels_state),
            "caption_state": self._write_json(session_id, "caption_state", caption_state),
            "threads_state": self._write_json(session_id, "threads_state", candidate_threads),
        }
        context["qa_dependencies"] = {
            "tts_audio": (manifest.get("artifacts") or {}).get("tts_audio", {}).get("sha256"),
            "reels_state": sha256_file(staged_paths["reels_state"]),
            "duo_plan": (manifest.get("artifacts") or {}).get("duo_plan", {}).get("sha256"),
            "duo_script": (manifest.get("artifacts") or {}).get("duo_script", {}).get("sha256"),
            "caption_state": sha256_file(staged_paths["caption_state"]),
            "threads_state": sha256_file(staged_paths["threads_state"]),
        }
        staged_paths["production_context"] = self._write_json(
            session_id, "production_context", context,
        )
        staged_paths["qa_state"] = self._write_json(session_id, "qa_state", qa_state)
        manifest = self.store.register_artifacts_atomic(
            session_id, manifest["revision"], staged_paths,
            input_hash=manifest.get("input_hash"),
            approvals=["threads", "cover", "cover_visual"],
            stages=["caption", "threads"],
            stage_owner=task_id,
            clear_feedback_stages=[
                stage for stage, clear in (
                    ("threads", clear_threads_feedback),
                    ("caption", clear_caption_feedback),
                ) if clear
            ],
        )
        threads_quarantined = (
            isinstance(qa_state.get("social_asset_status"), dict)
            and (qa_state["social_asset_status"].get("threads") or {}).get("status") == "QUARANTINE_ASSET"
        )
        return {
            "manifest": manifest, "qa_pass": True,
            "threads_quarantined": threads_quarantined,
            "caption_state": caption_state, "threads_state": candidate_threads,
            "qa_state": qa_state,
            "alternatives": self._threads_alternatives(candidate_threads),
            "model_threads": model_threads,
        }

    def reevaluate_threads(
        self, session_id: str, router, note: str, log=None, *, task_id: str = "",
    ) -> dict[str, Any]:
        """Regenerate only Threads from user feedback and re-run QA on it.

        The preserved TTS artifact (and any not-yet-rendered state) is
        reused as-is: this method never calls the TTS-capable agentic
        pipeline and never renders. The previous Threads approval is
        invalidated before generation so it cannot cover new content.
        """
        log = self._log(log)
        note = str(note or "").strip()
        if not note:
            raise ValueError("Threads yeniden üretim notu boş olamaz.")
        manifest = self.store.read(session_id)
        self._require_controlled(manifest)
        if manifest.get("status") != "THREADS_BEKLIYOR":
            raise InvalidTransition("Threads notu yalnız Threads onay aşamasında gönderilebilir.")
        # Invalidate-before-generate: even a failed regeneration must not
        # leave the previous approval usable for unseen new content.
        manifest = self.store.update_stage_feedback(
            session_id, manifest["revision"], "threads", note,
        )
        metadata = manifest.get("metadata") or {}
        video_state = self._load_json(session_id, "video_state")
        fact_state = self._load_json(session_id, "fact_state")
        editorial_state = self._load_json(session_id, "editorial_state")
        new_threads, model_threads = pipeline_core._threads_calistir(
            router, video_state, fact_state, editorial_state, log,
            metadata.get("content_tone") or "dengeli",
            qa_geri_bildirimi=note,
            kullanici_notu=metadata.get("production_notes") or "",
        )
        if not isinstance(new_threads, dict) or not str(
            new_threads.get("threads_aciklamasi") or ""
        ).strip():
            raise SessionError("Threads modeli geçerli bir metin üretmedi; önceki metin korundu.")
        return self._apply_threads_candidate(
            session_id, router, new_threads, model_threads, note, log,
            clear_threads_feedback=True, task_id=task_id,
        )

    def set_manual_caption(
        self, session_id: str, router, text: str, log=None, *, task_id: str = "",
    ) -> dict[str, Any]:
        """Use the user's exact caption draft; QA it without touching TTS/render."""
        log = self._log(log)
        note = str(text or "").strip()
        if not note:
            raise ValueError("Manuel caption boş olamaz.")
        manifest = self.store.read(session_id)
        self._require_controlled(manifest)
        if manifest.get("status") != "THREADS_BEKLIYOR":
            raise InvalidTransition("Manuel caption yalnız sosyal çıktı inceleme aşamasında düzenlenebilir.")
        manifest = self.store.update_stage_feedback(
            session_id, manifest["revision"], "caption", note,
        )
        hashtags = re.findall(r"(?<!\w)#[\w]+", note, flags=re.UNICODE)
        caption_text = re.sub(r"(?<!\w)#[\w]+", "", note).strip()
        candidate = {
            "reels_aciklamasi": caption_text,
            "reels_hashtagleri": hashtags,
        }
        context = self._load_json(session_id, "production_context")
        return self._apply_threads_candidate(
            session_id, router, None, context.get("model_threads") or "unknown",
            "", log, candidate_caption=candidate, clear_caption_feedback=True,
            task_id=task_id,
        )

    def set_manual_threads(
        self, session_id: str, router, text: str, log=None, *, task_id: str = "",
    ) -> dict[str, Any]:
        """Use the user's exact Threads draft; QA it without touching TTS/render."""
        log = self._log(log)
        note = str(text or "").strip()
        if not note:
            raise ValueError("Manuel Threads metni boş olamaz.")
        manifest = self.store.read(session_id)
        self._require_controlled(manifest)
        if manifest.get("status") != "THREADS_BEKLIYOR":
            raise InvalidTransition("Manuel Threads yalnız sosyal çıktı inceleme aşamasında düzenlenebilir.")
        manifest = self.store.update_stage_feedback(
            session_id, manifest["revision"], "threads", note,
        )
        candidate = pipeline_core._threads_state_normalize(note)
        return self._apply_threads_candidate(
            session_id, router, candidate, "manual", note, log,
            clear_threads_feedback=True, task_id=task_id,
        )

    def select_threads_alternative(self, session_id: str, router, index: int, log=None) -> dict[str, Any]:
        """Select a carried alternative, then re-run QA exactly like a regeneration."""
        log = self._log(log)
        if type(index) is not int:
            raise ValueError("Threads alternatifi indeksi tam sayı olmalı.")
        manifest = self.store.read(session_id)
        self._require_controlled(manifest)
        if manifest.get("status") != "THREADS_BEKLIYOR":
            raise InvalidTransition("Threads alternatifi yalnız Threads onay aşamasında seçilebilir.")
        threads_state = self._load_json(session_id, "threads_state")
        alternatives = self._threads_alternatives(threads_state)
        if index < 0 or index >= len(alternatives):
            raise ValueError("Seçilen Threads alternatifi bulunamadı.")
        # The previous approval must not cover the selected content.
        self.store.invalidate_artifacts(
            session_id, manifest["revision"], [], approvals=["threads"],
        )
        candidate = pipeline_core._threads_state_normalize(alternatives[index])
        return self._apply_threads_candidate(
            session_id, router, candidate, "alternative", "", log,
        )

    def approve_threads(self, session_id: str, expected_revision: int, threads_hash: str) -> dict[str, Any]:
        """Approve the exact Threads artifact currently awaiting review.

        The supplied hash must be the current ``threads_state`` artifact
        and the verified QA package bound to it must PASS; a callback for
        a superseded generation is rejected here even if it reaches core.
        """
        manifest = self.store.read(session_id)
        self._require_controlled(manifest)
        if manifest.get("status") != "THREADS_BEKLIYOR":
            raise InvalidTransition("Threads yalnız onay bekleme durumunda onaylanabilir.")
        # C-2 (PR #55): a queued Threads correction blocks the old approval.
        self._require_no_pending_revision(manifest, "threads")
        self._require_no_pending_revision(manifest, "caption")
        record = (manifest.get("artifacts") or {}).get("threads_state")
        current_hash = record.get("sha256") if isinstance(record, dict) else None
        if not current_hash or str(threads_hash or "") != current_hash:
            raise SessionError("Bu Threads onayı eski veya değişmiş içeriğe ait; güncel metni onayla.")
        package = self._load_verified_qa_package(session_id, manifest)
        if package is None or not self._qa_state_passed(package[1]):
            raise SessionError("Güncel Threads metni için PASS vermiş QA paketi doğrulanamadı.")
        social_status = package[1].get("social_asset_status") or {}
        threads_status = social_status.get("threads") if isinstance(social_status, dict) else None
        if isinstance(threads_status, dict) and threads_status.get("status") == "QUARANTINE_ASSET":
            raise SessionError("QA tarafından karantinaya alınan Threads metni onaylanamaz; karantinada bırak veya yeniden üret.")
        return self.store.approve_threads(session_id, expected_revision)

    def prepare_cover_after_threads_approval(
        self, session_id: str, router, log=None,
    ) -> dict[str, Any]:
        """Prepare the cover only after the current Threads approval verifies."""
        log = self._log(log)
        manifest = self.store.read(session_id)
        self._require_controlled(manifest)
        if manifest.get("status") != "THREADS_BEKLIYOR":
            raise InvalidTransition("Kapak hazırlığı yalnız Threads onay aşamasından sonra çalışır.")
        self._require_threads_approval(manifest)
        package = self._load_verified_qa_package(session_id, manifest)
        if package is None or not self._qa_state_passed(package[1]):
            raise SessionError("Kapak hazırlığı için güncel QA paketi doğrulanamadı.")
        try:
            existing_cover = self._load_json(session_id, "cover")
            self._verify_cover_binding(manifest)
        except SessionError:
            existing_cover = None
        if existing_cover is not None:
            manifest = self.store.transition(
                session_id, manifest["revision"], "KAPAK_BEKLIYOR",
            )
            return {
                "manifest": manifest, "qa_pass": True, "cover": existing_cover,
                "reels_state": self._load_json(session_id, "reels_state"),
                "qa_state": package[1],
            }
        return self._prepare_cover_approval(session_id, router, manifest, log)

    @staticmethod
    def _cover_title_key(title: Any) -> tuple[str, str, str]:
        if not isinstance(title, dict):
            return "", "", ""
        return tuple(
            str(title.get(key) or "").strip() for key in ("ust", "alt", "vurgu")
        )

    @staticmethod
    def _cover_alternatives(cover: dict[str, Any]) -> list[dict[str, Any]]:
        """Selectable title dicts; package, buttons and picks share this order."""
        return [
            dict(item) for item in (cover.get("alternatives") or [])
            if isinstance(item, dict) and str(item.get("ust") or "").strip()
        ]

    def _cover_selected_index(self, cover: dict[str, Any]) -> int | None:
        selected_key = self._cover_title_key(cover.get("selected"))
        if not any(selected_key):
            return None
        for index, item in enumerate(self._cover_alternatives(cover)):
            if self._cover_title_key(item) == selected_key:
                return index
        return None

    def cover_review_package(self, session_id: str) -> dict[str, Any]:
        """Return the exact durable cover awaiting review (no generation).

        ``alternatives`` are the title texts carried by the cover artifact;
        the only real visual the current producers create is the single
        ``visual_preview`` JPG/PNG pair, so no other image is ever offered.
        """
        manifest = self.store.read(session_id)
        self._require_controlled(manifest)
        if manifest.get("status") != "KAPAK_BEKLIYOR":
            raise InvalidTransition("Kapak inceleme paketi yalnız kapak onay aşamasında açılır.")
        cover = self._verify_cover_binding(manifest)
        jpg_hash, png_hash = self._cover_preview_hashes(cover)
        return {
            "manifest": manifest, "cover": cover,
            "alternatives": self._cover_alternatives(cover),
            "selected_index": self._cover_selected_index(cover),
            "preview_jpg_sha256": jpg_hash, "preview_png_sha256": png_hash,
            "preview_delivered": self._cover_preview_delivered(manifest, cover),
            "visual_approved": self._has_valid_cover_visual_approval(manifest),
        }

    def record_cover_preview_delivery(
        self, session_id: str, jpg_sha256: str, png_sha256: str,
    ) -> dict[str, Any]:
        """Persist that the exact preview pair was sent to the user.

        The caller must supply the JPG/PNG hashes of the photo it actually
        sent; they are verified against the current cover artifact on
        every attempt, so a record can never be written for a superseded
        preview. Idempotent for the same hashes: a retry after a partial
        failure does not rewrite the manifest again.

        ``RevisionConflict`` (a concurrent callback advanced the manifest
        between the photo send and this write) is retried a bounded number
        of times with a fresh read -- the photo is never resent for a
        record-only retry. Exhausting the retries raises, leaving the
        task incomplete so the parent can offer the explicit
        ``cov_review`` recovery instead of treating the photo send alone
        as proof of delivery.
        """
        if not re.fullmatch(r"[0-9a-f]{64}", str(jpg_sha256 or "")) or not re.fullmatch(
            r"[0-9a-f]{64}", str(png_sha256 or ""),
        ):
            raise SessionError("Kapak önizleme teslim kaydı için JPG/PNG özetleri zorunlu.")
        attempts = 5
        for attempt in range(attempts):
            manifest = self.store.read(session_id)
            self._require_controlled(manifest)
            if manifest.get("status") != "KAPAK_BEKLIYOR":
                raise InvalidTransition("Kapak önizleme kaydı yalnız kapak onay aşamasında yapılır.")
            cover = self._load_json(session_id, "cover")
            expected_jpg, expected_png = self._cover_preview_hashes(cover)
            if not expected_jpg or (jpg_sha256, png_sha256) != (expected_jpg, expected_png):
                raise SessionError("Gönderilen kapak görseli, mevcut kapak artifact'iyle eşleşmiyor.")
            if self._cover_preview_delivered(manifest, cover):
                return manifest
            try:
                return self.store.record_cover_preview_delivery(
                    session_id, manifest["revision"], jpg_sha256, png_sha256,
                )
            except RevisionConflict:
                if attempt == attempts - 1:
                    raise
                time.sleep(0.05 * (attempt + 1))

    def approve_cover_visual(
        self, session_id: str, expected_revision: int, cover_hash: str,
    ) -> dict[str, Any]:
        """Approve the exact preview the user saw; stay in KAPAK_BEKLIYOR.

        The supplied hash must be the current ``cover`` artifact and the
        delivered-preview record must match its JPG/PNG hashes, so a stale
        button (or a preview that never reached Telegram) cannot approve.
        """
        manifest = self.store.read(session_id)
        self._require_controlled(manifest)
        if manifest.get("status") != "KAPAK_BEKLIYOR":
            raise InvalidTransition("Kapak görseli yalnız kapak onay durumunda onaylanabilir.")
        # C-2 (PR #55): a queued cover correction blocks the old visual approval.
        self._require_no_pending_revision(manifest, "cover")
        record = (manifest.get("artifacts") or {}).get("cover")
        current_hash = record.get("sha256") if isinstance(record, dict) else None
        if not current_hash or str(cover_hash or "") != current_hash:
            raise SessionError("Bu kapak onayı eski veya değişmiş içeriğe ait; güncel görseli onayla.")
        cover = self._verify_cover_binding(manifest)
        if not self._cover_preview_delivered(manifest, cover):
            raise SessionError("Kapak görseli Telegram ile gönderilmeden onaylanamaz.")
        return self.store.approve_cover_visual(session_id, expected_revision)

    def approve_cover(
        self, session_id: str, expected_revision: int,
        cover_hash: str | None = None,
    ) -> dict[str, Any]:
        """Final cover+title approval; only then may render be queued.

        Requires the delivered-preview record and the visual approval bound
        to the current cover artifact, in addition to the existing
        QA/reels/preview hash binding verified by the store transition.
        """
        manifest = self.store.read(session_id)
        self._require_controlled(manifest)
        # C-2 (PR #55): a queued cover correction blocks the final approval
        # (and therefore render) of the superseded cover package.
        for stage_name in ("cover", "caption", "threads"):
            self._require_no_pending_revision(manifest, stage_name)
        if cover_hash is not None:
            record = (manifest.get("artifacts") or {}).get("cover")
            current_hash = record.get("sha256") if isinstance(record, dict) else None
            if not current_hash or str(cover_hash or "") != current_hash:
                raise SessionError("Bu kapak onayı eski veya değişmiş içeriğe ait; güncel görseli onayla.")
        cover = self._verify_cover_binding(manifest)
        self._require_cover_preview_approved(manifest, cover)
        manifest = self.store.approve_cover(session_id, expected_revision)
        return self.store.transition(session_id, manifest["revision"], "E_KUYRUKTA")

    def select_cover_title(
        self, session_id: str, router, index: int, cover_hash: str, log=None,
    ) -> dict[str, Any]:
        """Approve the already-selected title or switch to another carried one.

        Selecting the current title finalises the hash-bound cover approval
        and queues render. Selecting a different title invalidates the
        previous visual/final approvals, re-runs the existing QA against
        the picked title (keeping the previous package untouched on QA
        failure) and prepares a fresh preview of the picked title; the
        user must see and approve that new preview before render. TTS,
        Threads and render are never re-run here.
        """
        log = self._log(log)
        if type(index) is not int:
            raise ValueError("Kapak başlığı indeksi tam sayı olmalı.")
        manifest = self.store.read(session_id)
        self._require_controlled(manifest)
        if manifest.get("status") != "KAPAK_BEKLIYOR":
            raise InvalidTransition("Kapak başlığı yalnız kapak onay aşamasında seçilebilir.")
        for stage_name in ("cover", "caption", "threads"):
            self._require_no_pending_revision(manifest, stage_name)
        record = (manifest.get("artifacts") or {}).get("cover")
        current_hash = record.get("sha256") if isinstance(record, dict) else None
        if not current_hash or str(cover_hash or "") != current_hash:
            raise SessionError("Bu başlık seçimi eski veya değişmiş kapağa ait; güncel seçenekleri kullan.")
        cover = self._verify_cover_binding(manifest)
        self._require_cover_preview_approved(manifest, cover)
        alternatives = self._cover_alternatives(cover)
        if index < 0 or index >= len(alternatives):
            raise ValueError("Seçilen kapak başlığı bulunamadı.")
        if index == self._cover_selected_index(cover):
            approved = self.approve_cover(session_id, manifest["revision"], current_hash)
            return {
                "manifest": approved, "qa_pass": True, "title_approved": True,
                "cover": cover, "selected_index": index,
            }
        picked = alternatives[index]
        picked_title = {key: picked.get(key, "") for key in ("ust", "alt", "vurgu")}
        threads_hash_before = (
            (manifest.get("artifacts") or {}).get("threads_state") or {}
        ).get("sha256")
        previous_qa_hash = (
            (manifest.get("artifacts") or {}).get("qa_state") or {}
        ).get("sha256")
        # Approvals are invalidated only inside the atomic package commit
        # below, after QA and preview generation both succeed; until then
        # the previous package remains fully valid and re-approvable.
        metadata = manifest.get("metadata") or {}
        video_state = self._load_json(session_id, "video_state")
        fact_state = self._load_json(session_id, "fact_state")
        editorial_state = self._load_json(session_id, "editorial_state")
        reels_state = self._load_json(session_id, "reels_state")
        duo_plan = self._load_json(session_id, "duo_plan")
        duo_script = self._load_json(session_id, "duo_script")
        caption_state = self._load_json(session_id, "caption_state")
        threads_state = self._load_json(session_id, "threads_state")
        context = self._load_json(session_id, "production_context")
        # The preserved TTS artifact is a hard precondition: a title change
        # must never fall back to producing audio again.
        audio_path = self._artifact_path(manifest, "tts_audio")
        previous_qa: dict[str, Any] = {}
        try:
            loaded_qa = self._load_json(session_id, "qa_state")
            if isinstance(loaded_qa, dict):
                previous_qa = loaded_qa
        except SessionError:
            previous_qa = {}
        social_provenance = previous_qa.get("social_asset_provenance") or context.get(
            "social_asset_provenance",
        ) or {}
        candidate = dict(reels_state) if isinstance(reels_state, dict) else {}
        candidate["secilen_kapak"] = dict(picked_title)
        candidate["kapak_secim"] = {
            "kaynak": "manual_user", "status": "PENDING", "secilen_index": index,
        }
        families = candidate.get("hook_families")
        if isinstance(families, list) and families and isinstance(families[0], dict):
            candidate["hook_families"] = [
                {**families[0], "kapak_ana": picked_title.get("ust", ""),
                 "kapak_alt": picked_title.get("alt", "")},
                *families[1:],
            ]
        qa_notes = "\n\n".join(filter(None, [
            str(metadata.get("production_notes") or ""),
            "KULLANICININ KAPAK BAŞLIĞI SEÇİMİ:\n"
            f"{picked_title.get('ust', '')} — {picked_title.get('alt', '')}",
        ]))
        qa_state, _qa_model = pipeline_core._qa_calistir(
            router, video_state, fact_state, editorial_state, candidate,
            caption_state, threads_state, float(metadata["sure_saniye"]), log,
            duo_plan, duo_script, metadata.get("content_tone") or "dengeli",
            kullanici_notu=qa_notes, social_provenance=social_provenance,
        )
        qa_state = pipeline_core._otv_qa_zorla(
            qa_state, candidate, caption_state, threads_state, fact_state, log,
        )
        expected_mode = pipeline_core._beklenen_gercek_mod(duo_plan, duo_script)
        qa_state = pipeline_core._solo_duo_qa_korumasini_uygula(qa_state, expected_mode, log)
        overall, supported_targets, failing_checks = pipeline_core._qa_sonucunu_coz(
            qa_state, candidate, float(metadata["sure_saniye"]), log,
            str(audio_path), expected_mode=expected_mode,
        )
        qa_state = dict(pipeline_core._object_state_or_empty(qa_state))
        qa_state.setdefault("social_asset_provenance", social_provenance)
        qa_state["overall"] = overall
        qa_state["regeneration_targets"] = (
            supported_targets if type(supported_targets) is list
            else ["QA_INVALID_REGENERATION_TARGETS"]
        )
        qa_state["qa_unavailable"] = self._normalize_qa_unavailable(qa_state)
        qa_state = self._carry_empty_social_quarantine(
            qa_state, previous_qa, caption_state, threads_state,
        )
        candidate, qa_state = pipeline_core._kapak_qa_durumunu_uygula(candidate, qa_state)
        qa_pass = self._qa_state_passed(qa_state)
        if qa_pass:
            if pipeline_core._kapak_qa_adayi(candidate) != picked_title:
                qa_pass = False
        if not qa_pass:
            # Keep-old-on-QA-fail: nothing was written -- reels/QA/cover
            # artifacts, the visual/final approvals and the preview
            # delivery record all stay exactly as they were, so the user
            # can re-approve the unchanged visual from the recovery
            # message or pick another title.
            return {
                "manifest": self.store.read(session_id), "qa_pass": False,
                "qa_state": qa_state, "cover": cover,
                "supported_targets": list(supported_targets) if type(supported_targets) is list else [],
                "failing_checks": failing_checks,
            }
        try:
            new_cover, records = self._build_and_stage_cover_package(
                session_id, router, manifest, log, candidate, qa_state, context,
            )
        except SessionError as exc:
            # QA passed but the new preview could not be generated or
            # validated: the previous valid package stays committed.
            return {
                "manifest": self.store.read(session_id), "qa_pass": False,
                "qa_state": qa_state, "cover": cover, "error": str(exc),
                "supported_targets": list(supported_targets) if type(supported_targets) is list else [],
                "failing_checks": list(failing_checks or []) + ["cover_generation_failed"],
            }
        if new_cover.get("selected") != picked_title:
            return {
                "manifest": self.store.read(session_id), "qa_pass": False,
                "qa_state": qa_state, "cover": cover,
                "error": "Yeni kapak başlığı seçilen başlıkla eşleşmiyor; önceki paket korundu.",
                "failing_checks": list(failing_checks or []) + ["cover_selection_unverified"],
            }
        updated = self._commit_cover_package(
            session_id, manifest["revision"], records=records,
            threads_hash=threads_hash_before, previous_qa_hash=previous_qa_hash,
            new_qa_hash=records["qa_state"]["sha256"], new_qa_passed=True,
        )
        return {
            "manifest": updated, "qa_pass": True, "cover": new_cover,
            "reels_state": candidate, "qa_state": qa_state,
            "title_approved": False, "title_changed": True,
            "selected_index": index,
        }

    def set_manual_cover_title(
        self, session_id: str, router, text: str, log=None, *, task_id: str = "",
    ) -> dict[str, Any]:
        """QA an exact user-entered cover title and prepare its fresh preview."""
        log = self._log(log)
        note = str(text or "").strip()
        if not note:
            raise ValueError("Manuel kapak başlığı boş olamaz.")
        parts = re.split(r"\s*\|\s*|\r?\n", note, maxsplit=1)
        upper = str(parts[0] or "").strip()
        lower = str(parts[1] or "").strip() if len(parts) > 1 else ""
        if not upper:
            raise ValueError("Manuel kapak üst başlığı boş olamaz.")
        manifest = self.store.read(session_id)
        self._require_controlled(manifest)
        if manifest.get("status") != "KAPAK_BEKLIYOR":
            raise InvalidTransition("Manuel başlık yalnız kapak onay aşamasında düzenlenebilir.")
        pending_revisions = (manifest.get("metadata") or {}).get("pending_revisions") or {}
        pending_cover = pending_revisions.get("cover") if isinstance(pending_revisions, dict) else None
        if pending_cover and str(pending_cover.get("task_id") or "") != str(task_id or ""):
            raise SessionError("Kapak için başka bir düzeltme işi bekliyor; eski manuel başlık reddedildi.")
        self._require_no_pending_revision(manifest, "caption")
        self._require_no_pending_revision(manifest, "threads")
        cover = self._verify_cover_binding(manifest)
        self._require_cover_preview_approved(manifest, cover)
        threads_hash_before = (
            (manifest.get("artifacts") or {}).get("threads_state") or {}
        ).get("sha256")
        previous_qa_hash = (
            (manifest.get("artifacts") or {}).get("qa_state") or {}
        ).get("sha256")
        metadata = manifest.get("metadata") or {}
        video_state = self._load_json(session_id, "video_state")
        fact_state = self._load_json(session_id, "fact_state")
        editorial_state = self._load_json(session_id, "editorial_state")
        reels_state = self._load_json(session_id, "reels_state")
        duo_plan = self._load_json(session_id, "duo_plan")
        duo_script = self._load_json(session_id, "duo_script")
        caption_state = self._load_json(session_id, "caption_state")
        threads_state = self._load_json(session_id, "threads_state")
        context = self._load_json(session_id, "production_context")
        audio_path = self._artifact_path(manifest, "tts_audio")
        previous_qa = self._load_json(session_id, "qa_state")
        social_provenance = previous_qa.get("social_asset_provenance") or context.get(
            "social_asset_provenance", {},
        ) or {}
        picked_title = {"ust": upper, "alt": lower, "vurgu": ""}
        candidate = dict(reels_state) if isinstance(reels_state, dict) else {}
        candidate["kapak_basliklari"] = [{**picked_title, "secilen": True}]
        candidate["secilen_kapak"] = dict(picked_title)
        candidate["kapak_secim"] = {
            "kaynak": "manual_user", "status": "PENDING", "secilen_index": 0,
        }
        families = candidate.get("hook_families")
        if isinstance(families, list) and families and isinstance(families[0], dict):
            candidate["hook_families"] = [
                {**families[0], "kapak_ana": upper, "kapak_alt": lower},
                *families[1:],
            ]
        qa_notes = "\n\n".join(filter(None, [
            str(metadata.get("production_notes") or ""),
            "KULLANICININ MANUEL KAPAK BAŞLIĞI:\n" + note,
        ]))
        qa_state, _qa_model = pipeline_core._qa_calistir(
            router, video_state, fact_state, editorial_state, candidate,
            caption_state, threads_state, float(metadata["sure_saniye"]), log,
            duo_plan, duo_script, metadata.get("content_tone") or "dengeli",
            kullanici_notu=qa_notes, social_provenance=social_provenance,
        )
        qa_state = pipeline_core._otv_qa_zorla(
            qa_state, candidate, caption_state, threads_state, fact_state, log,
        )
        expected_mode = pipeline_core._beklenen_gercek_mod(duo_plan, duo_script)
        qa_state = pipeline_core._solo_duo_qa_korumasini_uygula(qa_state, expected_mode, log)
        overall, supported_targets, failing_checks = pipeline_core._qa_sonucunu_coz(
            qa_state, candidate, float(metadata["sure_saniye"]), log,
            str(audio_path), expected_mode=expected_mode,
        )
        qa_state = dict(pipeline_core._object_state_or_empty(qa_state))
        qa_state.setdefault("social_asset_provenance", social_provenance)
        qa_state["overall"] = overall
        qa_state["regeneration_targets"] = (
            supported_targets if type(supported_targets) is list
            else ["QA_INVALID_REGENERATION_TARGETS"]
        )
        qa_state["qa_unavailable"] = self._normalize_qa_unavailable(qa_state)
        qa_state = self._carry_empty_social_quarantine(
            qa_state, previous_qa, caption_state, threads_state,
        )
        candidate, qa_state = pipeline_core._kapak_qa_durumunu_uygula(candidate, qa_state)
        if not self._qa_state_passed(qa_state):
            return {
                "manifest": self.store.read(session_id), "qa_pass": False,
                "qa_state": qa_state, "cover": cover,
                "failing_checks": failing_checks,
                "error": "Manuel kapak başlığı QA kontrolünden geçmedi; önceki kapak korundu.",
            }
        if pipeline_core._kapak_qa_adayi(candidate) != picked_title:
            return {
                "manifest": self.store.read(session_id), "qa_pass": False,
                "qa_state": qa_state, "cover": cover,
                "error": "Manuel kapak başlığı doğrulanamadı; önceki kapak korundu.",
                "failing_checks": list(failing_checks or []) + ["cover_selection_unverified"],
            }
        try:
            new_cover, records = self._build_and_stage_cover_package(
                session_id, router, manifest, log, candidate, qa_state, context,
                feedback_note=note,
            )
        except SessionError as exc:
            return {
                "manifest": self.store.read(session_id), "qa_pass": False,
                "qa_state": qa_state, "cover": cover, "error": str(exc),
                "failing_checks": list(failing_checks or []) + ["cover_generation_failed"],
            }
        updated = self._commit_cover_package(
            session_id, manifest["revision"], records=records,
            threads_hash=threads_hash_before, previous_qa_hash=previous_qa_hash,
            new_qa_hash=records["qa_state"]["sha256"], new_qa_passed=True,
            feedback_note=note, stage_owner=task_id,
        )
        return {
            "manifest": updated, "qa_pass": True, "cover": new_cover,
            "reels_state": candidate, "qa_state": qa_state,
            "title_approved": False, "title_changed": True, "manual_title": True,
        }

    def skip_quarantined_threads(self, session_id: str, router, log=None) -> dict[str, Any]:
        """Skip only a Threads asset explicitly quarantined by the bound QA package."""
        log = self._log(log)
        manifest = self.store.read(session_id)
        self._require_controlled(manifest)
        if manifest.get("status") != "THREADS_BEKLIYOR":
            raise InvalidTransition("Threads atlama yalnız Threads inceleme aşamasında kullanılabilir.")
        self._require_no_pending_revision(manifest, "threads")
        self._require_no_pending_revision(manifest, "caption")
        package = self._load_verified_qa_package(session_id, manifest)
        qa_state = package[1] if package is not None else None
        status = (qa_state or {}).get("social_asset_status") or {}
        threads_status = status.get("threads") if isinstance(status, dict) else None
        if (
            package is None or not self._qa_state_passed(qa_state)
            or not isinstance(threads_status, dict)
            or threads_status.get("status") != "QUARANTINE_ASSET"
        ):
            raise SessionError("Threads çıktısı QA tarafından karantinaya alınmamış; atlama izni yok.")
        manifest = self.store.transition(session_id, manifest["revision"], "KAPAK_BEKLIYOR")
        return self._prepare_cover_approval(session_id, router, manifest, log, refresh=True)

    def skip_quarantined_cover(self, session_id: str) -> dict[str, Any]:
        """Queue a render without a cover only when QA explicitly quarantined it."""
        manifest = self.store.read(session_id)
        self._require_controlled(manifest)
        if manifest.get("status") != "KAPAK_BEKLIYOR":
            raise InvalidTransition("Kapak atlama yalnız kapak onay aşamasında kullanılabilir.")
        self._require_no_pending_revision(manifest, "cover")
        self._require_no_pending_revision(manifest, "caption")
        self._require_no_pending_revision(manifest, "threads")
        package = self._load_verified_qa_package(session_id, manifest)
        if package is None or not self._qa_state_passed(package[1]):
            raise SessionError("Güncel çekirdek QA paketi doğrulanamadı; kapak atlanamaz.")
        qa_cover = package[1].get("cover_asset_status") or {}
        cover = self._load_json(session_id, "cover")
        artifacts = manifest.get("artifacts") or {}
        qa_hash = (artifacts.get("qa_state") or {}).get("sha256")
        reels_hash = (artifacts.get("reels_state") or {}).get("sha256")
        if (
            qa_cover.get("status") != "UNVERIFIED"
            or (cover or {}).get("qa_state_hash") != qa_hash
            or (cover or {}).get("reels_state_hash") != reels_hash
            or (cover or {}).get("visual_preview") is not None
            or (cover or {}).get("selected") is not None
        ):
            raise SessionError("Kapak yalnız QA tarafından doğrulanamadığında ve kullanılabilir önizleme yoksa atlanabilir.")

        def mark_skipped(current):
            metadata = dict(current.get("metadata") or {})
            metadata["cover_quarantined_skip"] = True
            current["metadata"] = metadata

        manifest = self.store._write_update(session_id, manifest["revision"], mark_skipped)
        return self.store.transition(session_id, manifest["revision"], "E_KUYRUKTA")

    def run_render(
        self, session_id: str, router, *, reserve_bytes: int, log=None,
        ilerlemeyi_guncelle=None,
    ) -> dict[str, Any]:
        log = self._log(log)
        manifest = self.store.read(session_id)
        self._require_controlled(manifest)
        for stage_name in ("cover", "caption", "threads"):
            self._require_no_pending_revision(manifest, stage_name)
        if manifest["status"] == "E_KUYRUKTA":
            manifest = self.store.transition(session_id, manifest["revision"], "E_CALISIYOR")
        elif manifest["status"] != "E_CALISIYOR":
            raise InvalidTransition("Render yalnız E_KUYRUKTA/E_CALISIYOR durumunda çalışır.")

        try:
            metadata = manifest.get("metadata") or {}
            qa_state = self._load_json(session_id, "qa_state")
            cover_skipped = metadata.get("cover_quarantined_skip") is True
            if cover_skipped:
                cover_record = self._load_json(session_id, "cover")
                cover_status = qa_state.get("cover_asset_status") or {}
                artifacts = manifest.get("artifacts") or {}
                if (
                    not self._qa_state_passed(qa_state)
                    or cover_status.get("status") != "UNVERIFIED"
                    or (cover_record or {}).get("qa_state_hash") != (artifacts.get("qa_state") or {}).get("sha256")
                    or (cover_record or {}).get("reels_state_hash") != (artifacts.get("reels_state") or {}).get("sha256")
                    or (cover_record or {}).get("visual_preview") is not None
                    or (cover_record or {}).get("selected") is not None
                ):
                    raise SessionError("Kapaksız render için QA karantina kanıtı doğrulanamadı.")
                legacy_continuation = False
            else:
                self._require_artifact_approval(manifest, "cover", "cover")
                legacy_continuation = self._legacy_cover_continuation_ok(manifest)
                bound_cover = self._verify_cover_binding(
                    manifest, allow_legacy=legacy_continuation,
                )
                if not legacy_continuation:
                    self._require_cover_preview_approved(manifest, bound_cover)
            self._verify_story_context(manifest, self._load_json(session_id, "story"))
            if not self._qa_state_passed(qa_state):
                raise SessionError("QA PASS doğrulanmadan render başlatılamaz.")
            # A completed render artifact is safe to reuse after a worker restart
            # only while it provably embeds the cover approved right now. A
            # render left over from a superseded cover (re-selected or
            # re-evaluated) is dropped so the old cover can never be delivered.
            try:
                existing_video = self._artifact_path(manifest, "final_video")
            except SessionError:
                existing_video = None
            if existing_video is not None and not legacy_continuation:
                try:
                    previous_payload = self._load_json(session_id, "payload")
                except SessionError:
                    previous_payload = None
                reusable = (
                    isinstance(previous_payload, dict)
                    and previous_payload.get("cover_quarantined_skip") is True
                ) if cover_skipped else self._render_used_approved_cover(manifest, previous_payload)
                if not reusable:
                    log("♻️ Önceki final video güncel kapak kararına bağlı değil; yeniden render ediliyor.")
                    manifest = self.store.invalidate_artifacts(
                        session_id, manifest["revision"], ["final_video", "payload"],
                    )
                    existing_video = None
            if existing_video is not None:
                manifest = self.store.transition(session_id, manifest["revision"], "TESLIM_HAZIR")
                return {"manifest": manifest, "final_video": str(existing_video)}

            metadata = manifest.get("metadata") or {}
            source = self.store.verify_source(session_id)
            if source is None:
                raise SessionError("Render için doğrulanmış kaynak video bulunamadı.")
            video_state = self._load_json(session_id, "video_state")
            fact_state = self._load_json(session_id, "fact_state")
            editorial_state = self._load_json(session_id, "editorial_state")
            if not cover_skipped:
                self._require_artifact_approval(manifest, "cover", "cover")
            story = self._load_json(session_id, "story")
            self._verify_story_context(manifest, story)
            cover = self._load_json(session_id, "cover")
            reels_state = self._load_json(session_id, "reels_state")
            duo_plan = self._load_json(session_id, "duo_plan")
            duo_script = self._load_json(session_id, "duo_script")
            caption_state = self._load_json(session_id, "caption_state")
            threads_state = self._load_json(session_id, "threads_state")
            qa_state = self._load_json(session_id, "qa_state")
            context = self._load_json(session_id, "production_context")
            audio_path = self._verified_render_audio_path(manifest)
            state = {
                "content_tone": context.get("content_tone", "dengeli"),
                "kullanici_notu": context.get("production_notes", ""),
                "video_state": video_state, "fact_state": fact_state,
                "editorial_state": editorial_state,
                "anlati_ekseni": story.get("anlati_ekseni"),
                "anlatim_modu_karari": pipeline_core._mod_karari_al(editorial_state),
                "reels_state": reels_state, "duo_plan": duo_plan, "duo_script": duo_script,
                "ses_modu": context.get("ses_modu"),
                "qa_regeneration_rounds": 0, "qa_pass": True,
                "caption_state": caption_state, "threads_state": threads_state,
                "qa_state_final": qa_state, "ses_dosyasi_son": str(audio_path),
            }
            prepared_cover_dir = None
            prepared_cover = {}
            preview = cover.get("visual_preview")
            if preview is not None:
                prepared_cover_dir = Path(tempfile.mkdtemp(prefix="rlstg-approved-cover-"))
                jpg_source = self._artifact_path(manifest, "cover_preview_jpg")
                png_source = self._artifact_path(manifest, "cover_preview_png")
                jpg_target = prepared_cover_dir / "kapak.jpg"
                png_target = prepared_cover_dir / "katman.png"
                shutil.copy2(jpg_source, jpg_target)
                shutil.copy2(png_source, png_target)
                prepared_cover = {
                    "kapak_jpg": str(jpg_target), "katman_png": str(png_target),
                    "genislik": preview.get("genislik"), "yukseklik": preview.get("yukseklik"),
                    "saniye": preview.get("saniye"), "kare_kaynagi": preview.get("kare_kaynagi"),
                    "kare_gerekcesi": preview.get("kare_gerekcesi"), "ust": preview.get("ust"),
                    "alt": preview.get("alt"), "baslik_kaynagi": preview.get("baslik_kaynagi"),
                }
            try:
                payload = pipeline_core._render_video_stage(
                    router=router, temp_input_video=str(source),
                    sure_saniye=float(metadata["sure_saniye"]),
                    video_state=video_state, fact_state=fact_state, editorial_state=editorial_state,
                    reels_state=reels_state, caption_state=caption_state, threads_state=threads_state,
                    ses_basarili=True, ses_dosyasi=str(audio_path),
                    legacy_voice=context.get("legacy_voice", "Autonoe"),
                    model_reels=context.get("model_reels", "agentic"),
                    kullanilan_ses_modeli=context.get("tts_model"),
                    model_threads=context.get("model_threads", "unknown"),
                    ses_modu=context.get("ses_modu", "DUO"),
                    qa_rounds=0, qa_state=qa_state, qa_pass=True,
                    duo_plan=duo_plan, duo_script=duo_script,
                    log_ekle=log, ilerlemeyi_guncelle=ilerlemeyi_guncelle,
                    dikey_kompozisyon=bool(context.get("dikey_kompozisyon")),
                    kullanici_notu=context.get("production_notes", ""),
                    pipeline_started=None, state=state,
                    prepared_cover=prepared_cover,
                    prepared_cover_dir=str(prepared_cover_dir) if prepared_cover_dir else None,
                )
            finally:
                if prepared_cover_dir:
                    shutil.rmtree(prepared_cover_dir, ignore_errors=True)
            final_path = Path(str(payload.get("final_video") or ""))
            if not final_path.is_file():
                raise SessionError("FFmpeg final video üretmedi; teslim hazır durumu verilmiyor.")
            self.store.check_stage_capacity("E", final_path.stat().st_size, reserve_bytes)
            if preview is not None and not payload.get("kapak"):
                raise SessionError(
                    "Onaylı kapak render çıktısında bulunamadı; teslim hazır işaretlenmedi."
                )
            stored_video = self._store_file(session_id, "final_video", final_path, ".mp4")
            payload["final_video"] = str(stored_video)
            payload["temp_input_video"] = str(source)
            payload["ses_dosyasi"] = str(audio_path)
            # Bind this render to the exact cover package it embedded, so a
            # later cover change can never reuse (or deliver) this video.
            if not cover_skipped:
                payload[self._RENDER_COVER_BINDING] = self._cover_render_binding(manifest, cover)
            else:
                payload["cover_quarantined_skip"] = True
            manifest = self.store.register_artifact(
                session_id, self.store.read(session_id)["revision"], "final_video", stored_video,
            )
            manifest = self._register_json(session_id, "payload", payload)
            manifest = self.store.transition(session_id, manifest["revision"], "TESLIM_HAZIR")
            return {"manifest": manifest, "payload": payload, "final_video": str(stored_video)}
        except Exception as exc:
            self._mark_recoverable(session_id, exc)
            raise
