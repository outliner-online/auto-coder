import base64
import unittest
from unittest.mock import MagicMock, patch

import httpx
import pytest

from auto_coder.dispatch_claim_store import DispatchOutcome
from auto_coder.pr_automation_guard import PENDING_LABEL_REASON, PRGuardDecision
from auto_coder.util.gh_cache import get_ghapi_client
from auto_coder.util.github_action import trigger_workflow_dispatch


@pytest.mark.parametrize(("allowed_effects", "expected_dispatches", "expected_updates"), [(0, 0, 0), (1, 1, 0), (2, 1, 1)])
def test_pending_label_fences_each_manual_dispatch_effect(allowed_effects, expected_dispatches, expected_updates):
    controller = MagicMock()
    api = controller.api_for.return_value
    rejection = httpx.HTTPStatusError("workflow trigger missing", request=httpx.Request("POST", "https://api.github.com"), response=httpx.Response(422))
    api.actions.create_workflow_dispatch.side_effect = [rejection, None]
    api.repos.get_content.return_value = {"content": base64.b64encode(b"name: CI\non:\n  push:\n").decode(), "sha": "workflow-sha"}
    paused = PRGuardDecision("paused", PENDING_LABEL_REASON)
    guard = MagicMock(side_effect=[PRGuardDecision("allowed")] * allowed_effects + [paused])
    with patch("time.sleep"):
        result = trigger_workflow_dispatch("owner/repo", "ci.yml", "feature", controller, new_effect_guard=guard)
    assert result.refusal == paused
    assert result.outcome is DispatchOutcome.REJECTED
    assert api.actions.create_workflow_dispatch.call_count == expected_dispatches
    assert api.repos.create_or_update_file_contents.call_count == expected_updates


class TestTriggerWorkflowDispatch(unittest.TestCase):
    def test_controller_credential_failure_never_uses_legacy_singleton(self):
        controller = MagicMock()
        controller.api_for.side_effect = RuntimeError("installation unavailable")
        with patch("auto_coder.util.github_action.GitHubClient.get_instance") as legacy:
            result = trigger_workflow_dispatch("owner/repo", "ci.yml", "main", controller)

        self.assertEqual(result.outcome, DispatchOutcome.INDETERMINATE)
        legacy.assert_not_called()

    @patch("auto_coder.util.github_action.GitHubClient")
    def test_trigger_workflow_dispatch_arguments(self, mock_gh_client_cls):
        # Setup
        mock_api = MagicMock()
        mock_gh_client_cls.get_instance.return_value.api_for.return_value = mock_api

        repo_name = "owner/repo"
        workflow_id = "ci.yml"
        ref = "main"

        # Execute
        trigger_workflow_dispatch(repo_name, workflow_id, ref, mock_gh_client_cls.get_instance.return_value)

        # Verify
        mock_gh_client_cls.get_instance.return_value.api_for.assert_called_once_with(repo_name, required_permissions={"actions": "write"})
        mock_api.actions.create_workflow_dispatch.assert_called_once()
        args, kwargs = mock_api.actions.create_workflow_dispatch.call_args

        # Verify positional args (owner, repo, workflow_id)
        self.assertEqual(args[0], "owner")
        self.assertEqual(args[1], "repo")
        self.assertEqual(args[2], "ci.yml")

        # Verify 'ref' is passed as keyword argument
        self.assertIn("ref", kwargs)
        self.assertEqual(kwargs["ref"], "main")

        # Ensure it was NOT passed positionally (should only be 3 args)
        self.assertEqual(len(args), 3, "Should not have 4th positional argument")

    @patch("auto_coder.util.github_action.GitHubClient")
    def test_trigger_workflow_dispatch_fallback(self, mock_gh_client_cls):
        # Setup
        mock_api = MagicMock()
        mock_gh_client_cls.get_instance.return_value.api_for.return_value = mock_api

        repo_name = "owner/repo"
        workflow_id = "ci.yml"
        ref = "feature-branch"

        # Mock create_workflow_dispatch to raise 422 first, then succeed. The
        # exception must carry a structured status_code: classification never
        # infers a status from free-form exception text (see
        # _extract_http_status_code).
        rejection = Exception("422 Unprocessable Entity")
        rejection.status_code = 422
        mock_api.actions.create_workflow_dispatch.side_effect = [rejection, None]  # First call fails  # Second call succeeds

        # Mock get_content to return file without workflow_dispatch
        import base64

        # Original content: only 'on: push'
        yaml_content = "name: CI\non:\n  push:\n    branches: [main]\n"
        encoded_content = base64.b64encode(yaml_content.encode("utf-8")).decode("utf-8")

        mock_api.repos.get_content.return_value = {"content": encoded_content, "sha": "sha123"}

        # Execute
        with patch("time.sleep"):
            result = trigger_workflow_dispatch(repo_name, workflow_id, ref, mock_gh_client_cls.get_instance.return_value)

        # Verify
        self.assertTrue(result)

        # Check create_workflow_dispatch called twice
        self.assertEqual(mock_api.actions.create_workflow_dispatch.call_count, 2)

        # Check get_content called
        mock_api.repos.get_content.assert_called_once_with("owner", "repo", ".github/workflows/ci.yml", ref=ref)

        # Check create_or_update_file_contents called
        mock_api.repos.create_or_update_file_contents.assert_called_once()
        call_kwargs = mock_api.repos.create_or_update_file_contents.call_args[1]

        self.assertEqual(call_kwargs["branch"], ref)
        self.assertEqual(call_kwargs["message"], f"Auto-Coder: Add workflow_dispatch trigger to {workflow_id}")
        self.assertEqual(call_kwargs["sha"], "sha123")

        # Verify content has workflow_dispatch
        new_content_decoded = base64.b64decode(call_kwargs["content"]).decode("utf-8")
        self.assertIn("workflow_dispatch:", new_content_decoded)

        requested_permissions = [call.kwargs["required_permissions"] for call in mock_gh_client_cls.get_instance.return_value.api_for.call_args_list]
        self.assertEqual(requested_permissions, [{"actions": "write"}, {"contents": "write", "workflows": "write"}])

    @patch("auto_coder.util.github_action.GitHubClient")
    def test_trigger_workflow_dispatch_duplicate_fix(self, mock_gh_client_cls):
        # Setup
        mock_api = MagicMock()
        mock_gh_client_cls.get_instance.return_value.api_for.return_value = mock_api

        repo_name = "owner/repo"
        workflow_id = "ci.yml"
        ref = "feature-branch"

        # Mock create_workflow_dispatch to raise 422 first, then succeed. The
        # exception must carry a structured status_code: classification never
        # infers a status from free-form exception text.
        rejection = Exception("422 Unprocessable Entity")
        rejection.status_code = 422
        mock_api.actions.create_workflow_dispatch.side_effect = [rejection, None]  # First call fails  # Second call succeeds

        # Mock get_content to return file with duplicate workflow_dispatch
        import base64

        # YAML with duplicate workflow_dispatch
        yaml_content = "name: CI\non:\n  workflow_dispatch:\n  workflow_dispatch:\n  push:\n    branches: [main]\n"
        encoded_content = base64.b64encode(yaml_content.encode("utf-8")).decode("utf-8")

        mock_api.repos.get_content.return_value = {"content": encoded_content, "sha": "sha123"}

        # Execute
        with patch("time.sleep"):
            result = trigger_workflow_dispatch(repo_name, workflow_id, ref, mock_gh_client_cls.get_instance.return_value)

        # Verify
        self.assertTrue(result)

        # Check create_or_update_file_contents called
        mock_api.repos.create_or_update_file_contents.assert_called_once()
        call_kwargs = mock_api.repos.create_or_update_file_contents.call_args[1]

        # Verify content has only one workflow_dispatch
        new_content_decoded = base64.b64decode(call_kwargs["content"]).decode("utf-8")
        self.assertEqual(new_content_decoded.count("workflow_dispatch:"), 1)

    @patch("auto_coder.util.github_action.GitHubClient")
    def test_trigger_workflow_dispatch_definite_rejection(self, mock_gh_client_cls):
        """A completed 4xx response (not a 422) is a definite rejection (REQ-005)."""
        mock_api = MagicMock()
        mock_gh_client_cls.get_instance.return_value.api_for.return_value = mock_api

        rejection = Exception("404 Not Found")
        rejection.status_code = 404
        mock_api.actions.create_workflow_dispatch.side_effect = rejection

        result = trigger_workflow_dispatch("owner/repo", "ci.yml", "main", mock_gh_client_cls.get_instance.return_value)

        self.assertFalse(result)
        self.assertEqual(result.outcome, DispatchOutcome.REJECTED)

    @patch("auto_coder.util.github_action.GitHubClient")
    def test_trigger_workflow_dispatch_indeterminate_on_transport_error(self, mock_gh_client_cls):
        """A transport-level failure (no HTTP status) is indeterminate, not rejected (REQ-005)."""
        mock_api = MagicMock()
        mock_gh_client_cls.get_instance.return_value.api_for.return_value = mock_api

        mock_api.actions.create_workflow_dispatch.side_effect = ConnectionResetError("connection reset by peer")

        result = trigger_workflow_dispatch("owner/repo", "ci.yml", "main", mock_gh_client_cls.get_instance.return_value)

        self.assertFalse(result)
        self.assertEqual(result.outcome, DispatchOutcome.INDETERMINATE)

    @patch("auto_coder.util.github_action.GitHubClient")
    def test_trigger_workflow_dispatch_ignores_misleading_status_text_in_transport_error(self, mock_gh_client_cls):
        """A transport-level exception (no structured HTTP status) must never be
        classified from its free-form text, even when that text happens to
        embed a misleading 'NNN <Reason>'-shaped substring (e.g. from a
        corrupted response header) that looks like an HTTP status line."""
        mock_api = MagicMock()
        mock_gh_client_cls.get_instance.return_value.api_for.return_value = mock_api

        transport_error = ConnectionError("illegal header line: bytearray(b'X-Error: 404 Not Found\\x00')")
        mock_api.actions.create_workflow_dispatch.side_effect = transport_error

        result = trigger_workflow_dispatch("owner/repo", "ci.yml", "main", mock_gh_client_cls.get_instance.return_value)

        self.assertFalse(result)
        self.assertEqual(result.outcome, DispatchOutcome.INDETERMINATE)

    @patch("auto_coder.util.github_action.GitHubClient")
    def test_trigger_workflow_dispatch_misleading_422_text_does_not_trigger_fallback(self, mock_gh_client_cls):
        """A transport-level exception whose message merely contains '422' text
        (no structured status) must not enter the workflow-file repair
        fallback or resend the dispatch."""
        mock_api = MagicMock()
        mock_gh_client_cls.get_instance.return_value.api_for.return_value = mock_api

        transport_error = ConnectionError("illegal header line: bytearray(b'X-Error: 422 Unprocessable Entity\\x00')")
        mock_api.actions.create_workflow_dispatch.side_effect = transport_error

        result = trigger_workflow_dispatch("owner/repo", "ci.yml", "main", mock_gh_client_cls.get_instance.return_value)

        self.assertFalse(result)
        self.assertEqual(result.outcome, DispatchOutcome.INDETERMINATE)
        mock_api.repos.get_content.assert_not_called()
        mock_api.repos.create_or_update_file_contents.assert_not_called()
        self.assertEqual(mock_api.actions.create_workflow_dispatch.call_count, 1)


class TestTriggerWorkflowDispatchRealHttpAdapter(unittest.TestCase):
    """Drives the real CachedGhApi/httpx boundary so classification is exercised
    against genuine httpx.HTTPStatusError objects rather than plain Exception
    strings, and against a request URL that itself embeds digits that could be
    mistaken for an HTTP status by a naive string search."""

    def _run_with_mock_transport(self, handler, repo_name, workflow_id="ci.yml", ref="main"):
        def _fake_get_caching_client():
            return httpx.Client(transport=httpx.MockTransport(handler))

        with (
            patch("auto_coder.util.gh_cache.get_caching_client", side_effect=_fake_get_caching_client),
            patch("auto_coder.util.github_action.GitHubClient") as mock_gh_client_cls,
        ):
            mock_gh_client_cls.get_instance.return_value.api_for.side_effect = lambda *_args, **_kwargs: get_ghapi_client("test-token")
            return trigger_workflow_dispatch(repo_name, workflow_id, ref, mock_gh_client_cls.get_instance.return_value)

    def test_503_with_numeric_repo_name_is_indeterminate_not_rejected(self):
        """A 503 response must classify as INDETERMINATE even though the request
        URL embeds a repo path segment ('404') that a naive digit search over
        the exception string could misattribute as the HTTP status."""

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertIn("/repos/owner/404/actions/workflows/ci.yml/dispatches", str(request.url))
            return httpx.Response(503, json={"message": "Service Unavailable"}, request=request)

        result = self._run_with_mock_transport(handler, "owner/404")

        self.assertFalse(result)
        self.assertEqual(result.outcome, DispatchOutcome.INDETERMINATE)

    def test_genuine_404_is_still_a_definite_rejection(self):
        """A real 404 HTTPStatusError from the adapter is still classified REJECTED,
        so the fix for the 503 misclassification does not blur real rejections."""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404, json={"message": "Not Found"}, request=request)

        result = self._run_with_mock_transport(handler, "owner/repo")

        self.assertFalse(result)
        self.assertEqual(result.outcome, DispatchOutcome.REJECTED)


if __name__ == "__main__":
    unittest.main()
