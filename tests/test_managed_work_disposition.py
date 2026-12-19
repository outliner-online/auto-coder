"""Exercise local operator entry points against reopened authorities and native product outcomes."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from auto_coder.cli_commands_management import management_group
from auto_coder.managed_work_disposition import ManagedWorkDisposition
from auto_coder.specification_repository import SpecificationPairStore
from auto_coder.specification_work_state import WorkConflict, WorkStateStore
from auto_coder.workflow_pr_binding import WorkflowPrBindingRepository
from tests.test_specification_work_state import HEAD, PAIR, PRODUCT, SPEC, seed


class OperatorNative:
    def __init__(self, pair=PAIR):
        self.pair = pair
        self.issues = {}
        self.rep_ids = {item.canonical_name: item.repository_id for item in (pair.implementation, pair.specification)}
        self.refs = {item.canonical_name: item.target_branch for item in (pair.implementation, pair.specification)}
        self.observed = []
        self.closed = False

    def api_for(self, repository, *, required_permissions, extra_headers):
        assert required_permissions == {"contents": "read"} and extra_headers == {"Cache-Control": "no-cache"}
        return SimpleNamespace(
            repos=SimpleNamespace(get=lambda owner, name: {"full_name": f"{owner}/{name}", "id": self.rep_ids[repository]}),
            git=SimpleNamespace(get_ref=lambda *_: {"ref": "refs/heads/" + self.refs[repository], "object": {"type": "commit", "sha": HEAD}}),
        )

    def invalidate_issue_reads_for_adjudication(self, repo):
        self.observed.append(repo)

    def get_issue_dispatch_snapshot_strict(self, repo, issue):
        assert self.observed[-1] == repo
        url = f"https://api.github.com/repos/{repo}"
        return {"number": issue, "id": 1000 + issue, "repository_url": url, "url": f"{url}/issues/{issue}", "html_url": f"https://github.com/{repo}/issues/{issue}", "state": "closed" if self.closed else "open", **self.issues.get(issue, {})}


class OperatorScenario:
    def __init__(self, path):
        self.path = path
        self.github = OperatorNative()
        self.pairs = SpecificationPairStore(path / "pairs")
        self.pairs.bind(17, "original-intake", PAIR)
        self.work = WorkStateStore(path / "ordered")

    def service(self):
        return ManagedWorkDisposition(self.github, work=WorkStateStore(self.work.path), pairs=SpecificationPairStore(self.pairs.path), ledger_for=lambda repo: WorkflowPrBindingRepository(repo, self.path / (repo.split("/")[1] + "-roles")))


@pytest.mark.parametrize("adopted", [False, True])
def test_explicit_cancellation_pins_qualified_subject_without_inventing_delivery(tmp_path, adopted):
    env = OperatorScenario(tmp_path)
    env.github.closed = True
    # An unavailable planning repository cannot block the product-side decision.
    del env.github.rep_ids[SPEC]
    if adopted:
        seed(env.work, 17)
    old = env.work.history(PRODUCT, 17)
    result = env.service().cancel(PRODUCT.upper(), 17, "cancel", "No longer required")
    assert (result.repository, result.issue, result.status, result.reason) == (PRODUCT, 17, "cancelled", "No longer required")
    assert env.work.history(PRODUCT, 17) == old
    assert env.work.work(PRODUCT, 17).terminal.target is None
    assert env.work.ordered_pair(PRODUCT, 17) == PAIR
    assert env.work.native_issue_id(PRODUCT, 17) == 1017
    env.github.closed = False
    env.github.rep_ids.clear()
    assert env.service().cancel(PRODUCT, 17, "cancel", "No longer required") == result
    with pytest.raises(WorkConflict):
        env.service().cancel(PRODUCT, 17, "cancel", "different reason")
    assert not env.work.work(PRODUCT, 18).generation


@pytest.mark.parametrize("fault", ["wrong-product", "wrong-branch", "issue-number", "invalid-id", "wrong-issue-url", "wrong-repo", "pr", "unadmitted"])
def test_uncertain_native_input_or_unmanaged_issue_does_not_cancel(tmp_path, fault):
    env = OperatorScenario(tmp_path)
    if fault == "wrong-product":
        env.github.rep_ids[PRODUCT] = None
    elif fault == "wrong-branch":
        env.github.refs[PRODUCT] = "unrelated"
    else:
        env.github.issues[17] = {"issue-number": {"number": 77}, "invalid-id": {"id": True}, "wrong-issue-url": {"html_url": "https://github.com/other/app/issues/17"}, "wrong-repo": {"repository_url": "https://api.github.com/repos/other/app"}, "pr": {"pull_request": {}}, "unadmitted": {}}[fault]
    number = 99 if fault == "unadmitted" else 17
    with pytest.raises(WorkConflict):
        env.service().cancel(PRODUCT, number, "cancel", "No longer required")
    assert env.work.work(PRODUCT, number).terminal is None


def test_replay_successors_preserves_terminal_and_starts_each_distinct_contract_from_zero(tmp_path):
    env = OperatorScenario(tmp_path)
    _, _, history = seed(env.work, 17)
    env.service().cancel(PRODUCT, 17, "cancel", "No longer required")
    terminal = env.work.work(PRODUCT, 17)
    first = env.service().register_successor(PRODUCT, 17, 50, "reintroduce")
    next_one = env.service().register_successor(PRODUCT, 17, 51, "variant")
    assert first.terminal_request_id == "cancel" and first.prior_url == f"https://github.com/{PRODUCT}/issues/17"
    assert env.work.successor_urls(PRODUCT.upper(), 17) == (first.issue_url, next_one.issue_url)
    assert env.work.predecessor_url(PRODUCT.upper(), 50) == first.prior_url
    assert env.work.predecessor_url("other/app", 50) is None
    assert env.pairs.read(PRODUCT, 50, "resumed") == PAIR
    fresh = env.work.work(PRODUCT, 50)
    assert fresh.generation == 1 and fresh.adopted is None and not fresh.hold and not fresh.terminal
    assert env.work.work(PRODUCT, 17) == terminal and env.work.history(PRODUCT, 17) == history
    seed(env.work, 50, op="successor-adoption")
    env.github.closed = True
    env.github.rep_ids.clear()
    assert env.service().register_successor(PRODUCT.upper(), 17, 50, "reintroduce") == first
    assert env.work.history(PRODUCT, 17) == history
    assert env.work.native_issue_id(PRODUCT, 50) == 1050
    assert env.work.work(PRODUCT, 50).adopted.path == "changes/50.md"
    assert env.work.work(PRODUCT, 17) == terminal


@pytest.mark.parametrize("fault", ["same-issue", "same-native-id", "prior-id-reused", "unsettled-prior", "cross-repo", "new-closed", "adopted", "pair-drift", "duplicate", "request-collision", "pull-request"])
def test_successor_rejections_preserve_both_work_histories(tmp_path, fault):
    env = OperatorScenario(tmp_path)
    if fault != "unsettled-prior":
        env.service().cancel(PRODUCT, 17, "cancel", "Retire work")
    issue, repo, request = 50, PRODUCT, "new-work"
    if fault == "same-issue":
        issue = 17
    elif fault == "same-native-id":
        env.github.issues[50] = {"id": 1017}
    elif fault == "prior-id-reused":
        env.github.issues[17] = {"id": 8017}
    elif fault == "cross-repo":
        repo = "other/app"
    elif fault == "new-closed":
        env.github.issues[50] = {"state": "closed"}
    elif fault == "adopted":
        seed(env.work, 50)
    elif fault == "pair-drift":
        env.pairs.bind(50, "distinct-intake", replace(PAIR, implementation=replace(PAIR.implementation, target_branch="release")))
    elif fault == "duplicate":
        env.service().register_successor(PRODUCT, 17, 51, request)
    elif fault == "request-collision":
        request = "cancel"
    elif fault == "pull-request":
        env.github.issues[50] = {"pull_request": {"url": "ignored"}}
    before = env.work.work(PRODUCT, 50)
    with pytest.raises(WorkConflict):
        env.service().register_successor(repo, 17, issue, request)
    assert env.work.work(PRODUCT, 50) == before
    assert env.work.predecessor_url(PRODUCT, 50) is None


def test_competing_successor_requests_form_one_immutable_edge(tmp_path):
    env = OperatorScenario(tmp_path)
    env.service().cancel(PRODUCT, 17, "cancel", "Retire work")
    barrier = Barrier(2)

    def attempt(request):
        service = env.service()
        barrier.wait()
        try:
            return service.register_successor(PRODUCT, 17, 50, request)
        except WorkConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, ("same-feature", "different-intent")))
    assert len([r for r in results if r]) == 1
    assert env.work.work(PRODUCT, 50).generation == 1
    assert env.work.successor_urls(PRODUCT, 17) == (f"https://github.com/{PRODUCT}/issues/50",)


@pytest.mark.usefixtures("_use_real_commands")
@pytest.mark.parametrize("condition", ["ambiguous", "recovered-delivery", "external-merged", "external-without-proof", "open", "closed", "armed"])
def test_operator_observes_actual_product_merge_authority_before_cancelling(tmp_path, monkeypatch, condition):
    from auto_coder.merge_operation_adapter import AdapterOutcomeKind
    from tests.test_specification_candidate_publication import PAIR as paired
    from tests.test_specification_product_merge import Scenario

    env = Scenario(tmp_path, monkeypatch)
    native = OperatorNative(paired)
    native.issues[17] = {"id": env.work.known_issue_id(paired.implementation.canonical_name, 17)}
    native.get_pull_request_metadata_strict = env.github.get_pull_request_metadata_strict
    native.get_pr_merge_routes_strict = env.github.get_pr_merge_routes_strict
    pairs = SpecificationPairStore(tmp_path / "pairs")
    pairs.bind(17, "intake", paired)
    repo = paired.implementation.canonical_name
    service = ManagedWorkDisposition(native, work=env.work, pairs=pairs, ledger_for=lambda _: env.ledger, policy_for=lambda _: env.policy())
    if condition not in {"external-without-proof", "open", "closed", "armed"}:
        env.policy().capture_approval(repo, 31, env.head)
    if condition == "recovered-delivery":
        assert env.send().kind is AdapterOutcomeKind.INDETERMINATE
    elif condition == "ambiguous":
        monkeypatch.setattr(env, "lost_reply", lambda *_args, **_kwargs: (_ for _ in ()).throw(TimeoutError("Result unavailable")))
        assert env.send().kind is AdapterOutcomeKind.INDETERMINATE
    elif condition.startswith("external"):
        env.integrate()
    elif condition == "closed":
        env.github.pr.update(state="closed", merged=False)
    elif condition == "armed":
        env.routes = replace(env.routes, queued=True)
    if condition in {"ambiguous", "external-without-proof", "armed"}:
        with pytest.raises(WorkConflict):
            service.cancel(repo, 17, "cancel-17", "Withdraw work")
        assert not env.work.work(repo, 17).terminal
        return
    result = service.cancel(repo, 17, "cancel-17", "Withdraw work")
    assert result.status == ("cancelled" if condition in {"open", "closed"} else "delivered")
    assert (result.terminal_request_id == "cancel-17") == (result.status == "cancelled")
    assert env.work.work(repo, 17).terminal.kind == result.status


def test_cli_reconciles_original_issue_without_losing_accepted_outcome_on_projection_failure(tmp_path, monkeypatch):
    env = OperatorScenario(tmp_path)
    monkeypatch.setattr("auto_coder.util.gh_cache.create_controller_client", lambda _: env.github)
    service = env.service()
    monkeypatch.setattr("auto_coder.managed_work_disposition.ManagedWorkDisposition", lambda _: service)
    reconciled = []

    def advance(repo, number):
        reconciled.append((repo, number))
        raise TimeoutError("No readback")

    monkeypatch.setattr("auto_coder.managed_work_settlement.ManagedWorkSettlementService", lambda _: SimpleNamespace(advance=advance))
    cli = CliRunner()
    cancel = cli.invoke(management_group, ["cancel-work", "--repo", PRODUCT, "--issue", "17", "--request-id", "cancel", "--reason", "Withdraw work"])
    assert cancel.exit_code == 0, cancel.output
    assert json.loads(cancel.output)["status"] == "cancelled" and "pending" in json.loads(cancel.output)["settlement_reason"]
    successor = cli.invoke(management_group, ["register-successor", "--repo", PRODUCT, "--prior", "17", "--issue", "43", "--request-id", "successor"])
    body = json.loads(successor.output)
    assert successor.exit_code == 0 and body["prior_url"].endswith("/17") and body["issue_url"].endswith("/43")
    assert reconciled == [(PRODUCT, 17), (PRODUCT, 17)]
    rejected = cli.invoke(management_group, ["register-successor", "--repo", PRODUCT, "--prior", "17", "--issue", "17", "--request-id", "same"])
    assert rejected.exit_code != 0 and len(reconciled) == 2


def test_projection_first_identity_cannot_be_replaced_when_linking_successor(tmp_path):
    env = OperatorScenario(tmp_path)
    seed(env.work, 17)
    # The ordered authority can predate any operator request.
    env.work.cancel(PRODUCT, 17, "prior", "withdrawn previously")
    env.work.observe_issue_id(PRODUCT, 17, 1017)
    env.github.issues[17] = {"id": 7717}
    with pytest.raises(WorkConflict, match="previously ordered"):
        env.service().register_successor(PRODUCT, 17, 50, "new")
    assert env.work.native_issue_id(PRODUCT, 17) == 1017
    assert not env.work.predecessor_url(PRODUCT, 50)
    assert not env.pairs.read(PRODUCT, 50, "ordinary-intake")


@pytest.mark.usefixtures("_use_real_commands")
@pytest.mark.parametrize("moved", [False, True])
def test_no_change_reservation_competes_at_exact_current_native_commit(tmp_path, monkeypatch, moved):
    from auto_coder.merge_operation_state import MergeOperationStore
    from auto_coder.specification_finalization import ProductFinalizationService
    from auto_coder.specification_product_merge import ProductMergePolicy
    from tests.test_specification_candidate_publication import PAIR as paired
    from tests.test_specification_candidate_publication import git
    from tests.test_specification_product_verification import ProductScenario

    env = ProductScenario(tmp_path)
    monkeypatch.setattr("auto_coder.specification_product_verification.reviewer_policy", lambda: ("single", False))
    env.responses = [env.evidence()]
    verifier = env.verifier()
    repo = paired.implementation.canonical_name
    proof = verifier.verify_no_change(env.contracts().current(repo, 17), expected_commit=env.target)
    operations = MergeOperationStore(tmp_path / "merges")
    finalizer = ProductFinalizationService(env.work, env.github, verifier, operations)
    final = finalizer.reserve("verified-no-change", proof.verification_id)
    if moved:
        (env.p / "different").write_text("Changed after verification\n")
        git(env.p, "add", "different")
        git(env.p, "commit", "-qm", "Change target since verification")
    pairs = SpecificationPairStore(tmp_path / "pairs")
    pairs.bind(17, "initial", paired)
    native = OperatorNative(paired)
    native.issues[17] = {"id": env.work.known_issue_id(repo, 17)}
    service = ManagedWorkDisposition(native, work=env.work, pairs=pairs, ledger_for=lambda _: env.ledger, policy_for=lambda _: ProductMergePolicy(verifier, operations))
    result = service.cancel(repo, 17, "cancel", "Explicit withdrawal")
    ordered = env.work.work(repo, 17).terminal
    if moved:
        assert result.status == "cancelled" and ordered.target is None
        assert env.work.final(final.request_id).state == "released"
    else:
        assert result.status == "delivered" and ordered.result_sha == env.target
        assert ordered.target.kind == "no_change" and ordered.target.pr_number is None
        assert ordered.request_id == final.request_id and result.terminal_request_id == final.request_id


def test_last_moment_ordered_delivery_winner_is_reported_instead_of_cancellation(tmp_path, monkeypatch):
    from tests.test_specification_work_state import NO_CHANGE

    env = OperatorScenario(tmp_path)
    seed(env.work, 17)
    service = env.service()
    cancel = service.work.cancel

    def race(*args, **kwargs):
        other = WorkStateStore(env.work.path)
        reservation = other.reserve_final(PRODUCT, 17, "initial", NO_CHANGE, "winning-delivery")
        other.complete_final(reservation.request_id, reservation.token, NO_CHANGE.sha)
        return cancel(*args, **kwargs)

    monkeypatch.setattr(service.work, "cancel", race)
    result = service.cancel(PRODUCT, 17, "losing-cancel", "Withdraw work")
    assert (result.status, result.terminal_request_id) == ("delivered", "winning-delivery")
    assert env.work.work(PRODUCT, 17).terminal.target == NO_CHANGE


@pytest.mark.parametrize("action", ["cancel", "successor", "projection"])
def test_submitted_native_issue_evidence_protects_first_operator_or_projection_write(tmp_path, action):
    from auto_coder.specification_candidate_state import CandidateIdentity, CandidateTicket
    from auto_coder.specification_repository import specification_pair_identity
    from tests.test_specification_work_state import RESULT, binding, register

    env = OperatorScenario(tmp_path)
    subject = binding("adopted", (17,))
    register(env.work, subject)
    reviewed = CandidateIdentity("adopted", specification_pair_identity(PAIR), SPEC, subject.pr_number, HEAD, RESULT, "first-review", "delivery", ((17, "Original objective", "webhook:issue-id=1017:updated-at=2026-11-19T09:00:00Z"),), "exact-input")
    ticket = CandidateTicket(reviewed, 1)
    env.work.authorize(subject.binding_id, ticket, {17: "a" * 64})
    env.work.adopt(subject.binding_id, ticket, RESULT)
    assert env.work.known_issue_id(PRODUCT, 17) == 1017 and env.work.native_issue_id(PRODUCT, 17) is None
    env.github.issues[17] = {"id": 7717}
    if action == "successor":
        env.work.cancel(PRODUCT, 17, "older", "Ordered earlier")
    with pytest.raises(WorkConflict, match="previously ordered"):
        if action == "successor":
            env.service().register_successor(PRODUCT, 17, 50, "new")
        elif action == "cancel":
            env.service().cancel(PRODUCT, 17, "cancel", "Withdraw")
        else:
            env.work.observe_issue_id(PRODUCT, 17, 7717)
    assert env.work.known_issue_id(PRODUCT, 17) == 1017 and env.work.native_issue_id(PRODUCT, 17) is None
    assert env.work.successor_urls(PRODUCT, 17) == ()
    if action == "cancel":
        assert env.work.work(PRODUCT, 17).terminal is None
