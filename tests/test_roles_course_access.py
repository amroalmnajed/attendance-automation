"""Regression tests for strict per-course database permissions."""
from attendance import roles
from attendance.db import Course


def _cfg(assignments=None):
    return {"attendance": {"rbac": {"user_assignments": assignments or {}}}}


def test_course_model_exposes_course_key_not_key():
    assert hasattr(Course, "course_key")
    assert not hasattr(Course, "key")


def test_editor_is_authorized_only_for_course_with_edit_permission(monkeypatch):
    monkeypatch.setattr(roles, "role_of", lambda *args, **kwargs: roles.EDITOR)
    monkeypatch.setattr(roles, "_get_course_id_from_key", lambda course: {"g10": 10, "g9": 9}[course])
    monkeypatch.setattr(roles, "_get_db_course_permissions", lambda uid, course_id: "edit" if course_id == 10 else None)
    cfg = _cfg()
    assert roles.has_permission("alice", "edit_attendance", cfg, course="g10") is True
    assert roles.has_permission("alice", "edit_attendance", cfg, course="g9") is False


def test_editor_view_only_course_permission_does_not_grant_edit(monkeypatch):
    monkeypatch.setattr(roles, "role_of", lambda *args, **kwargs: roles.EDITOR)
    monkeypatch.setattr(roles, "_get_course_id_from_key", lambda course: 1)
    monkeypatch.setattr(roles, "_get_db_course_permissions", lambda uid, course_id: "view")
    assert roles.has_permission("alice", "edit_attendance", _cfg(), course="g10") is False


def test_database_lookup_failure_does_not_fall_back_to_config_grant(monkeypatch):
    monkeypatch.setattr(roles, "role_of", lambda *args, **kwargs: roles.EDITOR)
    def fail(_course):
        raise RuntimeError("database unavailable")
    monkeypatch.setattr(roles, "_get_course_id_from_key", fail)
    cfg = _cfg({"alice": ["g10"]})
    assert roles.has_permission("alice", "edit_attendance", cfg, course="g10") is False


def test_database_role_lookup_error_does_not_grant_default_role(monkeypatch):
    def fail(_uid):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(roles, "_get_db_role", fail)
    cfg = {
        "attendance": {
            "rbac": {
                "default_role": roles.ADMIN,
                "local_users": {"known-operator": roles.EDITOR},
            }
        }
    }
    assert roles.role_of("unknown-operator", cfg) is None
    # An exact, explicitly mapped local principal remains a supported fallback.
    assert roles.role_of("known-operator", cfg) == roles.EDITOR


def test_local_cli_username_requires_explicit_rbac_mapping():
    cfg = {
        "attendance": {
            "rbac": {
                "default_role": roles.VIEWER,
                "local_users": {"operator-account": roles.ADMIN},
            }
        }
    }
    assert roles.role_of("operator-account", cfg) == roles.ADMIN
    assert roles.role_of("unknown-account", cfg) == roles.VIEWER
    assert roles.role_of(None, cfg) is None
