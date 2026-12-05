"""tests/test_webapp_auth.py — default-deny behavior for check_permission."""
from __future__ import annotations

import pytest


@pytest.fixture
def webapp_user(monkeypatch):
    """Set a webapp user name in session state and silence st.error."""
    import types

    import streamlit as st

    fake_state = {"authenticated": True, "user_name": "alice"}
    monkeypatch.setattr(st, "session_state", fake_state)
    monkeypatch.setattr(st, "error", lambda *a, **k: None)
    return "alice"


def _cfg_with_rbac(webapp_users=None):
    rbac = {
        "enabled": True,
        "roles": {"editor": {"telegram_ids": [123]}},
    }
    if webapp_users is not None:
        rbac["webapp_users"] = webapp_users
    return {"attendance": {"rbac": rbac}}


def test_unconfigured_user_cannot_edit(webapp_user, monkeypatch):
    from webapp import auth

    monkeypatch.setattr(auth, "_load_config", lambda: {})
    assert auth.check_permission("view_attendance") is True
    assert auth.check_permission("view_audit_log") is True
    assert auth.check_permission("edit_attendance") is False


def test_unconfigured_user_cannot_manage(webapp_user, monkeypatch):
    from webapp import auth

    monkeypatch.setattr(auth, "_load_config", lambda: {})
    assert auth.check_permission("manage_roster") is False
    assert auth.check_permission("manage_users") is False


def test_display_name_cannot_impersonate_configured_admin(webapp_user, monkeypatch):
    from webapp import auth

    monkeypatch.setattr(
        auth,
        "_load_config",
        lambda: _cfg_with_rbac(webapp_users={"alice": "admin", "Amro": "admin"}),
    )
    assert auth.check_permission("view_attendance") is True
    assert auth.check_permission("edit_attendance") is False
    assert auth.check_permission("manage_users") is False


def test_trusted_actor_is_used_for_rbac(webapp_user, monkeypatch):
    from webapp import auth
    from attendance import roles
    import streamlit as st

    st.session_state["authenticated_actor_id"] = "verified:alice"
    monkeypatch.setattr(auth, "_load_config", lambda: _cfg_with_rbac())
    calls = []
    monkeypatch.setattr(roles, "has_permission", lambda actor, permission, cfg, course=None: (
        calls.append((actor, permission, course)) or permission == "edit_attendance"
    ))
    assert auth.check_permission("edit_attendance", course="g10") is True
    assert calls == [("verified:alice", "edit_attendance", "g10")]


def test_write_gate_allows_preview_but_denies_unverified_actor(webapp_user, monkeypatch):
    from webapp import auth
    monkeypatch.setattr(auth, "_load_config", lambda: _cfg_with_rbac(webapp_users={"alice": "admin"}))
    assert auth.require_write_access(dry_run=True) is True
    assert auth.require_write_access(dry_run=False) is False


def test_unmapped_user_denied_write_when_rbac_configured(webapp_user, monkeypatch):
    from webapp import auth

    monkeypatch.setattr(
        auth,
        "_load_config",
        lambda: _cfg_with_rbac(webapp_users={"bob": "admin"}),
    )
    assert auth.check_permission("view_attendance") is True
    assert auth.check_permission("edit_attendance") is False
