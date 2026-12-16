"""Gemini retry observability. No live API calls; routing decisions stay unchanged."""
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

import pytest

os.environ.setdefault("GEMINI_API_KEY", "test-only-not-a-real-key")

import core.agentic as agentic
import core.pipeline as pipeline_mod
import core.router as router_mod
from core.candidate_selection import _recover, _selector
from core.gemini_observation import RECORD_LIMIT, classify_error, snapshot
from core.pipeline import _gecici_hatada_tekrar_dene
from core.router import SmartRouter


class _SunucuHatasi(Exception):
    def __init__(self, code, message=""):
        super().__init__(message or f"HTTP {code}")
        self.code = code
        self.message = message or f"HTTP {code}"


class _Response:
    def __init__(self, text='{"ok": true}'):
        self.text = text


class _Models:
    def __init__(self, behavior):
        self.behavior = behavior
        self.calls = []

    def generate_content(self, model, contents, config):
        self.calls.append((model, contents))
        action = self.behavior(model) if callable(self.behavior) else self.behavior.get(model, "boom")
        if action == "ok":
            return _Response()
        if action == "503":
            raise Exception("503 Service Unavailable")
        if action == "429":
            raise Exception("429 RESOURCE_EXHAUSTED quota exceeded")
        if action == "quota_day":
            raise Exception("429 RESOURCE_EXHAUSTED GenerateRequestsPerDayPerProjectPerModel-FreeTier")
        if action == "free_tier":
            raise Exception("limit: 0 for this model")
        if action == "timeout":
            raise TimeoutError("deadline exceeded (timed out)")
        if action == "504":
            raise _SunucuHatasi(504, "gateway timeout")
        if action == "404":
            raise Exception("404 not_found model not found")
        if action == "400":
            raise Exception("400 invalid_argument unsupported")
        if action == "503_misleading":
            raise _SunucuHatasi(503, "backend error: 400 workers model not found timeout")
        if action == "empty":
            return _Response("")
        raise Exception("boom")


def _router(keys, behavior):
    router = SmartRouter()
    router._ordered_api_items = lambda: [(mail, "raw-secret-value-not-a-label") for mail in keys]
    router.clients = {mail: SimpleNamespace(models=_Models(behavior)) for mail in keys}
    return router


def _events(router, event=None, layer=None):
    records = snapshot(router)["records"]
    return [
        item for item in records
        if (event is None or item.get("event") == event)
        and (layer is None or item.get("layer") == layer)
    ]


def _obs_lines(logs):
    return [line for line in logs if "gemini_obs" in str(line)]


def test_error_classes_stay_distinct_and_do_not_follow_misleading_body():
    router = SmartRouter()
    assert classify_error(Exception("503 Service Unavailable"), "unavailable") == "503"
    assert classify_error(Exception("429 RESOURCE_EXHAUSTED quota"), "quota") == "429"
    assert classify_error(Exception("perday"), "quota_day") == "429"
    assert classify_error(Exception("limit: 0"), "free_tier_yok") == "429"
    assert classify_error(TimeoutError("timed out"), "combo") == "timeout"
    assert classify_error(_SunucuHatasi(504), "combo") == "timeout"
    assert classify_error(Exception("404 not_found model not found"), "model_key") == "404"
    assert classify_error(Exception("400 invalid_argument"), "model_config") == "config"
    assert classify_error(Exception("boom"), "combo") == "other"
    misleading = _SunucuHatasi(503, "backend error: 400 workers model not found timeout")
    assert router._parse_hata(misleading)[0] == "unavailable"
    assert classify_error(misleading, "unavailable") == "503"

    logs = []
    client = _router(
        ["k0"],
        {
            "m503": "503", "m429": "429", "mday": "quota_day", "mfree": "free_tier",
            "mto": "timeout", "m504": "504", "m404": "404", "m400": "400",
            "m503body": "503_misleading", "mother": "boom",
        },
    )
    with patch.object(router_mod, "OVERLOAD_RETRY_ROUNDS", 0), patch.object(router_mod, "_sleep", lambda *_: None):
        with pytest.raises(Exception):
            client._make_request(
                ["m503", "m429", "mday", "mfree", "mto", "m504", "m404", "m400", "m503body", "mother"],
                "do-not-log-prompt", None, logs.append, require_text=True,
            )
    classes = [item["error_class"] for item in _events(client, "attempt")]
    assert classes == ["503", "429", "429", "429", "timeout", "timeout", "404", "config", "503", "other"]
    scopes = [item["error_scope"] for item in _events(client, "attempt")]
    assert scopes[2] == "quota_day"
    assert scopes[3] == "free_tier_yok"
    assert _events(client, "request_result")[-1]["outcome"] == "generation_failed"
    blob = json.dumps(snapshot(client)) + "\n".join(_obs_lines(logs))
    assert "do-not-log-prompt" not in blob
    assert "raw-secret-value-not-a-label" not in blob


def test_failed_key_then_next_route_is_fallback_succeeded():
    logs = []
    router = _router(["k0", "k1"], {"m-a": "503", "m-b": "ok"})
    router.clients = {
        "k0": SimpleNamespace(models=_Models({"m-a": "503", "m-b": "404"})),
        "k1": SimpleNamespace(models=_Models({"m-a": "ok", "m-b": "ok"})),
    }
    _, info = router._make_request(["m-a", "m-b"], "prompt-secret", None, logs.append, require_text=True)
    assert info == "k1+m-a"
    attempts = _events(router, "attempt")
    assert [(item["key_label"], item["model"], item["attempt"], item["outcome"], item["error_class"]) for item in attempts] == [
        ("k0", "m-a", 1, "exception", "503"),
        ("k1", "m-a", 2, "response", None),
    ]
    result = _events(router, "request_result")[-1]
    assert result["outcome"] == "fallback_succeeded"
    assert result["route"] == "alternative"
    assert result["prior_failures"] == 1
    assert result["request_id"] == attempts[0]["request_id"]
    assert not _events(router, "request_result", "router") or all(
        item["outcome"] != "generation_failed" for item in _events(router, "request_result")
    )
    line = _obs_lines(logs)[-1]
    assert "outcome=fallback_succeeded" in line
    assert "route=alternative" in line
    assert "sdk_internal_retries=unknown" in line
    assert "prompt-secret" not in line


def test_model_fallback_and_total_failure_are_separate_results():
    logs = []
    router = _router(["k0", "k1"], {"dead": "404", "good": "ok"})
    _, info = router._make_request(["dead", "good"], "x", None, logs.append, require_text=True)
    assert info.endswith("good")
    assert _events(router, "request_result")[-1]["outcome"] == "fallback_succeeded"
    assert router.clients["k1"].models.calls == []

    failed = _router(["k0", "k1"], {"m": "503"})
    fail_logs = []
    with patch.object(router_mod, "OVERLOAD_RETRY_ROUNDS", 0), patch.object(router_mod, "_sleep", lambda *_: None):
        with pytest.raises(Exception, match="503"):
            failed._make_request(["m"], "x", None, fail_logs.append, require_text=True)
    result = _events(failed, "request_result")[-1]
    assert result["outcome"] == "generation_failed"
    assert result["prior_failures"] == 2
    assert all(item["outcome"] != "fallback_succeeded" for item in _events(failed, "request_result"))
    assert "generation_failed" in _obs_lines(fail_logs)[-1]


def test_router_wait_is_not_mixed_with_stage_retry_wait():
    logs = []
    router = _router(["k0"], ["503", "ok"])

    class _Seq:
        def __init__(self):
            self.n = 0

        def generate_content(self, model, contents, config):
            self.n += 1
            if self.n == 1:
                raise Exception("503 Service Unavailable")
            return _Response()

    router.clients = {"k0": SimpleNamespace(models=_Seq())}
    sleeps = []
    with patch.object(router_mod, "_sleep", sleeps.append):
        _, info = router._make_request(["m"], "x", None, logs.append, require_text=True)
    assert info == "k0+m"
    assert sleeps == [router_mod.OVERLOAD_RETRY_WAITS[0]]
    waits = _events(router, "wait", "router")
    assert len(waits) == 1
    assert waits[0]["wait_seconds"] == router_mod.OVERLOAD_RETRY_WAITS[0]
    assert waits[0]["wait_reason"] == "overload_full_tour"
    assert waits[0]["router_wait_seconds"] == router_mod.OVERLOAD_RETRY_WAITS[0]
    assert waits[0]["stage_retry_wait_seconds"] is None
    assert "wait_seconds=" in _obs_lines(logs)[0] or any("wait_reason=overload_full_tour" in line for line in _obs_lines(logs))

    stage_sleeps = []
    calls = {"n": 0}

    def islev():
        calls["n"] += 1
        if calls["n"] == 1:
            raise _SunucuHatasi(503)
        return "analiz"

    with patch.object(pipeline_mod, "_sleep", stage_sleeps.append):
        assert _gecici_hatada_tekrar_dene(
            islev, logs.append, "Forensic video analizi", router=router, bekleme_saniye=60,
        ) == "analiz"
    assert stage_sleeps == [60]
    stage_waits = _events(router, "wait", "stage_retry")
    assert len(stage_waits) == 1
    assert stage_waits[0]["wait_seconds"] == 60
    assert stage_waits[0]["wait_reason"] == "stage_transient_retry"
    assert stage_waits[0]["stage_retry_wait_seconds"] == 60
    assert stage_waits[0]["router_wait_seconds"] is None
    assert _events(router, "result", "stage_retry")[-1]["outcome"] == "fallback_succeeded"
    router_wait = sum(item["router_wait_seconds"] or 0 for item in snapshot(router)["records"])
    stage_wait = sum(item["stage_retry_wait_seconds"] or 0 for item in snapshot(router)["records"])
    assert router_wait == router_mod.OVERLOAD_RETRY_WAITS[0]
    assert stage_wait == 60
    assert router_wait != stage_wait


def test_stage_retry_failure_is_generation_failed_without_adding_a_wait():
    sleeps = []
    router = SmartRouter()
    with patch.object(pipeline_mod, "_sleep", sleeps.append):
        with pytest.raises(_SunucuHatasi):
            _gecici_hatada_tekrar_dene(
                lambda: (_ for _ in ()).throw(_SunucuHatasi(400)),
                lambda *_: None, "Forensic video analizi", router=router,
            )
    assert sleeps == []
    result = _events(router, "result", "stage_retry")[-1]
    assert result["outcome"] == "generation_failed"
    assert result["failure_kind"] == "permanent"
    assert _events(router, "wait", "stage_retry") == []

    exhausted = SmartRouter()
    with patch.object(pipeline_mod, "_sleep", sleeps.append):
        with pytest.raises(_SunucuHatasi):
            _gecici_hatada_tekrar_dene(
                lambda: (_ for _ in ()).throw(_SunucuHatasi(503)),
                lambda *_: None, "Forensic video analizi",
                ek_deneme=1, bekleme_saniye=60, toplam_sinir_saniye=1000, router=exhausted,
            )
    assert sleeps == [60]
    assert _events(exhausted, "result")[-1]["outcome"] == "generation_failed"
    assert _events(exhausted, "result")[-1]["failure_kind"] == "exhausted"
    assert _events(exhausted, "wait")[-1]["stage_retry_wait_seconds"] == 60
    assert _events(exhausted, "wait")[-1]["router_wait_seconds"] is None


def test_parallel_requests_keep_request_identity_and_do_not_leak():
    router = SmartRouter()
    router._ordered_api_items = lambda: [("k0", "AIzaSyPARALLELSECRET1234567890")]
    barrier = threading.Barrier(2)

    class _Models:
        def generate_content(self, model, contents, config):
            barrier.wait(timeout=5)
            if model == "model-fail":
                raise Exception("503 Service Unavailable")
            return _Response()

    router.clients = {"k0": SimpleNamespace(models=_Models())}
    errors = []

    def fail():
        try:
            router._make_request(
                ["model-fail"], "PROMPT_FAIL_DO_NOT_LOG", None, lambda *_: None,
                require_text=True, profil="metin",
            )
        except Exception as exc:
            errors.append(exc)

    def ok():
        return router._make_request(
            ["model-ok"], "PROMPT_OK_DO_NOT_LOG", None, lambda *_: None,
            require_text=True, profil="uzun_metin",
        )

    with patch.object(router_mod, "OVERLOAD_RETRY_ROUNDS", 0):
        with ThreadPoolExecutor(max_workers=2) as pool:
            failed = pool.submit(fail)
            succeeded = pool.submit(ok)
            failed.result(timeout=5)
            _, info = succeeded.result(timeout=5)
    assert errors and "503" in str(errors[0])
    assert info == "k0+model-ok"
    grouped = {}
    for item in snapshot(router)["records"]:
        grouped.setdefault(item["request_id"], []).append(item)
    assert len(grouped) == 2
    seen = set()
    for records in grouped.values():
        attempts = [item for item in records if item["event"] == "attempt"]
        assert attempts
        assert [item["attempt"] for item in attempts] == list(range(1, len(attempts) + 1))
        models = {item["model"] for item in attempts}
        profiles = {item["profile"] for item in records if item.get("profile")}
        assert len(models) == 1 and len(profiles) == 1
        seen.add((next(iter(models)), next(iter(profiles))))
        assert records[0]["router_id"]
        assert all(item.get("router_id") == records[0]["router_id"] for item in records)
    assert seen == {("model-fail", "metin"), ("model-ok", "uzun_metin")}
    blob = json.dumps(snapshot(router))
    assert "PROMPT_FAIL_DO_NOT_LOG" not in blob
    assert "PROMPT_OK_DO_NOT_LOG" not in blob
    assert "AIzaSyPARALLELSECRET1234567890" not in blob
    assert snapshot(router)["sdk_internal_retries"] == "unknown"
    assert all(item["sdk_internal_retries"] == "unknown" for item in snapshot(router)["records"])
    assert router.usage_snapshot()["sdk_internal_retries"] is None


def test_sdk_retry_setting_is_unchanged_and_unknown_is_not_inferred():
    captured = []

    class _Client:
        def __init__(self, api_key=None, http_options=None):
            captured.append(http_options)

    with patch.object(router_mod.genai, "Client", _Client):
        SmartRouter()
    assert captured
    assert captured[0].retry_options.attempts == router_mod.SDK_RETRY_ATTEMPTS
    router = _router(["k0"], {"m": "ok"})
    router._make_request(["m"], "x", None, lambda *_: None, require_text=True)
    assert snapshot(router)["sdk_internal_retries"] == "unknown"
    assert snapshot(router)["sdk_internal_retries"] != router_mod.SDK_RETRY_ATTEMPTS
    assert _events(router, "request_result")[-1]["outcome"] == "succeeded"
    assert _events(router, "request_result")[-1]["route"] == "primary"


def test_observation_failure_does_not_change_generation():
    router = _router(["k0"], {"m": "ok", "bad": "503"})
    logs = []

    def log(message):
        if "gemini_obs" in str(message):
            raise RuntimeError("observer log down")
        logs.append(message)

    with patch("core.gemini_observation._append", side_effect=RuntimeError("store down")):
        _, info = router._make_request(["m"], "x", None, log, require_text=True)
        assert info == "k0+m"
        assert any("API REQUEST" in line for line in logs)
        with patch.object(router_mod, "OVERLOAD_RETRY_ROUNDS", 0):
            with pytest.raises(Exception, match="503") as caught:
                router._make_request(["bad"], "x", None, log, require_text=True)
        assert "store down" not in str(caught.value)
        assert "observer log down" not in str(caught.value)

    stage_router = SmartRouter()
    with patch("core.gemini_observation.observe", side_effect=RuntimeError("obs")):
        assert _gecici_hatada_tekrar_dene(lambda: "ok", lambda *_: None, "Forensic video analizi", router=stage_router) == "ok"
        with pytest.raises(_SunucuHatasi):
            _gecici_hatada_tekrar_dene(
                lambda: (_ for _ in ()).throw(_SunucuHatasi(503)),
                lambda *_: None, "Forensic video analizi", ek_deneme=0, router=stage_router,
            )


def test_search_fallback_success_and_failure_are_explicit(monkeypatch):
    router = SmartRouter()
    calls = []

    def fake_make(models, contents, config, log, **kwargs):
        calls.append(list(models))
        if len(calls) == 1:
            raise RuntimeError("503 Service Unavailable")
        return _Response('{"ok": true}'), "GEMINI_API_KEY+fallback-model"

    monkeypatch.setattr(router, "_make_request", fake_make)
    parsed, info = router.metin_uret("icerik", "prompt", {"type": "object", "additionalProperties": True}, lambda *_: None)
    assert parsed == {"ok": True}
    assert info.endswith("fallback-model")
    assert len(calls) == 2
    result = _events(router, "generation_result")[-1]
    assert result["outcome"] == "fallback_succeeded"
    assert result["route"] == "alternative"
    assert result["fallback_kind"] == "fact_lock"
    assert result["model"] == "fallback-model"
    assert "prompt" not in json.dumps(result)

    failed = SmartRouter()

    def always_fail(*_args, **_kwargs):
        raise RuntimeError("503 Service Unavailable")

    monkeypatch.setattr(failed, "_make_request", always_fail)
    with pytest.raises(RuntimeError, match="503"):
        failed.metin_uret("icerik", "prompt", {"type": "object"}, lambda *_: None)
    assert _events(failed, "generation_result")[-1]["outcome"] == "generation_failed"
    assert _events(failed, "generation_result")[-1]["fallback_kind"] == "fact_lock"


def test_agent_outcomes_stay_distinct_without_new_calls():
    skipped = SimpleNamespace(yakin_zamanda_asiri_yuk_var_mi=lambda: True)
    with patch.object(agentic._cfg, "ISTEGE_BAGLI_ASIRI_YUK_ATLA", True):
        result = agentic._critic_kontrolu(skipped, {}, {}, lambda *_: None, "", 0)
    assert result == {"status": "skipped", "reason": "overload_skip", "evaluations": 0}
    assert _events(skipped, "agent_result")[-1]["outcome"] == "overload_skip"
    assert _events(skipped, "agent_result")[-1]["call_kind"] == "skipped"

    errored = SimpleNamespace()
    with patch.object(agentic, "_critic_calistir", side_effect=TimeoutError("critic down")):
        unverified = agentic._critic_kontrolu(errored, {}, {}, lambda *_: None, "", 1)
    assert unverified["reason"] == "api_error"
    assert _events(errored, "agent_result")[-1]["outcome"] == "api_error"
    assert _events(errored, "agent_result")[-1]["call_kind"] == "called"

    approved = SimpleNamespace()
    payload = {
        "score": 8, "approved": True, "feedback": "",
        "dimensions": {
            name: {"score": 8, "reason": "boyut yeterli."}
            for name in ("hook", "curiosity_arc", "dialogue_reciprocity", "rhythm", "payoff")
        },
    }
    with patch.object(agentic, "_critic_calistir", return_value=(payload, "critic-model")):
        decision = agentic._critic_kontrolu(approved, {}, {}, lambda *_: None, "", 1)
    assert decision["status"] == "approved"
    assert _events(approved, "agent_result")[-1]["outcome"] == "valid_response"
    assert _events(approved, "agent_result")[-1]["call_kind"] == "called"

    writer = SimpleNamespace(metin_uret=lambda *_a, **_k: (_ for _ in ()).throw(TimeoutError("writer")))
    with pytest.raises(TimeoutError):
        agentic._script_writer_calistir(writer, {}, {}, {}, {}, {}, 30, lambda *_: None)
    assert _events(writer)[-1]["agent"] == "writer"
    assert _events(writer)[-1]["outcome"] == "api_error"
    assert _events(writer)[-1]["call_kind"] == "called"

    writer_ok = SimpleNamespace(metin_uret=lambda *_a, **_k: ({"segments": [{"text": "Bir."}]}, "writer-model"))
    assert agentic._script_writer_calistir(writer_ok, {}, {}, {}, {}, {}, 30, lambda *_: None)[1] == "writer-model"
    assert _events(writer_ok)[-1]["outcome"] == "valid_response"

    calls = []

    class _SelectorRouter:
        def metin_uret(self, *_args, **_kwargs):
            calls.append(1)
            raise TimeoutError("selector")

    finalist = {
        "id": "SOLO-1-1", "mode": "SOLO_FEMALE", "format": "SOLO",
        "script": {"segments": [{"speaker": "female", "text": "Bir olay goruluyor."}], "yorum_tetikleyici_soru": ""},
        "critic": {"score": 8},
    }
    metrics = {}
    selector = _SelectorRouter()
    chosen = _selector(selector, [finalist], {}, {}, lambda *_: None, metrics)
    assert chosen["source"] == "deterministic_fallback"
    assert chosen["winner_id"] == "SOLO-1-1"
    assert calls == [1, 1]
    assert metrics["selector_calls"] == 2
    assert metrics["selector_retries"] == 1
    assert [item["outcome"] for item in _events(selector) if item["agent"] == "selector"] == [
        "api_error", "api_error", "deterministic_fallback",
    ]
    assert _events(selector)[-1]["call_kind"] == "deterministic"

    class _RecoveryRouter:
        def metin_uret(self, *_args, **_kwargs):
            raise TimeoutError("recovery")

    recovery = _RecoveryRouter()
    metrics = {}
    recovered = _recover(
        recovery,
        [{"id": "DUO-1-1", "mode": "DUO", "script": {"segments": [{"text": "x"}]}, "approved": False}],
        {}, {}, lambda *_: None, metrics,
    )
    assert recovered["source"] == "deterministic_diagnostic"
    assert recovered["winner_id"] == ""
    assert metrics["recovery_calls"] == 2
    assert metrics["recovery_retries"] == 1
    assert _events(recovery)[-1]["tts_authorized"] is False
    assert _events(recovery)[-1]["outcome"] == "deterministic_fallback"
    assert _events(recovery)[-1]["source"] == "deterministic_diagnostic"


def test_observation_buffer_drop_does_not_raise():
    router = SimpleNamespace()
    from core.gemini_observation import observe
    for index in range(RECORD_LIMIT + 3):
        observe(router, None, layer="router", event="attempt", attempt=index, outcome="response")
    snap = snapshot(router)
    assert len(snap["records"]) == RECORD_LIMIT
    assert snap["dropped"] == 3
    assert snap["records"][0]["attempt"] == 3
    assert snap["sdk_internal_retries"] == "unknown"
