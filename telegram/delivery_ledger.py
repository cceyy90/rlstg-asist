"""Durable Telegram task payloads and per-message delivery ledger.

The ledger is intentionally separate from the production scheduler: it records
external Telegram side effects without changing the scheduler's lease API.
"""
from __future__ import annotations

import fcntl
import json
import logging
import math
import os
import re
import signal
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable


_TASK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_TERMINAL = {"delivered", "not_available", "quarantined"}
# DeliveryLedger.recoverable_artifacts anahtarı: görev başına tek final video.
ARTIFACT_KEY = "final_video"


class PayloadConflict(RuntimeError):
    """A task id was reused with a different durable payload."""


class DeliveryConflict(RuntimeError):
    """A Telegram asset part was already sent or has an uncertain outcome."""


class DeliveryLedgerError(RuntimeError):
    """The durable delivery record cannot safely be used."""


def _atomic_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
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


class _LockedJson:
    def __init__(self, path: Path, lock_path: Path):
        self.path = path
        self.lock_path = lock_path

    def mutate(self, initial: dict[str, Any], callback):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.path.is_symlink() or self.lock_path.is_symlink():
            raise DeliveryLedgerError("Delivery state paths cannot be symlinks.")
        with self.lock_path.open("a+b") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                if self.path.is_symlink():
                    raise DeliveryLedgerError("Delivery state cannot be a symlink.")
                if self.path.exists():
                    try:
                        state = json.loads(
                            self.path.read_text(encoding="utf-8"),
                            parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)),
                        )
                    except (OSError, ValueError, json.JSONDecodeError) as exc:
                        raise DeliveryLedgerError("Delivery state JSON is corrupt.") from exc
                    if not isinstance(state, dict):
                        raise DeliveryLedgerError("Delivery state schema is invalid.")
                else:
                    state = json.loads(json.dumps(initial))
                result = callback(state)
                _atomic_json(self.path, state)
                return result
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def read(self, initial: dict[str, Any]) -> dict[str, Any]:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.path.is_symlink() or self.lock_path.is_symlink():
            raise DeliveryLedgerError("Delivery state paths cannot be symlinks.")
        with self.lock_path.open("a+b") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_SH)
            try:
                if self.path.is_symlink():
                    raise DeliveryLedgerError("Delivery state cannot be a symlink.")
                if not self.path.exists():
                    return json.loads(json.dumps(initial))
                try:
                    state = json.loads(
                        self.path.read_text(encoding="utf-8"),
                        parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)),
                    )
                except (OSError, ValueError, json.JSONDecodeError) as exc:
                    raise DeliveryLedgerError("Delivery state JSON is corrupt.") from exc
                if not isinstance(state, dict):
                    raise DeliveryLedgerError("Delivery state schema is invalid.")
                return state
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


class PendingInputStore:
    """Durable intake records for inputs awaiting content-type selection (P1-1).

    A Telegram video/text used to be kept only in the bot's in-memory
    ``PENDING`` map until the user pressed a content-type button. A restart in
    that window destroyed the input and the button that belonged to it. The
    record is therefore written here the moment the input is accepted (before
    the selection keyboard is offered) and removed only after the durable
    scheduler has accepted the corresponding task.

    Records are keyed by Telegram ``update_id`` (digits only), which keeps a
    re-delivered update idempotent: the same input can never produce two
    queue entries. Reads are strict: a corrupt record is reported instead of
    being silently treated as "no pending input".
    """

    def __init__(self, root: str | Path):
        raw = Path(root)
        if raw.is_symlink():
            raise DeliveryLedgerError("Pending input root cannot be a symlink.")
        raw.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.root = raw

    def _path(self, update_id: str | int) -> Path:
        value = str(update_id)
        if not value.isdigit() or len(value) > 40:
            raise ValueError("Invalid Telegram update_id.")
        return self.root / f"{value}.json"

    @staticmethod
    def validate(record: dict[str, Any]) -> None:
        if not isinstance(record, dict):
            raise DeliveryLedgerError("Pending input must be an object.")
        created = record.get("created")
        if (
            record.get("type") not in {"video", "text"}
            or not str(record.get("chat_id") or "").strip()
            or not str(record.get("update_id") or "").strip().isdigit()
            or not isinstance(created, (int, float))
            or isinstance(created, bool)
            or not math.isfinite(float(created))
        ):
            raise DeliveryLedgerError("Pending input is missing required fields.")
        if record["type"] == "video" and (
            not str(record.get("file_id") or "").strip()
            or not str(record.get("filename") or "").strip()
        ):
            raise DeliveryLedgerError("Pending video input is incomplete.")
        if record["type"] == "text" and not str(record.get("text") or "").strip():
            raise DeliveryLedgerError("Pending text input is incomplete.")

    def put(self, record: dict[str, Any]) -> Path:
        """Persist one intake record atomically (same update_id overwrites)."""
        self.validate(record)
        path = self._path(record["update_id"])
        state = json.loads(json.dumps(record, ensure_ascii=False, allow_nan=False))
        locked = _LockedJson(path, self.root / f".{path.stem}.lock")

        def save(current):
            current.clear()
            current.update(state)

        locked.mutate({}, save)
        return path

    def get(self, update_id: str | int) -> dict[str, Any]:
        path = self._path(update_id)
        state = _LockedJson(path, self.root / f".{path.stem}.lock").read({})
        if not state:
            raise FileNotFoundError(f"Pending input not found: {update_id}")
        self.validate(state)
        return state

    def delete(self, update_id: str | int) -> None:
        path = self._path(update_id)
        lock = self.root / f".{path.stem}.lock"
        if path.is_symlink() or lock.is_symlink():
            raise DeliveryLedgerError("Pending input paths cannot be symlinks.")
        with lock.open("a+b") as stream:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            try:
                if path.is_symlink():
                    raise DeliveryLedgerError("Pending input cannot be a symlink.")
                path.unlink(missing_ok=True)
                directory_fd = os.open(self.root, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)

    def list(self) -> list[dict[str, Any]]:
        """All durable pending inputs, oldest first; bad records are skipped."""
        records = []
        for path in sorted(self.root.glob("*.json")):
            if path.is_symlink():
                raise DeliveryLedgerError("Pending input files cannot be symlinks.")
            try:
                record = self.get(path.stem)
            except Exception as exc:
                logging.getLogger(__name__).warning(
                    "Skipping invalid pending input %s (%s).", path.name, type(exc).__name__,
                )
                continue
            records.append(record)
        records.sort(key=lambda record: (float(record["created"]), str(record["update_id"])))
        return records

    def prune(self, max_age_seconds: float, *, now: float | None = None) -> list[str]:
        """Delete expired records; the caller owns the TTL policy."""
        max_age = float(max_age_seconds)
        if not math.isfinite(max_age) or max_age < 0:
            raise ValueError("max_age_seconds must be a finite non-negative number.")
        cutoff = (time.time() if now is None else float(now)) - max_age
        removed = []
        for record in self.list():
            if float(record["created"]) >= cutoff:
                continue
            try:
                self.delete(record["update_id"])
                removed.append(str(record["update_id"]))
            except Exception as exc:
                logging.getLogger(__name__).warning(
                    "Expired pending input could not be removed %s (%s).",
                    record["update_id"], type(exc).__name__,
                )
        return removed


class TaskPayloadStore:
    """Immutable, atomic task payloads stored separately from queue.json."""

    def __init__(self, queue_root: str | Path):
        queue_root = Path(queue_root)
        if queue_root.is_symlink():
            raise DeliveryLedgerError("Production queue root cannot be a symlink.")
        self.root = queue_root / "payloads"
        if self.root.is_symlink():
            raise DeliveryLedgerError("Task payload directory cannot be a symlink.")
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)

    def _path(self, task_id: str) -> Path:
        if not isinstance(task_id, str) or not _TASK_RE.fullmatch(task_id):
            raise ValueError("Invalid task_id.")
        return self.root / f"{task_id}.json"

    @staticmethod
    def _validate_payload(payload: dict[str, Any]) -> None:
        if not isinstance(payload, dict):
            raise DeliveryLedgerError("Task payload must be an object.")
        if (payload.get("type") not in {"video", "text"}
                or not str(payload.get("chat_id") or "").strip()
                or not str(payload.get("update_id") or "").strip().isdigit()
                or payload.get("tone") not in {"eglence", "dengeli", "bilgi", "teknik"}):
            raise DeliveryLedgerError("Task payload is missing required fields.")
        if payload["type"] == "video" and (
            not str(payload.get("file_id") or "").strip()
            or not str(payload.get("filename") or "").strip()
        ):
            raise DeliveryLedgerError("Video task payload is incomplete.")
        if payload["type"] == "text" and not str(payload.get("text") or "").strip():
            raise DeliveryLedgerError("Text task payload is incomplete.")

    def put(self, task_id: str, payload: dict[str, Any]) -> Path:
        self._validate_payload(payload)
        path = self._path(task_id)
        lock = self.root / f".{task_id}.lock"
        state = json.loads(json.dumps(payload, ensure_ascii=False, allow_nan=False))
        locked = _LockedJson(path, lock)

        def save(current):
            if current and current != state:
                raise PayloadConflict(f"Task payload already exists with different content: {task_id}")
            current.clear()
            current.update(state)

        locked.mutate({}, save)
        return path

    def get(self, task_id: str) -> dict[str, Any]:
        path = self._path(task_id)
        lock = self.root / f".{task_id}.lock"
        state = _LockedJson(path, lock).read({})
        if not state:
            raise FileNotFoundError(f"Task payload not found: {task_id}")
        self._validate_payload(state)
        return state

    def delete(self, task_id: str) -> None:
        """Remove payload content after the scheduler confirms terminal success."""
        path = self._path(task_id)
        lock = self.root / f".{task_id}.lock"
        if path.is_symlink() or lock.is_symlink():
            raise DeliveryLedgerError("Task payload paths cannot be symlinks.")
        with lock.open("a+b") as stream:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            try:
                if path.is_symlink():
                    raise DeliveryLedgerError("Task payload cannot be a symlink.")
                path.unlink(missing_ok=True)
                directory_fd = os.open(self.root, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)

    def list(self) -> list[tuple[str, dict[str, Any]]]:
        """List durable callback-accepted payloads for enqueue crash recovery."""
        result = []
        for path in sorted(self.root.glob("*.json")):
            # Symlinks remain a hard security failure; malformed individual
            # payloads must not block recovery of unrelated valid tasks.
            if path.is_symlink():
                raise DeliveryLedgerError("Task payload files cannot be symlinks.")
            task_id = path.stem
            try:
                payload = self.get(task_id)
            except Exception as exc:
                logging.getLogger(__name__).warning(
                    "Skipping invalid durable task payload %s (%s).",
                    path.name, type(exc).__name__,
                )
                continue
            result.append((task_id, payload))
        return result


class DeliveryLedger:
    """Atomic per-task, per-asset, per-message delivery journal."""

    def __init__(self, queue_root: str | Path, task_id: str):
        if not isinstance(task_id, str) or not _TASK_RE.fullmatch(task_id):
            raise ValueError("Invalid task_id.")
        self.task_id = task_id
        queue_root = Path(queue_root)
        if queue_root.is_symlink():
            raise DeliveryLedgerError("Production queue root cannot be a symlink.")
        root = queue_root / "delivery"
        if root.is_symlink():
            raise DeliveryLedgerError("Delivery directory cannot be a symlink.")
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._store = _LockedJson(root / f"{task_id}.json", root / f".{task_id}.lock")

    def _initial(self):
        return {"schema_version": 1, "task_id": self.task_id, "assets": {},
                "report_update_status": {"status": "not_attempted"},
                "production_status": {"status": "not_started"},
                "recoverable_artifacts": {}, "updated_at": time.time()}

    def _validate(self, state):
        if (type(state.get("schema_version")) is not int or state.get("schema_version") != 1
                or state.get("task_id") != self.task_id or not isinstance(state.get("assets"), dict)):
            raise DeliveryLedgerError("Delivery ledger identity/schema mismatch.")
        allowed = {"pending", "sending", "delivered", "failed_definitive", "ambiguous",
                   "partial", "not_available", "quarantined"}
        report_status = state.get("report_update_status", {"status": "not_attempted"})
        if (not isinstance(report_status, dict)
                or report_status.get("status") not in {"not_attempted", "pending", "delivered", "failed", "ambiguous"}):
            raise DeliveryLedgerError("Delivery report-update status is invalid.")
        production_status = state.get("production_status", {"status": "not_started"})
        if (not isinstance(production_status, dict)
                or production_status.get("status") not in {"not_started", "running", "succeeded", "failed"}):
            raise DeliveryLedgerError("Delivery production status is invalid.")
        artifacts = state.get("recoverable_artifacts", {})
        if not isinstance(artifacts, dict):
            raise DeliveryLedgerError("Delivery recoverable-artifact record is invalid.")
        for key, artifact in artifacts.items():
            if (
                not isinstance(key, str) or not key
                or not isinstance(artifact, dict)
                or artifact.get("status") not in {"preserved", "released", "expired"}
                or not isinstance(artifact.get("sha256"), str)
                or len(artifact["sha256"]) != 64
                or type(artifact.get("size_bytes", 0)) is not int
            ):
                raise DeliveryLedgerError("Delivery recoverable-artifact record is invalid.")
        for key, asset in state["assets"].items():
            if (not isinstance(key, str) or not isinstance(asset, dict)
                    or asset.get("status") not in allowed
                    or type(asset.get("part_count", 0)) is not int or asset.get("part_count", 0) < 0):
                raise DeliveryLedgerError("Delivery ledger asset schema is invalid.")
            if not isinstance(asset.get("parts", {}), dict):
                raise DeliveryLedgerError("Delivery ledger part schema is invalid.")
            for part in asset.get("parts", {}).values():
                if not isinstance(part, dict) or part.get("status") not in {"sending", "delivered", "failed_definitive", "ambiguous"}:
                    raise DeliveryLedgerError("Delivery ledger part status is invalid.")

    @staticmethod
    def _refresh_asset(asset: dict[str, Any]) -> None:
        parts = list(asset.get("parts", {}).values())
        states = [part.get("status") for part in parts]
        if "ambiguous" in states:
            asset["status"] = "ambiguous"
        elif "sending" in states:
            asset["status"] = "sending"
        elif "failed_definitive" in states:
            asset["status"] = "partial" if "delivered" in states else "failed_definitive"
        elif asset.get("part_count", 0) and len(parts) >= asset["part_count"] and all(x == "delivered" for x in states):
            asset["status"] = "delivered"
        elif "delivered" in states:
            asset["status"] = "partial"
        elif asset.get("status") not in _TERMINAL:
            asset["status"] = "pending"

    @classmethod
    def _overall(cls, assets: dict[str, Any]) -> str:
        statuses = [asset.get("status", "pending") for asset in assets.values()]
        if any(value in {"ambiguous", "sending"} for value in statuses):
            return "ambiguous"
        if any(value == "partial" for value in statuses):
            return "partial"
        delivered = any(value == "delivered" for value in statuses)
        if any(value == "failed_definitive" for value in statuses):
            return "partial" if delivered else "failed"
        if delivered and any(value not in _TERMINAL for value in statuses):
            return "partial"
        if statuses and all(value in _TERMINAL for value in statuses):
            return "delivered"
        return "not_started"

    def initialize_assets(self, statuses: dict[str, str]) -> None:
        allowed = {"pending", "not_available", "quarantined"}
        if not isinstance(statuses, dict) or any(v not in allowed for v in statuses.values()):
            raise ValueError("Invalid initial delivery statuses.")

        def update(state):
            self._validate(state)
            assets = state["assets"]
            if not isinstance(assets, dict):
                raise DeliveryLedgerError("Delivery ledger assets are invalid.")
            for key, status in statuses.items():
                if not isinstance(key, str) or not key:
                    raise ValueError("Invalid delivery asset key.")
                assets.setdefault(key, {"status": status, "part_count": 0, "parts": {}})
            state["updated_at"] = time.time()

        self._store.mutate(self._initial(), update)

    def begin(
        self, key: str, part_index: int, part_count: int, *,
        lease_valid: Callable[[], bool], allow_retry: bool = False,
    ) -> None:
        if not key or type(part_index) is not int or part_index < 0 or type(part_count) is not int or part_count < 1 or part_index >= part_count:
            raise ValueError("Invalid delivery part.")
        if not callable(lease_valid) or not lease_valid():
            raise DeliveryLedgerError("Production lease is no longer valid.")

        def update(state):
            self._validate(state)
            assets = state["assets"]
            asset = assets.setdefault(key, {"status": "pending", "part_count": part_count, "parts": {}})
            if asset.get("status") in {"not_available", "quarantined"}:
                raise DeliveryConflict(f"Asset is not eligible for delivery: {key}")
            asset["part_count"] = max(int(asset.get("part_count") or 0), part_count)
            parts = asset.setdefault("parts", {})
            part_key = str(part_index)
            previous = parts.get(part_key, {})
            previous_status = previous.get("status", "pending")
            if previous_status in {"sending", "ambiguous", "delivered"}:
                raise DeliveryConflict(f"Delivery outcome is already fixed/uncertain: {key}[{part_index}]")
            if previous_status == "failed_definitive" and not allow_retry:
                raise DeliveryConflict(f"Definitively rejected part requires explicit fallback: {key}[{part_index}]")
            new_part = {
                "status": "sending",
                "attempt": int(previous.get("attempt", 0)) + 1,
                "updated_at": time.time(),
            }
            # A known 413-rejected size bound (record_rejected_size) must
            # survive the next attempt's begin(); otherwise a resume could
            # not reuse it after the fallback attempt replaced this part.
            if type(previous.get("rejected_size_bytes")) is int:
                new_part["rejected_size_bytes"] = previous["rejected_size_bytes"]
            parts[part_key] = new_part
            asset["status"] = "sending"
            state["updated_at"] = time.time()

        self._store.mutate(self._initial(), update)

    def finish(
        self, key: str, part_index: int, status: str, *,
        message_id: int | None = None, http_status: int | None = None, error_type: str | None = None,
    ) -> None:
        if status not in {"delivered", "failed_definitive", "ambiguous"}:
            raise ValueError("Invalid delivery result status.")

        def update(state):
            self._validate(state)
            asset = state["assets"].get(key)
            if not isinstance(asset, dict):
                raise DeliveryLedgerError(f"Unknown delivery asset: {key}")
            part = asset.setdefault("parts", {}).get(str(part_index))
            if not isinstance(part, dict) or part.get("status") != "sending":
                raise DeliveryConflict(f"Delivery part was not in sending state: {key}[{part_index}]")
            part.update({"status": status, "updated_at": time.time()})
            if message_id is not None:
                part["message_id"] = message_id
            if http_status is not None:
                part["http_status"] = int(http_status)
            if error_type:
                part["error_type"] = str(error_type)[:100]
            self._refresh_asset(asset)
            state["updated_at"] = time.time()

        self._store.mutate(self._initial(), update)

    def record_rejected_size(self, key: str, part_index: int, size_bytes: int) -> None:
        """Remember the byte size Telegram definitively rejected for a part.

        Additive part detail (existing readers ignore unknown fields): the
        MANUEL Stage E retry uses it to avoid re-uploading a file size that
        is already known to draw HTTP 413 (PR #55 / P2-1). The smallest
        rejected size wins so resume attempts progress monotonically.
        """
        size = int(size_bytes)
        if size < 0:
            raise ValueError("Invalid rejected size.")

        def update(state):
            self._validate(state)
            asset = (state.get("assets") or {}).get(key)
            if not isinstance(asset, dict):
                raise DeliveryLedgerError(f"Unknown delivery asset: {key}")
            part = (asset.get("parts") or {}).get(str(part_index))
            if not isinstance(part, dict):
                raise DeliveryLedgerError(f"Unknown delivery part: {key}[{part_index}]")
            previous = part.get("rejected_size_bytes")
            part["rejected_size_bytes"] = (
                size if type(previous) is not int else min(previous, size)
            )
            state["updated_at"] = time.time()

        self._store.mutate(self._initial(), update)

    def record_existing(self, key: str, part_index: int, part_count: int, message_id: int) -> None:
        """Record a successful edit of an already-existing progress message."""
        def update(state):
            self._validate(state)
            asset = state["assets"].setdefault(
                key, {"status": "pending", "part_count": part_count, "parts": {}},
            )
            asset["part_count"] = max(int(asset.get("part_count") or 0), part_count)
            asset.setdefault("parts", {})[str(part_index)] = {
                "status": "delivered", "message_id": int(message_id), "updated_at": time.time(),
            }
            self._refresh_asset(asset)
            state["updated_at"] = time.time()
        self._store.mutate(self._initial(), update)

    def set_production_status(
        self, status: str, *, error_type: str | None = None, error: str | None = None,
    ) -> None:
        """Persist production outcome independently from Telegram report delivery."""
        if status not in {"running", "succeeded", "failed"}:
            raise ValueError("Invalid production status.")

        def update(state):
            self._validate(state)
            record = {"status": status, "updated_at": time.time()}
            if error_type:
                record["error_type"] = str(error_type)[:100]
            if error:
                record["error"] = str(error).replace("\r", " ").replace("\n", " ")[:300]
            state["production_status"] = record
            state["updated_at"] = time.time()

        self._store.mutate(self._initial(), update)

    def set_report_update_status(self, status: str, error_type: str | None = None) -> None:
        if status not in {"not_attempted", "pending", "delivered", "failed", "ambiguous"}:
            raise ValueError("Invalid report update status.")

        def update(state):
            self._validate(state)
            record = {"status": status, "updated_at": time.time()}
            if error_type:
                record["error_type"] = str(error_type)[:100]
            state["report_update_status"] = record
            state["updated_at"] = time.time()

        self._store.mutate(self._initial(), update)

    def record_recoverable_artifact(self, record: dict[str, Any], status: str) -> None:
        """Associate a preserved final video with this task/ledger (P1-4).

        Additive record: existing readers ignore the new key. The ledger is the
        second durable link (the artifact manifest is the first), so the
        file↔task relationship survives a restart even if the queue record is
        pruned later.
        """
        if status not in {"preserved", "released", "expired"}:
            raise ValueError("Invalid recoverable artifact status.")
        if not isinstance(record, dict):
            raise ValueError("Invalid recoverable artifact record.")
        sha = str(record.get("sha256") or "")
        if len(sha) != 64 or any(ch not in "0123456789abcdef" for ch in sha):
            raise ValueError("Invalid recoverable artifact digest.")
        size = record.get("size_bytes", 0)
        if type(size) is not int or size < 0:
            raise ValueError("Invalid recoverable artifact size.")
        entry = {
            "status": status,
            "task_id": self.task_id,
            "sha256": sha,
            "size_bytes": size,
            "relative_path": str(record.get("relative_path") or "")[:300],
            "delivery_status": str(record.get("delivery_status") or "pending")[:40],
            "mode": str(record.get("mode") or "AUTO")[:20],
            "created_at": float(record.get("created_at") or 0.0),
            "retention_until": float(record.get("retention_until") or 0.0),
            "updated_at": time.time(),
        }

        def update(state):
            self._validate(state)
            artifacts = state.setdefault("recoverable_artifacts", {})
            previous = artifacts.get(ARTIFACT_KEY, {})
            if previous.get("sha256") and previous["sha256"] != sha:
                # Bir görev yalnızca tek final video üretir; farklı bir içerik
                # kaydı eski kaydı sessizce ezmemeli.
                raise DeliveryLedgerError("Recoverable artifact digest conflict.")
            entry["preserved_at"] = float(previous.get("preserved_at") or entry["created_at"])
            artifacts[ARTIFACT_KEY] = entry
            state["updated_at"] = time.time()

        self._store.mutate(self._initial(), update)

    def delete(self) -> None:
        """Remove an old terminal ledger while retaining its lock inode."""
        path = self._store.path
        lock_path = self._store.lock_path
        if path.is_symlink() or lock_path.is_symlink():
            raise DeliveryLedgerError("Delivery state paths cannot be symlinks.")
        if not path.exists():
            return
        with lock_path.open("a+b") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                if path.is_symlink():
                    raise DeliveryLedgerError("Delivery state cannot be a symlink.")
                path.unlink(missing_ok=True)
                directory_fd = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def recover(self) -> dict[str, Any]:
        """A crash after 'sending' is always ambiguous; never silently retry it."""
        def update(state):
            self._validate(state)
            for asset in state["assets"].values():
                for part in asset.setdefault("parts", {}).values():
                    if part.get("status") == "sending":
                        part["status"] = "ambiguous"
                        part["error_type"] = "worker_interrupted_during_send"
                        part["updated_at"] = time.time()
                self._refresh_asset(asset)
            state["updated_at"] = time.time()
        self._store.mutate(self._initial(), update)
        return self.summary()

    def summary(self) -> dict[str, Any]:
        state = self._store.read(self._initial())
        self._validate(state)
        return {
            "overall": self._overall(state["assets"]),
            "assets": state["assets"],
            "report_update_status": state.get("report_update_status", {"status": "not_attempted"}),
            "production_status": state.get("production_status", {"status": "not_started"}),
            "recoverable_artifacts": state.get("recoverable_artifacts", {}),
        }


def delivery_context_from_env():
    """Return (ledger, lease validator), or None outside a scheduled AUTO task."""
    task_id = os.environ.get("DELIVERY_TASK_ID", "").strip()
    ledger_id = os.environ.get("DELIVERY_LEDGER_ID", "").strip() or task_id
    worker_id = os.environ.get("DELIVERY_WORKER_ID", "").strip()
    lease_token = os.environ.get("DELIVERY_LEASE_TOKEN", "").strip()
    queue_root = os.environ.get("DELIVERY_QUEUE_ROOT", "").strip()
    if not all((task_id, ledger_id, worker_id, lease_token, queue_root)):
        return None
    from core.production_scheduler import ProductionScheduler

    scheduler = ProductionScheduler(
        root=queue_root, max_concurrent=1, auto_reserved_slots=0, lease_seconds=180.0,
    )
    # Delivery identity may outlive one scheduler attempt (controlled Stage E
    # retries), but fencing must always validate the current scheduler task id.
    ledger = DeliveryLedger(queue_root, ledger_id)
    return ledger, lambda: scheduler.lease_is_valid(task_id, worker_id, lease_token)


def start_lease_watchdog(context=None, *, interval: float = 5.0):
    """Kill the child process group if its parent disappears or its lease expires."""
    if context is None:
        return None
    _ledger, validator = context
    expected_parent = os.environ.get("DELIVERY_PARENT_PID", "").strip()
    try:
        expected_parent_pid = int(expected_parent) if expected_parent else None
    except ValueError:
        expected_parent_pid = None
    stop = threading.Event()

    def watch():
        while not stop.wait(interval):
            parent_gone = expected_parent_pid is not None and os.getppid() != expected_parent_pid
            if parent_gone:
                try:
                    os.killpg(os.getpgrp(), signal.SIGKILL)
                except OSError:
                    pass
                return
            try:
                lease_valid = bool(validator())
            except Exception:
                lease_valid = False
            if not lease_valid:
                try:
                    os.killpg(os.getpgrp(), signal.SIGKILL)
                except OSError:
                    pass
                return

    thread = threading.Thread(target=watch, name="telegram-lease-watchdog", daemon=True)
    thread.start()
    return stop, thread
