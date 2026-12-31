"""
cf_api.py — Async Codeforces API client.

A single aiohttp.ClientSession is reused across calls for connection pooling.
All public functions return Python dicts/lists or None on failure — callers
never see raw HTTP errors.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import aiohttp

log = logging.getLogger("cf-bot.api")

CF_BASE = "https://codeforces.com/api"
_SESSION: aiohttp.ClientSession | None = None

# Last successful problemset.problems result and when it was fetched (monotonic)
_PROBLEMSET: dict[str, dict[str, Any]] | None = None
_PROBLEMSET_AT: float = 0.0

# ---------------------------------------------------------------------------
# Session lifecycle
# ---------------------------------------------------------------------------


async def get_session() -> aiohttp.ClientSession:
    global _SESSION
    if _SESSION is None or _SESSION.closed:
        connector = aiohttp.TCPConnector(limit=10)
        headers = {"User-Agent": "CP-Chan-Discord-Bot/1.0"}
        _SESSION = aiohttp.ClientSession(connector=connector, headers=headers)
    return _SESSION


async def close_session() -> None:
    global _SESSION
    if _SESSION and not _SESSION.closed:
        await _SESSION.close()
        _SESSION = None


# ---------------------------------------------------------------------------
# Low-level GET
# ---------------------------------------------------------------------------


async def _get(
    endpoint: str,
    params: dict[str, Any],
    timeout: float = 15.0,
) -> Any | None:
    """
    Issue a GET request to the CF API and return the `result` field.
    Returns None on any error (network, non-OK status, CF API error).
    """
    session = await get_session()
    url = f"{CF_BASE}/{endpoint}"
    try:
        async with session.get(
            url, params=params, timeout=aiohttp.ClientTimeout(total=timeout)
        ) as resp:
            if resp.status != 200:
                snippet = (await resp.text())[:150].replace("\n", " ")
                log.warning("CF API %s → HTTP %s (%s)", endpoint, resp.status, snippet)
                return None
            data: dict = await resp.json(content_type=None)
    except asyncio.TimeoutError:
        log.warning("CF API %s timed out after %.0fs", endpoint, timeout)
        return None
    except aiohttp.ClientError as exc:
        log.warning("CF API %s client error: %s", endpoint, exc)
        return None
    except ValueError as exc:
        log.warning("CF API %s invalid JSON response: %s", endpoint, exc)
        return None

    if data.get("status") != "OK":
        log.warning("CF API %s returned error: %s", endpoint, data.get("comment"))
        return None

    return data.get("result")


# ---------------------------------------------------------------------------
# Public API helpers
# ---------------------------------------------------------------------------


async def get_user_info(handle: str) -> dict[str, Any] | None:
    """
    Validate a CF handle and return the user info dict.
    Returns None if the handle doesn't exist or the API is unreachable.
    """
    result = await _get("user.info", {"handles": handle})
    if isinstance(result, list) and result:
        return result[0]
    return None


async def get_user_status(
    handle: str,
    from_: int = 1,
    count: int = 50,
) -> list[dict[str, Any]]:
    """
    Return the most recent `count` submissions for `handle`.
    Safe to call in the polling loop — returns [] on failure.
    """
    result = await _get(
        "user.status",
        {"handle": handle, "from": from_, "count": count},
    )
    return result if isinstance(result, list) else []


async def get_problemset_problems(max_age: float = 0.0) -> dict[str, dict[str, Any]] | None:
    """
    Fetch the whole problemset in one call, keyed by problem_key ("2050A").
    Returns None on failure so callers can tell "API down" from "no match".

    A result fetched less than `max_age` seconds ago is reused from memory; the
    default always fetches.  The returned dict is shared — don't modify it.
    """
    global _PROBLEMSET, _PROBLEMSET_AT
    if _PROBLEMSET is not None and time.monotonic() - _PROBLEMSET_AT < max_age:
        return _PROBLEMSET

    result = await _get("problemset.problems", {}, timeout=30.0)   # multi-MB payload
    if not isinstance(result, dict) or not result.get("problems"):
        return None
    _PROBLEMSET = {
        f"{p['contestId']}{p.get('index', '')}": p
        for p in result["problems"]
        if p.get("contestId")
    }
    _PROBLEMSET_AT = time.monotonic()
    return _PROBLEMSET


async def get_all_accepted(
    handle: str,
    strict: bool = False,
) -> list[dict[str, Any]] | None:
    """
    Paginate through the full submission history for `handle` and return
    only accepted (verdict == "OK") submissions.

    If a page fails, returns what was fetched so far, or None when `strict` is
    set (for callers that would be wrong with an incomplete history).

    Used for the initial backfill on /link and (strict) by /duel.
    Sleeps 1 s between pages to respect the CF rate limit.
    """
    accepted: list[dict] = []
    from_ = 1
    page_size = 1_000

    while True:
        batch = await _get(
            "user.status",
            {"handle": handle, "from": from_, "count": page_size},
        )
        if strict and not isinstance(batch, list):
            return None
        if not isinstance(batch, list) or not batch:
            break

        accepted.extend(s for s in batch if s.get("verdict") == "OK")

        if len(batch) < page_size:
            break  # last page

        from_ += page_size
        await asyncio.sleep(1.0)  # CF rate-limit safety

    return accepted

