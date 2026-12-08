"""The recorded planning role controls parent and child implementation authority."""

import pytest

from auto_coder.managed_family import ManagedFamilyAuthority, ManagedFamilyStore
from auto_coder.managed_implementation_contract import ManagedContractUnavailable, ManagedImplementationContracts
from auto_coder.specification_work_state import WorkStateStore
from tests.test_managed_family import FamilyNative
from tests.test_specification_candidate_publication import PAIR, PRODUCT


@pytest.mark.parametrize("closed_children", [(), (17,), (17, 19)])
def test_registered_tracking_parent_never_acquires_implementation_after_child_closure(closed_children):
    github = FamilyNative(PAIR, 7, (17, 19))
    work = WorkStateStore()
    plan = ManagedFamilyAuthority(github, store=ManagedFamilyStore(work)).submit(PRODUCT, 7, "registered-parent", pair=PAIR, capture_submission=True)
    for number in closed_children:
        github.issues[number]["state"] = "closed"
    assert plan.tracking
    with pytest.raises(ManagedContractUnavailable):
        ManagedImplementationContracts(github, work=work).resolve_attempt(PRODUCT, 7, "parent-execution", incarnation="obsolete")
    assert work.work(PRODUCT, 7).adopted is None
