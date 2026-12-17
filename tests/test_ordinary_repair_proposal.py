"""Real ordinary producer/coordinator proposals remain pre-effect evidence."""

import copy
import hashlib
import json
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from auto_coder import pr_processor
from auto_coder.adversarial_validator import AdversarialValidationFinding, AdversarialValidationResult, _requirement_manifest_identity
from auto_coder.canonical_pr_blocker_ledger import CanonicalPRBlockerLedger
from auto_coder.cloud_provider_instructions import CloudTaskOperation, prepare_cloud_task
from auto_coder.codex_cloud_client import _codex_followup_state_path
from auto_coder.codex_wham_client import CodexWhamClient
from auto_coder.codex_work_accounting import CodexWorkAccounting
from auto_coder.github_app_reviewer import GitHubAppReviewer, ReviewerAppConfig
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.issue_context import IssueOracleResolution
from auto_coder.managed_implementation_contract import ManagedImplementationContracts
from auto_coder.ordinary_correction_references import CanonicalCorrectionContext
from auto_coder.ordinary_repair_proposal import FIELD, PreparedOrdinaryProposal, ordinary_requirement_texts, render_ordinary_repair
from auto_coder.ordinary_source_birth import FIELD as BIRTHS_FIELD
from auto_coder.pr_repair import resolve_existing_pr_repair_target
from auto_coder.util.gh_cache import GitHubClient
from tests.test_legacy_review_source_evidence import ordinary  # noqa: F401
from tests.test_scoped_review_followup import HEAD, PR, REPO, TASK


@pytest.fixture
def prospective(ordinary, monkeypatch, request):
    _run, old, new, wham, github, incarnation = ordinary
    live = github.get_pull_request_metadata_strict.return_value
    live["base"]["repo"]["full_name"] = REPO
    path = Path.home() / "ordinary-proposal-ledger.sqlite"
    monkeypatch.setattr("auto_coder.canonical_pr_blocker_ledger.default_canonical_pr_blocker_db_path", lambda: path)
    ledger = CanonicalPRBlockerLedger()
    reviews, roots, threads, posts = {}, [], [], []
    selected = [old]
    control = getattr(request, "param", "shared-requirement")
    shared = control != "separate-requirements"
    managed = ManagedImplementationContracts(github).resolve_pr(REPO, PR)
    adopted = IssueOracleResolution(managed_contract=managed).adopted_identity
    manifest_identity = _requirement_manifest_identity(managed.artifact.manifest.requirements, adopted)
    requirement_text = managed.artifact.manifest.requirements[0].text

    class Port:
        def request(self, method, url, **kwargs):
            try:
                return self.dispatch(method, url, **kwargs)
            except KeyError as exc:
                pytest.fail(f"Incomplete captured publisher operation {method} {url}: {exc}")

        def dispatch(self, method, url, **kwargs):
            route = url.removeprefix("https://api.github.com")
            if route == "/app":
                data = {"slug": "bot", "id": 4765828}
            elif route.endswith("/installation"):
                data = {"id": 77}
            elif route.endswith("/access_tokens"):
                data = {"token": "offline", "expires_at": "2099-01-01T00:00:00Z"}
            elif route == f"/repos/{REPO}/pulls/{PR}":
                data = live
            elif route.endswith("/files?per_page=100&page=1"):
                data = [{"filename": f"src/boundary_{number}.py", "patch": "@@ -1 +1 @@\n-old\n+new"} for number in (1, 2)]
            elif method == "POST" and route.endswith("/reviews"):
                sent = kwargs["json"]
                assert len(sent["comments"]) == 1
                identity = 501 + len(reviews)
                actor = {"id": 7, "login": "bot[bot]", "type": "Bot"}
                reviews[identity] = {"id": identity, "body": sent["body"], "commit_id": sent["commit_id"], "state": "CHANGES_REQUESTED", "user": actor, "submitted_at": "2026-01-01T00:00:00Z", "performed_via_github_app": {"id": 4765828}}
                root = selected[0].comments[0]
                root.body, root.author_login = sent["comments"][0]["body"], "bot[bot]"
                roots.append({**sent["comments"][0], "id": root.database_id, "pull_request_review_id": identity, "user": actor, "commit_id": HEAD, "original_commit_id": HEAD, "in_reply_to_id": None, "created_at": root.created_at, "updated_at": root.updated_at})
                threads.append(selected[0])
                data = {"id": identity}
            elif "/reviews/" in route:
                suffix = route.split("/reviews/", 1)[1]
                identity = int(suffix.split("/", 1)[0])
                data = [root for root in roots if root["pull_request_review_id"] == identity] if "/comments?" in suffix else reviews[identity]
            elif route.endswith("/comments?per_page=100&page=1"):
                data = roots
            else:
                pytest.fail(f"Unexpected publisher port: {method} {route}")
            return httpx.Response(200, json=data, request=httpx.Request(method, url))

    key = path.with_suffix(".pem")
    key.write_text("offline-key")
    monkeypatch.setattr("auto_coder.github_app_reviewer.jwt.encode", lambda *_a, **_k: "offline-jwt")
    publisher = GitHubAppReviewer(ReviewerAppConfig("4765828", "client", key), client=Port())
    for number, thread in enumerate((old, new), 1):
        selected[0] = thread
        requirement = "#9/REQ-001" if shared else f"#9/REQ-00{number}"
        finding = AdversarialValidationFinding(
            requirement_id=requirement,
            finding_identity=f"ordinary-proposal-{number}",
            violated_requirement=requirement_text if shared else f"Preserve invariant {number}",
            required_behavior=f"Correct only distinct boundary {number}",
            actual_behavior=f"Boundary {number} fails for input {number}",
            evidence=f"Failing independent oracle {number}",
            counterexample=f"Input {number} reaches boundary {number}",
            reachability=f"src/boundary_{number}.py:1",
            anchor_path=f"src/boundary_{number}.py",
            anchor_line=1,
        )
        context = CanonicalCorrectionContext(api_origin="https://api.github.com", repository=REPO, pr_number=PR, head_sha=HEAD, base_sha="b" * 40, validation_snapshot=f"ordinary-producer-{number}", requirement_manifest_identity=manifest_identity)
        result = AdversarialValidationResult(result="NEEDS_FIX", findings=[finding], attempt_id=f"ordinary-producer-{number}", correction_reference_context=context)
        published = publisher.publish(REPO, PR, HEAD, result, ledger=ledger, operation_id=f"ordinary-producer-{number}")
        assert published.success, published
    github.get_pr_review_threads_strict.side_effect = lambda *_: threads
    github._credential_for.return_value = SimpleNamespace(token="offline")

    def native_review(*args, **kwargs):
        identity = int(args[1].rsplit("/", 1)[1])
        return httpx.Response(200, json=reviews[identity], request=httpx.Request("GET", args[1]))

    monkeypatch.setattr("auto_coder.util.gh_cache._strict_request", native_review)
    github.get_pr_review_strict.side_effect = lambda repo, pr, identity: GitHubClient.get_pr_review_strict(github, repo, pr, identity)
    native = CodexWhamClient(base_url="https://codex.invalid/backend-api/wham")
    monkeypatch.setattr(native, "_get_headers", lambda: {"Authorization": "offline"})

    def captured(url, *, headers, json, timeout):
        assert url == "https://codex.invalid/backend-api/wham/tasks"
        posts.append(json)
        return httpx.Response(502, request=httpx.Request("POST", url))

    monkeypatch.setattr("auto_coder.codex_wham_client.httpx.post", captured)
    wham.send_follow_up.side_effect = native.send_follow_up

    def run(selected_threads):
        return pr_processor._delegate_cloud_review_thread_repair(REPO, live, github, selected_threads, allow_no_commit_checkpoint=False)

    slots = ImplementationSlotRepository(REPO, 1)
    owner = ImplementationOwner("issue", 9)
    born = slots._read()[owner.key][CodexWorkAccounting._FIELD][BIRTHS_FIELD]
    assert len(born) == 2 and all(row["seal"] and len(row["seal"]["native_membership"]) == 1 for row in born.values())
    from auto_coder import ordinary_repair_proposal as producer

    if control == "legacy-empty-text":
        with monkeypatch.context() as legacy:
            legacy.setattr(producer, "ordinary_requirement_texts", lambda *_args: {})
            run((old,))
    else:
        run((old,))
    assert len(posts) == 1
    stage = producer.stage_ordinary_proposal
    stage_errors = []

    def observed_stage(*args, **kwargs):
        try:
            return stage(*args, **kwargs)
        except Exception as exc:
            stage_errors.append(f"{type(exc).__name__}: {exc}")
            raise

    monkeypatch.setattr(producer, "stage_ordinary_proposal", observed_stage)
    return SimpleNamespace(run=run, old=old, new=new, github=github, ledger=ledger, slots=slots, owner=owner, incarnation=incarnation, live=live, posts=posts, reviews=reviews, contract_identity=manifest_identity, stage_errors=stage_errors)


def stored(env):
    return copy.deepcopy(env.slots._read()[env.owner.key][CodexWorkAccounting._FIELD].get(FIELD, {}))


def register_covering(env, name):
    from auto_coder.codex_work_reconstruction import production_codex_reconstructor

    reconstructor = production_codex_reconstructor(REPO, 9)
    accounting = CodexWorkAccounting(env.slots, reconstructor.consistency_ids)
    accounting.reconcile_from_receipt(env.owner, env.incarnation, reconstructor.reconstruct())
    accounting.register(env.owner, env.incarnation, logical_operation_id=name, kind="repair", source_request_id=name, task_id=TASK)


def test_controller_stages_exact_single_ordinary_proposal_without_claim_or_send(prospective):
    env = prospective
    old_native = _codex_followup_state_path(REPO).read_bytes()
    before = env.slots._read()[env.owner.key][CodexWorkAccounting._FIELD]
    state_path = pr_processor._cloud_review_repair_state_path(REPO)
    feedback_before = state_path.read_bytes()
    assert stored(env) == {}
    held = env.run((env.old, env.new))
    assert not held.delivered and len(env.posts) == 1
    proposals = stored(env)
    assert len(proposals) == 1, env.stage_errors
    row = next(iter(proposals.values()))
    proposal = PreparedOrdinaryProposal(**row["proposal"])
    request = proposal.validate()
    assert proposal.revision == row["revision"]
    assert (proposal.task_id, proposal.owner_issue, proposal.owner_incarnation, proposal.launch_identity, proposal.contract_identity) == (TASK, 9, env.incarnation, "launch-9", env.contract_identity)
    assert len(request.members) == len(proposal.older) == 1
    assert request.members[0].source_id == 110
    old_capture = json.loads(proposal.older[0].capture_json)["request"]
    assert old_capture["members"][0]["source_id"] == 100
    assert request.members[0].requirements == tuple(old_capture["members"][0]["requirements"])
    assert "Correct only distinct boundary 2" in proposal.message
    assert "Correct only distinct boundary 1" not in proposal.message
    assert hashlib.sha256(proposal.prepared_task.encode()).hexdigest() == proposal.wire_sha256
    assert proposal.prepared_task == prepare_cloud_task(proposal.message, recipient="codex-cloud", operation=CloudTaskOperation.CONTINUATION, no_edit=False).prepared_task
    after = env.slots._read()[env.owner.key][CodexWorkAccounting._FIELD]
    assert after["operations"] == before["operations"]
    assert after[BIRTHS_FIELD] == before[BIRTHS_FIELD]
    assert _codex_followup_state_path(REPO).read_bytes() == old_native
    assert state_path.read_bytes() == feedback_before
    for _restart in range(2):
        env.run((env.old, env.new))
        assert stored(env) == proposals
        assert len(env.posts) == 1
        assert _codex_followup_state_path(REPO).read_bytes() == old_native


@pytest.mark.parametrize("change", ["missing-birth", "missing-capture", "missing-native", "wrong-owner", "wrong-head", "wrong-base", "edited-old", "edited-new", "missing-review", "resolved-source", "extra-native", "malformed-native", "extra-operation", "missing-coverage", "wrong-contract"])
def test_incomplete_or_changed_evidence_never_stages_or_sends(prospective, change):
    env = prospective
    path = _codex_followup_state_path(REPO)
    rows = json.loads(path.read_text())
    records = env.slots._read()
    accounting = records[env.owner.key][CodexWorkAccounting._FIELD]
    if change == "missing-birth":
        accounting[BIRTHS_FIELD].pop("ordinary-producer-2")
    elif change == "missing-capture":
        next(iter(rows.values())).pop("ordinary_provenance")
    elif change == "missing-native":
        rows = {}
    elif change == "wrong-owner":
        next(iter(rows.values()))["ordinary_provenance"]["owner_incarnation"] = "other-incarnation"
    elif change == "wrong-head":
        env.live["head"]["sha"] = "c" * 40
    elif change == "wrong-base":
        env.live["base"]["sha"] = "c" * 40
    elif change == "edited-old":
        env.old.comments[0].body += "\nChanged source version"
    elif change == "edited-new":
        env.new.comments[0].body += "\nChanged source version"
    elif change == "missing-review":
        env.reviews.pop(502)
    elif change == "resolved-source":
        env.new.is_resolved = True
    elif change == "extra-native":
        key, row = next(iter(rows.items()))
        extra = copy.deepcopy(row)
        extra["logical_identity"] = "unbound-extra"
        rows[hashlib.sha256(f"{TASK}\0unbound-extra".encode()).hexdigest()] = extra
    elif change == "malformed-native":
        rows["unknown-native"] = None
    elif change == "missing-coverage":
        accounting[BIRTHS_FIELD]["ordinary-producer-2"]["coverage"] = {}
    elif change == "wrong-contract":
        from auto_coder.strong_correction_scope import digest

        row = accounting[BIRTHS_FIELD]["ordinary-producer-2"]
        row["snapshot"]["context"]["requirement_manifest_identity"] = "unadopted-contract"
        row["revision"] = digest(row["snapshot"])
        row["sealed_revision"] = digest({"birth": row["revision"], "seal": row["seal"]})
    with env.slots._state_lock():
        env.slots._write(records)
    path.write_text(json.dumps(rows))
    if change == "extra-operation":
        register_covering(env, "extra-operation")
    before_native = path.read_bytes()
    for _restart in range(2):
        result = env.run((env.old, env.new))
        assert not result.delivered
        assert len(env.posts) == 1
        assert stored(env) == {}
        assert path.read_bytes() == before_native


def test_shared_renderer_is_pure_and_matches_prospectively_stored_wire(prospective):
    from auto_coder.bounded_repair_bundle import build_repair_handoff_bundle

    env = prospective
    env.run((env.old, env.new))
    encoded = next(iter(stored(env).values()))
    proposal = PreparedOrdinaryProposal(**encoded["proposal"])
    snapshot = env.ledger.get_snapshot("https://api.github.com", REPO, PR, require_retained_state=True)
    member = proposal.validate().members[0]
    bundle = build_repair_handoff_bundle(
        snapshot=snapshot, repo_name=REPO, pr_number=PR, head_branch="work-branch", base_branch="main", reviewed_head_sha=HEAD, requirement_manifest_revision="", target_blocker_ids=[member.blocker_id], requirement_texts=ordinary_requirement_texts(REPO, PR, env.github)
    )
    target = resolve_existing_pr_repair_target(REPO, env.live)
    before = env.slots.storage_path.read_bytes(), _codex_followup_state_path(REPO).read_bytes(), pr_processor._cloud_review_repair_state_path(REPO).read_bytes()
    for _iteration in range(2):
        rendered = render_ordinary_repair(target, [(env.new, env.new.comments[0], member.logical_identity)], bundle, env.github)
        assert rendered.message == proposal.message
        assert rendered.rendered_scope == proposal.rendered_scope
    assert before == (env.slots.storage_path.read_bytes(), _codex_followup_state_path(REPO).read_bytes(), pr_processor._cloud_review_repair_state_path(REPO).read_bytes())
    assert len(env.posts) == 1


def test_staged_payload_is_immutable_and_not_native_send_authority(prospective, monkeypatch):
    from auto_coder import ordinary_repair_proposal as producer
    from auto_coder.codex_cloud_client import CodexCloudClient
    from auto_coder.pr_repair import ExistingPrRepairTarget

    env = prospective
    env.run((env.old, env.new))
    before = stored(env)
    proposal = PreparedOrdinaryProposal(**next(iter(before.values()))["proposal"])
    target = ExistingPrRepairTarget(**json.loads(proposal.target_json))
    identities = tuple(member.logical_identity for member in proposal.validate().members)
    native = _codex_followup_state_path(REPO).read_bytes()
    assert CodexCloudClient(repo_name=REPO).send_existing_pr_followup(TASK, proposal.message, target, identities, github=env.github) is False
    assert len(env.posts) == 1 and _codex_followup_state_path(REPO).read_bytes() == native
    template = producer.get_prompt_template
    monkeypatch.setattr(producer, "get_prompt_template", lambda key: template(key) + "\nChanged wrapper wording")
    for _restart in range(2):
        env.run((env.old, env.new))
        assert stored(env) == before
        assert len(env.posts) == 1
        assert _codex_followup_state_path(REPO).read_bytes() == native
    with pytest.raises(ValueError, match="wire payload changed"):
        replace(proposal, prepared_task=proposal.prepared_task + " ").validate()
    with pytest.raises(ValueError, match="complete rendered request"):
        replace(proposal, message=proposal.message + " ").validate()


def test_later_covering_registration_cannot_renew_or_authorize_staged_request(prospective):
    env = prospective
    env.run((env.old, env.new))
    before = stored(env)
    native = _codex_followup_state_path(REPO).read_bytes()
    register_covering(env, "later-generic")
    for _restart in range(2):
        env.run((env.old, env.new))
        assert stored(env) == before
        assert len(env.posts) == 1
        assert _codex_followup_state_path(REPO).read_bytes() == native


@pytest.mark.parametrize("relation,actor", [("DISJOINT", 8), ("OVERLAP", 8), ("DISJOINT", 7), ("DISJOINT", 99)])
def test_real_native_pair_decision_does_not_replace_missing_ordinary_fence_binding(prospective, monkeypatch, relation, actor):
    import uuid

    from auto_coder.review_adjudication import AdjudicationLedger, Decision, RepairSeparation, render_decision
    from auto_coder.review_adjudication_github import AdjudicationContextStore, ReviewAdjudicationService
    from auto_coder.util.gh_cache import ReviewThreadComment

    env = prospective
    monkeypatch.setattr(pr_processor, "get_pr_review_allowlist_from_config", lambda **_: [7])
    monkeypatch.setattr(pr_processor, "get_review_adjudicator_allowlist_from_config", lambda **_: [7, 8])
    env.run((env.old, env.new))
    before = stored(env)
    proposal = PreparedOrdinaryProposal(**next(iter(before.values()))["proposal"])
    service = ReviewAdjudicationService(env.github, AdjudicationContextStore(pr_processor._adjudication_context_store_path()))
    snapshots = service.refresh(REPO, PR, env.live, (9,), (7,), (7, 8))
    context = next(snapshot.context for snapshot in snapshots if snapshot.context.root_comment_id == 110)
    decision = Decision(str(uuid.uuid4()), context.context_id, HEAD, context.contract_digest, "UPHOLD", "FIX", (), "An independent native decision about the complete retained scopes.", "chatgpt-assisted", repair_separation=RepairSeparation(proposal.revision, relation))
    env.new.comments.append(ReviewThreadComment(120, render_decision(decision), "native-adjudicator", actor, "User", "2026-01-04T00:00:00Z", "2026-01-04T00:00:00Z", 110))
    snapshots = service.refresh(REPO, PR, env.live, (9,), (7,), (7, 8))
    proof = next(snapshot.proof_context for snapshot in snapshots if snapshot.context.root_comment_id == 110)
    result = AdjudicationLedger(proof, proof_only=True).current(None, None, "native proof observation")
    if actor == 8:
        assert result.status.value == "APPLICABLE" and result.actual_actor_id == 8
    else:
        assert result.status.value != "APPLICABLE"
    native = _codex_followup_state_path(REPO).read_bytes()
    for _restart in range(2):
        env.run((env.old, env.new))
        assert len(env.posts) == 1
        assert stored(env) == before
        assert _codex_followup_state_path(REPO).read_bytes() == native


@pytest.mark.parametrize("prospective", ["legacy-empty-text"], indirect=True)
def test_complete_capture_flag_cannot_backfill_empty_historical_requirement_text(prospective):
    env = prospective
    native = _codex_followup_state_path(REPO).read_bytes()
    request = next(iter(json.loads(native).values()))["ordinary_provenance"]["request"]
    assert request["scope_disposition"] == "complete"
    bundle = env.ledger.get_repair_bundle(request["bundle_id"])
    assert bundle.blockers[0].requirement_texts == ("",)
    for _restart in range(2):
        env.run((env.old, env.new))
        assert stored(env) == {}
        assert len(env.posts) == 1
        assert _codex_followup_state_path(REPO).read_bytes() == native
    assert any("adopted Requirements" in error for error in env.stage_errors)


def test_two_controller_workers_only_stage_one_immutable_proposal(prospective):
    from concurrent.futures import ThreadPoolExecutor

    env = prospective
    native = _codex_followup_state_path(REPO).read_bytes()
    revision = env.slots.owner_activity_revision(env.owner)
    with ThreadPoolExecutor(max_workers=2) as workers:
        futures = [workers.submit(env.run, (env.old, env.new)) for _ in range(2)]
        for future in futures:
            assert not future.result(timeout=15).delivered
    assert len(stored(env)) == 1, env.stage_errors
    assert env.slots.owner_activity_revision(env.owner) == revision + 1
    assert len(env.posts) == 1
    assert _codex_followup_state_path(REPO).read_bytes() == native


@pytest.mark.usefixtures("_use_real_sleep")
def test_real_owner_lock_wait_rechecks_native_source_before_staging(prospective, monkeypatch):
    import multiprocessing
    import threading
    from concurrent.futures import ThreadPoolExecutor

    import auto_coder.runtime_locks as locks
    from auto_coder import ordinary_repair_proposal as producer
    from tests.test_scoped_final_authority import _hold_owner

    env = prospective
    context = multiprocessing.get_context("spawn")
    acquired, release = context.Event(), context.Event()
    at_stage, waiting = threading.Event(), threading.Event()
    holder = context.Process(target=_hold_owner, args=(str(env.slots.storage_path), acquired, release))
    stage, flock = producer.stage_ordinary_proposal, locks.fcntl.flock

    def gated(*args, **kwargs):
        at_stage.set()
        assert acquired.wait(10)
        return stage(*args, **kwargs)

    def observed(fd, operation):
        try:
            return flock(fd, operation)
        except BlockingIOError:
            if acquired.is_set():
                waiting.set()
            raise

    monkeypatch.setattr(producer, "stage_ordinary_proposal", gated)
    monkeypatch.setattr(locks.fcntl, "flock", observed)
    native = _codex_followup_state_path(REPO).read_bytes()
    with ThreadPoolExecutor(max_workers=1) as worker:
        future = worker.submit(env.run, (env.old, env.new))
        try:
            assert at_stage.wait(10)
            holder.start()
            assert acquired.wait(10)
            assert waiting.wait(10), "Staging did not compete on the real owner lock"
            env.new.comments[0].body += "\nNative source edited while the owner lock was held"
            release.set()
            assert not future.result(timeout=10).delivered
        finally:
            release.set()
            if holder.pid is not None:
                holder.join(10)
                if holder.is_alive():
                    holder.terminate()
                    holder.join(5)
                assert holder.exitcode == 0
    assert stored(env) == {}
    assert len(env.posts) == 1
    assert _codex_followup_state_path(REPO).read_bytes() == native
