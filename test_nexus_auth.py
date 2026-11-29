import unittest
from unittest.mock import patch

from nexus_auth import (
    PROFILE_FUNCTION,
    REQUIRED_FUNCTIONS,
    NexusCredentialError,
    validate_nexus_enrollment,
)


class FakeClient:
    site_info = {}
    profile = []

    def __init__(self, token):
        self.token = token

    def call(self, function, **kwargs):
        if function == "core_webservice_get_site_info":
            return self.site_info
        if function == PROFILE_FUNCTION:
            if kwargs != {"field": "id", "values": [404]}:
                raise AssertionError("profile lookup was not bound to the signed-in ID")
            return self.profile
        raise AssertionError(function)


class NexusEnrollmentValidationTest(unittest.TestCase):
    def setUp(self):
        FakeClient.site_info = {
            "userid": 404,
            "username": "student.name",
            "siteurl": "https://nexus.union.edu",
            "functions": [
                {"name": name} for name in REQUIRED_FUNCTIONS | {PROFILE_FUNCTION}
            ],
        }
        FakeClient.profile = [
            {
                "id": 404,
                "username": "student.name@union.edu",
                "email": "Student.Name@union.edu",
                "auth": "saml2",
            }
        ]

    def validate(self):
        with patch("server.MoodleClient", FakeClient):
            return validate_nexus_enrollment("a" * 32)

    def test_accepts_only_own_exact_institutional_identity(self):
        self.assertEqual(
            self.validate(),
            {"userid": 404, "email": "student.name@union.edu"},
        )
        FakeClient.site_info["username"] = "student.name@union.edu"
        self.assertEqual(
            self.validate(),
            {"userid": 404, "email": "student.name@union.edu"},
        )

    def test_rejects_profile_email_that_does_not_match_nexus_login(self):
        for email in ("other@union.edu", "student.name@gmail.com"):
            with self.subTest(email=email):
                FakeClient.profile[0]["email"] = email
                with self.assertRaisesRegex(
                    NexusCredentialError, "institutional email"
                ):
                    self.validate()

    def test_rejects_profile_login_mismatch_or_noninstitutional_auth(self):
        FakeClient.profile[0]["username"] = "other"
        with self.assertRaisesRegex(NexusCredentialError, "institutional email"):
            self.validate()
        FakeClient.profile[0]["username"] = "student.name"
        FakeClient.profile[0]["auth"] = "manual"
        with self.assertRaisesRegex(NexusCredentialError, "institutional email"):
            self.validate()

    def test_rejects_missing_profile_permission(self):
        FakeClient.site_info["functions"] = [
            {"name": name} for name in REQUIRED_FUNCTIONS
        ]
        with self.assertRaisesRegex(NexusCredentialError, "profile"):
            self.validate()


if __name__ == "__main__":
    unittest.main()
