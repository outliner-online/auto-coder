"""Verify one recoverable cleanup publication against two real, separate Git histories."""

import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from auto_coder.dispatch_claim_store import DispatchClaimStore
from auto_coder.github_controller_auth import ControllerIdentity
from auto_coder.specification_cleanup_publication import CleanupPublicationConflict, CleanupPublicationPending, CleanupPublisher
from auto_coder.specification_work_state import AdoptedRevision, TerminalDecision
from auto_coder.workflow_pr_binding import WorkflowPrBindingRepository, WorkflowPrPurpose
from tests.test_specification_candidate_publication import PAIR, PRODUCT, SPEC, PlanningGitHub, git, make_repo

pytestmark = pytest.mark.usefixtures("_use_real_commands")


class CleanupGitHub(PlanningGitHub):
    """The S boundary implements create-ref CAS, all-state PR lookup and immutable Git objects."""

    def __init__(self, path: Path):
        super().__init__(path)
        self.hidden = False
        self.list_error = False
        self.lose_create_response = False
        self.api.pulls.list = self.list_prs
        self.ref_writes = 0
        self.commit_writes = 0
        self.fail_ref = False

    def get_authenticated_controller_identity(self, repository):
        assert repository == SPEC
        return ControllerIdentity("planning[bot]", account_id=25, app_id=31)

    def get_ref(self, owner, repo, ref):
        result = super().get_ref(owner, repo, ref)
        return {"ref": "refs/" + ref, "object": {"type": "commit", **result["object"]}}

    def create_tree(self, owner, repo, tree, base_tree):
        assert owner + "/" + repo == SPEC
        assert len(tree) == 1 and tree[0]["type"] == "blob" and tree[0]["sha"] is None
        git(self.path, "read-tree", base_tree)
        git(self.path, "update-index", "--force-remove", "--", tree[0]["path"])
        return {"sha": git(self.path, "write-tree")}

    def create_commit(self, owner, repo, message, tree, parents, author, committer):
        assert owner + "/" + repo == SPEC and len(parents) == 1
        assert author == committer and author["name"] == "planning[bot]"
        env = os.environ.copy()
        for prefix in ("GIT_AUTHOR_", "GIT_COMMITTER_"):
            env.update({prefix + key: author[field] for key, field in (("NAME", "name"), ("EMAIL", "email"), ("DATE", "date"))})
        result = subprocess.run(["git", "commit-tree", tree, "-p", parents[0]], cwd=self.path, input=message, text=True, env=env, capture_output=True, check=True)
        self.commit_writes += 1
        return {"sha": result.stdout.strip()}

    def create_ref(self, owner, repo, ref, sha):
        if self.fail_ref:
            raise TimeoutError("Stopped before ref publication")
        super().create_ref(owner, repo, ref, sha)
        self.ref_writes += 1
        return self.get_ref(owner, repo, ref.removeprefix("refs/"))

    def open_pr(self, owner, repo, *, title, body, head, base):
        try:
            super().open_pr(owner, repo, head=head, base=base, title=title, body=body)
        finally:
            if self.pr:
                self.pr.update(title=title, merged=False, draft=False, mergeable=True, mergeable_state="clean", commits=1)
                for part in ("base", "head"):
                    self.pr[part]["repo"]["id"] = PAIR.specification.repository_id
                    self.pr[part]["sha"] = git(self.path, "rev-parse", self.pr[part]["ref"])
        return self.pr

    def list_prs(self, owner, name, *, state, head, per_page):
        assert (owner + "/" + name, state, per_page) == (SPEC, "all", 2)
        if self.list_error:
            raise OSError("All-state PR listing unavailable")
        return [self.pr] if not self.hidden and self.pr and head == f"{owner}:{self.pr['head']['ref']}" else []

    def get_pull_request_metadata_strict(self, repository, number):
        assert (repository, number) == (SPEC, self.pr["number"])
        if self.pr["state"] == "closed":
            return self.pr
        return super().get_pull_request_metadata_strict(repository, number)


class PublicationScenario:
    def __init__(self, root: Path):
        self.product = root / "product"
        self.spec = root / "spec"
        self.product_tip = make_repo(self.product, PRODUCT, "main")
        make_repo(self.spec, SPEC, "planned")
        (self.spec / "changes").mkdir()
        (self.spec / "changes/17.md").write_text("## Requirements\nREQ-001: Retain input.\n")
        (self.spec / "changes/19.md").write_text("Other work's specification")
        git(self.spec, "add", "changes")
        git(self.spec, "commit", "-qm", "Adopt files for two works")
        self.parent = git(self.spec, "rev-parse", "HEAD")
        self.adopted = AdoptedRevision("adopted-17", PRODUCT, 17, PAIR, SPEC, 29, self.parent, self.parent, "changes/17.md")
        self.terminal = TerminalDecision(PRODUCT, 17, "cancelled", "cancel-work-17", "adopted-17", None, "", "Owner cancelled the work")
        self.github = CleanupGitHub(self.spec)
        self.cleanup_id = "cleanup-for-work-17"
        self.root = root

    def publisher(self):
        return CleanupPublisher(self.github, self.spec, ledger_for=lambda repo: WorkflowPrBindingRepository(repo, self.root / "roles.json"), dispatch_claims=DispatchClaimStore(self.root / "dispatch.sqlite"))

    def publish(self, authorize=lambda: None):
        return self.publisher().publish(PAIR, self.terminal, self.adopted, cleanup_id=self.cleanup_id, parent_sha=self.parent, authorize=authorize)

    def read(self):
        return self.publisher().publication_for(PAIR, self.terminal, self.adopted, cleanup_id=self.cleanup_id, parent_sha=self.parent)


def test_parent_bound_exact_deletion_keeps_sibling_and_entire_product_history(tmp_path):
    env = PublicationScenario(tmp_path)
    (env.spec / "unrelated").write_text("New unrelated target change")
    git(env.spec, "add", "unrelated")
    git(env.spec, "commit", "-qm", "Advance planning target independently")
    target = git(env.spec, "rev-parse", "planned")
    assert env.read() is None
    binding = env.publish()
    assert binding.purpose == WorkflowPrPurpose.CANCELLATION_CLEANUP.value and binding.closing_members == ()
    assert (binding.repository, binding.pr_number, binding.members, binding.publication_attempt) == (SPEC, 61, (17,), env.cleanup_id)
    head = git(env.spec, "rev-parse", binding.head_ref)
    proof = env.publisher().validate_head(binding, env.parent, head, env.adopted)
    assert (proof.head_sha, proof.parent_sha, proof.path, proof.mode) == (head, env.parent, "changes/17.md", "100644")
    assert proof.blob_sha == git(env.spec, "rev-parse", env.parent + ":changes/17.md")
    assert git(env.spec, "show", head + ":changes/19.md") == "Other work's specification"
    assert git(env.spec, "rev-parse", "planned") == target and git(env.product, "rev-parse", "main") == env.product_tip
    assert env.github.creations == env.github.ref_writes == 1
    assert env.read() == env.publish() == binding


@pytest.mark.parametrize("state", ["open", "closed", "merged"])
def test_lost_create_visibility_and_closed_pr_reconcile_without_republication(tmp_path, state):
    env = PublicationScenario(tmp_path)
    env.github.lose_create_response = True
    with pytest.raises(CleanupPublicationPending):
        env.publish()
    assert env.github.creations == 1
    env.github.hidden = True
    with pytest.raises(CleanupPublicationPending):
        env.publish()
    env.github.list_error = True
    with pytest.raises(OSError):
        env.read()
    env.github.list_error = env.github.hidden = False
    pr = env.github.pr
    if state != "open":
        pr.update(state="closed", merged=state == "merged")
        if pr["merged"]:
            git(env.spec, "update-ref", "refs/heads/planned", pr["head"]["sha"], env.parent)
            pr["merge_commit_sha"] = pr["head"]["sha"]
        git(env.spec, "update-ref", "-d", "refs/heads/" + pr["head"]["ref"])
    binding = env.publish(lambda: pytest.fail("Readback must not request another publication"))
    assert binding == env.read() and binding.pr_number == 61 and env.github.creations == env.github.ref_writes == 1


def test_competing_publishers_and_restart_before_ref_only_create_one_pr(tmp_path):
    env = PublicationScenario(tmp_path)
    env.github.fail_ref = True
    with pytest.raises(TimeoutError):
        env.publish()
    prior = git(env.spec, "fsck", "--no-reflogs", "--unreachable")
    possible = [entry.split()[-1] for entry in prior.splitlines() if "commit" in entry]
    assert len(possible) == 1
    env.github.fail_ref = False
    with ThreadPoolExecutor(max_workers=2) as pool:
        bindings = list(pool.map(lambda _: env.publish(), range(2)))
    assert bindings[0] == bindings[1] and env.github.creations == env.github.ref_writes == 1
    assert git(env.spec, "rev-parse", bindings[0].head_ref) == possible[0]


@pytest.mark.parametrize("change", ["replaced", "restored", "not_regular", "wrong_pair", "wrong_issue"])
def test_conflicting_source_never_creates_cleanup_branch_or_pr(tmp_path, change):
    env = PublicationScenario(tmp_path)
    if change == "wrong_pair":
        env.adopted = replace(env.adopted, specification_repository=PRODUCT)
    elif change == "wrong_issue":
        env.terminal = replace(env.terminal, issue_number=19)
    else:
        path = env.spec / "changes/17.md"
        original = path.read_text()
        path.unlink()
        if change == "not_regular":
            path.symlink_to("19.md")
        else:
            path.write_text("Unapproved new content")
        git(env.spec, "add", "changes/17.md")
        git(env.spec, "commit", "-qm", "Replace the target file")
        if change == "restored":
            path.write_text(original)
            git(env.spec, "commit", "-qam", "Reintroduce same old bytes")
    with pytest.raises(CleanupPublicationConflict):
        env.publish()
    assert env.github.ref_writes == env.github.commit_writes == env.github.creations == 0


@pytest.mark.parametrize("change", ["wrong_marker", "same_number_in_product", "wrong_target", "other_file", "two_prs"])
def test_ambiguous_or_rewritten_branch_never_confirms_the_reserved_role(tmp_path, change):
    env = PublicationScenario(tmp_path)
    env.github.lose_create_response = True
    with pytest.raises(CleanupPublicationPending):
        env.publish()
    pr = env.github.pr
    if change == "wrong_marker":
        pr["body"] = "Unrelated body"
    elif change == "same_number_in_product":
        pr["base"]["repo"].update(full_name=PRODUCT, id=PAIR.implementation.repository_id)
    elif change == "wrong_target":
        pr["base"]["ref"] = pr["head"]["ref"]
    elif change == "two_prs":
        env.github.api.pulls.list = lambda *a, **kw: [{"number": 61}, {"number": 87}]
    else:
        head = pr["head"]["sha"]
        git(env.spec, "read-tree", head)
        git(env.spec, "update-index", "--force-remove", "changes/19.md")
        wrong = git(env.spec, "commit-tree", git(env.spec, "write-tree"), "-p", env.parent, data=git(env.spec, "show", "-s", "--format=%B", head))
        git(env.spec, "update-ref", "refs/heads/" + pr["head"]["ref"], wrong, head)
    with pytest.raises(CleanupPublicationConflict):
        env.read()
    assert env.github.creations == env.github.ref_writes == 1
    assert env.publisher().ledger_for(SPEC).get_by_pr(61).binding is None


def test_lost_create_missing_both_pr_and_branch_never_reconstructs_or_resends(tmp_path):
    env = PublicationScenario(tmp_path)
    env.github.lose_create_response = True
    with pytest.raises(CleanupPublicationPending):
        env.publish()
    pr = env.github.pr
    ref = "refs/heads/" + pr["head"]["ref"]
    git(env.spec, "update-ref", "-d", ref, pr["head"]["sha"])
    env.github.hidden = True
    with pytest.raises(CleanupPublicationPending):
        env.publish(lambda: pytest.fail("Possible create must suppress every new publication write"))
    assert env.github.creations == env.github.ref_writes == env.github.commit_writes == 1
    # The server can expose the closed PR while its head ref is still absent.
    env.github.hidden = False
    pr["state"] = "closed"
    assert env.read().pr_number == 61 and env.github.ref_writes == 1


def test_final_publication_guard_fences_a_retired_role_and_never_opens_pr(tmp_path):
    env = PublicationScenario(tmp_path)

    def retire_after_branch():
        if env.github.ref_writes:
            ledger = env.publisher().ledger_for(SPEC)
            binding = ledger.get_active(17, WorkflowPrPurpose.CANCELLATION_CLEANUP, implementation_repository=PRODUCT).binding
            assert ledger.retire(binding.binding_id).binding is not None

    with pytest.raises(CleanupPublicationConflict):
        env.publish(retire_after_branch)
    assert env.github.ref_writes == 1 and env.github.creations == 0


def test_last_executable_artifact_removes_only_its_tree_entry(tmp_path):
    env = PublicationScenario(tmp_path)
    git(env.spec, "rm", "changes/19.md")
    target = env.spec / env.adopted.path
    target.chmod(0o755)
    git(env.spec, "add", env.adopted.path)
    git(env.spec, "commit", "-qm", "Adopt executable file as the only remaining artifact")
    env.parent = git(env.spec, "rev-parse", "HEAD")
    env.adopted = replace(env.adopted, commit=env.parent, head_sha=env.parent)
    binding = env.publish()
    head = git(env.spec, "rev-parse", binding.head_ref)
    assert env.publisher().validate_head(binding, env.parent, head, env.adopted).mode == "100755"
    assert git(env.spec, "ls-tree", head, "--", "changes") == ""
    assert git(env.spec, "ls-tree", env.parent, "--", "changes")
