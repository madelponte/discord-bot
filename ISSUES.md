# Audit Issues

Findings from the codebase audit, ordered by priority.

## High Priority (P0)

### 1. Error/status replies are passed through `mention_participants()`
- **Status:** Fixed
- **Location:** `bot.py` (`on_message`, `query_llm`)
- **Problem:** `query_llm()` returns `MSG_API_*` strings as plain `str`, and `on_message()` unconditionally runs `mention_participants(response, participants)` on them. If a participant's display name matches a word in a status message (e.g., `server`, `error`, `LLM`, `response`, `empty`), the bot rewrites the error into a `<@id>` mention and pings them. If the user later leaves or changes nickname, the mutated message also stops matching `BOT_STATUS_MESSAGES` and leaks into future LLM context.
- **Resolution:** `on_message()` skips `mention_participants()` and sends with `discord.AllowedMentions.none()` whenever `response in BOT_STATUS_MESSAGES`.

### 2. Unhandled `discord.HTTPException` on `channel.typing()` and `channel.send()`
- **Status:** Fixed
- **Location:** `bot.py` (`_typing`, `on_message`)
- **Problem:** `discord.py`'s `Typing.__aenter__` awaits `send_typing()` immediately; a permission error or transient Discord 5xx aborts the entire LLM request before `query_llm()` runs. Similarly, `message.channel.send()` has no `try/except discord.HTTPException`, so delivery errors (missing *Send Messages* / *Send Messages in Threads*, blocked DMs, transient API failures) escape to `discord.py`'s default `on_error` handler with raw tracebacks.
- **Resolution:** Added `_typing()` context manager to log and degrade cleanly on `discord.HTTPException`, and wrapped chunk delivery (`channel.send()`) in `try/except discord.HTTPException` so failures log concisely and stop remaining chunks while still releasing `_active_users`.

### 3. Unbounded memory/duration on runaway LLM streams and error bodies
- **Status:** Fixed
- **Location:** `bot.py` (`_read_bounded`, `_read_event_stream`, `query_llm`)
- **Problem:** With `total=None`, `MAX_TOKENS=0` by default, no line-length cap (`aiohttp`'s `StreamReader.readline()` defaults to `max_line_length=None`), and no cap on accumulated streamed text, a local model stuck in an infinite repetition loop (or a server sending an unterminated line) grows memory unboundedly and holds the default `MAX_CONCURRENT_REQUESTS=1` slot forever. Additionally, `await resp.text()` on non-200 responses buffers the entire body just to log the first 500 characters.
- **Resolution:** Added `_read_bounded()` for bounded non-200 error previews (`API_ERROR_BODY_LIMIT = 500`) and bounded non-streamed JSON bodies, and enforced `API_MAX_STREAM_LINE_BYTES` (256 KiB) and `API_MAX_STREAM_BYTES` (16 MiB) in `_read_event_stream()`.

### 4. SSE streaming and JSON parsing edge cases
- **Status:** Fixed
- **Location:** `bot.py` (`_read_event_stream`, `query_llm`)
- **Problem:**
  - `if "error" in chunk:` triggers `MSG_API_ERROR` when a server includes `"error": null` in normal chunks (or non-dict JSON containing `"error"`).
  - Standard SSE `event: error` followed by `data: {"message": "..."}` is silently ignored because `event:` lines are skipped.
  - A clean TCP/stream EOF mid-generation without `data: [DONE]` or `finish_reason` silently posts truncated partial output as a valid reply.
  - Invalid JSON on a non-streamed HTTP 200 response falls through to `except Exception` (`MSG_API_FAILED` + traceback) instead of `MSG_API_UNEXPECTED`.
- **Resolution:** Validated `isinstance(chunk, dict)` and `chunk.get("error") is not None`; tracked SSE `event:` lines to raise `MSG_API_ERROR` on `event: error` (with or without `data:`); rejected streams that reach EOF with neither `[DONE]` nor `finish_reason`; handled non-JSON / invalid UTF-8 non-streamed 200 responses as `MSG_API_UNEXPECTED`.

---

## Medium Priority (P1)

### 5. `mention_participants()` runs after `truncate_response()`, violating `MAX_RESPONSE_CHARS` and breaking truncated code blocks
- **Status:** Fixed
- **Location:** `bot.py` (`truncate_response`, `mention_participants`, `on_message`)
- **Problem:** Truncating to `MAX_RESPONSE_CHARS=2000` before expanding short display names into `<@123456789012345678>` (+18 chars each) can push a single-message reply over 2,000 characters and split it into multiple messages. Truncating inside a fenced code block also removes the closing ```` ``` ````, exposing code inside it to mention rewriting.
- **Resolution:** Updated `mention_participants()` to treat unclosed trailing code fences (` ```.* `) as code; updated `truncate_response()` to avoid bisecting `<@id>` mentions on hard cuts; re-truncated in `on_message()` when mention expansion pushes a reply past `MAX_RESPONSE_CHARS` and pruned removed IDs from `allowed_mentions`.

### 6. `strip_reasoning()` corrupts literal `<think>` / `</think>` in answers
- **Status:** Fixed
- **Location:** `bot.py` (`strip_reasoning`)
- **Problem:** Unconditionally running `rpartition("</think>")` and `split("<think>", 1)` after removing complete `<think>...</think>` blocks deletes real answer text whenever a model writes `<think>` or `</think>` in prose.
- **Resolution:** Rewrote `strip_reasoning()` as a single-pass scanner that skips tags inside Markdown code spans/blocks, strips only the first bare `</think>` when no prior reasoning block closed, and preserves literal `</think>` tags appearing in the answer afterward.

### 7. Text-less replies with default reply ping trigger `MSG_EMPTY_PROMPT`
- **Status:** Fixed
- **Location:** `bot.py` (`get_trigger`, `on_message`)
- **Problem:** Replying to the bot with Discord's default reply ping adds `bot_user` to `message.mentions`, classifying image-only replies as `"mention"` instead of `"reply"` and posting `MSG_EMPTY_PROMPT`.
- **Resolution:** Checked `message.reference` before `message.mentions` in `get_trigger()` so replies to the bot always classify as `"reply"` (ping on or off) and text-less replies are silently ignored.

### 8. `MSG_BUSY` replies are unthrottled (spam amplification)
- **Status:** Fixed
- **Location:** `bot.py` (`_should_send_busy_reply`, `on_message`)
- **Problem:** Repeated mentions while the bot is busy trigger a `MSG_BUSY` reply for every single message without rate limiting, flooding channels and risking Discord rate limits.
- **Resolution:** Added a separate per-user `BUSY_REPLY_COOLDOWN_SECONDS` (5s) throttle (`_last_busy_reply`) for `MSG_BUSY` notices without touching the user's LLM cooldown (`_last_request`).

### 9. DM membership cache: thundering herd and false-negative caching
- **Status:** Fixed
- **Location:** `bot.py` (`_cache_membership`, `is_allowed_guild_member`)
- **Problem:** Concurrent DMs from an uncached user trigger duplicate `guild.fetch_member()` REST calls across all allowed guilds. If `client.get_guild(guild_id)` is `None` (temporarily unavailable/uncached), `lookup_failed` stays `False` and a false negative is cached for 5 minutes. Cache size is also unbounded.
- **Resolution:** Coalesced concurrent lookups per `user_id` with `WeakValueDictionary[int, asyncio.Lock]`, skipped caching negatives when a guild is `unavailable` or no allowed guilds are loaded yet, and bounded `_membership_cache` to `MEMBERSHIP_CACHE_MAX_SIZE = 1000` with FIFO eviction.

### 10. Fatal startup errors exit with status `0`
- **Status:** Fixed
- **Location:** `bot.py` (`run_supervised`, `__main__`)
- **Problem:** `discord.LoginFailure` and `discord.PrivilegedIntentsRequired` break out of `run_supervised()` and exit with status code `0` instead of `1`.
- **Resolution:** `run_supervised()` now returns an integer exit code (`1` on fatal startup errors, `0` on clean exit/shutdown), and `__main__` exits with `sys.exit(exit_code)` when non-zero.

### 11. `mention_participants()` URL mangling, common-word false pings, and >100 user limit
- **Status:** Fixed
- **Location:** `bot.py` (`mention_participants`)
- **Problem:** Lookbehind `(?<![\w/@])` does not protect URLs containing `.`, `-`, `=`, `?`, `#`, `&`; display names that are common words can trigger disruptive mid-sentence pings; Discord rejects `allowed_mentions.users` with more than 100 entries.
- **Resolution:** Added `https?://\S+` to the skip group so URLs are never rewritten, and capped distinct rewritten users at `DISCORD_MAX_ALLOWED_MENTIONS = 100` (preserving the documented plain-name matching behavior for participants).

### 12. Gateway recycle & shutdown task hygiene
- **Status:** Fixed
- **Location:** `bot.py` (`on_message`, `run_supervised`)
- **Problem:** `_handle_stop()` schedules `asyncio.ensure_future(bot.close())` without holding a strong reference to the task, signal handlers are not removed in `finally:`, and recycling a client closes its HTTP session while in-flight `on_message` tasks may still be finishing `query_llm()`.
- **Resolution:** Retained and awaited a single `close_task` created with `asyncio.create_task()`, removed installed signal handlers in `finally:`, and checked `client.is_closed()` after `query_llm()` in `on_message()` to drop stale replies cleanly instead of hitting a closed HTTP session.

---

## Low Priority (P2)

### 13. `split_discord_message()` formatting edge cases
- **Status:** Fixed
- **Location:** `bot.py` (`split_discord_message`)
- **Problem:** `rfind("\n", 0, limit)` is off-by-one (`limit + 1` catches boundaries right at `limit`); `.lstrip()` strips indentation on the first line of the next chunk; hard splits at `limit` can bisect a `<@id>` mention or split Markdown code fences.
- **Resolution:** Updated `rfind` bounds to `limit + 1` for newline and space boundaries, preserved leading indentation on the next chunk after newline splits, and backed off hard cuts to avoid bisecting `<@id>` mentions (while ensuring forward progress when a mention starts at index 0 and keeping the splitter minimal without synthetic fence rewriting).

### 14. Configuration ergonomics and backend compatibility
- **Status:** Fixed
- **Location:** `bot.py` (`_optional_float_env`, module config, `query_llm`), `.env.example`, `README.md`, `AGENTS.md`
- **Problem:**
  - `DISCORD_TOKEN` is not `.strip()`ped like the other env vars.
  - Blank `SYSTEM_PROMPT=""` still sends `{"role": "system", "content": ""}` instead of omitting the system message.
  - `temperature: 0.7` and `API_IDLE_TIMEOUT_SECONDS = 120` are hardcoded (some reasoning models reject `temperature`, and slow prefill can exceed 120s).
  - Config loading, `logging.basicConfig`, and `sys.exit(1)` run at import time.
- **Resolution:** Stripped `DISCORD_TOKEN` at startup; omitted the `system` message when `SYSTEM_PROMPT` is blank; exposed `TEMPERATURE` (defaults to `0.7`, explicitly blank omits `temperature`, validated as a finite number) and `API_IDLE_TIMEOUT_SECONDS` (defaults to `120`, clamped to `>= 1`) with updated `.env.example`, `README.md`, and `AGENTS.md`. Preserved import-time configuration loading as explicitly documented in `AGENTS.md` and covered by `EnvironmentTests`.

### 15. Minor code cleanups, log hygiene & efficiency
- **Status:** Fixed
- **Location:** `bot.py` (`_redact_url`, `query_llm`, `record_user_request`, `_should_send_busy_reply`, `is_allowed_guild_member`, `build_context_messages`, `create_bot`, `run_supervised`)
- **Problem:**
  - `clean_message_content()` is called twice on the triggering message.
  - `except (discord.Forbidden, discord.HTTPException)` is redundant (`Forbidden` subclasses `HTTPException`).
  - `prompt[:120]` logs user/DM prompts at `INFO` without escaping newlines; `API_BASE_URL` with embedded credentials would be logged in plaintext.
  - `record_user_request()` and `is_allowed_guild_member()` scan their full dicts on every call; reconnect backoff has no jitter.
- **Resolution:** Passed the pre-cleaned `prompt` into `build_context_messages()` from `on_message()`; simplified `except discord.HTTPException`; escaped logged prompts and `SYSTEM_PROMPT` previews with `%r` and masked embedded URL credentials with `_redact_url()`; switched `_last_request`, `_last_busy_reply`, and `_membership_cache` expiry cleanup to O(1)-amortized head eviction; added `±20%` jitter to reconnect backoff in `run_supervised()`.

### 16. Compose, CI & documentation drift
- **Status:** Fixed
- **Location:** `compose.yml`, `README.md`, `AGENTS.md`, `.env.example`, `.github/workflows/tests.yml`, `.github/workflows/docker-publish.yml`
- **Problem:**
  - `README.md` recommends `docker compose up -d --build`, but `compose.yml` has no `build:` section.
  - Uncommenting `llama-server` in `compose.yml` fails due to undefined `llm-net` network (and `discord-bot` isn't attached to it) and uses the old `ghcr.io/ggerganov/llama.cpp:server` image org instead of `ggml-org`.
  - `README.md` local `.env` snippet `export $(grep -v '^#' .env | xargs)` breaks on spaces/quotes in `SYSTEM_PROMPT`.
  - `docker-publish.yml` publishes independently of `tests.yml` and uses floating action tags (`@v7`, `@v4`, `@v6`).
  - `AGENTS.md` still claims there is no committed automated test suite; `README.md` omits *Add Reactions* and *Send Messages in Threads* permissions; `.env.example` does not warn that an uncommented blank `SYSTEM_PROMPT=` disables the default prompt.
- **Resolution:** Updated `compose.yml` to use `ghcr.io/ggml-org/llama.cpp:server` and Compose's default shared network (plus commented external-network wiring); updated `README.md` (`docker compose up -d`, `set -a && source .env && set +a`, Discord permissions, new env vars); added `SYSTEM_PROMPT=`/`TEMPERATURE=` guidance in `.env.example`; updated `AGENTS.md` to document the test suite, 100% coverage requirement, and current configuration/structure; gated `docker-publish.yml` on `tests.yml` via `workflow_call` + `needs: test` (leaving official `actions/*`/`docker/*` major tags unpinned offline to avoid unverified SHAs).
