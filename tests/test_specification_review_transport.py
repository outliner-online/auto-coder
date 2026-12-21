"""Registered complete-family producer through real Codex/CommandExecutor stdin.

GitHub boundaries are local native-evidence fixtures; no live provider is used.
The receiver only records bytes and returns an independently supplied response.
"""

import json
import os
import socket
from pathlib import Path

import pytest

from auto_coder.backend_manager import BackendManager
from auto_coder.codex_client import CodexClient
from auto_coder.invocation_process_supervisor import InvocationProcessSupervisor
from auto_coder.llm_backend_config import BackendConfig, LLMBackendConfiguration
from tests.test_specification_candidate_family import SubmittedGroup
from tests.test_specification_candidate_publication import PAIR, PRODUCT, SPEC, git

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("_use_real_commands", "_use_real_sleep")]
LIMIT = 98304


def no_network(*_args, **_kwargs):
    raise AssertionError("Network disabled in specification review test")


def install_receiver(tmp_path, monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    binary = tmp_path / "bin"
    binary.mkdir()
    (binary / "codex").symlink_to(Path(__file__).parent / "fixtures/specification_review_receiver.py")
    monkeypatch.setenv("PATH", str(binary) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("SPEC_RECEIVER_ROOT", str(tmp_path))
    backend = BackendConfig(name="inspection-alias", backend_type="codex", model="inert", options=["exec", "--json"], options_for_noedit=["exec", "--json", "--sandbox", "read-only"])
    config = LLMBackendConfiguration(backends={backend.name: backend})
    for module in ("codex_client", "backend_manager"):
        monkeypatch.setattr(f"auto_coder.{module}.get_llm_config", lambda: config)
    client = CodexClient(backend_name=backend.name, use_noedit_options=True, capture_final_message=True)

    class RecordingSupervisor(InvocationProcessSupervisor):
        """Observe receiver artifacts before the real runtime is cleaned up."""

        def run(self, request, **kwargs):
            result = super().run(request, **kwargs)
            runtime = Path(request.environment["TMPDIR"])
            for filename in ("invocations.jsonl", "input.bin"):
                source = runtime / filename
                if source.exists():
                    (tmp_path / filename).write_bytes(source.read_bytes())
            return result

    manager = BackendManager(backend.name, client, {backend.name: lambda: client}, automatic_session_resume=False, local_supervisor_factory=RecordingSupervisor)
    monkeypatch.setattr("auto_coder.cli_helpers.create_adversarial_validation_backend_manager", lambda **kwargs: manager)
    return manager


def family_candidate(tmp_path, large):
    env = SubmittedGroup(tmp_path, submit=False)
    with (env.product_root / "jobs.py").open("a") as stream:
        stream.write("# Source context: 再試行 😀 @source END-SOURCE\n")
    git(env.product_root, "add", "jobs.py")
    git(env.product_root, "commit", "-qm", "Multibyte source context")
    env.source = git(env.product_root, "rev-parse", "HEAD")
    # Submitted source and sibling artifacts are distinct, with late multibyte
    # content outside the Objective. Keep authoring within its existing bound.
    for n in (7, 17, 19, 23):
        env.native.issues[n]["title"] += f" 日本語 @{n}"
        env.native.issues[n]["body"] += "\n## Constraints\n" + (f"Original-{n} 雪😀 @owner\n" * (100 if large else 1)) + f"END-ORIGINAL-{n}\n"
    env.plan = env.authority.submit(PRODUCT, 7, "family-submission", pair=PAIR, groups=((17, 19), (23,)), capture_submission=True)
    sibling = env.publish((23,))
    group = env.publish((17, 19))
    documents = {}
    for binding in (sibling, group):
        for n in binding.members:
            env.spec_ref = "refs/heads/" + binding.head_ref
            text = git(env.spec_root, "show", f"{env.spec_ref}:changes/{n}.md") + "\n" + (f"Guidance-{n} 東京😀 @reader\n" * (750 if large else 1)) + f"END-SPEC-{n}\n"
            env.edit_spec(f"changes/{n}.md", text)
            documents[n] = text
    return env, sibling, group, documents


def response_for(env, head, *, wrong_head=False):
    return {
        "status": "ready",
        "documents": {},
        "findings": [],
        "choices": [],
        "source_evidence": [{"path": "jobs.py", "start_line": 2, "end_line": 2}],
        "family_review": {"plan_id": env.plan.plan_id, "repository": SPEC, "candidate_head": "f" * 40 if wrong_head else head, "children": [17, 19, 23], "selected": [17, 19], "ownership": "validated", "contradictions": "validated", "dependencies": "validated"},
    }


@pytest.mark.parametrize("large", [False, True])
async def test_registered_family_delivers_complete_evidence_over_real_stdin(tmp_path, monkeypatch, large):
    env, sibling, group, documents = family_candidate(tmp_path, large)
    head = git(env.spec_root, "rev-parse", group.head_ref)
    prior_finding = "Prior finding: preserve late constraints 雪😀 @reviewer END-FINDING"
    env.planning.reviewer.history.append((SPEC, group.pr_number, head, prior_finding))
    manager = install_receiver(tmp_path, monkeypatch)
    (tmp_path / "response.json").write_text(json.dumps(response_for(env, head)))

    # The legacy evaluator (also retained for unproven injected runners) must
    # reject this very producer before invoking its receiver in the large case.
    if large:

        def forbidden(_prompt):
            pytest.fail("Legacy over-budget runner was invoked")

        env.service.prompt_runner = forbidden
        before = len(env.planning.reviewer.history)
        legacy = await env.review(group)
        assert legacy.status == "deferred" and "98304-byte" in legacy.detail
        assert len(env.planning.reviewer.history) == before
        assert not (tmp_path / "input.bin").exists()

    env.service.prompt_runner = None
    ready = await env.review(group)
    assert ready.status == "ready", ready.detail
    payload = (tmp_path / "input.bin").read_bytes()
    assert (len(payload) > LIMIT) is large
    calls = [json.loads(line) for line in (tmp_path / "invocations.jsonl").read_text().splitlines()]
    assert len(calls) == 1
    assert calls[0][-1] == "-" and "exec" in calls[0]
    assert calls[0][calls[0].index("--sandbox") + 1] == "danger-full-access"
    # CommandExecutor replaces the CLI sandbox only after installing its real
    # read-only kernel policy. No test policy or fake settlement is substituted.
    assert calls[0][calls[0].index("--ask-for-approval") + 1] == "never"
    assert max(len(arg.encode()) for arg in calls[0]) < LIMIT
    assert manager._current_backend_name() == "inspection-alias"

    # Independent oracle: compare decoded evidence to original native inputs
    # and committed artifacts, never to the producer's serialized dictionary.
    canonical = (Path(__file__).resolve().parents[1] / "docs/prompts/auto-coder-issue-decomposition-preflight-prompt.revised.md").read_text()
    assert payload.count(canonical[canonical.index("### 5c.") : canonical.index("### 6.")].strip().encode()) == 1
    data = json.loads(payload.decode().split("Exact candidate input:\n", 1)[1])
    assert data["candidate_head"] == head == ready.ticket.identity.head_sha
    assert data["source_revision"] == env.source
    assert data["documents"] == {str(n): documents[n] for n in (17, 19)}
    previous_head = git(env.spec_root, "rev-parse", head + "^")
    assert data["previous_documents"] == {str(n): git(env.spec_root, "show", f"{previous_head}:changes/{n}.md") + "\n" for n in (17, 19)}
    assert data["findings"] == [prior_finding]
    assert data["owner_selection"] is None
    assert data["product_files"]["jobs.py"] == (env.product_root / "jobs.py").read_text()
    assert data["original_submitted_issues"] == [
        {
            "repository": PRODUCT,
            "issue_number": n,
            "native_issue_id": env.native.issues[n]["id"],
            "source_identity": f"managed-family-submission:family-submission:issue-id={env.native.issues[n]['id']}:updated-at={env.native.issues[n]['updated_at']}",
            "title": env.native.issues[n]["title"],
            "body": env.native.issues[n]["body"],
        }
        for n in (17, 19)
    ]
    assert data["members"] == [{"issue_number": n, "objective": env.plan.member(n).objective, "source_identity": env.plan.member(n).source_identity} for n in (17, 19)]
    family = data["family"]
    assert family["selected"] == [17, 19]
    for member in [family["parent"], *family["children"]]:
        assert member["native_id"] == env.native.issues[member["issue"]]["id"]
        assert member["objective"] == f"Deliver outcome {member['issue']}."
    assert family["sibling_contracts"] == [{"issue": 23, "repository": SPEC, "pr_number": sibling.pr_number, "reviewed_head": git(env.spec_root, "rev-parse", sibling.head_ref), "path": "changes/23.md", "document": documents[23]}]
    assert all(env.work.work(PRODUCT, n).adopted is None for n in (7, 17, 19, 23))


@pytest.mark.parametrize("failure", ["failure", "wrong-head", "unsupported", "missing-sibling", "quota-fallback", "invalid-options", "unavailable-backend"])
async def test_registered_transport_failure_never_creates_ready_receipt(tmp_path, monkeypatch, failure):
    env, sibling, group, _documents = family_candidate(tmp_path, True)
    head = git(env.spec_root, "rev-parse", group.head_ref)
    manager = install_receiver(tmp_path, monkeypatch)
    client = manager._get_or_create_client("inspection-alias")
    (tmp_path / "response.json").write_text(json.dumps(response_for(env, head, wrong_head=failure == "wrong-head")))
    if failure == "failure":
        monkeypatch.setenv("SPEC_RECEIVER_MODE", "failure")
    elif failure == "unsupported":
        monkeypatch.setattr(client, "supports_non_argv_prompt", False)
    elif failure == "missing-sibling":
        git(env.spec_root, "update-ref", "-d", "refs/heads/" + sibling.head_ref)
    elif failure == "invalid-options":
        client.config_backend.options_for_noedit = ["exec", "-"]
    elif failure == "unavailable-backend":
        monkeypatch.setattr("auto_coder.cli_helpers.create_adversarial_validation_backend_manager", lambda **kwargs: None)
    elif failure == "quota-fallback":
        monkeypatch.setenv("SPEC_RECEIVER_MODE", "quota")

        # Even a Codex-named alias cannot grant stdin support to another client.
        class ArgvOnly:
            def _run_llm_cli(self, *_args, **_kwargs):
                pytest.fail("Oversized fallback reached argv-only client")

        manager._all_backends.append("codex")
        manager._factories["codex"] = ArgvOnly
    env.service.prompt_runner = None
    result = await env.review(group)
    assert result.status == "deferred", result
    assert not env.planning.reviewer.history
    assert env.service.state.history(group.binding_id) == ()
    assert all(env.work.work(PRODUCT, n).adopted is None for n in (7, 17, 19, 23))
    if failure in {"unsupported", "missing-sibling", "invalid-options", "unavailable-backend"}:
        assert not (tmp_path / "input.bin").exists()
    if failure in {"unsupported", "quota-fallback"}:
        assert "argv budget" in result.detail
    if failure in {"failure", "wrong-head", "quota-fallback"}:
        assert len((tmp_path / "invocations.jsonl").read_text().splitlines()) == 1
    if failure == "failure":
        assert "inert receiver delivery failure" in result.detail
    if failure == "invalid-options":
        assert "conflicting task-input source" in result.detail
    if failure == "unavailable-backend":
        assert "No read-only specification backend" in result.detail
    if failure == "wrong-head":
        assert "different submission or S revision" in result.detail
