import multiprocessing
import os
import sqlite3
import stat
from multiprocessing.synchronize import Barrier
from pathlib import Path

import pytest

from mcp_guardrails.approvals import ApprovalError, ApprovalStore

CALL = ("fixer", "t.close", {"id": "T-1"})


@pytest.fixture
def store(tmp_path: Path) -> ApprovalStore:
    return ApprovalStore(tmp_path / "state.db")


def test_an_approval_works_once(store: ApprovalStore) -> None:
    store.request("r1", *CALL, 60)
    assert not store.claim("r1", *CALL), "still pending"
    store.approve("r1")
    assert store.claim("r1", *CALL)
    assert not store.claim("r1", *CALL)


@pytest.mark.parametrize(
    "other",
    [
        ("triage", "t.close", {"id": "T-1"}),
        ("fixer", "t.delete", {"id": "T-1"}),
        ("fixer", "t.close", {"id": "T-2"}),
        ("fixer", "t.close", {"id": "T-1", "force": True}),
        ("fixer", "t.close", {}),
    ],
)
def test_an_approval_is_bound_to_the_exact_call(store: ApprovalStore, other: tuple[str, str, dict]) -> None:
    store.request("r1", *CALL, 60)
    store.approve("r1")
    assert not store.claim("r1", *other)
    assert store.claim("r1", *CALL), "a wrong claim must not use up the approval"


def test_similar_values_are_different_arguments(store: ApprovalStore) -> None:
    store.request("r1", "fixer", "t.close", {"n": 1}, 60)
    store.approve("r1")
    for value in (True, 1.0, "1", [1]):
        assert not store.claim("r1", "fixer", "t.close", {"n": value})


def test_key_order_does_not_matter(store: ApprovalStore) -> None:
    store.request("r1", "fixer", "t.close", {"a": 1, "b": 2}, 60)
    store.approve("r1")
    assert store.claim("r1", "fixer", "t.close", {"b": 2, "a": 1})


def test_a_denied_request_cannot_be_used_or_approved(store: ApprovalStore) -> None:
    store.request("r1", *CALL, 60)
    store.deny("r1")
    assert store.status("r1") == "denied"
    with pytest.raises(ApprovalError):
        store.approve("r1")
    assert not store.claim("r1", *CALL)


def test_an_expired_request_cannot_be_approved(store: ApprovalStore) -> None:
    store.request("r1", *CALL, -1)
    assert store.pending() == []
    with pytest.raises(ApprovalError, match="expired"):
        store.approve("r1")


def test_an_approval_expires(store: ApprovalStore, tmp_path: Path) -> None:
    store.request("r1", *CALL, 60)
    store.approve("r1")
    with sqlite3.connect(tmp_path / "state.db") as db:
        db.execute("UPDATE requests SET expires_at = 1")
    assert not store.claim("r1", *CALL)


def test_a_withdrawn_request_cannot_be_approved(store: ApprovalStore) -> None:
    store.request("r1", *CALL, 60)
    store.withdraw("r1")
    with pytest.raises(ApprovalError):
        store.approve("r1")


def test_old_requests_are_removed(store: ApprovalStore, tmp_path: Path) -> None:
    store.request("old", *CALL, -1)
    store.request("new", *CALL, 60)
    with sqlite3.connect(tmp_path / "state.db") as db:
        assert db.execute("SELECT id FROM requests").fetchall() == [("new",)]


def test_arguments_cannot_control_the_terminal(store: ApprovalStore) -> None:
    store.request("r1", "fixer", "t.close", {"id": "\x1b[2J\u202e\n"}, 60)
    assert store.pending()[0].arguments == r'{"id": "\u001b[2J\u202e\n"}'


def test_values_without_a_json_form_are_refused(store: ApprovalStore) -> None:
    with pytest.raises(ValueError):
        store.request("r1", "fixer", "t.close", {"n": float("nan")}, 60)


def test_file_is_private(tmp_path: Path) -> None:
    path = tmp_path / "new" / "state.db"
    old_umask = os.umask(0)
    try:
        ApprovalStore(path)
    finally:
        os.umask(old_umask)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_a_deleted_file_is_not_recreated(store: ApprovalStore, tmp_path: Path) -> None:
    (tmp_path / "state.db").unlink()
    with pytest.raises(sqlite3.OperationalError):
        store.status("r1")
    assert not (tmp_path / "state.db").exists()


def _claim_all(path: Path, ids: list[str], barrier: Barrier, won: "multiprocessing.Queue[list[str]]") -> None:
    store = ApprovalStore(path)
    mine = []
    for request_id in ids:
        barrier.wait()  # Both processes go for the same approval at the same moment.
        if store.claim(request_id, *CALL):
            mine.append(request_id)
    won.put(mine)


def test_two_processes_cannot_use_one_approval(store: ApprovalStore, tmp_path: Path) -> None:
    ids = [f"r{number}" for number in range(100)]
    for request_id in ids:
        store.request(request_id, *CALL, 60)
        store.approve(request_id)

    context = multiprocessing.get_context("spawn")
    barrier, won = context.Barrier(2, timeout=10), context.Queue()
    processes = [
        context.Process(target=_claim_all, args=(tmp_path / "state.db", ids, barrier, won)) for _ in range(2)
    ]
    for process in processes:
        process.start()
    claims = won.get(timeout=20) + won.get(timeout=20)
    for process in processes:
        process.join()

    assert sorted(claims) == sorted(ids), "every approval is used by exactly one process"
