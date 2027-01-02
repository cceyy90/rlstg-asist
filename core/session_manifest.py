"""Durable controlled-session manifests (infrastructure only).

This module deliberately does not start workers, call Telegram, or alter the
Reels production pipeline. Later orchestration/UI layers may use this store.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Iterator


SCHEMA_VERSION = 1
SESSION_TTL_SECONDS = 24 * 60 * 60

STATES = frozenset({
    "A_KUYRUKTA", "A_CALISIYOR", "HIKAYE_BEKLIYOR",
    "B_KUYRUKTA", "B_CALISIYOR", "SENARYO_BEKLIYOR",
    "METIN_ONAYI_BEKLIYOR", "C_KUYRUKTA", "C_CALISIYOR",
    "THREADS_BEKLIYOR", "KAPAK_BEKLIYOR", "E_KUYRUKTA", "E_CALISIYOR",
    "TESLIM_HAZIR", "GONDERILIYOR", "TESLIM_EDILDI",
    "ADAY_YOK", "HIKAYE_YOK", "QA_KALDI",
    "HATA_KURTARILABILIR", "HATA_KALICI", "TESLIM_BELIRSIZ",
    "IPTAL", "SURESI_DOLDU",
})

TRANSITIONS = {
    "A_KUYRUKTA": {"A_CALISIYOR"},
    "A_CALISIYOR": {"HIKAYE_BEKLIYOR", "ADAY_YOK", "HIKAYE_YOK"},
    "HIKAYE_BEKLIYOR": {"B_KUYRUKTA"},
    "B_KUYRUKTA": {"B_CALISIYOR", "HIKAYE_BEKLIYOR"},
    "B_CALISIYOR": {"SENARYO_BEKLIYOR"},
    "SENARYO_BEKLIYOR": {"METIN_ONAYI_BEKLIYOR"},
    "METIN_ONAYI_BEKLIYOR": {"C_KUYRUKTA"},
    "C_KUYRUKTA": {"C_CALISIYOR", "METIN_ONAYI_BEKLIYOR"},
    # KAPAK_BEKLIYOR is retained only for uncontrolled legacy sessions;
    # controlled sessions are forced through THREADS_BEKLIYOR in
    # ``transition`` below and can never skip the Threads review gate.
    "C_CALISIYOR": {"THREADS_BEKLIYOR", "KAPAK_BEKLIYOR", "QA_KALDI"},
    "THREADS_BEKLIYOR": {"KAPAK_BEKLIYOR"},
    "QA_KALDI": {"METIN_ONAYI_BEKLIYOR"},
    "KAPAK_BEKLIYOR": {"E_KUYRUKTA"},
    "E_KUYRUKTA": {"E_CALISIYOR", "KAPAK_BEKLIYOR"},
    "E_CALISIYOR": {"TESLIM_HAZIR"},
    "TESLIM_HAZIR": {"GONDERILIYOR"},
    "GONDERILIYOR": {"TESLIM_EDILDI", "TESLIM_BELIRSIZ"},
}
ERROR_STATES = frozenset({"HATA_KURTARILABILIR", "HATA_KALICI"})
TERMINAL_STATES = frozenset({"TESLIM_EDILDI", "HATA_KALICI", "IPTAL", "SURESI_DOLDU"})
MEDIA_CLEANUP_STATES = TERMINAL_STATES
ACTIVE_WORK_STATES = frozenset({
    # A queued stage may already have a durable scheduler lease/payload. TTL
    # must not expire its manifest while the worker is waiting to claim it.
    "A_KUYRUKTA", "B_KUYRUKTA", "C_KUYRUKTA", "E_KUYRUKTA",
    "A_CALISIYOR", "B_CALISIYOR", "C_CALISIYOR", "E_CALISIYOR", "GONDERILIYOR",
})


class SessionError(RuntimeError):
    """Base error for controlled-session storage."""


class ActiveSessionExists(SessionError):
    """The chat already has a non-terminal session."""


class SessionNotFound(SessionError):
    """The requested session does not exist."""


class RevisionConflict(SessionError):
    """A manifest changed since the caller last read it."""


class InvalidTransition(SessionError):
    """A requested state transition is not allowed."""


class InsufficientDiskSpace(SessionError):
    """There is not enough free disk space for the requested operation."""


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def check_disk_space(path: str | Path, required_bytes: int = 0,
                     reserve_bytes: int = 0) -> int:
    """Return free bytes; raise unless free >= required + explicitly supplied reserve.

    No reserve threshold is invented here. The caller must supply the VDS-specific
    reserve once its capacity has been measured.
    """
    required = max(0, int(required_bytes))
    reserve = max(0, int(reserve_bytes))
    disk_path = Path(path)
    while not disk_path.exists():
        parent = disk_path.parent
        if parent == disk_path:
            raise FileNotFoundError(path)
        disk_path = parent
    free = shutil.disk_usage(disk_path).free
    if free < required + reserve:
        raise InsufficientDiskSpace(
            f"Yetersiz disk alanı: {free} bayt boş, "
            f"{required + reserve} bayt gerekli."
        )
    return free


@contextlib.contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _atomic_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        temporary.unlink(missing_ok=True)


def _safe_session_id(value: str) -> str:
    try:
        return uuid.UUID(hex=str(value)).hex
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValueError("Geçersiz session_id") from exc


def _is_terminal(status: str) -> bool:
    return status in TERMINAL_STATES


def _safe_error_text(value: str | None) -> str:
    """Keep a compact diagnostic without persisting common credential formats."""
    text = str(value or "")
    text = re.sub(r"\d{8,}:[A-Za-z0-9_-]{20,}", "bot***", text)
    text = re.sub(r"AIza[0-9A-Za-z_-]{20,}", "AIza***", text)
    text = re.sub(r"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s,;]+", r"\1***", text)
    text = re.sub(
        r"""(?i)(api[_-]?key|token|secret|password|key)\b["']?\s*[:=]\s*["']?([^&\s,;"']+)""",
        r"\1=***",
        text,
    )
    return text[:500]


class SessionManifestStore:
    """Filesystem-backed, revision-checked session and artifact manifest store."""

    def __init__(self, root: str | Path | None = None, ttl_seconds: int = SESSION_TTL_SECONDS):
        if root is None:
            root = Path(__file__).resolve().parents[1] / "data" / "sessions"
        self.root = Path(root)
        self.ttl_seconds = int(ttl_seconds)
        if self.ttl_seconds <= 0:
            raise ValueError("ttl_seconds pozitif olmalı")
        self.index_path = self.root / "active_by_chat.json"
        self.index_lock = self.root / ".active_by_chat.lock"

    def _session_dir(self, session_id: str) -> Path:
        return self.root / _safe_session_id(session_id)

    def _manifest_path(self, session_id: str) -> Path:
        return self._session_dir(session_id) / "manifest.json"

    def _manifest_lock(self, session_id: str) -> Path:
        return self._session_dir(session_id) / ".manifest.lock"

    def _read_index(self) -> dict[str, Any]:
        try:
            data = json.loads(self.index_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError):
            return {"schema_version": SCHEMA_VERSION, "active_by_chat": {}}
        if not isinstance(data, dict) or not isinstance(data.get("active_by_chat"), dict):
            return {"schema_version": SCHEMA_VERSION, "active_by_chat": {}}
        return data

    def _find_active_session_unlocked(self, chat_id: str) -> dict[str, Any] | None:
        """Repair a missing/stale index entry by scanning durable manifests."""
        if not self.root.exists():
            return None
        candidates = []
        for directory in self.root.iterdir():
            if not directory.is_dir() or directory.name.startswith("."):
                continue
            try:
                session_id = _safe_session_id(directory.name)
                manifest = self._read_manifest_unlocked(session_id)
            except (SessionError, ValueError, OSError):
                continue
            if manifest.get("chat_id") == chat_id and not _is_terminal(manifest.get("status", "")):
                candidates.append(manifest)
        if not candidates:
            return None
        return max(candidates, key=lambda item: float(item.get("updated_at", 0)))

    def _read_manifest_unlocked(self, session_id: str) -> dict[str, Any]:
        path = self._manifest_path(session_id)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise SessionNotFound(session_id) from exc
        if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
            raise SessionError("Manifest şeması tanınmıyor.")
        return data

    def read(self, session_id: str) -> dict[str, Any]:
        if not self._manifest_path(session_id).is_file():
            raise SessionNotFound(session_id)
        with _file_lock(self._manifest_lock(session_id)):
            return self._read_manifest_unlocked(session_id)

    def active_session(self, chat_id: str | int) -> dict[str, Any] | None:
        key = str(chat_id)
        with _file_lock(self.index_lock):
            index = self._read_index()
            session_id = index["active_by_chat"].get(key)
            manifest = None
            if session_id:
                try:
                    manifest = self._read_manifest_unlocked(session_id)
                except SessionNotFound:
                    manifest = None
            if manifest is None or _is_terminal(manifest.get("status", "")):
                manifest = self._find_active_session_unlocked(key)
                if manifest is not None:
                    index["active_by_chat"][key] = manifest["session_id"]
                    _atomic_json(self.index_path, index)
            if manifest is None or _is_terminal(manifest.get("status", "")):
                return None
            return manifest

    def create_session(self, chat_id: str | int, source_path: str | Path | None = None,
                       metadata: dict[str, Any] | None = None,
                       reserve_bytes: int = 0) -> dict[str, Any]:
        raw_source = Path(source_path) if source_path is not None else None
        if raw_source is not None and raw_source.is_symlink():
            raise SessionError("Kaynak video symlink olamaz.")
        source = raw_source.resolve() if raw_source is not None else None
        source_size = source.stat().st_size if source is not None else 0
        check_disk_space(self.root, source_size, reserve_bytes)
        chat_key = str(chat_id)
        session_id = uuid.uuid4().hex
        now = time.time()
        session_dir = self._session_dir(session_id)
        session_dir.mkdir(parents=True, exist_ok=False)

        try:
            source_record = None
            input_hash = None
            if source is not None:
                if not source.is_file():
                    raise FileNotFoundError(source)
                destination = session_dir / f"source{source.suffix.lower()}"
                shutil.copy2(source, destination)
                with destination.open("rb") as copied:
                    os.fsync(copied.fileno())
                input_hash = sha256_file(destination)
                source_record = {
                    "path": destination.name,
                    "sha256": input_hash,
                    "size_bytes": destination.stat().st_size,
                }
            manifest = {
                "schema_version": SCHEMA_VERSION,
                "session_id": session_id,
                "chat_id": chat_key,
                "status": "A_KUYRUKTA",
                "revision": 1,
                "created_at": now,
                "updated_at": now,
                "last_user_activity_at": now,
                "input_hash": input_hash,
                "source_video": source_record,
                "artifacts": {},
                "approvals": {},
                "metadata": dict(metadata or {}),
                "resume_state": None,
                "last_error": None,
            }

            # Copying a potentially large source file happens OUTSIDE the shared
            # index lock, so another chat can still create/inspect its session.
            with _file_lock(self.index_lock):
                index = self._read_index()
                previous_id = index["active_by_chat"].get(chat_key)
                previous = None
                if previous_id:
                    try:
                        previous = self._read_manifest_unlocked(previous_id)
                    except SessionNotFound:
                        previous = None
                if previous is None or _is_terminal(previous.get("status", "")):
                    previous = self._find_active_session_unlocked(chat_key)
                if previous and not _is_terminal(previous.get("status", "")):
                    index["active_by_chat"][chat_key] = previous["session_id"]
                    _atomic_json(self.index_path, index)
                    raise ActiveSessionExists(
                        f"Bu sohbetin etkin oturumu var: {previous['session_id']}"
                    )
                _atomic_json(session_dir / "manifest.json", manifest)
                index["schema_version"] = SCHEMA_VERSION
                index["active_by_chat"][chat_key] = session_id
                _atomic_json(self.index_path, index)
            return manifest
        except Exception:
            shutil.rmtree(session_dir, ignore_errors=True)
            raise

    def _write_update(self, session_id: str, expected_revision: int,
                      mutate) -> dict[str, Any]:
        if not self._manifest_path(session_id).is_file():
            raise SessionNotFound(session_id)
        with _file_lock(self._manifest_lock(session_id)):
            manifest = self._read_manifest_unlocked(session_id)
            if int(manifest.get("revision", -1)) != int(expected_revision):
                raise RevisionConflict(
                    f"Beklenen revision {expected_revision}, mevcut {manifest.get('revision')}."
                )
            mutate(manifest)
            manifest["revision"] = int(manifest["revision"]) + 1
            manifest["updated_at"] = time.time()
            _atomic_json(self._manifest_path(session_id), manifest)
            return manifest

    def touch_user_activity(self, session_id: str, expected_revision: int) -> dict[str, Any]:
        def mutate(manifest):
            manifest["last_user_activity_at"] = time.time()
            for approval_key in ("text", "story", "cover", "cover_visual", "threads"):
                approval = manifest.get("approvals", {}).get(approval_key)
                if approval and approval.get("input_hash") == manifest.get("input_hash"):
                    # A harmless activity touch must not invalidate unchanged approvals.
                    approval["revision"] = int(manifest["revision"]) + 1
        return self._write_update(session_id, expected_revision, mutate)

    def update_metadata(self, session_id: str, expected_revision: int,
                        metadata_patch: dict[str, Any]) -> dict[str, Any]:
        def mutate(manifest):
            metadata = dict(manifest.get("metadata") or {})
            metadata.update(metadata_patch)
            manifest["metadata"] = metadata
            manifest["last_user_activity_at"] = time.time()
            # Any material input edit invalidates approvals; callers must record
            # a new approval against the new revision/input hash.
            manifest["approvals"] = {}
        return self._write_update(session_id, expected_revision, mutate)

    def set_interaction_state(self, session_id: str, expected_revision: int,
                              awaiting_input: str | None, *,
                              prompt_message_id: int | str | None = None) -> dict[str, Any]:
        """Persist the exact Telegram prompt a controlled reply must reference."""
        value = str(awaiting_input or "").strip() or None
        allowed = {None, "story_feedback", "story_manual", "script_feedback",
                   "script_manual", "cover_feedback", "threads_feedback"}
        if value not in allowed:
            raise ValueError("Unknown controlled interaction state.")
        prompt_id = None
        if prompt_message_id is not None:
            try:
                prompt_id = int(prompt_message_id)
            except (TypeError, ValueError) as exc:
                raise ValueError("Invalid controlled prompt message ID.") from exc
            if prompt_id <= 0:
                raise ValueError("Invalid controlled prompt message ID.")

        def mutate(manifest):
            metadata = dict(manifest.get("metadata") or {})
            if value is None:
                metadata.pop("awaiting_input", None)
                metadata.pop("awaiting_input_message_id", None)
            else:
                metadata["awaiting_input"] = value
                if prompt_id is None:
                    metadata.pop("awaiting_input_message_id", None)
                else:
                    metadata["awaiting_input_message_id"] = prompt_id
            manifest["metadata"] = metadata
            manifest["last_user_activity_at"] = time.time()
        return self._write_update(session_id, expected_revision, mutate)

    def update_stage_feedback(self, session_id: str, expected_revision: int,
                              stage: str, note: str) -> dict[str, Any]:
        """Persist one stage's feedback and invalidate only that stage's approval."""
        stage = str(stage or "").strip().lower()
        approval_key = {"story": "story", "script": "text", "cover": "cover",
                        "threads": "threads", "caption": "threads"}.get(stage)
        if approval_key is None:
            raise ValueError("Unknown controlled stage feedback key.")
        value = str(note or "").strip()
        if not value:
            raise ValueError("Stage feedback cannot be empty.")

        def mutate(manifest):
            metadata = dict(manifest.get("metadata") or {})
            feedback = dict(metadata.get("stage_feedback") or {})
            feedback[stage] = value
            metadata["stage_feedback"] = feedback
            manifest["metadata"] = metadata
            approvals = manifest.setdefault("approvals", {})
            approvals.pop(approval_key, None)
            if approval_key == "cover":
                # A cover regeneration must also drop the visual-preview
                # approval recorded against the previous cover artifact.
                approvals.pop("cover_visual", None)
            manifest["last_user_activity_at"] = time.time()
        return self._write_update(session_id, expected_revision, mutate)

    def clear_stage_feedback(self, session_id: str, expected_revision: int,
                             stage: str) -> dict[str, Any]:
        """Clear one stale user note without touching approvals or artifacts."""
        stage = str(stage or "").strip().lower()
        if stage not in {"story", "script", "cover", "threads", "caption"}:
            raise ValueError("Unknown controlled stage feedback key.")

        def mutate(manifest):
            metadata = dict(manifest.get("metadata") or {})
            feedback = dict(metadata.get("stage_feedback") or {})
            feedback.pop(stage, None)
            if feedback:
                metadata["stage_feedback"] = feedback
            else:
                metadata.pop("stage_feedback", None)
            manifest["metadata"] = metadata
            manifest["last_user_activity_at"] = time.time()
        return self._write_update(session_id, expected_revision, mutate)

    # Stages that can request a replacement package of their own (and can
    # therefore have a revision request in flight).
    CONTROLLED_STAGES = frozenset({"story", "script", "cover", "threads", "caption"})

    @staticmethod
    def _drop_pending_revisions(manifest: dict[str, Any], stages: set[str],
                                owner: str | None = None) -> None:
        """Drop the recorded revision requests of ``stages``.

        With ``owner`` set only the request created by that same task is
        dropped: a finishing correction may never clear the request of a newer
        correction that is still queued.
        """
        metadata = dict(manifest.get("metadata") or {})
        pending = metadata.get("pending_revisions")
        if not isinstance(pending, dict) or not pending:
            return
        removable = {
            stage for stage in stages
            if isinstance(pending.get(stage), dict)
            and (owner is None or str((pending[stage] or {}).get("task_id") or "") == str(owner))
        }
        if not removable:
            return
        remaining = {key: value for key, value in pending.items() if key not in removable}
        if remaining:
            metadata["pending_revisions"] = remaining
        else:
            metadata.pop("pending_revisions", None)
        manifest["metadata"] = metadata

    def request_stage_revision(self, session_id: str, expected_revision: int, stage: str,
                               *, task_id: str = "", kind: str = "") -> dict[str, Any]:
        """Durably record that a replacement package for ``stage`` is requested.

        Written *before* the stage task is enqueued, so a previous approval of
        that stage can never be accepted while a newer revision is pending.
        Existing approvals are deliberately untouched: this is a request, not
        an input edit. The record is dropped again when the replacement package
        is committed (``invalidate_artifacts(stages=[...])``) or when the caller
        proves the request ended without replacing anything
        (``clear_pending_revision``).
        """
        stage = str(stage or "").strip().lower()
        if stage not in self.CONTROLLED_STAGES:
            raise ValueError("Unknown controlled stage.")

        def mutate(manifest):
            metadata = dict(manifest.get("metadata") or {})
            pending = dict(metadata.get("pending_revisions") or {})
            pending[stage] = {
                "task_id": str(task_id or ""),
                "kind": str(kind or ""),
                "requested_at": time.time(),
            }
            metadata["pending_revisions"] = pending
            manifest["metadata"] = metadata
            manifest["last_user_activity_at"] = time.time()

        return self._write_update(session_id, expected_revision, mutate)

    def clear_pending_revision(self, session_id: str, expected_revision: int,
                               stage: str, *, task_id: str | None = None) -> dict[str, Any]:
        """Drop a stage revision request, optionally only when owned by task_id.

        A stale task-status check must not clear a newer request that replaced
        the marker between the scheduler read and this manifest update.
        """
        stage = str(stage or "").strip().lower()
        if stage not in self.CONTROLLED_STAGES:
            raise ValueError("Unknown controlled stage.")

        def mutate(manifest):
            self._drop_pending_revisions(manifest, {stage}, owner=task_id)

        return self._write_update(session_id, expected_revision, mutate)

    def invalidate_artifacts(self, session_id: str, expected_revision: int,
                             names: list[str], *, approvals: list[str] | None = None,
                             stages: list[str] | None = None,
                             stage_owner: str = "") -> dict[str, Any]:
        """Forget selected derived artifact registrations without deleting files.

        ``stages`` additionally drops the recorded revision request of those
        stages, but only when ``stage_owner`` is the task that wrote it: the
        caller is committing a replacement package for them, so its own request
        is no longer "in flight" and the rebuilt artifacts can be approved
        again. A request owned by another (still queued) correction is
        preserved, and an unknown owner drops nothing.
        """
        clean_names = {str(name).strip() for name in names if str(name).strip()}
        clean_approvals = {str(name).strip() for name in (approvals or []) if str(name).strip()}
        clean_stages = {str(stage).strip().lower() for stage in (stages or []) if str(stage).strip()}
        clean_owner = str(stage_owner or "").strip()

        def mutate(manifest):
            artifacts = manifest.setdefault("artifacts", {})
            for name in clean_names:
                artifacts.pop(name, None)
            approval_map = manifest.setdefault("approvals", {})
            for name in clean_approvals:
                approval_map.pop(name, None)
            if clean_stages:
                self._drop_pending_revisions(manifest, clean_stages, owner=clean_owner)
            manifest["last_user_activity_at"] = time.time()
        return self._write_update(session_id, expected_revision, mutate)

    def transition(self, session_id: str, expected_revision: int,
                   new_status: str, error: str | None = None) -> dict[str, Any]:
        if new_status not in STATES:
            raise InvalidTransition(f"Bilinmeyen durum: {new_status}")

        def mutate(manifest):
            current = manifest["status"]
            if current in TERMINAL_STATES:
                raise InvalidTransition(f"Terminal durumdan geçiş yapılamaz: {current}")
            if new_status == "HATA_KURTARILABILIR":
                if current == "HATA_KURTARILABILIR":
                    raise InvalidTransition("Oturum zaten kurtarılabilir hata durumunda.")
                if current == "TESLIM_BELIRSIZ":
                    raise InvalidTransition("Belirsiz Telegram teslimatı otomatik yeniden denenemez.")
                if current == "GONDERILIYOR":
                    # Definite Telegram rejection is retried with the delivery
                    # ledger. A local Stage E failure is recoverable only when
                    # the worker explicitly classifies it as non-ambiguous.
                    safe_error = str(error or "")
                    if not (
                        safe_error.startswith("Telegram teslimatı:")
                        or safe_error.startswith("Kontrollü Stage E:")
                    ):
                        raise InvalidTransition("Gönderim aşaması yalnız kesin ret veya güvenli yerel Stage E hatasında kurtarılabilir.")
                    manifest["resume_state"] = "E_CALISIYOR"
                elif current in STATES - TERMINAL_STATES:
                    manifest["resume_state"] = current
                else:
                    raise InvalidTransition(current)
            elif new_status == "HATA_KALICI":
                if current in {"GONDERILIYOR", "TESLIM_BELIRSIZ"}:
                    raise InvalidTransition("Gönderim sonucu belirsizken kalıcı hata verip medyayı silme.")
            elif new_status in {"IPTAL", "SURESI_DOLDU"}:
                if current in ACTIVE_WORK_STATES and new_status in {"IPTAL", "SURESI_DOLDU"}:
                    raise InvalidTransition("Çalışan aşamanın medyası worker durmadan silinemez.")
                if current == "TESLIM_BELIRSIZ":
                    raise InvalidTransition("Belirsiz teslimat operatör çözümü olmadan süre dolumu veya iptal ile temizlenemez.")
            elif current == "HATA_KURTARILABILIR":
                if new_status != manifest.get("resume_state"):
                    raise InvalidTransition("Kurtarma yalnız kaydedilen aşamaya dönebilir.")
                manifest["resume_state"] = None
            elif new_status == "TESLIM_BELIRSIZ":
                if current != "GONDERILIYOR":
                    raise InvalidTransition("TESLIM_BELIRSIZ yalnız gönderim sırasında kullanılabilir.")
            elif new_status in {"ADAY_YOK", "HIKAYE_YOK"}:
                if current != "A_CALISIYOR":
                    raise InvalidTransition(f"{new_status} yalnız A_CALISIYOR durumundan kullanılabilir.")
            elif new_status == "QA_KALDI":
                if current != "C_CALISIYOR":
                    raise InvalidTransition("QA_KALDI yalnız C_CALISIYOR durumundan kullanılabilir.")
            elif new_status not in TRANSITIONS.get(current, set()):
                raise InvalidTransition(f"İzin verilmeyen geçiş: {current} → {new_status}")

            if current == "METIN_ONAYI_BEKLIYOR" and new_status == "C_KUYRUKTA":
                approval = manifest.get("approvals", {}).get("text")
                approved_hash = approval.get("text_hash") if approval else None
                approved_name = approval.get("artifact_name") if approval else None
                checkpoint = (manifest.get("artifacts") or {}).get("script_checkpoint")
                if (
                    not approval
                    or approval.get("input_hash") != manifest.get("input_hash")
                    or approval.get("revision") != manifest.get("revision")
                    or not approved_hash
                    or self._verified_text_artifact(manifest, approved_hash) != approved_name
                    or (
                        manifest.get("metadata", {}).get("controlled_pipeline") is True
                        and (
                            not isinstance(checkpoint, dict)
                            or approval.get("checkpoint_hash") != checkpoint.get("sha256")
                            or self._verified_named_artifact(
                                manifest, "script_checkpoint", checkpoint.get("sha256")
                            ) != "script_checkpoint"
                        )
                    )
                ):
                    raise InvalidTransition("Güncel kaynak, senaryo ve checkpoint onayı doğrulanmadan C aşaması başlayamaz.")

            if manifest.get("metadata", {}).get("controlled_pipeline") is True:
                if current == "C_CALISIYOR" and new_status == "KAPAK_BEKLIYOR":
                    # Controlled sessions must pass the Threads review gate;
                    # the direct C -> cover shortcut is legacy-only.
                    raise InvalidTransition(
                        "Kontrollü oturum Threads onayı olmadan kapak aşamasına geçemez."
                    )
                required_approval = None
                if current == "HIKAYE_BEKLIYOR" and new_status == "B_KUYRUKTA":
                    required_approval = "story"
                elif current == "THREADS_BEKLIYOR" and new_status == "KAPAK_BEKLIYOR":
                    required_approval = "threads"
                elif current == "KAPAK_BEKLIYOR" and new_status == "E_KUYRUKTA":
                    required_approval = "cover"
                if required_approval:
                    approval = manifest.get("approvals", {}).get(required_approval)
                    artifact_name = approval.get("artifact_name") if approval else None
                    artifact_hash = approval.get("artifact_hash") if approval else None
                    if (
                        not approval
                        or approval.get("approved") is not True
                        or approval.get("input_hash") != manifest.get("input_hash")
                        # Threads approval precedes cover preparation, whose
                        # artifact registrations legitimately advance the
                        # revision; the artifact_hash binding above/below is
                        # the authority for Threads, revision equality is
                        # retained for story/cover approvals.
                        or (
                            required_approval != "threads"
                            and approval.get("revision") != manifest.get("revision")
                        )
                        or not artifact_name
                        or self._verified_named_artifact(manifest, artifact_name, artifact_hash) is None
                    ):
                        raise InvalidTransition(
                            f"Güncel {required_approval} artifact'i hash ile onaylanmadan aşama başlatılamaz."
                        )
            manifest["status"] = new_status
            if error is not None:
                manifest["last_error"] = _safe_error_text(error)

        updated = self._write_update(session_id, expected_revision, mutate)
        if _is_terminal(updated["status"]):
            self._release_active_chat(updated["chat_id"], session_id)
            self.cleanup_media(session_id)
        return updated

    def resolve_ambiguous_delivery(
        self, session_id: str, expected_revision: int, *, delivered: bool,
    ) -> dict[str, Any]:
        """Close an ambiguous Telegram delivery only after explicit operator confirmation."""
        if type(delivered) is not bool:
            raise ValueError("Teslimat sonucu açıkça True veya False olmalı.")

        outcome = "delivered" if delivered else "not_delivered"
        final_status = "TESLIM_EDILDI" if delivered else "HATA_KALICI"

        def mutate(manifest):
            if manifest.get("status") != "TESLIM_BELIRSIZ":
                raise InvalidTransition("Yalnız belirsiz teslimat operatör onayıyla kapatılabilir.")
            metadata = manifest.setdefault("metadata", {})
            metadata["delivery_operator_resolution"] = {
                "outcome": outcome,
                "resolved_at": time.time(),
            }
            manifest["status"] = final_status
            manifest["resume_state"] = None
            manifest["last_error"] = (
                None if delivered
                else "Operatör Telegram teslimatının gerçekleşmediğini doğruladı."
            )

        updated = self._write_update(session_id, expected_revision, mutate)
        self._release_active_chat(updated["chat_id"], session_id)
        self.cleanup_media(session_id)
        return updated

    def _verified_text_artifact(self, manifest: dict[str, Any],
                                text_hash: str) -> str | None:
        if not re.fullmatch(r"[0-9a-f]{64}", str(text_hash or "")):
            return None
        session_dir = self._session_dir(manifest["session_id"]).resolve()
        for name, record in (manifest.get("artifacts") or {}).items():
            if (
                record.get("sha256") != text_hash
                or record.get("input_hash") != manifest.get("input_hash")
            ):
                continue
            relative = Path(record.get("path", ""))
            if relative.is_absolute() or ".." in relative.parts:
                continue
            raw_path = session_dir / relative
            cursor = raw_path
            has_symlink = False
            while cursor != session_dir and session_dir in cursor.parents:
                if cursor.is_symlink():
                    has_symlink = True
                    break
                cursor = cursor.parent
            if has_symlink:
                continue
            try:
                path = raw_path.resolve()
                path.relative_to(session_dir)
                if path.is_file() and sha256_file(path) == text_hash:
                    return str(name)
            except (OSError, ValueError):
                continue
        return None

    def _verified_named_artifact(self, manifest: dict[str, Any],
                                 artifact_name: str, artifact_hash: str | None) -> str | None:
        """Verify one exact manifest artifact against its bytes and current input."""
        if not re.fullmatch(r"[0-9a-f]{64}", str(artifact_hash or "")):
            return None
        record = (manifest.get("artifacts") or {}).get(str(artifact_name))
        if not isinstance(record, dict):
            return None
        if record.get("sha256") != artifact_hash or record.get("input_hash") != manifest.get("input_hash"):
            return None
        session_dir = self._session_dir(manifest["session_id"]).resolve()
        relative = Path(record.get("path", ""))
        if relative.is_absolute() or ".." in relative.parts:
            return None
        raw_path = session_dir / relative
        cursor = raw_path
        while cursor != session_dir and session_dir in cursor.parents:
            if cursor.is_symlink():
                return None
            cursor = cursor.parent
        try:
            path = raw_path.resolve()
            path.relative_to(session_dir)
            if path.is_file() and sha256_file(path) == artifact_hash:
                return str(artifact_name)
        except (OSError, ValueError):
            return None
        return None

    def record_cover_preview_delivery(self, session_id: str, expected_revision: int,
                                      jpg_sha256: str, png_sha256: str) -> dict[str, Any]:
        """Record that the exact registered cover preview images were sent.

        The hashes must match the current ``cover_preview_jpg`` /
        ``cover_preview_png`` artifacts (and therefore the hashes stored in
        the cover artifact's ``visual_preview``); a delivery record for a
        superseded preview can never validate a newer one.
        """
        def mutate(manifest):
            if manifest.get("metadata", {}).get("controlled_pipeline") is not True:
                raise InvalidTransition("Kapak önizleme kaydı yalnız kontrollü oturumlarda kullanılır.")
            if manifest.get("status") != "KAPAK_BEKLIYOR":
                raise InvalidTransition("Kapak önizlemesi yalnız KAPAK_BEKLIYOR durumunda kaydedilir.")
            for name, digest in (("cover_preview_jpg", jpg_sha256),
                                 ("cover_preview_png", png_sha256)):
                record = (manifest.get("artifacts") or {}).get(name)
                if (
                    not isinstance(record, dict)
                    or record.get("sha256") != digest
                    or self._verified_named_artifact(manifest, name, digest) != name
                ):
                    raise InvalidTransition(f"Gönderilen kapak önizlemesi güncel artifact ile eşleşmiyor: {name}")
            metadata = dict(manifest.get("metadata") or {})
            metadata["cover_preview_delivery"] = {
                "jpg_sha256": str(jpg_sha256),
                "png_sha256": str(png_sha256),
                "recorded_at": time.time(),
            }
            manifest["metadata"] = metadata
            manifest["last_user_activity_at"] = time.time()
        return self._write_update(session_id, expected_revision, mutate)

    def approve_artifact(self, session_id: str, expected_revision: int,
                         approval_key: str, artifact_name: str) -> dict[str, Any]:
        """Approve a registered story or cover artifact for a controlled session.

        ``cover_visual`` is the intermediate approval of the exact cover
        preview the user saw; the final ``cover`` approval (which alone
        allows the KAPAK_BEKLIYOR -> E_KUYRUKTA transition) is only recorded
        after the title step by the orchestration layer.
        """
        allowed = {
            "story": ("HIKAYE_BEKLIYOR", "story"),
            "cover": ("KAPAK_BEKLIYOR", "cover"),
            "cover_visual": ("KAPAK_BEKLIYOR", "cover"),
            "threads": ("THREADS_BEKLIYOR", "threads_state"),
        }
        if approval_key not in allowed or allowed[approval_key][1] != artifact_name:
            raise InvalidTransition("Yalnız kayıtlı story/cover/cover_visual/threads onayları desteklenir.")
        required_status, _ = allowed[approval_key]

        def mutate(manifest):
            if manifest.get("metadata", {}).get("controlled_pipeline") is not True:
                raise InvalidTransition("Artifact onayı yalnız kontrollü oturumlarda kullanılabilir.")
            if manifest.get("status") != required_status:
                raise InvalidTransition(f"{approval_key} yalnız {required_status} durumunda onaylanabilir.")
            record = (manifest.get("artifacts") or {}).get(artifact_name)
            artifact_hash = record.get("sha256") if isinstance(record, dict) else None
            if not manifest.get("input_hash") or self._verified_named_artifact(
                manifest, artifact_name, artifact_hash
            ) is None:
                raise InvalidTransition("Onaylanacak artifact güncel kaynak için kayıtlı ve SHA-256 doğrulanmış olmalı.")
            approval = {
                "approved": True,
                "revision": int(manifest["revision"]) + 1,
                "input_hash": manifest["input_hash"],
                "artifact_name": artifact_name,
                "artifact_hash": artifact_hash,
                "approved_at": time.time(),
            }
            if approval_key == "threads":
                # Bind the approval to the QA result that reviewed exactly
                # this Threads artifact; a later Threads/QA change cannot
                # reuse it because artifact_hash/qa_state_hash will differ.
                qa_record = (manifest.get("artifacts") or {}).get("qa_state")
                qa_hash = qa_record.get("sha256") if isinstance(qa_record, dict) else None
                if self._verified_named_artifact(manifest, "qa_state", qa_hash) != "qa_state":
                    raise InvalidTransition("Threads onayı için QA artifact'i doğrulanamadı.")
                approval["qa_state_hash"] = qa_hash
            manifest.setdefault("approvals", {})[approval_key] = approval
            manifest["last_user_activity_at"] = time.time()
        return self._write_update(session_id, expected_revision, mutate)

    def approve_story(self, session_id: str, expected_revision: int) -> dict[str, Any]:
        return self.approve_artifact(session_id, expected_revision, "story", "story")

    def approve_cover(self, session_id: str, expected_revision: int) -> dict[str, Any]:
        return self.approve_artifact(session_id, expected_revision, "cover", "cover")

    def approve_cover_visual(self, session_id: str, expected_revision: int) -> dict[str, Any]:
        return self.approve_artifact(session_id, expected_revision, "cover_visual", "cover")

    def approve_threads(self, session_id: str, expected_revision: int) -> dict[str, Any]:
        return self.approve_artifact(session_id, expected_revision, "threads", "threads_state")

    def approve_text(self, session_id: str, expected_revision: int,
                     text_hash: str) -> dict[str, Any]:
        def mutate(manifest):
            if manifest["status"] != "METIN_ONAYI_BEKLIYOR":
                raise InvalidTransition("Metin yalnız onay bekleme durumunda onaylanabilir.")
            expected_hash = manifest.get("input_hash")
            if not expected_hash:
                raise InvalidTransition("Metin onayı için doğrulanmış input_hash zorunlu.")
            artifact_name = self._verified_text_artifact(manifest, text_hash)
            if artifact_name is None:
                raise InvalidTransition("Onaylanacak metin artifact'i kayıtlı ve SHA-256 doğrulanmış olmalı.")
            checkpoint_hash = None
            if manifest.get("metadata", {}).get("controlled_pipeline") is True:
                checkpoint = (manifest.get("artifacts") or {}).get("script_checkpoint")
                checkpoint_hash = checkpoint.get("sha256") if isinstance(checkpoint, dict) else None
                if self._verified_named_artifact(
                    manifest, "script_checkpoint", checkpoint_hash
                ) != "script_checkpoint":
                    raise InvalidTransition("Kontrollü metin onayı için senaryo checkpoint'i doğrulanamadı.")
            manifest.setdefault("approvals", {})["text"] = {
                "approved": True,
                "revision": int(manifest["revision"]) + 1,
                "input_hash": expected_hash,
                "artifact_name": artifact_name,
                "text_hash": text_hash,
                "checkpoint_hash": checkpoint_hash,
                "approved_at": time.time(),
            }
            manifest["last_user_activity_at"] = time.time()
        return self._write_update(session_id, expected_revision, mutate)

    def replace_source(self, session_id: str, expected_revision: int,
                       source_path: str | Path, reserve_bytes: int = 0) -> dict[str, Any]:
        """Replace the session input and invalidate every derived approval/artifact."""
        raw_source = Path(source_path)
        if raw_source.is_symlink():
            raise SessionError("Kaynak video symlink olamaz.")
        source = raw_source.resolve()
        if not source.is_file():
            raise SessionError("Kaynak video normal bir dosya olmalı.")
        snapshot = self.read(session_id)
        if int(snapshot.get("revision", -1)) != int(expected_revision):
            raise RevisionConflict(
                f"Beklenen revision {expected_revision}, mevcut {snapshot.get('revision')}."
            )
        if snapshot.get("status") != "A_KUYRUKTA":
            raise InvalidTransition("Kaynak video yalnız ilk kuyruk aşamasında değiştirilebilir.")
        check_disk_space(self.root, source.stat().st_size, reserve_bytes)
        session_dir = self._session_dir(session_id).resolve()
        temporary = session_dir / f".source.{uuid.uuid4().hex}.tmp"
        shutil.copy2(source, temporary)
        with temporary.open("rb") as copied:
            os.fsync(copied.fileno())
        digest = sha256_file(temporary)
        size = temporary.stat().st_size
        destination = session_dir / f"source-{digest[:16]}{source.suffix.lower()}"
        try:
            with _file_lock(self._manifest_lock(session_id)):
                manifest = self._read_manifest_unlocked(session_id)
                if int(manifest.get("revision", -1)) != int(expected_revision):
                    raise RevisionConflict(
                        f"Beklenen revision {expected_revision}, mevcut {manifest.get('revision')}."
                    )
                if manifest.get("status") != "A_KUYRUKTA":
                    raise InvalidTransition("Kaynak video yalnız ilk kuyruk aşamasında değiştirilebilir.")
                old_source = manifest.get("source_video") or {}
                os.replace(temporary, destination)
                directory_fd = os.open(session_dir, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
                manifest["source_video"] = {
                    "path": destination.name,
                    "sha256": digest,
                    "size_bytes": size,
                }
                manifest["input_hash"] = digest
                manifest["artifacts"] = {}
                manifest["approvals"] = {}
                manifest["revision"] = int(manifest["revision"]) + 1
                manifest["updated_at"] = time.time()
                manifest["last_user_activity_at"] = manifest["updated_at"]
                _atomic_json(self._manifest_path(session_id), manifest)
                old_name = old_source.get("path")
                if old_name and old_name != destination.name:
                    old_path = (session_dir / old_name).resolve()
                    try:
                        old_path.relative_to(session_dir)
                        old_path.unlink(missing_ok=True)
                    except (ValueError, OSError):
                        pass
                return manifest
        finally:
            temporary.unlink(missing_ok=True)

    def check_stage_capacity(self, stage: str, required_bytes: int,
                             reserve_bytes: int, path: str | Path | None = None) -> int:
        """Explicit disk guard for the later C/E orchestration boundaries."""
        if stage not in {"C", "E", "C_KUYRUKTA", "E_KUYRUKTA"}:
            raise ValueError("Disk aşama kontrolü yalnız C/E girişinde kullanılabilir.")
        return check_disk_space(path or self.root, required_bytes, reserve_bytes)

    def register_artifact(self, session_id: str, expected_revision: int,
                          name: str, artifact_path: str | Path,
                          input_hash: str | None = None) -> dict[str, Any]:
        session_dir = self._session_dir(session_id).resolve()
        raw_path = Path(artifact_path)
        if raw_path.is_symlink():
            raise SessionError("Symlink artifact kabul edilmez.")
        path = raw_path.resolve()
        try:
            relative = path.relative_to(session_dir)
        except ValueError as exc:
            raise SessionError("Artifact oturum klasörünün dışında olamaz.") from exc
        if not path.is_file() or path.is_symlink():
            raise SessionError("Artifact normal bir dosya olmalı.")
        with path.open("rb") as artifact_stream:
            os.fsync(artifact_stream.fileno())
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        digest = sha256_file(path)
        size = path.stat().st_size

        def mutate(manifest):
            actual_input_hash = manifest.get("input_hash")
            if input_hash is not None and input_hash != actual_input_hash:
                raise RevisionConflict("Artifact farklı input_hash ile üretildi.")
            manifest.setdefault("artifacts", {})[str(name)] = {
                "path": relative.as_posix(),
                "sha256": digest,
                "size_bytes": size,
                "input_hash": actual_input_hash,
                "registered_at": time.time(),
            }
        return self._write_update(session_id, expected_revision, mutate)

    def register_artifacts_atomic(
        self, session_id: str, expected_revision: int,
        artifact_paths: dict[str, str | Path], input_hash: str | None = None,
        *, approvals: list[str] | None = None,
        stages: list[str] | None = None, stage_owner: str = "",
        clear_feedback_stages: list[str] | None = None,
    ) -> dict[str, Any]:
        """Register a complete derived-artifact package in one manifest commit.

        All files are validated and fsynced before the compare-and-swap write.
        If any validation or revision check fails, the previous manifest
        package remains authoritative; content-addressed staged files are
        harmless orphans and can be cleaned by the normal session lifecycle.
        """
        if not isinstance(artifact_paths, dict) or not artifact_paths:
            raise ValueError("Atomic artifact package must contain at least one artifact.")
        session_dir = self._session_dir(session_id).resolve()
        records: dict[str, dict[str, Any]] = {}
        for raw_name, raw_path in artifact_paths.items():
            name = str(raw_name or "").strip()
            if not name or name in records:
                raise ValueError("Atomic artifact names must be unique and non-empty.")
            candidate = Path(raw_path)
            if candidate.is_symlink():
                raise SessionError("Symlink artifact kabul edilmez.")
            path = candidate.resolve()
            try:
                relative = path.relative_to(session_dir)
            except ValueError as exc:
                raise SessionError("Artifact oturum klasörünün dışında olamaz.") from exc
            if not path.is_file() or path.is_symlink():
                raise SessionError("Artifact normal bir dosya olmalı.")
            with path.open("rb") as artifact_stream:
                os.fsync(artifact_stream.fileno())
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
            records[name] = {
                "path": relative.as_posix(),
                "sha256": sha256_file(path),
                "size_bytes": path.stat().st_size,
                "input_hash": None,
                "registered_at": time.time(),
            }

        clean_approvals = {str(x).strip() for x in (approvals or []) if str(x).strip()}
        clean_stages = {str(x).strip().lower() for x in (stages or []) if str(x).strip()}
        clean_feedback = {str(x).strip().lower() for x in (clear_feedback_stages or []) if str(x).strip()}
        clean_owner = str(stage_owner or "").strip()

        def mutate(manifest):
            actual_input_hash = manifest.get("input_hash")
            if input_hash is not None and input_hash != actual_input_hash:
                raise RevisionConflict("Artifact farklı input_hash ile üretildi.")
            for record in records.values():
                record["input_hash"] = actual_input_hash
            if clean_stages:
                pending_raw = (manifest.get("metadata") or {}).get("pending_revisions")
                if pending_raw is not None and not isinstance(pending_raw, dict):
                    raise RevisionConflict("Pending revision map is malformed.")
                pending = pending_raw or {}
                for stage in clean_stages:
                    entry = pending.get(stage) if isinstance(pending, dict) else None
                    if entry is not None and not isinstance(entry, dict):
                        raise RevisionConflict(f"{stage} revision marker is malformed.")
                    if isinstance(entry, dict) and entry and str(entry.get("task_id") or "") != clean_owner:
                        raise RevisionConflict(
                            f"{stage} revision ownership changed before atomic package commit.",
                        )
            manifest.setdefault("artifacts", {}).update(records)
            approval_map = manifest.setdefault("approvals", {})
            for approval in clean_approvals:
                approval_map.pop(approval, None)
            if clean_stages:
                self._drop_pending_revisions(manifest, clean_stages, owner=clean_owner)
            if clean_feedback:
                metadata = dict(manifest.get("metadata") or {})
                feedback = dict(metadata.get("stage_feedback") or {})
                for stage in clean_feedback:
                    feedback.pop(stage, None)
                if feedback:
                    metadata["stage_feedback"] = feedback
                else:
                    metadata.pop("stage_feedback", None)
                manifest["metadata"] = metadata
            manifest["last_user_activity_at"] = time.time()

        return self._write_update(session_id, expected_revision, mutate)

    def verify_source(self, session_id: str) -> Path | None:
        """Return the source video only when its recorded SHA-256 still matches."""
        manifest = self.read(session_id)
        record = manifest.get("source_video")
        if not record:
            return None
        session_dir = self._session_dir(session_id).resolve()
        relative = Path(record.get("path", ""))
        if relative.is_absolute() or ".." in relative.parts:
            return None
        raw_path = session_dir / relative
        if raw_path.is_symlink():
            return None
        path = raw_path.resolve()
        try:
            path.relative_to(session_dir)
            if not path.is_file() or sha256_file(path) != record.get("sha256"):
                return None
        except (OSError, ValueError):
            return None
        if record.get("sha256") != manifest.get("input_hash"):
            return None
        return path

    def recover_artifacts(self, session_id: str) -> dict[str, Path]:
        """Only manifest-listed artifacts with matching SHA-256 and input_hash are reusable."""
        manifest = self.read(session_id)
        session_dir = self._session_dir(session_id).resolve()
        recovered: dict[str, Path] = {}
        for name, record in (manifest.get("artifacts") or {}).items():
            try:
                relative = Path(record["path"])
                if relative.is_absolute() or ".." in relative.parts:
                    continue
                raw_path = session_dir / relative
                if raw_path.is_symlink():
                    continue
                path = raw_path.resolve()
                path.relative_to(session_dir)
                if not path.is_file():
                    continue
                if record.get("input_hash") != manifest.get("input_hash"):
                    continue
                if sha256_file(path) != record.get("sha256"):
                    continue
                recovered[name] = path
            except (KeyError, OSError, ValueError):
                continue
        return recovered

    def expire_stale_sessions(
        self, now: float | None = None, *, preserve_session_ids: set[str] | None = None,
    ) -> list[str]:
        now = time.time() if now is None else float(now)
        preserve = {str(value) for value in (preserve_session_ids or set()) if str(value)}
        expired = []
        if not self.root.exists():
            return expired
        for session_dir in self.root.iterdir():
            if not session_dir.is_dir() or session_dir.name.startswith("."):
                continue
            try:
                session_id = _safe_session_id(session_dir.name)
                if session_id in preserve:
                    continue
                manifest = self.read(session_id)
                if _is_terminal(manifest.get("status", "")):
                    self.cleanup_media(session_id)  # terminal yazımı sonrası çökme kurtarması
                    continue
                if manifest.get("status") in ACTIVE_WORK_STATES or manifest.get("status") == "TESLIM_BELIRSIZ":
                    continue  # TTL çalışan worker veya belirsiz teslimat medyasını silemez.
                if now - float(manifest.get("last_user_activity_at", 0)) < self.ttl_seconds:
                    continue
                updated = self.transition(
                    session_id, int(manifest["revision"]), "SURESI_DOLDU"
                )
                expired.append(updated["session_id"])
            except (SessionError, OSError, ValueError, KeyError):
                continue
        return expired

    def cleanup_media(self, session_id: str) -> None:
        """Remove media/artifacts but preserve the small manifest and lock files."""
        session_dir = self._session_dir(session_id)
        if not session_dir.exists():
            return
        for child in session_dir.iterdir():
            if child.name in {"manifest.json", ".manifest.lock"}:
                continue
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child, ignore_errors=True)
            else:
                try:
                    child.unlink(missing_ok=True)
                except OSError:
                    pass

    def _release_active_chat(self, chat_id: str | int, session_id: str) -> None:
        with _file_lock(self.index_lock):
            index = self._read_index()
            key = str(chat_id)
            if index["active_by_chat"].get(key) == session_id:
                index["active_by_chat"].pop(key, None)
                _atomic_json(self.index_path, index)
