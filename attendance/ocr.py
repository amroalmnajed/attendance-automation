"""attendance/ocr.py — OCR provider interface + FreeAI / Gemini implementations.

The OcrProvider Protocol lets you swap providers via one config line.
Both FreeAIProvider and GeminiProvider satisfy it; any object with a
compatible ``read`` method also satisfies it structurally (no inheritance
required).

FreeAIProvider uses the free.ai GOT-OCR 2.0 dedicated OCR endpoint
(POST /v1/ocr/), which is optimised for Arabic handwriting and returns
plain text.  That text is then structured into OcrRows by a text-only
Gemini call (no image, so cheaper than a full Gemini image read).

GeminiProvider sends the preprocessed image directly to Gemini with a
strict JSON-schema prompt and returns structured OcrRows in one call.

Both return:
  [{raw_name: str, status_mark: str | null, confidence: float}]
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Optional, Protocol, runtime_checkable

import requests as _requests


from attendance import health
from attendance._net import http_status, is_transient, retry_call
from attendance.ocr_corrections import correct_ocr_text
from core.logger import get_logger

log = get_logger("ocr")


class OcrUnavailableError(RuntimeError):
    """Provider could not produce a usable response (quota, outage, timeout, empty reply)."""


# ─── Data model ───────────────────────────────────────────────────────────────

@dataclass
class OcrRow:
    raw_name: str            # As seen on paper (English)
    status_mark: Optional[str]  # Raw mark string or None if blank/unreadable
    confidence: float        # Provider-reported confidence [0, 1]
    row_index: int           # 1-based row index on the paper sheet
    bounding_box: Optional[list[float]] = None # [ymin, xmin, ymax, xmax] normalized 0.0-1.0
    matched_roster_name: Optional[str] = None  # Model's own best guess at the roster match,
                                                # when the roster was given to it (see `roster=`).
                                                # None when roster-aware mode is off/unavailable.
    source_image: Optional[str] = None          # Which photo this row came from (multi-photo uploads).
    photo_index: Optional[int] = None           # 1-based photo number within the upload.
    conflict_marks: Optional[list[str]] = None  # Set when the same name had different marks on 2+ photos.


# ─── Abstract interface ───────────────────────────────────────────────────────

@runtime_checkable
class OcrProvider(Protocol):
    """Structural protocol for OCR providers.

    Any class with a compatible ``read`` method satisfies this protocol
    without needing to subclass it.  Both ``FreeAIProvider`` and
    ``GeminiProvider`` implement it.

    Parameters passed to ``read``:
        image_bytes  – raw bytes of the preprocessed attendance-sheet photo.
        roster       – optional list of canonical student names for the course.
                       Providers may use it to constrain or verify matches.

    Returns a list of :class:`OcrRow` (one per student line found on the sheet).
    Raises :exc:`OcrUnavailableError` when the provider cannot produce a
    usable response and the caller should try a fallback.
    """

    def read(self, image_bytes: bytes, roster: Optional[list[str]] = None) -> list[OcrRow]:
        """Read the attendance sheet image and return structured rows."""
        ...


# ─── Shared prompt & parser ──────────────────────────────────────────────────

_GEMINI_PROMPT = """\
You are an expert OCR system reading a handwritten attendance sheet photo for an IGCSE tutoring center in Egypt.

The sheet has rows. Each row contains:
- A student name (written in English OR Arabic handwriting)
- An attendance mark: checkmark (✓), "P", "A", "L", "NC", "حاضر", "غياب", a cross (✗/X), or blank

Instructions:
1. Read EVERY row that has a student name.
2. For EACH row return a JSON object with:
   - raw_name: the student name in Latin script (English letters).
     * If the name is already in English, write it exactly as written.
     * If the name is written in Arabic, transliterate it into Latin script using Egyptian transliteration conventions:
       محمد→Mohamed, أحمد→Ahmed, إياد→Eyad, يوسف→Youssef, ياسين→Yassin, يحيى→Yehia,
       حمزة→Hamza, سهر→Sahar, علي→Ali, حسن→Hassan, عمر→Omar, عمرو→Amr,
       عبدالرحمن→Abdelrahman, عبداللطيف→Abdel Latif, عبدالحميد→Abdel Hamid, عبد المنعم→Abdelmoniem,
       محمود→Mahmoud, رامي→Ramy, مليجي→Meligy, جوهر→Gohar, صلاح→Salah, مصطفى→Mostafa, علام→Allam,
       مريم→Mariam, معاذ→Moaz, فريدة→Farida, تاليا→Talia, جنى→Jana, حبيبة→Habiba, هانيا→Hania
   - status_mark: the attendance mark exactly as written ("P", "A", "L", "NC", "✓", "✗"), or null if blank/unreadable.
   - confidence: 0.0–1.0 for how certain you are of both the name and mark reading.
   - row_index: 1-based integer for the student row on the paper sheet.
   - bounding_box: [ymin, xmin, ymax, xmax] normalized coordinates between 0.0 and 1.0 representing the bounding box of the entire row.
3. Skip table headers and empty rows.
4. If a name is unreadable, set confidence below 0.5 and raw_name="[UNREADABLE]".

Output ONLY a valid JSON array. No markdown, no explanation, no code fences.
Example:
[
  {"raw_name": "Ahmed Hassan Ali", "status_mark": "P", "confidence": 0.95, "row_index": 1, "bounding_box": [0.12, 0.05, 0.15, 0.95]},
  {"raw_name": "Sara Mohamed", "status_mark": null, "confidence": 0.90, "row_index": 2, "bounding_box": [0.16, 0.05, 0.19, 0.95]}
]
"""

_ROSTER_MATCH_INSTRUCTIONS = """\

You are ALSO given the real class roster below — the actual full names of every
student who could appear on this sheet. The handwriting is often a first name
only, a nickname, a misspelling, or a partial name, and a simple character
comparison cannot reliably tell two students with similar names apart. You can,
because you can read the roster as a whole and reason about which single real
student each handwritten row most plausibly refers to — the same way a teacher
who knows the class would.

For EACH row, in addition to raw_name/status_mark/confidence/row_index/bounding_box, also return:
   - matched_roster_name: the roster name (copied EXACTLY, character-for-character,
     from the roster list below) that this row most likely refers to, or null if
     you are not reasonably confident it is any specific student on the roster.
   - match_confidence: 0.0–1.0, how sure you are that matched_roster_name is the
     correct real student (independent of how clearly the handwriting itself reads).

Rules for matching:
- Never invent or alter a roster name — matched_roster_name must be copied verbatim from the roster, or null.
- If two or more roster names are plausible and you cannot tell which one from the handwriting, name order, or context, set matched_roster_name to null rather than guessing — a human will resolve it.
- Do not assign the same roster student to two different rows. If two rows seem to refer to the same student, pick the better match for one and set the other to null.
- A short/partial paper name (e.g. one or two words) can still confidently match a longer roster name if only one roster student plausibly fits it.

ROSTER ({roster_count} students):
{roster_block}

Output ONLY a valid JSON array, each object with ALL of: raw_name, status_mark, confidence, row_index, bounding_box, matched_roster_name, match_confidence.
"""


def _build_prompt(roster: Optional[list[str]]) -> str:
    if not roster:
        return _GEMINI_PROMPT
    roster_block = "\n".join(f"{i+1}. {name}" for i, name in enumerate(roster))
    return _GEMINI_PROMPT + _ROSTER_MATCH_INSTRUCTIONS.format(
        roster_count=len(roster), roster_block=roster_block
    )


# Prompt for the text-only Gemini structuring call that follows a FreeAI plain-text OCR read.
# This is cheaper than a full image read because Gemini only sees text, not pixels.
_TEXT_STRUCTURE_PROMPT = """\
You are parsing raw OCR text that was extracted from a handwritten attendance sheet photo
for an IGCSE tutoring centre in Egypt.  The raw text below was read line-by-line from the
sheet image.  Each line typically contains a student name and an attendance mark.

Raw OCR text:
{raw_text}

Apply the same rules as if you had seen the image directly:
1. Parse EACH line that contains a student name into a JSON object with:
   - raw_name: the student name in Latin script (English letters).
     * If already in English, write it exactly as read.
     * If in Arabic characters, transliterate using Egyptian conventions:
       محمد→Mohamed, أحمد→Ahmed, إياد→Eyad, يوسف→Youssef, ياسين→Yassin, يحيى→Yehia,
       حمزة→Hamza, سهر→Sahar, علي→Ali, حسن→Hassan, عمر→Omar, عمرو→Amr,
       عبدالرحمن→Abdelrahman, عبداللطيف→Abdel Latif, عبدالحميد→Abdel Hamid,
       عبد المنعم→Abdelmoniem, محمود→Mahmoud, رامي→Ramy, مليجي→Meligy, جوهر→Gohar,
       صلاح→Salah, مصطفى→Mostafa, علام→Allam, مريم→Mariam, معاذ→Moaz, فريدة→Farida,
       تاليا→Talia, جنى→Jana, حبيبة→Habiba, هانيا→Hania
   - status_mark: the attendance mark exactly as written ("P", "A", "L", "NC", "✓", "✗"),
     or null if blank/unreadable.
   - confidence: 0.0–1.0 for how certain you are of both name and mark.
   - row_index: 1-based line number on the original sheet.
   - bounding_box: null (not available from plain text).
2. Skip headers and empty lines.
3. If a name is unreadable set confidence below 0.5 and raw_name="[UNREADABLE]".

Output ONLY a valid JSON array. No markdown, no explanation, no code fences.
"""


def _detect_mime(image_bytes: bytes) -> str:
    """Detect MIME type from magic bytes."""
    if image_bytes[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if image_bytes[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if image_bytes[:4] in (b"RIFF", b"WEBP"):
        return "image/webp"
    return "image/jpeg"  # safe default


def _parse_gemini_response(raw: str) -> list[OcrRow]:
    """Parse the JSON array from an LLM's response text (shared by FreeAI & Gemini)."""
    # Strip markdown fences if present (model sometimes ignores the instruction)
    cleaned = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.MULTILINE)
    cleaned = re.sub(r"\s*```$", "", cleaned, flags=re.MULTILINE).strip()

    try:
        items = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        log.error("ocr_json_parse_error", extra={"error": str(exc), "raw": raw[:500]})
        # Return a single unreadable row rather than crashing the workflow
        return [OcrRow(raw_name="[UNREADABLE]", status_mark=None, confidence=0.0, row_index=1)]

    if not isinstance(items, list):
        log.error("ocr_json_not_list", extra={"type": type(items).__name__, "raw": raw[:500]})
        return [OcrRow(raw_name="[UNREADABLE]", status_mark=None, confidence=0.0, row_index=1)]

    rows: list[OcrRow] = []
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        raw_name = str(item.get("raw_name", "")).strip()
        if not raw_name:
            continue
        # Apply OCR corrections before matching
        raw_name = correct_ocr_text(raw_name)
        mark = item.get("status_mark")
        if mark is not None:
            mark = str(mark).strip() or None
        try:
            conf = float(item.get("confidence", 0.5))
        except (TypeError, ValueError):
            conf = 0.0  # unparseable confidence → force human review
        try:
            row_idx = int(item.get("row_index", i + 1))
        except (TypeError, ValueError):
            row_idx = i + 1
        bounding_box = item.get("bounding_box")

        matched_roster_name = item.get("matched_roster_name")
        if matched_roster_name is not None:
            matched_roster_name = str(matched_roster_name).strip() or None
        if matched_roster_name is not None:
            # match_confidence (how sure it is of the student) overrides the plain
            # OCR confidence (how sure it is of the handwriting) once a roster match
            # is offered — that's the number the matcher actually cares about.
            match_conf = item.get("match_confidence")
            if match_conf is not None:
                try:
                    conf = min(max(float(match_conf), 0.0), 1.0)
                except (TypeError, ValueError):
                    pass

        rows.append(OcrRow(
            raw_name=raw_name,
            status_mark=mark,
            confidence=min(max(conf, 0.0), 1.0),
            row_index=row_idx,
            bounding_box=bounding_box,
            matched_roster_name=matched_roster_name,
        ))

    log.info("ocr_parse_done", extra={"rows_parsed": len(rows)})
    return rows


# ─── FreeAI provider (GOT-OCR 2.0, primary) ─────────────────────────────────

_TOKEN_LIMIT_KEYWORDS = ("token", "limit", "quota", "rate", "exceeded", "exhausted")

_FREEAI_OCR_URL = "https://api.free.ai/v1/ocr/"

# Default fallback order (kept unchanged here for backward compatibility; config overrides it).
_DEFAULT_GEMINI_MODEL = "gemini-3.1-flash-lite"
_DEFAULT_GEMINI_FALLBACKS = [
    "gemini-3.1-flash-lite",
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-3.5-flash",
]


def _extract_usage_metadata(response, *, model: str, fallbacks: int = 0, calls: int = 1) -> dict:
    """Extract token counts from a google-genai response's usage_metadata (best-effort)."""
    um = getattr(response, "usage_metadata", None)
    prompt_tok = int(getattr(um, "prompt_token_count", 0) or 0) if um is not None else 0
    cand_tok = int(getattr(um, "candidates_token_count", 0) or 0) if um is not None else 0
    thought_tok = int(getattr(um, "thoughts_token_count", 0) or 0) if um is not None else 0
    total_tok = int(getattr(um, "total_token_count", 0) or 0) if um is not None else 0
    if total_tok == 0:
        total_tok = prompt_tok + cand_tok + thought_tok
    return {
        "model": model,
        "prompt_tokens": prompt_tok,
        "output_tokens": cand_tok,
        "thoughts_tokens": thought_tok,
        "total_tokens": total_tok,
        "fallbacks": fallbacks,
        "calls": calls,
    }


def _gemini_structure_ocr_text(
    raw_text: str,
    roster: Optional[list[str]],
    model: str = _DEFAULT_GEMINI_MODEL,
    timeout_ms: int = 60_000,
    temperature: Optional[float] = 0.0,
    thinking_level: Optional[str] = None,
) -> list[OcrRow]:
    """Structure plain OCR text into OcrRows via a text-only Gemini call.

    This is cheaper than a full image read: Gemini only receives text,
    not pixels.  Used as stage 2 of the two-stage FreeAI pipeline.

    Raises :exc:`OcrUnavailableError` on API failure so the caller can
    fall back to a full Gemini image read.
    """
    try:
        from google import genai
        from google.genai import types as gtypes
    except ImportError as exc:
        raise OcrUnavailableError(
            "google-genai package not installed — cannot structure OCR text"
        ) from exc

    api_key = os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        raise OcrUnavailableError(
            "GEMINI_API_KEY not set — cannot structure OCR text"
        )

    client = genai.Client(
        api_key=api_key,
        http_options=gtypes.HttpOptions(timeout=timeout_ms),
    )

    prompt = _TEXT_STRUCTURE_PROMPT.format(raw_text=raw_text)
    if roster:
        roster_block = "\n".join(f"{i+1}. {name}" for i, name in enumerate(roster))
        prompt += _ROSTER_MATCH_INSTRUCTIONS.format(
            roster_count=len(roster), roster_block=roster_block
        )

    log.info(
        "gemini_structure_text",
        extra={"model": model, "raw_chars": len(raw_text), "roster_aware": bool(roster)},
    )

    try:
        response = client.models.generate_content(
            model=model,
            contents=[gtypes.Part.from_text(text=prompt)],
            config=_build_config(
                gtypes,
                structured=True,
                temperature=temperature,
                thinking_level=thinking_level,
            ),
        )
    except Exception as exc:
        if _is_schema_rejection(exc):
            # Retry without schema constraint
            try:
                response = client.models.generate_content(
                    model=model,
                    contents=[gtypes.Part.from_text(text=prompt)],
                    config=_build_config(
                        gtypes,
                        structured=False,
                        temperature=temperature,
                        thinking_level=thinking_level,
                    ),
                )
            except Exception as exc2:
                log.error("gemini_structure_text_failed", extra={"error": str(exc2)[:300]})
                raise OcrUnavailableError(
                    f"Gemini text structuring failed — {exc2}"
                ) from exc2
        else:
            log.error("gemini_structure_text_failed", extra={"error": str(exc)[:300]})
            raise OcrUnavailableError(
                f"Gemini text structuring failed — {exc}"
            ) from exc

    if not response or not getattr(response, "text", None):
        raise OcrUnavailableError("Gemini returned empty response for text structuring")

    log.debug("gemini_structure_text_done", extra={"chars": len(response.text)})
    return _parse_gemini_response(response.text)


class FreeAIProvider(OcrProvider):
    """Two-stage OCR: free.ai GOT-OCR 2.0 → plain text, then Gemini text structuring.

    Stage 1  POST https://api.free.ai/v1/ocr/  (Arabic-optimised, cheap ~300 tokens)
             Returns raw OCR text from the handwriting.

    Stage 2  Text-only Gemini call              (no image pixels, cheaper than a full read)
             Parses the raw text into structured OcrRows with roster matching.

    If stage 1 fails (quota, network, bad image), :exc:`OcrUnavailableError` is raised
    and the caller (image_workflow) falls back to :class:`GeminiProvider` which reads the
    image directly.

    Quota note: free.ai returns HTTP 402 (not 429) when the daily token pool is exhausted.
    Both codes are treated as non-transient quota errors (no retry, immediate fallback).
    """

    def __init__(
        self,
        model: str = "got-ocr2",
        min_confidence: float = 0.75,
        timeout_s: float = 60.0,
        max_attempts: int = 3,
        base_s: float = 2.0,
        cap_s: float = 16.0,
        api_key_env: str = "FREEAI_API_KEY",
        gemini_model: str = _DEFAULT_GEMINI_MODEL,
        gemini_temperature: Optional[float] = 0.0,
        gemini_thinking_level: Optional[str] = None,
    ):
        self.model_name = model
        self.min_confidence = min_confidence
        self.timeout_s = timeout_s
        self.max_attempts = max_attempts
        self.base_s = base_s
        self.cap_s = cap_s
        self.api_key_env = api_key_env
        self.gemini_model = gemini_model
        self.gemini_temperature = gemini_temperature
        self.gemini_thinking_level = gemini_thinking_level
        self.last_usage: Optional[dict] = None

    def _get_api_key(self) -> str:
        api_key = os.environ.get(self.api_key_env, "")
        if not api_key:
            raise ValueError(
                f"{self.api_key_env} env var is not set. "
                "Get a key from https://www.free.ai/"
            )
        return api_key

    @staticmethod
    def _is_token_limit(exc: BaseException) -> bool:
        """True if the error signals daily token / rate-limit exhaustion.

        free.ai returns HTTP 402 (payment required / quota exceeded) when the
        free daily token pool is empty, and 429 for per-minute rate limiting.
        Both are non-transient: retrying the same call won't help.
        """
        status = http_status(exc)
        if status in (402, 429):
            return True
        msg = str(exc).lower()
        return sum(1 for kw in _TOKEN_LIMIT_KEYWORDS if kw in msg) >= 2

    def _call_ocr_endpoint(self, image_bytes: bytes, mime_type: str) -> str:
        """POST to /v1/ocr/ and return the plain OCR text.

        Uses multipart form data: ``image`` field contains the raw image bytes.
        Raises :exc:`OcrUnavailableError` on quota (402/429) or API failure.
        """
        api_key = self._get_api_key()

        def _attempt():
            resp = _requests.post(
                _FREEAI_OCR_URL,
                headers={"Authorization": f"Bearer {api_key}"},
                files={"image": ("image", image_bytes, mime_type)},
                data={"model": self.model_name},
                timeout=self.timeout_s,
            )
            # Quota codes are non-transient — surface them so retry_call does
            # not loop and so the caller can fall back immediately.
            if resp.status_code in (402, 429):
                body = resp.text[:300]
                err: Exception = Exception(
                    f"Error code: {resp.status_code} — {body}"
                )
                err.status_code = resp.status_code  # type: ignore[attr-defined]
                raise err
            if not resp.ok:
                body = resp.text[:300]
                log.error(
                    "freeai_ocr_error",
                    extra={"status": resp.status_code, "body": body},
                )
                resp.raise_for_status()
            return resp

        try:
            response = retry_call(
                _attempt,
                op="freeai_ocr",
                max_attempts=self.max_attempts,
                base_s=self.base_s,
                cap_s=self.cap_s,
                include_quota=False,  # 429 is non-transient for free.ai
                context={"model": self.model_name},
            )
        except Exception as exc:
            if self._is_token_limit(exc):
                log.warning("freeai_token_limit", extra={"error": str(exc)[:200]})
                raise OcrUnavailableError(
                    f"Free.ai daily token limit reached — {exc}"
                ) from exc
            log.error("freeai_api_error", extra={"error": str(exc)[:300]})
            raise OcrUnavailableError(f"Free.ai OCR failed — {exc}") from exc

        # Parse the response — try JSON first, fall back to raw text
        try:
            data = response.json()
            raw_text = (data.get("text") or data.get("content") or "").strip()
        except Exception:
            raw_text = response.text.strip()

        return raw_text

    def read(self, image_bytes: bytes, roster: Optional[list[str]] = None) -> list[OcrRow]:
        """Two-stage read: (1) free.ai /v1/ocr/ → raw text, (2) Gemini text structuring."""
        self.last_usage = None
        mime_type = _detect_mime(image_bytes)
        log.info(
            "freeai_ocr_request",
            extra={"model": self.model_name, "mime": mime_type, "roster_aware": bool(roster)},
        )

        raw_text = self._call_ocr_endpoint(image_bytes, mime_type)

        if not raw_text:
            log.error("freeai_empty_response")
            raise OcrUnavailableError("Free.ai returned an empty response")

        log.debug("freeai_raw_text", extra={"chars": len(raw_text)})
        rows = _gemini_structure_ocr_text(
            raw_text,
            roster,
            model=self.gemini_model,
            timeout_ms=int(self.timeout_s * 1000),
            temperature=self.gemini_temperature,
            thinking_level=self.gemini_thinking_level,
        )
        self.last_usage = {"model": self.gemini_model, "calls": 2, "fallbacks": 0}
        return rows


# ─── Gemini provider ─────────────────────────────────────────────────────────

def _response_schema() -> dict:
    """JSON schema for Gemini structured output: an array of row objects.

    The roster-match fields are always declared (nullable) so one schema serves both the plain
    and the roster-aware prompt. ``status_mark`` is required but may be null (blank cell).
    """
    return {
        "type": "ARRAY",
        "items": {
            "type": "OBJECT",
            "properties": {
                "raw_name": {"type": "STRING"},
                "status_mark": {"type": "STRING", "nullable": True},
                "confidence": {"type": "NUMBER"},
                "row_index": {"type": "INTEGER"},
                "bounding_box": {"type": "ARRAY", "items": {"type": "NUMBER"}, "nullable": True},
                "matched_roster_name": {"type": "STRING", "nullable": True},
                "match_confidence": {"type": "NUMBER", "nullable": True},
            },
            "required": ["raw_name", "status_mark", "confidence", "row_index"],
        },
    }


def _supports_config_field(gtypes, field_name: str) -> bool:
    """Feature-detect whether GenerateContentConfig in installed google-genai supports field_name."""
    cfg_cls = getattr(gtypes, "GenerateContentConfig", None)
    if cfg_cls is None:
        return False
    fields = getattr(cfg_cls, "model_fields", None)
    if fields is None:
        fields = getattr(cfg_cls, "__fields__", None)
    if isinstance(fields, dict):
        return field_name in fields
    return True  # Test mock / duck-typed gtypes without Pydantic field map


def _resolve_media_resolution(gtypes, value: Optional[str]):
    """Convert 'low'|'medium'|'high' into gtypes.MediaResolution enum when supported."""
    if value is None:
        return None
    if not _supports_config_field(gtypes, "media_resolution"):
        log.warning("gemini_feature_unsupported", extra={"feature": "media_resolution", "value": value})
        return None
    enum_cls = getattr(gtypes, "MediaResolution", None)
    if enum_cls is None:
        log.warning("gemini_feature_unsupported", extra={"feature": "MediaResolution", "value": value})
        return None
    enum_key = f"MEDIA_RESOLUTION_{str(value).strip().upper()}"
    member = getattr(enum_cls, enum_key, None)
    if member is None:
        log.warning("gemini_invalid_media_resolution", extra={"value": value})
        return None
    return member


def _resolve_thinking_config(gtypes, level: Optional[str]):
    """Build gtypes.ThinkingConfig(thinking_level=...) when supported by installed SDK."""
    if level is None:
        return None
    if not _supports_config_field(gtypes, "thinking_config"):
        log.warning("gemini_feature_unsupported", extra={"feature": "thinking_config", "value": level})
        return None
    tc_cls = getattr(gtypes, "ThinkingConfig", None)
    tl_cls = getattr(gtypes, "ThinkingLevel", None)
    if tc_cls is None or tl_cls is None:
        log.warning("gemini_feature_unsupported", extra={"feature": "thinking_level", "value": level})
        return None
    tc_fields = getattr(tc_cls, "model_fields", None)
    if isinstance(tc_fields, dict) and "thinking_level" not in tc_fields:
        log.warning("gemini_feature_unsupported", extra={"feature": "ThinkingConfig.thinking_level", "value": level})
        return None
    member = getattr(tl_cls, str(level).strip().upper(), None)
    if member is None:
        log.warning("gemini_invalid_thinking_level", extra={"value": level})
        return None
    try:
        return tc_cls(thinking_level=member)
    except Exception as exc:
        log.warning("gemini_thinking_config_rejected", extra={"value": level, "error": str(exc)[:120]})
        return None


def _build_config(
    gtypes,
    structured: bool = True,
    *,
    temperature: Optional[float] = 0.0,
    media_resolution: Optional[str] = None,
    thinking_level: Optional[str] = None,
):
    """GenerateContentConfig for OCR.

    ``structured`` requests schema-constrained JSON.
    ``temperature=None`` omits ``temperature`` so the SDK/model uses its own default.
    """
    kwargs: dict = {"max_output_tokens": 8192}
    if temperature is not None:
        kwargs["temperature"] = float(temperature)
    mr = _resolve_media_resolution(gtypes, media_resolution)
    if mr is not None:
        kwargs["media_resolution"] = mr
    tc = _resolve_thinking_config(gtypes, thinking_level)
    if tc is not None:
        kwargs["thinking_config"] = tc
    if structured:
        kwargs["response_mime_type"] = "application/json"
        kwargs["response_schema"] = _response_schema()
    return gtypes.GenerateContentConfig(**kwargs)


_SCHEMA_WORDS = ("schema", "response_mime_type", "mime type", "responsemimetype")


def _is_schema_rejection(exc: BaseException) -> bool:
    """True for a 400 that blames the response schema / mime type (an SDK or model that can't do it)."""
    msg = str(exc).lower()
    is_400 = http_status(exc) == 400 or "invalid_argument" in msg
    return is_400 and any(w in msg for w in _SCHEMA_WORDS)


class GeminiProvider(OcrProvider):
    """OCR via Google Gemini Flash (multimodal) using google-genai SDK."""

    def __init__(
        self,
        model: str = _DEFAULT_GEMINI_MODEL,
        min_confidence: float = 0.75,
        timeout_s: float = 60.0,
        max_attempts: int = 3,
        base_s: float = 2.0,
        cap_s: float = 16.0,
        temperature: Optional[float] = 0.0,
        media_resolution: Optional[str] = None,
        thinking_level: Optional[str] = None,
        fallback_models: Optional[list[str]] = None,
    ):
        self.model_name = model
        self.min_confidence = min_confidence
        self.timeout_s = timeout_s
        self.max_attempts = max_attempts
        self.base_s = base_s
        self.cap_s = cap_s
        self.temperature = temperature
        self.media_resolution = media_resolution
        self.thinking_level = thinking_level
        self.fallback_models = list(fallback_models) if fallback_models is not None else list(_DEFAULT_GEMINI_FALLBACKS)
        self._client = None  # lazy init
        self.last_usage: Optional[dict] = None

    def _get_client(self):
        if self._client is None:
            try:
                from google import genai
                api_key = os.environ.get("GEMINI_API_KEY", "")
                if not api_key:
                    raise ValueError(
                        "GEMINI_API_KEY env var is not set. "
                        "Get a key from https://aistudio.google.com/app/apikey"
                    )
                from google.genai import types as gtypes
                self._client = genai.Client(
                    api_key=api_key,
                    http_options=gtypes.HttpOptions(timeout=int(self.timeout_s * 1000)),
                )
            except ImportError:
                raise ImportError(
                    "google-genai package not installed. Run: pip install google-genai"
                )
        return self._client

    def read(self, image_bytes: bytes, roster: Optional[list[str]] = None) -> list[OcrRow]:
        """Send image to Gemini and parse the structured JSON response."""
        from google.genai import types as gtypes

        self.last_usage = None
        client = self._get_client()

        # Determine MIME type from image bytes magic bytes
        mime_type = _detect_mime(image_bytes)

        log.info(
            "gemini_ocr_request",
            extra={
                "model": self.model_name,
                "mime": mime_type,
                "roster_aware": bool(roster),
                "temperature": self.temperature,
                "media_resolution": self.media_resolution,
                "thinking_level": self.thinking_level,
            },
        )

        prompt = _build_prompt(roster)

        # Build the content parts: image + text prompt
        contents = [
            gtypes.Part.from_bytes(data=image_bytes, mime_type=mime_type),
            gtypes.Part.from_text(text=prompt),
        ]

        models_to_try = [self.model_name]
        for fb in self.fallback_models:
            if fb and fb not in models_to_try:
                models_to_try.append(fb)

        response = None
        model_used = self.model_name
        fallbacks_count = 0
        calls_count = 0
        last_error: Optional[BaseException] = None
        health_seen: set = set()   # at most one health event per kind per read

        # Structured JSON output (schema) first; ONE fallback to the plain config if building it
        # fails or the API rejects the schema. The fallback sticks for the remaining models/retries.
        structured = {"on": True}

        def _config():
            if structured["on"]:
                try:
                    return _build_config(
                        gtypes,
                        True,
                        temperature=self.temperature,
                        media_resolution=self.media_resolution,
                        thinking_level=self.thinking_level,
                    )
                except Exception as exc:
                    structured["on"] = False
                    log.warning("gemini_schema_unavailable", extra={"error": str(exc)[:120]})
            return _build_config(
                gtypes,
                False,
                temperature=self.temperature,
                media_resolution=self.media_resolution,
                thinking_level=self.thinking_level,
            )

        def _call(model_name: str):
            nonlocal calls_count
            calls_count += 1
            try:
                return client.models.generate_content(model=model_name, contents=contents, config=_config())
            except Exception as exc:
                if not (structured["on"] and _is_schema_rejection(exc)):
                    raise
                structured["on"] = False
                log.warning("gemini_schema_rejected", extra={"model": model_name, "error": str(exc)[:120]})
                calls_count += 1
                return client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=_build_config(
                        gtypes,
                        False,
                        temperature=self.temperature,
                        media_resolution=self.media_resolution,
                        thinking_level=self.thinking_level,
                    ),
                )

        for model_candidate in models_to_try:
            try:
                log.info("gemini_generating", extra={"model": model_candidate})
                # Retry timeouts / 5xx / connection errors on the same model.
                # 429 is NOT retried here: quota is per-model, so fall through to the next one.
                response = retry_call(
                    lambda: _call(model_candidate),
                    op="gemini_generate",
                    max_attempts=self.max_attempts,
                    base_s=self.base_s,
                    cap_s=self.cap_s,
                    include_quota=False,
                    context={"model": model_candidate},
                )
            except Exception as exc:
                last_error = exc
                health.record_exc(health_seen, exc)
                if is_transient(exc) or http_status(exc) in (404,):
                    fallbacks_count += 1
                    log.warning(
                        "gemini_model_fallback",
                        extra={"failed_model": model_candidate, "status": http_status(exc),
                               "error": str(exc)[:120]},
                    )
                    continue
                log.error("gemini_api_error", extra={"model": model_candidate, "error": str(exc)[:300]})
                raise
            if response is not None and getattr(response, "text", None):
                model_used = model_candidate
                break
            # Empty / blocked reply (e.g. safety filter): try the next model.
            fallbacks_count += 1
            log.warning("gemini_empty_response", extra={"model": model_candidate})
            response = None

        if response is None or not response.text:
            log.error("gemini_all_models_failed", extra={"last_error": str(last_error)[:300]})
            reason = (
                f"last error: {last_error}" if last_error is not None
                else "every model returned an empty response"
            )
            raise OcrUnavailableError(
                f"Gemini OCR failed on all models ({', '.join(models_to_try)}) — "
                f"quota exhausted or service unavailable; {reason}"
            ) from last_error

        self.last_usage = _extract_usage_metadata(
            response,
            model=model_used,
            fallbacks=fallbacks_count,
            calls=calls_count,
        )
        raw_text = response.text.strip()
        log.debug("gemini_raw_response", extra={"chars": len(raw_text), **self.last_usage})

        return _parse_gemini_response(raw_text)


# ─── Mock provider (for testing without API calls) ────────────────────────────

class MockProvider(OcrProvider):
    """Returns a fixed list of rows for unit tests and dry-run demos."""

    DEFAULT_ROWS: list[OcrRow] = [
        OcrRow(raw_name="Mohamed Ali Saber",      status_mark="P",  confidence=0.95, row_index=1, bounding_box=None),
        OcrRow(raw_name="Mahmoud Ahmed Ali",       status_mark="A",  confidence=0.90, row_index=2, bounding_box=None),
        OcrRow(raw_name="Yassin Ahmed Helmy",      status_mark="L",  confidence=0.88, row_index=3, bounding_box=None),
        OcrRow(raw_name="Eyad Amr Mohamed",        status_mark="NC", confidence=0.85, row_index=4, bounding_box=None),
        OcrRow(raw_name="Hamza Mohamed Ramy",      status_mark="P",  confidence=0.92, row_index=5, bounding_box=None),
    ]

    def __init__(self, rows: Optional[list[OcrRow]] = None):
        self._rows = rows or self.DEFAULT_ROWS

    def read(self, image_bytes: bytes, roster: Optional[list[str]] = None) -> list[OcrRow]:
        log.info("mock_ocr_read", extra={"rows": len(self._rows), "roster_aware": bool(roster)})
        return list(self._rows)


# ─── Factory ──────────────────────────────────────────────────────────────────

def _gemini_settings(cfg: dict) -> dict:
    """Extract normalized Gemini settings from attendance.ocr config."""
    gem = (cfg or {}).get("gemini") or {}
    if not isinstance(gem, dict):
        gem = {}
    fallbacks = gem.get("fallback_models")
    return {
        "temperature": gem["temperature"] if "temperature" in gem else 0.0,
        "media_resolution": gem.get("media_resolution"),
        "thinking_level": gem.get("thinking_level"),
        "fallback_models": list(fallbacks) if isinstance(fallbacks, list) else None,
        "model": gem.get("model"),
    }


def build_gemini_provider(cfg: dict, *, for_fallback: bool = False) -> GeminiProvider:
    """Single canonical builder for GeminiProvider (used by primary, 2nd pass, and fallback)."""
    gem = _gemini_settings(cfg)
    min_conf = float(cfg.get("min_confidence", 0.75))
    timeout_s = float(cfg.get("timeout_s", 60))
    max_attempts = int(cfg.get("max_attempts", 3))

    deprecated_fb = cfg.get("gemini_fallback_model")
    if deprecated_fb:
        log.warning(
            "deprecated_ocr_config_key",
            extra={"key": "gemini_fallback_model", "replacement": "attendance.ocr.gemini.fallback_models"},
        )

    cfg_model = cfg.get("model")
    if for_fallback:
        chosen = deprecated_fb or gem["model"] or (
            cfg_model if (cfg_model and cfg_model != "got-ocr2") else None
        ) or (gem["fallback_models"][0] if gem["fallback_models"] else _DEFAULT_GEMINI_MODEL)
    else:
        chosen = (
            cfg_model if (cfg_model and cfg_model != "got-ocr2") else None
        ) or gem["model"] or _DEFAULT_GEMINI_MODEL

    return GeminiProvider(
        model=chosen,
        min_confidence=min_conf,
        timeout_s=timeout_s,
        max_attempts=max_attempts,
        temperature=gem["temperature"],
        media_resolution=gem["media_resolution"],
        thinking_level=gem["thinking_level"],
        fallback_models=gem["fallback_models"],
    )


def build_provider(cfg: dict) -> OcrProvider:
    """Build the OCR provider from the config dict (attendance.ocr section).

    Supported values for ``provider``:
        ``"freeai"``      – Free.ai GOT-OCR 2.0 (cloud, plain OCR + Gemini structuring).
        ``"gemini"``      – Gemini Flash (cloud multimodal).
        ``"mock"``        – Fixed rows for tests / dry-run demos.
    """
    provider_name = cfg.get("provider", "freeai")
    model = cfg.get("model", "got-ocr2")
    min_conf = float(cfg.get("min_confidence", 0.75))

    if provider_name == "freeai":
        gem = _gemini_settings(cfg)
        stage2_model = (
            cfg.get("gemini_fallback_model")
            or gem["model"]
            or (gem["fallback_models"][0] if gem["fallback_models"] else None)
            or _DEFAULT_GEMINI_MODEL
        )
        return FreeAIProvider(
            model=model,
            min_confidence=min_conf,
            timeout_s=float(cfg.get("timeout_s", 60)),
            max_attempts=int(cfg.get("max_attempts", 3)),
            api_key_env=cfg.get("freeai_api_key_env", "FREEAI_API_KEY"),
            gemini_model=stage2_model,
            gemini_temperature=gem["temperature"],
            gemini_thinking_level=gem["thinking_level"],
        )
    elif provider_name == "gemini":
        return build_gemini_provider(cfg, for_fallback=False)
    elif provider_name == "mock":
        return MockProvider()

    raise ValueError(f"Unknown OCR provider: {provider_name!r}. Supported: freeai, gemini, mock")
