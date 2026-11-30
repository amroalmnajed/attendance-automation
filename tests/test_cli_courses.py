"""Tests for dynamic course discovery in attendance/cli.py."""
from __future__ import annotations

import sys

import pytest

from attendance import cli


def test_valid_courses_reads_from_cfg_or_falls_back():
    assert cli._valid_courses(None) == ["g10", "g9"]
    assert cli._valid_courses({"attendance": {"courses": {}}}) == ["g10", "g9"]
    custom = {"attendance": {"courses": {"g10": {}, "g9": {}, "bio": {}}}}
    assert cli._valid_courses(custom) == ["g10", "g9", "bio"]


def test_needs_session_type_uses_layout_or_known_defaults():
    cfg = {
        "attendance": {
            "courses": {
                "g10": {"layout": "typed_pair"},
                "g9": {"layout": "typed_pair"},
                "demo_single": {"layout": "single"},
            }
        }
    }
    assert cli._needs_session_type(cfg, "g10") is True
    assert cli._needs_session_type(cfg, "demo_single") is False
    assert cli._needs_session_type(None, "g9") is True
    assert cli._needs_session_type(None, "other") is False


def test_cli_rejects_removed_crash_course(monkeypatch):
    monkeypatch.setattr(
        sys,
        "argv",
        ["attendance.cli", "process", "--image", "x.jpg", "--course", "crash", "--session", "1", "--dry-run"],
    )
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code != 0


def test_cli_honours_custom_config_courses(tmp_path, monkeypatch):
    cfg_file = tmp_path / "custom.yaml"
    cfg_file.write_text("attendance:\n  courses:\n    phys:\n      layout: single\n", encoding="utf-8")
    called = {}
    monkeypatch.setattr(cli, "cmd_process", lambda args: called.update({"course": args.course, "dry_run": args.dry_run}))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "attendance.cli",
            "--config", str(cfg_file),
            "process",
            "--image", "x.jpg",
            "--course", "phys",
            "--session", "1",
            "--dry-run",
        ],
    )
    cli.main()
    assert called == {"course": "phys", "dry_run": True}
