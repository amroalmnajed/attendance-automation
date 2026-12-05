"""Small shared-password gate for the private Streamlit app.

Integrates with attendance.roles for RBAC permission checks.
"""
from __future__ import annotations

import hmac
import os

import streamlit as st
import yaml

from webapp.config import CONFIG_PATH


def _load_config() -> dict:
    """Load the attendance config."""
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except FileNotFoundError:
        return {}


def require_login() -> bool:
    """Render the login form until a user has supplied the configured password."""
    if st.session_state.get("authenticated"):
        return True

    expected = os.environ.get("WEBAPP_PASSWORD", "")
    st.title("Attendance Manager")
    if not expected or expected == "change-me":
        st.error("This app is not configured. Set a strong WEBAPP_PASSWORD in Streamlit secrets.")
        return False

    with st.form("login"):
        name = st.text_input("Your name", max_chars=100)
        password = st.text_input("Password", type="password")
        submitted = st.form_submit_button("Sign in", type="primary")

    if submitted:
        if hmac.compare_digest(password, expected):
            st.session_state["authenticated"] = True
            st.session_state["user_name"] = name.strip() or "webapp-user"
            st.rerun()
        else:
            st.error("Incorrect password.")
    return False


def get_authenticated_actor() -> str | None:
    """Return an actor ID set only by a trusted authentication integration.

    user_name is deliberately excluded: it is freely entered in the shared-
    password form and is display-only, not proof of identity. The current
    shared-password implementation never sets this value.
    """
    actor = st.session_state.get("authenticated_actor_id")
    if isinstance(actor, str) and actor.strip():
        return actor.strip()
    return None


def check_permission(permission: str, course: str | None = None) -> bool:
    """Check permission for a trusted actor; display names never confer roles."""
    view_permissions = {"view_attendance", "view_audit_log"}
    if permission in view_permissions:
        return True

    actor = get_authenticated_actor()
    if actor is None:
        st.error(
            "Attendance writes are disabled because this login does not establish "
            "an individual authenticated identity. Configure trusted per-user "
            "authentication before enabling WebApp writes."
        )
        return False

    from attendance.roles import has_permission
    return has_permission(actor, permission, _load_config(), course=course)


def require_write_access(*, dry_run: bool = False, course: str | None = None) -> bool:
    """Allow previews; deny real WebApp writes until a trusted actor is present."""
    if dry_run:
        return True
    if not st.session_state.get("authenticated"):
        st.error("Sign in before processing attendance.")
        return False
    return check_permission("edit_attendance", course=course)
