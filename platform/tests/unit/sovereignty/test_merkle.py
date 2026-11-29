"""E2-T2: Merkle tree root, proofs, tamper detection and throughput."""

from __future__ import annotations

import os
import time

import pytest

from tidal.merkle import (
    MerkleError,
    merkle_proof,
    merkle_root,
    verify_proof,
    verify_root,
)


def leaves(count: int) -> list[str]:
    return [f"{index:064x}" for index in range(count)]


def test_empty_batch_rejected() -> None:
    with pytest.raises(MerkleError):
        merkle_root([])


def test_empty_proof_rejected() -> None:
    with pytest.raises(MerkleError):
        merkle_proof([], 0)


@pytest.mark.parametrize("bad", ["", "xyz", "abc", "0x12", "aa" * 31])
def test_invalid_leaf_rejected(bad: str) -> None:
    with pytest.raises(MerkleError):
        merkle_root([bad])


def test_single_leaf_root_is_domain_separated() -> None:
    root = merkle_root(["ab" * 32])
    assert len(root) == 64
    assert root != "ab" * 32
    assert merkle_proof(["ab" * 32], 0) == ()
    assert verify_proof("ab" * 32, (), root) is True


@pytest.mark.parametrize("count", [2, 3, 4, 5, 7, 8, 9, 16, 17])
def test_every_proof_verifies(count: int) -> None:
    batch = leaves(count)
    root = merkle_root(batch)
    for index, leaf in enumerate(batch):
        proof = merkle_proof(batch, index)
        assert verify_proof(leaf, proof, root) is True, (count, index)


def test_root_is_stable_and_order_sensitive() -> None:
    a = leaves(5)
    b = list(reversed(a))
    assert merkle_root(a) == merkle_root(list(a))
    assert merkle_root(a) != merkle_root(b)


def test_odd_node_promotion_is_stable() -> None:
    batch = leaves(3)
    assert merkle_root(batch) == merkle_root(batch)
    assert len(merkle_proof(batch, 2)) == 2


def test_index_out_of_range_rejected() -> None:
    with pytest.raises(MerkleError):
        merkle_proof(leaves(4), 4)
    with pytest.raises(MerkleError):
        merkle_proof(leaves(4), -1)


def test_tampered_leaf_proof_fails() -> None:
    batch = leaves(9)
    root = merkle_root(batch)
    tampered = "ff" * 32
    proof = merkle_proof(batch, 4)
    assert verify_proof(tampered, proof, root) is False


def test_verify_root_fast_path() -> None:
    batch = leaves(100)
    root = merkle_root(batch)
    assert verify_root(batch, root) is True
    changed = [*batch[:-1], "ee" * 32]
    assert verify_root(changed, root) is False


def test_verify_proof_rejects_malformed_input_without_raising() -> None:
    root = merkle_root(leaves(4))
    assert verify_proof("not-hex", (), root) is False
    assert verify_proof(leaves(4)[0], ("zz",), root) is False
    assert verify_proof(leaves(4)[0], (), "short") is False


def test_ten_thousand_entry_root_is_fast() -> None:
    batch = leaves(10_000)
    started = time.perf_counter()
    root = merkle_root(batch)
    elapsed = time.perf_counter() - started
    assert len(root) == 64
    assert elapsed < 2.0


def test_parallel_chunking_matches_proofs() -> None:
    batch = leaves(30_000)
    root = merkle_root(batch)
    for index in (0, 1, 15_000, 29_998, 29_999):
        assert verify_proof(batch[index], merkle_proof(batch, index), root) is True
    assert verify_root(batch, root) is True


@pytest.mark.slow
def test_one_million_entry_verification_under_five_seconds() -> None:
    load = os.getloadavg()[0]
    if load > 8:
        pytest.skip(f"system load {load:.1f} too high for wall-clock benchmark")
    batch = leaves(1_000_000)
    started = time.perf_counter()
    root = merkle_root(batch)
    elapsed = time.perf_counter() - started
    assert verify_root(batch, root) is True
    assert elapsed < 5.0, f"1M Merkle root took {elapsed:.2f}s"