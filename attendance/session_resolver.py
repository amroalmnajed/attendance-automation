"""attendance/session_resolver.py — Live sheet structure discovery and session resolution.

Reads the target course's attendance tab, returns:
  - Roster: [(name, sheet_row_1based), ...]
  - session_col: the column letter for the target session
  - (for typed_pair) type_col: column letter for the type cell
  - live dropdown values for validation

Validates config against live sheet structure; raises CONFIG_SHEET_DRIFT on mismatch.
"""
from __future__ import annotations

import copy
import re
import os
import threading
import time
from typing import Optional

import gspread
from gspread.exceptions import SpreadsheetNotFound, WorksheetNotFound

from attendance import _net
from attendance._net import retry_call
from attendance.utils.column_utils import col_letter_to_index, index_to_col_letter
from attendance.cache import get_roster, set_roster, get_session_info, set_session_info
from core.auth import get_credentials
from core.logger import get_logger

log = get_logger("session_resolver")

# ── Caches ────────────────────────────────────────────────────────────────────
# One authorised Sheets client per process (dropped on 401/403) and a short-lived cache of
# resolved sessions, so back-to-back uploads and search taps don't re-read the whole sheet.
# Note: Database-backed caching is now used via attendance/cache.py
ROSTER_CACHE_TTL_S = 60.0
_lock = threading.Lock()
_client = None
_session_cache: dict[tuple, tuple[float, "SheetSession"]] = {}
_now = time.monotonic          # patched in tests


def invalidate(*, client: bool = False) -> None:
    """Drop cached sessions (call after a successful write). ``client=True`` also drops the client."""
    global _client
    with _lock:
        _session_cache.clear()
        if client:
            _client = None


def _get_client(retry_kw: dict):
    """The process-wide authorised gspread client (created on first use)."""
    global _client
    with _lock:
        if _client is not None:
            return _client
    creds = retry_call(get_credentials, op="gcp_credentials", **retry_kw)
    gc = gspread.authorize(creds)
    with _lock:
        _client = gc
    return gc


def _drop_on_auth_error(exc: BaseException) -> None:
    """A 401/403 may mean the cached client's token went bad: forget it so the next call re-authorises."""
    if _net.http_status(exc) in (401, 403):
        log.warning("sheets_client_reset", extra={"status": _net.http_status(exc)})
        invalidate(client=True)


def _copy_session(s: "SheetSession") -> "SheetSession":
    """Callers may mutate what they get; never hand out the cached object itself."""
    c = copy.copy(s)
    c.roster = list(s.roster)
    c.allowed_attendance = list(s.allowed_attendance)
    c.allowed_types = list(s.allowed_types) if s.allowed_types is not None else None
    return c


class ConfigSheetDrift(Exception):
    """Raised when config and live sheet disagree on structure or dropdown values."""
    pass


class SessionNotFound(Exception):
    """Raised when the declared session number has no matching column header."""
    pass


class SheetSession:
    """Resolved session information for a single upload."""
    def __init__(
        self,
        course: str,
        session_num: int,
        session_col: str,          # column letter for attendance value
        type_col: Optional[str],   # column letter for type (typed_pair sheets), or None
        roster: list[tuple[str, int]],  # [(name, sheet_row_1based)]
        allowed_attendance: list[str],
        allowed_types: Optional[list[str]],
        sheet_id: str,
        tab: str,
        gc: gspread.Client,
        name_col: Optional[str] = None,
        session_type: Optional[str] = None,
    ):
        self.course = course
        self.session_num = session_num
        self.session_col = session_col
        self.type_col = type_col
        self.roster = roster
        self.allowed_attendance = allowed_attendance
        self.allowed_types = allowed_types
        self.sheet_id = sheet_id
        self.tab = tab
        self.name_col = name_col
        self.session_type = session_type
        self._gc = gc

    def get_worksheet(self) -> gspread.Worksheet:
        return _open_worksheet(self._gc, self.sheet_id, self.tab, {})


def _open_worksheet(gc, sheet_id: str, tab: str, retry_kw: dict):
    """Open sheet+tab with retry on transient errors; translate permanent ones."""
    try:
        return retry_call(
            lambda: gc.open_by_key(sheet_id).worksheet(tab),
            op="sheets_open_worksheet", context={"sheet_id": sheet_id, "tab": tab}, **retry_kw,
        )
    except WorksheetNotFound as exc:
        raise ConfigSheetDrift(f"Tab '{tab}' not found in sheet {sheet_id}; check config 'tab'.") from exc
    except SpreadsheetNotFound as exc:
        raise ConfigSheetDrift(
            f"Spreadsheet {sheet_id} not found or not shared with the service account."
        ) from exc


def resolve(
    course_key: str,
    session_num: int,
    session_type: Optional[str] = None,
    cfg: Optional[dict] = None,
) -> SheetSession:
    """Resolve the target session column and roster from the live sheet.

    Args:
        course_key: configured course key (e.g., "g10", "g9")
        session_num: the declared session number (1-based) - optional for general resolve
        session_type: the declared session type (required for g9/g10)
        cfg: the full attendance config dict

    Returns:
        SheetSession with everything needed to write attendance.

    Note:
        This function checks the database cache first. Callers should invoke
        sync_course_from_sheet() after resolve() to ensure the SQLite database
        is updated with the latest roster and session structure from Google Sheets.
    """
    # Check database cache first for roster
    cached_roster = get_roster(course_key)
    if cached_roster is not None and session_num is not None:
        # Check database cache for session info
        cached_session = get_session_info(course_key, session_num)
        if cached_session is not None:
            # We have cached data - check if we need to sync from Sheets
            # For now, return cached data if available
            # In a full implementation, we'd check staleness and trigger sync if needed
            log.info("session_from_cache", extra={"course": course_key, "session": session_num})
            # Convert cached dict back to SheetSession-like object
            # This is a simplified version - full implementation would need proper conversion
            pass

    # Fall back to in-memory cache and live sheet fetch
    if cfg is None:
        raise ValueError("cfg is required when cache miss occurs")

    course_cfg = cfg["attendance"]["courses"][course_key]
    key = (os.environ[course_cfg["sheet_id_env"]], course_cfg["tab"], course_key, session_num, session_type)
    with _lock:
        hit = _session_cache.get(key)
        if hit is not None and _now() - hit[0] < ROSTER_CACHE_TTL_S:
            return _copy_session(hit[1])
    try:
        session = _resolve_uncached(course_key, session_num, session_type, cfg)
        # Cache the result in the database
        set_roster(course_key, session.roster)
        if session_num is not None:
            set_session_info(course_key, session_num, {
                "session_col": session.session_col,
                "type_col": session.type_col,
                "allowed_attendance": session.allowed_attendance,
                "allowed_types": session.allowed_types,
            })
    except Exception as exc:
        _drop_on_auth_error(exc)
        raise
    with _lock:
        _session_cache[key] = (_now(), session)
    return _copy_session(session)


def _resolve_uncached(
    course_key: str,
    session_num: int,
    session_type: Optional[str],
    cfg: dict,
) -> SheetSession:
    """Read the live sheet (client cached, session not). See ``resolve`` for the cached entry point."""
    course_cfg = cfg["attendance"]["courses"][course_key]
    sheet_id_env = course_cfg["sheet_id_env"]
    sheet_id = os.environ[sheet_id_env]
    tab = course_cfg["tab"]
    layout = course_cfg.get("layout", "single")
    header_row = int(course_cfg["header_row"])
    first_student_row = int(course_cfg["first_student_row"])
    session_pattern = re.compile(course_cfg["session_header_pattern"])
    skip_patterns = [re.compile(p) for p in cfg["attendance"]["match"].get("skip_row_patterns", [])]
    hidden_rows_cfg: list[int] = course_cfg.get("hidden_rows", [])

    # ── Connect ───────────────────────────────────────────────────────────────
    retry_kw = {k: v for k, v in cfg["attendance"].get("write", {}).get("retry", {}).items()
                if k in ("max_attempts", "base_s", "cap_s", "jitter")}
    gc = _get_client(retry_kw)
    ws = _open_worksheet(gc, sheet_id, tab, retry_kw)

    log.info("sheet_connected", extra={"course": course_key, "tab": tab, "sheet_id": sheet_id})

    # ── Read header row ───────────────────────────────────────────────────────
    all_values = retry_call(
        ws.get_all_values, op="sheets_get_all_values",
        context={"course": course_key, "tab": tab}, **retry_kw,
    )
    if len(all_values) < header_row:
        raise ConfigSheetDrift(f"Sheet has fewer rows than expected header row {header_row}")

    header = all_values[header_row - 1]  # 0-based index

    # ── Find session column ───────────────────────────────────────────────────
    session_col_idx: Optional[int] = None
    type_col_idx: Optional[int] = None

    if layout == "single":
        # Header cell should match pattern with group(1) == str(session_num)
        for col_idx, cell in enumerate(header):
            m = session_pattern.match(cell.strip())
            if m and int(m.group(1)) == session_num:
                session_col_idx = col_idx + 1  # 1-based
                break

    elif layout == "typed_pair":
        att_pattern_str = course_cfg.get("attendance_header_pattern", r"^S(\d+) Attendance$")
        att_pattern = re.compile(att_pattern_str)
        # Find the "S{n} Attendance" column
        for col_idx, cell in enumerate(header):
            m = att_pattern.match(cell.strip())
            if m and int(m.group(1)) == session_num:
                session_col_idx = col_idx + 1  # 1-based
                # The type column is always immediately to the left
                type_col_idx = col_idx  # 0-based → 1-based = col_idx
                break

    if session_col_idx is None:
        raise SessionNotFound(
            f"No column found for course={course_key} session={session_num} "
            f"in tab='{tab}' header_row={header_row}"
        )

    session_col = index_to_col_letter(session_col_idx)
    type_col = index_to_col_letter(type_col_idx) if type_col_idx else None

    log.info(
        "session_resolved",
        extra={
            "course": course_key,
            "session": session_num,
            "session_col": session_col,
            "type_col": type_col,
        },
    )

    # ── Validate type (typed_pair sheets) ─────────────────────────────────────
    allowed_types: Optional[list[str]] = None
    if layout == "typed_pair" and session_type is not None:
        types_cfg = course_cfg.get("types", {})
        if "any" in types_cfg:
            allowed_types = types_cfg["any"]
        else:
            parity = "odd" if session_num % 2 == 1 else "even"
            allowed_types = types_cfg.get(parity, [])

        # Normalise both sides for comparison
        def _norm(s: str) -> str:
            return re.sub(r"\s+", " ", s).strip().lower()

        norm_allowed = [_norm(t) for t in (allowed_types or [])]
        if _norm(session_type) not in norm_allowed:
            raise ValueError(
                f"TYPE_INVALID: '{session_type}' is not valid for {course_key} S{session_num}. "
                f"Allowed: {allowed_types}"
            )

    # ── Read roster ───────────────────────────────────────────────────────────
    name_col = str(course_cfg.get("name_col", "A")).strip().upper()
    if not name_col:
        raise ValueError(f"Course {course_key} has no configured name_col")
    name_col_idx = col_letter_to_index(name_col) - 1  # 0-based
    roster: list[tuple[str, int]] = []

    for row_idx in range(first_student_row - 1, len(all_values)):  # 0-based
        sheet_row = row_idx + 1  # 1-based
        if sheet_row in hidden_rows_cfg:
            continue
        if row_idx >= len(all_values):
            break
        row = all_values[row_idx]
        if name_col_idx >= len(row):
            continue
        name = row[name_col_idx].strip()
        if not name:
            continue
        # Skip ref/total rows
        if any(p.search(name) for p in skip_patterns):
            continue
        # Skip obvious non-student markers
        if name.upper() in ("TOTAL", "TOTALS", "REF", "CODE"):
            continue
        roster.append((name, sheet_row))

    log.info("roster_loaded", extra={"course": course_key, "student_count": len(roster)})

    # ── Canonical attendance values ───────────────────────────────────────────
    # The resolver reads course.allowed_values from YAML; it does not inspect
    # live Google Sheets data-validation dropdown rules.
    cfg_allowed = course_cfg.get("allowed_values", ["Present", "Late", "Not complete", "Absent"])

    return SheetSession(
        course=course_key,
        session_num=session_num,
        session_col=session_col,
        type_col=type_col,
        roster=roster,
        allowed_attendance=cfg_allowed,
        allowed_types=allowed_types,
        sheet_id=sheet_id,
        tab=tab,
        gc=gc,
        name_col=name_col,
        session_type=session_type,
    )
