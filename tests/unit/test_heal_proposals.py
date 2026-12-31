"""Self-heal is a proposal until a human accepts it (design §7.3)."""

from __future__ import annotations

import pytest

from webprobe import heal
from webprobe.schemas import SelectorChange
from webprobe.triage.healer import Healer

TEST_SRC = 'def test_x(page):\n    page.get_by_test_id("nav-home").click()\n    assert True\n'
CHANGE = SelectorChange(node_id="node_root", element_id="nav_home",
                        old_best="testid:nav-home", new_best="testid:nav-start")


@pytest.fixture
def test_file(tmp_path):
    path = tmp_path / "test_case-1.py"
    path.write_text(TEST_SRC, encoding="utf-8")
    return path


def test_propose_does_not_touch_the_file(test_file):
    patch = Healer().propose(test_file, CHANGE, "CASE-1")
    assert patch.status == "proposed"
    assert test_file.read_text(encoding="utf-8") == TEST_SRC


def test_accept_applies_only_the_locator(test_file):
    patches = [Healer().propose(test_file, CHANGE, "CASE-1")]
    heal.accept(patches, "HP-001")
    text = test_file.read_text(encoding="utf-8")
    assert "nav-start" in text and "nav-home" not in text
    assert "assert True" in text  # assertions are never touched
    assert patches[0].status == "applied" and patches[0].applied


def test_reject_leaves_file_alone_and_records_reason(test_file):
    patches = [Healer().propose(test_file, CHANGE, "CASE-1")]
    heal.reject(patches, "HP-001", "这是故意改名的")
    assert test_file.read_text(encoding="utf-8") == TEST_SRC
    assert patches[0].status == "rejected"
    assert patches[0].reason == "这是故意改名的"


def test_decisions_are_final(test_file):
    patches = [Healer().propose(test_file, CHANGE, "CASE-1")]
    heal.reject(patches, "HP-001", "no")
    with pytest.raises(heal.ProposalError, match="不能再次决定"):
        heal.accept(patches, "HP-001")


def test_reject_requires_reason(test_file):
    patches = [Healer().propose(test_file, CHANGE, "CASE-1")]
    with pytest.raises(heal.ProposalError, match="附理由"):
        heal.reject(patches, "HP-001", "  ")


def test_accept_fails_cleanly_when_file_changed(test_file):
    patches = [Healer().propose(test_file, CHANGE, "CASE-1")]
    test_file.write_text("# rewritten by a human\n", encoding="utf-8")
    with pytest.raises(heal.ProposalError, match="无法应用"):
        heal.accept(patches, "HP-001")


def test_merge_keeps_history_and_replaces_undecided(test_file):
    first = Healer().propose(test_file, CHANGE, "CASE-1")
    existing = [first.model_copy(update={"status": "rejected", "reason": "no"})]
    fresh = [Healer().propose(test_file, CHANGE, "CASE-1")]
    merged = heal.merge(existing, fresh)
    # the rejected change is not re-proposed; history is kept
    assert [p.status for p in merged] == ["rejected"]


def test_unknown_id_is_key_error(test_file):
    with pytest.raises(KeyError):
        heal.find([], "HP-009")
