"""Reading the workflow environment.

The PR number is the thing that goes wrong. It is not an environment variable; it lives
in the event payload, in a different place per event type. An Action that resolves it
incorrectly reviews the wrong PR, or silently reviews nothing.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from patchpilot.action.context import ActionContextError, load_context


def _env(tmp_path: Path, payload: dict[str, object] | None, **overrides: str) -> dict[str, str]:
    env = {
        "GITHUB_REPOSITORY": "acme/widgets",
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_WORKSPACE": str(tmp_path),
        "GITHUB_ACTIONS": "true",
    }
    if payload is not None:
        event_file = tmp_path / "event.json"
        event_file.write_text(json.dumps(payload), encoding="utf-8")
        env["GITHUB_EVENT_PATH"] = str(event_file)
    env.update(overrides)
    return env


class TestPullRequestNumber:
    def test_reads_pull_request_payload(self, tmp_path: Path) -> None:
        ctx = load_context(_env(tmp_path, {"pull_request": {"number": 42}}))
        assert ctx.ref.number == 42
        assert ctx.ref.owner == "acme" and ctx.ref.repo == "widgets"

    def test_reads_issue_payload_for_comment_events(self, tmp_path: Path) -> None:
        # issue_comment on a PR has no `pull_request` key at the top level.
        env = _env(tmp_path, {"issue": {"number": 7}}, GITHUB_EVENT_NAME="issue_comment")
        assert load_context(env).ref.number == 7

    def test_explicit_override_wins(self, tmp_path: Path) -> None:
        # workflow_dispatch has no PR payload at all; this is how a maintainer re-reviews.
        env = _env(tmp_path, {"pull_request": {"number": 42}}, PATCHPILOT_PR_NUMBER="99")
        assert load_context(env).ref.number == 99

    def test_missing_payload_is_a_clear_error(self, tmp_path: Path) -> None:
        with pytest.raises(ActionContextError, match="does not carry a pull request"):
            load_context(_env(tmp_path, None, GITHUB_EVENT_NAME="push"))

    def test_payload_without_a_number_is_a_clear_error(self, tmp_path: Path) -> None:
        with pytest.raises(ActionContextError, match="does not carry a pull request"):
            load_context(_env(tmp_path, {"pull_request": {"title": "no number here"}}))

    def test_corrupt_payload_does_not_crash(self, tmp_path: Path) -> None:
        event_file = tmp_path / "event.json"
        event_file.write_text("{not json", encoding="utf-8")
        env = _env(tmp_path, None)
        env["GITHUB_EVENT_PATH"] = str(event_file)
        with pytest.raises(ActionContextError):
            load_context(env)

    def test_missing_repository_names_the_real_problem(self, tmp_path: Path) -> None:
        env = _env(tmp_path, {"pull_request": {"number": 1}})
        env["GITHUB_REPOSITORY"] = ""
        with pytest.raises(ActionContextError, match="not a GitHub Actions run"):
            load_context(env)

    def test_malformed_repository_slug_is_rejected(self, tmp_path: Path) -> None:
        env = _env(tmp_path, {"pull_request": {"number": 1}}, GITHUB_REPOSITORY="widgets")
        with pytest.raises(ValueError, match="expected 'owner/repo'"):
            load_context(env)


class TestPrivilegedTrigger:
    def test_pull_request_target_is_flagged(self, tmp_path: Path) -> None:
        # The only trigger that hands repository secrets to a fork's diff. Supported,
        # because it is the only way a fork PR gets reviewed at all — but never silent.
        env = _env(tmp_path, {"pull_request": {"number": 3}}, GITHUB_EVENT_NAME="pull_request_target")
        assert load_context(env).privileged_fork_trigger is True

    def test_ordinary_pull_request_is_not_flagged(self, tmp_path: Path) -> None:
        env = _env(tmp_path, {"pull_request": {"number": 3}})
        assert load_context(env).privileged_fork_trigger is False


class TestActionManifest:
    """The manifest is a deliverable: a wrong permission block is a security bug."""

    def _manifest(self) -> str:
        root = Path(__file__).resolve().parent.parent
        return (root / "action.yml").read_text(encoding="utf-8")

    def _template(self) -> str:
        root = Path(__file__).resolve().parent.parent
        return (root / "patchpilot" / "action" / "workflow-template.yml").read_text(encoding="utf-8")

    def test_template_requests_least_privilege(self) -> None:
        template = self._template()
        assert "contents: read" in template
        assert "pull-requests: write" in template
        # Anything that could push, approve or administer must not appear.
        for forbidden in ("contents: write", "actions: write", "administration"):
            assert forbidden not in template

    def test_checkout_does_not_persist_credentials(self) -> None:
        # The default checkout leaves a usable push token in .git/config, inside a
        # workspace that now holds attacker-authored code.
        assert "persist-credentials: false" in self._manifest()

    def test_telemetry_artifact_is_always_uploaded(self) -> None:
        # When a review is thin, the funnel is the only thing that explains why.
        assert "if: always()" in self._manifest()
