"""Decode Nuxt 3 `__NUXT_DATA__` payloads (devalue's flat, reference-based JSON format).

The payload is a JSON array. Index 0 is the root. Inside objects/arrays, integers are references to other
indices; primitives live at their own index. Arrays whose first item is a string tag encode special
types (Date, Set, Map, Reactive/Ref wrappers, ...).
"""

from __future__ import annotations

import json
import re
from typing import Any

_UNDEFINED, _HOLE, _NAN, _POS_INF, _NEG_INF, _NEG_ZERO = -1, -2, -3, -4, -5, -6
_SPECIALS = {_UNDEFINED: None, _HOLE: None, _NAN: float("nan"), _POS_INF: float("inf"), _NEG_INF: float("-inf"), _NEG_ZERO: -0.0}
_WRAPPERS = {"Reactive", "ShallowReactive", "Ref", "ShallowRef", "NuxtError", "Island"}
_EMPTY = {"EmptyRef", "EmptyShallowRef"}

_PAYLOAD_RE = re.compile(r'<script[^>]*id="__NUXT_DATA__"[^>]*>(.*?)</script>', re.S)


def extract_payload(html: str) -> list | None:
    m = _PAYLOAD_RE.search(html)
    if not m:
        return None
    try:
        data = json.loads(m.group(1))
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, list) else None


def decode(arr: list) -> Any:
    """Hydrate the devalue array into plain Python objects (dict/list/str/...)."""
    memo: dict[int, Any] = {}

    def hydrate(idx: int, depth: int = 0) -> Any:
        if idx in _SPECIALS:
            return _SPECIALS[idx]
        if idx in memo:
            return memo[idx]
        if depth > 200 or idx < 0 or idx >= len(arr):
            return None
        val = arr[idx]
        if isinstance(val, dict):
            out: dict[str, Any] = {}
            memo[idx] = out  # set before recursing: payloads can be cyclic
            for k, v in val.items():
                out[k] = hydrate(v, depth + 1) if isinstance(v, int) and not isinstance(v, bool) else v
            return out
        if isinstance(val, list):
            if val and isinstance(val[0], str):
                tag = val[0]
                if tag in _WRAPPERS:
                    res = hydrate(val[1], depth + 1) if len(val) > 1 else None
                    memo[idx] = res
                    return res
                if tag in _EMPTY:
                    memo[idx] = None
                    return None
                if tag == "Date":
                    memo[idx] = val[1]
                    return val[1]
                if tag == "Set":
                    res_list: list[Any] = []
                    memo[idx] = res_list
                    res_list.extend(hydrate(i, depth + 1) for i in val[1:])
                    return res_list
                if tag == "Map":
                    res_map: dict[str, Any] = {}
                    memo[idx] = res_map
                    items = val[1:]
                    for i in range(0, len(items) - 1, 2):
                        res_map[str(hydrate(items[i], depth + 1))] = hydrate(items[i + 1], depth + 1)
                    return res_map
                if tag == "null":  # null-prototype object: ["null", key, idx, key, idx, ...]
                    res_obj: dict[str, Any] = {}
                    memo[idx] = res_obj
                    items = val[1:]
                    for i in range(0, len(items) - 1, 2):
                        res_obj[str(items[i])] = hydrate(items[i + 1], depth + 1)
                    return res_obj
                if tag in ("BigInt", "RegExp", "Object"):
                    memo[idx] = val[1] if len(val) > 1 else None
                    return memo[idx]
            out_list: list[Any] = []
            memo[idx] = out_list
            out_list.extend(hydrate(i, depth + 1) if isinstance(i, int) and not isinstance(i, bool) else i for i in val)
            return out_list
        memo[idx] = val
        return val

    return hydrate(0)


def payload_from_html(html: str) -> Any:
    arr = extract_payload(html)
    return decode(arr) if arr is not None else None


def find_dicts(obj: Any, predicate, limit: int = 1000) -> list[dict]:
    """Depth-first search for dicts matching `predicate` (cycle-safe)."""
    found: list[dict] = []
    seen: set[int] = set()
    stack = [obj]
    while stack and len(found) < limit:
        cur = stack.pop()
        if id(cur) in seen:
            continue
        seen.add(id(cur))
        if isinstance(cur, dict):
            try:
                if predicate(cur):
                    found.append(cur)
            except Exception:  # noqa: BLE001 - predicates may probe missing keys
                pass
            stack.extend(v for v in cur.values() if isinstance(v, (dict, list)))
        elif isinstance(cur, list):
            stack.extend(v for v in cur if isinstance(v, (dict, list)))
    return found
