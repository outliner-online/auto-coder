"""Ordinary conformance fixtures only; no live provider or generated programs."""

import json
import sqlite3
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

import pytest

from auto_coder.reviewer_ci_repeat import RepeatJob, ReviewerCIRepeat, repeat_continuation_due

HEAD = "a" * 40
RULE = RepeatJob("bounded-os", "owner/repo", 7, HEAD, 100, 20, ".github/workflows/ci.yml", "CI infrastructure / Verify bounded direct-runner OS acquisition", 1, 501, HEAD, "microsoft-unrelated-403", "REQ-006")


@dataclass
class NativeRepeat:
    rule: RepeatJob = RULE
    attempt: int = 1
    head: str = HEAD
    statuses: dict[int, str] = field(default_factory=dict)
    posts: list[str] = field(default_factory=list)
    reads: list[str] = field(default_factory=list)
    permission: bool = True
    lose_response: bool = False
    receipt_override: dict = field(default_factory=dict)
    job_override: dict = field(default_factory=dict)
    run_override: dict = field(default_factory=dict)
    peers: list[dict] = field(default_factory=list)
    before_post: object = None
    pending_attempts: tuple[int, ...] = ()

    def get_pull_request_head_sha_strict(self, *_args):
        return self.head

    def get_pull_request_metadata_strict(self, *_args):
        self.reads.append(f"/repos/{self.rule.repository}/pulls/{self.rule.pr_number}")
        repo = {"full_name": self.rule.repository}
        return {"number": self.rule.pr_number, "state": "open", "labels": [], "head": {"ref": "feature/ci", "sha": self.head, "repo": repo}, "base": {"repo": repo}}

    def authority_key_for(self, *_args, **_kwargs):
        if not self.permission:
            raise PermissionError("actions write unavailable")
        return "normal-controller-auth"

    def api_for(self, repository, *, required_permissions, **_kwargs):
        assert repository == self.rule.repository
        if required_permissions == {"actions": "write"} and not self.permission:
            raise PermissionError("actions write unavailable")
        assert required_permissions in ({"actions": "read"}, {"actions": "write"}, {"contents": "read"})
        return self

    def __call__(self, path, *, verb, **_kwargs):
        rule = self.rule
        if verb == "POST":
            assert path.endswith("/rerun") and "/actions/jobs/" in path
            if callable(self.before_post):
                self.before_post()
            self.posts.append(path)
            if self.lose_response:
                raise TimeoutError("unknown delivery")
            return None
        assert verb == "GET"
        self.reads.append(path)
        if path.endswith(f"/workflows/{rule.workflow_id}/runs"):
            assert _kwargs["query"] == {"branch": "feature/ci", "event": "pull_request", "page": 1, "per_page": 100}
            current = self(f"/runs/{rule.run_id}", verb="GET")
            return {"total_count": len(self.peers) + 1, "workflow_runs": [current, *self.peers]}
        if path.endswith(f"/runs/{rule.run_id}"):
            return {
                "id": rule.run_id,
                "workflow_id": rule.workflow_id,
                "run_number": 4,
                "path": rule.workflow_path,
                "head_sha": rule.head_sha,
                "run_attempt": self.attempt,
                "repository": {"full_name": rule.repository},
                "head_repository": {"full_name": rule.repository},
                "pull_requests": [{"number": rule.pr_number, "head": {"sha": rule.head_sha}}],
                "event": "pull_request",
                "status": "in_progress" if self.attempt in self.pending_attempts else "completed",
                **self.run_override,
            }
        if path.endswith("/jobs"):
            attempt = int(path.split("/")[-2])
            return {
                "total_count": 1,
                "jobs": [
                    {
                        "name": rule.job_name,
                        "id": 500 + attempt,
                        "run_id": rule.run_id,
                        "run_attempt": attempt,
                        "head_sha": rule.head_sha,
                        "status": "in_progress" if attempt in self.pending_attempts else "completed",
                        "conclusion": "success" if self.statuses.get(attempt, "success") == "success" else "failure",
                        **self.job_override,
                    }
                ],
            }
        if path.endswith("/logs"):
            attempt = int(path.split("/")[-2]) - 500
            return "AC_SCENARIO_RECEIPT: " + json.dumps(
                {
                    "repository": rule.repository,
                    "pr_number": rule.pr_number,
                    "head_sha": rule.head_sha,
                    "checkout_sha": rule.checkout_sha,
                    "scenario": rule.scenario,
                    "run_id": rule.run_id,
                    "job_id": 500 + attempt,
                    "attempt": attempt,
                    "status": self.statuses.get(attempt, "success"),
                    "executed": True,
                    **self.receipt_override,
                }
            )
        raise AssertionError(path)


def service(tmp_path: Path, native: NativeRepeat) -> ReviewerCIRepeat:
    job = native.rule
    return ReviewerCIRepeat(native, (job,), tmp_path / "repeat.sqlite3", job.repository, job.pr_number, job.head_sha, "adopted-context", (job.requirement_id,))


def request(rule: RepeatJob = RULE, **updates) -> str:
    job = rule
    raw = {"job": job.key, "scenario": job.scenario, "head_sha": job.head_sha, "context_identity": "adopted-context", "requirement_id": job.requirement_id, "reason": "REQ-006 requires repeated shared scenario execution", **updates}
    return json.dumps({"result": "REQUEST_CI_EVIDENCE", "ci_repeat_request": raw})


def test_authorized_repeat_and_original_credit(tmp_path):
    native = NativeRepeat()
    owner = service(tmp_path, native)
    packet = owner.request(request())
    assert packet["status"] == "accepted_pending"
    assert packet["requested_total"] == 2
    assert packet["attempts"][0]["checkout_sha"] == HEAD
    assert native.posts == ["/repos/owner/repo/actions/jobs/501/rerun"]
    native.attempt = 2
    packet = service(tmp_path, native).resume()[0]
    assert packet["status"] == "evidence_ready"
    assert [(item["job_id"], item["attempt"], item["status"]) for item in packet["attempts"]] == [(501, 1, "success"), (502, 2, "success")]
    assert "log_sha256" in packet["attempts"][1]
    assert len(native.posts) == 1


@pytest.mark.parametrize("race", ["prior_active", "newer_terminal", "last_read", "active_selected", "other_pr"])
def test_final_reviewer_send_revalidates_bound_run_without_discovering_a_replacement(tmp_path, monkeypatch, race):
    native = NativeRepeat()
    owner = service(tmp_path, native)
    detail = native(f"/runs/{RULE.run_id}", verb="GET")
    if race in {"prior_active", "other_pr"}:
        native.peers.append(dict(detail, id=99, run_number=3, run_attempt=2, status="in_progress", pull_requests=[{"number": 8 if race == "other_pr" else 7, "head": {"sha": HEAD}}]))
    elif race == "newer_terminal":
        native.peers.append(dict(detail, id=101, run_number=5))
    else:
        original = native.api_for

        def read(path, *, verb, **kwargs):
            result = native(path, verb=verb, **kwargs)
            if path.endswith("/runs/100") and any(call.endswith("/workflows/20/runs") for call in native.reads):
                if race == "last_read":
                    native.head = "d" * 40
                else:
                    result["status"] = "in_progress"
            return result

        monkeypatch.setattr(native, "api_for", lambda *args, **kwargs: (original(*args, **kwargs), read)[1])
    packet = owner.request(request())
    if race == "other_pr":
        assert packet["status"] == "accepted_pending"
        assert native.reads[-1] == "/repos/owner/repo/pulls/7"
        assert native.posts == ["/repos/owner/repo/actions/jobs/501/rerun"]
        return
    assert packet["status"] == ("stale" if race == "last_read" else "pending")
    assert not native.posts
    if race == "prior_active":
        native.peers.clear()
        assert owner.resume()[0]["status"] == "accepted_pending"
        assert native.posts == ["/repos/owner/repo/actions/jobs/501/rerun"]
    if race == "last_read":
        native.head = HEAD
        assert owner.resume()[0]["abandoned"] is True
        assert not native.posts


@pytest.mark.parametrize("race", [True, False])
def test_repeat_catalog_502_fallback_uses_the_same_final_fence(tmp_path, monkeypatch, race):
    import httpx

    native = NativeRepeat()
    original = native.api_for
    pages = []

    def read(path, *, verb, **kwargs):
        if path.endswith("/attempts/1/jobs"):
            query = kwargs["query"]
            pages.append((query["per_page"], query["page"]))
            if query["per_page"] == 100:
                httpx.Response(502, request=httpx.Request("GET", "https://api.github.com" + path)).raise_for_status()
            if query["page"] == 1:
                return {"total_count": 21, "jobs": [{"id": 1000 + i, "name": f"Other {i}"} for i in range(20)]}
            if race:
                prior = native("/runs/100", verb="GET")
                native.peers.append(dict(prior, id=98, run_number=2, run_attempt=3, status="queued"))
            return {**native(path, verb=verb, **kwargs), "total_count": 21}
        return native(path, verb=verb, **kwargs)

    monkeypatch.setattr(native, "api_for", lambda *args, **kwargs: (original(*args, **kwargs), read)[1])
    packet = service(tmp_path, native).request(request())
    assert pages == [(100, 1), (20, 1), (20, 2)]
    assert packet["status"] == ("pending" if race else "accepted_pending")
    assert native.posts == ([] if race else ["/repos/owner/repo/actions/jobs/501/rerun"])


@pytest.mark.parametrize("status", [403, 502])
def test_final_repeat_inventory_failure_releases_only_the_unsent_intent(tmp_path, monkeypatch, status):
    import httpx

    native = NativeRepeat()
    owner = service(tmp_path, native)
    original = native.api_for

    def read(path, *, verb, **kwargs):
        if path.endswith("/workflows/20/runs"):
            httpx.Response(status, request=httpx.Request("GET", "https://api.github.com" + path)).raise_for_status()
        return native(path, verb=verb, **kwargs)

    monkeypatch.setattr(native, "api_for", lambda *args, **kwargs: (original(*args, **kwargs), read)[1])
    packet = owner.request(request())
    assert packet["status"] == ("pending" if status == 502 else "environment_block")
    assert packet.get("permission_refused", False) is (status == 403)
    assert not native.posts
    monkeypatch.setattr(native, "api_for", original)
    assert owner.resume()[0]["status"] == "accepted_pending"
    assert native.posts == ["/repos/owner/repo/actions/jobs/501/rerun"]


@pytest.mark.parametrize("updates", [{"total": 4}, {"total": True}, {"total": None}, {"total": 1}, {"head_sha": "b" * 40}, {"context_identity": "old"}, {"scenario": "other"}, {"job": "other"}, {"requirement_id": "REQ-999"}, {"command": "irrelevant"}])
def test_only_bound_allowed_request_selects_job(tmp_path, updates):
    native = NativeRepeat()
    packet = service(tmp_path, native).request(request(**updates))
    assert packet["status"] == "request_rejected"
    assert native.posts == [] and native.reads == []


@pytest.mark.parametrize("status", ["setup_failure", "assertion_failure", "unknown"])
def test_setup_unknown_and_assertion_never_rerun_until_green(tmp_path, status):
    native = NativeRepeat(statuses={1: status})
    packet = service(tmp_path, native).request(request())
    assert packet["status"] == ("assertion_failure" if status == "assertion_failure" else "environment_block")
    assert packet["attempts"][0]["status"] == status
    assert native.posts == []


@pytest.mark.parametrize("override", [{"checkout_sha": "b" * 40}, {"attempt": 0}, {"job_id": 499}, {"scenario": "other"}, {"executed": False}])
def test_copied_or_wrong_checkout_receipt_is_not_credit(tmp_path, override):
    native = NativeRepeat(receipt_override=override)
    packet = service(tmp_path, native).request(request())
    assert packet["status"] == "environment_block"
    assert packet["attempts"][0]["status"] == "unknown"
    assert native.posts == []


def test_unknown_send_restart_deduplicates_even_changed_total_reason(tmp_path):
    native = NativeRepeat(lose_response=True)
    owner = service(tmp_path, native)

    def intent_already_committed():
        with sqlite3.connect(owner.path) as db:
            assert db.execute("SELECT attempt,job,state FROM sends").fetchall() == [(1, 501, "send_unknown")]
            assert len(db.execute("SELECT request,packet FROM requests").fetchall()) == 1

    native.before_post = intent_already_committed
    assert owner.request(request())["status"] == "send_unknown"
    restarted = service(tmp_path, native)
    assert restarted.request(request(total=3, reason="Need three"))["status"] == "send_unknown"
    assert restarted.resume()[0]["status"] == "send_unknown"
    assert len(native.posts) == 1
    native.attempt = 2
    native.before_post = None
    assert restarted.resume()[0]["status"] == "send_unknown"
    assert len(native.posts) == 2
    native.attempt = 3
    assert restarted.resume()[0]["status"] == "evidence_ready"
    assert len(native.posts) == 2


def test_pre_post_crash_never_resends(tmp_path):
    native = NativeRepeat()
    native.before_post = lambda: (_ for _ in ()).throw(KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        service(tmp_path, native).request(request())
    native.before_post = None
    assert service(tmp_path, native).resume()[0]["status"] == "send_unknown"
    assert native.posts == []


def test_missing_actions_write_and_stale_head_are_explicit(tmp_path):
    native = NativeRepeat(permission=False)
    assert service(tmp_path, native).request(request())["status"] == "environment_block"
    assert native.posts == []
    native.head = "b" * 40
    assert service(tmp_path, native).resume()[0]["status"] == "stale"
    assert native.posts == []


@pytest.mark.parametrize("override", [{"head_sha": "b" * 40}, {"path": ".github/workflows/other.yml"}, {"pull_requests": []}, {"workflow_id": 21}])
def test_run_native_identity_is_required(tmp_path, override):
    native = NativeRepeat(run_override=override)
    assert service(tmp_path, native).request(request())["status"] == "environment_block"
    assert native.posts == []


def test_non_rerun_job_from_earlier_attempt_is_never_new_evidence(tmp_path):
    native = NativeRepeat()
    owner = service(tmp_path, native)
    owner.request(request())
    native.attempt = 2
    native.job_override = {"run_attempt": 1}
    assert owner.resume()[0]["status"] == "environment_block"
    assert len(native.posts) == 1


def test_ordinary_text_and_unconfigured_service_never_authorize(tmp_path):
    native = NativeRepeat()
    owner = service(tmp_path, native)
    assert owner.request("Please run CI twice; see the PR comments") is None
    assert owner.request(json.dumps({"result": "PASS", "summary": request()})) is None
    disabled = ReviewerCIRepeat(native, (), tmp_path / "off.sqlite3", RULE.repository, 7, HEAD, "adopted-context", ("REQ-006",))
    assert disabled.request(request())["status"] == "request_rejected"
    assert disabled.prompt() == ""
    assert native.posts == []


def test_normal_continuation_reads_changed_evidence_once(tmp_path, monkeypatch):
    native = NativeRepeat()
    owner = service(tmp_path, native)
    monkeypatch.setattr("auto_coder.reviewer_ci_repeat.configured_repeat_service", lambda *_args: owner)
    owner.request(request())
    owner.changed(delivered=True)
    assert repeat_continuation_due(native, RULE.repository, 7, HEAD) is False
    native.attempt = 2
    assert repeat_continuation_due(native, RULE.repository, 7, HEAD) is True
    assert '"attempt": 2' in owner.prompt()
    owner.changed(delivered=True)
    assert repeat_continuation_due(native, RULE.repository, 7, HEAD) is False


def test_policy_file_is_explicit_opt_in(tmp_path):
    from auto_coder.reviewer_ci_repeat import load_repeat_jobs
    from tests.test_reviewer_ci_profiles import POLICY

    path = tmp_path / "policy.toml"
    assert load_repeat_jobs(path) == ()
    lines = ["[[jobs]]"] + [f"{key} = {str(value).lower() if type(value) is bool else json.dumps(value)}" for key, value in asdict(POLICY).items()]
    path.write_text("\n".join(lines))
    assert load_repeat_jobs(path) == (POLICY,)


def test_delayed_post_response_cannot_overwrite_newer_evidence_or_acknowledge_it(tmp_path):
    native = NativeRepeat()
    owner = service(tmp_path, native)

    def later_observer():
        native.attempt = 2
        assert service(tmp_path, native).resume()[0]["status"] == "evidence_ready"

    native.before_post = later_observer
    delivered_packet = owner.request(request())
    assert delivered_packet["status"] == "accepted_pending"
    with sqlite3.connect(owner.path) as db:
        stored = json.loads(db.execute("SELECT packet FROM requests").fetchone()[0])
    assert stored["status"] == "evidence_ready"
    owner.acknowledge([delivered_packet])
    assert service(tmp_path, native).changed() is True
    assert len(native.posts) == 1


def test_same_native_job_cannot_be_sent_again_under_another_policy_key(tmp_path):
    native = NativeRepeat()
    owner = service(tmp_path, native)
    owner.request(request())
    alias = replace(RULE, key="same-native-job")
    second = ReviewerCIRepeat(native, (alias,), owner.path, RULE.repository, 7, HEAD, "adopted-context", (RULE.requirement_id,))
    assert second.request(request(alias))["status"] == "environment_block"
    assert len(native.posts) == 1


def test_unavailable_durable_state_cannot_authorize_post(tmp_path, monkeypatch):
    native = NativeRepeat()
    owner = service(tmp_path, native)

    def unavailable():
        raise sqlite3.OperationalError("state is unavailable")

    monkeypatch.setattr(owner, "_db", unavailable)
    packet = owner.request(request())
    assert packet["status"] == "environment_block"
    assert "Durable CI evidence state unavailable" in packet["reason"]
    assert native.posts == []


def test_observed_head_change_permanently_abandons_original_work(tmp_path):
    native = NativeRepeat()
    owner = service(tmp_path, native)
    owner.request(request(total=3))
    native.head = "b" * 40
    assert owner.resume()[0]["status"] == "stale"
    native.head = HEAD
    native.attempt = 2
    packet = service(tmp_path, native).resume()[0]
    assert packet["status"] == "stale" and packet["abandoned"] is True
    assert len(native.posts) == 1


@pytest.mark.parametrize("http_status", [502, 401, 403])
def test_accepted_send_read_failures_preserve_intent_and_reconcile_exact_attempt(tmp_path, monkeypatch, http_status):
    import httpx

    native = NativeRepeat()
    owner = service(tmp_path, native)
    assert owner.request(request())["status"] == "accepted_pending"
    native.attempt = 2
    native.pending_attempts = (2,)
    original = native.api_for
    # Both large and fallback pages fail on the two 502 observations.
    errors = [http_status] * (4 if http_status == 502 else 2)

    def read(path, *, verb, **kwargs):
        if verb == "GET" and path.endswith("/attempts/2/jobs") and errors:
            response = httpx.Response(errors.pop(), request=httpx.Request("GET", "https://api.github.com" + path))
            raise httpx.HTTPStatusError("Native attempt catalog unavailable", request=response.request, response=response)
        return native(path, verb=verb, **kwargs)

    monkeypatch.setattr(native, "api_for", lambda *args, **kwargs: (original(*args, **kwargs), read)[1])
    for _ in range(2):
        packet = owner.resume()[0]
        assert packet["status"] == ("accepted_pending" if http_status == 502 else "environment_block")
        assert packet["attempts"][0]["status"] == "success"
        assert packet.get("permission_refused", False) is (http_status in {401, 403})
        assert len(native.posts) == 1
    native.pending_attempts = ()
    packet = owner.resume()[0]
    assert packet["status"] == "evidence_ready"
    assert [(item["attempt"], item["job_id"]) for item in packet["attempts"]] == [(1, 501), (2, 502)]
    assert len(native.posts) == 1
