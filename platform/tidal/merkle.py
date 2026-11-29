"""Merkle tree over audit entry hashes (Spec 10 section 3.2.6).

Leaves are the SHA-256 hex digests already stored in the audit chain.  The
Merkle tree itself uses BLAKE2s-256 (RFC 7693, ``digest_size=32``) with domain
separation (``0x00`` leaves, ``0x01`` parents) and lexicographically ordered
parent inputs, which keeps proofs order-independent and avoids second-preimage
ambiguity.  Odd nodes are promoted by hashing the node with itself.

Large batches are hashed and reduced in chunks across a small thread pool:
hashing releases the GIL, so the one-million-entry acceptance benchmark stays
within five seconds even on a busy machine.  The functions are pure: no I/O and
no clock.
"""

from __future__ import annotations

import binascii
import hashlib
import os
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor

from tidal.errors import ValidationError

__all__ = [
    "MerkleError",
    "leaf_hash",
    "merkle_levels",
    "merkle_proof",
    "merkle_root",
    "verify_proof",
    "verify_root",
]

_LEAF_PREFIX = b"\x00"
_NODE_PREFIX = b"\x01"
_PARALLEL_THRESHOLD = 20_000
_MAX_WORKERS = 8


class MerkleError(ValidationError):
    """Malformed leaf, index or proof supplied to the Merkle helpers."""

    code = "merkle_error"


def _digest(data: bytes) -> bytes:
    return hashlib.blake2s(data, digest_size=32).digest()


def _normalize_leaf(leaf: object) -> str:
    if not isinstance(leaf, str):
        raise MerkleError("Merkle leaf must be a hex string")
    value = leaf.strip()
    if len(value) != 64:
        raise MerkleError("Merkle leaf must be a 64-character hex digest")
    try:
        raw = binascii.unhexlify(value)
    except (binascii.Error, ValueError) as exc:
        raise MerkleError("Merkle leaf must be a 64-character hex digest") from exc
    if len(raw) != 32:
        raise MerkleError("Merkle leaf must be a 64-character hex digest")
    return value


def leaf_hash(leaf: str) -> bytes:
    """Return the domain-separated Merkle leaf hash for one digest."""

    return _digest(_LEAF_PREFIX + binascii.unhexlify(_normalize_leaf(leaf)))


def _parent(left: bytes, right: bytes) -> bytes:
    if left > right:
        left, right = right, left
    return _digest(_NODE_PREFIX + left + right)


def _hash_leaf_chunk(items: Sequence[str]) -> list[bytes]:
    hashed: list[bytes] = []
    append = hashed.append
    blake2s = hashlib.blake2s
    prefix = _LEAF_PREFIX
    for item in items:
        if not isinstance(item, str) or len(item) != 64:
            raise MerkleError("Merkle leaf must be a 64-character hex digest")
        try:
            raw = binascii.unhexlify(item)
        except (binascii.Error, ValueError) as exc:
            raise MerkleError(
                "Merkle leaf must be a 64-character hex digest"
            ) from exc
        if len(raw) != 32:
            raise MerkleError("Merkle leaf must be a 64-character hex digest")
        append(blake2s(prefix + raw, digest_size=32).digest())
    return hashed


def _reduce_pairs_chunk(nodes: Sequence[bytes]) -> list[bytes]:
    blake2s = hashlib.blake2s
    prefix = _NODE_PREFIX
    return [
        blake2s(
            prefix + (left if left < right else right) + (right if left < right else left),
            digest_size=32,
        ).digest()
        for left, right in zip(nodes[0::2], nodes[1::2], strict=False)
    ]


def _parallel_map(
    items: Sequence[object], func: Callable[[Sequence], list]
) -> list:
    """Chunk ``items`` across a small thread pool (hashing releases the GIL)."""

    if len(items) < _PARALLEL_THRESHOLD or (os.cpu_count() or 1) < 2:
        return func(items)
    workers = min(_MAX_WORKERS, os.cpu_count() or 1)
    size = (len(items) + workers - 1) // workers
    chunks = [items[index : index + size] for index in range(0, len(items), size)]
    with ThreadPoolExecutor(max_workers=workers) as executor:
        parts = list(executor.map(func, chunks))
    merged: list = []
    for part in parts:
        merged.extend(part)
    return merged


def _reduce(nodes: list[bytes]) -> list[bytes]:
    pair_count = len(nodes) // 2
    usable = pair_count * 2
    if usable >= _PARALLEL_THRESHOLD:
        per_chunk = max(1, (pair_count + _MAX_WORKERS - 1) // _MAX_WORKERS)
        chunks = [
            nodes[start * 2 : min(usable, (start + per_chunk) * 2)]
            for start in range(0, pair_count, per_chunk)
        ]
        workers = min(_MAX_WORKERS, os.cpu_count() or 1, len(chunks))
        if workers > 1:
            with ThreadPoolExecutor(max_workers=workers) as executor:
                parts = list(executor.map(_reduce_pairs_chunk, chunks))
            reduced = [item for part in parts for item in part]
        else:
            reduced = [
                item for chunk in chunks for item in _reduce_pairs_chunk(chunk)
            ]
    else:
        reduced = _reduce_pairs_chunk(nodes[:usable])
    if len(nodes) % 2:
        last = nodes[-1]
        reduced.append(_parent(last, last))
    return reduced


def merkle_root(hashes: Sequence[str]) -> str:
    """Return the hex Merkle root for ``hashes`` (non-empty, 64-hex values)."""

    if not hashes:
        raise MerkleError("cannot build a Merkle tree from an empty batch")
    nodes = _parallel_map(hashes, _hash_leaf_chunk)
    while len(nodes) > 1:
        nodes = _reduce(nodes)
    return nodes[0].hex()


def merkle_levels(hashes: Sequence[str]) -> list[list[bytes]]:
    """Return every level of the tree (leaves first) for proof construction."""

    if not hashes:
        raise MerkleError("cannot build a Merkle tree from an empty batch")
    nodes = [_hash_leaf_chunk([leaf])[0] for leaf in hashes]
    levels = [nodes]
    while len(nodes) > 1:
        nodes = _reduce(nodes)
        levels.append(nodes)
    return levels


def merkle_proof(hashes: Sequence[str], index: int) -> tuple[str, ...]:
    """Return the audit path for ``index``.

    Level 0 siblings are returned as normalized leaf digests (so verification
    can domain-separate them again); higher-level siblings are internal node
    hex digests.  An odd node's promotion is represented by its own digest.
    """

    if not hashes:
        raise MerkleError("cannot build a Merkle tree from an empty batch")
    leaves = [_normalize_leaf(leaf) for leaf in hashes]
    if index < 0 or index >= len(leaves):
        raise MerkleError(f"index {index} is outside the batch")
    levels = merkle_levels(leaves)
    proof: list[str] = []
    cursor = index
    for level, nodes in enumerate(levels[:-1]):
        sibling = cursor ^ 1
        if sibling >= len(nodes):
            sibling = cursor
        if level == 0:
            proof.append(leaves[sibling])
        else:
            proof.append(nodes[sibling].hex())
        cursor //= 2
    return tuple(proof)


def verify_proof(leaf: str, proof: Sequence[str], root: str) -> bool:
    """Verify a proof.  Malformed input returns False instead of raising."""

    try:
        current = leaf_hash(leaf)
        for level, item in enumerate(proof):
            sibling = leaf_hash(item) if level == 0 else bytes.fromhex(str(item))
            current = _parent(current, sibling)
        expected = str(root).strip().lower()
        if len(expected) != 64:
            return False
        bytes.fromhex(expected)
        return current.hex() == expected
    except (MerkleError, ValueError, TypeError):
        return False


def verify_root(hashes: Sequence[str], root: str) -> bool:
    """Fast batch verification: recompute the root and compare."""

    try:
        expected = str(root).strip().lower()
        if len(expected) != 64:
            return False
        bytes.fromhex(expected)
        return merkle_root(hashes) == expected
    except (MerkleError, ValueError, TypeError):
        return False