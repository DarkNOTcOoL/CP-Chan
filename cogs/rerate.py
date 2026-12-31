"""
cogs/rerate.py — Retroactive point adjustment for problems that get rated later.

New contest problems are unrated for a while, so solves are first recorded with
``rating = NULL`` and the flat unrated points.  Every few hours this cog:

  1. Collects all solves still stored as unrated.
  2. Fetches problemset.problems once and looks every problem up in it.
  3. For each problem that now has a rating, updates every solver's points in
     one DB transaction (see db.apply_problem_rating for the idempotency rules).
  4. Re-syncs rank roles and posts one grouped message per affected user.

The first run happens right after startup, so it is also the backfill for old
solves — there is no separate migration step.  That run also corrects totals that
don't match the recorded solves (older versions of /link could double them).

Adjusting and announcing are decoupled through the ``rating_adjustments`` table:
if the bot dies or Discord is down in between, the next run picks up the
announcements that are still outstanding without touching points again.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from datetime import datetime, timezone
from itertools import groupby

import discord
from discord.ext import commands, tasks

import cf_api
import db
from points import calculate_points
from roles import get_tier, sync_roles_by_id, tier_badge

log = logging.getLogger("cf-bot.rerate")

_CHECK_HOURS    = 3
_SLEEP_CF       = 1.0     # seconds between CF API calls
_SLEEP_DISCORD  = 2.0     # seconds between channel messages
_HISTORY_COUNT  = 1_000   # submissions per user in the fallback lookup
_GYM_CONTEST_ID = 100_000 # gym contests start here; they never receive ratings
_MAX_LIST_CHARS = 3_800   # Discord allows 4096 per embed description
_MAX_NAME_CHARS = 100

INFO_COLOR      = 0x3B82F6   # blue — totals correction summary
UP_COLOR        = 0x22C55E   # green — net gain
DOWN_COLOR      = 0xF97316   # orange — net loss
CF_PROBLEM_BASE = "https://codeforces.com/problemset/problem/{contest_id}/{index}"

_KEY_RE = re.compile(r"^(\d+)(.+)$")


class RerateCog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.last_rerate_utc: str | None = None
        self.last_rerate_error: str | None = None
        self.unrated_solves_pending: int | None = None
        self._totals_checked = False
        self.rerate_loop.start()

    def cog_unload(self) -> None:
        self.rerate_loop.cancel()

    # ------------------------------------------------------------------
    # Background loop
    # ------------------------------------------------------------------

    @tasks.loop(hours=_CHECK_HOURS)
    async def rerate_loop(self) -> None:
        self.last_rerate_utc = datetime.now(timezone.utc).isoformat()
        self.last_rerate_error = None
        # Separate steps: announcements left over from an earlier run must still
        # go out when the CF API is down.
        for step in (self._correct_totals, self._reconcile, self._announce_pending):
            try:
                await step()
            except Exception as exc:
                # Never let a transient Turso/network error permanently kill the loop
                self.last_rerate_error = f"{type(exc).__name__}: {exc}"
                log.exception("Re-rating step failed — will retry next interval.")

    @rerate_loop.before_loop
    async def _before_rerate(self) -> None:
        await self.bot.wait_until_ready()
        log.info("Re-rating loop is ready (every %d h).", _CHECK_HOURS)

    @rerate_loop.error
    async def _on_rerate_error(self, error: BaseException) -> None:
        self.last_rerate_error = f"{type(error).__name__}: {error}"
        log.error("Unhandled error in rerate_loop: %s", error, exc_info=error)

    # ------------------------------------------------------------------
    # Startup — correct totals that don't match the recorded solves
    # ------------------------------------------------------------------

    async def _correct_totals(self) -> None:
        """
        Runs once per process (again next interval if something failed).

        Only mismatched users are touched, so after the first successful run
        there is nothing left to do and nothing is posted.
        """
        if self._totals_checked:
            return

        lines: list[str] = []
        failed = False
        for row in await db.get_mismatched_totals():
            old, new = row["total_points"], row["actual_points"]
            try:
                # Role first: if the bot dies in between, the user still counts as
                # mismatched and the next start finishes the job.
                if get_tier(old) != get_tier(new):
                    await sync_roles_by_id(self.bot.guilds, row["discord_id"], new)
                await db.recalculate_total(row["discord_id"])
            except Exception as exc:
                failed = True
                self.last_rerate_error = f"{type(exc).__name__}: {exc}"
                log.exception("Failed to correct the total of %s", row["cf_handle"])
                continue
            log.info("Corrected total of %s: %d → %d pts", row["cf_handle"], old, new)
            lines.append(_correction_line(row))

        self._totals_checked = not failed
        channel = self.bot.get_channel(getattr(self.bot, "coding_channel_id", 0))
        if lines and channel is not None:
            try:
                # Mentions inside an embed don't ping anyone
                await channel.send(embed=_build_correction_embed(lines))
            except discord.HTTPException as exc:
                log.warning("Failed to send totals correction summary: %s", exc)

    # ------------------------------------------------------------------
    # Step 1 — detect new ratings and update points
    # ------------------------------------------------------------------

    async def _reconcile(self) -> None:
        solves = await db.get_unrated_solves()
        self.unrated_solves_pending = len(solves)
        if not solves:
            return

        problemset = await cf_api.get_problemset_problems()
        if problemset is None:
            self.last_rerate_error = "Codeforces problemset.problems unavailable"
            log.warning("Re-rating check skipped: CF API unavailable.")
            return

        keys  = {s["problem_key"] for s in solves}
        rated = {
            k: problemset[k] for k in keys
            if k in problemset and problemset[k].get("rating") is not None
        }
        unlisted = [s for s in solves if s["problem_key"] not in problemset]
        rated.update(await self._ratings_from_history(unlisted))

        applied: set[str] = set()
        for key, problem in rated.items():
            rating = problem["rating"]
            try:
                ok = await db.apply_problem_rating(
                    key, problem.get("name", "Unknown Problem"),
                    rating, calculate_points(rating),
                )
            except Exception as exc:
                # The transaction rolled back; the problem stays unrated and is retried
                self.last_rerate_error = f"{type(exc).__name__}: {exc}"
                log.exception("Failed to apply rating %s to %s", rating, key)
                continue
            if ok:
                applied.add(key)
            else:
                self.last_rerate_error = f"Constraint error while re-rating {key}"
                log.error("Constraint error while re-rating %s", key)

        self.unrated_solves_pending = sum(s["problem_key"] not in applied for s in solves)
        log.info(
            "Re-rating check — %d problem(s) newly rated, %d solve(s) still unrated.",
            len(applied), self.unrated_solves_pending,
        )

    async def _ratings_from_history(self, solves: list[dict]) -> dict[str, dict]:
        """
        Look up problems that problemset.problems doesn't list.

        A problem shared by parallel Div. 1 / Div. 2 rounds can be listed under
        only one of its two contest IDs, so a solve stored under the other one
        would never match.  The solver's own submissions carry the rating under
        the ID we stored: one call per user (not per problem), and none at all
        when nothing is missing.
        """
        missing: dict[str, set[str]] = {}
        for s in solves:
            m = _KEY_RE.match(s["problem_key"])
            if m and int(m.group(1)) < _GYM_CONTEST_ID:
                missing.setdefault(s["cf_handle"], set()).add(s["problem_key"])

        found: dict[str, dict] = {}
        for cf_handle, keys in missing.items():
            if keys <= found.keys():
                continue   # already answered by another solver's history
            await asyncio.sleep(_SLEEP_CF)
            for sub in await cf_api.get_user_status(cf_handle, count=_HISTORY_COUNT):
                problem = sub.get("problem", {})
                key     = f"{problem.get('contestId')}{problem.get('index', '')}"
                if key in keys and problem.get("rating") is not None:
                    found[key] = problem
        return found

    # ------------------------------------------------------------------
    # Step 2 — roles + announcements
    # ------------------------------------------------------------------

    async def _announce_pending(self) -> None:
        pending = await db.get_pending_adjustments()
        if not pending:
            return

        channel_id: int = getattr(self.bot, "coding_channel_id", 0)
        channel = self.bot.get_channel(channel_id) if channel_id else None
        if channel_id and channel is None:
            log.warning("CODING_CHANNEL_ID %d not found — keeping announcements queued.", channel_id)

        for discord_id, group in groupby(pending, key=lambda r: r["discord_id"]):
            try:
                await self._announce_user(discord_id, list(group), channel_id, channel)
            except Exception as exc:
                self.last_rerate_error = f"{type(exc).__name__}: {exc}"
                log.exception("Failed to announce re-rating for user %s", discord_id)

    async def _announce_user(
        self,
        discord_id: str,
        rows:       list[dict],
        channel_id: int,
        channel:    discord.TextChannel | None,
    ) -> None:
        user = await db.get_user_by_discord_id(discord_id)
        if user is None:
            return   # unlinked in the meantime
        total = user["total_points"]

        await sync_roles_by_id(self.bot.guilds, discord_id, total)

        if channel is None:
            if not channel_id:
                # Announcements are disabled: drop them instead of piling them up
                await db.claim_adjustments([r["id"] for r in rows], uuid.uuid4().hex)
            return

        pages = _paginate(rows)
        for i, page in enumerate(pages):
            token   = uuid.uuid4().hex
            claimed = await db.claim_adjustments([r["id"] for r in page], token)
            page    = [r for r in page if r["id"] in claimed]
            if not page:
                continue   # another instance got there first

            embed   = _build_embed(page, rows, total, i, len(pages))
            # Only the first message pings; the rest are continuation lists
            content = _build_content(discord_id, rows, total) if i == 0 else None
            try:
                await channel.send(content=content, embed=embed)
            except discord.HTTPException as exc:
                # Discord refused it, so it was not posted: retry next interval
                self.last_rerate_error = f"{type(exc).__name__}: {exc}"
                log.warning("Failed to send re-rating message for %s: %s", discord_id, exc)
                await db.release_adjustments(token)
                return
            await asyncio.sleep(_SLEEP_DISCORD)


# ----------------------------------------------------------------------
# Message building
# ----------------------------------------------------------------------

def _correction_line(row: dict) -> str:
    old, new = row["total_points"], row["actual_points"]
    line = f"<@{row['discord_id']}> (`{row['cf_handle']}`): {old:,} → **{new:,}** pts"
    if get_tier(old) != get_tier(new):
        line += f"  •  {tier_badge(old)} → **{tier_badge(new)}**"
    return line


def _build_correction_embed(lines: list[str]) -> discord.Embed:
    intro = "These totals didn't match the recorded solves and have been recalculated.\n"
    shown: list[str] = []
    size = len(intro)
    for line in lines:
        size += len(line) + 1
        if size > _MAX_LIST_CHARS:
            break
        shown.append(line)
    if len(shown) < len(lines):
        shown.append(f"…and {len(lines) - len(shown)} more.")
    return discord.Embed(
        title="🧮 Point Totals Corrected",
        description=intro + "\n" + "\n".join(shown),
        color=INFO_COLOR,
        timestamp=datetime.now(timezone.utc),
    ).set_footer(text="Codeforces • Keep Coding!")


def _delta(rows: list[dict]) -> int:
    return sum(r["new_points"] - r["old_points"] for r in rows)


def _problem_line(row: dict) -> str:
    key  = row["problem_key"]
    name = discord.utils.escape_markdown(row["problem_name"][:_MAX_NAME_CHARS])
    m    = _KEY_RE.match(key)
    link = f"{key} — {name}"
    if m:
        link = f"[{link}]({CF_PROBLEM_BASE.format(contest_id=m.group(1), index=m.group(2))})"
    return (
        f"**{link}**\n"
        f"┗ Unrated → `{row['new_rating']}`  •  "
        f"{row['old_points']} → {row['new_points']} pts (**{_delta([row]):+d}**)"
    )


def _paginate(rows: list[dict]) -> list[list[dict]]:
    """Split rows so that each page's problem list fits in one embed."""
    pages: list[list[dict]] = [[]]
    size = 0
    for row in rows:
        length = len(_problem_line(row)) + 1
        if pages[-1] and size + length > _MAX_LIST_CHARS:
            pages.append([])
            size = 0
        pages[-1].append(row)
        size += length
    return pages


def _rank_change(rows: list[dict], total: int) -> tuple[int, int] | None:
    """Return (points before, points after) if the adjustment crossed a tier."""
    before = total - _delta(rows)
    return (before, total) if get_tier(before) != get_tier(total) else None


def _build_content(discord_id: str, rows: list[dict], total: int) -> str:
    what = (
        "a problem you solved just received a rating!" if len(rows) == 1
        else f"**{len(rows)}** problems you solved just received ratings!"
    )
    lines = [
        f"📈 <@{discord_id}> (`{rows[0]['cf_handle']}`) {what}",
        f"⭐ Net change: **{_delta(rows):+,} Points**.  Total: **{total:,}**",
    ]
    change = _rank_change(rows, total)
    if change:
        lines.append(f"🏅 Rank: **{tier_badge(change[0])}** → **{tier_badge(change[1])}**")
    return "\n".join(lines)


def _build_embed(
    page:  list[dict],
    rows:  list[dict],
    total: int,
    index: int,
    count: int,
) -> discord.Embed:
    title = "📈 Problem Rating Update"
    if count > 1:
        title += f" ({index + 1}/{count})"
    net   = _delta(rows)
    embed = discord.Embed(
        title=title,
        description="\n".join(_problem_line(r) for r in page),
        color=UP_COLOR if net >= 0 else DOWN_COLOR,
        timestamp=datetime.now(timezone.utc),
    )
    if index == 0:
        embed.add_field(name="Net Change",   value=f"⭐ **{net:+,}**", inline=True)
        embed.add_field(name="Total Points", value=f"{total - net:,} → **{total:,}**", inline=True)
        change = _rank_change(rows, total)
        if change:
            embed.add_field(
                name="🏅 Rank Change",
                value=f"{tier_badge(change[0])} → **{tier_badge(change[1])}**",
                inline=True,
            )
    embed.set_footer(text=f"{tier_badge(total)}  •  Codeforces • Keep Coding!")
    return embed


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(RerateCog(bot))
