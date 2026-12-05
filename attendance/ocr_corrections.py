"""attendance/ocr_corrections.py — OCR error auto-correction learning system.

Learning System:
  - Track common OCR corrections from review resolutions
  - Build correction patterns (e.g., "0" → "O", "5" → "S", "rn" → "m")
  - Apply corrections before matching
  - Confidence-based application (only high-confidence corrections)
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Optional

from sqlalchemy.exc import SQLAlchemyError

from attendance.cache import get_ocr_correction, set_ocr_correction
from attendance._fslock import atomic_write_json, file_lock
from core.paths import data_path
from attendance.db import SessionLocal, OcrCorrection
from core.logger import get_logger

log = get_logger("ocr_corrections")


class OCRCorrectionEngine:
    """Engine for learning and applying OCR corrections."""

    def __init__(
        self,
        min_confidence: float = 0.8,
        min_frequency: int = 3,
        cache_corrections: bool = True,
        provenance_path: str = "ocr_correction_decisions.json",
    ):
        """Initialize the OCR correction engine.

        Args:
            min_confidence: Minimum confidence threshold for applying corrections
            min_frequency: Minimum number of occurrences to learn a correction
            cache_corrections: Whether to cache corrections
        """
        self.min_confidence = min_confidence
        self.min_frequency = min_frequency
        self.cache_corrections = cache_corrections
        self._provenance_path = data_path(provenance_path)

    def _load_provenance(self) -> dict:
        try:
            data = json.loads(self._provenance_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def get_correction(self, raw_text: str) -> Optional[str]:
        """Get the corrected version of raw OCR text.

        Args:
            raw_text: Raw OCR text

        Returns:
            Corrected text, or None if no high-confidence correction exists
        """
        # Check cache first
        if self.cache_corrections:
            cached = get_ocr_correction(raw_text)
            if cached is not None:
                return cached

        # Query database
        session = SessionLocal()
        try:
            correction = session.query(OcrCorrection).filter(
                OcrCorrection.raw_text == raw_text,
                OcrCorrection.is_active.is_(True),
                OcrCorrection.frequency >= self.min_frequency,
            ).first()

            if correction and correction.frequency >= self.min_frequency:
                # Calculate confidence based on frequency
                confidence = min(1.0, correction.frequency / 10.0)

                if confidence >= self.min_confidence:
                    # Cache the result
                    if self.cache_corrections:
                        set_ocr_correction(raw_text, correction.corrected_text)
                    return correction.corrected_text

            return None

        except SQLAlchemyError as exc:
            session.rollback()
            log.debug("ocr_corrections_get_skipped", extra={"error": str(exc)})
            return None
        finally:
            session.close()

    def apply_corrections(self, text: str) -> str:
        """Apply all known corrections to a text.

        Args:
            text: Input text

        Returns:
            Text with corrections applied
        """
        corrected = text

        # Apply database-stored corrections
        session = SessionLocal()
        try:
            corrections = session.query(OcrCorrection).filter(
                OcrCorrection.is_active.is_(True),
                OcrCorrection.frequency >= self.min_frequency,
            ).all()

            for correction in corrections:
                confidence = min(1.0, correction.frequency / 10.0)
                if confidence >= self.min_confidence:
                    corrected = corrected.replace(correction.raw_text, correction.corrected_text)

        except SQLAlchemyError as exc:
            session.rollback()
            log.debug("ocr_corrections_apply_skipped", extra={"error": str(exc)})
        finally:
            session.close()

        return corrected

    def record_correction(
        self,
        raw_text: str,
        corrected_text: str,
        *,
        decision_id: Optional[str] = None,
    ) -> None:
        """Record a correction for learning.

        Args:
            raw_text: Raw OCR text
            corrected_text: Corrected text
        """
        """Record a correction and its optional review-decision provenance."""
        lock_context = file_lock(self._provenance_path) if decision_id else None
        if lock_context:
            lock_context.__enter__()
        try:
            if decision_id:
                provenance = self._load_provenance()
                existing_source = provenance.get(decision_id)
                expected_source = {"raw_text": raw_text, "corrected_text": corrected_text, "count": 1}
                if existing_source == expected_source:
                    return  # Idempotent replay of the same resolution.
                if existing_source:
                    raise ValueError(f"OCR correction decision ID {decision_id!r} was reused")

            session = SessionLocal()
            try:
                existing = session.query(OcrCorrection).filter(
                    OcrCorrection.raw_text == raw_text,
                    OcrCorrection.corrected_text == corrected_text,
                ).first()
                if existing:
                    existing.frequency += 1
                    existing.is_active = True
                    existing.last_applied = datetime.now(timezone.utc)
                else:
                    session.add(OcrCorrection(
                        raw_text=raw_text,
                        corrected_text=corrected_text,
                        frequency=1,
                        last_applied=datetime.now(timezone.utc),
                        is_active=True,
                    ))
                session.commit()
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()

            if decision_id:
                self._provenance_path.parent.mkdir(parents=True, exist_ok=True)
                provenance = self._load_provenance()
                provenance[decision_id] = {
                    "raw_text": raw_text, "corrected_text": corrected_text, "count": 1
                }
                atomic_write_json(self._provenance_path, provenance)

            if self.cache_corrections:
                from attendance.cache import get_cache
                get_cache().delete(f"ocr:{raw_text}", "ocr")
        except Exception as exc:
            log.warning("ocr_correction_record_failed", extra={"error_type": type(exc).__name__})
        finally:
            if lock_context:
                lock_context.__exit__(None, None, None)

    def revoke_decision(self, decision_id: str) -> bool:
        """Subtract only the OCR-correction vote contributed by a reversed decision."""
        if not decision_id:
            return False
        self._provenance_path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(self._provenance_path):
            provenance = self._load_provenance()
            source = provenance.get(decision_id)
            if not isinstance(source, dict):
                return False
            session = SessionLocal()
            try:
                correction = session.query(OcrCorrection).filter(
                    OcrCorrection.raw_text == source.get("raw_text"),
                    OcrCorrection.corrected_text == source.get("corrected_text"),
                ).first()
                if correction is None:
                    provenance.pop(decision_id, None)
                    atomic_write_json(self._provenance_path, provenance)
                    return False
                correction.frequency = max(0, int(correction.frequency) - int(source.get("count", 1)))
                if correction.frequency == 0:
                    correction.is_active = False
                session.commit()
                provenance.pop(decision_id, None)
                atomic_write_json(self._provenance_path, provenance)
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()

        if self.cache_corrections:
            from attendance.cache import get_cache
            get_cache().delete(f"ocr:{source.get('raw_text')}", "ocr")
        return True

    def learn_from_diff(self, original: str, corrected: str) -> list[tuple[str, str]]:
        """Learn correction patterns from a diff between original and corrected text.

        Args:
            original: Original text
            corrected: Corrected text

        Returns:
            List of (raw, corrected) pattern pairs learned
        """
        # Simple diff-based learning
        patterns = []

        # Find character-level differences
        if len(original) == len(corrected):
            for i, (o, c) in enumerate(zip(original, corrected)):
                if o != c:
                    patterns.append((o, c))

        # Find substring-level differences
        orig_words = original.split()
        corr_words = corrected.split()

        if len(orig_words) == len(corr_words):
            for o, c in zip(orig_words, corr_words):
                if o != c:
                    patterns.append((o, c))

        # Record learned patterns
        for raw, corr in patterns:
            self.record_correction(raw, corr)

        return patterns

    def get_top_corrections(self, limit: int = 20) -> list[dict]:
        """Get the most frequent corrections.

        Args:
            limit: Maximum number of corrections to return

        Returns:
            List of correction dicts with raw_text, corrected_text, frequency
        """
        session = SessionLocal()
        try:
            corrections = session.query(OcrCorrection).filter(
                OcrCorrection.is_active.is_(True)
            ).order_by(OcrCorrection.frequency.desc()).limit(limit).all()

            return [
                {
                    "raw_text": c.raw_text,
                    "corrected_text": c.corrected_text,
                    "frequency": c.frequency,
                    "last_applied": c.last_applied.isoformat() if c.last_applied else None,
                }
                for c in corrections
            ]

        except SQLAlchemyError as exc:
            session.rollback()
            log.debug("ocr_corrections_top_skipped", extra={"error": str(exc)})
            return []
        finally:
            session.close()


# ─── Common OCR error patterns ────────────────────────────────────────────────

# Pre-defined common OCR errors (seed data)
COMMON_OCR_ERRORS = [
    # Number/letter confusions
    ("0", "O"),
    ("1", "I"),
    ("2", "Z"),
    ("3", "E"),
    ("4", "A"),
    ("5", "S"),
    ("8", "B"),
    # Character confusions
    ("rn", "m"),
    ("vv", "w"),
    ("cl", "d"),
    # Common typos
    ("teh", "the"),
    ("adn", "and"),
    ("wiht", "with"),
]


def seed_common_corrections(engine: OCRCorrectionEngine) -> int:
    """Seed the correction engine with common OCR errors.

    Args:
        engine: OCR correction engine instance

    Returns:
        Number of corrections seeded
    """
    count = 0
    for raw, corrected in COMMON_OCR_ERRORS:
        engine.record_correction(raw, corrected)
        count += 1
    return count


# ─── Global correction engine instance ─────────────────────────────────────────

_correction_engine: Optional[OCRCorrectionEngine] = None


def init_correction_engine(
    min_confidence: float = 0.8,
    min_frequency: int = 3,
    cache_corrections: bool = True,
) -> OCRCorrectionEngine:
    """Initialize the global OCR correction engine.

    Args:
        min_confidence: Minimum confidence threshold
        min_frequency: Minimum frequency threshold
        cache_corrections: Whether to cache corrections

    Returns:
        The correction engine instance
    """
    global _correction_engine
    if _correction_engine is None:
        _correction_engine = OCRCorrectionEngine(
            min_confidence=min_confidence,
            min_frequency=min_frequency,
            cache_corrections=cache_corrections,
        )
    return _correction_engine


def get_correction_engine() -> Optional[OCRCorrectionEngine]:
    """Get the global OCR correction engine instance."""
    return _correction_engine


# ─── Integration helper ───────────────────────────────────────────────────────

def correct_ocr_text(text: str) -> str:
    """Apply OCR corrections to text (convenience function).

    Args:
        text: Raw OCR text

    Returns:
        Corrected text
    """
    engine = init_correction_engine()
    return engine.apply_corrections(text)
