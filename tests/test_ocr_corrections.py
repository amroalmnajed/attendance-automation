"""Unit tests for attendance/ocr_corrections.py."""
from __future__ import annotations

from pathlib import Path

from attendance import db
from attendance.ocr_corrections import OCRCorrectionEngine


def _with_isolated_db(tmp_path: Path, create: bool):
    """Initialize an isolated temp database and return (saved_engine, saved_factory)."""
    saved_engine = db._engine
    saved_factory = db._session_factory
    db._engine = None
    db._session_factory = None
    db.init_db(tmp_path / "ocr_corr.db")
    if create:
        db.create_tables()
    return saved_engine, saved_factory


def _restore_db(saved_engine, saved_factory) -> None:
    if db._engine is not None:
        db._engine.dispose()
    db._engine = saved_engine
    db._session_factory = saved_factory


def test_ocr_correction_engine_degrades_gracefully_without_tables(tmp_path: Path) -> None:
    """Queries against an uninitialized DB return defaults instead of crashing OCR parsing."""
    saved = _with_isolated_db(tmp_path, create=False)
    try:
        engine = OCRCorrectionEngine(min_confidence=0.5, min_frequency=1, cache_corrections=False)
        assert engine.apply_corrections("Raw Name") == "Raw Name"
        assert engine.get_correction("Raw Name") is None
        assert engine.get_top_corrections() == []
    finally:
        _restore_db(*saved)


def test_ocr_correction_engine_applies_high_confidence_corrections(tmp_path: Path) -> None:
    """Learned corrections meeting frequency/confidence thresholds are applied."""
    saved = _with_isolated_db(tmp_path, create=True)
    try:
        engine = OCRCorrectionEngine(min_confidence=0.3, min_frequency=3, cache_corrections=False)
        for _ in range(3):
            engine.record_correction("Ahmmed", "Ahmed")

        assert engine.apply_corrections("Ahmmed Ali") == "Ahmed Ali"
        assert engine.get_correction("Ahmmed") == "Ahmed"
        top = engine.get_top_corrections(limit=5)
        assert len(top) == 1 and top[0]["raw_text"] == "Ahmmed"
    finally:
        _restore_db(*saved)


def test_undo_decrements_only_the_correction_vote_from_its_decision(tmp_path: Path) -> None:
    saved = _with_isolated_db(tmp_path, create=True)
    try:
        engine = OCRCorrectionEngine(
            min_confidence=0.3,
            min_frequency=3,
            cache_corrections=False,
            provenance_path=str(tmp_path / "correction-decisions.json"),
        )
        for decision_id in ("u:item-1", "u:item-2", "u:item-3"):
            engine.record_correction("Ahmmed", "Ahmed", decision_id=decision_id)
        assert engine.get_correction("Ahmmed") == "Ahmed"
        assert engine.revoke_decision("u:item-1") is True
        assert engine.get_correction("Ahmmed") is None
        assert engine.apply_corrections("Ahmmed Ali") == "Ahmmed Ali"

        session = db.SessionLocal()
        try:
            correction = session.query(db.OcrCorrection).filter(
                db.OcrCorrection.raw_text == "Ahmmed",
                db.OcrCorrection.corrected_text == "Ahmed",
            ).one()
            assert correction.frequency == 2
            assert correction.is_active is True
        finally:
            session.close()

        assert engine.revoke_decision("u:item-2") is True
        assert engine.revoke_decision("u:item-3") is True
        session = db.SessionLocal()
        try:
            correction = session.query(db.OcrCorrection).filter(
                db.OcrCorrection.raw_text == "Ahmmed",
                db.OcrCorrection.corrected_text == "Ahmed",
            ).one()
            assert correction.frequency == 0
            assert correction.is_active is False
        finally:
            session.close()
    finally:
        _restore_db(*saved)
