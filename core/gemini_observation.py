"""Best-effort Gemini retry observations.

Records what the router and the forensic stage retry already do. It does not
call the API, sleep, change retry counts, or write into the PR #1 timing
contract. A failed observation is discarded.
"""
import math
import re
import threading

SDK_INTERNAL_RETRIES = "unknown"
RECORD_LIMIT = 512
_LOCKS = threading.Lock()
_SECRET = re.compile(r"(?i)AIza[0-9A-Za-z_\-]{8,}|sk-[A-Za-z0-9]{8,}")
_TOKEN = re.compile(r"^[A-Za-z0-9_.:@+\-]{1,80}$")
_SCOPES = frozenset({
    "unavailable", "quota", "quota_day", "free_tier_yok", "model_key", "model_config", "combo",
})
_FIELDS = frozenset({
    "layer", "event", "outcome", "request_id", "router_id", "profile", "model", "key_label",
    "attempt", "round", "attempt_seconds", "error_class", "error_scope", "error_type",
    "wait_seconds", "wait_reason", "wait_pool", "router_wait_seconds", "stage_retry_wait_seconds",
    "route", "fallback_kind", "failure_kind", "agent", "call_kind", "candidate_id",
    "prior_failures", "skip_reason", "source", "tts_authorized", "stage", "sdk_internal_retries",
})
_LOG_KEYS = (
    "layer", "event", "outcome", "request_id", "router_id", "profile", "stage", "agent",
    "call_kind", "model", "key_label", "attempt", "round", "attempt_seconds", "error_class",
    "error_scope", "error_type", "wait_seconds", "wait_reason", "wait_pool",
    "router_wait_seconds", "stage_retry_wait_seconds", "route", "fallback_kind", "failure_kind",
    "candidate_id", "prior_failures", "skip_reason", "source", "tts_authorized",
    "sdk_internal_retries",
)


def _status_code(exc):
    code = getattr(exc, "code", None)
    if code is None:
        code = getattr(getattr(exc, "response", None), "status_code", None)
    try:
        return int(code) if code is not None else None
    except (TypeError, ValueError):
        return None


def _exception_text(exc):
    """Local classification text. Never stored or logged."""
    try:
        parts = (
            type(exc).__name__,
            str(getattr(exc, "status", "") or ""),
            str(getattr(exc, "message", "") or ""),
            str(exc or ""),
        )
        return " ".join(parts).lower()
    except Exception:
        return ""


def classify_error(exc, scope=None):
    """Map an exception to 503, 429, timeout, 404, config, or other.

    Structural status wins, matching the router's ban/retry precedence. The
    returned class is observational only and does not feed cooldown policy.
    """
    code = _status_code(exc)
    scope = str(scope or "")
    if code == 503 or scope == "unavailable":
        return "503"
    if code == 429 or scope in {"quota", "quota_day", "free_tier_yok"}:
        return "429"
    if code == 404 or scope == "model_key":
        return "404"
    if code in {400, 422} or scope == "model_config":
        return "config"
    text = _exception_text(exc)
    if not code and scope not in _SCOPES:
        if "503" in text or "unavailable" in text:
            return "503"
        if ("limit: 0" in text or "429" in text or "resource_exhausted" in text
                or "quota" in text or "rate limit" in text):
            return "429"
        if "404" in text or "not_found" in text or "model not found" in text:
            return "404"
        if "400" in text or "422" in text or "invalid_argument" in text or "unsupported" in text:
            return "config"
    if (code in {408, 504} or isinstance(exc, TimeoutError)
            or "timeout" in text or "timed out" in text or "deadline_exceeded" in text
            or "deadline exceeded" in text):
        return "timeout"
    return "other"


def _seconds(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return round(value, 6)


def _contains_secret(text):
    if _SECRET.search(text):
        return True
    try:
        from core.config import API_KEYS
        for secret in API_KEYS.values():
            if isinstance(secret, str) and len(secret) >= 8 and secret in text:
                return True
    except Exception:
        return False
    return False


def safe_label(value, *, pattern=r"[A-Za-z0-9_.:-]{1,80}"):
    text = str(value or "")
    if not text or _contains_secret(text) or not re.fullmatch(pattern, text):
        return None if not text else "redacted"
    return text


def _scope(value):
    text = str(value or "")
    return text if text in _SCOPES else None


def _router_id(router):
    try:
        from core.production_metrics import router_identity
        identity = router_identity(router)
    except Exception:
        return None
    return identity if isinstance(identity, str) and _TOKEN.fullmatch(identity) else None


def _lock_for(router):
    with _LOCKS:
        lock = getattr(router, "_gemini_obs_lock", None)
        if lock is None:
            lock = threading.Lock()
            try:
                router._gemini_obs_lock = lock
            except Exception:
                return lock
        return lock


def _sanitize(key, value):
    if key in {"model", "key_label"}:
        return safe_label(value)
    if key == "error_scope":
        return _scope(value)
    if key in {"attempt_seconds", "wait_seconds", "router_wait_seconds", "stage_retry_wait_seconds"}:
        return _seconds(value)
    if key in {"request_id", "attempt", "round", "prior_failures"}:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        return value
    if key == "tts_authorized":
        return value if isinstance(value, bool) else None
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    text = str(value)
    if _contains_secret(text) or not _TOKEN.fullmatch(text):
        return "redacted"
    return text


def _append(router, record):
    if router is None:
        return
    lock = _lock_for(router)
    with lock:
        records = getattr(router, "_gemini_observations", None)
        if not isinstance(records, list):
            records = []
            router._gemini_observations = records
        dropped = getattr(router, "_gemini_observations_dropped", 0)
        if not isinstance(dropped, int):
            dropped = 0
        if len(records) >= RECORD_LIMIT:
            del records[0]
            dropped += 1
        records.append(record)
        router._gemini_observations_dropped = dropped


def _format(record):
    parts = ["📊 gemini_obs"]
    for key in _LOG_KEYS:
        if key not in record:
            continue
        value = record[key]
        if value is None:
            token = "none"
        elif isinstance(value, bool):
            token = "true" if value else "false"
        elif isinstance(value, float):
            token = f"{value:.6f}"
        else:
            token = str(value)
            if not _TOKEN.fullmatch(token):
                token = "redacted"
        parts.append(f"{key}={token}")
    return " ".join(parts)


def _emit(log, record):
    if not callable(log):
        return
    log(_format(record))


def observe(router, log, **fields):
    """Append one structured record and emit one log line. Never raises."""
    try:
        record = {key: _sanitize(key, value) for key, value in fields.items() if key in _FIELDS}
        record["sdk_internal_retries"] = SDK_INTERNAL_RETRIES
        if router is not None and "router_id" not in record:
            identity = _router_id(router)
            if identity:
                record["router_id"] = identity
        _append(router, record)
        _emit(log, record)
    except Exception:
        return None


def snapshot(router):
    """Copy stored observations. SDK-internal retry count stays unknown."""
    try:
        lock = _lock_for(router)
        with lock:
            raw = getattr(router, "_gemini_observations", []) or []
            records = [dict(item) for item in raw if isinstance(item, dict)]
            dropped = getattr(router, "_gemini_observations_dropped", 0)
        return {
            "status": "partial" if records else "empty",
            "records": records,
            "sdk_internal_retries": SDK_INTERNAL_RETRIES,
            "limit": RECORD_LIMIT,
            "dropped": dropped if isinstance(dropped, int) else 0,
            "scope": "router-visible attempts and explicit waits; SDK-internal retries are not exposed and are never inferred",
        }
    except Exception:
        return {"status": "unknown", "records": [], "sdk_internal_retries": SDK_INTERNAL_RETRIES, "dropped": None}


def _route_parts(info):
    text = str(info or "")
    key, separator, model = text.partition("+")
    if not separator:
        return None, safe_label(text) if text else None
    return safe_label(key), safe_label(model)


def observe_router_attempt(router, log, *, request_id, profile, model, key_label, attempt, round_no,
                           attempt_seconds, outcome, exc=None, scope=None):
    error_class = None
    error_type = None
    if outcome == "exception":
        error_class = classify_error(exc, scope)
        error_type = type(exc).__name__ if exc is not None else None
    elif outcome == "validation_failed" and exc is not None:
        error_type = type(exc).__name__
    observe(
        router, log, layer="router", event="attempt", request_id=request_id, profile=profile,
        model=model, key_label=key_label, attempt=attempt, round=round_no,
        attempt_seconds=attempt_seconds, outcome=outcome, error_class=error_class,
        error_scope=scope, error_type=error_type, router_wait_seconds=None,
        stage_retry_wait_seconds=None,
    )


def observe_router_wait(router, log, *, request_id, profile, wait_seconds, wait_reason, wait_pool, round_no):
    waited = _seconds(wait_seconds)
    observe(
        router, log, layer="router", event="wait", request_id=request_id, profile=profile,
        round=round_no, wait_seconds=waited, wait_reason=wait_reason, wait_pool=wait_pool,
        router_wait_seconds=waited, stage_retry_wait_seconds=None,
    )


def observe_router_result(router, log, *, request_id, profile, outcome, route, attempt, prior_failures,
                          model=None, key_label=None, attempt_seconds=None):
    observe(
        router, log, layer="router", event="request_result", request_id=request_id, profile=profile,
        outcome=outcome, route=route, model=model, key_label=key_label, attempt=attempt,
        attempt_seconds=attempt_seconds, prior_failures=prior_failures,
        router_wait_seconds=None, stage_retry_wait_seconds=None,
    )


def observe_generation_result(router, log, *, outcome, route, fallback_kind, info=None):
    key, model = _route_parts(info)
    observe(
        router, log, layer="router", event="generation_result", outcome=outcome, route=route,
        fallback_kind=fallback_kind, key_label=key, model=model,
        router_wait_seconds=None, stage_retry_wait_seconds=None,
    )


def _stage_name(label):
    text = str(label or "").casefold()
    if "forensic" in text or "video analizi" in text:
        return "forensic"
    return "stage"


def observe_stage_attempt(router, log, *, label, attempt, outcome, exc=None):
    observe(
        router, log, layer="stage_retry", event="attempt", stage=_stage_name(label),
        attempt=attempt, outcome=outcome,
        error_class=classify_error(exc) if outcome == "exception" else None,
        error_type=type(exc).__name__ if exc is not None and outcome == "exception" else None,
        router_wait_seconds=None, stage_retry_wait_seconds=None,
    )


def observe_stage_wait(router, log, *, label, attempt, wait_seconds):
    waited = _seconds(wait_seconds)
    observe(
        router, log, layer="stage_retry", event="wait", stage=_stage_name(label), attempt=attempt,
        wait_seconds=waited, wait_reason="stage_transient_retry",
        router_wait_seconds=None, stage_retry_wait_seconds=waited,
    )


def observe_stage_result(router, log, *, label, attempt, outcome, failure_kind=None):
    fields = {
        "layer": "stage_retry", "event": "result", "stage": _stage_name(label),
        "attempt": attempt, "outcome": outcome,
        "router_wait_seconds": None, "stage_retry_wait_seconds": None,
    }
    if failure_kind:
        fields["failure_kind"] = failure_kind
    observe(router, log, **fields)


def observe_agent(router, log, agent, call_kind, outcome, **extra):
    fields = {
        "layer": "agent", "event": "agent_result", "agent": agent, "call_kind": call_kind,
        "outcome": outcome, "router_wait_seconds": None, "stage_retry_wait_seconds": None,
    }
    for key in ("candidate_id", "skip_reason", "source", "tts_authorized", "error_type", "attempt"):
        if key in extra:
            fields[key] = extra[key]
    observe(router, log, **fields)
