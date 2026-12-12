import asyncio
import json
import logging
import math
import os
import random
import re
import signal
import sys
import time
import traceback
import weakref
from collections import deque
from contextlib import AsyncExitStack, asynccontextmanager
from urllib.parse import urlsplit, urlunsplit

import aiohttp
import discord

# --- Logging setup ---
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("discord-llm-bot")

# Silence noisy libraries — these log on every heartbeat/websocket frame
logging.getLogger("discord.gateway").setLevel(logging.WARNING)
logging.getLogger("discord.client").setLevel(logging.WARNING)
logging.getLogger("discord.http").setLevel(logging.WARNING)


DISCORD_MESSAGE_LIMIT = 2000
DISCORD_MAX_ALLOWED_MENTIONS = 100


def _int_env(name: str, default: int) -> int:
    """Read an integer env var, falling back to ``default`` when blank.

    A non-numeric value is a configuration mistake, so we log a clean fatal
    message and exit instead of dumping a raw ValueError traceback.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        log.fatal("%s must be an integer, got %r.", name, raw)
        sys.exit(1)


def _optional_float_env(name: str, default: float) -> float | None:
    """Read a float env var: absent uses ``default``, blank returns ``None``."""
    if name not in os.environ:
        return default
    raw = os.environ[name].strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        log.fatal("%s must be a number, got %r.", name, raw)
        sys.exit(1)
    if not math.isfinite(value):
        log.fatal("%s must be a finite number, got %r.", name, raw)
        sys.exit(1)
    return value


def _redact_url(url: str) -> str:
    """Mask any userinfo credentials in a URL before logging it."""
    parts = urlsplit(url)
    if "@" not in parts.netloc:
        return url
    _, hostport = parts.netloc.rsplit("@", 1)
    return urlunsplit((parts.scheme, f"***@{hostport}", parts.path, parts.query, parts.fragment))


# --- Configuration from environment variables ---
DISCORD_TOKEN = os.environ.get("DISCORD_TOKEN", "").strip()
if not DISCORD_TOKEN:
    log.fatal("DISCORD_TOKEN is not set! Add it to your .env file.")
    sys.exit(1)

# os.environ.get's default only applies when the key is absent. The shipped
# .env.example sets these keys to an empty string, so a user who leaves them
# blank would get "" rather than the default — hence the `.strip() or default`.
API_BASE_URL = os.environ.get("API_BASE_URL", "").strip() or "http://llama-server:8080/v1"
API_KEY = os.environ.get("API_KEY", "").strip()
MODEL_NAME = os.environ.get("MODEL_NAME", "").strip() or "default"
ALLOWED_GUILD_IDS = os.environ.get("ALLOWED_GUILD_IDS", "")  # comma-separated
SYSTEM_PROMPT = os.environ.get(
    "SYSTEM_PROMPT",
    "You are a helpful assistant. Keep responses concise and under 2000 characters.",
)
# Optional sampling temperature. Defaults to 0.7 when unset; an explicitly
# blank value omits ``temperature`` from requests (for models that reject it).
TEMPERATURE = _optional_float_env("TEMPERATURE", 0.7)
# Longest final answer the bot will post, in characters, after any reasoning
# is stripped. The default fits one Discord message; larger values are split.
MAX_RESPONSE_CHARS = max(1, _int_env("MAX_RESPONSE_CHARS", DISCORD_MESSAGE_LIMIT))
# Optional generation cap sent as ``max_tokens``. It counts reasoning tokens
# too, so a low value can starve thinking models of room to answer. 0 (the
# default) omits it and leaves generation length to the server.
MAX_TOKENS = max(0, _int_env("MAX_TOKENS", 0))
# How many of the channel's most recent messages to include as context
# (counting the triggering message). 1 means one-shot, no surrounding context.
MAX_CONTEXT_MESSAGES = max(1, _int_env("MAX_CONTEXT_MESSAGES", 6))
# Minimum seconds between requests from the same user. 0 disables the cooldown.
USER_COOLDOWN_SECONDS = max(0, _int_env("USER_COOLDOWN_SECONDS", 5))
# Maximum active requests across this process; each user gets at most one.
MAX_CONCURRENT_REQUESTS = max(1, _int_env("MAX_CONCURRENT_REQUESTS", 1))
# Replies are streamed, so this is an idle timeout, not a total one: it fires
# only when the LLM server sends nothing at all (no connection, no tokens, no
# keep-alives) for this long. A slow model that keeps producing tokens, even
# reasoning tokens, can generate for as long as it needs.
API_IDLE_TIMEOUT_SECONDS = max(1, _int_env("API_IDLE_TIMEOUT_SECONDS", 120))
# Maximum bytes read for non-200 error body logging.
API_ERROR_BODY_LIMIT = 500
# Generous safety caps on LLM responses so a runaway repetition loop or an
# unterminated SSE line cannot exhaust memory or hold a concurrency slot forever.
API_MAX_STREAM_LINE_BYTES = 256 * 1024
API_MAX_STREAM_BYTES = 16 * 1024 * 1024
# A normal gateway interruption resumes once. If one Discord session rapidly
# disconnects over and over, abandon it so the supervisor can IDENTIFY a fresh
# session (often on a different gateway host) instead of resuming forever.
GATEWAY_RECONNECT_LIMIT = 5
GATEWAY_RECONNECT_WINDOW_SECONDS = 60.0

# Fixed status replies the bot posts instead of model output. They are listed
# together so channel history can recognise them and keep them out of the
# model's context, where they would read as things the assistant "said".
MSG_API_ERROR = "⚠️ The LLM server returned an error."
MSG_API_UNEXPECTED = "⚠️ The LLM server returned an unexpected response."
MSG_API_EMPTY = "⚠️ The LLM server returned an empty response."
MSG_API_UNREACHABLE = "⚠️ Cannot reach the LLM server right now."
MSG_API_TIMEOUT = "⚠️ The LLM server took too long to respond."
MSG_API_FAILED = "⚠️ An unexpected error occurred while contacting the LLM server."
MSG_EMPTY_PROMPT = "You mentioned me but didn't ask anything! Try: `@BotName your question here`"
MSG_BUSY = "🕒 I'm busy right now. Please try again shortly."
_THINK_RE = re.compile(
    r"(```.*?```|`[^`\n]*`)|(<think>.*?</think>)|(<think>)|(</think>)",
    re.DOTALL,
)
BOT_STATUS_MESSAGES = frozenset({
    MSG_API_ERROR,
    MSG_API_UNEXPECTED,
    MSG_API_EMPTY,
    MSG_API_UNREACHABLE,
    MSG_API_TIMEOUT,
    MSG_API_FAILED,
    MSG_EMPTY_PROMPT,
    MSG_BUSY,
})

# Parse allowed guild IDs into a set of ints. A typo here should produce a
# readable fatal error, not a raw ValueError traceback at import time.
allowed_guilds: set[int] = set()
if ALLOWED_GUILD_IDS.strip():
    for gid in ALLOWED_GUILD_IDS.split(","):
        gid = gid.strip()
        if not gid:
            continue
        try:
            allowed_guilds.add(int(gid))
        except ValueError:
            log.fatal(
                "ALLOWED_GUILD_IDS contains a non-numeric value: %r. "
                "Expected comma-separated integer guild IDs.",
                gid,
            )
            sys.exit(1)

log.info("--- Configuration ---")
log.info("API_BASE_URL         = %s", _redact_url(API_BASE_URL))
log.info("API_AUTHENTICATION   = %s", "enabled" if API_KEY else "disabled")
log.info("MODEL_NAME           = %s", MODEL_NAME)
log.info("TEMPERATURE          = %s", "(server default)" if TEMPERATURE is None else TEMPERATURE)
log.info("MAX_RESPONSE_CHARS   = %d", MAX_RESPONSE_CHARS)
log.info("MAX_TOKENS           = %s", MAX_TOKENS or "(server default)")
log.info("MAX_CONTEXT_MESSAGES = %d", MAX_CONTEXT_MESSAGES)
log.info("USER_COOLDOWN_SECONDS= %d", USER_COOLDOWN_SECONDS)
log.info("MAX_CONCURRENT_REQUESTS = %d", MAX_CONCURRENT_REQUESTS)
log.info("API_IDLE_TIMEOUT_SECONDS = %d", API_IDLE_TIMEOUT_SECONDS)
log.info("ALLOWED_GUILDS       = %s", allowed_guilds or "(all servers)")
log.info(
    "SYSTEM_PROMPT        = %s",
    repr(SYSTEM_PROMPT[:80] + ("..." if len(SYSTEM_PROMPT) > 80 else ""))
    if SYSTEM_PROMPT.strip()
    else "(none)",
)
log.info("---------------------")

# Per-user cooldown tracking. Kept at module scope so it survives the
# reconnect loop's fresh-client construction below.
_last_request: dict[int, float] = {}
# Separate throttle for MSG_BUSY replies so repeated mentions while busy cannot
# flood channels without consuming the user's LLM cooldown.
_last_busy_reply: dict[int, float] = {}
BUSY_REPLY_COOLDOWN_SECONDS = 5.0
# Shared across fresh Discord clients so reconnects cannot bypass the limit.
_active_users: set[int] = set()
# user_id -> (expires_at, is_member) for DM access when an allow-list is set.
_membership_cache: dict[int, tuple[float, bool]] = {}
_membership_locks: weakref.WeakValueDictionary[int, asyncio.Lock] = weakref.WeakValueDictionary()
MEMBERSHIP_CACHE_SECONDS = 300.0
MEMBERSHIP_CACHE_MAX_SIZE = 1000

# Persistent aiohttp session — reused across all requests.
# Creating a new ClientSession per request (the old code) spins up a new
# TCP connector and SSL context each time, which is wasteful.
_http_session: aiohttp.ClientSession | None = None


async def get_http_session() -> aiohttp.ClientSession:
    """Return the shared aiohttp session, creating it on first use."""
    global _http_session
    if _http_session is None or _http_session.closed:
        headers = {"Authorization": f"Bearer {API_KEY}"} if API_KEY else None
        _http_session = aiohttp.ClientSession(
            # ``connect`` bounds DNS and TCP setup; ``sock_read`` restarts on
            # every chunk received. ``total=None`` removes aiohttp's default
            # five-minute cap on the whole request.
            timeout=aiohttp.ClientTimeout(
                total=None,
                connect=API_IDLE_TIMEOUT_SECONDS,
                sock_read=API_IDLE_TIMEOUT_SECONDS,
            ),
            headers=headers,
        )
    return _http_session


def strip_reasoning(text: str) -> str:
    """Remove ``<think>…</think>`` reasoning that some models emit inline.

    Reasoning models (DeepSeek-R1, Qwen3, QwQ, …) served without a separate
    reasoning channel put their chain of thought in ``content``. Three shapes
    occur: complete ``<think>…</think>`` blocks; a bare leading ``</think>``
    when the chat template already opened the block in the prompt; and an
    unclosed ``<think>`` when generation hit ``max_tokens`` mid-thought. Tags
    inside code spans/blocks, and literal ``</think>`` tags appearing after a
    reasoning block has already closed, are preserved.
    """
    out: list[str] = []
    pos = 0
    saw_think = False
    for match in _THINK_RE.finditer(text):
        out.append(text[pos : match.start()])
        pos = match.end()
        if match.group(1):
            out.append(match.group(1))
        elif match.group(2):
            saw_think = True
        elif match.group(3):
            pos = len(text)
            break
        elif not saw_think:
            out.clear()
            saw_think = True
        else:
            out.append(match.group(4))
    out.append(text[pos:])
    return "".join(out).strip()


def truncate_response(text: str, limit: int) -> str:
    """Shorten ``text`` to at most ``limit`` characters, ending with an ellipsis.

    Cuts at the last whitespace when that keeps at least half the text, so
    words aren't split mid-way. Avoids splitting inside a ``<@id>`` mention.
    """
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    boundary = max(cut.rfind(" "), cut.rfind("\n"))
    if boundary >= len(cut) // 2:
        cut = cut[:boundary]
    elif (mention_start := cut.rfind("<@")) != -1 and ">" not in cut[mention_start:]:
        cut = cut[:mention_start]
    return cut.rstrip() + "…"


class _LLMResponseError(Exception):
    """The LLM server answered, but not with a usable completion.

    Raised after logging the details; ``status_message`` is the short ⚠️
    reply to post in Discord instead.
    """

    def __init__(self, status_message: str):
        super().__init__(status_message)
        self.status_message = status_message


async def _read_bounded(content: aiohttp.StreamReader, limit: int) -> tuple[bytes, bool]:
    """Read at most ``limit`` bytes from ``content``; return ``(data, truncated)``."""
    chunks: list[bytes] = []
    remaining = limit + 1
    while remaining > 0:
        chunk = await content.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    data = b"".join(chunks)
    if len(data) > limit:
        return data[:limit], True
    return data, False


async def _read_event_stream(resp: aiohttp.ClientResponse) -> tuple[str, str | None]:
    """Collect a streamed chat completion's text and final ``finish_reason``.

    Reads OpenAI-style server-sent events: one ``data: {json}`` chunk per line,
    ending with ``data: [DONE]``. Only ``delta.content`` is kept. Reasoning
    sent separately (``delta.reasoning_content``) is discarded, but those
    chunks, like SSE keep-alive comments, still reset the idle timeout.
    """
    parts: list[str] = []
    finish_reason = None
    saw_done = False
    event_type: bytes | None = None
    total_bytes = 0

    while True:
        try:
            raw_line = await resp.content.readline(max_line_length=API_MAX_STREAM_LINE_BYTES)
        except aiohttp.http_exceptions.LineTooLong:
            log.error("API stream line exceeded %d bytes.", API_MAX_STREAM_LINE_BYTES)
            raise _LLMResponseError(MSG_API_UNEXPECTED) from None
        if not raw_line:
            break
        total_bytes += len(raw_line)
        if total_bytes > API_MAX_STREAM_BYTES:
            log.error("API stream exceeded %d bytes; aborting response.", API_MAX_STREAM_BYTES)
            raise _LLMResponseError(MSG_API_ERROR)

        line = raw_line.strip()
        if not line:
            if event_type == b"error":
                log.error("API stream error event received without data.")
                raise _LLMResponseError(MSG_API_ERROR)
            event_type = None
            continue
        if line.startswith(b"event:"):
            event_type = line[6:].strip()
            continue
        if line.startswith(b"error:"):
            # llama.cpp reports failures after streaming starts as an
            # ``error`` event; OpenAI-style servers use an "error" data chunk.
            log.error("API stream error: %s", line[:500].decode(errors="replace"))
            raise _LLMResponseError(MSG_API_ERROR)
        if not line.startswith(b"data:"):
            continue  # ": keep-alive" comments, id/retry fields.

        data = line[5:].strip()
        if event_type == b"error":
            log.error("API stream error: %s", data[:500].decode(errors="replace"))
            raise _LLMResponseError(MSG_API_ERROR)
        if data == b"[DONE]":
            saw_done = True
            break
        try:
            chunk = json.loads(data)
            if not isinstance(chunk, dict):
                raise TypeError("SSE chunk is not a JSON object")
            if chunk.get("error") is not None:
                log.error("API stream error: %r", chunk["error"])
                raise _LLMResponseError(MSG_API_ERROR)
            choices = chunk.get("choices")
            if not choices:
                continue  # Metadata, e.g. a trailing usage-only chunk.
            choice = choices[0]
            content = (choice.get("delta") or {}).get("content")
            finish_reason = choice.get("finish_reason") or finish_reason
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            log.error("Unexpected API stream chunk: %r", data[:500])
            raise _LLMResponseError(MSG_API_UNEXPECTED) from None
        if isinstance(content, str):
            parts.append(content)

    if not saw_done and finish_reason is None:
        log.error(
            "API stream ended prematurely without [DONE] or finish_reason (%d bytes read).",
            total_bytes,
        )
        raise _LLMResponseError(MSG_API_ERROR)

    return "".join(parts), finish_reason


def _read_json_completion(data) -> tuple[object, str | None]:
    """Return a non-streamed completion's content and ``finish_reason``."""
    try:
        choice = data["choices"][0]
        return choice["message"]["content"], choice.get("finish_reason")
    except (KeyError, IndexError, TypeError):
        log.error("Unexpected API response shape: %r", data)
        raise _LLMResponseError(MSG_API_UNEXPECTED) from None


async def query_llm(messages: list[dict]) -> str:
    """Send a chat completion request to the OpenAI-compatible API.

    ``messages`` is the conversation turns (user/assistant); the system prompt
    is prepended here. The reply is streamed so that the idle timeout only
    fires when the server goes silent, not when a model is merely slow.
    """
    request_messages = (
        [{"role": "system", "content": SYSTEM_PROMPT}, *messages]
        if SYSTEM_PROMPT.strip()
        else list(messages)
    )
    payload: dict[str, object] = {
        "model": MODEL_NAME,
        "messages": request_messages,
        "stream": True,
    }
    if TEMPERATURE is not None:
        payload["temperature"] = TEMPERATURE
    if MAX_TOKENS:
        payload["max_tokens"] = MAX_TOKENS
    url = f"{API_BASE_URL.rstrip('/')}/chat/completions"
    safe_url = _redact_url(url)
    log.info("POST %s  (%d message(s))", safe_url, len(messages))
    started = time.monotonic()

    try:
        session = await get_http_session()
        async with session.post(url, json=payload) as resp:
            log.info("API response status: %d", resp.status)
            if resp.status != 200:
                raw_error, _ = await _read_bounded(resp.content, API_ERROR_BODY_LIMIT)
                log.error("API error body: %s", raw_error.decode(errors="replace"))
                return MSG_API_ERROR
            if resp.content_type == "text/event-stream":
                reply, finish_reason = await _read_event_stream(resp)
            else:
                # A server that ignores "stream" sends one ordinary JSON body.
                raw_body, oversized = await _read_bounded(resp.content, API_MAX_STREAM_BYTES)
                if oversized:
                    log.error("API response exceeded %d bytes.", API_MAX_STREAM_BYTES)
                    raise _LLMResponseError(MSG_API_ERROR)
                try:
                    data = json.loads(raw_body)
                except (ValueError, UnicodeDecodeError):
                    log.error("Unexpected non-JSON API response: %r", raw_body[:500])
                    raise _LLMResponseError(MSG_API_UNEXPECTED) from None
                reply, finish_reason = _read_json_completion(data)
        elapsed = time.monotonic() - started
        if not isinstance(reply, str) or not reply.strip():
            log.error(
                "LLM response was empty or non-text after %.1fs (finish_reason=%s): %r",
                elapsed, finish_reason, reply,
            )
            return MSG_API_EMPTY
        answer = strip_reasoning(reply)
        if not answer:
            log.error(
                "LLM response contained only reasoning (%d chars); the model may "
                "have run out of tokens while thinking — raise or unset MAX_TOKENS.",
                len(reply),
            )
            return MSG_API_EMPTY
        log.info(
            "LLM reply: %d chars (%d after removing reasoning) in %.1fs, finish_reason=%s",
            len(reply), len(answer), elapsed, finish_reason,
        )
        if len(answer) > MAX_RESPONSE_CHARS:
            log.info("Truncating reply to MAX_RESPONSE_CHARS=%d", MAX_RESPONSE_CHARS)
            answer = truncate_response(answer, MAX_RESPONSE_CHARS)
        return answer
    except _LLMResponseError as e:
        return e.status_message
    except aiohttp.ClientConnectorError as e:
        log.error("Cannot connect to LLM API at %s: %s", safe_url, e)
        return MSG_API_UNREACHABLE
    except asyncio.TimeoutError:
        # aiohttp's connect and read timeouts subclass asyncio.TimeoutError.
        # This means the server went silent, so log no traceback.
        log.error(
            "LLM API at %s sent nothing for %gs (%.0fs into the request).",
            safe_url, API_IDLE_TIMEOUT_SECONDS, time.monotonic() - started,
        )
        return MSG_API_TIMEOUT
    except Exception as e:
        log.error("Unexpected error in query_llm: %s\n%s", e, traceback.format_exc())
        return MSG_API_FAILED


def get_trigger(message: discord.Message, bot_user: discord.ClientUser) -> str | None:
    """Return why a message should get a response, or ``None`` to ignore it.

    ``"reply"`` for a reply to one of the bot's messages (with or without the
    reply ping), ``"mention"`` for an explicit @mention elsewhere, and ``"dm"``
    for any direct message. With a guild allow-list, DMs are later limited to
    members of an allowed guild.
    """
    reference = message.reference
    # ``resolved`` is the replied-to Message, a DeletedReferencedMessage (no
    # author), or None if Discord didn't include it.
    replied_to = getattr(reference.resolved, "author", None) if reference else None
    if replied_to is not None and replied_to.id == bot_user.id:
        return "reply"
    if bot_user in message.mentions:
        return "mention"
    if message.guild is None:
        return "dm"
    return None


def _display_name(user: discord.abc.User) -> str:
    """Return a user's server nickname/display name, falling back to username."""
    return getattr(user, "display_name", user.name)


def clean_message_content(message: discord.Message, bot_user: discord.ClientUser) -> str:
    """Strip the bot's own mention and resolve every other mention to a name.

    The old code deleted *all* ``<@id>`` mentions, which erased references to
    other users from the prompt (and ignored role/channel mentions entirely).
    Here we drop only the bot's mention and rewrite the rest to readable
    display names so the model sees "Alice" instead of a raw ID.
    """
    content = message.content

    # Remove the bot's own mention (both the <@id> and legacy <@!id> forms).
    content = content.replace(f"<@{bot_user.id}>", "").replace(f"<@!{bot_user.id}>", "")

    # Resolve user mentions to display names.
    for user in message.mentions:
        if user.id == bot_user.id:
            continue
        name = _display_name(user)
        content = content.replace(f"<@{user.id}>", name).replace(f"<@!{user.id}>", name)

    # Resolve role and channel mentions too.
    for role in message.role_mentions:
        content = content.replace(f"<@&{role.id}>", f"@{role.name}")
    for channel in message.channel_mentions:
        content = content.replace(f"<#{channel.id}>", f"#{channel.name}")

    return content.strip()


def split_discord_message(text: str, limit: int = DISCORD_MESSAGE_LIMIT) -> list[str]:
    """Split a Discord response without exceeding the message length limit."""
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        split_at = remaining.rfind("\n", 0, limit + 1)
        if split_at >= limit // 2:
            chunk = remaining[:split_at].rstrip()
            remaining = remaining[split_at + 1 :].lstrip("\n")
        elif (split_at := remaining.rfind(" ", 0, limit + 1)) >= limit // 2:
            chunk = remaining[:split_at].rstrip()
            remaining = remaining[split_at + 1 :].lstrip(" ")
        else:
            split_at = limit
            mention_start = remaining.rfind("<@", 0, split_at)
            if mention_start > 0 and ">" not in remaining[mention_start:split_at]:
                split_at = mention_start
            chunk = remaining[:split_at].rstrip()
            remaining = remaining[split_at:]

        if chunk:
            chunks.append(chunk)

    if remaining:
        chunks.append(remaining)
    return chunks


def record_user_request(user_id: int, now: float) -> float | None:
    """Record a request and return remaining cooldown seconds if blocked."""
    if USER_COOLDOWN_SECONDS <= 0:
        return None

    cutoff = now - USER_COOLDOWN_SECONDS
    while _last_request:
        oldest_uid, oldest_seen = next(iter(_last_request.items()))
        if oldest_seen >= cutoff:
            break
        del _last_request[oldest_uid]

    last = _last_request.get(user_id)
    if last is not None:
        remaining = USER_COOLDOWN_SECONDS - (now - last)
        if remaining > 0:
            return remaining

    _last_request.pop(user_id, None)
    _last_request[user_id] = now
    return None


def _should_send_busy_reply(user_id: int, now: float) -> bool:
    """Return True if a busy reply should be sent to ``user_id``, throttling bursts."""
    cutoff = now - BUSY_REPLY_COOLDOWN_SECONDS
    while _last_busy_reply:
        oldest_uid, oldest_seen = next(iter(_last_busy_reply.items()))
        if oldest_seen > cutoff:
            break
        del _last_busy_reply[oldest_uid]
    if user_id in _last_busy_reply:
        return False
    _last_busy_reply[user_id] = now
    return True


def _cache_membership(user_id: int, expires_at: float, is_member: bool) -> None:
    if len(_membership_cache) >= MEMBERSHIP_CACHE_MAX_SIZE:
        del _membership_cache[next(iter(_membership_cache))]
    _membership_cache[user_id] = (expires_at, is_member)


async def is_allowed_guild_member(client: discord.Client, user_id: int) -> bool:
    """Return whether a user belongs to any allowed guild, for DM access.

    Uses one REST lookup per allowed guild (no privileged Members intent
    needed). Concurrent checks for the same user are coalesced and results are
    cached so a burst of DMs doesn't hit Discord's rate limits; lookups that
    failed (or saw an unavailable/uncached guild set) are not cached and fail
    closed.
    """
    lock = _membership_locks.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        _membership_locks[user_id] = lock

    async with lock:
        now = time.monotonic()
        while _membership_cache:
            oldest_uid, (expires, _) = next(iter(_membership_cache.items()))
            if expires > now:
                break
            del _membership_cache[oldest_uid]
        cached = _membership_cache.get(user_id)
        if cached is not None:
            return cached[1]

        lookup_failed = False
        checked_any_guild = False
        for guild_id in allowed_guilds:
            guild = client.get_guild(guild_id)
            if guild is None:
                continue  # the bot isn't in this guild (or hasn't loaded it yet)
            if getattr(guild, "unavailable", False):
                lookup_failed = True
                continue
            checked_any_guild = True
            try:
                await guild.fetch_member(user_id)
            except discord.NotFound:
                continue
            except discord.HTTPException as e:
                log.warning(
                    "Could not check membership of user %s in guild %s: %s",
                    user_id, guild_id, e,
                )
                lookup_failed = True
                continue
            _cache_membership(user_id, time.monotonic() + MEMBERSHIP_CACHE_SECONDS, True)
            return True

        if checked_any_guild and not lookup_failed:
            _cache_membership(user_id, time.monotonic() + MEMBERSHIP_CACHE_SECONDS, False)
        return False


async def build_context_messages(
    message: discord.Message,
    bot_user: discord.ClientUser,
    max_messages: int,
    *,
    prompt: str | None = None,
) -> tuple[list[dict], dict[int, str]]:
    """Build a multi-turn ``messages`` array from the channel's recent history.

    Rather than following the reply chain, we include the ``max_messages`` most
    recent messages in the channel so the model sees what's recently been going
    on — not just the thread that was replied to. The messages immediately
    preceding the trigger become the context (each classified as an assistant
    turn for the bot's own messages, or a user turn prefixed with the author's
    display name so the model can tell participants apart), and the triggering
    message, prefixed the same way, is always the final user turn. The bot's
    fixed status replies (errors, busy notices) are left out.

    Many chat templates (Mistral, Gemma, …) reject conversations whose roles
    don't strictly alternate user/assistant starting with a user turn, which a
    busy channel or a split reply would otherwise produce. So consecutive
    same-role turns are merged, and leading assistant turns are dropped. The
    result is oldest-first, ready to hand to the chat-completions API.

    Also returns the human participants the model can see by name — authors
    and users mentioned in the included messages — as ``{user_id: name}``, so
    the reply can ping them (see ``mention_participants``).
    """
    turns: list[tuple[str, str, discord.Message]] = []

    # Pull the messages just before the trigger for channel context. (max=1
    # means no history — just the triggering message, i.e. one-shot.)
    if max_messages > 1:
        try:
            recent = [m async for m in message.channel.history(limit=max_messages - 1, before=message)]
        except discord.HTTPException as e:
            log.warning("Could not read channel history: %s", e)
            recent = []
        for msg in reversed(recent):  # history is newest-first -> walk oldest-first
            content = clean_message_content(msg, bot_user)
            if not content:
                continue
            if msg.author.id == bot_user.id:
                if content not in BOT_STATUS_MESSAGES:
                    turns.append(("assistant", content, msg))
            else:
                turns.append(("user", f"{_display_name(msg.author)}: {content}", msg))

    # The triggering message is always the final user turn (the actual prompt).
    if prompt is None:
        prompt = clean_message_content(message, bot_user)
    if prompt:
        turns.append(("user", f"{_display_name(message.author)}: {prompt}", message))

    context: list[dict] = []
    participants: dict[int, str] = {}
    for role, content, msg in turns:
        if not context and role == "assistant":
            continue
        for user in (msg.author, *msg.mentions):
            if user.id != bot_user.id and not user.bot:
                participants[user.id] = _display_name(user)
        if context and context[-1]["role"] == role:
            context[-1]["content"] += f"\n{content}"
        else:
            context.append({"role": role, "content": content})
    return context, participants


def mention_participants(text: str, participants: dict[int, str]) -> tuple[str, list[int]]:
    """Turn participants' names in ``text`` into real Discord mentions.

    Models write names as plain text ("Alice" or "@Alice"), which Discord never
    pings; only ``<@user_id>`` does. Each participant's display name — matched
    case-sensitively as a whole word, with an optional leading ``@`` — becomes
    a mention. Names shorter than 3 characters (too likely to be ordinary
    words), names shared by several participants (ambiguous), and anything
    inside code spans or code blocks are left alone.

    Returns the rewritten text and the IDs actually mentioned, in order, for
    use as the message's allowed mentions.
    """
    ids_by_name: dict[str, set[int]] = {}
    for user_id, name in participants.items():
        if len(name) >= 3:
            ids_by_name.setdefault(name, set()).add(user_id)
    names = {name: ids.pop() for name, ids in ids_by_name.items() if len(ids) == 1}
    if not names:
        return text, []

    # Longest names first, so "Alice B" wins over "Alice". Group 1 matches code
    # spans, fenced code blocks (including an unclosed block cut off by
    # truncation), and URLs so they are skipped; the lookbehind keeps e-mail
    # addresses and paths ("x@Alice", "/Alice") intact.
    alternation = "|".join(re.escape(name) for name in sorted(names, key=len, reverse=True))
    pattern = re.compile(
        rf"(```.*?```|```.*|`[^`\n]*`|https?://\S+)|(?<![\w/@])@?({alternation})(?!\w)",
        re.DOTALL,
    )
    mentioned: list[int] = []

    def replace(match: re.Match) -> str:
        if match.group(1):
            return match.group(1)
        user_id = names[match.group(2)]
        if user_id not in mentioned:
            if len(mentioned) >= DISCORD_MAX_ALLOWED_MENTIONS:
                return match.group(0)
            mentioned.append(user_id)
        return f"<@{user_id}>"

    return pattern.sub(replace, text), mentioned


@asynccontextmanager
async def _typing(channel):
    """Show Discord's typing indicator, degrading cleanly if it fails."""
    async with AsyncExitStack() as stack:
        try:
            await stack.enter_async_context(channel.typing())
        except discord.HTTPException as e:
            log.warning("Could not start typing indicator in channel %s: %s", channel.id, e)
        yield


def create_bot(recycle_requested: asyncio.Event | None = None) -> discord.Client:
    """Construct a fresh Discord client with its event handlers registered.

    The supervised loop calls this each iteration so every reconnect gets a
    brand-new client. That sidesteps re-arming a closed Bot via ``bot.clear()``,
    whose reuse-after-close semantics aren't officially guaranteed by
    discord.py and have been fragile across versions.

    ``discord.py`` normally resumes transient gateway disconnects internally.
    If those disconnects become a rapid loop, ``recycle_requested`` tells the
    supervisor that this client closed intentionally and needs a fresh session.
    """
    # Only enable the intents we actually need. Every extra intent means
    # more gateway events the bot must receive, deserialize, and discard.
    intents = discord.Intents.none()
    intents.guilds = True          # needed to resolve guild info
    intents.message_content = True # needed to read the prompt text
    intents.messages = True        # needed to receive message events

    # Treat generated text as untrusted: suppress user/role/everyone mentions
    # and implicit reply-author pings on every outgoing message. Model replies
    # re-allow pings only for conversation participants they name.
    client = discord.Client(intents=intents, allowed_mentions=discord.AllowedMentions.none())
    if recycle_requested is None:
        recycle_requested = asyncio.Event()
    disconnect_times: deque[float] = deque()

    @client.event
    async def on_ready():
        # READY means Discord created a fresh session rather than resuming the
        # previous one, so any reconnect burst associated with it is over.
        disconnect_times.clear()
        log.info("✅ Logged in as %s (ID: %s)", client.user, client.user.id if client.user else "unknown")
        if allowed_guilds:
            log.info("🔒 Restricted to guild IDs: %s", allowed_guilds)
        else:
            log.warning("No ALLOWED_GUILD_IDS set — bot will respond in ALL servers!")
        log.info("🔗 API endpoint: %s", _redact_url(API_BASE_URL))
        log.info("🤖 Model: %s", MODEL_NAME)

    @client.event
    async def on_disconnect():
        # Fired whenever the gateway connection drops. discord.py reconnects
        # automatically on transient blips. However, its internal reconnect
        # loop keeps trying to RESUME the same session, so it never returns to
        # our outer supervisor if that session starts rapidly cycling.
        now = time.monotonic()
        disconnect_times.append(now)
        cutoff = now - GATEWAY_RECONNECT_WINDOW_SECONDS
        while disconnect_times and disconnect_times[0] < cutoff:
            disconnect_times.popleft()

        log.warning(
            "⚠️  Disconnected from Discord gateway — attempting to reconnect… "
            "(%d/%d in the last %.0fs)",
            len(disconnect_times),
            GATEWAY_RECONNECT_LIMIT,
            GATEWAY_RECONNECT_WINDOW_SECONDS,
        )
        if len(disconnect_times) >= GATEWAY_RECONNECT_LIMIT and not recycle_requested.is_set():
            log.error(
                "Gateway is reconnecting too frequently; discarding the current "
                "Discord session and creating a fresh one."
            )
            recycle_requested.set()
            await client.close()

    @client.event
    async def on_resumed():
        log.info("🔄 Reconnected and resumed Discord session.")

    @client.event
    async def on_message(message: discord.Message):
        if client.user is None:
            return

        # Never trigger on ourselves, other bots, or webhooks (feedback loops),
        # or on system messages such as pins, which can reference bot messages.
        if (
            message.author == client.user
            or message.author.bot
            or message.webhook_id is not None
            or message.is_system()
        ):
            return

        trigger = get_trigger(message, client.user)
        if trigger is None:
            return

        log.info(
            "Triggered (%s) by %s in guild=%s channel=%s",
            trigger,
            message.author,
            message.guild.id if message.guild else "DM",
            message.channel.id,
        )

        # Guild restriction check. With an allow-list, DMs are accepted only
        # from members of an allowed guild.
        if allowed_guilds:
            if message.guild is None:
                if not await is_allowed_guild_member(client, message.author.id):
                    log.info("Ignoring DM — author is not a member of an allowed guild")
                    return
            elif message.guild.id not in allowed_guilds:
                log.info("Ignoring — guild not in allow list")
                return

        user_id = message.author.id
        prompt = clean_message_content(message, client.user)
        if not prompt:
            # Only a bare @mention gets the usage hint; a text-less reply or DM
            # (e.g. just an image) is ignored. The hint is subject to the
            # cooldown so repeated bare mentions can't spam it.
            if trigger == "mention" and record_user_request(user_id, time.monotonic()) is None:
                try:
                    await message.reply(MSG_EMPTY_PROMPT)
                except discord.HTTPException:
                    log.warning("Could not send empty-prompt reply in channel %s", message.channel.id)
            return

        if user_id in _active_users or len(_active_users) >= MAX_CONCURRENT_REQUESTS:
            if _should_send_busy_reply(user_id, time.monotonic()):
                try:
                    await message.reply(MSG_BUSY)
                except discord.HTTPException:
                    log.warning("Could not send busy reply in channel %s", message.channel.id)
            return

        # Busy rejections do not consume cooldown. There is no await between
        # checking capacity above and reserving it below, so admission is atomic
        # on the single asyncio event loop without a lock or a waiting queue.
        remaining = record_user_request(user_id, time.monotonic())
        if remaining is not None:
            log.info("User %s on cooldown (%.1fs left) — ignoring", message.author, remaining)
            try:
                await message.add_reaction("🕒")
            except discord.HTTPException:
                pass
            return

        _active_users.add(user_id)
        try:
            # Hold capacity through history, generation, and delivery.
            messages, participants = await build_context_messages(
                message, client.user, MAX_CONTEXT_MESSAGES, prompt=prompt
            )
            log.info("Prompt: %r  (context: %d message(s))", prompt[:120], len(messages))

            async with _typing(message.channel):
                response = await query_llm(messages)

            if client.is_closed():
                log.warning(
                    "Discord client closed during generation; dropping reply for channel %s",
                    message.channel.id,
                )
                return

            # message.reply() would fail if the user deleted their message
            # during generation, losing the response. This reference degrades
            # to a plain channel message instead.
            reference = message.to_reference(fail_if_not_exists=False)
            if response in BOT_STATUS_MESSAGES:
                allowed = discord.AllowedMentions.none()
            else:
                response, mentioned = mention_participants(response, participants)
                if mentioned and len(response) > MAX_RESPONSE_CHARS:
                    response = truncate_response(response, MAX_RESPONSE_CHARS)
                    mentioned = [uid for uid in mentioned if f"<@{uid}>" in response]
                # Ping only the participants named in this reply. Merged with the
                # client-wide AllowedMentions.none(), so @everyone, roles, and the
                # reply-author ping stay suppressed.
                allowed = discord.AllowedMentions(
                    users=[discord.Object(id=uid) for uid in mentioned]
                )
            try:
                for i, chunk in enumerate(split_discord_message(response)):
                    if i == 0:
                        await message.channel.send(
                            chunk, reference=reference, allowed_mentions=allowed
                        )
                    else:
                        await message.channel.send(chunk, allowed_mentions=allowed)
            except discord.HTTPException as e:
                log.warning("Could not send response in channel %s: %s", message.channel.id, e)
        finally:
            # Includes API/Discord failures and task cancellation.
            _active_users.remove(user_id)

    return client


async def _close_http_session() -> None:
    """Close the shared aiohttp session, if it's open."""
    if _http_session and not _http_session.closed:
        await _http_session.close()
        log.info("HTTP session closed.")


async def run_supervised() -> int:
    """Run the bot, restarting it automatically if the connection is lost.

    discord.py already reconnects internally on transient gateway hiccups
    (see Client.connect). But during a real network/DNS outage — e.g.
    "Temporary failure in name resolution" right after the container starts —
    its internal reconnect can raise out of ``bot.start()`` and kill the
    process. This outer loop is the safety net: on any such failure we wait
    (exponential backoff) and start over, instead of exiting.

    Each iteration builds a *fresh* client via ``create_bot()`` rather than
    reusing a closed one, so we never depend on ``bot.clear()`` reuse-after-
    close behaviour.

    Genuine misconfiguration (bad token, missing privileged intents) is
    treated as fatal — retrying those would just spin forever — and returns
    exit status ``1``.

    SIGINT/SIGTERM close the running client immediately so shutdown
    completes well inside a container's stop grace period.
    """
    BASE_DELAY = 1.0      # first retry waits ~1s
    MAX_DELAY = 300.0     # …capped at 5 minutes
    STABLE_AFTER = 60.0   # a connection lasting this long resets the backoff
    delay = BASE_DELAY
    exit_code = 0

    # Flip a flag on SIGINT/SIGTERM so Ctrl-C / `docker stop` shut us down
    # cleanly instead of fighting the restart loop.
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()

    bot: discord.Client | None = None
    close_task: asyncio.Task | None = None

    def _handle_stop() -> None:
        # Setting the flag alone is not enough: it is only re-checked after
        # bot.start() returns, and nothing else would make it return. Also
        # close the client — that unwinds its connect loop and brings
        # start() back, so we shut down within a fraction of a second
        # instead of waiting for SIGKILL. Re-signalling is harmless: close()
        # is idempotent and we retain the task handle for clean await.
        nonlocal close_task
        stop.set()
        if bot is not None and not bot.is_closed() and close_task is None:
            close_task = asyncio.create_task(bot.close())

    installed_signals: list[signal.Signals] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _handle_stop)
        except NotImplementedError:
            pass  # add_signal_handler isn't available on some platforms (Windows)
        else:
            installed_signals.append(sig)

    try:
        while not stop.is_set():
            started_at = loop.time()
            recycle_requested = asyncio.Event()
            bot = create_bot(recycle_requested)
            try:
                async with bot:
                    await bot.start(DISCORD_TOKEN)
            except (discord.LoginFailure, discord.PrivilegedIntentsRequired) as e:
                log.fatal("Fatal startup error (not retrying): %s", e)
                exit_code = 1
                break
            except asyncio.CancelledError:
                break
            except Exception:
                log.exception("Bot stopped with an exception.")
            else:
                if not recycle_requested.is_set():
                    log.info("Bot closed cleanly.")
                    break
                log.warning("Discord client recycled after a gateway reconnect burst.")

            if stop.is_set():
                break

            # If we'd been connected for a while, treat this as a fresh outage
            # and restart the backoff from the bottom.
            if loop.time() - started_at >= STABLE_AFTER:
                delay = BASE_DELAY

            wait_delay = delay * random.uniform(0.8, 1.2)
            log.warning("Restarting bot in %.1fs…", wait_delay)
            try:
                # Sleep, but wake immediately if asked to shut down.
                await asyncio.wait_for(stop.wait(), timeout=wait_delay)
            except asyncio.TimeoutError:
                pass
            delay = min(delay * 2, MAX_DELAY)
    finally:
        for sig in installed_signals:
            loop.remove_signal_handler(sig)
        if close_task is not None:
            await close_task
        if bot is not None and not bot.is_closed():
            await bot.close()
        await _close_http_session()
        log.info("Shutdown complete.")
    return exit_code


# ── Entry point ──────────────────────────────────────────────
if __name__ == "__main__":
    log.info("Starting bot...")
    try:
        exit_code = asyncio.run(run_supervised())
    except KeyboardInterrupt:
        log.info("Interrupted — exiting.")
    else:
        if exit_code:
            sys.exit(exit_code)
