"""Pinned specification inputs for focused review/repair mechanism tests.

Tests exercising the real role ledger, adoption and native finalization use the
two-repository workflow fixtures. Here the input port supplies that prior step's
specific product PR and Git revision while the review mechanism runs normally.
"""

from pathlib import Path
from shutil import which
from subprocess import PIPE, Popen

from auto_coder import adversarial_validator, issue_context, pr_processor
from auto_coder.issue_context import IssueOracleResolution, VerifiedIssueOracle
from auto_coder.managed_implementation_contract import ManagedImplementationContract
from auto_coder.specification_artifact import SpecificationArtifactReference, SpecificationArtifactSuccess, parse_specification_artifact
from auto_coder.specification_repository import ResolvedRepositoryIdentity, ResolvedSpecificationPair
from auto_coder.specification_work_state import AdoptedRevision


class ReviewSpecifications:
    def __init__(self, monkeypatch, root: Path):
        self.git = which("git")
        assert self.git, "Git is required by the specification fixture"
        self.root = root / "review-specifications"
        self.checkout = self.root
        self.revisions = {}
        self.previous = issue_context.resolve_issue_oracles
        for module in (adversarial_validator, issue_context, pr_processor):
            monkeypatch.setattr(module, "resolve_issue_oracles", self.resolve)

    def _git(self, *args):
        # The surrounding tests may stub external tool launches by name. This
        # is a local object database with no remotes or credential machinery.
        with Popen([self.git, "-C", str(self.checkout), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", *args], stdout=PIPE, stderr=PIPE) as process:
            output, error = process.communicate()
            assert process.returncode == 0, error.decode()
            return output

    def adopt(self, repository: str, pr_number: int, issue_number: int, document: str) -> None:
        self.checkout = self.root.joinpath(*repository.split("/"))
        if not self.checkout.exists():
            self.checkout.mkdir(parents=True)
            self._git("init", "-q", "-b", "main")
        specification = repository.rsplit("/", 1)[0] + "/planning"
        path = f"changes/{issue_number}.md"
        file = self.checkout / path
        file.parent.mkdir(exist_ok=True)
        if not file.exists() or file.read_text() != document:
            file.write_text(document)
            self._git("add", "--", path)
            self._git("commit", "-qm", f"Adopt {repository} issue {issue_number}")
        revision = self._git("log", "-1", "--format=%H", "--", path).decode().strip()
        reference = SpecificationArtifactReference(repository, specification, issue_number, revision, path)
        artifact = parse_specification_artifact(reference, self._git("show", f"{revision}:{path}"))
        if not isinstance(artifact, SpecificationArtifactSuccess):
            self.revisions[repository, pr_number] = IssueOracleResolution(error=artifact.detail, managed_unavailable=True)
            return
        pair = ResolvedSpecificationPair(ResolvedRepositoryIdentity(repository, 31, "main"), ResolvedRepositoryIdentity(specification, 41, "main"), specification)
        adoption = AdoptedRevision(revision, repository, issue_number, pair, specification, 71, revision, revision, path)
        contract = ManagedImplementationContract(adoption, artifact)
        oracle = VerifiedIssueOracle(issue_number, "Adopted change specification", artifact.text, retrieval_mode="adopted_specification")
        self.revisions[repository, pr_number] = IssueOracleResolution((issue_number,), (oracle,), managed_contract=contract)

    def resolve(self, github_client, repo_name, pr_data=None, pr_body="", bypass_cache=False):
        resolution = self.revisions.get((repo_name, (pr_data or {}).get("number")))
        return resolution if resolution is not None else self.previous(github_client, repo_name, pr_data, pr_body, bypass_cache)
