"""Fixed existing-job profile and normal target discovery conformance."""

import io
import json
import zipfile
from dataclasses import asdict, replace

import pytest

from auto_coder.reviewer_ci_profiles import DIRECT_RUNNER_OS, MEMBER, actual_checkout, direct_runner_os_evidence
from auto_coder.reviewer_ci_repeat import RepeatPolicy, ReviewerCIRepeat
from tests.test_reviewer_ci_repeat import HEAD, RULE, NativeRepeat, request

CHECKOUT = "c" * 40
PROFILE_RULE = replace(RULE, checkout_sha=CHECKOUT, evidence_profile=DIRECT_RUNNER_OS)
POLICY = RepeatPolicy(PROFILE_RULE.key, PROFILE_RULE.repository, PROFILE_RULE.workflow_id, PROFILE_RULE.workflow_path, PROFILE_RULE.job_name, PROFILE_RULE.scenario, PROFILE_RULE.requirement_id)
SCENARIO_OUTPUT = "\n".join(
    [
        "microsoft-unrelated-403: elapsed=112081.54978200002ms exit=0",
        "MICROSOFT_OVERLAP_FORBIDDEN_READY_REJECTED",
        "MICROSOFT_STALE_FORBIDDEN_OUTCOMES_REJECTED",
        "MICROSOFT_STALE_GENERIC_FAILURE_REJECTED",
        "MICROSOFT_UNRELATED_FIREFOX_LAUNCHED",
        "MICROSOFT_UNRELATED_403_READY",
    ]
)


class ProfileCI(NativeRepeat):
    """Script only native GitHub endpoints, never generated verification code."""

    def __init__(self, rule=PROFILE_RULE):
        super().__init__(rule=rule, head=rule.head_sha)
        self.output = SCENARIO_OUTPUT
        self.artifact_override = {}
        self.checkout = rule.checkout_sha
        self.discovery_calls = 0
        self.discovery_override = None
        self.log_padding = ""
        self.base = "b" * 40
        self.commit_override = {}
        self.cached_base = None
        self.ref_overrides = {}
        self.ref_reads = {}

    def get_pull_request_metadata_strict(self, *_args):
        return {
            "number": self.rule.pr_number,
            "state": "open",
            "labels": [],
            "merge_commit_sha": self.checkout,
            "head": {"sha": self.head, "ref": "feature/ci", "repo": {"full_name": self.rule.repository}},
            "base": {"ref": "main", "sha": self.cached_base or self.base, "repo": {"full_name": self.rule.repository}},
        }

    def native_job(self, attempt):
        result = super().__call__(f"/attempts/{attempt}/jobs", verb="GET")["jobs"][0]
        result["steps"] = [
            {"name": "Checkout code", "status": "completed", "conclusion": "success", "started_at": "2026-12-12T02:33:13Z", "completed_at": "2026-12-12T02:33:15Z"},
            {"name": "Exercise real isolated package acquisition", "status": "completed", "conclusion": "success", "started_at": "2026-12-12T02:35:27Z", "completed_at": "2026-12-12T02:45:55Z"},
            {"name": "Retain isolated acquisition evidence", "status": "completed", "conclusion": "success", "started_at": "2026-12-12T02:45:55Z", "completed_at": "2026-12-12T02:45:57Z"},
        ]
        return result

    def job_log(self, attempt):
        result = "\n".join(
            [
                "2026-12-12T02:33:14.9877925Z [command]/usr/bin/git log -1 --format=%H",
                f"2026-12-12T02:33:14.9903980Z {self.checkout if attempt == self.attempt else self.rule.checkout_sha}",
                *[f"2026-12-12T02:43:36.7637527Z {line}" for line in self.output.splitlines()],
                f"2026-12-12T02:45:57.0160094Z Artifact direct-runner-os-regression-{self.rule.run_id}-{attempt} successfully finalized. Artifact ID {900 + attempt}",
            ]
        )
        return self.log_padding + result

    def archive(self):
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(MEMBER, self.output)
        return output.getvalue()

    def __call__(self, path, *, verb, **kwargs):
        if verb == "POST":
            return super().__call__(path, verb=verb, **kwargs)
        if "/git/ref/" in path:
            ref = path.split("/git/ref/", 1)[1]
            self.ref_reads[ref] = self.ref_reads.get(ref, 0) + 1
            if ref in self.ref_overrides:
                override = self.ref_overrides[ref]
                return override(self.ref_reads[ref]) if callable(override) else override
            sha = {"heads/main": self.base, f"pull/{self.rule.pr_number}/head": self.head, f"pull/{self.rule.pr_number}/merge": self.checkout}[ref]
            return {"ref": f"refs/{ref}", "object": {"type": "commit", "sha": sha}}
        if "/git/commits/" in path:
            return {"sha": path.split("/")[-1], "parents": [{"sha": self.base}, {"sha": self.head}], **self.commit_override}
        if "/workflows/" in path and path.endswith("/runs") and "head_sha" in kwargs["query"]:
            self.discovery_calls += 1
            assert kwargs["query"]["head_sha"] == self.rule.head_sha
            assert kwargs["query"]["event"] == "pull_request"
            return self.discovery_override or {"total_count": 1, "workflow_runs": [super().__call__(f"/runs/{self.rule.run_id}", verb="GET")]}
        if "/attempts/" in path and path.endswith("/jobs"):
            return {"total_count": 1, "jobs": [self.native_job(int(path.split("/")[-2]))]}
        if path.endswith("/logs"):
            return self.job_log(int(path.split("/")[-2]) - 500)
        if "/artifacts/" in path:
            if path.endswith("/zip"):
                return self.archive()
            artifact_id = int(path.split("/")[-1])
            return {
                "id": artifact_id,
                "name": f"direct-runner-os-regression-{self.rule.run_id}-{artifact_id - 900}",
                "expired": False,
                "created_at": "2026-12-12T02:45:56Z",
                "size_in_bytes": len(self.archive()),
                "workflow_run": {"id": self.rule.run_id, "head_sha": self.rule.head_sha},
                **self.artifact_override,
            }
        return super().__call__(path, verb=verb, **kwargs)


def owner(tmp_path, native):
    return ReviewerCIRepeat(native, (POLICY,), tmp_path / "repeat.sqlite3", POLICY.repository, RULE.pr_number, HEAD, "adopted-context", (POLICY.requirement_id,))


def test_stable_allowlist_discovers_native_target_once_and_persists_checkout(tmp_path):
    native = ProfileCI()
    # A real job log beyond the old 256 KiB cap is supported and never put in prompts.
    native.log_padding = "2026-12-12T02:34:00Z unrelated setup output\n" * 55000
    acquired = owner(tmp_path, native).request(request())
    assert acquired["status"] == "accepted_pending"
    attempt = acquired["attempts"][0]
    assert attempt["checkout_sha"] == CHECKOUT
    assert attempt["artifact_id"] == 901 and attempt["artifact_member"] == MEMBER
    assert attempt["elapsed_ms"] == 112081.54978200002
    assert "unrelated setup output" not in owner(tmp_path, native).prompt()
    native.attempt = 2
    final = owner(tmp_path, native).resume()[0]
    assert final["status"] == "evidence_ready"
    assert [item["artifact_id"] for item in final["attempts"]] == [901, 902]
    assert native.discovery_calls == 1
    assert native.posts == ["/repos/owner/repo/actions/jobs/501/rerun"]


@pytest.mark.parametrize("override", [{"name": "direct-runner-os-regression-100-0"}, {"workflow_run": {"id": 99, "head_sha": HEAD}}, {"workflow_run": {"id": 100, "head_sha": "b" * 40}}, {"expired": True}, {"created_at": "2026-12-11T02:45:56Z"}])
def test_wrong_native_artifact_attempt_source_or_head_never_counts(tmp_path, override):
    native = ProfileCI()
    native.artifact_override = override
    packet = owner(tmp_path, native).request(request())
    assert packet["status"] == "environment_block"
    assert native.posts == []


@pytest.mark.parametrize(
    "output",
    [
        SCENARIO_OUTPUT.replace("MICROSOFT_UNRELATED_FIREFOX_LAUNCHED", ""),
        "MICROSOFT_UNRELATED_FIREFOX_LAUNCHED\n" + SCENARIO_OUTPUT.replace("MICROSOFT_UNRELATED_FIREFOX_LAUNCHED", ""),
        SCENARIO_OUTPUT + "\n" + SCENARIO_OUTPUT,
        SCENARIO_OUTPUT.replace("elapsed=112081.54978200002", "elapsed=610000"),
        SCENARIO_OUTPUT.replace("exit=0", "exit=1"),
        "green native job without scenario execution",
    ],
)
def test_missing_canned_or_failed_scenario_is_never_repeat_credit(tmp_path, output):
    native = ProfileCI()
    native.output = output
    packet = owner(tmp_path, native).request(request())
    assert packet["status"] in {"environment_block", "assertion_failure"}
    assert native.posts == []


def test_actual_checkout_must_remain_original_even_when_head_matches(tmp_path):
    native = ProfileCI()
    owner(tmp_path, native).request(request())
    native.attempt = 2
    native.checkout = "d" * 40
    packet = owner(tmp_path, native).resume()[0]
    assert packet["status"] == "environment_block"
    assert packet["attempts"][1]["status"] == "unknown"
    assert len(native.posts) == 1


def test_discovery_never_matches_timestamp_without_native_pr_identity(tmp_path):
    native = ProfileCI()
    native.run_override = {"pull_requests": []}
    packet = owner(tmp_path, native).request(request())
    assert packet["status"] == "environment_block"
    assert native.posts == []


def test_checkout_requires_native_step_and_command_output():
    native = ProfileCI()
    job = native.native_job(1)
    assert actual_checkout(job, native.job_log(1)) == CHECKOUT
    with pytest.raises(ValueError, match="No unique actual checkout"):
        actual_checkout(job, f"2026-12-12T02:34:00Z {CHECKOUT}")


def test_no_pass_from_log_alone(tmp_path):
    native = ProfileCI()
    native.archive = lambda: b"not an available official artifact"
    assert owner(tmp_path, native).request(request())["status"] == "environment_block"
    assert native.posts == []


def test_stable_configuration_needs_no_pr_or_run_ids(tmp_path):
    from auto_coder.reviewer_ci_repeat import load_repeat_jobs

    path = tmp_path / "repeat.toml"
    path.write_text("[[jobs]]\n" + "\n".join(f"{key} = {str(value).lower() if type(value) is bool else json.dumps(value)}" for key, value in asdict(POLICY).items()))
    assert load_repeat_jobs(path) == (POLICY,)


def test_read_only_preflight_cannot_create_an_execution_obligation(tmp_path):
    import sqlite3

    native = ProfileCI()
    inspection = owner(tmp_path, native).inspect(POLICY.key)
    assert inspection["status"] == "observed"
    assert inspection["binding"]["checkout_sha"] == CHECKOUT
    assert inspection["evidence"]["status"] == "success"
    assert native.posts == []
    with sqlite3.connect(tmp_path / "repeat.sqlite3") as db:
        assert db.execute("SELECT COUNT(*) FROM requests").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM sends").fetchone() == (0,)
    assert owner(tmp_path, native).request(request())["status"] == "accepted_pending"
    assert native.discovery_calls == 1 and len(native.posts) == 1


def test_profile_lost_post_response_restart_keeps_original_native_binding(tmp_path):
    native = ProfileCI()
    native.lose_response = True
    assert owner(tmp_path, native).request(request())["status"] == "send_unknown"
    assert owner(tmp_path, native).request(request(reason="Same requirement after restart"))["status"] == "send_unknown"
    assert len(native.posts) == 1 and native.discovery_calls == 1
    native.attempt = 2
    assert owner(tmp_path, native).resume()[0]["status"] == "evidence_ready"
    assert len(native.posts) == 1


@pytest.mark.parametrize("kind", ["exact", "synthetic", "wrong-parent", "wrong-commit", "wrong-pr"])
def test_native_checkout_proof_requires_exact_current_pr_head_or_merge_parents(tmp_path, kind):
    native = ProfileCI()
    if kind == "exact":
        native.checkout = HEAD
    elif kind == "wrong-parent":
        native.commit_override = {"parents": [{"sha": "d" * 40}, {"sha": HEAD}]}
    elif kind == "wrong-commit":
        native.commit_override = {"sha": "d" * 40}
    elif kind == "wrong-pr":
        native.get_pull_request_metadata_strict = lambda *_args: {"number": 8}
    inspection = owner(tmp_path, native).inspect(POLICY.key)
    if kind in {"exact", "synthetic"}:
        assert inspection["status"] == "observed"
        assert inspection["binding"]["base_sha"] == native.base
        assert inspection["binding"]["checkout_sha"] == native.checkout
    else:
        assert inspection["status"] == "environment_block"
        assert owner(tmp_path, native).request(request())["status"] == "environment_block"
    assert native.posts == []


def test_genuine_outliner_synthetic_parent_pair_is_admitted(tmp_path):
    native = ProfileCI(rule=replace(PROFILE_RULE, head_sha="5c0ef147c236d18997388cabcb42ef96088eda49", checkout_sha="27b11cf11084eada79ff143adcb095a8575047eb"))
    native.base = "7d6fb041419ac2085bd7b80efd4c606e6a2e0da6"
    native.cached_base = "127e5daef18015dac7bc9cbf43f50939e86ee22d"
    service = ReviewerCIRepeat(native, (POLICY,), tmp_path / "repeat.sqlite3", POLICY.repository, 7, native.head, "context", (POLICY.requirement_id,))
    packet = service.inspect(POLICY.key)
    assert packet["status"] == "observed"
    assert packet["binding"]["base_sha"] == "7d6fb041419ac2085bd7b80efd4c606e6a2e0da6"
    assert packet["binding"]["checkout_sha"] == "27b11cf11084eada79ff143adcb095a8575047eb"
    assert native.posts == []


@pytest.mark.parametrize("kind", ["missing", "wrong-merge", "wrong-type", "wrong-ref", "moving-base", "moving-head", "moving-merge", "wrong-order"])
def test_canonical_ref_checkout_proof_fails_closed(tmp_path, kind):
    native = ProfileCI()
    ref = "pull/7/merge"
    if kind == "missing":
        native.ref_overrides[ref] = {}
    elif kind == "wrong-order":
        native.commit_override = {"parents": [{"sha": native.head}, {"sha": native.base}]}
    elif kind.startswith("moving-"):
        ref = {"moving-base": "heads/main", "moving-head": "pull/7/head", "moving-merge": ref}[kind]
        original = {"heads/main": native.base, "pull/7/head": native.head, "pull/7/merge": native.checkout}[ref]
        native.ref_overrides[ref] = lambda read: {"ref": f"refs/{ref}", "object": {"type": "commit", "sha": original if read == 1 else "d" * 40}}
    else:
        native.ref_overrides[ref] = {"ref": "refs/pull/8/merge" if kind == "wrong-ref" else f"refs/{ref}", "object": {"type": "tag" if kind == "wrong-type" else "commit", "sha": "d" * 40 if kind == "wrong-merge" else native.checkout}}
    result = owner(tmp_path, native).inspect(POLICY.key)
    assert result["status"] == "environment_block"
    assert native.posts == []


def test_operator_paths_are_isolated_to_exact_experiment_target(tmp_path, monkeypatch):
    from auto_coder.reviewer_ci_repeat import configured_repeat_service

    policy, ledger = tmp_path / "isolated.toml", tmp_path / "isolated.sqlite3"
    policy.write_text("[[jobs]]\n" + "\n".join(f"{key} = {str(value).lower() if type(value) is bool else json.dumps(value)}" for key, value in asdict(POLICY).items()))
    monkeypatch.setenv("AUTO_CODER_CI_REPEAT_POLICY", str(policy))
    monkeypatch.setenv("AUTO_CODER_CI_REPEAT_LEDGER", str(ledger))
    monkeypatch.setenv("AUTO_CODER_CI_REPEAT_TARGET", f"{POLICY.repository}#7@{HEAD}")
    selected = configured_repeat_service(ProfileCI(), POLICY.repository, 7, HEAD, "context", ())
    assert selected.path == ledger and selected.jobs == (POLICY,)
    for repo, number, head in [(POLICY.repository, 8, HEAD), ("other/repo", 7, HEAD), (POLICY.repository, 7, "d" * 40)]:
        assert configured_repeat_service(ProfileCI(), repo, number, head, "context", ()).jobs == ()
    assert not ledger.exists()
    monkeypatch.delenv("AUTO_CODER_CI_REPEAT_LEDGER")
    with pytest.raises(ValueError, match="absolute policy/ledger paths"):
        configured_repeat_service(ProfileCI(), POLICY.repository, 7, HEAD, "context", ())
