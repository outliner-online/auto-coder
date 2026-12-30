"""Authorize immediate managed product merges and reconcile independently observed integration."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from enum import Enum
from typing import Literal

from .automation_config import AutomationConfig
from .development_pr_admission import development_merge_observation
from .external_product_delivery import ExternalDelivery, association, integration_identity, settle_external
from .issue_context import merge_closing_issue_references
from .issue_destination import implementation_branch, require_pr_destination
from .merge_operation_state import EffectName, EffectState, MergeOperationIdentity, MergeOperationStore
from .security_utils import redact_string
from .specification_finalization import ProductFinalizationService
from .specification_product_evidence import ProductRevision, full_sha, product_pr
from .specification_product_verification import ProductVerificationService, product_verifier
from .specification_work_state import FinalReservation, FinalTarget, ProductMergeApproval, TerminalDecision, WorkConflict
from .util.gh_cache import GitHubClient
from .workflow_pr_binding import WorkflowPrBinding

MISSING_APPROVAL_REASON = "An external merge has no retained complete open-PR approval"


class ProductMergePendingCause(str, Enum):
    MISSING_RETAINED_APPROVAL = "missing-retained-open-pr-approval"


@dataclass(frozen=True)
class ProductMergeOutcome:
    status: Literal["unmanaged", "delivered", "pending", "conflict"]
    reason: str
    decision: TerminalDecision | None = None
    open_for_attempt: bool = False
    closed_without_delivery: bool = False
    pending_cause: ProductMergePendingCause | None = None

    @property
    def permitted_to_finalize(self) -> bool:
        return self.status in {"unmanaged", "delivered"}


class ProductMergePolicy:
    def __init__(self, verification: ProductVerificationService, operations: MergeOperationStore | None = None) -> None:
        self.verification = verification
        self.github = verification.github
        self.contracts = verification.contracts
        self.work = self.contracts.work
        self._operations = operations

    def _finalizer(self) -> ProductFinalizationService:
        return ProductFinalizationService(self.work, self.github, self.verification, self._operations, ledger_for=self.contracts.ledger_for)

    def _routes(self, binding: WorkflowPrBinding, expected_head: str, *, observed_base: str | None = None) -> None:
        assert binding.pr_number is not None
        routes = self.github.get_pr_merge_routes_strict(binding.repository, binding.pr_number)
        if (routes.repository.casefold(), routes.pr_number, routes.head_sha) != (binding.repository.casefold(), binding.pr_number, expected_head):
            raise WorkConflict("Native merge routes differ from the registered product PR and head")
        if routes.auto_merge or routes.queued:
            raise WorkConflict("An independently armed deferred merge route prevents immediate work authorization")
        pr = self.github.get_pull_request_metadata_strict(binding.repository, binding.pr_number)
        base, head = pr.get("base", {}), pr.get("head", {})
        count = pr.get("commits")
        if (
            (pr.get("number"), head.get("sha"), base.get("repo", {}).get("full_name"), base.get("ref")) != (binding.pr_number, expected_head, binding.repository, binding.target_branch)
            or type(count) is not int
            or count < 1
            or not isinstance(pr.get("title"), str)
            or not isinstance(pr.get("body"), str)
        ):
            raise WorkConflict("Incomplete product PR metadata for native Issue-closing effects")
        if observed_base is not None and (base.get("sha") != observed_base or pr.get("state") != "open" or pr.get("merged") is not False):
            raise WorkConflict("The native product head or base changed during merge authorization")
        messages = self.github.get_pr_commit_messages_strict(binding.repository, binding.pr_number, expected_head, count)
        closing = {(repo.casefold(), number) for repo, number in routes.closing_issues}
        for text in (pr["title"], pr["body"], *messages):
            closing.update(merge_closing_issue_references(text, binding.repository))
        if closing - {(binding.repository.casefold(), binding.members[0])}:
            raise WorkConflict("The native product PR would close an Issue outside its registered work")

    def _approval(self, binding: WorkflowPrBinding, expected_head: str) -> ProductMergeApproval:
        assert binding.pr_number is not None
        repo, issue = binding.repository, binding.members[0]
        state = self.work.work(repo, issue)
        if not state.adopted or state.hold or state.reservation or state.terminal:
            raise WorkConflict("Product work is not available for a new merge approval")
        contract = self.contracts.resolve_pr(repo, binding.pr_number, require_managed=True)
        if not contract or contract.binding != binding or contract.adoption != state.adopted:
            raise WorkConflict("The product binding or adopted specification changed")
        target, _ = product_pr(self.github, contract, binding.pr_number)
        if target.sha != expected_head:
            raise WorkConflict("The current product head differs from the requested merge")
        verification_id = self.verification.ordinary_verification_id(contract, binding.pr_number, target.sha, target.base_sha)
        proof = self.verification.current_pass(verification_id) if verification_id else None
        if not proof or proof.base_sha != target.base_sha or not proof.gates or proof.target.sha != expected_head or proof.target.binding_id != binding.binding_id or not ProductFinalizationService._agrees(proof, state.adopted, verification_id or ""):
            raise WorkConflict("No complete current product approval matches the reviewed specification, head and base")
        self._routes(binding, expected_head, observed_base=target.base_sha)
        approval = ProductMergeApproval(issue, state.adopted.adoption_id, state.generation, proof.target, target.base_sha, proof.gates)
        self.work.retain_merge_approval(approval)
        return approval

    def capture_approval(self, repository: str, pr_number: int, expected_head: str) -> str:
        """Remember the complete approved pair while the native implementation PR is open."""
        try:
            binding = self.contracts.product_role(repository, pr_number)
            if binding is None:
                return ""
            self._approval(binding, expected_head)
            return f"implementation:{binding.binding_id}"
        except WorkConflict:
            raise
        except Exception as exc:
            raise WorkConflict(redact_string(f"Cannot capture current product approval: {exc}")) from exc

    @staticmethod
    def _request(identity: MergeOperationIdentity, generation: int, attempt_id: str) -> str:
        return "product-merge:" + json.dumps([identity.api_origin, identity.repository, identity.pr_number, generation, attempt_id], separators=(",", ":"))

    def authorize_approval(self, repository: str, number: int, scope: str, head: str) -> None:
        """Recheck after native review discovery, immediately before a new approval."""
        if not scope:
            return
        binding = self.contracts.product_role(repository, number, require_managed=True)
        if not binding or scope != f"implementation:{binding.binding_id}":
            raise WorkConflict("Product ownership changed before approval")
        require_pr_destination(self.github, repository, binding.members[0], number, binding.target_branch, head_ref=binding.head_ref, head_repository=binding.head_repository, open_head=head, guard=self.contracts.dispatch_guard, role=binding)

    def authorize(self, identity: MergeOperationIdentity, generation: int, attempt_id: str, expected_head: str) -> None:
        """Last pre-wire authorization, shared by original, fallback and resumed sends."""
        binding = self.contracts.product_role(identity.repository, identity.pr_number)
        operations = self._finalizer().operations
        attempt = operations.get_attempt(identity, EffectName.MERGE, generation, attempt_id)
        expected_scope = f"implementation:{binding.binding_id}" if binding else ""
        if not attempt or attempt.attempt_scope != expected_scope:
            raise WorkConflict("The native attempt and the currently registered merge role differ")
        if binding is None:
            return
        state = self.work.work(binding.repository, binding.members[0])
        if state.reservation:
            self._reconcile(binding)
        approval = self._approval(binding, expected_head)
        finalizer = self._finalizer()
        request = self._request(identity, generation, attempt_id)
        final = finalizer.reserve(request, approval.target.verification_id)
        try:
            if final.target != approval.target:
                raise WorkConflict("The reserved product does not match the requested native attempt")
            # Recheck the native closure and deferred-route evidence under the work reservation.
            self._routes(binding, expected_head, observed_base=approval.base_sha)
            finalizer.claim_merge(request, final.token, identity, generation, attempt_id)
        except Exception:
            if finalizer.work.final(request) == final and final.state == "reserved":
                finalizer.release_unsent(request, final.token, "Pre-send product authorization was refused")
            raise

    def _recover_before_claim(self, binding: WorkflowPrBinding) -> EffectState | None:
        """Fence a scoped interrupted sender only if it provably never claimed the native effect."""
        assert binding.pr_number is not None
        identity = MergeOperationIdentity("https://api.github.com", binding.repository, binding.pr_number)
        operations = self._finalizer().operations
        operation = operations.get(identity)
        if not operation:
            return None
        effect = operation.effect(EffectName.MERGE)
        if effect.state is not EffectState.DELIVERY_UNKNOWN or effect.generation != operation.generation or not effect.attempt_id:
            return effect.state
        record = operations.get_attempt(identity, EffectName.MERGE, effect.generation, effect.attempt_id)
        if not record or record.attempt_scope != f"implementation:{binding.binding_id}" or record.outcome not in {"reserved", "reopen_delivery_unknown"} or record.expected_head_sha != operation.expected_head_sha:
            return effect.state
        request = self._request(identity, effect.generation, effect.attempt_id)
        if not self.work.fence_unsent_product_attempt(request, binding, record.expected_head_sha):
            return effect.state
        if operations.record_confirmed_unsent(identity, EffectName.MERGE, effect.attempt_id, effect.generation, detail="Interrupted before the ordered work claim"):
            return EffectState.CONFIRMED_UNSENT
        return effect.state

    def _recover_reservation(self, final: FinalReservation) -> FinalReservation | TerminalDecision:
        service = self._finalizer()
        if final.state == "reserved" and final.request_id.startswith("product-merge:"):
            origin, repo, pr, generation, attempt_id = json.loads(final.request_id.removeprefix("product-merge:"))
            record = service.operations.get_attempt(MergeOperationIdentity(origin, repo, pr), EffectName.MERGE, generation, attempt_id)
            # A wire send requires the atomic reserved -> possible transition first.
            # A stopped native sender cannot subsequently claim this reservation.
            if record and record.outcome != "reserved":
                return service.release_unsent(final.request_id, final.token, "Native attempt stopped before the work's pre-send claim")
        return service.reconcile(final.request_id, final.token)

    def _delivered(self, decision: TerminalDecision, binding: WorkflowPrBinding) -> ProductMergeOutcome:
        target = decision.target
        if decision.kind == "delivered" and target and (target.kind, target.binding_id, target.pr_number, target.repository) == ("pr", binding.binding_id, binding.pr_number, binding.repository):
            return ProductMergeOutcome("delivered", decision.reason or "Confirmed attributable product integration", decision)
        return ProductMergeOutcome("conflict", "A different terminal decision already owns this work", decision)

    def _external(self, binding: WorkflowPrBinding, approval: ProductMergeApproval, result: str) -> ProductMergeOutcome:
        target = approval.target
        assert binding.pr_number is not None
        state = self.work.work(binding.repository, binding.members[0])
        if not state.adopted or state.generation != approval.generation or state.adopted.adoption_id != approval.adoption or state.hold or state.reservation or state.terminal:
            raise WorkConflict("Work changed after the last complete open-PR approval")
        service = self._finalizer()
        service._product_binding(approval.issue, target, state.adopted)
        native = service._product_pr(binding, target, state.adopted)
        if native.get("merged") is not True or native.get("state") != "closed" or native.get("merge_commit_sha") != result:
            raise WorkConflict("The native product integration changed during reconciliation")
        merged_at = datetime.fromisoformat(str(native["merged_at"]).replace("Z", "+00:00"))
        updated_at = datetime.fromisoformat(str(native["updated_at"]).replace("Z", "+00:00"))
        if updated_at > merged_at:
            return ProductMergeOutcome("pending", "Later PR activity prevents dating the external merge evidence")
        self._routes(binding, target.sha)
        owner, name = binding.repository.split("/")
        api = self.github.api_for(binding.repository, required_permissions={"contents": "read"}, extra_headers={"Cache-Control": "no-cache"})
        commit = api.git.get_commit(owner, name, result)
        if commit.get("sha") != result:
            raise WorkConflict("The native result does not identify the observed integration commit")
        parents = [full_sha(parent["sha"]) for parent in commit["parents"]]
        if parents not in ([approval.base_sha], [approval.base_sha, target.sha]):
            return ProductMergeOutcome("conflict", "The external result cannot be attributed to the reviewed product base and head")
        if len(parents) == 1:
            comparison = api.repos.compare_commits(owner, name, f"{approval.base_sha}...{target.sha}")
            if comparison.get("merge_base_commit", {}).get("sha") != approval.base_sha:
                return ProductMergeOutcome("pending", "A divergent squash needs independent integration-tree evidence")
            head_commit = api.git.get_commit(owner, name, target.sha)
            if head_commit.get("sha") != target.sha or full_sha(head_commit["tree"]["sha"]) != full_sha(commit["tree"]["sha"]):
                return ProductMergeOutcome("conflict", "The externally integrated product tree differs from the approved head")
        tip = service._target_commit(target, state.adopted)
        if tip != result:
            comparison = api.repos.compare_commits(owner, name, f"{result}...{tip}")
            if comparison.get("status") != "ahead" or comparison.get("merge_base_commit", {}).get("sha") != result:
                return ProductMergeOutcome("conflict", "The external result is outside the recorded product target")
        contract = self.contracts.resolve_pr(binding.repository, binding.pr_number, require_managed=True)
        if not contract or contract.binding != binding:
            raise WorkConflict("The external integration lost its confirmed role")
        revision = ProductRevision(target.repository, approval.issue, target.branch, target.sha, approval.base_sha, binding.pr_number, target.binding_id)
        # GitHub's current base.sha can move after merge. Its proven parent above
        # supplies the historical base used for the independent review evidence.
        historical = {**native, "base": {**native["base"], "sha": approval.base_sha}}
        if self.verification.retained_pr_gates(target.verification_id, contract, revision, historical) != approval.gates:
            return ProductMergeOutcome("conflict", "The verification or native review and check evidence differs from the approved integration")
        return self._delivered(self.work.complete_external_merge(approval, result), binding)

    def approval_wait_key(self, repository: str, number: int, native: Mapping | None = None, *, previous: str = "") -> str | None:
        """Identify a negative scheduling observation. Never recover or settle an effect here."""
        try:
            binding = self.contracts.ledger_for(repository).get_by_pr(number).binding
            if not binding or len(binding.members) != 1:
                return None
            issue = binding.members[0]
            work = self.work.work(repository, issue)
            if not work.adopted or work.hold or work.reservation or work.terminal or self.work.merge_approval(repository, number) is not None:
                return None
            product = work.adopted.pair.implementation
            if (product.canonical_name, implementation_branch(product, issue, role=binding)) != (repository, binding.target_branch):
                return None
            if native is not None:
                base, head = native["base"], native["head"]
                if type(native["number"]) is not int or native["number"] != number or native["state"] != "closed" or native["merged"] is not True:
                    return None
                if (base["repo"]["full_name"], base["ref"], head["repo"]["full_name"], head["ref"]) != (repository, binding.target_branch, binding.head_repository, binding.head_ref):
                    return None
                if product.repository_id is not None and (type(base["repo"].get("id")) is not int or base["repo"]["id"] != product.repository_id):
                    return None
                if binding.head_repository == repository and "id" in head["repo"] and head["repo"]["id"] != base["repo"].get("id"):
                    return None
                activity = (native.get("id"), base.get("sha"), native.get("merged_at"), native.get("updated_at"))
                stamp = hashlib.sha256(json.dumps(activity).encode()).hexdigest()
                revision = full_sha(head["sha"])
                result = full_sha(native["merge_commit_sha"])
            else:
                prefix, revision, result, stamp, _ = previous.split(":")
                if prefix != "external-v1":
                    return None
                full_sha(revision)
                full_sha(result)
                full_sha(stamp)
            service = self._finalizer()
            target = FinalTarget("pr", repository, binding.target_branch, revision, number, binding.binding_id)
            if service._product_binding(issue, target, work.adopted) != binding:
                return None
            operation = service.operations.get(MergeOperationIdentity("https://api.github.com", repository, number))
            if operation:
                if operation.expected_head_sha != revision or operation.effect(EffectName.MERGE).state is EffectState.CONFIRMED_COMPLETE:
                    return None
                if any(effect.state in {EffectState.RUNNING, EffectState.DELIVERY_UNKNOWN} for effect in operation.effects.values()):
                    return None
            if native is not None:
                self.work.retain_implementation_binding(binding)
            if self.work.retained_implementation_binding(repository, number) != binding.binding_id:
                return None
            adoption = association(self, binding, work.adopted)
            if native is not None and native.get("merged_at") and adoption:
                # The worker must run the proof before it can park this observation.
                return None
            facts = (asdict(binding), adoption, work.generation, asdict(work.adopted), asdict(operation) if operation else None, revision, result, stamp)
            digest = hashlib.sha256(json.dumps(facts, sort_keys=True).encode()).hexdigest()
            return f"external-v1:{revision}:{result}:{stamp}:{digest}"
        except Exception:
            # Incomplete local evidence must return to regular reconciliation.
            return None

    def _reconcile(self, binding: WorkflowPrBinding, *, observe_external: bool = False, observed: Mapping | None = None) -> ProductMergeOutcome:
        assert binding.pr_number is not None
        state = self.work.work(binding.repository, binding.members[0])
        if state.terminal:
            return self._delivered(state.terminal, binding)
        native_state = self._recover_before_claim(binding)
        if native_state is EffectState.CONFIRMED_UNSENT:
            state = self.work.work(binding.repository, binding.members[0])
        if state.reservation:
            final = self.work.final(state.reservation)
            if not final or final.target.kind != "pr" or final.target.binding_id != binding.binding_id:
                return ProductMergeOutcome("pending", "A different work finalization still owns the decision")
            recovered = self._recover_reservation(final)
            if isinstance(recovered, TerminalDecision):
                return self._delivered(recovered, binding)
            if recovered.state != "released":
                return ProductMergeOutcome("pending", recovered.reason or "Awaiting attributable native delivery")
            if observe_external:
                state = self.work.work(binding.repository, binding.members[0])
        if state.hold:
            return ProductMergeOutcome("pending", "A formal specification change holds this work")
        pr = self.github.get_pull_request_metadata_strict(binding.repository, binding.pr_number)
        if observed is not None and integration_identity(observed) != integration_identity(pr):
            raise WorkConflict("Native integration changed during closed PR refresh")
        if pr.get("number") != binding.pr_number or pr.get("base", {}).get("repo", {}).get("full_name") != binding.repository:
            raise WorkConflict("Native product PR identity differs from the registered work")
        require_pr_destination(self.github, binding.repository, binding.members[0], binding.pr_number, binding.target_branch, head_ref=binding.head_ref, head_repository=binding.head_repository, observed=pr, guard=self.contracts.dispatch_guard, role=binding)
        if pr.get("state") == "open" and pr.get("merged") is False:
            if native_state in {EffectState.RUNNING, EffectState.DELIVERY_UNKNOWN, EffectState.CONFIRMED_COMPLETE}:
                return ProductMergeOutcome("pending", "The previous native attempt has no definitive non-delivery evidence")
            return ProductMergeOutcome("pending", "Product PR is open", open_for_attempt=True)
        if pr.get("state") != "closed" or pr.get("merged") is not True:
            closed_unsent = pr.get("state") == "closed" and pr.get("merged") is False and native_state not in {EffectState.RUNNING, EffectState.DELIVERY_UNKNOWN, EffectState.CONFIRMED_COMPLETE}
            return ProductMergeOutcome("pending", "The native product PR has no confirmed integration", closed_without_delivery=closed_unsent)
        approval = self.work.merge_approval(binding.repository, binding.pr_number)
        try:
            result = full_sha(pr.get("merge_commit_sha"))
        except ValueError:
            return ProductMergeOutcome("pending", "The native product merge revision is unavailable or malformed")
        if approval and not observe_external:
            # Controller-side recovery still verifies its original approval and gates.
            return self._external(binding, approval, result)
        if native_state in {EffectState.RUNNING, EffectState.DELIVERY_UNKNOWN, EffectState.CONFIRMED_COMPLETE}:
            return ProductMergeOutcome("pending", "The controller merge operation requires independent reconciliation")
        key = self.approval_wait_key(binding.repository, binding.pr_number, pr) if approval is None else None
        if key or not observe_external:
            cause = ProductMergePendingCause.MISSING_RETAINED_APPROVAL if key else None
            return ProductMergeOutcome("pending", MISSING_APPROVAL_REASON, pending_cause=cause)
        if not state.adopted or state.reservation:
            return ProductMergeOutcome("pending", "No available adopted work for this integration")
        expected = ExternalDelivery(binding.repository, binding.members[0], binding.pr_number, full_sha(pr["head"]["sha"]), result, binding.target_branch, state.generation, state.adopted.commit)
        return self._delivered(settle_external(self, expected, apply=True, observed=pr), binding)

    def reconcile_finalization(self, final: FinalReservation) -> FinalReservation | TerminalDecision:
        """Resolve a previously ordered finalization before deciding a competing disposition."""
        return self._recover_reservation(final)

    def verified_retained_delivery(self, repository: str, pr_number: int, *, expected_head: str, publication_attempt: str) -> TerminalDecision | None:
        """Project a settled delivery only while fresh native merge facts agree."""
        try:
            head = full_sha(expected_head)
            role = self.contracts.product_role(repository, pr_number, require_managed=True)
            if role is None or not publication_attempt or role.publication_attempt != publication_attempt or len(role.members) != 1:
                return None
            issue = role.members[0]
            work = self.work.work(repository, issue)
            decision = work.terminal
            if decision is None or self._delivered(decision, role).status != "delivered":
                return None
            target = decision.target
            if (
                target is None
                or work.adopted is None
                or (decision.repository, decision.issue_number, decision.adoption_id) != (repository, issue, work.adopted.adoption_id)
                or (role.implementation_adoption and role.implementation_adoption != decision.adoption_id)
                or (target.branch, target.sha) != (role.target_branch, head)
            ):
                return None
            merged_sha = full_sha(decision.result_sha)
            live = self.github.get_pull_request_metadata_strict(repository, pr_number)
            source, base = live["head"], live["base"]
            if (
                live["number"] != pr_number
                or live["state"] != "closed"
                or live.get("merged") is not True
                or not live.get("merged_at")
                or live.get("merge_commit_sha") != merged_sha
                or (source["repo"]["full_name"], source["ref"], source["sha"]) != (role.head_repository, role.head_ref, head)
                or (base["repo"]["full_name"], base["ref"]) != (repository, role.target_branch)
                or self.contracts.product_role(repository, pr_number, require_managed=True) != role
                or self.work.work(repository, issue).terminal != decision
            ):
                return None
            return decision
        except Exception:
            return None

    def reconcile(self, repository: str, pr_number: int, *, observe_external: bool = False, observed: Mapping | None = None) -> ProductMergeOutcome:
        """Read native facts and settle only locally attributable product deliveries."""
        try:
            binding = self.contracts.product_role(repository, pr_number)
            if binding is None:
                return ProductMergeOutcome("unmanaged", "No product workflow binding")
            with development_merge_observation(repository, pr_number, self._operations, allow_unknown=True):
                return self._reconcile(binding, observe_external=observe_external, observed=observed)
        except WorkConflict as exc:
            return ProductMergeOutcome("conflict", str(exc))
        except Exception as exc:
            return ProductMergeOutcome("pending", redact_string(f"Product merge evidence is unavailable ({type(exc).__name__}): {exc}"))


def product_merge_policy(github: GitHubClient, config: AutomationConfig | None = None, operations: MergeOperationStore | None = None) -> ProductMergePolicy:
    return ProductMergePolicy(product_verifier(github, config=config), operations)
