"""attendance/resolver_ops.py — Shared resolution operations for ReviewQueue items.

Used by both the webapp (webapp/pages/review.py) and the CLI
(attendance.cli review resolve).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional, Protocol

from attendance import variants
from attendance.aliases import AliasStore
from attendance.audit import log_resolve_item
from attendance.normalizer import canonical_mark
from attendance.review_queue import ReviewQueue
from attendance.roles import has_permission
from attendance.session_resolver import SheetSession, resolve as session_resolve
from attendance.writer import WriteCell, batch_write
from core.logger import get_logger

log = get_logger("resolver_ops")


class Writer(Protocol):
    def batch_write(
        self,
        session: SheetSession,
        cells: list[WriteCell],
        *,
        upload_id: str,
        dry_run: bool = True,
        retry_cfg: Optional[dict] = None,
    ) -> Any:
        ...


@dataclass
class ResolveResult:
    success: bool
    written: bool
    alias_learned: bool
    error: Optional[str] = None


def resolve_item(
    upload_id: str,
    item_id: str,
    chosen_row: int,
    queue: ReviewQueue,
    writer: Any = None,
    alias_store: Optional[AliasStore] = None,
    cfg: Optional[dict] = None,
    dry_run: bool = False,
    *,
    attendance_value: Optional[str] = None,
    roster_name: Optional[str] = None,
    corrected_raw_name: Optional[str] = None,
    resolved_by: Optional[str] = None,
    user_id: Optional[Any] = None,
) -> ResolveResult:
    """Resolve a review queue item: write to sheet, learn alias, mark resolved.

    Args:
        upload_id: Unique upload ID.
        item_id: Item ID (full or prefix).
        chosen_row: Roster row number (0 = skip/ignore/absent without sheet write).
        queue: ReviewQueue instance.
        writer: Writer module or object with batch_write.
        alias_store: AliasStore instance.
        cfg: Attendance config dict.
        dry_run: If True, simulate sheet write without modifying sheet/aliases/queue.
        attendance_value: Canonical attendance value (e.g. "Present"). If omitted,
            derived from item's raw_mark.
        roster_name: Roster name to write/learn. If omitted, looked up in item's top3.
        corrected_raw_name: User-corrected OCR text (for learning corrections).
        resolved_by: Identifier ("cli" or "telegram").
        user_id: User ID for permission checking (Telegram ID or system user ID).

    Returns:
        ResolveResult indicating success, written, alias_learned, and optional error.
    """
    if cfg is None:
        from attendance.config_runtime import _load_cfg
        cfg = _load_cfg()

    if resolved_by is None and user_id is not None:
        resolved_by = str(user_id)

    # Check permission unless in dry-run mode or no user_id provided
    if not dry_run and user_id is not None:
        # Fetch item first to get course for permission check
        item = queue.get(upload_id, item_id)
        if item is None:
            for cand in queue.list_pending(upload_id) or queue._load(upload_id).get("items", []):
                if cand.get("item_id", "").startswith(item_id):
                    item = cand
                    break

        if item is not None:
            course = item.get("course")
            if not has_permission(user_id, "edit_attendance", cfg, course=course):
                return ResolveResult(
                    success=False,
                    written=False,
                    alias_learned=False,
                    error="Permission denied: edit_attendance required for this course",
                )

    # 1. Fetch item from queue
    item = queue.get(upload_id, item_id)
    if item is None:
        # Check prefix match in pending or all items
        for cand in queue.list_pending(upload_id) or queue._load(upload_id).get("items", []):
            if cand.get("item_id", "").startswith(item_id):
                item = cand
                break

    if item is None:
        return ResolveResult(
            success=False,
            written=False,
            alias_learned=False,
            error=f"Item {item_id} not found in upload {upload_id}",
        )

    if item.get("status") == "resolved":
        return ResolveResult(
            success=False,
            written=False,
            alias_learned=False,
            error=f"Item {item_id} already resolved",
        )

    # 2. Determine roster_name and attendance_value
    if chosen_row > 0:
        if not roster_name:
            top3 = item.get("top3", [])
            matched = next((m.get("roster_name") for m in top3 if m.get("roster_row") == chosen_row), None)
            roster_name = matched or f"row {chosen_row}"
        if not attendance_value:
            attendance_value = canonical_mark(item.get("raw_mark")) or "Present"
    else:
        roster_name = roster_name or "IGNORED"
        attendance_value = attendance_value or "Absent"

    written = False
    alias_learned = False

    # 3. Write to sheet if chosen_row > 0
    if chosen_row > 0:
        course = item["course"]
        session_num = item["session"]
        session_type = item.get("session_type")

        session_info = session_resolve(
            course_key=course,
            session_num=session_num,
            session_type=session_type,
            cfg=cfg,
        )

        allowed_values = getattr(session_info, "allowed_attendance", None)
        if not isinstance(allowed_values, (list, tuple)) or not allowed_values:
            return ResolveResult(
                success=False,
                written=False,
                alias_learned=False,
                error="Could not validate attendance value: resolved session has no configured allowed values",
            )
        canonical_value = next(
            (
                str(value).strip()
                for value in allowed_values
                if str(value).strip().casefold() == str(attendance_value).strip().casefold()
            ),
            None,
        )
        if canonical_value is None:
            return ResolveResult(
                success=False,
                written=False,
                alias_learned=False,
                error=f"Unsupported attendance value {attendance_value!r}; allowed values: {list(allowed_values)}",
            )
        attendance_value = canonical_value

        cells = [
            WriteCell(
                roster_name=roster_name,
                sheet_row=chosen_row,
                col=session_info.session_col,
                old_value=None,
                new_value=attendance_value,
            )
        ]

        if session_info.type_col and session_type:
            from attendance.utils.column_utils import col_letter_to_index
            ws = session_info.get_worksheet()
            type_col_data = ws.col_values(col_letter_to_index(session_info.type_col))
            type_current = type_col_data[chosen_row - 1] if chosen_row <= len(type_col_data) else ""
            if not type_current.strip():
                cells.append(WriteCell(
                    roster_name=roster_name,
                    sheet_row=chosen_row,
                    col=session_info.type_col,
                    old_value=type_current or None,
                    new_value=session_type,
                ))

        batch_fn = getattr(writer, "batch_write", None) or batch_write
        retry_cfg = (cfg.get("attendance", {}).get("write", {}) or {}).get("retry", {})
        try:
            write_res = batch_fn(
                session_info,
                cells,
                upload_id=upload_id,
                dry_run=dry_run,
                retry_cfg=retry_cfg,
                resolved_by=resolved_by,
            )
        except Exception as exc:
            log.error("resolve_item_write_failed", extra={"upload_id": upload_id, "item_id": item_id, "error": str(exc)})
            return ResolveResult(
                success=False,
                written=False,
                alias_learned=False,
                error=str(exc),
            )

        if dry_run:
            return ResolveResult(success=True, written=False, alias_learned=False)

        written = bool(getattr(write_res, "written", True))

    # In dry-run mode, do not learn alias or mark resolved
    if dry_run:
        return ResolveResult(success=True, written=False, alias_learned=False)

    # One stable source key links every learned effect to the reviewed item.
    actual_item_id = item["item_id"]
    decision_id = f"{upload_id}:{actual_item_id}"

    # 4. Learn alias and record variant
    if chosen_row > 0:
        match_cfg = cfg.get("attendance", {}).get("match", {})
        if match_cfg.get("learn_aliases", True):
            if alias_store is None:
                alias_store = AliasStore(
                    path=match_cfg.get("aliases_file", "config/learned_aliases.json"),
                    min_confirmations=int(match_cfg.get("alias_min_confirmations", 1)),
                )
            learn_fn = getattr(alias_store, "learn", getattr(alias_store, "add", None))
            if learn_fn:
                # Use corrected raw name if provided, otherwise original
                learn_raw = corrected_raw_name or item["raw_name"]
                learn_fn(item["course"], learn_raw, roster_name, decision_id=decision_id)
                alias_learned = True

        raw_for_learning = corrected_raw_name or item["raw_name"]
        variants.record_resolution(
            cfg, item["course"], raw_for_learning, roster_name, decision_id=decision_id
        )

        # Record OCR correction if the roster name differs from raw OCR name
        raw_name = corrected_raw_name or item.get("raw_name", "")
        if raw_name and roster_name and raw_name != roster_name:
            from attendance.ocr_corrections import get_correction_engine
            correction_engine = get_correction_engine()
            if correction_engine:
                correction_engine.record_correction(raw_name, roster_name, decision_id=decision_id)

    # 5. Mark resolved in queue
    queue.resolve(
        upload_id,
        actual_item_id,
        chosen_roster_row=chosen_row,
        chosen_roster_name=roster_name,
        attendance_value=attendance_value,
        resolved_by=resolved_by,
    )

    # 6. Log resolution to audit database
    log_resolve_item(
        upload_id=upload_id,
        item_id=actual_item_id,
        chosen_roster_row=chosen_row,
        attendance_value=attendance_value,
        resolved_by=resolved_by,
        course=item.get("course"),
        session_num=item.get("session"),
    )

    return ResolveResult(
        success=True,
        written=written,
        alias_learned=alias_learned,
        error=None,
    )


@dataclass
class UndoResult:
    success: bool
    cleared: bool
    re_enqueued: bool
    error: Optional[str] = None


def undo_resolution(
    upload_id: str,
    item_id: str,
    queue: ReviewQueue,
    writer: Any = None,
    cfg: Optional[dict] = None,
    resolved_by: Optional[str] = None,
) -> UndoResult:
    """Undo a previous resolution: clear the written cell and re-enqueue the item."""
    if cfg is None:
        from attendance.config_runtime import _load_cfg
        cfg = _load_cfg()

    item = queue.get(upload_id, item_id)
    if item is None:
        for cand in queue._load(upload_id).get("items", []):
            if cand.get("item_id", "").startswith(item_id):
                item = cand
                break

    if item is None:
        return UndoResult(
            success=False,
            cleared=False,
            re_enqueued=False,
            error=f"Item {item_id} not found in upload {upload_id}",
        )

    cleared = False
    resolution = item.get("resolution") or {}
    chosen_row = resolution.get("roster_row", 0)
    roster_name = resolution.get("roster_name", item.get("raw_name", ""))

    if chosen_row > 0:
        course = item["course"]
        session_num = item["session"]
        session_type = item.get("session_type")

        session_info = session_resolve(
            course_key=course,
            session_num=session_num,
            session_type=session_type,
            cfg=cfg,
        )

        cells = [
            WriteCell(
                roster_name=roster_name,
                sheet_row=chosen_row,
                col=session_info.session_col,
                old_value=None,
                new_value="",
            )
        ]

        if session_info.type_col and session_type:
            cells.append(WriteCell(
                roster_name=roster_name,
                sheet_row=chosen_row,
                col=session_info.type_col,
                old_value=None,
                new_value="",
            ))

        batch_fn = getattr(writer, "batch_write", None) or batch_write
        retry_cfg = (cfg.get("attendance", {}).get("write", {}) or {}).get("retry", {})
        try:
            batch_fn(
                session_info,
                cells,
                upload_id=f"undo_{upload_id}",
                dry_run=False,
                retry_cfg=retry_cfg,
                resolved_by=resolved_by,
            )
            cleared = True
        except Exception as exc:
            log.error("undo_write_failed", extra={"upload_id": upload_id, "item_id": item_id, "error": str(exc)})
            return UndoResult(
                success=False,
                cleared=False,
                re_enqueued=False,
                error=str(exc),
            )

    # Reverse only learning contributions tied to this exact resolution. Legacy
    # learned records without provenance remain intact rather than being guessed.
    decision_id = f"{upload_id}:{item.get('item_id', item_id)}"
    try:
        from attendance.aliases import store_from_cfg
        store_from_cfg(cfg).revoke_decision(decision_id)
    except Exception as exc:
        log.warning("undo_alias_learning_reversal_failed", extra={"item_id": item_id, "error_type": type(exc).__name__})
    try:
        variant_cfg = variants.settings(cfg)
        variants.VariantSuggestions(variant_cfg["file"]).revoke_decision(
            decision_id, variants_file=variant_cfg["variants_file"]
        )
    except Exception as exc:
        log.warning("undo_variant_learning_reversal_failed", extra={"item_id": item_id, "error_type": type(exc).__name__})
    try:
        from attendance.ocr_corrections import get_correction_engine
        correction_engine = get_correction_engine()
        if correction_engine:
            correction_engine.revoke_decision(decision_id)
    except Exception as exc:
        log.warning("undo_ocr_correction_reversal_failed", extra={"item_id": item_id, "error_type": type(exc).__name__})

    # Re-enqueue the item in queue
    from attendance.ocr import OcrRow
    from attendance.matcher import Candidate, MatchDecision, MatchResult, ReasonCode

    ocr_row = OcrRow(
        raw_name=item.get("raw_name", ""),
        status_mark=item.get("raw_mark"),
        confidence=item.get("ocr_confidence", 1.0),
        row_index=item.get("paper_row_index", 0),
        bounding_box=item.get("bounding_box"),
        photo_index=item.get("photo_index"),
        matched_roster_name=item.get("matched_roster_name"),
        match_confidence=item.get("match_confidence"),
    )
    top3 = [
        Candidate(
            roster_name=t.get("roster_name", ""),
            roster_row=t.get("roster_row", 0),
            score=t.get("score", 0.0),
        )
        for t in item.get("top3", [])
    ]
    raw_reason = item.get("reason_code")
    reason_code = ReasonCode.OCR_LOW_CONFIDENCE
    if raw_reason:
        for rc in ReasonCode:
            if rc.value == raw_reason:
                reason_code = rc
                break

    match_result = MatchResult(
        decision=MatchDecision.REVIEW,
        reason=reason_code,
        best=top3[0] if top3 else None,
        top3=top3,
    )

    queue.enqueue(
        upload_id=upload_id,
        course=item.get("course", ""),
        session=item.get("session", 1),
        image_ref=item.get("image_ref", ""),
        ocr_row=ocr_row,
        match_result=match_result,
        raw_mark=item.get("raw_mark"),
        session_type=item.get("session_type"),
        reason=raw_reason,
    )

    return UndoResult(
        success=True,
        cleared=cleared,
        re_enqueued=True,
        error=None,
    )
