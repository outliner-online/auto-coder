"""Use real Git object histories on each side of the planning publication boundary."""

import base64
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from auto_coder.github_app_reviewer import ReviewerAppIdentity, ReviewPublicationResult
from auto_coder.specification_candidate_publication import SpecificationCandidatePublisher
from auto_coder.specification_repository import ResolvedRepositoryIdentity, ResolvedSpecificationPair
from auto_coder.workflow_pr_binding import WorkflowPrBindingRepository, WorkflowPrMemberIdentity, WorkflowPrPurpose

pytestmark = pytest.mark.usefixtures("_use_real_commands")
PRODUCT, SPEC = "example/application", "example/planning"
PAIR = ResolvedSpecificationPair(ResolvedRepositoryIdentity(PRODUCT, 41, "main"), ResolvedRepositoryIdentity(SPEC, 42, "planned"), SPEC)
MEMBERS = (WorkflowPrMemberIdentity(PRODUCT, 17, 7), WorkflowPrMemberIdentity(PRODUCT, 19, 7))
DOCUMENTS = {n: f"## Requirements\nREQ-001: Implement change {n}.\n" for n in (17, 19)}


def git(path: Path, *args: str, data: str | None = None) -> str:
    return subprocess.run(["git", *args], input=data, cwd=path, text=True, env={**os.environ, "GIT_INDEX_FILE": str(path / ".git" / "publication-index")}, capture_output=True, check=True).stdout.strip()


def make_repo(path: Path, repository: str, branch: str) -> str:
    path.mkdir()
    git(path, "init", "-q", "-b", branch)
    git(path, "remote", "add", "origin", f"https://github.com/{repository}.git")
    git(path, "config", "user.email", "tests@example.com")
    git(path, "config", "user.name", "Tests")
    (path / "README.md").write_text("Original contents\n")
    git(path, "add", "README.md")
    git(path, "commit", "-qm", "Baseline")
    return git(path, "rev-parse", "HEAD")


class MissingRef(Exception):
    status_code = 404


class PlanningGitHub:
    next_pr_number = 61

    """A controlled GitHub boundary with the same atomic ref operations as the remote."""

    def __init__(self, path):
        self.path = path
        self.api = SimpleNamespace(repos=SimpleNamespace(get=lambda *_: {"full_name": SPEC, "id": 42}), git=self, pulls=SimpleNamespace(create=self.open_pr))
        self.pr = None
        self.lose_create_response = True
        self.creations = 0
        self.cas_writes = 0

    def api_for(self, repository, **_kwargs):
        assert repository == SPEC
        return self.api

    def get_ref(self, owner, repo, ref):
        assert f"{owner}/{repo}" == SPEC
        try:
            return {"object": {"sha": git(self.path, "rev-parse", "--verify", "refs/" + ref)}}
        except subprocess.CalledProcessError as exc:
            raise MissingRef() from exc

    def get_commit(self, owner, repo, commit):
        assert f"{owner}/{repo}" == SPEC
        return {
            "sha": commit,
            "tree": {"sha": git(self.path, "rev-parse", commit + "^{tree}")},
            "parents": [{"sha": sha} for sha in git(self.path, "show", "-s", "--format=%P", commit).split()],
            "message": git(self.path, "show", "-s", "--format=%B", commit),
        }

    def get_tree(self, owner, repo, tree):
        assert f"{owner}/{repo}" == SPEC
        entries = []
        for line in git(self.path, "ls-tree", tree).splitlines():
            meta, path = line.split("\t")
            mode, kind, sha = meta.split()
            entries.append({"path": path, "mode": mode, "type": kind, "sha": sha})
        return {"tree": entries, "truncated": False}

    def create_tree(self, owner, repo, tree, base_tree):
        assert f"{owner}/{repo}" == SPEC
        git(self.path, "read-tree", base_tree)
        for f in tree:
            blob = git(self.path, "hash-object", "-w", "--stdin", data=f["content"])
            git(self.path, "update-index", "--add", "--cacheinfo", f["mode"], blob, f["path"])
        return {"sha": git(self.path, "write-tree")}

    def create_commit(self, owner, repo, message, tree, parents):
        assert f"{owner}/{repo}" == SPEC
        return {"sha": git(self.path, "commit-tree", tree, "-p", parents[0], data=message)}

    def create_ref(self, owner, repo, ref, sha):
        assert f"{owner}/{repo}" == SPEC
        git(self.path, "update-ref", ref, sha, "0" * 40)
        return {"object": {"sha": sha}}

    def graphql_query(self, mutation, variables, *, repo_name, required_permissions):
        assert "createCommitOnBranch" in mutation and repo_name == SPEC
        args = variables["input"]
        assert args["branch"]["repositoryNameWithOwner"] == SPEC and required_permissions == {"contents": "write"}
        parent = args["expectedHeadOid"]
        files = [{"path": f["path"], "mode": "100644", "content": base64.b64decode(f["contents"]).decode()} for f in args["fileChanges"]["additions"]]
        tree = self.create_tree(*SPEC.split("/"), files, git(self.path, "rev-parse", parent + "^{tree}"))
        sha = self.create_commit(*SPEC.split("/"), args["message"]["headline"] + "\n\n" + args["message"]["body"], tree["sha"], [parent])["sha"]
        git(self.path, "update-ref", "refs/heads/" + args["branch"]["branchName"], sha, parent)
        self.cas_writes += 1
        return {"data": {"createCommitOnBranch": {"commit": {"oid": sha}}}}

    def open_pr(self, owner, repo, *, title, body, head, base):
        assert f"{owner}/{repo}" == SPEC and base == "planned"
        assert self.pr is None
        self.pr = {"number": self.next_pr_number, "body": body, "state": "open", "base": {"repo": {"full_name": SPEC}, "ref": base}, "head": {"repo": {"full_name": SPEC}, "ref": head}}
        self.creations += 1
        if self.lose_create_response:
            self.lose_create_response = False
            raise TimeoutError("Create response lost")
        return self.pr

    def find_pr_by_head_branch_strict(self, repository, branch):
        assert repository == SPEC
        return self.pr if self.pr and self.pr["head"]["ref"] == branch else None

    def get_pull_request_metadata_strict(self, repository, number):
        assert repository == SPEC and self.pr["number"] == number
        pr = dict(self.pr)
        for field in ("head", "base"):
            ref = pr[field]["ref"]
            pr[field] = {**pr[field], "sha": git(self.path, "rev-parse", "refs/heads/" + ref)}
        return pr


class Reviewer:
    def __init__(self):
        self.history = []

    def get_identity(self):
        return ReviewerAppIdentity("reviewer[bot]", 100)

    def find_exact_pr_review(self, repository, number, head, body):
        key = (repository, number, head, body)
        if key in self.history:
            return ReviewPublicationResult(True, str(self.history.index(key) + 1), "")
        return ReviewPublicationResult(False, "", "Exact authenticated review was not found")

    def publish_exact_pr_review(self, repository, number, head, body, authorize):
        assert repository == SPEC and authorize()
        self.history.append((repository, number, head, body))
        return ReviewPublicationResult(True, str(len(self.history)), "")


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTO_CODER_RUNTIME_ROOT", str(tmp_path / "locks"))
    source = make_repo(tmp_path / "p", PRODUCT, "main")
    checkout = tmp_path / "s"
    base = make_repo(checkout, SPEC, "planned")
    github = PlanningGitHub(checkout)
    reviewer = Reviewer()

    def ledger(repository):
        return WorkflowPrBindingRepository(repository, tmp_path / "bindings.json")

    publisher = SpecificationCandidatePublisher(github, ledger_for=ledger, reviewer_for=lambda _: reviewer)
    return publisher, github, reviewer, checkout, source, base


def test_publish_retry_repair_and_review_pinned_to_member_set(setup):
    publisher, github, reviewer, checkout, source, base = setup
    args = (PAIR, MEMBERS, "attempt", source, DOCUMENTS, base)
    with pytest.raises(TimeoutError):
        publisher.publish(*args)
    binding = publisher.publish(*args)
    first = github.get_pull_request_metadata_strict(SPEC, 61)["head"]["sha"]
    assert binding.repository == SPEC and binding.pr_number == 61 and binding.members == (17, 19)
    assert github.creations == 1 and github.cas_writes == 0 and first != base
    before = publisher.snapshot(binding, checkout, first)
    assert before.changed_paths == ("changes/17.md", "changes/19.md")
    assert before.artifacts[17].text == DOCUMENTS[17]
    assert publisher.previous_documents(binding, checkout, first) == {}
    assert publisher.publish_findings(binding, first, "Repair REQ-001") == 1
    assert publisher.publish_findings(binding, first, "Repair REQ-001") == 1
    repaired = {**DOCUMENTS, 17: DOCUMENTS[17].replace("change 17", "the clarified change")}
    assert publisher.publish(PAIR, MEMBERS, "attempt", source, repaired, first) == binding
    second = github.get_pull_request_metadata_strict(SPEC, 61)["head"]["sha"]
    assert first != second and git(checkout, "rev-parse", second + "^") == first
    assert publisher.snapshot(binding, checkout, second).artifacts[17].text == repaired[17]
    assert publisher.previous_documents(binding, checkout, second) == DOCUMENTS
    with pytest.raises(RuntimeError, match="head changed"):
        publisher.publish_findings(binding, first, "Old pass")
    assert publisher.publish_findings(binding, second, "Ready") == 2
    assert [(s, n, h, b.split("\n\n", 1)[1]) for s, n, h, b in reviewer.history] == [(SPEC, 61, first, "Repair REQ-001"), (SPEC, 61, second, "Ready")]
    native_review = {"user": {"login": "reviewer[bot]"}, "commit_id": second, "body": reviewer.history[1][3]}
    assert publisher.is_own_finding(binding, native_review)
    assert not publisher.is_own_finding(binding, {**native_review, "user": {"login": "user"}})
    assert not publisher.is_own_finding(binding, {**native_review, "commit_id": first})
    with pytest.raises(RuntimeError, match="changed since"):
        publisher.publish(*args)
    assert github.cas_writes == 1
    assert git(checkout, "rev-parse", "planned") == base
    assert git(checkout.parent / "p", "rev-parse", "main") == source
    assert not (checkout.parent / "p" / "changes").exists()


def test_wrong_paths_checkout_and_member_ownership(setup):
    publisher, github, _, checkout, source, base = setup
    with pytest.raises(ValueError, match="exact owned"):
        publisher.publish(PAIR, MEMBERS, "attempt", source, {**DOCUMENTS, 22: "unowned"}, base)
    assert github.pr is None
    github.lose_create_response = False
    binding = publisher.publish(PAIR, MEMBERS, "attempt", source, DOCUMENTS, base)
    head = github.get_pull_request_metadata_strict(SPEC, 61)["head"]["sha"]
    with pytest.raises(ValueError, match="origin"):
        publisher.snapshot(binding, checkout.parent / "p", head)
    git(checkout, "read-tree", head)
    git(checkout, "update-index", "--force-remove", "README.md")
    blob = git(checkout, "rev-parse", head + ":README.md")
    git(checkout, "update-index", "--add", "--cacheinfo", "100644", blob, "changes/17.md")
    moved = git(checkout, "commit-tree", git(checkout, "write-tree"), "-p", head, data="Move unrelated file to a declared path")
    git(checkout, "update-ref", "refs/heads/" + binding.head_ref, moved, head)
    with pytest.raises(ValueError, match="outside its declared"):
        publisher.snapshot(binding, checkout, moved)
    git(checkout, "branch", "unexpected", base)
    github.pr["base"]["ref"] = "unexpected"
    with pytest.raises(RuntimeError, match="identity"):
        publisher.publish_findings(binding, moved, "Invalid")


@pytest.mark.parametrize("lost_after", ["commit", "pr"])
def test_resume_without_regenerating_documents_and_reject_unattributed_content(setup, monkeypatch, lost_after):
    publisher, github, _, checkout, source, base = setup
    original_open = github.api.pulls.create
    if lost_after == "commit":

        def before_open(*_args, **_kwargs):
            raise TimeoutError("Stopped before PR create")

        monkeypatch.setattr(github.api.pulls, "create", before_open)
    with pytest.raises(TimeoutError):
        publisher.publish(PAIR, MEMBERS, "attempt", source, DOCUMENTS, base)
    binding = publisher.ledger_for(SPEC).get_active(17, WorkflowPrPurpose.SPECIFICATION, implementation_repository=PRODUCT).binding
    restarted = SpecificationCandidatePublisher(github, ledger_for=publisher.ledger_for)
    with pytest.raises(RuntimeError, match="recorded publication"):
        restarted.reconcile(binding, PAIR, "a" * 40, checkout)
    github.lose_create_response = False
    monkeypatch.setattr(github.api.pulls, "create", original_open)
    recovered = restarted.reconcile(binding, PAIR, source, checkout, allow_create=False)
    assert (recovered.pr_number if recovered else None) == (61 if lost_after == "pr" else None)
    assert github.creations == (1 if lost_after == "pr" else 0)
    result = restarted.reconcile(binding, PAIR, source, checkout)
    assert result.pr_number == 61 and result.state == "confirmed" and result.binding_id == binding.binding_id
    assert github.cas_writes == 0 and github.creations == 1
    assert restarted.reconcile(result, PAIR, source, checkout) == result


def test_copied_commit_message_cannot_correlate_rewritten_files(setup):
    publisher, github, _, checkout, source, base = setup
    args = PAIR, MEMBERS, "attempt", source, DOCUMENTS, base
    with pytest.raises(TimeoutError):
        publisher.publish(*args)
    branch = github.pr["head"]["ref"]
    head = git(checkout, "rev-parse", branch)
    git(checkout, "read-tree", head)
    blob = git(checkout, "hash-object", "-w", "--stdin", data="An unrelated working tree edit")
    git(checkout, "update-index", "--add", "--cacheinfo", "100644", blob, "extra.md")
    rewritten = git(checkout, "commit-tree", git(checkout, "write-tree"), "-p", base, data=git(checkout, "show", "-s", "--format=%B", head))
    git(checkout, "update-ref", "refs/heads/" + branch, rewritten, head)
    with pytest.raises(RuntimeError, match="changed since"):
        publisher.publish(*args)
    assert github.creations == 1 and github.cas_writes == 0


def test_malformed_contract_remains_reviewable_only_as_exact_raw_input(setup):
    publisher, github, _, checkout, source, base = setup
    github.lose_create_response = False
    malformed = {**DOCUMENTS, 17: "## Requirements\nThis requirement lost its stable identifier.\n"}
    binding = publisher.publish(PAIR, MEMBERS, "attempt", source, malformed, base)
    head = github.get_pull_request_metadata_strict(SPEC, 61)["head"]["sha"]
    # Once confirmed, the durable role survives edits to the PR body.
    github.pr["body"] = "Updated display text"
    snapshot = publisher.snapshot(binding, checkout, head)
    assert snapshot.documents == malformed and set(snapshot.artifacts) == {19}
    assert len(snapshot.invalid_contracts) == 1 and "changes/17.md" in snapshot.invalid_contracts[0]
    assert snapshot.repair_inputs == {17: malformed[17]}
    publisher.publish(PAIR, MEMBERS, "attempt", source, DOCUMENTS, head)
    repaired = github.get_pull_request_metadata_strict(SPEC, 61)["head"]["sha"]
    assert publisher.previous_documents(binding, checkout, repaired) == malformed
    assert publisher.snapshot(binding, checkout, repaired).invalid_contracts == ()
