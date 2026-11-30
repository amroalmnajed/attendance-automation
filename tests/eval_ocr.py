"""tests/eval_ocr.py — End-to-end OCR + matching evaluation harness.

Reuses production preprocessing (attendance.preprocess.prepare), OCR providers
(attendance.ocr.build_provider / image_workflow._read_sheet), and matching/gates
(attendance.row_processor._process_ocr_row) so metrics reflect real final sheet
outcomes rather than raw string similarity.

Usage:
  # Print offline evaluation plan (default; makes NO live API calls):
  python tests/eval_ocr.py

  # Bootstrap draft cases (verified: false) from human-resolved review items:
  python tests/eval_ocr.py --bootstrap

  # Run live evaluation against verified cases in eval/ocr/cases.yaml:
  python tests/eval_ocr.py --live [--max-cases 10] [--include-unverified]
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import re
import statistics
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

import yaml

if sys.stdout.encoding and sys.stdout.encoding.lower() not in ("utf-8", "utf_8"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from attendance import image_workflow  # noqa: E402
from attendance.matcher import (  # noqa: E402
    ReasonCode,
    build_matcher,
)
from attendance.normalizer import normalize_attendance_mark, normalize_for_matching  # noqa: E402
from attendance.ocr import OcrRow, build_provider  # noqa: E402
from attendance.preprocess import prepare  # noqa: E402
from attendance.review_queue import ReviewQueue  # noqa: E402
from attendance.row_processor import _process_ocr_row  # noqa: E402
from core.notifier import RunSummary  # noqa: E402

try:
    from rapidfuzz import fuzz as _fuzz
except ImportError:  # pragma: no cover
    _fuzz = None


DEFAULT_CASES_PATH = Path("eval/ocr/cases.yaml")
DEFAULT_DRAFT_PATH = Path("eval/ocr/cases.draft.yaml")
DEFAULT_ROSTERS_PATH = Path("eval/ocr/rosters.yaml")
DEFAULT_ALLOWED_VALUES = ["Present", "Late", "Not complete", "Absent"]

# Standard paid-tier USD per 1M tokens as of 2026-11-30 (ai.google.dev/gemini-api/docs/pricing).
# Free tier has $0 billing; these rates provide a paid-equivalent cost comparison per sheet.
MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "gemini-4-hydrogen": (1.50, 7.50),
    "gemini-3.8-flash": (0.75, 3.75),       # $1.50 / $7.50 starting 2027-01-01
    "gemini-3.6-flash": (0.75, 3.75),
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "gemini-3.1-flash-lite": (0.25, 1.50),
}

_FIXTURE_ID_RE = re.compile(r"^(?:up123|test_upload_|test_)", re.I)
_MIN_REAL_IMAGE_BYTES = 4096
_MIN_REAL_IMAGE_DIM = 100


class _MemoryWS:
    """In-memory worksheet stub — never touches Google Sheets."""

    id = 0

    def __init__(self, col_len: int = 200) -> None:
        self._col = [""] * col_len

    def col_values(self, _col_idx: int) -> list[str]:
        return list(self._col)


class _EvalReviewQueue:
    """In-memory ReviewQueue collector used by evaluate_case (avoids SQLite file locks)."""

    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def enqueue(
        self,
        *,
        upload_id: str,
        course: str,
        session: int,
        image_ref: str,
        ocr_row: OcrRow,
        match_result: Any,
        raw_mark: Optional[str],
        session_type: Optional[str] = None,
        reason: Optional[ReasonCode] = None,
    ) -> str:
        eff_reason = reason or getattr(match_result, "reason", None)
        reason_str = eff_reason.value if hasattr(eff_reason, "value") else str(eff_reason or "")
        top3 = [
            {"roster_name": c.roster_name, "roster_row": c.roster_row, "score": c.score}
            for c in (getattr(match_result, "top3", None) or [])
        ]
        self.items.append({
            "reason_code": reason_str,
            "top3": top3,
        })
        return f"eval_{len(self.items)}"


@dataclass
class CandidateConfig:
    name: str
    ocr_cfg: dict[str, Any]
    requires_gemini_model: Optional[str] = None
    is_ablation: bool = False
    is_optional_g4: bool = False


@dataclass
class SheetRunOutcome:
    latency_ms: float
    prompt_tokens: int = 0
    output_tokens: int = 0
    thoughts_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float = 0.0
    failed: bool = False
    fallbacks: int = 0
    api_calls: int = 0
    expected_count: int = 0
    expected_identifiable: int = 0
    recalled_rows: int = 0
    correct_students: int = 0
    correct_marks: int = 0
    wrong_auto_accepts: int = 0
    extracted_rows: int = 0
    review_rows: int = 0
    unreadable_rows: int = 0


@dataclass
class ConfigReport:
    name: str
    cases_evaluated: int = 0
    row_recall: float = 0.0
    student_accuracy: float = 0.0
    mark_accuracy: float = 0.0
    wrong_auto_accepts: int = 0
    review_rate: float = 0.0
    unreadable_rate: float = 0.0
    p50_ms: float = 0.0
    p95_ms: float = 0.0
    avg_tokens_per_sheet: float = 0.0
    est_cost_per_sheet_usd: float = 0.0
    failures_fallbacks: int = 0
    estimated_api_calls: int = 0


def estimate_cost_usd(model: str, prompt_tokens: int, output_tokens: int) -> float:
    """Estimate paid-tier USD equivalent for one request given model + token counts."""
    in_rate, out_rate = MODEL_PRICING_PER_1M.get(model, (0.0, 0.0))
    return (prompt_tokens * in_rate + output_tokens * out_rate) / 1_000_000.0


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = (len(s) - 1) * (pct / 100.0)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return s[lo]
    return s[lo] + (s[hi] - s[lo]) * (idx - lo)


def _normalize_roster(raw_roster: list[Any]) -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    for idx, entry in enumerate(raw_roster or []):
        if isinstance(entry, (list, tuple)) and len(entry) >= 2:
            out.append((str(entry[0]), int(entry[1])))
        elif isinstance(entry, dict):
            out.append((str(entry["name"]), int(entry.get("row", idx + 5))))
        else:
            out.append((str(entry), idx + 5))
    return out


def load_shared_rosters(
    path: Path = DEFAULT_ROSTERS_PATH,
) -> dict[str, list[tuple[str, int]]]:
    """Load shared per-course rosters from ``eval/ocr/rosters.yaml`` if present."""
    if not path.exists():
        return {}
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        return {}
    block = raw.get("rosters") if isinstance(raw.get("rosters"), dict) else raw
    out: dict[str, list[tuple[str, int]]] = {}
    for course, entries in block.items():
        if isinstance(entries, list):
            out[str(course)] = _normalize_roster(entries)
    return out


def load_cases(
    path: Path = DEFAULT_CASES_PATH,
    *,
    include_unverified: bool = False,
    max_cases: Optional[int] = None,
    rosters_path: Path = DEFAULT_ROSTERS_PATH,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Load eval cases and fill omitted per-case rosters from shared ``rosters.yaml``."""
    if not path.exists():
        return [], [], 0
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    raw_cases = data.get("cases", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
    shared_rosters = load_shared_rosters(rosters_path)
    verified: list[dict[str, Any]] = []
    unverified: list[dict[str, Any]] = []
    for case in raw_cases:
        if not isinstance(case, dict):
            continue
        resolved_case = dict(case)
        if not resolved_case.get("roster"):
            course = str(resolved_case.get("course") or "")
            if course in shared_rosters:
                resolved_case["roster"] = [list(item) for item in shared_rosters[course]]
        if resolved_case.get("verified") is True:
            verified.append(resolved_case)
        elif include_unverified:
            unverified.append(resolved_case)
    if max_cases is not None and max_cases >= 0:
        verified = verified[:max_cases]
        remaining = max(0, max_cases - len(verified))
        unverified = unverified[:remaining]
    return verified, unverified, len(raw_cases)


def _base_direct_gemini_cfg(base_ocr: dict[str, Any], model: str, **gemini_overrides: Any) -> dict[str, Any]:
    cfg = copy.deepcopy(base_ocr)
    cfg["provider"] = "gemini"
    cfg["model"] = model
    cfg["passes"] = 1
    cfg["fallback_to_gemini"] = False
    cfg["send_roster_to_provider"] = True
    gem = dict(cfg.get("gemini") or {})
    gem["fallback_models"] = []  # evaluate this exact model without silent fallback masking
    gem.update(gemini_overrides)
    cfg["gemini"] = gem
    return cfg


def build_candidate_configs(
    base_cfg: dict[str, Any],
    *,
    ablate_model: str = "gemini-3.6-flash",
    available_models: Optional[set[str]] = None,
) -> tuple[list[CandidateConfig], list[str]]:
    """Return (configs_to_run, skipped_notes)."""
    base_ocr = copy.deepcopy(((base_cfg or {}).get("attendance") or {}).get("ocr") or {})
    candidates: list[CandidateConfig] = [
        CandidateConfig(
            name="baseline",
            ocr_cfg=base_ocr,
            requires_gemini_model=(
                base_ocr.get("model") if base_ocr.get("provider") == "gemini" else None
            ),
        ),
        CandidateConfig(
            name="direct:gemini-3.1-flash-lite",
            ocr_cfg=_base_direct_gemini_cfg(base_ocr, "gemini-3.1-flash-lite", temperature=None),
            requires_gemini_model="gemini-3.1-flash-lite",
        ),
        CandidateConfig(
            name="direct:gemini-3.5-flash-lite",
            ocr_cfg=_base_direct_gemini_cfg(base_ocr, "gemini-3.5-flash-lite", temperature=None),
            requires_gemini_model="gemini-3.5-flash-lite",
        ),
        CandidateConfig(
            name="direct:gemini-3.6-flash",
            ocr_cfg=_base_direct_gemini_cfg(base_ocr, "gemini-3.6-flash", temperature=None),
            requires_gemini_model="gemini-3.6-flash",
        ),
        CandidateConfig(
            name="direct:gemini-3.8-flash",
            ocr_cfg=_base_direct_gemini_cfg(base_ocr, "gemini-3.8-flash", temperature=None),
            requires_gemini_model="gemini-3.8-flash",
        ),
        CandidateConfig(
            name="direct:gemini-4-hydrogen",
            ocr_cfg=_base_direct_gemini_cfg(base_ocr, "gemini-4-hydrogen", temperature=None),
            requires_gemini_model="gemini-4-hydrogen",
            is_optional_g4=True,
        ),
        CandidateConfig(
            name=f"ablate:{ablate_model}:temp=0.0",
            ocr_cfg=_base_direct_gemini_cfg(base_ocr, ablate_model, temperature=0.0),
            requires_gemini_model=ablate_model,
            is_ablation=True,
        ),
        CandidateConfig(
            name=f"ablate:{ablate_model}:media=high",
            ocr_cfg=_base_direct_gemini_cfg(base_ocr, ablate_model, temperature=None, media_resolution="high"),
            requires_gemini_model=ablate_model,
            is_ablation=True,
        ),
        CandidateConfig(
            name=f"ablate:{ablate_model}:think=low",
            ocr_cfg=_base_direct_gemini_cfg(base_ocr, ablate_model, temperature=None, thinking_level="low"),
            requires_gemini_model=ablate_model,
            is_ablation=True,
        ),
    ]

    if available_models is None:
        return candidates, []

    kept: list[CandidateConfig] = []
    skipped: list[str] = []
    for c in candidates:
        if c.requires_gemini_model and c.requires_gemini_model not in available_models:
            skipped.append(f"{c.name} (model {c.requires_gemini_model!r} not in models.list())")
        else:
            kept.append(c)
    return kept, skipped


def list_available_gemini_models() -> set[str]:
    """Call client.models.list() to verify which Gemini model IDs exist for GEMINI_API_KEY."""
    try:
        from dotenv import load_dotenv
        load_dotenv(override=False)
    except ImportError:
        pass
    api_key = os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY environment variable is not set")
    from google import genai
    client = genai.Client(api_key=api_key)
    names: set[str] = set()
    for m in client.models.list():
        raw = str(getattr(m, "name", "") or "")
        short = raw.split("/", 1)[-1] if "/" in raw else raw
        if short:
            names.add(short)
    return names


def _canonical_mark(mark: Optional[str]) -> Optional[str]:
    if mark is None or not str(mark).strip():
        return None
    norm = normalize_attendance_mark(str(mark))
    return norm if norm is not None else str(mark).strip()


def _string_sim(a: str, b: str) -> float:
    na = normalize_for_matching(a)
    nb = normalize_for_matching(b)
    if not na or not nb:
        return 0.0
    if _fuzz is not None:
        return float(0.5 * _fuzz.token_sort_ratio(na, nb) + 0.5 * _fuzz.token_set_ratio(na, nb))
    return 100.0 if na == nb else 0.0


def evaluate_case(
    case: dict[str, Any],
    base_cfg: dict[str, Any],
    ocr_cfg: dict[str, Any],
    *,
    provider: Optional[Any] = None,
) -> SheetRunOutcome:
    """Run preprocess -> OCR -> row_processor._process_ocr_row on a single sheet case."""
    img_path = Path(str(case["image"]))
    raw_bytes = img_path.read_bytes()
    prep_cfg = ocr_cfg.get("preprocess") or {}
    image_bytes = prepare(
        raw_bytes,
        orient=prep_cfg.get("orient", True),
        deskew=prep_cfg.get("deskew", True),
        contrast=prep_cfg.get("contrast", "mild"),
        max_side_px=int(prep_cfg.get("max_side_px", 2000)),
        strip_exif=prep_cfg.get("strip_exif", True),
    )

    roster = _normalize_roster(case.get("roster") or [])
    if not roster:
        shared = load_shared_rosters()
        roster = shared.get(str(case.get("course") or ""), [])
    roster_names = [n for n, _ in roster] if ocr_cfg.get("send_roster_to_provider", True) else None
    min_conf = float(ocr_cfg.get("min_confidence", 0.75))
    prov = provider if provider is not None else build_provider(ocr_cfg)

    t0 = time.perf_counter()
    failed = False
    ocr_rows: list[OcrRow] = []
    try:
        ocr_rows = image_workflow._read_sheet(
            image_bytes=image_bytes,
            provider=prov,
            roster_names=roster_names,
            ocr_cfg=ocr_cfg,
            min_conf=min_conf,
            upload_id="eval_case",
            dry_run=True,
            raw_bytes=raw_bytes,
            preprocess_cfg=prep_cfg,
        )
    except Exception:
        failed = True
    latency_ms = (time.perf_counter() - t0) * 1000.0

    usage = getattr(prov, "last_usage", None) or {}
    prompt_tok = int(usage.get("prompt_tokens", 0) or 0)
    cand_tok = int(usage.get("output_tokens", 0) or 0)
    thought_tok = int(usage.get("thoughts_tokens", 0) or 0)
    tot_tok = int(usage.get("total_tokens", 0) or (prompt_tok + cand_tok + thought_tok))
    model_used = str(usage.get("model") or ocr_cfg.get("model") or "")
    fallbacks = int(usage.get("fallbacks", 0) or 0)
    api_calls = int(usage.get("calls", 0 if failed else 1) or 0)
    cost = estimate_cost_usd(model_used, prompt_tok, cand_tok + thought_tok)

    # Replay through exact row_processor matching & gates logic using an in-memory worksheet
    match_cfg = copy.deepcopy(((base_cfg or {}).get("attendance") or {}).get("match") or {})
    match_cfg["learn_aliases"] = False
    matcher = build_matcher(match_cfg, alias_lookup=None)
    matcher.reset()

    ws = _MemoryWS(max([r for _, r in roster], default=50) + 10)
    sess = SimpleNamespace(
        course=str(case.get("course", "g10")),
        session_num=int(case.get("session", 1)),
        session_col="D",
        type_col=None,
        roster=roster,
        allowed_attendance=list(case.get("allowed_values") or DEFAULT_ALLOWED_VALUES),
        allowed_types=[],
        sheet_id="eval_sheet",
        tab="Eval",
        get_worksheet=lambda: ws,
    )
    summary = RunSummary(upload_id="eval_case", course=sess.course, session="1", dry_run=True)

    extracted: list[dict[str, Any]] = []
    rq = _EvalReviewQueue()
    for ocr_row in ocr_rows:
        before_flagged = len(rq.items)
        att_cell, _, _ = _process_ocr_row(
            ocr_row=ocr_row,
            matcher=matcher,
            session_info=sess,
            course=sess.course,
            session_num=1,
            session_type=None,
            min_conf=min_conf,
            upload_id="eval_case",
            image_path=str(img_path),
            review_queue=rq,
            summary=summary,
            col_data=ws.col_values(4),
            session_col="D",
            type_col=None,
            allowed_attendance=sess.allowed_attendance,
            force=False,
            type_col_data=[],
        )
        new_flagged = len(rq.items) > before_flagged
        if not att_cell and not new_flagged:
            continue  # dropped noise/header row

        if att_cell is not None:
            extracted.append({
                "accepted": True,
                "student": att_cell.roster_name,
                "mark": att_cell.new_value,
                "raw_name": ocr_row.raw_name,
                "candidate": att_cell.roster_name,
                "unreadable": False,
            })
        else:
            last_item = rq.items[-1] if rq.items else {}
            reason = last_item.get("reason_code", "")
            top3 = last_item.get("top3") or []
            top1 = top3[0].get("roster_name") if top3 else None
            raw_mark = ocr_row.status_mark or "Present"
            is_unreadable = (
                reason == ReasonCode.OCR_UNREADABLE.value
                or ocr_row.raw_name.strip() == "[UNREADABLE]"
            )
            extracted.append({
                "accepted": False,
                "student": None,
                "mark": _canonical_mark(raw_mark),
                "raw_name": ocr_row.raw_name,
                "candidate": top1 or ocr_row.matched_roster_name,
                "unreadable": is_unreadable,
            })

    expected_raw = case.get("expected") or []
    expected = [
        {
            "student": e.get("student"),
            "mark": _canonical_mark(e.get("mark") or "Present") if e.get("mark") is not None else None,
        }
        for e in expected_raw
    ]

    # Align extracted rows 1-to-1 against expected rows without reusing indices.
    used_exp: set[int] = set()
    used_ext: set[int] = set()
    wrong_auto_accepts = 0
    correct_students = 0
    correct_marks = 0

    # 1. Exact AUTO_ACCEPT student matches
    for i_ext, ext in enumerate(extracted):
        if not ext["accepted"]:
            continue
        matched_idx = None
        for i_exp, exp in enumerate(expected):
            if i_exp not in used_exp and exp["student"] and ext["student"] == exp["student"]:
                matched_idx = i_exp
                break
        if matched_idx is not None:
            used_exp.add(matched_idx)
            used_ext.add(i_ext)
            correct_students += 1
            if expected[matched_idx]["mark"] == ext["mark"]:
                correct_marks += 1
        else:
            wrong_auto_accepts += 1
            used_ext.add(i_ext)

    # 2. Align remaining REVIEW rows by candidate/suggestion or fuzzy name match
    for i_ext, ext in enumerate(extracted):
        if i_ext in used_ext:
            continue
        best_idx = None
        best_score = -1.0
        for i_exp, exp in enumerate(expected):
            if i_exp in used_exp:
                continue
            target = exp["student"]
            if target is None:
                continue
            if ext["candidate"] and ext["candidate"] == target:
                score = 100.0
            else:
                score = _string_sim(ext["raw_name"], target)
            if score >= 60.0 and score > best_score:
                best_score = score
                best_idx = i_exp
        if best_idx is not None:
            used_exp.add(best_idx)
            used_ext.add(i_ext)
            if expected[best_idx]["mark"] == ext["mark"]:
                correct_marks += 1

    # 3. Pair leftover extracted REVIEW rows with expected student=None (expected review/unreadable)
    for i_ext, ext in enumerate(extracted):
        if i_ext in used_ext:
            continue
        for i_exp, exp in enumerate(expected):
            if i_exp not in used_exp and exp["student"] is None:
                used_exp.add(i_exp)
                used_ext.add(i_ext)
                if exp["mark"] is None or exp["mark"] == ext["mark"]:
                    correct_marks += 1
                break

    identifiable = sum(1 for e in expected if e["student"] is not None)
    review_cnt = sum(1 for e in extracted if not e["accepted"])
    unreadable_cnt = sum(1 for e in extracted if e["unreadable"])

    return SheetRunOutcome(
        latency_ms=latency_ms,
        prompt_tokens=prompt_tok,
        output_tokens=cand_tok + thought_tok,
        thoughts_tokens=thought_tok,
        total_tokens=tot_tok,
        cost_usd=cost,
        failed=failed,
        fallbacks=fallbacks + (1 if failed else 0),
        api_calls=api_calls,
        expected_count=len(expected),
        expected_identifiable=identifiable,
        recalled_rows=len(used_exp),
        correct_students=correct_students,
        correct_marks=correct_marks,
        wrong_auto_accepts=wrong_auto_accepts,
        extracted_rows=len(extracted),
        review_rows=review_cnt,
        unreadable_rows=unreadable_cnt,
    )


def aggregate_outcomes(name: str, outcomes: list[SheetRunOutcome]) -> ConfigReport:
    n = len(outcomes)
    if n == 0:
        return ConfigReport(name=name)
    tot_exp = sum(o.expected_count for o in outcomes)
    tot_ident = sum(o.expected_identifiable for o in outcomes)
    tot_recalled = sum(o.recalled_rows for o in outcomes)
    tot_corr_stud = sum(o.correct_students for o in outcomes)
    tot_corr_mark = sum(o.correct_marks for o in outcomes)
    tot_wrong = sum(o.wrong_auto_accepts for o in outcomes)
    tot_ext = sum(o.extracted_rows for o in outcomes)
    tot_rev = sum(o.review_rows for o in outcomes)
    tot_unr = sum(o.unreadable_rows for o in outcomes)
    latencies = [o.latency_ms for o in outcomes]
    return ConfigReport(
        name=name,
        cases_evaluated=n,
        row_recall=(tot_recalled / tot_exp) if tot_exp else 0.0,
        student_accuracy=(tot_corr_stud / tot_ident) if tot_ident else 0.0,
        mark_accuracy=(tot_corr_mark / tot_exp) if tot_exp else 0.0,
        wrong_auto_accepts=tot_wrong,
        review_rate=(tot_rev / tot_ext) if tot_ext else 0.0,
        unreadable_rate=(tot_unr / tot_ext) if tot_ext else 0.0,
        p50_ms=statistics.median(latencies),
        p95_ms=_percentile(latencies, 95.0),
        avg_tokens_per_sheet=sum(o.total_tokens for o in outcomes) / n,
        est_cost_per_sheet_usd=sum(o.cost_usd for o in outcomes) / n,
        failures_fallbacks=sum(o.fallbacks for o in outcomes),
        estimated_api_calls=sum(o.api_calls for o in outcomes),
    )


def _is_real_image(path: Path) -> bool:
    if not path.is_file() or path.stat().st_size < _MIN_REAL_IMAGE_BYTES:
        return False
    try:
        from PIL import Image
        with Image.open(path) as im:
            w, h = im.size
        return w >= _MIN_REAL_IMAGE_DIM and h >= _MIN_REAL_IMAGE_DIM
    except Exception:
        return False


def bootstrap_draft_cases(
    *,
    review_dir: str = "review_queue",
    out_path: Path = DEFAULT_DRAFT_PATH,
) -> tuple[int, int, int]:
    """Generate cases.draft.yaml from human-resolved ReviewQueue items with real images.

    Never invents ground truth: includes ONLY rows actually resolved by a human and
    marks every generated sheet ``verified: false`` for human confirmation.
    Returns (draft_cases_written, resolved_rows_included, skipped_items).
    """
    rq = ReviewQueue(store_dir=review_dir)
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    skipped = 0
    rows_included = 0

    for uid in rq._store.list_all_upload_ids():
        if _FIXTURE_ID_RE.match(str(uid)):
            skipped += 1
            continue
        try:
            data = rq._load(uid)
            items = data.get("items", [])
        except Exception:
            skipped += 1
            continue

        for it in items:
            if it.get("status") != "resolved":
                continue
            res = it.get("resolution") or {}
            row_num = int(res.get("roster_row") or 0)
            roster_name = res.get("roster_name")
            if row_num <= 0 or not roster_name:
                skipped += 1
                continue
            ref = str(it.get("image_ref") or "").strip()
            if not ref or not _is_real_image(Path(ref)):
                skipped += 1
                continue

            course = str(it.get("course") or "g10")
            key = (str(uid), ref)
            entry = grouped.setdefault(key, {
                "id": f"{uid}_{Path(ref).stem[:8]}",
                "upload_id": uid,
                "image": ref.replace("\\", "/"),
                "course": course,
                "verified": False,
                "note": "Draft bootstrapped from resolved review items only; confirm full roster and remaining rows on the sheet.",
                "_roster_map": {},
                "expected": [],
            })
            entry["_roster_map"][str(roster_name)] = row_num
            for c in it.get("top3") or []:
                cname = c.get("roster_name")
                crow = int(c.get("roster_row") or 0)
                if cname and crow > 0:
                    entry["_roster_map"].setdefault(str(cname), crow)
            entry["expected"].append({
                "student": str(roster_name),
                "mark": _canonical_mark(res.get("attendance_value") or it.get("raw_mark") or "Present"),
            })
            rows_included += 1

    cases_out: list[dict[str, Any]] = []
    for entry in grouped.values():
        rmap = entry.pop("_roster_map")
        entry["roster"] = [[name, rmap[name]] for name in sorted(rmap, key=lambda n: (rmap[n], n))]
        cases_out.append(entry)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    header = (
        "# Auto-bootstrapped OCR eval draft (verified: false).\n"
        "# Contains student names and photo paths — NEVER commit.\n"
        "# Review each image, complete roster + expected rows, set verified: true,\n"
        "# and copy confirmed entries into eval/ocr/cases.yaml.\n"
    )
    payload = {"cases": cases_out}
    out_path.write_text(
        header + yaml.safe_dump(payload, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return len(cases_out), rows_included, skipped


def _load_env_if_present() -> None:
    """Best-effort load of local .env for live Gemini calls (never prints values)."""
    try:
        from dotenv import load_dotenv
        env_path = _PROJECT_ROOT / ".env"
        if env_path.exists():
            # override=True prevents stale OS/shell keys from shadowing .env
            load_dotenv(env_path, override=True)
    except Exception:
        pass


def _resolve_course_and_resolved(
    review_dir: str,
    logs_dir: Path,
) -> tuple[dict[str, str], dict[str, list[dict[str, Any]]]]:
    """Map normalized image paths -> course and any existing ReviewQueue resolutions."""
    img_course: dict[str, str] = {}
    img_resolved: dict[str, list[dict[str, Any]]] = {}
    rq = ReviewQueue(store_dir=review_dir)
    for uid in rq._store.list_all_upload_ids():
        if _FIXTURE_ID_RE.match(str(uid)):
            continue
        try:
            items = (rq._load(uid) or {}).get("items", [])
        except Exception:
            continue
        for it in items:
            ref = str(it.get("image_ref") or "").replace("\\", "/").strip()
            course = str(it.get("course") or "")
            name_key = Path(ref).name if ref else ""
            if ref and course:
                img_course[ref] = course
                img_course.setdefault(name_key, course)
            if it.get("status") == "resolved":
                res = it.get("resolution") or {}
                if res.get("roster_name"):
                    entry = {
                        "student": str(res["roster_name"]),
                        "mark": _canonical_mark(res.get("attendance_value") or it.get("raw_mark") or "Present"),
                        "paper_text": str(it.get("raw_name") or ""),
                        "draft_status": "human_resolved",
                    }
                    img_resolved.setdefault(ref, []).append(entry)
                    if name_key and name_key != ref:
                        img_resolved.setdefault(name_key, []).append(entry)
    _supplement_courses_from_logs(logs_dir, img_course)
    return img_course, img_resolved


def _supplement_courses_from_logs(logs_dir: Path, img_course: dict[str, str]) -> None:
    """Infer upload_id -> course & image_ref from local JSONL logs when absent from ReviewQueue."""
    uid_course: dict[str, str] = {}
    audit_path = logs_dir / "audit.jsonl"
    if audit_path.exists():
        for line in audit_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if obj.get("upload_id") and obj.get("course"):
                uid_course[str(obj["upload_id"])] = str(obj["course"])
    app_path = logs_dir / "app.jsonl"
    if not app_path.exists():
        return
    for line in app_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        if "review_images" not in line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        uid = str(obj.get("upload_id") or "")
        course = obj.get("course") or uid_course.get(uid)
        for m in re.findall(r"review_images[/\\]+([A-Za-z0-9_.-]+)", line):
            rel = f"review_images/{m}"
            if course:
                img_course.setdefault(rel, str(course))
                img_course.setdefault(m, str(course))


def _draft_rows_for_image(
    img_path: Path,
    course: str,
    roster: list[tuple[str, int]],
    base_cfg: dict[str, Any],
    model: str,
    resolved_rows: list[dict[str, Any]],
    *,
    provider: Optional[Any] = None,
) -> list[dict[str, Any]]:
    """Run one Gemini read + matcher pass to pre-fill draft expected rows (verified: false)."""
    base_ocr = copy.deepcopy(((base_cfg or {}).get("attendance") or {}).get("ocr") or {})
    ocr_cfg = _base_direct_gemini_cfg(base_ocr, model, temperature=None)
    prep_cfg = ocr_cfg.get("preprocess") or {}
    raw_bytes = img_path.read_bytes()
    img_bytes = prepare(
        raw_bytes,
        orient=prep_cfg.get("orient", True),
        deskew=prep_cfg.get("deskew", True),
        contrast=prep_cfg.get("contrast", "mild"),
        max_side_px=int(prep_cfg.get("max_side_px", 2000)),
        strip_exif=prep_cfg.get("strip_exif", True),
    )
    prov = provider if provider is not None else build_provider(ocr_cfg)
    ocr_rows = prov.read(img_bytes, roster=[n for n, _ in roster])
    match_cfg = copy.deepcopy(((base_cfg or {}).get("attendance") or {}).get("match") or {})
    match_cfg["learn_aliases"] = False
    matcher = build_matcher(match_cfg, alias_lookup=None)
    matcher.reset()
    return _format_draft_rows(img_path, course, roster, ocr_rows, matcher, ocr_cfg, resolved_rows)


def _format_draft_rows(
    img_path: Path,
    course: str,
    roster: list[tuple[str, int]],
    ocr_rows: list[OcrRow],
    matcher: Any,
    ocr_cfg: dict[str, Any],
    resolved_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    ws = _MemoryWS(max([r for _, r in roster], default=50) + 10)
    sess = SimpleNamespace(
        course=course, session_num=1, session_col="D", type_col=None, roster=roster,
        allowed_attendance=list(DEFAULT_ALLOWED_VALUES), allowed_types=[],
        sheet_id="draft_sheet", tab="Draft", get_worksheet=lambda: ws,
    )
    summary = RunSummary(upload_id="eval_draft", course=course, session="1", dry_run=True)
    rq = _EvalReviewQueue()
    by_paper = {str(r.get("paper_text") or "").strip().lower(): r for r in resolved_rows if r.get("paper_text")}
    out: list[dict[str, Any]] = []
    min_conf = float(ocr_cfg.get("min_confidence", 0.75))
    for ocr_row in ocr_rows:
        before = len(rq.items)
        att_cell, _, _ = _process_ocr_row(
            ocr_row=ocr_row, matcher=matcher, session_info=sess, course=course,
            session_num=1, session_type=None, min_conf=min_conf, upload_id="eval_draft",
            image_path=str(img_path), review_queue=rq, summary=summary,
            col_data=ws.col_values(4), session_col="D", type_col=None,
            allowed_attendance=sess.allowed_attendance, force=False, type_col_data=[],
        )
        if not att_cell and len(rq.items) == before:
            continue
        resolved = by_paper.get(ocr_row.raw_name.strip().lower())
        if resolved:
            out.append(dict(resolved))
        elif att_cell is not None:
            out.append({
                "student": att_cell.roster_name, "mark": att_cell.new_value,
                "paper_text": ocr_row.raw_name, "draft_status": "auto",
            })
        else:
            last_it = rq.items[-1]
            top3 = last_it.get("top3") or []
            cand = top3[0].get("roster_name") if top3 else ocr_row.matched_roster_name
            out.append({
                "student": cand,
                "mark": _canonical_mark(ocr_row.status_mark or "Present") if ocr_row.status_mark is not None else None,
                "paper_text": ocr_row.raw_name,
                "draft_status": f"CHECK:{last_it.get('reason_code', 'REVIEW')}",
            })
    return out


def _unique_image_entries(
    images_dir: Path,
    img_course: dict[str, str],
    img_resolved: dict[str, list[dict[str, Any]]],
    rosters: dict[str, list[tuple[str, int]]],
) -> tuple[list[tuple[Path, str, str, list[dict[str, Any]]]], int]:
    """Return deduplicated (path, rel, course, merged_resolved) entries + skipped count."""
    by_digest: dict[str, dict[str, Any]] = {}
    skipped = 0
    for p in sorted(images_dir.glob("*")):
        if not _is_real_image(p):
            skipped += 1
            continue
        digest = hashlib.sha256(p.read_bytes()).hexdigest()[:12]
        rel = f"{images_dir.as_posix()}/{p.name}"
        hits = img_resolved.get(rel) or img_resolved.get(p.name) or []
        if digest in by_digest:
            skipped += 1
            by_digest[digest]["resolved"].extend(hits)
            continue
        course = img_course.get(rel) or img_course.get(p.name) or ""
        if course not in rosters:
            skipped += 1
            continue
        by_digest[digest] = {"path": p, "rel": rel, "course": course, "resolved": list(hits)}
    entries = [(v["path"], v["rel"], v["course"], v["resolved"]) for v in by_digest.values()]
    return entries, skipped


def prefill_draft_cases(
    *,
    base_cfg: dict[str, Any],
    images_dir: Path = Path("review_images"),
    review_dir: str = "review_queue",
    logs_dir: Path = Path("logs"),
    rosters_path: Path = DEFAULT_ROSTERS_PATH,
    out_path: Path = DEFAULT_DRAFT_PATH,
    model: str = "gemini-3.8-flash",
    max_cases: Optional[int] = None,
    provider_factory: Optional[Any] = None,
) -> tuple[int, int, int]:
    """Scan unique real photos, infer course + roster, and pre-fill ``cases.draft.yaml``."""
    rosters = load_shared_rosters(rosters_path)
    img_course, img_resolved = _resolve_course_and_resolved(review_dir, logs_dir)
    entries, skipped = _unique_image_entries(images_dir, img_course, img_resolved, rosters)
    if max_cases is not None:
        entries = entries[:max_cases]

    cases_out: list[dict[str, Any]] = []
    total_rows = 0
    for p, rel, course, resolved_hits in entries:
        prov = provider_factory(course) if provider_factory is not None else None
        rows = _draft_rows_for_image(
            p, course, rosters[course], base_cfg, model,
            resolved_hits, provider=prov,
        )
        total_rows += len(rows)
        cases_out.append({
            "id": f"{course}_{p.stem[:10]}",
            "image": rel,
            "course": course,
            "verified": False,
            "note": f"Pre-filled by {model}; check paper_text & CHECK:* rows against photo, fix mistakes, then set verified: true.",
            "expected": rows,
        })

    out_path.parent.mkdir(parents=True, exist_ok=True)
    header = (
        "# OCR eval draft pre-filled with Gemini + shared rosters (eval/ocr/rosters.yaml).\n"
        "# Contains student names and photo paths — NEVER commit.\n"
        "# Check each entry against its photo, fix any wrong student/mark (especially draft_status: CHECK:*),\n"
        "# set verified: true, and copy confirmed cases into eval/ocr/cases.yaml.\n"
    )
    out_path.write_text(header + yaml.safe_dump({"cases": cases_out}, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return len(cases_out), total_rows, skipped


def format_report_table(reports: list[ConfigReport], title: str = "OCR Evaluation Results") -> str:
    lines = [
        f"\n{title}",
        "=" * 118,
        f"{'Config':<34} {'N':>3} {'RowRec':>7} {'StudAcc':>8} {'MarkAcc':>8} {'Wrong':>6} "
        f"{'RevRate':>8} {'Unread':>7} {'p50ms':>7} {'p95ms':>7} {'AvgTok':>7} {'$/sheet':>9} {'Fail':>5}",
        "-" * 118,
    ]
    for r in reports:
        lines.append(
            f"{r.name:<34} {r.cases_evaluated:>3} {r.row_recall:>6.1%} {r.student_accuracy:>7.1%} "
            f"{r.mark_accuracy:>7.1%} {r.wrong_auto_accepts:>6} {r.review_rate:>7.1%} "
            f"{r.unreadable_rate:>6.1%} {r.p50_ms:>7.0f} {r.p95_ms:>7.0f} "
            f"{r.avg_tokens_per_sheet:>7.0f} {r.est_cost_per_sheet_usd:>9.5f} {r.failures_fallbacks:>5}"
        )
    lines.append("=" * 118)
    return "\n".join(lines)


def print_dry_plan(
    verified_cases: list[dict[str, Any]],
    unverified_cases: list[dict[str, Any]],
    total_in_file: int,
    configs: list[CandidateConfig],
    *,
    include_unverified: bool,
) -> None:
    total_cases = len(verified_cases) + len(unverified_cases)
    n_base = sum(1 for c in configs if not c.is_ablation and not c.is_optional_g4)
    n_ablate = sum(1 for c in configs if c.is_ablation)
    max_calls = total_cases * len(configs)
    print("\n[OFFLINE DRY PLAN — no --live flag passed, zero API calls made]")
    print(f"Cases file summary : total={total_in_file}, verified={len(verified_cases)}, unverified_selected={len(unverified_cases)}")
    if include_unverified and unverified_cases:
        print("WARNING            : --include-unverified is active; unverified cases will be reported separately.")
    if total_cases == 0:
        print("Notice             : No runnable cases loaded yet. Run with --bootstrap and confirm eval/ocr/cases.yaml.")
    print(f"Candidate configs  : {len(configs)} ({n_base} core + {n_ablate} ablations + optional 4-series if listed)")
    for c in configs:
        passes = int(c.ocr_cfg.get("passes", 1))
        gem = c.ocr_cfg.get("gemini") or {}
        tag = " [optional-g4]" if c.is_optional_g4 else (" [ablation-on-best]" if c.is_ablation else "")
        print(
            f"  - {c.name:<34} provider={c.ocr_cfg.get('provider')} model={c.ocr_cfg.get('model')} "
            f"passes={passes} temp={gem.get('temperature')} media={gem.get('media_resolution')} "
            f"think={gem.get('thinking_level')}{tag}"
        )
    print(f"Estimated calls    : cases ({total_cases}) x configs ({len(configs)}) = up to {max_calls} OCR calls (min 1 call/sheet if passes=1)")
    print("Run with `--live` to validate models via client.models.list() and execute live API calls.")


def _choose_best_direct(reports: list[ConfigReport]) -> str:
    direct = [r for r in reports if r.name.startswith("direct:gemini-3.")]
    if not direct:
        return "gemini-3.6-flash"
    # Zero wrong auto-accepts & zero failures first, highest student & mark accuracy, cheapest tie-break
    def key(r: ConfigReport):
        model = r.name.split(":", 1)[-1]
        in_cost = MODEL_PRICING_PER_1M.get(model, (99.0, 99.0))[0]
        return (r.wrong_auto_accepts, r.failures_fallbacks, -r.student_accuracy, -r.mark_accuracy, in_cost)

    winner = min(direct, key=key)
    return winner.name.split(":", 1)[-1]


def _filter_configs(
    configs: list[CandidateConfig],
    models_arg: Optional[str],
    *,
    no_ablate: bool = False,
) -> list[CandidateConfig]:
    out = [c for c in configs if not (no_ablate and c.is_ablation)]
    if not models_arg:
        return out
    tokens = [t.strip().lower() for t in models_arg.split(",") if t.strip()]
    return [c for c in out if c.is_ablation or any(tok in c.name.lower() for tok in tokens)]


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Offline / live end-to-end OCR evaluation harness.")
    ap.add_argument("--config", default="config/attendance.yaml", help="Path to attendance.yaml")
    ap.add_argument("--cases", default=str(DEFAULT_CASES_PATH), help="Path to eval cases YAML")
    ap.add_argument("--rosters", default=str(DEFAULT_ROSTERS_PATH), help="Path to shared per-course rosters YAML")
    ap.add_argument("--draft-out", default=str(DEFAULT_DRAFT_PATH), help="Output path for --bootstrap / --prefill-draft")
    ap.add_argument("--review-dir", default="review_queue", help="ReviewQueue dir for --bootstrap / --prefill-draft")
    ap.add_argument("--images-dir", default="review_images", help="Images dir for --prefill-draft")
    ap.add_argument("--prefill-model", default="gemini-3.8-flash", help="Gemini model used by --prefill-draft")
    ap.add_argument("--bootstrap", action="store_true", help="Write draft unverified cases from resolved review items")
    ap.add_argument("--prefill-draft", action="store_true", help="Run one Gemini read on unique real images to pre-fill draft expected rows")
    ap.add_argument("--live", action="store_true", help="Run live API evaluations (calls client.models.list() first)")
    ap.add_argument("--include-unverified", action="store_true", help="Include verified:false cases (reported separately with warning)")
    ap.add_argument("--max-cases", type=int, default=None, help="Limit number of cases evaluated")
    ap.add_argument("--models", default=None, help="Comma-separated filter of core config names (e.g. direct:gemini-3.5-flash-lite,direct:gemini-3.6-flash)")
    ap.add_argument("--no-ablate", action="store_true", help="Skip ablation configs")
    ap.add_argument("--quiet", action="store_true", help="Minimal output")
    args = ap.parse_args(argv)

    if args.bootstrap:
        n_cases, n_rows, n_skipped = bootstrap_draft_cases(
            review_dir=args.review_dir,
            out_path=Path(args.draft_out),
        )
        print(
            f"Bootstrapped {n_cases} draft case(s) ({n_rows} resolved row(s); skipped {n_skipped} fixture/missing-image item(s)) "
            f"to {args.draft_out} with verified: false."
        )
        print("Next: inspect each photo, complete full roster + expected rows, set verified: true, and move confirmed cases to eval/ocr/cases.yaml.")
        return 0

    base_cfg = yaml.safe_load(Path(args.config).read_text(encoding="utf-8")) or {}
    if args.prefill_draft:
        _load_env_if_present()
        n_cases, n_rows, n_skipped = prefill_draft_cases(
            base_cfg=base_cfg,
            images_dir=Path(args.images_dir),
            review_dir=args.review_dir,
            rosters_path=Path(args.rosters),
            out_path=Path(args.draft_out),
            model=args.prefill_model,
            max_cases=args.max_cases,
        )
        print(
            f"Pre-filled {n_cases} draft case(s) ({n_rows} proposed row(s); skipped {n_skipped} dummy/duplicate/unmapped image(s)) "
            f"to {args.draft_out} using shared rosters ({args.rosters})."
        )
        return 0

    verified, unverified, total_in_file = load_cases(
        Path(args.cases),
        include_unverified=args.include_unverified,
        max_cases=args.max_cases,
        rosters_path=Path(args.rosters),
    )

    if not args.live:
        configs, _ = build_candidate_configs(base_cfg)
        configs = _filter_configs(configs, args.models, no_ablate=args.no_ablate)
        print_dry_plan(verified, unverified, total_in_file, configs, include_unverified=args.include_unverified)
        return 0

    if not verified and not unverified:
        print(f"No runnable cases found in {args.cases} (verified={len(verified)}, total={total_in_file}). Run --bootstrap or confirm cases first.")
        return 1

    _load_env_if_present()
    print("Checking available models via client.models.list()...")
    available = list_available_gemini_models()
    base_configs, skipped = build_candidate_configs(base_cfg, available_models=available)
    for s in skipped:
        print(f"  [SKIPPED] {s}")

    core_configs = _filter_configs([c for c in base_configs if not c.is_ablation], args.models)

    def _run_suite(cases_list: list[dict[str, Any]], label: str) -> list[ConfigReport]:
        core_reports: list[ConfigReport] = []
        for cfg_spec in core_configs:
            outs = [evaluate_case(case, base_cfg, cfg_spec.ocr_cfg) for case in cases_list]
            core_reports.append(aggregate_outcomes(cfg_spec.name, outs))
        ablate_reports: list[ConfigReport] = []
        if not args.no_ablate:
            best_model = _choose_best_direct(core_reports)
            ablate_all, _ = build_candidate_configs(base_cfg, ablate_model=best_model, available_models=available)
            ablate_configs = [c for c in ablate_all if c.is_ablation]
            for cfg_spec in ablate_configs:
                outs = [evaluate_case(case, base_cfg, cfg_spec.ocr_cfg) for case in cases_list]
                ablate_reports.append(aggregate_outcomes(cfg_spec.name, outs))
        all_reports = core_reports + ablate_reports
        print(format_report_table(all_reports, title=label))
        return all_reports

    if verified:
        _run_suite(verified, f"Verified OCR Eval ({len(verified)} sheet(s))")
    if unverified:
        print("\nWARNING: The following results use UNVERIFIED cases (`verified: false`). Do NOT use them to justify config changes.")
        _run_suite(unverified, f"UNVERIFIED Draft Eval ({len(unverified)} sheet(s))")

    return 0


if __name__ == "__main__":
    sys.exit(main())
