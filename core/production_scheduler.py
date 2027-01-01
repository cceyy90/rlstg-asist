"""Durable AUTO-priority queue for production work.

The Telegram AUTO worker uses this durable queue with a single production
slot. Consumers must renew leases while working and stop when their fencing
token is no longer valid. AUTO capacity is reserved independently of queue order.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import math
import os
import re
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Iterator


QUEUE_SCHEMA_VERSION = 1
MODES = frozenset({"AUTO", "MANUEL"})
STAGES = frozenset({"PIPELINE", "A", "B", "C", "E"})
TASK_STATES = frozenset({"queued", "running", "completed", "failed", "cancelled"})
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


class SchedulerError(RuntimeError):
    """Base error for the durable production scheduler."""


class SchedulerCorruption(SchedulerError):
    """The durable queue cannot be trusted and must not be silently reset."""


class TaskConflict(SchedulerError):
    """A task ID was reused for a different logical task."""


class TaskNotFound(SchedulerError):
    """The requested task does not exist."""


class LeaseError(SchedulerError):
    """A worker does not hold the current, unexpired task lease."""


def _safe_text(value: Any, field: str, limit: int = 128) -> str:
    result = "" if value is None else str(value).strip()
    if not result or len(result) > limit or "\n" in result or "\r" in result:
        raise ValueError(f"Invalid {field}.")
    return result


class ProductionScheduler:
    """Filesystem-backed FIFO scheduler with AUTO priority and reserved capacity.

    max_concurrent must match the real worker capacity. auto_reserved_slots
    are never consumed by MANUEL work. A single-worker deployment cannot
    guarantee zero AUTO wait while a MANUEL task is already running; use a
    dedicated/reserved AUTO worker slot to provide that guarantee.
    """

    def __init__(
        self,
        root: str | Path = "data/production_queue",
        *,
        max_concurrent: int,
        auto_reserved_slots: int = 1,
        lease_seconds: float = 180.0,
        max_attempts: int = 3,
        clock=None,
    ):
        if type(max_concurrent) is not int or max_concurrent < 1:
            raise ValueError("max_concurrent must be a positive integer.")
        if type(auto_reserved_slots) is not int or not 0 <= auto_reserved_slots < max_concurrent:
            raise ValueError("auto_reserved_slots must be between 0 and max_concurrent - 1.")
        if not math.isfinite(float(lease_seconds)) or lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive.")
        if type(max_attempts) is not int or max_attempts < 1:
            raise ValueError("max_attempts must be a positive integer.")
        raw_root = Path(root)
        if raw_root.is_symlink():
            raise SchedulerError("Scheduler root cannot be a symlink.")
        raw_root.mkdir(parents=True, exist_ok=True)
        self.root = raw_root.resolve()
        self.queue_path = self.root / "queue.json"
        self.lock_path = self.root / ".queue.lock"
        self._reject_symlink(self.lock_path, "Scheduler lock")
        self._reject_symlink(self.queue_path, "Scheduler queue")
        self.max_concurrent = max_concurrent
        self.auto_reserved_slots = auto_reserved_slots
        self.lease_seconds = float(lease_seconds)
        self.max_attempts = max_attempts
        self._clock = clock or time.time

    @staticmethod
    def _reject_symlink(path: Path, label: str) -> None:
        if path.is_symlink():
            raise SchedulerCorruption(f"{label} cannot be a symlink.")

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        self._reject_symlink(self.lock_path, "Scheduler lock")
        with self.lock_path.open("a+b") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def _empty_state(self) -> dict[str, Any]:
        return {"schema_version": QUEUE_SCHEMA_VERSION, "revision": 0, "tasks": {}}

    def _read_unlocked(self) -> dict[str, Any]:
        self._reject_symlink(self.queue_path, "Scheduler queue")
        if not self.queue_path.exists():
            return self._empty_state()
        try:
            state = json.loads(
                self.queue_path.read_text(encoding="utf-8"),
                parse_constant=lambda value: (_ for _ in ()).throw(
                    ValueError(f"Non-finite JSON constant: {value}")
                ),
            )
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            raise SchedulerCorruption("Production queue JSON is unreadable.") from exc
        if (
            not isinstance(state, dict)
            or type(state.get("schema_version")) is not int
            or state.get("schema_version") != QUEUE_SCHEMA_VERSION
            or type(state.get("revision")) is not int
            or state["revision"] < 0
            or not isinstance(state.get("tasks"), dict)
        ):
            raise SchedulerCorruption("Production queue schema is invalid.")
        for task_id, task in state["tasks"].items():
            if (
                not isinstance(task_id, str)
                or not isinstance(task, dict)
                or task.get("task_id") != task_id
                or not isinstance(task.get("mode"), str)
                or task.get("mode") not in MODES
                or not isinstance(task.get("stage"), str)
                or task.get("stage") not in STAGES
                or (task["mode"] == "AUTO" and task["stage"] != "PIPELINE")
                or (task["mode"] == "MANUEL" and task["stage"] == "PIPELINE")
                or not isinstance(task.get("state"), str)
                or task.get("state") not in TASK_STATES
                or not isinstance(task.get("session_id"), str)
                or not task["session_id"]
                or not isinstance(task.get("chat_id"), str)
                or not task["chat_id"]
                or not self._is_finite_number(task.get("created_at"))
                or not self._is_finite_number(task.get("updated_at"))
                or type(task.get("attempts")) is not int
                or task["attempts"] < 0
            ):
                raise SchedulerCorruption("Production queue contains an invalid task.")
            if task["state"] == "running" and (
                not self._is_finite_number(task.get("lease_expires_at"))
                or not isinstance(task.get("lease_owner"), str)
                or not task["lease_owner"]
                or not isinstance(task.get("lease_token"), str)
                or not task["lease_token"]
            ):
                raise SchedulerCorruption("Running task has an invalid lease.")
        return state

    @staticmethod
    def _is_finite_number(value: Any) -> bool:
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
        )

    def _write_unlocked(self, state: dict[str, Any]) -> None:
        fd, temp_name = tempfile.mkstemp(prefix=".queue.", suffix=".tmp", dir=str(self.root))
        temporary = Path(temp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(
                    state, stream, ensure_ascii=False, separators=(",", ":"),
                    sort_keys=True, allow_nan=False,
                )
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.queue_path)
            directory_fd = os.open(self.root, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def _state_copy(state: dict[str, Any]) -> dict[str, Any]:
        """Change-detection snapshot for ``_mutate`` (N5).

        ``_read_unlocked`` validates every task as a flat record of
        primitives (str/int/float/None) and every mutator in this class only
        assigns such top-level fields, so a per-task shallow copy detects
        exactly the same changes as a full ``copy.deepcopy`` of the state.
        The queue file is rewritten under the same lock either way; queue
        order, priority and retry semantics are untouched. (Measured on a
        300-task queue: deepcopy ~2.8 ms/op vs ~0.05 ms/op for the shallow
        per-task copy, and the idle dispatcher calls ``claim_next`` about
        once per second.)
        """
        return {
            "schema_version": state.get("schema_version"),
            "revision": state.get("revision"),
            "tasks": {task_id: dict(task) for task_id, task in state["tasks"].items()},
        }

    def _mutate(self, callback):
        with self._locked():
            state = self._read_unlocked()
            before = self._state_copy(state)
            result = callback(state)
            if state != before:
                state["revision"] += 1
                self._write_unlocked(state)
            return result

    def tasks_with_state(self, state_name: str) -> list[dict[str, Any]]:
        """Public copies of tasks in ``state_name``, in claim order (N5).

        One locked queue read for the whole filter, instead of one full
        queue read per candidate task. Read-only: it never mutates the
        queue, bumps the revision, or changes claim order/priority.
        """
        if state_name not in TASK_STATES:
            raise ValueError("state is not a valid task state.")
        with self._locked():
            tasks = [
                task for task in self._read_unlocked()["tasks"].values()
                if task.get("state") == state_name
            ]
            tasks.sort(key=lambda task: (float(task["created_at"]), task["task_id"]))
            return [self._public_task(task) for task in tasks]

    @staticmethod
    def _public_task(task: dict[str, Any]) -> dict[str, Any]:
        return json.loads(json.dumps(task))

    def enqueue(
        self,
        *,
        task_id: str,
        session_id: str,
        chat_id: str | int,
        mode: str,
        stage: str,
    ) -> dict[str, Any]:
        task_id = _safe_text(task_id, "task_id")
        if not _TASK_ID_RE.fullmatch(task_id):
            raise ValueError("task_id contains unsupported characters.")
        session_id = _safe_text(session_id, "session_id")
        chat_id = _safe_text(chat_id, "chat_id")
        mode = str(mode or "").strip().upper()
        stage = str(stage or "").strip().upper()
        if mode not in MODES:
            raise ValueError("mode must be AUTO or MANUEL.")
        if stage not in STAGES or (mode == "AUTO" and stage != "PIPELINE") or (
            mode == "MANUEL" and stage == "PIPELINE"
        ):
            raise ValueError("stage is not valid for the selected production mode.")

        immutable = {
            "task_id": task_id, "session_id": session_id, "chat_id": chat_id,
            "mode": mode, "stage": stage,
        }

        def mutate(state):
            existing = state["tasks"].get(task_id)
            if existing is not None:
                if any(existing.get(key) != value for key, value in immutable.items()):
                    raise TaskConflict(f"Task ID already belongs to another task: {task_id}")
                return self._public_task(existing)
            now = float(self._clock())
            task = {
                **immutable,
                "state": "queued",
                "created_at": now,
                "updated_at": now,
                "attempts": 0,
                "lease_owner": None,
                "lease_token": None,
                "lease_expires_at": None,
                "last_error": None,
            }
            state["tasks"][task_id] = task
            return self._public_task(task)

        return self._mutate(mutate)

    def _reap_expired_unlocked(self, state: dict[str, Any], now: float) -> int:
        recovered = 0
        for task in state["tasks"].values():
            if (
                task.get("state") == "running"
                and isinstance(task.get("lease_expires_at"), (int, float))
                and task["lease_expires_at"] <= now
            ):
                attempts_exhausted = int(task.get("attempts", 0)) >= self.max_attempts
                task.update({
                    "state": "failed" if attempts_exhausted else "queued",
                    "updated_at": now,
                    "lease_owner": None,
                    "lease_token": None,
                    "lease_expires_at": None,
                    "last_error": "worker_lease_expired",
                })
                recovered += 1
        return recovered

    def reap_expired(self) -> int:
        def mutate(state):
            return self._reap_expired_unlocked(state, float(self._clock()))
        return self._mutate(mutate)

    def claim_next(
        self,
        worker_id: str,
        lease_seconds: float | None = None,
        *,
        require_mode: str | None = None,
    ) -> dict[str, Any] | None:
        """Claim the next task, optionally limited to one production mode.

        ``require_mode`` lets a deployment run a dedicated AUTO claimant slot
        next to a MANUEL slot (P1-3): the AUTO slot can only ever take AUTO
        work and the MANUEL slot only MANUEL work, so a running MANUEL stage
        cannot make AUTO wait for the single shared worker loop, while the
        number of concurrently running AUTO productions stays at one (there is
        exactly one AUTO claimant). Capacity, priority, lease, retry and
        recovery semantics are unchanged; ``None`` keeps the previous
        behaviour of every existing caller.
        """
        worker_id = _safe_text(worker_id, "worker_id")
        duration = self.lease_seconds if lease_seconds is None else float(lease_seconds)
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("lease_seconds must be a finite positive number.")
        if require_mode is not None:
            require_mode = str(require_mode).strip().upper()
            if require_mode not in MODES:
                raise ValueError("require_mode must be AUTO, MANUEL or None.")

        def mutate(state):
            now = float(self._clock())
            self._reap_expired_unlocked(state, now)
            tasks = list(state["tasks"].values())
            running = [task for task in tasks if task.get("state") == "running"]
            if len(running) >= self.max_concurrent:
                return None
            manual_running = sum(task.get("mode") == "MANUEL" for task in running)
            candidates = [
                task for task in tasks
                if task.get("state") == "queued"
                and (require_mode is None or task.get("mode") == require_mode)
            ]
            candidates.sort(key=lambda task: (
                0 if task["mode"] == "AUTO" else 1,
                float(task["created_at"]),
                task["task_id"],
            ))
            for task in candidates:
                if task["mode"] == "MANUEL":
                    manual_limit = self.max_concurrent - self.auto_reserved_slots
                    if manual_running >= manual_limit:
                        continue
                task.update({
                    "state": "running",
                    "updated_at": now,
                    "attempts": int(task.get("attempts", 0)) + 1,
                    "lease_owner": worker_id,
                    "lease_token": uuid.uuid4().hex,
                    "lease_expires_at": now + duration,
                    "last_error": None,
                })
                return self._public_task(task)
            return None

        return self._mutate(mutate)

    def _require_lease(self, task: dict[str, Any] | None, worker_id: str, lease_token: str, now: float):
        if (
            not isinstance(task, dict)
            or task.get("state") != "running"
            or task.get("lease_owner") != worker_id
            or task.get("lease_token") != lease_token
            or not isinstance(task.get("lease_expires_at"), (int, float))
            or task["lease_expires_at"] <= now
        ):
            raise LeaseError("Worker does not hold the current unexpired task lease.")

    def renew(self, task_id: str, worker_id: str, lease_token: str,
              lease_seconds: float | None = None) -> dict[str, Any]:
        duration = self.lease_seconds if lease_seconds is None else float(lease_seconds)
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("lease_seconds must be a finite positive number.")

        def mutate(state):
            task = state["tasks"].get(task_id)
            now = float(self._clock())
            self._require_lease(task, worker_id, lease_token, now)
            task["lease_expires_at"] = now + duration
            task["updated_at"] = now
            return self._public_task(task)
        return self._mutate(mutate)

    def lease_is_valid(self, task_id: str, worker_id: str, lease_token: str) -> bool:
        with self._locked():
            state = self._read_unlocked()
            try:
                self._require_lease(
                    state["tasks"].get(task_id), worker_id, lease_token, float(self._clock()),
                )
                return True
            except LeaseError:
                return False

    def complete(self, task_id: str, worker_id: str, lease_token: str) -> dict[str, Any]:
        def mutate(state):
            task = state["tasks"].get(task_id)
            now = float(self._clock())
            self._require_lease(task, worker_id, lease_token, now)
            task.update({
                "state": "completed", "updated_at": now,
                "lease_owner": None, "lease_token": None, "lease_expires_at": None,
                "last_error": None,
            })
            return self._public_task(task)
        return self._mutate(mutate)

    def release(
        self,
        task_id: str,
        worker_id: str,
        lease_token: str,
        *,
        retry: bool = True,
        error: str | None = None,
    ) -> dict[str, Any]:
        safe_error = str(error or "")[:240]

        def mutate(state):
            task = state["tasks"].get(task_id)
            now = float(self._clock())
            self._require_lease(task, worker_id, lease_token, now)
            retry_allowed = retry and int(task.get("attempts", 0)) < self.max_attempts
            task.update({
                "state": "queued" if retry_allowed else "failed",
                "updated_at": now,
                "lease_owner": None,
                "lease_token": None,
                "lease_expires_at": None,
                "last_error": safe_error or None,
            })
            return self._public_task(task)
        return self._mutate(mutate)

    def cancel(self, task_id: str) -> dict[str, Any]:
        def mutate(state):
            task = state["tasks"].get(task_id)
            if task is None:
                raise TaskNotFound(task_id)
            if task.get("state") != "queued":
                raise SchedulerError("Only queued tasks can be cancelled.")
            task.update({
                "state": "cancelled",
                "updated_at": float(self._clock()),
            })
            return self._public_task(task)
        return self._mutate(mutate)

    def get(self, task_id: str) -> dict[str, Any]:
        with self._locked():
            task = self._read_unlocked()["tasks"].get(task_id)
            if task is None:
                raise TaskNotFound(task_id)
            return self._public_task(task)

    def cleanup_terminal_tasks(self, *, retention_seconds: float = 30 * 24 * 60 * 60) -> list[str]:
        """Remove only old terminal tasks; active and recent records are untouched."""
        if not math.isfinite(float(retention_seconds)) or retention_seconds < 0:
            raise ValueError("retention_seconds must be a finite non-negative number.")
        cutoff = float(self._clock()) - float(retention_seconds)

        def mutate(state):
            removable = [
                task_id for task_id, task in state["tasks"].items()
                if task.get("state") in {"completed", "failed", "cancelled"}
                and float(task.get("updated_at", float("inf"))) <= cutoff
            ]
            for task_id in removable:
                del state["tasks"][task_id]
            return removable

        return self._mutate(mutate)

    def has_active_manual_session_tasks(self, session_id: str) -> bool:
        """Return whether a MANUEL task for this session is queued or running."""
        session_id = _safe_text(session_id, "session_id")
        with self._locked():
            tasks = self._read_unlocked()["tasks"].values()
            return any(
                task.get("mode") == "MANUEL"
                and task.get("session_id") == session_id
                and task.get("state") in {"queued", "running"}
                for task in tasks
            )

    def has_active_manual_chat_tasks(self, chat_id: str) -> bool:
        """Return whether this chat has any queued/running MANUEL task.

        Needed for the first MANUEL stage-A task, which is enqueued with a
        synthetic ``tg_<update_id>`` scheduler session id while the worker
        creates the real manifest with a UUID session id: a session-id
        check alone cannot see that running task (PR #55/P1-1). Read-only;
        AUTO tasks and other chats are ignored.
        """
        chat_id = _safe_text(chat_id, "chat_id")
        with self._locked():
            tasks = self._read_unlocked()["tasks"].values()
            return any(
                task.get("mode") == "MANUEL"
                and task.get("chat_id") == chat_id
                and task.get("state") in {"queued", "running"}
                for task in tasks
            )

    def snapshot(self) -> dict[str, Any]:
        with self._locked():
            state = self._read_unlocked()
            tasks = list(state["tasks"].values())
            counts = {
                key: sum(task.get("state") == key for task in tasks)
                for key in TASK_STATES
            }
            return {
                "revision": state["revision"],
                "counts": counts,
                "running_auto": sum(
                    task.get("state") == "running" and task.get("mode") == "AUTO"
                    for task in tasks
                ),
                "running_manual": sum(
                    task.get("state") == "running" and task.get("mode") == "MANUEL"
                    for task in tasks
                ),
                "queued_auto": sum(
                    task.get("state") == "queued" and task.get("mode") == "AUTO"
                    for task in tasks
                ),
                "queued_manual": sum(
                    task.get("state") == "queued" and task.get("mode") == "MANUEL"
                    for task in tasks
                ),
            }
