"""DLQ retries must reconstruct and verify the original session without guessing."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from attendance import writer


def _session():
    return SimpleNamespace(
        sheet_id="sheet-g10",
        tab="Attendance",
        course="g10",
        session_num=10,
        session_type="Online",
        session_col="F",
        type_col=None,
        name_col="A",
    )


def _item():
    cell = {
        "roster_name": "Ahmed Ali",
        "sheet_row": 8,
        "col": "F",
        "old_value": None,
        "new_value": "Present",
        "name_col": "A",
        "session_num": 10,
        "session_type": "Online",
        "session_col": "F",
        "type_col": None,
        "resolved_by": "trusted:alice",
    }
    return {
        "item_id": "dlq-1",
        "upload_id": "upload-1",
        "course": "g10",
        "sheet_id": "sheet-g10",
        "tab": "Attendance",
        "payload": {
            "session_num": 10,
            "session_type": "Online",
            "session_col": "F",
            "type_col": None,
            "name_col": "A",
            "resolved_by": "trusted:alice",
            "cells": [cell],
        },
    }


def test_valid_dlq_retry_reconstructs_exact_session_and_authorizes_actor(monkeypatch):
    resolved = _session()
    calls = {}
    monkeypatch.setattr("attendance.session_resolver.resolve", lambda **kwargs: (
        calls.setdefault("resolve", kwargs) or resolved
    ))
    # setdefault returns the kwargs dict, so use a dedicated resolver to return the object.
    def _resolve(**kwargs):
        calls["resolve"] = kwargs
        return resolved
    monkeypatch.setattr("attendance.session_resolver.resolve", _resolve)
    monkeypatch.setattr(writer, "has_permission", lambda actor, permission, cfg, course=None: (
        calls.setdefault("permission", (actor, permission, course)) is None or True
    ))
    monkeypatch.setattr(writer, "batch_write", lambda **kwargs: calls.setdefault("write", kwargs))

    item = _item()
    cfg = {"attendance": {"write": {"retry": {"max_attempts": 2}}}}
    assert writer._retry_dead_letter_item(item, cfg) is True
    assert calls["resolve"] == {
        "course_key": "g10",
        "session_num": 10,
        "session_type": "Online",
        "cfg": cfg,
    }
    assert calls["permission"] == ("trusted:alice", "edit_attendance", "g10")
    assert calls["write"]["session"] is resolved
    assert calls["write"]["upload_id"] == "upload-1"
    assert calls["write"]["resolved_by"] == "trusted:alice"


def test_missing_dlq_metadata_does_not_resolve_or_write(monkeypatch):
    item = _item()
    del item["payload"]["session_num"]
    monkeypatch.setattr(
        "attendance.session_resolver.resolve",
        lambda **kwargs: pytest.fail("incomplete metadata must not trigger session reconstruction"),
    )
    monkeypatch.setattr(writer, "batch_write", lambda **kwargs: pytest.fail("invalid DLQ must not write"))
    with pytest.raises(ValueError, match="session_num"):
        writer._retry_dead_letter_item(item, {"attendance": {}})


def test_inconsistent_dlq_destination_does_not_write(monkeypatch):
    item = _item()
    item["sheet_id"] = "different-sheet"
    monkeypatch.setattr("attendance.session_resolver.resolve", lambda **kwargs: _session())
    monkeypatch.setattr(writer, "batch_write", lambda **kwargs: pytest.fail("destination mismatch must not write"))
    with pytest.raises(ValueError, match="does not match stored sheet_id/tab"):
        writer._retry_dead_letter_item(item, {"attendance": {}})


def test_inconsistent_cell_session_metadata_does_not_write(monkeypatch):
    item = _item()
    item["payload"]["cells"][0]["session_num"] = 9
    monkeypatch.setattr("attendance.session_resolver.resolve", lambda **kwargs: _session())
    monkeypatch.setattr(writer, "batch_write", lambda **kwargs: pytest.fail("inconsistent cell must not write"))
    with pytest.raises(ValueError, match="cell metadata is inconsistent"):
        writer._retry_dead_letter_item(item, {"attendance": {}})


def test_dlq_retry_refuses_actor_no_longer_authorized(monkeypatch):
    item = _item()
    monkeypatch.setattr("attendance.session_resolver.resolve", lambda **kwargs: _session())
    monkeypatch.setattr(writer, "has_permission", lambda *args, **kwargs: False)
    monkeypatch.setattr(writer, "batch_write", lambda **kwargs: pytest.fail("unauthorized retry must not write"))
    with pytest.raises(PermissionError, match="not authorized"):
        writer._retry_dead_letter_item(item, {"attendance": {}})
