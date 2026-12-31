"""
cogs/duel.py — /duel <opponent> <rating_min> <rating_max> slash command.

Flow
----
1. Validate the opponent, the rating range, and that both players are linked.
2. Collect every problem either player has solved: the full CF submission
   history (our DB only knows a part of it) plus whatever the DB has.
3. Post a random rated problem that neither of them has solved.

Read-only: nothing is stored, and there is no timer or winner detection.
"""

from __future__ import annotations

import asyncio
import logging
import random
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands

import cf_api
import db

log = logging.getLogger("cf-bot.duel")

EMBED_COLOR    = 0x8B5CF6   # violet — duel theme
ERROR_COLOR    = 0xEF4444
CF_PROBLEM_URL = "https://codeforces.com/problemset/problem/{contest_id}/{index}"

_PROBLEMSET_MAX_AGE = 45 * 60   # seconds a cached problemset may be reused
_SLEEP_CF           = 1.0       # seconds between the two history lookups


def _err(title: str, desc: str) -> discord.Embed:
    return discord.Embed(title=f"❌ {title}", description=desc, color=ERROR_COLOR)


def _normalise(name: str) -> str:
    return name.strip().casefold()


class DuelCog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(
        name="duel",
        description="Challenge a member to a problem that neither of you has solved.",
    )
    @app_commands.describe(
        opponent="The member you want to duel",
        rating_min="Lowest problem rating, e.g. 1200",
        rating_max="Highest problem rating, e.g. 1500",
    )
    @app_commands.guild_only()
    async def duel(
        self,
        interaction: discord.Interaction,
        opponent:    discord.Member,
        rating_min:  int,
        rating_max:  int,
    ) -> None:
        # Deferred privately so that errors stay private.  The duel itself is a
        # separate public follow-up, which also makes sure the opponent is pinged.
        await interaction.response.defer(ephemeral=True)

        try:
            result = await self._create_duel(interaction, opponent, rating_min, rating_max)
        except Exception:
            log.exception("Unexpected error in /duel")
            result = _err("Error", "Something went wrong while setting up the duel. Please try again.")

        if isinstance(result, discord.Embed):
            await interaction.edit_original_response(content=None, embed=result)
            return

        content, embed = result
        await interaction.followup.send(content=content, embed=embed)
        try:
            await interaction.delete_original_response()   # the private "searching" note
        except discord.HTTPException:
            pass

    # ------------------------------------------------------------------
    # Duel setup
    # ------------------------------------------------------------------

    async def _create_duel(
        self,
        interaction: discord.Interaction,
        opponent:    discord.Member,
        rating_min:  int,
        rating_max:  int,
    ) -> discord.Embed | tuple[str, discord.Embed]:
        """Return an error embed, or the ``(content, embed)`` of the duel message."""
        challenger = interaction.user

        # ── 1. Validate input ─────────────────────────────────────────
        if opponent.id == challenger.id:
            return _err("Invalid Opponent", "You can't duel yourself. Pick another member!")
        if opponent.bot:
            return _err("Invalid Opponent", "Bots don't solve Codeforces problems. Pick a human!")
        if rating_min <= 0 or rating_max <= 0:
            return _err("Invalid Rating Range", "Both ratings must be positive, e.g. `1200` to `1500`.")
        if rating_min > rating_max:
            return _err(
                "Invalid Rating Range",
                f"`rating_min` (`{rating_min}`) can't be higher than `rating_max` (`{rating_max}`).",
            )

        # ── 2. Both players must be linked ────────────────────────────
        handles: list[str] = []
        unlinked: list[str] = []
        for player in (challenger, opponent):
            row = await db.get_user_by_discord_id(str(player.id))
            if row:
                handles.append(row["cf_handle"])
            else:
                unlinked.append(player.mention)
        if unlinked:
            return _err(
                "Not Linked",
                f"No linked Codeforces account: {' and '.join(unlinked)}.\n"
                "Both players need to use `/link <cf_handle>` first.",
            )

        # ── 3. Problems in the rating range ───────────────────────────
        problemset = await cf_api.get_problemset_problems(max_age=_PROBLEMSET_MAX_AGE)
        if problemset is None:
            return _err("API Unreachable", "Couldn't reach the Codeforces API. Try again shortly.")

        pool = {
            key: p for key, p in problemset.items()
            if rating_min <= (p.get("rating") or 0) <= rating_max
        }
        if not pool:
            return _err(
                "No Problems Found",
                f"Codeforces has no problems rated `{rating_min}`–`{rating_max}`.",
            )

        # ── 4. Remove everything either player has solved ─────────────
        await interaction.edit_original_response(
            content="🔎 Looking for a problem neither of you has solved…"
        )

        solved_keys:  set[str] = set()
        solved_names: set[str] = set()
        for i, handle in enumerate(handles):
            if i:
                await asyncio.sleep(_SLEEP_CF)
            # strict: with a partial history we might pick a solved problem
            accepted = await cf_api.get_all_accepted(handle, strict=True)
            if accepted is None:
                return _err(
                    "API Unreachable",
                    f"Couldn't load the submission history of `{handle}` from Codeforces. "
                    "Try again shortly.",
                )
            for sub in accepted:
                problem = sub.get("problem", {})
                solved_keys.add(f"{problem.get('contestId')}{problem.get('index', '')}")
                solved_names.add(_normalise(problem.get("name", "")))
            solved_keys |= await db.get_all_solved_keys(handle)

        # Names catch problems shared by Div. 1 / Div. 2 rounds: the problemset lists
        # them under one contest ID, the player may have solved them under the other.
        candidates = [
            p for key, p in pool.items()
            if key not in solved_keys and _normalise(p.get("name", "")) not in solved_names
        ]
        if not candidates:
            return _err(
                "No Problem Found",
                f"There's no problem rated `{rating_min}`–`{rating_max}` that neither of you "
                "has solved. Try a wider range!",
            )

        problem = random.choice(candidates)
        log.info(
            "Duel %s vs %s — %s%s (%d candidates)",
            *handles, problem["contestId"], problem["index"], len(candidates),
        )
        return self._build_message(
            challenger, opponent, handles, problem, rating_min, rating_max
        )

    # ------------------------------------------------------------------
    # Duel message
    # ------------------------------------------------------------------

    def _build_message(
        self,
        challenger: discord.User | discord.Member,
        opponent:   discord.Member,
        handles:    list[str],
        problem:    dict,
        rating_min: int,
        rating_max: int,
    ) -> tuple[str, discord.Embed]:
        contest_id, index = problem["contestId"], problem["index"]
        name = problem.get("name", "Unknown Problem")
        url  = CF_PROBLEM_URL.format(contest_id=contest_id, index=index)

        embed = discord.Embed(
            title=f"⚔️ {contest_id}{index} — {name}",
            url=url,
            description="Neither of you has solved this one. First to get accepted wins!",
            color=EMBED_COLOR,
            timestamp=datetime.now(timezone.utc),
        )
        for label, player, handle in (
            ("Challenger", challenger, handles[0]),
            ("Opponent",   opponent,   handles[1]),
        ):
            embed.add_field(
                name=label,
                value=f"{player.mention}\n[{handle}](https://codeforces.com/profile/{handle})",
                inline=True,
            )
        embed.add_field(
            name="Rating",
            value=f"`{problem['rating']}` (range `{rating_min}`–`{rating_max}`)",
            inline=False,
        )
        embed.add_field(name="Problem Link", value=url, inline=False)
        embed.set_footer(text="Codeforces • Keep Coding!")

        content = f"⚔️ {challenger.mention} challenges {opponent.mention} to a duel!"
        return content, embed


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(DuelCog(bot))
