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
