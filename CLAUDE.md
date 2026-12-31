# CP-Chan — Codeforces Discord Bot

A `discord.py` bot that links Discord accounts to Codeforces handles, polls accepted submissions, awards points, manages tier roles, and posts live solve announcements and leaderboards.

- **Repo**: `https://github.com/DarkNOTcOoL/CP-Chan` (branch: `main`)
- **Hosting**: Render.com Free Web Service (auto-deploys on push to `main`)
- **Keep-alive**: UptimeRobot pings `GET /health` every 5 minutes
- **Python**: Pinned to `3.12.5` via `.python-version` (avoids Python 3.14 incompatibilities with `aiohttp`/`libsql-client`)

---

## Project Structure

```text
main.py               # Entry point (CFBot), cog loading, global slash sync, aiohttp health server + self-healing
db.py                 # Dual-backend async DB layer (Turso cloud via libsql-client HTTPS, aiosqlite local fallback)
cf_api.py             # Shared aiohttp Codeforces API client (user.info, user.status, paginated backfill, cached problemset)
points.py             # Rating → bot points calculation
roles.py              # Tier definitions (S1–C3), progress bar helpers, Discord role auto-create/assign/strip
cogs/
  link.py             # /link <cf_handle> (with background backfill + role assign) and /unlink [user] (admin for others)
  leaderboard.py      # /leaderboard (all-time top 15 with rank tier badges)
  stats.py            # /stats [user] (live CF profile + DB stats + tier progress + rating distribution)
  solving.py          # /solving <problem_id> (posts problem info from problemset.problems)
  tracker.py          # Background poll_loop (every 3 min): detects new ACs, awards points, updates roles, announces
  daily.py            # /dailyleaderboard (last 24h top 10) + midnight_summary task pinging @cplovers
  rerate.py           # rerate_loop (every 3 h): adjusts points when unrated problems get a CF rating, announces per user
  duel.py             # /duel (random rated problem neither player has solved; read-only, no DB writes)
requirements.txt      # Dependencies
.python-version       # Pins Render to Python 3.12.5
.env.example          # Documents all required/optional environment variables
```

---

## Database Schema & Backends (`db.py`)

Backend selection happens automatically at import/startup:
- **Production (Turso)**: when both `TURSO_DATABASE_URL` and `TURSO_AUTH_TOKEN` are set → `libsql-client`
- **Local dev fallback**: otherwise → `aiosqlite` at `DB_PATH` (default `codeforces_bot.db`)

> Keep the `aiosqlite` fallback working — do not remove it.

```sql
users (
    discord_id    TEXT PRIMARY KEY,
    cf_handle     TEXT UNIQUE NOT NULL COLLATE NOCASE,
    total_points  INTEGER NOT NULL DEFAULT 0,
    registered_at TEXT NOT NULL
)

solved_problems (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    cf_handle      TEXT    NOT NULL COLLATE NOCASE,
    problem_key    TEXT    NOT NULL,   -- e.g. "213A", "1234C1"
    rating         INTEGER,
    points_awarded INTEGER NOT NULL DEFAULT 0,
    solved_at      TEXT    NOT NULL,   -- UTC ISO-8601 string
    UNIQUE(cf_handle, problem_key)
)

rating_adjustments (                   -- audit log + Discord outbox for retroactive re-ratings
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    discord_id     TEXT    NOT NULL,
    cf_handle      TEXT    NOT NULL COLLATE NOCASE,
    problem_key    TEXT    NOT NULL,
    problem_name   TEXT    NOT NULL,
    new_rating     INTEGER NOT NULL,
    old_points     INTEGER NOT NULL,
    new_points     INTEGER NOT NULL,
    adjusted_at    TEXT    NOT NULL,
    notified_at    TEXT,               -- NULL = not announced yet
    notify_token   TEXT
)
```

Internal helpers in `db.py`: `_rows`, `_one`, `_exec` (single write), `_batch` (atomic multi-statement write; returns `False` on UNIQUE/CONSTRAINT errors).

Public API:
- `init_db()`, `close_db()`
- `get_user_by_discord_id(discord_id)`, `get_user_by_cf_handle(cf_handle)`
- `link_user(discord_id, cf_handle)` (upsert; sets `total_points` to the points already recorded for that handle), `unlink_user(discord_id)` (deletes `solved_problems`, `rating_adjustments`, then `users`)
- `rename_handle(discord_id, old_handle, new_handle) -> bool` (moves user + history to a renamed CF handle; points unchanged)
- `get_mismatched_totals()`, `recalculate_total(discord_id)` (sets `total_points` to the sum of recorded solves; idempotent)
- `add_solved_problem(cf_handle, problem_key, rating, points, solved_at) -> bool`
- `get_all_solved_keys(cf_handle) -> set[str]`
- `get_all_linked_users() -> list[dict]`
- `get_unrated_solves()`, `apply_problem_rating(problem_key, problem_name, rating, new_points) -> bool` (atomic, idempotent)
- `get_pending_adjustments()`, `claim_adjustments(ids, token) -> set[int]`, `release_adjustments(token)`
- `get_leaderboard(limit=15)`
- `get_daily_leaderboard(limit=10)` (primary sort: `daily_points DESC`, tie-breaker: `daily_rating_sum DESC`)
- `get_user_stats(cf_handle)`

---

## Slash Commands

| Command | Cog | Notes |
|---|---|---|
| `/link <cf_handle>` | `cogs/link.py` | Validates handle via CF API, upserts user, backfills all unique ACs in background, assigns tier role. Ephemeral. |
| `/unlink [user]` | `cogs/link.py` | Anyone can unlink themselves. Unlinking another member requires `administrator` permission. Removes tier roles, `solved_problems`, and `users` row. Ephemeral. |
| `/leaderboard` | `cogs/leaderboard.py` | All-time top 15 by `total_points` with tier badges. |
| `/dailyleaderboard` | `cogs/daily.py` | Last 24h top 10 by `daily_points`, tie-broken by `daily_rating_sum`; shows top problem solved. |
| `/stats [user]` | `cogs/stats.py` | Live CF profile + server tier + progress bar + rating distribution. |
| `/solving <problem_id>` | `cogs/solving.py` | Fetches problem details from `problemset.problems` and posts an embed. |
| `/duel <opponent> <rating_min> <rating_max>` | `cogs/duel.py` | Posts a random problem in the rating range that neither player has solved, checked against both full CF histories plus our DB. Both must be linked. Read-only: no duel tracking yet. Errors are ephemeral, the duel is public. |

---

## Background Tasks & Health Endpoint

- **`TrackerCog.poll_loop`** (`cogs/tracker.py`): runs every 3 minutes with a 1s sleep between users, fetches last 50 submissions per user (`user.status`), skips gym/non-standard problems (no `contestId`), inserts new unique ACs, updates roles, and announces solves/promotions in `CODING_CHANNEL_ID`.
- **`DailyCog.midnight_summary`** (`cogs/daily.py`): runs daily at `DAILY_UTC_HOUR:DAILY_UTC_MINUTE` (default `18:30` UTC = `00:00` IST). Pings `<@&CPLOVERS_ROLE_ID>` and crowns Coder of the Day. No DB reset is needed — `/dailyleaderboard` uses a sliding 24-hour window.
- **`RerateCog.rerate_loop`** (`cogs/rerate.py`): runs at startup and every 3 hours. Fetches `problemset.problems` once, reconciles every solve with `rating IS NULL` whose problem is now rated, re-syncs roles, and posts one grouped message per user. Problems the problemset doesn't list (the other ID of a shared Div. 1/Div. 2 problem) are looked up through one `user.status` call per affected user. The first run after startup also corrects any `total_points` that doesn't match the recorded solves and posts one summary without pings if something changed.
- **Health server** (`main.py`): listens on `0.0.0.0:$PORT` (default `8080`) with `GET /` and `GET /health`. Returns `status`, `bot`, `latency_ms`, `tracker_running`, `last_poll_utc`, `last_poll_users`, `last_poll_error`, `daily_task_running`, `rerate_running`, `last_rerate_utc`, `last_rerate_error`, and `unrated_solves_pending`. Restarts `poll_loop`, `midnight_summary`, or `rerate_loop` if any of them is stopped when pinged.

---

## Points & Rank Tiers

**Point weights (`points.py`)**:
- `<= 999` or `None` (Unrated): `5` pts
- `1000–1099`: `7` pts
- `1100–1199`: `8` pts
- `1200`: `10` pts
- `1201–1999`: `15` pts
- `2000+`: `50` pts

**Rank tiers (`roles.py`)**: `S1` (100), `S2` (500), `S3` (1,000), `C1` (2,000), `C2` (5,000), `C3` (10,000). Roles are auto-created with `hoist=True` if missing; the bot's Discord role must sit above all rank roles.

---

## Environment Variables

Documented in `.env.example` (never commit `.env`):
- `DISCORD_BOT_TOKEN` — required
- `CODING_CHANNEL_ID` — channel ID for solve announcements & midnight summary (`0` disables)
- `CPLOVERS_ROLE_ID` — role ID pinged in midnight summary (`0` disables)
- `DAILY_UTC_HOUR`, `DAILY_UTC_MINUTE` — default `18`, `30` (00:00 IST)
- `TURSO_DATABASE_URL`, `TURSO_AUTH_TOKEN` — enable Turso cloud persistence
- `DB_PATH` — optional local SQLite path fallback (default `codeforces_bot.db`)
- `PORT` — health server port (default `8080`, set by Render)

---

## Important Quirks & Past Fixes

1. **Turso WebSocket 400 fix (`db.py`)**: `libsql://` and `wss://` URLs are auto-converted to `https://` in `_get_turso()`. Render frequently fails WebSocket handshakes with `WSServerHandshakeError: 400`; HTTPS pipeline requests are reliable. Do not revert to WebSockets.
2. **Python version pin (`.python-version`)**: Keep `3.12.5` so Render does not install Python 3.14.
3. **Never let background loops die silently**: Both `poll_loop` and `midnight_summary` wrap their entire body in `try/except Exception` and have `.error` handlers. Without that, a single transient `libsql-client` error stops `discord.ext.tasks.Loop` permanently (since UptimeRobot keeps Render from restarting).
4. **SQLite/libSQL timestamp comparisons (`db.py`)**: `solved_at` stores ISO-8601 strings with `+00:00` suffix, which SQLite's `datetime()` doesn't parse directly — `get_daily_leaderboard` normalizes via `REPLACE(SUBSTR(solved_at, 1, 19), 'T', ' ')`.
5. **Codeforces API handling (`cf_api.py`)**: Shared session uses a custom `User-Agent` header (`CP-Chan-Discord-Bot/1.0`), catches `ValueError` for non-JSON responses, and logs response snippets on non-200 HTTP statuses.
6. **Discord intents (`main.py`)**: Uses `discord.Intents.default()` (no privileged `members` intent), so `guild.get_member()` can return `None` if a member isn't cached. Use `roles.sync_roles_by_id()` for role updates from background tasks; it fetches the member instead.
7. **`solved_problems.rating IS NULL` means "not reconciled"**: `apply_problem_rating` relies on it for exactly-once adjustment. Don't store placeholder ratings, and don't set `rating` without adjusting points in the same `_batch`.
8. **Re-rating announcements are claimed before sending**: a crash mid-send may drop a message but never repeats one; if Discord rejects the send, the claim is released and retried.
9. **`tasks.Loop.restart()` is a no-op on a loop that has already stopped** — use `start()` to revive one.
10. **Ephemeral errors need an ephemeral `defer()`**: Discord ignores `ephemeral=True` on the first follow-up after a public `defer()`. A command with private errors and a public result (see `cogs/duel.py`) defers ephemerally, edits that response for errors, and posts the result as a separate follow-up.
11. **Problemset cache (`cf_api.py`)**: `get_problemset_problems(max_age=...)` reuses the last result if it is recent enough. `rerate_loop` must keep the default (`0`, always fetch) so it sees new ratings.
12. **`get_all_accepted(handle, strict=True)`** returns `None` if any page fails. Use it wherever a partial history would give a wrong answer.
13. **Codeforces accounts can be renamed**: `user.status` fails for the old handle ("not found") while `user.info` resolves it to the new one. `poll_loop` checks for this whenever a user has no submissions and updates the DB through `rename_handle()`.
14. **`total_points` belongs to the linked handle**: it must equal the sum of `points_awarded` for the current `cf_handle`. Switching handles with `/link` does not carry over the old handle's points. `rerate_loop` enforces this once per startup, so points that aren't backed by a `solved_problems` row (e.g. a manual bonus in `total_points`) get removed.

---

## Conventions & Workflow

- **Never commit** `.env`, `*.db`, or `.venv/` (all in `.gitignore`).
- **Error embeds** use `ERROR_COLOR = 0xEF4444` and are sent ephemerally; commands should `await interaction.response.defer(...)` before async I/O.
- **Syntax check** before committing:
  ```powershell
  .venv\Scripts\python.exe -c "import ast, pathlib; [ast.parse(p.read_text(encoding='utf-8')) for p in pathlib.Path('.').rglob('*.py') if '.venv' not in p.parts]; print('Syntax OK')"
  ```
- **Deploying**: `git push origin main` triggers automatic Render deployment; Turso data persists across all redeploys.
- When adding a new cog file, register it in `COGS` inside `main.py`.
