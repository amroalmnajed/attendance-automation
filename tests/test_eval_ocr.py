"""Offline tests for tests/eval_ocr.py (no live API calls)."""
from __future__ import annotations

from pathlib import Path

import yaml
from PIL import Image

from attendance.ocr import OcrRow
from attendance.review_queue import ReviewQueue
from tests import eval_ocr


def _make_real_photo(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (320, 480), color=(255, 255, 255))
    img.save(path, format="JPEG", quality=95)
    # Pad slightly if compression made a blank JPEG < 4096 bytes
    if path.stat().st_size < 4500:
        with path.open("ab") as fh:
            fh.write(b"\x00" * (4500 - path.stat().st_size))
    return path


class _FakeProvider:
    def __init__(self, rows: list[OcrRow], usage: dict):
        self._rows = rows
        self.last_usage = dict(usage)

    def read(self, image_bytes: bytes, roster=None):
        return list(self._rows)


def test_default_dry_plan_makes_zero_api_calls(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(
        eval_ocr,
        "list_available_gemini_models",
        lambda: (_ for _ in ()).throw(AssertionError("models.list must not be called without --live")),
    )
    cases_path = tmp_path / "cases.yaml"
    cases_path.write_text("cases: []\n", encoding="utf-8")
    rc = eval_ocr.main(["--cases", str(cases_path)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "OFFLINE DRY PLAN" in out
    assert "zero API calls made" in out


def test_load_cases_ignores_unverified_by_default(tmp_path):
    p = tmp_path / "cases.yaml"
    p.write_text(
        yaml.safe_dump({
            "cases": [
                {"image": "a.jpg", "course": "g10", "roster": [], "expected": [], "verified": True},
                {"image": "b.jpg", "course": "g10", "roster": [], "expected": [], "verified": False},
            ]
        }),
        encoding="utf-8",
    )
    ver, unv, total = eval_ocr.load_cases(p, include_unverified=False)
    assert total == 2 and len(ver) == 1 and len(unv) == 0
    ver2, unv2, _ = eval_ocr.load_cases(p, include_unverified=True)
    assert len(ver2) == 1 and len(unv2) == 1


def test_evaluate_case_scores_matches_marks_and_wrong_accepts(tmp_path):
    img = _make_real_photo(tmp_path / "sheet.jpg")
    base_cfg = yaml.safe_load(Path("config/attendance.yaml").read_text(encoding="utf-8"))
    case = {
        "image": str(img),
        "course": "g10",
        "roster": [["Ahmed Hassan Ali", 5], ["Sara Mohamed Nour", 6], ["Omar Khaled Fathy", 7]],
        "expected": [
            {"student": "Ahmed Hassan Ali", "mark": "Present"},
            {"student": "Sara Mohamed Nour", "mark": "Late"},
            {"student": None, "mark": None},
        ],
        "verified": True,
    }
    prov = _FakeProvider(
        rows=[
            OcrRow("Ahmed Hassan Ali", "P", 0.95, 1),
            OcrRow("Sara Mohamed Nour", "L", 0.92, 2),
            OcrRow("[UNREADABLE]", None, 0.2, 3),
        ],
        usage={"model": "gemini-3.8-flash", "prompt_tokens": 1500, "output_tokens": 300, "total_tokens": 1800, "calls": 1},
    )
    outcome = eval_ocr.evaluate_case(case, base_cfg, {"passes": 1, "model": "gemini-3.8-flash"}, provider=prov)
    assert outcome.wrong_auto_accepts == 0
    assert outcome.correct_students == 2
    assert outcome.correct_marks == 3
    assert outcome.unreadable_rows == 1
    assert outcome.total_tokens == 1800
    assert outcome.cost_usd > 0

    rep = eval_ocr.aggregate_outcomes("test", [outcome])
    assert rep.row_recall == 1.0
    assert rep.student_accuracy == 1.0
    assert rep.mark_accuracy == 1.0
    assert rep.wrong_auto_accepts == 0


def test_evaluate_case_catches_wrong_auto_accept(tmp_path):
    img = _make_real_photo(tmp_path / "sheet.jpg")
    base_cfg = yaml.safe_load(Path("config/attendance.yaml").read_text(encoding="utf-8"))
    case = {
        "image": str(img),
        "course": "g10",
        "roster": [["Ahmed Hassan Ali", 5], ["Sara Mohamed Nour", 6]],
        "expected": [{"student": "Ahmed Hassan Ali", "mark": "Present"}],
        "verified": True,
    }
    prov = _FakeProvider(
        rows=[OcrRow("Sara Mohamed Nour", "P", 0.95, 1)],
        usage={"model": "gemini-3.5-flash-lite", "prompt_tokens": 1000, "output_tokens": 100},
    )
    outcome = eval_ocr.evaluate_case(case, base_cfg, {"passes": 1, "model": "gemini-3.5-flash-lite"}, provider=prov)
    assert outcome.wrong_auto_accepts == 1
    assert outcome.correct_students == 0


def test_bootstrap_skips_fixtures_and_tiny_images_and_marks_unverified(tmp_path):
    from attendance.matcher import Candidate, MatchDecision, MatchResult, ReasonCode

    rq = ReviewQueue(store_dir=str(tmp_path / "rq"))
    tiny = tmp_path / "tiny.jpg"
    tiny.write_bytes(b"fake jpg bytes")
    real = _make_real_photo(tmp_path / "real_sheet.jpg")

    def _enqueue(uid: str, img_ref: Path, student: str, row: int):
        mr = MatchResult(
            decision=MatchDecision.REVIEW,
            reason=ReasonCode.MATCH_LOW_SCORE,
            best=Candidate(student, row, 80.0),
            top3=[Candidate(student, row, 80.0)],
            raw_name=student,
            paper_row_index=1,
        )
        iid = rq.enqueue(
            upload_id=uid, course="g10", session=1, image_ref=str(img_ref),
            ocr_row=OcrRow(student, "P", 0.8, 1), match_result=mr, raw_mark="P",
        )
        rq.resolve(uid, iid, chosen_roster_row=row, chosen_roster_name=student, attendance_value="Present")

    # Fixtures that MUST be skipped:
    _enqueue("up12345678", real, "Fixture One", 5)
    _enqueue("test_upload_abc", real, "Fixture Two", 6)
    _enqueue("a1b2c3d4e5f60001", tiny, "Tiny Placeholder", 7)
    # Real upload with real photo that MUST be kept:
    _enqueue("realupload0001", real, "Ahmed Hassan Ali", 8)

    draft = tmp_path / "eval" / "ocr" / "cases.draft.yaml"
    n_cases, n_rows, n_skipped = eval_ocr.bootstrap_draft_cases(
        review_dir=str(tmp_path / "rq"),
        out_path=draft,
    )
    assert n_cases == 1 and n_rows == 1 and n_skipped >= 1
    loaded = yaml.safe_load(draft.read_text(encoding="utf-8"))
    assert len(loaded["cases"]) == 1
    c = loaded["cases"][0]
    assert c["verified"] is False
    assert c["upload_id"] == "realupload0001"
    assert c["expected"] == [{"student": "Ahmed Hassan Ali", "mark": "Present"}]


def test_load_cases_fills_omitted_roster_from_shared_rosters_yaml(tmp_path):
    rosters_path = tmp_path / "rosters.yaml"
    rosters_path.write_text(
        yaml.safe_dump({"rosters": {"g10": [["Ahmed Hassan Ali", 5], ["Sara Mohamed Nour", 6]]}}),
        encoding="utf-8",
    )
    cases_path = tmp_path / "cases.yaml"
    cases_path.write_text(
        yaml.safe_dump({"cases": [{"id": "s1", "course": "g10", "image": "x.jpg", "verified": True, "expected": []}]}),
        encoding="utf-8",
    )
    ver, _, _ = eval_ocr.load_cases(cases_path, rosters_path=rosters_path)
    assert len(ver) == 1
    assert ver[0]["roster"] == [["Ahmed Hassan Ali", 5], ["Sara Mohamed Nour", 6]]


def test_prefill_draft_cases_deduplicates_skips_dummies_and_overlays_resolutions(tmp_path):
    from attendance.matcher import Candidate, MatchDecision, MatchResult, ReasonCode

    imgs_dir = tmp_path / "review_images"
    imgs_dir.mkdir()
    real_a = _make_real_photo(imgs_dir / "photo_a.jpg")
    # Exact duplicate bytes of photo_a (should be deduplicated)
    (imgs_dir / "photo_a_dup.jpg").write_bytes(real_a.read_bytes())
    # Tiny non-image placeholder (should be skipped)
    (imgs_dir / "dummy.jpg").write_bytes(b"image_content")

    rosters_path = tmp_path / "rosters.yaml"
    rosters_path.write_text(
        yaml.safe_dump({"rosters": {"g10": [["Ahmed Hassan Ali", 5], ["Sara Mohamed Nour", 6]]}}),
        encoding="utf-8",
    )

    rq = ReviewQueue(store_dir=str(tmp_path / "rq"))
    mr = MatchResult(
        decision=MatchDecision.REVIEW,
        reason=ReasonCode.MATCH_LOW_SCORE,
        best=Candidate("Sara Mohamed Nour", 6, 75.0),
        top3=[Candidate("Sara Mohamed Nour", 6, 75.0)],
        raw_name="Sara N.",
        paper_row_index=2,
    )
    iid = rq.enqueue(
        upload_id="realupload0002", course="g10", session=1,
        image_ref=f"review_images/{real_a.name}",
        ocr_row=OcrRow("Sara N.", "L", 0.70, 2),
        match_result=mr, raw_mark="L",
    )
    rq.resolve("realupload0002", iid, chosen_roster_row=6, chosen_roster_name="Sara Mohamed Nour", attendance_value="Late")

    base_cfg = yaml.safe_load(Path("config/attendance.yaml").read_text(encoding="utf-8"))
    fake_prov = _FakeProvider(
        rows=[
            OcrRow("Ahmed Hassan Ali", "P", 0.95, 1),
            OcrRow("Sara N.", "L", 0.70, 2),
        ],
        usage={"model": "gemini-3.8-flash", "total_tokens": 1000},
    )
    draft_out = tmp_path / "cases.draft.yaml"
    n_cases, n_rows, n_skipped = eval_ocr.prefill_draft_cases(
        base_cfg=base_cfg,
        images_dir=imgs_dir,
        review_dir=str(tmp_path / "rq"),
        logs_dir=tmp_path / "no_logs",
        rosters_path=rosters_path,
        out_path=draft_out,
        provider_factory=lambda _course: fake_prov,
    )
    assert n_cases == 1
    assert n_rows == 2
    assert n_skipped == 2  # 1 dummy + 1 duplicate
    loaded = yaml.safe_load(draft_out.read_text(encoding="utf-8"))
    case = loaded["cases"][0]
    assert case["verified"] is False
    assert "roster" not in case  # Uses shared rosters.yaml
    assert case["expected"][0]["student"] == "Ahmed Hassan Ali"
    assert case["expected"][0]["draft_status"] == "auto"
    assert case["expected"][1]["student"] == "Sara Mohamed Nour"
    assert case["expected"][1]["mark"] == "Late"
    assert case["expected"][1]["draft_status"] == "human_resolved"


def test_direct_config_clears_fallbacks_and_filter_models(tmp_path, capsys):
    base_cfg = {"attendance": {"ocr": {"gemini": {"fallback_models": ["m1", "m2"]}}}}
    configs, _ = eval_ocr.build_candidate_configs(base_cfg)
    direct_36 = next(c for c in configs if c.name == "direct:gemini-3.6-flash")
    assert direct_36.ocr_cfg["gemini"]["fallback_models"] == []

    # _choose_best_direct must prefer zero-failure working models over higher-accuracy failed ones
    r_failed = eval_ocr.ConfigReport("direct:gemini-3.8-flash", 2, 1.0, 1.0, 1.0, 0, 0.0, 0.0, 0, 0, 0, 0.0, failures_fallbacks=2)
    r_clean = eval_ocr.ConfigReport("direct:gemini-3.5-flash-lite", 2, 1.0, 0.9, 0.9, 0, 0.1, 0.0, 100, 100, 100, 0.001, failures_fallbacks=0)
    assert eval_ocr._choose_best_direct([r_failed, r_clean]) == "gemini-3.5-flash-lite"

    cases_path = tmp_path / "cases.yaml"
    cases_path.write_text("cases: []\n", encoding="utf-8")
    rc = eval_ocr.main(["--cases", str(cases_path), "--models", "direct:gemini-3.5-flash-lite,direct:gemini-3.6-flash", "--no-ablate"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "direct:gemini-3.5-flash-lite" in out
    assert "direct:gemini-3.6-flash" in out
    assert "direct:gemini-3.8-flash" not in out
    assert "ablate:" not in out
