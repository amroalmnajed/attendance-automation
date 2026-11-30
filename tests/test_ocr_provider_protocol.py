"""T14 — OcrProvider protocol + FreeAIProvider + FreeAI-to-Gemini fallback.

Mocks requests.post and the Gemini structuring helper so no API keys are
needed to run the tests.
"""
from __future__ import annotations

import json
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from attendance.ocr import (
    FreeAIProvider,
    GeminiProvider,
    MockProvider,
    OcrProvider,
    OcrRow,
    OcrUnavailableError,
    _build_config,
    build_gemini_provider,
    build_provider,
    _gemini_structure_ocr_text,
)


# ─── 1. Protocol conformance ──────────────────────────────────────────────────

def test_gemini_provider_satisfies_protocol():
    """GeminiProvider must satisfy the OcrProvider runtime-checkable Protocol."""
    assert isinstance(GeminiProvider(), OcrProvider)


def test_mock_provider_satisfies_protocol():
    """MockProvider must satisfy the OcrProvider runtime-checkable Protocol."""
    assert isinstance(MockProvider(), OcrProvider)


def test_freeai_provider_satisfies_protocol():
    """FreeAIProvider must satisfy the OcrProvider runtime-checkable Protocol."""
    assert isinstance(FreeAIProvider(), OcrProvider)


def test_plain_duck_satisfies_protocol():
    """Any class with a matching read() signature satisfies the protocol structurally."""
    class MyProvider:
        def read(self, image_bytes, roster=None):
            return []

    assert isinstance(MyProvider(), OcrProvider)


# ─── 2. build_provider factory ───────────────────────────────────────────────

def test_build_provider_freeai():
    p = build_provider({"provider": "freeai"})
    assert isinstance(p, FreeAIProvider)


def test_build_provider_freeai_default():
    """Default provider (no key) should be freeai."""
    p = build_provider({})
    assert isinstance(p, FreeAIProvider)


def test_build_provider_gemini():
    p = build_provider({"provider": "gemini"})
    assert isinstance(p, GeminiProvider)


def test_build_provider_mock():
    p = build_provider({"provider": "mock"})
    assert isinstance(p, MockProvider)


def test_build_provider_unknown_raises():
    with pytest.raises(ValueError, match="Unknown OCR provider"):
        build_provider({"provider": "bogus"})


# ─── 3. FreeAIProvider ──────────────────────────────────────────────────────

def _make_requests_response(text: str = "", json_data: dict | None = None, status_code: int = 200):
    """Build a minimal requests.Response-like object."""
    resp = MagicMock()
    resp.ok = 200 <= status_code < 300
    resp.status_code = status_code
    resp.text = text
    if json_data is not None:
        resp.json.return_value = json_data
    else:
        resp.json.side_effect = ValueError("not json")
    return resp


_SAMPLE_ROWS = [
    OcrRow(raw_name="Ahmed Hassan", status_mark="P", confidence=0.95, row_index=1,
           bounding_box=None),
    OcrRow(raw_name="Sara Mohamed", status_mark=None, confidence=0.90, row_index=2,
           bounding_box=None),
]


def test_freeai_read_returns_ocr_rows(monkeypatch):
    """FreeAIProvider.read should return OcrRow objects via the two-stage pipeline."""
    monkeypatch.setenv("FREEAI_API_KEY", "test-key-123")

    fake_resp = _make_requests_response(text="Ahmed Hassan P\nSara Mohamed")
    monkeypatch.setattr("attendance.ocr._requests.post", lambda *a, **kw: fake_resp)
    monkeypatch.setattr("attendance.ocr._gemini_structure_ocr_text", lambda *a, **kw: _SAMPLE_ROWS)

    p = FreeAIProvider()
    rows = p.read(b"\xff\xd8\xff")  # fake JPEG bytes

    assert len(rows) == 2
    assert all(isinstance(r, OcrRow) for r in rows)
    assert rows[0].raw_name == "Ahmed Hassan"
    assert rows[0].status_mark == "P"
    assert 0.0 <= rows[0].confidence <= 1.0


def test_freeai_read_uses_json_body_text(monkeypatch):
    """When /v1/ocr/ returns JSON with a 'text' key, that text is used for structuring."""
    monkeypatch.setenv("FREEAI_API_KEY", "test-key-123")

    captured = {}
    def _fake_structure(raw_text, roster, **kw):
        captured["raw_text"] = raw_text
        return _SAMPLE_ROWS

    fake_resp = _make_requests_response(
        json_data={"text": "Mohamed Ali\nSara Ahmed"},
        status_code=200,
    )
    monkeypatch.setattr("attendance.ocr._requests.post", lambda *a, **kw: fake_resp)
    monkeypatch.setattr("attendance.ocr._gemini_structure_ocr_text", _fake_structure)

    FreeAIProvider().read(b"\xff\xd8\xff")
    assert captured["raw_text"] == "Mohamed Ali\nSara Ahmed"


def test_freeai_token_limit_429_raises_unavailable(monkeypatch):
    """HTTP 429 from free.ai must raise OcrUnavailableError (token limit)."""
    monkeypatch.setenv("FREEAI_API_KEY", "test-key-123")

    fake_resp = _make_requests_response(status_code=429, text="rate limit exceeded, token quota exhausted")

    def _fake_post(*a, **kw):
        err = Exception("Error code: 429 — rate limit exceeded, token quota exhausted")
        err.status_code = 429  # type: ignore[attr-defined]
        raise err

    monkeypatch.setattr("attendance.ocr._requests.post", _fake_post)

    with pytest.raises(OcrUnavailableError, match="token limit"):
        FreeAIProvider(max_attempts=1).read(b"\xff\xd8\xff")


def test_freeai_token_limit_402_raises_unavailable(monkeypatch):
    """HTTP 402 (free.ai quota exhausted) must raise OcrUnavailableError immediately."""
    monkeypatch.setenv("FREEAI_API_KEY", "test-key-123")

    def _fake_post(*a, **kw):
        err = Exception("Error code: 402 — daily token pool exhausted")
        err.status_code = 402  # type: ignore[attr-defined]
        raise err

    monkeypatch.setattr("attendance.ocr._requests.post", _fake_post)

    with pytest.raises(OcrUnavailableError, match="token limit"):
        FreeAIProvider(max_attempts=1).read(b"\xff\xd8\xff")


def test_freeai_empty_response_raises_unavailable(monkeypatch):
    """Empty response body from free.ai must raise OcrUnavailableError."""
    monkeypatch.setenv("FREEAI_API_KEY", "test-key-123")

    fake_resp = _make_requests_response(text="", status_code=200)
    monkeypatch.setattr("attendance.ocr._requests.post", lambda *a, **kw: fake_resp)

    with pytest.raises(OcrUnavailableError, match="empty response"):
        FreeAIProvider().read(b"\xff\xd8\xff")


def test_freeai_non_quota_error_raises_unavailable(monkeypatch):
    """A non-quota API error (e.g. 500) must raise OcrUnavailableError, not propagate raw."""
    monkeypatch.setenv("FREEAI_API_KEY", "test-key-123")

    def _fake_post(*a, **kw):
        err = Exception("Error code: 500 — internal server error")
        err.status_code = 500  # type: ignore[attr-defined]
        raise err

    monkeypatch.setattr("attendance.ocr._requests.post", _fake_post)

    with pytest.raises(OcrUnavailableError, match="Free.ai OCR failed"):
        FreeAIProvider(max_attempts=1).read(b"\xff\xd8\xff")


# ─── 4. FreeAI → Gemini image workflow fallback ────────────────────────────────────

def test_image_workflow_fallback_to_gemini_when_freeai_raises(monkeypatch):
    """When FreeAI raises OcrUnavailableError and fallback_to_gemini=True,
    _read_sheet should retry with GeminiProvider and return its rows."""
    from attendance import image_workflow

    fallback_rows = [OcrRow(raw_name="Fallback", status_mark=None, confidence=0.6, row_index=1)]

    class _FreeAIFailProvider:
        def read(self, image_bytes, roster=None):
            raise OcrUnavailableError("FreeAI token limit")

    class _GeminiOkProvider:
        def read(self, image_bytes, roster=None):
            return fallback_rows

    # Patch GeminiProvider constructor in ocr module scope
    monkeypatch.setattr(
        "attendance.ocr.GeminiProvider",
        lambda **kw: _GeminiOkProvider(),
    )

    ocr_cfg = {
        "passes": 1,
        "retry_preprocessing": False,
        "min_confidence": 0.75,
        "fallback_to_gemini": True,
    }

    rows = image_workflow._read_sheet(
        image_bytes=b"img",
        provider=_FreeAIFailProvider(),
        roster_names=None,
        ocr_cfg=ocr_cfg,
        min_conf=0.75,
        upload_id="u_fallback",
        raw_bytes=b"raw",
        preprocess_cfg={},
    )
    assert rows == fallback_rows


def test_image_workflow_no_fallback_when_flag_is_false(monkeypatch):
    """When fallback_to_gemini=False, OcrUnavailableError must propagate."""
    from attendance import image_workflow

    class _FreeAIFailProvider:
        def read(self, image_bytes, roster=None):
            raise OcrUnavailableError("FreeAI down")

    ocr_cfg = {
        "passes": 1,
        "retry_preprocessing": False,
        "min_confidence": 0.75,
        "fallback_to_gemini": False,
    }

    with pytest.raises(OcrUnavailableError):
        image_workflow._read_sheet(
            image_bytes=b"img",
            provider=_FreeAIFailProvider(),
            roster_names=None,
            ocr_cfg=ocr_cfg,
            min_conf=0.75,
            upload_id="u_no_fallback",
            raw_bytes=b"raw",
            preprocess_cfg={},
        )


# ─── 5. Gemini config-driven options, fallbacks, usage metadata ───────────────

def test_build_config_omits_temperature_when_none_and_passes_options():
    """temperature=None omits 'temperature' from GenerateContentConfig kwargs; set options convert to SDK enums."""
    from google.genai import types as gtypes

    captured_calls = []

    def _fake_gcc(**kwargs):
        captured_calls.append(kwargs)
        return SimpleNamespace(**kwargs)

    fake_gtypes = SimpleNamespace(
        GenerateContentConfig=_fake_gcc,
        MediaResolution=gtypes.MediaResolution,
        ThinkingConfig=gtypes.ThinkingConfig,
        ThinkingLevel=gtypes.ThinkingLevel,
    )

    _build_config(fake_gtypes, structured=True, temperature=None, media_resolution="high", thinking_level="low")
    _build_config(fake_gtypes, structured=False, temperature=0.0)

    assert "temperature" not in captured_calls[0]
    assert captured_calls[0]["media_resolution"] == gtypes.MediaResolution.MEDIA_RESOLUTION_HIGH
    assert isinstance(captured_calls[0]["thinking_config"], gtypes.ThinkingConfig)
    assert captured_calls[0]["thinking_config"].thinking_level == gtypes.ThinkingLevel.LOW
    assert captured_calls[0]["response_mime_type"] == "application/json"

    assert captured_calls[1]["temperature"] == 0.0
    assert "media_resolution" not in captured_calls[1]
    assert "thinking_config" not in captured_calls[1]
    assert "response_mime_type" not in captured_calls[1]


def test_build_config_unsupported_sdk_features_warn_and_continue(monkeypatch):
    """Older google-genai without media_resolution / ThinkingConfig warns cleanly and still builds config."""
    warnings_logged = []
    monkeypatch.setattr(
        "attendance.ocr.log.warning",
        lambda event, **kw: warnings_logged.append((event, kw)),
    )

    class _LegacyGenerateContentConfig:
        model_fields = {"max_output_tokens": None, "temperature": None}

        def __init__(self, **kwargs):
            self.kwargs = kwargs

    legacy_gtypes = SimpleNamespace(GenerateContentConfig=_LegacyGenerateContentConfig)
    cfg = _build_config(
        legacy_gtypes,
        structured=False,
        temperature=None,
        media_resolution="medium",
        thinking_level="minimal",
    )
    assert "media_resolution" not in cfg.kwargs
    assert "thinking_config" not in cfg.kwargs
    assert "temperature" not in cfg.kwargs
    events = [ev for ev, _ in warnings_logged]
    assert events.count("gemini_feature_unsupported") == 2


def test_gemini_provider_fallback_order_and_usage_metadata():
    """Fallback list order is honored on 429, 503, 404, and empty replies; last_usage captures tokens."""
    called_models = []
    valid_payload = json.dumps([
        {"raw_name": "Youssef Adel", "status_mark": "P", "confidence": 0.94, "row_index": 1}
    ])

    class _StatusErr(Exception):
        def __init__(self, msg: str, status_code: int):
            super().__init__(msg)
            self.status_code = status_code

    def _fake_generate_content(*, model, contents, config):
        called_models.append(model)
        if model == "m-primary-429":
            raise _StatusErr("429 RESOURCE_EXHAUSTED", 429)
        if model == "m-fb-503":
            raise _StatusErr("503 UNAVAILABLE", 503)
        if model == "m-fb-404":
            raise _StatusErr("404 NOT_FOUND", 404)
        if model == "m-fb-empty":
            return SimpleNamespace(text="", usage_metadata=None)
        return SimpleNamespace(
            text=valid_payload,
            usage_metadata=SimpleNamespace(
                prompt_token_count=1200,
                candidates_token_count=350,
                thoughts_token_count=45,
                total_token_count=1595,
            ),
        )

    provider = GeminiProvider(
        model="m-primary-429",
        fallback_models=["m-fb-503", "m-fb-404", "m-fb-empty", "m-fb-winner"],
        max_attempts=1,
        base_s=0.0,
        cap_s=0.0,
    )
    provider._client = SimpleNamespace(
        models=SimpleNamespace(generate_content=_fake_generate_content)
    )

    rows = provider.read(b"\xff\xd8\xff\xe0test")
    assert len(rows) == 1
    assert rows[0].raw_name == "Youssef Adel"
    assert called_models == ["m-primary-429", "m-fb-503", "m-fb-404", "m-fb-empty", "m-fb-winner"]
    assert provider.last_usage == {
        "model": "m-fb-winner",
        "prompt_tokens": 1200,
        "output_tokens": 350,
        "thoughts_tokens": 45,
        "total_tokens": 1595,
        "fallbacks": 4,
        "calls": 5,
    }


def test_build_gemini_provider_shared_settings_and_deprecated_alias(monkeypatch):
    """build_gemini_provider shares gemini settings across primary, fallback, and workflow second pass."""
    from attendance import image_workflow

    warnings_logged = []
    monkeypatch.setattr(
        "attendance.ocr.log.warning",
        lambda event, **kw: warnings_logged.append((event, kw)),
    )

    cfg = {
        "provider": "gemini",
        "model": "gemini-3.8-flash",
        "min_confidence": 0.8,
        "gemini": {
            "temperature": None,
            "media_resolution": "medium",
            "thinking_level": "minimal",
            "fallback_models": ["gemini-3.8-flash", "gemini-3.5-flash-lite"],
        },
        "gemini_fallback_model": "gemini-legacy-fb",
    }

    primary = build_provider(cfg)
    assert isinstance(primary, GeminiProvider)
    assert primary.model_name == "gemini-3.8-flash"
    assert primary.temperature is None
    assert primary.media_resolution == "medium"
    assert primary.thinking_level == "minimal"
    assert primary.fallback_models == ["gemini-3.8-flash", "gemini-3.5-flash-lite"]

    fb = build_gemini_provider(cfg, for_fallback=True)
    assert fb.model_name == "gemini-legacy-fb"
    assert fb.temperature is None
    assert fb.media_resolution == "medium"
    assert fb.thinking_level == "minimal"
    assert any(ev == "deprecated_ocr_config_key" for ev, _ in warnings_logged)

    # Workflow fallback & second pass inherit the same gemini settings block
    seen_providers = []

    class _FreeAIFail:
        def read(self, image_bytes, roster=None):
            raise OcrUnavailableError("down")

    class _FakeSecondPassProvider:
        def __init__(self, p: GeminiProvider):
            seen_providers.append(p)

        def read(self, image_bytes, roster=None):
            return [
                OcrRow(raw_name="Low Conf", status_mark="P", confidence=0.4, row_index=1)
            ]

    monkeypatch.setattr("attendance.ocr.GeminiProvider", lambda **kw: _FakeSecondPassProvider(SimpleNamespace(**kw)))
    wf_cfg = {
        "passes": 2,
        "second_pass": {"mode": "low_confidence", "provider": "gemini", "model": "gemini-3.8-flash"},
        "min_confidence": 0.75,
        "retry_preprocessing": False,
        "fallback_to_gemini": True,
        "gemini": {
            "temperature": None,
            "media_resolution": "low",
            "thinking_level": "low",
            "fallback_models": ["gemini-3.8-flash"],
        },
    }
    rows = image_workflow._read_sheet(
        image_bytes=b"img",
        provider=_FreeAIFail(),
        roster_names=["Low Conf"],
        ocr_cfg=wf_cfg,
        min_conf=0.75,
        upload_id="u_shared",
        raw_bytes=b"raw",
        preprocess_cfg={},
    )
    assert len(rows) == 1
    assert len(seen_providers) == 2  # 1 fallback + 1 second pass
    for p_args in seen_providers:
        assert p_args.temperature is None
        assert p_args.media_resolution == "low"
        assert p_args.thinking_level == "low"
        assert p_args.fallback_models == ["gemini-3.8-flash"]


def test_freeai_provider_sends_model_and_forwards_gemini_settings(monkeypatch):
    """FreeAIProvider must send data={'model': ...} to /v1/ocr/ and forward stage-2 Gemini config."""
    monkeypatch.setenv("FREEAI_API_KEY", "test-key-123")
    post_calls = []
    stage2_calls = []

    def _fake_post(*args, **kwargs):
        post_calls.append(kwargs)
        return _make_requests_response(text="Ahmed Hassan P", status_code=200)

    def _fake_structure(raw_text, roster, **kwargs):
        stage2_calls.append((raw_text, roster, kwargs))
        return _SAMPLE_ROWS

    monkeypatch.setattr("attendance.ocr._requests.post", _fake_post)
    monkeypatch.setattr("attendance.ocr._gemini_structure_ocr_text", _fake_structure)

    provider = build_provider({
        "provider": "freeai",
        "model": "got-ocr2",
        "gemini": {
            "model": "gemini-3.8-flash",
            "temperature": None,
            "thinking_level": "low",
        },
    })
    assert isinstance(provider, FreeAIProvider)
    rows = provider.read(b"\xff\xd8\xff", roster=["Ahmed Hassan"])

    assert rows == _SAMPLE_ROWS
    assert post_calls[0]["data"] == {"model": "got-ocr2"}
    assert stage2_calls[0][2]["model"] == "gemini-3.8-flash"
    assert stage2_calls[0][2]["temperature"] is None
    assert stage2_calls[0][2]["thinking_level"] == "low"
