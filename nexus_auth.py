"""Shared validation for credentials returned by Nexus mobile sign-in."""

from __future__ import annotations

import re
from typing import Any


APP_USER_AGENT = (
    "Union-Nexus-MCP/0.2.0 "
    "(+https://github.com/VictorWong123/nexus-assignments-mcp)"
)
REQUIRED_FUNCTIONS = {
    "core_calendar_get_calendar_events", "core_course_get_contents",
    "core_course_get_enrolled_courses_by_timeline_classification",
    "core_webservice_get_site_info", "gradereport_overview_get_course_grades",
    "gradereport_user_get_grade_items", "mod_assign_get_assignments",
    "mod_assign_get_submission_status", "mod_forum_get_discussion_posts",
    "mod_forum_get_forum_discussions", "mod_forum_get_forums_by_courses",
    "mod_quiz_get_quizzes_by_courses",
}
PROFILE_FUNCTION = "core_user_get_users_by_field"
EXTERNAL_AUTH_SOURCES = {"saml2", "oidc", "oauth2", "shibboleth", "ldap"}


class NexusCredentialError(RuntimeError):
    """A Nexus credential did not prove the required identity and permissions."""


def validate_nexus_token(
    token: str, *, expected_user_id: int | None = None
) -> dict[str, Any]:
    from server import MoodleClient, NexusError, SITE

    try:
        info = MoodleClient(token=token).call("core_webservice_get_site_info")
    except NexusError:
        raise NexusCredentialError(
            "Nexus could not validate the sign-in credential"
        ) from None
    if (
        not isinstance(info, dict)
        or type(info.get("userid")) is not int
        or info["userid"] <= 0
        or not isinstance(info.get("siteurl"), str)
        or info["siteurl"].rstrip("/") != SITE
    ):
        raise NexusCredentialError("Nexus did not confirm the signed-in user")
    if expected_user_id is not None and info["userid"] != expected_user_id:
        raise NexusCredentialError("Nexus sign-in belongs to a different user")
    functions = info.get("functions")
    if not isinstance(functions, list):
        raise NexusCredentialError("Nexus did not confirm the available APIs")
    available = {
        item["name"]
        for item in functions
        if isinstance(item, dict) and isinstance(item.get("name"), str)
    }
    if not REQUIRED_FUNCTIONS.issubset(available):
        raise NexusCredentialError(
            "Nexus sign-in did not grant the APIs required by this MCP"
        )
    return info


def validate_nexus_enrollment(
    token: str, *, expected_user_id: int | None = None
) -> dict[str, Any]:
    """Validate the credential and return its stable Moodle identity and email."""
    from server import MoodleClient, NexusError

    info = validate_nexus_token(token, expected_user_id=expected_user_id)
    available = {
        item.get("name") for item in info["functions"] if isinstance(item, dict)
    }
    if PROFILE_FUNCTION not in available:
        raise NexusCredentialError("Nexus did not grant access to the signed-in profile")
    try:
        profiles = MoodleClient(token=token).call(
            PROFILE_FUNCTION, field="id", values=[info["userid"]]
        )
    except NexusError:
        raise NexusCredentialError("Nexus could not verify the signed-in profile") from None
    if (
        not isinstance(profiles, list)
        or len(profiles) != 1
        or not isinstance(profiles[0], dict)
        or profiles[0].get("id") != info["userid"]
    ):
        raise NexusCredentialError("Nexus returned a different signed-in profile")
    profile = profiles[0]

    def institutional_address(value: Any) -> str | None:
        if not isinstance(value, str):
            return None
        normalized = value.lower()
        local_name = normalized.removesuffix("@union.edu")
        if not re.fullmatch(r"[a-z0-9._-]{1,128}", local_name):
            return None
        if "@" in normalized and normalized != f"{local_name}@union.edu":
            return None
        return f"{local_name}@union.edu"

    site_address = institutional_address(info.get("username"))
    profile_address = institutional_address(profile.get("username"))
    email = profile.get("email")
    auth_source = profile.get("auth")
    if (
        site_address is None
        or profile_address != site_address
        or not isinstance(email, str)
        or email.lower() != site_address
        or not isinstance(auth_source, str)
        or auth_source.lower() not in EXTERNAL_AUTH_SOURCES
    ):
        raise NexusCredentialError("Nexus did not confirm the institutional email")
    return {"userid": info["userid"], "email": site_address}
