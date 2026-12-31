"""Every server-produced next-action target must resolve to a real UI route."""
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from jobs.action_resolver import _target_route


UI_ROUTE_PATTERNS = (
    r"^/app/buyer/orders/\d+\?type=request$",
    r"^/app/buyer/orders/\d+$",
    r"^/app/manager/jobs/\d+$",
    r"^/app/printer/jobs/\d+$",
    r"^/app/buyer$",
    r"^/app/printer$",
)

TARGET_CASES = {
    "accept_quote": r"^/app/buyer/orders/\d+\?type=request$",
    "upload_artwork": r"^/app/buyer/orders/\d+$",
    "approve_artwork": r"^/app/buyer/orders/\d+$",
    "confirm_delivery": r"^/app/buyer/orders/\d+$",
    "prepare_quote": r"^/app/manager/jobs/\d+$",
    "review_artwork": r"^/app/manager/jobs/\d+$",
    "dispatch_job": r"^/app/manager/jobs/\d+$",
    "reassign_job": r"^/app/manager/jobs/\d+$",
    "coordinate_delivery": r"^/app/manager/jobs/\d+$",
    "accept_job": r"^/app/printer/jobs/\d+$",
    "start_printing": r"^/app/printer/jobs/\d+$",
    "advance_production": r"^/app/printer/jobs/\d+$",
    "pass_qc": r"^/app/printer/jobs/\d+$",
    "mark_dispatched": r"^/app/printer/jobs/\d+$",
    "record_dispatch": r"^/app/manager/jobs/\d+$",
}


class ActionTargetRouteTests(SimpleTestCase):
    def setUp(self):
        self.job = SimpleNamespace(id=42, source_quote_request_id=7)

    def test_every_action_target_matches_an_existing_ui_route(self):
        import re

        with patch("jobs.action_resolver._assignment_id", return_value=99):
            for key, expected in TARGET_CASES.items():
                with self.subTest(key=key):
                    target = _target_route(key, self.job, "buyer")
                    self.assertIsNotNone(target)
                    self.assertRegex(target, expected)
                    self.assertTrue(
                        any(re.match(pattern, target) for pattern in UI_ROUTE_PATTERNS),
                        f"{key} target {target!r} does not match a UI route",
                    )

    def test_record_dispatch_targets_the_acting_roles_own_page(self):
        with patch("jobs.action_resolver._assignment_id", return_value=99):
            self.assertEqual(_target_route("record_dispatch", self.job, "manager"), "/app/manager/jobs/42")
            self.assertEqual(_target_route("record_dispatch", self.job, "printer"), "/app/printer/jobs/99")

    def test_the_quality_check_opens_the_managers_own_page(self):
        with patch("jobs.action_resolver._assignment_id", return_value=99):
            self.assertEqual(_target_route("pass_qc", self.job, "manager"), "/app/manager/jobs/42")

    def test_removed_legacy_targets_are_never_returned(self):
        with patch("jobs.action_resolver._assignment_id", return_value=99):
            targets = [
                _target_route(key, self.job, "buyer") for key in TARGET_CASES
            ]
        for target in targets:
            self.assertNotIn("/app/buyer/requests/", target)
            self.assertNotIn("/app/buyer/jobs/", target)
            self.assertNotIn("/app/manager/jobs?job=", target)
            self.assertNotIn("/app/printer?assignment=", target)
    def test_missing_request_or_assignment_falls_back_to_a_real_index(self):
        job_without_request = SimpleNamespace(id=42, source_quote_request_id=None)
        with patch("jobs.action_resolver._assignment_id", return_value=None):
            self.assertEqual(
                _target_route("accept_quote", job_without_request, "buyer"),
                "/app/buyer",
            )
            self.assertEqual(_target_route("accept_job", self.job, "printer"), "/app/printer")
