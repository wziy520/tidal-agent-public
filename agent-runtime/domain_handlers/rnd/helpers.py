"""Deterministic computation helpers shared by 大型科技制造企业 domain handlers."""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import UTC, datetime
from typing import Any

TOKEN = re.compile(r"[a-z0-9_]+")
LIST_KEYS = (
    "items",
    "rows",
    "refs",
    "samples",
    "objects",
    "records",
    "assignments",
    "clusters",
    "findings",
    "data",
    "entries",
    "events",
    "files",
    "results",
    "batches",
    "components",
    "issues",
    "defects",
    "dependencies",
    "milestones",
    "tickets",
    "sections",
    "tasks",
)


def number(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return default


def integer(value: Any, default: int = 0) -> int:
    try:
        return int(number(value, float(default)))
    except (TypeError, ValueError):
        return default


def string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        for key in LIST_KEYS:
            if isinstance(value.get(key), list):
                return [str(item) for item in value[key]]
        return [str(key) for key in value]
    if isinstance(value, (list, tuple, set)):
        return [str(item) for item in value]
    return [str(value)]


def rows(value: Any) -> list[dict[str, Any]]:
    """Coerce heterogeneous handler inputs into a list of row dicts."""
    if value is None:
        return []
    if isinstance(value, list):
        return [item if isinstance(item, dict) else {"value": item} for item in value]
    if isinstance(value, str):
        return [{"value": value}] if value else []
    if isinstance(value, dict):
        for key in LIST_KEYS:
            candidate = value.get(key)
            if isinstance(candidate, list):
                return [item if isinstance(item, dict) else {"value": item} for item in candidate]
        return [dict(value)] if value else []
    return [{"value": value}]


def mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def first_present(value: Any, *keys: str, default: Any = None) -> Any:
    data = mapping(value)
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return default


def ref_id(value: Any, fallback: str = "ref") -> str:
    if isinstance(value, str) and value:
        return value.rsplit("/", 1)[-1].split(":", 1)[-1] or value
    data = mapping(value)
    for key in ("id", "name", "key", "uid", "uri", "path"):
        item = data.get(key)
        if item:
            return str(item).rsplit("/", 1)[-1]
    return fallback


def stable_int(*parts: Any, low: int = 0, high: int = 100) -> int:
    digest = hashlib.sha256("|".join(str(part) for part in parts).encode()).hexdigest()
    span = max(1, high - low + 1)
    return low + int(digest[:12], 16) % span


def stable_unit(*parts: Any) -> float:
    digest = hashlib.sha256("|".join(str(part) for part in parts).encode()).hexdigest()
    return int(digest[:12], 16) / float(0xFFFFFFFFFFFF)


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def sha256_json(value: Any) -> str:
    return sha256_text(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str))


def crypto_hash(*parts: Any) -> str:
    return sha256_text("|".join(str(part) for part in parts))


def mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def median(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[middle])
    return (ordered[middle - 1] + ordered[middle]) / 2.0


def stdev(values: list[float]) -> float:
    if len(values) < 2:
        return 0.0
    avg = mean(values)
    return math.sqrt(sum((item - avg) ** 2 for item in values) / (len(values) - 1))


def percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * fraction))))
    return float(ordered[index])


def cpk(values: list[float], lower: float, upper: float) -> float:
    if len(values) < 2:
        return 0.0
    spread = stdev(values)
    if spread == 0:
        return 99.0
    return min((upper - mean(values)) / (3 * spread), (mean(values) - lower) / (3 * spread))


def clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def word_tokens(value: Any) -> set[str]:
    return set(TOKEN.findall(str(value).lower()))


def jaccard(left: Any, right: Any) -> float:
    first, second = word_tokens(left), word_tokens(right)
    if not first and not second:
        return 1.0
    union = first | second
    return len(first & second) / len(union) if union else 0.0


def cluster_texts(
    items: list[dict[str, Any]],
    text_key: str,
    threshold: float,
    max_clusters: int,
) -> list[dict[str, Any]]:
    """Greedy deterministic clustering; no external ML dependency."""
    clusters: list[dict[str, Any]] = []
    for item in items:
        text = item.get(text_key, "")
        placed = False
        for cluster in clusters:
            if jaccard(text, cluster["signature"]) >= threshold:
                cluster["items"].append(item)
                cluster["signature"] = " ".join(
                    sorted(word_tokens(cluster["signature"]) | word_tokens(text))
                )
                placed = True
                break
        if not placed and len(clusters) < max_clusters:
            clusters.append({"signature": str(text), "items": [item]})
    return clusters


def now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def pct(value: float) -> str:
    return f"{value * 100:.2f}%"


def safe_div(numerator: float, denominator: float, default: float = 0.0) -> float:
    return numerator / denominator if denominator else default


def dedupe(values: list[Any]) -> list[Any]:
    seen: set[str] = set()
    result: list[Any] = []
    for item in values:
        token = json.dumps(item, sort_keys=True, default=str)
        if token not in seen:
            seen.add(token)
            result.append(item)
    return result
