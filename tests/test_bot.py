import asyncio
import json
import os
import runpy
import signal
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import DEFAULT, AsyncMock, Mock, call, patch

os.environ.setdefault("DISCORD_TOKEN", "test")

import aiohttp
import discord
from aiohttp import web
from aiohttp.test_utils import TestServer

import bot


class AsyncContextManager:
    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, exc_type, exc, traceback):
        return False


class TypingContext:
    def __init__(self, error=None):
        self.error = error

    async def __aenter__(self):
        if self.error is not None:
            raise self.error
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False


class FakeStreamReader:
    """Minimal StreamReader stand-in supporting read() and readline(max_line_length=)."""

    def __init__(self, *, chunks=None, lines=None, error=None):
        self._chunks = list(chunks or [])
        self._lines = list(lines or [])
        self._error = error

    async def read(self, n=-1):
        if not self._chunks:
            if self._error is not None:
                raise self._error
            return b""
        chunk = self._chunks.pop(0)
        if n > 0 and len(chunk) > n:
            self._chunks.insert(0, chunk[n:])
            return chunk[:n]
        return chunk

    async def readline(self, *, max_line_length=None):
        if not self._lines:
            if self._error is not None:
                raise self._error
            return b""
        line = self._lines.pop(0)
        if max_line_length is not None and len(line) > max_line_length:
            raise aiohttp.http_exceptions.LineTooLong(line[:20].decode(errors="replace"), str(max_line_length))
        return line


class RawResponse:
    status = 500
    reason = "Server Error"
    headers = {}


class FakeChannel:
    def __init__(self, history_messages=None, history_error=None, typing_error=None):
        self.id = 99
        self.history_messages = history_messages or []
        self.history_error = history_error
        self.typing_error = typing_error
        self.send = AsyncMock()

    async def history(self, *, limit, before):
        if self.history_error is not None:
            raise self.history_error
        for message in self.history_messages[:limit]:
            yield message

    def typing(self):
        return TypingContext(self.typing_error)


class FakeMessage:
    def __init__(
        self,
        content,
        author,
        *,
        mentions=None,
        role_mentions=None,
        channel_mentions=None,
        channel=None,
        guild=None,
        webhook_id=None,
        reference=None,
        system=False,
    ):
        self.content = content
        # SimpleNamespace authors default to human users in these fixtures.
        author.__dict__.setdefault("bot", False)
        author.__dict__.setdefault("name", f"user{author.id}")
        self.author = author
        self.webhook_id = webhook_id
        self.mentions = mentions or []
        for user in self.mentions:
            user.__dict__.setdefault("bot", False)
        self.role_mentions = role_mentions or []
        self.channel_mentions = channel_mentions or []
        self.channel = channel or FakeChannel()
        self.guild = guild
        self.reply = AsyncMock()
        self.add_reaction = AsyncMock()
        # ``reference`` is the message this one replies to, as on
        # discord.Message; ``outgoing_reference`` is what replying to *this*
        # message via to_reference() produces.
        self.reference = reference
        self.outgoing_reference = object()
        self.to_reference = Mock(return_value=self.outgoing_reference)
        self.is_system = Mock(return_value=system)


class FakeSupervisedClient:
    def __init__(self, start_effect=None, *, close_on_exit=True):
        self.start_effect = start_effect
        self.close_on_exit = close_on_exit
        self.closed = False
        self.started = False
        self.close_calls = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        if self.close_on_exit:
            await self.close()
        return False

    async def start(self, token):
        self.started = True
        if callable(self.start_effect):
            result = self.start_effect()
            if asyncio.iscoroutine(result):
                await result
        elif self.start_effect is not None:
            raise self.start_effect

    async def close(self):
        self.close_calls += 1
        self.closed = True

    def is_closed(self):
        return self.closed


def stage_target(stage, build, query, message):
    """Return the mock and 1-based call number that a request stage maps to.

    The first response chunk is sent as a reply and later chunks as plain
    messages, both through ``channel.send``.
    """
    return {
        "history": (build, 1),
        "query": (query, 1),
        "reply": (message.channel.send, 1),
        "send": (message.channel.send, 2),
    }[stage]


def on_call(call_number, effect):
    """Build a side effect that runs ``effect`` only on the given call."""
    calls = 0

    async def side_effect(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == call_number:
            return await effect(*args, **kwargs)
        return DEFAULT  # fall back to the mock's return_value

    return side_effect


class EnvironmentTests(unittest.TestCase):
    def test_int_env_default_integer_and_invalid(self):
        with patch.dict(os.environ, {"SETTING": ""}, clear=False):
            self.assertEqual(bot._int_env("SETTING", 7), 7)
        with patch.dict(os.environ, {"SETTING": " 12 "}, clear=False):
            self.assertEqual(bot._int_env("SETTING", 7), 12)
        with patch.dict(os.environ, {"SETTING": "bad"}, clear=False), self.assertRaises(SystemExit):
            bot._int_env("SETTING", 7)

    def test_optional_float_env_and_redact_url(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(bot._optional_float_env("TEMPERATURE", 0.7), 0.7)
        with patch.dict(os.environ, {"TEMPERATURE": "   "}, clear=True):
            self.assertIsNone(bot._optional_float_env("TEMPERATURE", 0.7))
        with patch.dict(os.environ, {"TEMPERATURE": " 0.25 "}, clear=True):
            self.assertEqual(bot._optional_float_env("TEMPERATURE", 0.7), 0.25)
        with patch.dict(os.environ, {"TEMPERATURE": "0"}, clear=True):
            self.assertEqual(bot._optional_float_env("TEMPERATURE", 0.7), 0.0)
        for bad in ("bad", "nan", "inf", "-inf"):
            with (
                self.subTest(bad=bad),
                patch.dict(os.environ, {"TEMPERATURE": bad}, clear=True),
                self.assertRaises(SystemExit),
            ):
                bot._optional_float_env("TEMPERATURE", 0.7)

        self.assertEqual(
            bot._redact_url("http://llama-server:8080/v1"),
            "http://llama-server:8080/v1",
        )
        self.assertEqual(
            bot._redact_url("http://user:secret@llama-server:8080/v1"),
            "http://***@llama-server:8080/v1",
        )
        self.assertEqual(
            bot._redact_url("https://user:p@ss@[::1]:8443/v1/chat/completions"),
            "https://***@[::1]:8443/v1/chat/completions",
        )

    def test_import_exits_without_token(self):
        for env in ({}, {"DISCORD_TOKEN": "   "}):
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True), self.assertRaises(SystemExit):
                runpy.run_path(bot.__file__, run_name="not_main")

        with patch.dict(os.environ, {"DISCORD_TOKEN": "  test-token  "}, clear=True):
            namespace = runpy.run_path(bot.__file__, run_name="not_main")
        self.assertEqual(namespace["DISCORD_TOKEN"], "test-token")

    def test_import_exits_for_invalid_integer(self):
        env = {"DISCORD_TOKEN": "test", "MAX_TOKENS": "invalid"}
        with patch.dict(os.environ, env, clear=True), self.assertRaises(SystemExit):
            runpy.run_path(bot.__file__, run_name="not_main")

    def test_import_exits_for_invalid_guild_and_parses_valid_guilds(self):
        invalid = {"DISCORD_TOKEN": "test", "ALLOWED_GUILD_IDS": "1,bad"}
        with patch.dict(os.environ, invalid, clear=True), self.assertRaises(SystemExit):
            runpy.run_path(bot.__file__, run_name="not_main")

        valid = {
            "DISCORD_TOKEN": "test",
            "ALLOWED_GUILD_IDS": "1, ,2",
            "SYSTEM_PROMPT": "x" * 81,
            "MAX_TOKENS": "-5",
            "MAX_RESPONSE_CHARS": "0",
            "MAX_CONTEXT_MESSAGES": "0",
            "USER_COOLDOWN_SECONDS": "-1",
        }
        with patch.dict(os.environ, valid, clear=True):
            namespace = runpy.run_path(bot.__file__, run_name="not_main")
        self.assertEqual(namespace["allowed_guilds"], {1, 2})
        self.assertEqual(namespace["MAX_TOKENS"], 0)
        self.assertEqual(namespace["MAX_RESPONSE_CHARS"], 1)
        self.assertEqual(namespace["MAX_CONTEXT_MESSAGES"], 1)
        self.assertEqual(namespace["USER_COOLDOWN_SECONDS"], 0)

    def test_response_length_defaults(self):
        with patch.dict(os.environ, {"DISCORD_TOKEN": "test"}, clear=True):
            namespace = runpy.run_path(bot.__file__, run_name="not_main")
        self.assertEqual(namespace["MAX_RESPONSE_CHARS"], 2000)
        self.assertEqual(namespace["MAX_TOKENS"], 0)
        self.assertEqual(namespace["TEMPERATURE"], 0.7)
        self.assertEqual(namespace["API_IDLE_TIMEOUT_SECONDS"], 120)

        blank_opts = {
            "DISCORD_TOKEN": "test",
            "SYSTEM_PROMPT": "",
            "TEMPERATURE": "",
            "API_IDLE_TIMEOUT_SECONDS": "0",
        }
        with patch.dict(os.environ, blank_opts, clear=True):
            namespace = runpy.run_path(bot.__file__, run_name="not_main")
        self.assertEqual(namespace["SYSTEM_PROMPT"], "")
        self.assertIsNone(namespace["TEMPERATURE"])
        self.assertEqual(namespace["API_IDLE_TIMEOUT_SECONDS"], 1)

    def test_concurrency_configuration(self):
        for raw, expected in ((None, 1), ("", 1), ("0", 1), ("-2", 1), ("3", 3)):
            env = {"DISCORD_TOKEN": "test"}
            if raw is not None:
                env["MAX_CONCURRENT_REQUESTS"] = raw
            with self.subTest(raw=raw), patch.dict(os.environ, env, clear=True):
                namespace = runpy.run_path(bot.__file__, run_name="not_main")
                self.assertEqual(namespace["MAX_CONCURRENT_REQUESTS"], expected)
        with patch.dict(os.environ, {
            "DISCORD_TOKEN": "test", "MAX_CONCURRENT_REQUESTS": "bad"
        }, clear=True), self.assertRaises(SystemExit):
            runpy.run_path(bot.__file__, run_name="not_main")

    def test_entry_point_runs_and_handles_keyboard_interrupt(self):
        env = {"DISCORD_TOKEN": "test"}
        with patch.dict(os.environ, env, clear=True), patch("asyncio.run", return_value=0) as run:
            runpy.run_path(bot.__file__, run_name="__main__")
            run.assert_called_once()
            run.call_args.args[0].close()

        with patch.dict(os.environ, env, clear=True), patch("asyncio.run", return_value=1) as run:
            with self.assertRaises(SystemExit) as cm:
                runpy.run_path(bot.__file__, run_name="__main__")
            self.assertEqual(cm.exception.code, 1)
            run.call_args.args[0].close()

        with patch.dict(os.environ, env, clear=True), patch(
            "asyncio.run", side_effect=KeyboardInterrupt
        ) as run:
            runpy.run_path(bot.__file__, run_name="__main__")
            run.call_args.args[0].close()


class HttpSessionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        bot._http_session = None

    async def asyncTearDown(self):
        await bot._close_http_session()
        bot._http_session = None

    async def test_get_http_session_creates_reuses_and_replaces_closed_session(self):
        first = SimpleNamespace(closed=False, close=AsyncMock())
        second = SimpleNamespace(closed=False, close=AsyncMock())
        with (
            patch.object(bot, "API_KEY", "secret-key"),
            patch.object(bot.aiohttp, "ClientSession", side_effect=[first, second]) as constructor,
        ):
            self.assertIs(await bot.get_http_session(), first)
            self.assertIs(await bot.get_http_session(), first)
            first.closed = True
            self.assertIs(await bot.get_http_session(), second)
        self.assertEqual(constructor.call_count, 2)
        timeout = constructor.call_args.kwargs["timeout"]
        self.assertIsNone(timeout.total)
        self.assertEqual(timeout.connect, bot.API_IDLE_TIMEOUT_SECONDS)
        self.assertEqual(timeout.sock_read, bot.API_IDLE_TIMEOUT_SECONDS)
        self.assertEqual(
            constructor.call_args.kwargs["headers"],
            {"Authorization": "Bearer secret-key"},
        )

    async def test_get_http_session_omits_auth_header_without_api_key(self):
        session = SimpleNamespace(closed=False, close=AsyncMock())
        with (
            patch.object(bot, "API_KEY", ""),
            patch.object(bot.aiohttp, "ClientSession", return_value=session) as constructor,
        ):
            self.assertIs(await bot.get_http_session(), session)
        self.assertIsNone(constructor.call_args.kwargs["headers"])

    async def test_close_http_session_handles_none_closed_and_open(self):
        await bot._close_http_session()

        closed = SimpleNamespace(closed=True, close=AsyncMock())
        bot._http_session = closed
        await bot._close_http_session()
        closed.close.assert_not_awaited()

        opened = SimpleNamespace(closed=False, close=AsyncMock())
        bot._http_session = opened
        await bot._close_http_session()
        opened.close.assert_awaited_once()
        opened.closed = True


class QueryLlmTests(unittest.IsolatedAsyncioTestCase):
    """Non-streamed (JSON body) replies, plus behaviour shared with streaming."""

    def response(self, *, status=200, data=None, text="error", raw=None, chunks=None):
        if chunks is None:
            if raw is not None:
                chunks = [raw]
            elif status != 200:
                chunks = [text.encode()]
            else:
                chunks = [json.dumps(data).encode()]
        response = SimpleNamespace(
            status=status,
            content_type="application/json",
            content=FakeStreamReader(chunks=chunks),
        )
        session = SimpleNamespace(post=Mock(return_value=AsyncContextManager(response)))
        return response, session

    async def test_success_builds_expected_request(self):
        payload_bytes = json.dumps({"choices": [{"message": {"content": " answer "}}]}).encode()
        # Split across two chunks to verify bounded multi-chunk reads.
        mid = len(payload_bytes) // 2
        _, session = self.response(chunks=[payload_bytes[:mid], payload_bytes[mid:]])
        messages = [{"role": "user", "content": "question"}]
        with patch.object(bot, "get_http_session", AsyncMock(return_value=session)):
            result = await bot.query_llm(messages)
        self.assertEqual(result, "answer")
        url, = session.post.call_args.args
        self.assertEqual(url, f"{bot.API_BASE_URL.rstrip('/')}/chat/completions")
        payload = session.post.call_args.kwargs["json"]
        self.assertEqual(payload["model"], bot.MODEL_NAME)
        self.assertNotIn("max_tokens", payload)
        self.assertIs(payload["stream"], True)
        self.assertEqual(payload["temperature"], 0.7)
        self.assertEqual(payload["messages"][1:], messages)

    async def test_max_tokens_is_sent_only_when_configured(self):
        _, session = self.response(data={"choices": [{"message": {"content": "answer"}}]})
        with (
            patch.object(bot, "get_http_session", AsyncMock(return_value=session)),
            patch.object(bot, "MAX_TOKENS", 4096),
        ):
            await bot.query_llm([])
        self.assertEqual(session.post.call_args.kwargs["json"]["max_tokens"], 4096)

    async def test_blank_system_prompt_and_unset_temperature_are_omitted(self):
        _, session = self.response(data={"choices": [{"message": {"content": "answer"}}]})
        messages = [{"role": "user", "content": "hi"}]
        with (
            patch.object(bot, "get_http_session", AsyncMock(return_value=session)),
            patch.object(bot, "SYSTEM_PROMPT", "   "),
            patch.object(bot, "TEMPERATURE", None),
            patch.object(bot, "API_BASE_URL", "http://user:secret@llm:8080/v1"),
            self.assertLogs(bot.log, "INFO") as logs,
        ):
            await bot.query_llm(messages)
        payload = session.post.call_args.kwargs["json"]
        self.assertEqual(payload["messages"], messages)
        self.assertNotIn("temperature", payload)
        self.assertFalse(any("secret" in line for line in logs.output))
        self.assertTrue(any("http://***@llm:8080/v1/chat/completions" in line for line in logs.output))

        # Explicit 0.0 temperature must still be sent (not treated as falsy).
        _, zero_session = self.response(data={"choices": [{"message": {"content": "answer"}}]})
        with (
            patch.object(bot, "get_http_session", AsyncMock(return_value=zero_session)),
            patch.object(bot, "TEMPERATURE", 0.0),
        ):
            await bot.query_llm(messages)
        self.assertEqual(zero_session.post.call_args.kwargs["json"]["temperature"], 0.0)

    async def test_final_answer_is_limited_after_reasoning_is_removed(self):
        # Reasoning far beyond the limit doesn't count; only the answer does.
        reply = "<think>" + "x" * 50 + "</think>short answer"
        _, session = self.response(data={"choices": [{"message": {"content": reply}}]})
        with (
            patch.object(bot, "get_http_session", AsyncMock(return_value=session)),
            patch.object(bot, "MAX_RESPONSE_CHARS", 12),
        ):
            self.assertEqual(await bot.query_llm([]), "short answer")

        _, session = self.response(
            data={"choices": [{"message": {"content": "one two three four"}}]}
        )
        with (
            patch.object(bot, "get_http_session", AsyncMock(return_value=session)),
            patch.object(bot, "MAX_RESPONSE_CHARS", 12),
        ):
            self.assertEqual(await bot.query_llm([]), "one two…")

    async def test_non_200_response(self):
        _, session = self.response(status=503, text="backend unavailable")
        with patch.object(bot, "get_http_session", AsyncMock(return_value=session)):
            result = await bot.query_llm([])
        self.assertEqual(result, bot.MSG_API_ERROR)
        self.assertNotIn("503", result)
        self.assertNotIn("backend unavailable", result)

        # Oversized non-200 error bodies are read boundedly instead of buffered in full.
        tail = Mock(side_effect=AssertionError("should stop reading after error preview limit"))
        reader = FakeStreamReader(chunks=[b"e" * (bot.API_ERROR_BODY_LIMIT + 50)])
        original_read = reader.read

        async def guarded_read(n=-1):
            if not reader._chunks:
                tail()
            return await original_read(n)

        reader.read = guarded_read
        oversized_resp = SimpleNamespace(status=502, content_type="text/html", content=reader)
        oversized_session = SimpleNamespace(
            post=Mock(return_value=AsyncContextManager(oversized_resp))
        )
        with patch.object(bot, "get_http_session", AsyncMock(return_value=oversized_session)):
            result = await bot.query_llm([])
        self.assertEqual(result, bot.MSG_API_ERROR)
        tail.assert_not_called()

    async def test_unexpected_response_shapes(self):
        for data in ({}, {"choices": []}, {"choices": [None]}):
            with self.subTest(data=data):
                _, session = self.response(data=data)
                with patch.object(bot, "get_http_session", AsyncMock(return_value=session)):
                    result = await bot.query_llm([])
                self.assertIn("unexpected response", result)

    async def test_non_streamed_invalid_json_and_oversized_body(self):
        for raw in (b"<html>oops</html>", b"\xff\xfe"):
            with self.subTest(raw=raw):
                _, session = self.response(raw=raw)
                with patch.object(bot, "get_http_session", AsyncMock(return_value=session)):
                    result = await bot.query_llm([])
                self.assertEqual(result, bot.MSG_API_UNEXPECTED)

        _, session = self.response(raw=b"x" * 64)
        with (
            patch.object(bot, "API_MAX_STREAM_BYTES", 32),
            patch.object(bot, "get_http_session", AsyncMock(return_value=session)),
        ):
            self.assertEqual(await bot.query_llm([]), bot.MSG_API_ERROR)

    async def test_empty_blank_and_non_text_replies(self):
        for reply in (None, "", "   "):
            with self.subTest(reply=reply):
                data = {"choices": [{"message": {"content": reply}}]}
                _, session = self.response(data=data)
                with patch.object(bot, "get_http_session", AsyncMock(return_value=session)):
                    result = await bot.query_llm([])
                self.assertIn("empty response", result)

    async def test_connector_and_unexpected_errors(self):
        connection_key = SimpleNamespace(host="llm", port=80, ssl=False)
        connector_error = aiohttp.ClientConnectorError(connection_key, OSError("offline"))
        with patch.object(bot, "get_http_session", AsyncMock(side_effect=connector_error)):
            result = await bot.query_llm([])
        self.assertEqual(result, bot.MSG_API_UNREACHABLE)
        self.assertNotIn(bot.API_BASE_URL, result)
        self.assertNotIn("llm:80", result)

        with patch.object(bot, "get_http_session", AsyncMock(side_effect=RuntimeError("boom"))):
            result = await bot.query_llm([])
        self.assertEqual(result, bot.MSG_API_FAILED)
        self.assertNotIn("RuntimeError", result)
        self.assertNotIn("boom", result)

    async def test_reasoning_is_stripped_and_reasoning_only_is_empty(self):
        cases = {
            "<think>plan</think>\n\nanswer": "answer",
            "<think>only thinking, cut off by max_tokens": bot.MSG_API_EMPTY,
        }
        for reply, expected in cases.items():
            with self.subTest(reply=reply):
                data = {"choices": [{"message": {"content": reply}}]}
                _, session = self.response(data=data)
                with patch.object(bot, "get_http_session", AsyncMock(return_value=session)):
                    result = await bot.query_llm([])
                self.assertEqual(result, expected)

    async def test_timeouts_report_a_timeout(self):
        for error in (asyncio.TimeoutError(), aiohttp.ServerTimeoutError("read timed out")):
            with self.subTest(error=error):
                _, session = self.response()
                session.post.side_effect = error
                with patch.object(bot, "get_http_session", AsyncMock(return_value=session)):
                    result = await bot.query_llm([])
                self.assertEqual(result, bot.MSG_API_TIMEOUT)


def sse(*events):
    """Encode stream events as the raw lines aiohttp yields, blank line after each."""
    lines = []
    for event in events:
        body = event if isinstance(event, bytes) else json.dumps(event).encode()
        lines += [b"data: " + body + b"\n", b"\n"]
    return lines


def delta(content):
    return {"choices": [{"index": 0, "delta": {"content": content}}]}


class StreamingQueryLlmTests(unittest.IsolatedAsyncioTestCase):
    """Server-sent-event replies, the normal path now that requests stream."""

    async def query(self, lines, error=None):
        response = SimpleNamespace(
            status=200,
            content_type="text/event-stream",
            content=FakeStreamReader(lines=lines, error=error),
        )
        session = SimpleNamespace(post=Mock(return_value=AsyncContextManager(response)))
        with patch.object(bot, "get_http_session", AsyncMock(return_value=session)):
            return await bot.query_llm([])

    async def test_deltas_are_joined_and_non_content_events_ignored(self):
        crlf = [line.replace(b"\n", b"\r\n") for line in sse(delta("Hel"))]
        lines = [b": keep-alive\n", b"event: message\n"] + sse(
            {"error": None, "choices": [{"index": 0, "delta": {"role": "assistant"}}]},
            {"choices": [{"index": 0, "delta": {"reasoning_content": "hmm"}}]},
        ) + crlf + sse(
            delta(None),
            {"choices": [{"index": 0, "delta": {"content": "lo"}, "finish_reason": None}]},
            {"choices": [{"index": 0, "finish_reason": "stop"}]},
            {"choices": [], "usage": {"completion_tokens": 3}},
            {"timings": {}},
            b"[DONE]",
        ) + sse(delta(" after done"))
        with self.assertLogs(bot.log, "INFO") as logs:
            self.assertEqual(await self.query(lines), "Hello")
        self.assertTrue(any("finish_reason=stop" in line for line in logs.output))

    async def test_stream_without_done_marker_still_counts_with_finish_reason(self):
        lines = sse({"choices": [{"index": 0, "delta": {"content": "answer"}, "finish_reason": "stop"}]})
        self.assertEqual(await self.query(lines), "answer")

    async def test_truncated_stream_without_done_or_finish_reason_discards_partial_text(self):
        for lines in (sse(delta("partial")), []):
            with self.subTest(lines=lines):
                self.assertEqual(await self.query(lines), bot.MSG_API_ERROR)

    async def test_reasoning_split_across_chunks_is_stripped_then_truncated(self):
        chunks = ["<thi", "nk>long plan", "</thi", "nk>one two", " three four"]
        with patch.object(bot, "MAX_RESPONSE_CHARS", 12):
            result = await self.query(sse(*map(delta, chunks), b"[DONE]"))
        self.assertEqual(result, "one two…")

    async def test_stream_without_answer_text_is_empty(self):
        cases = [
            sse(b"[DONE]"),
            sse({"choices": [{"index": 0, "delta": {"reasoning_content": "x"}, "finish_reason": "length"}]}),
            sse(delta("<think>cut off by max_tokens"), b"[DONE]"),
        ]
        for lines in cases:
            with self.subTest(lines=lines):
                self.assertEqual(await self.query(lines), bot.MSG_API_EMPTY)

    async def test_error_events_report_an_api_error(self):
        cases = [
            sse(delta("partial")) + [b'error: {"code": 500, "message": "boom"}\n'],
            sse(delta("partial"), {"error": {"message": "boom"}}),
            sse(delta("partial")) + [b"event: error\n", b'data: {"message": "boom"}\n', b"\n"],
            sse(delta("partial")) + [b"event: error\n", b"\n"],
        ]
        for lines in cases:
            with self.subTest(lines=lines):
                result = await self.query(lines)
                self.assertEqual(result, bot.MSG_API_ERROR)
                self.assertNotIn("boom", result)

    async def test_malformed_chunks_report_an_unexpected_response(self):
        for body in (b"{not json", b"\xff", b"5", b'"error"', b"[1]", b'{"choices": [null]}',
                     b'{"choices": {"a": 1}}', b'{"choices": [{"delta": "x"}]}'):
            with self.subTest(body=body):
                result = await self.query(sse(delta("partial"), body))
                self.assertEqual(result, bot.MSG_API_UNEXPECTED)

    async def test_stream_line_and_total_byte_limits_abort_runaway_streams(self):
        long_line = b"data: " + b"x" * 100 + b"\n"
        with patch.object(bot, "API_MAX_STREAM_LINE_BYTES", 50):
            self.assertEqual(await self.query([long_line]), bot.MSG_API_UNEXPECTED)

        repeated = sse(delta("a"), delta("b"), delta("c"), b"[DONE]")
        with patch.object(bot, "API_MAX_STREAM_BYTES", 80):
            self.assertEqual(await self.query(repeated), bot.MSG_API_ERROR)

    async def test_failures_mid_stream_discard_partial_text(self):
        cases = {
            aiohttp.SocketTimeoutError("Timeout on reading data from socket"): bot.MSG_API_TIMEOUT,
            aiohttp.ClientPayloadError("Response payload is not completed"): bot.MSG_API_FAILED,
        }
        for error, expected in cases.items():
            with self.subTest(error=error):
                self.assertEqual(await self.query(sse(delta("partial")), error), expected)


class StreamingIdleTimeoutTests(unittest.IsolatedAsyncioTestCase):
    """aiohttp's real timeouts against a local server that streams slowly."""

    IDLE = 0.3

    async def asyncSetUp(self):
        self.stall_at = None
        self.release = asyncio.Event()
        app = web.Application()
        app.router.add_post("/v1/chat/completions", self.chat_completions)
        self.server = TestServer(app)
        await self.server.start_server()
        bot._http_session = None
        for name, value in (
            ("API_BASE_URL", str(self.server.make_url("/v1"))),
            ("API_IDLE_TIMEOUT_SECONDS", self.IDLE),
        ):
            patcher = patch.object(bot, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def asyncTearDown(self):
        self.release.set()
        await bot._close_http_session()
        bot._http_session = None
        await self.server.close()

    async def chat_completions(self, request):
        """Send 20 tokens 30ms apart (twice the idle timeout overall)."""
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        for i in range(20):
            if i == self.stall_at:
                await self.release.wait()  # Go silent until the test ends.
                return response
            await asyncio.sleep(0.03)
            await response.write(b'data: {"choices": [{"delta": {"content": "x"}}]}\n\n')
        await response.write(b"data: [DONE]\n\n")
        return response

    async def test_steady_stream_longer_than_idle_timeout_completes(self):
        started = asyncio.get_running_loop().time()
        self.assertEqual(await bot.query_llm([]), "x" * 20)
        self.assertGreater(asyncio.get_running_loop().time() - started, self.IDLE)

    async def test_silent_server_times_out(self):
        for stall_at in (0, 5):  # Before any token, and mid-answer.
            with self.subTest(stall_at=stall_at):
                self.stall_at = stall_at
                self.assertEqual(await bot.query_llm([]), bot.MSG_API_TIMEOUT)

    async def test_real_stream_reader_enforces_line_limit(self):
        # Exercises aiohttp's real StreamReader.readline(max_line_length=...) path.
        with patch.object(bot, "API_MAX_STREAM_LINE_BYTES", 10):
            self.assertEqual(await bot.query_llm([]), bot.MSG_API_UNEXPECTED)


class MessageUtilityTests(unittest.TestCase):
    def setUp(self):
        bot._last_request.clear()

    def test_clean_message_content_resolves_all_mentions(self):
        bot_user = SimpleNamespace(id=1, name="Bot")
        displayed_user = SimpleNamespace(id=2, name="fallback", display_name="Alice")
        fallback_user = SimpleNamespace(id=3, name="Bob")
        role = SimpleNamespace(id=4, name="Admins")
        channel = SimpleNamespace(id=5, name="general")
        message = FakeMessage(
            " <@1> <@!1> hi <@2> <@!3> <@&4> <#5> ",
            fallback_user,
            mentions=[bot_user, displayed_user, fallback_user],
            role_mentions=[role],
            channel_mentions=[channel],
        )
        self.assertEqual(
            bot.clean_message_content(message, bot_user),
            "hi Alice Bob @Admins #general",
        )

    def test_strip_reasoning(self):
        cases = {
            "plain answer": "plain answer",
            "<think>a\nb</think>\nanswer": "answer",
            "<think>a</think>one <think>b</think>two": "one two",
            "<think>code `x`</think>answer": "answer",
            # The chat template opened the block, so only the first close strips reasoning.
            "reasoning here\n</think>\n\nanswer": "answer",
            "reasoning\n</think>\nUse </think> to close.": "Use </think> to close.",
            "<think>plan</think>Use </think> to close.": "Use </think> to close.",
            # Tags inside code spans or blocks are literal prose, not reasoning.
            "Use `<think>` and `</think>` tags.": "Use `<think>` and `</think>` tags.",
            # Generation stopped mid-thought: nothing after <think> is an answer.
            "intro <think>unfinished": "intro",
            "<think>unfinished": "",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(bot.strip_reasoning(text), expected)

    def test_truncate_response(self):
        cases = [
            ("fits", 10, "fits"),
            ("one two three", 10, "one two…"),
            ("one\ntwo three", 10, "one\ntwo…"),
            # No usable word boundary: hard cut, without bisecting a <@id> mention.
            ("abcdefghijkl", 5, "abcd…"),
            ("a bcdefghijkl", 6, "a bcd…"),
            ("hi <@1234567890>", 10, "hi…"),
            ("<@123>abcdefghijklm", 12, "<@123>abcde…"),
            ("abc", 1, "…"),
        ]
        for text, limit, expected in cases:
            with self.subTest(text=text, limit=limit):
                result = bot.truncate_response(text, limit)
                self.assertEqual(result, expected)
                self.assertLessEqual(len(result), limit)

    def test_mention_participants(self):
        participants = {11: "Alice", 12: "Alice B", 13: "Bob", 14: "Al", 15: "Sam", 16: "Sam"}
        cases = [
            ("no names here", "no names here", []),
            # Plain and @-prefixed names; the longest name wins; order of first use.
            ("Alice and @Bob should talk to Alice B.",
             "<@11> and <@13> should talk to <@12>.", [11, 13, 12]),
            ("Thanks Alice! Alice, hi", "Thanks <@11>! <@11>, hi", [11]),
            # Code spans, closed blocks, and truncated unclosed blocks are untouched.
            ("see `Bob` and\n```\nBob()\n```", "see `Bob` and\n```\nBob()\n```", []),
            ("hi Alice\n```python\nBob = 1", "hi <@11>\n```python\nBob = 1", [11]),
            # E-mail addresses and URLs (including query params/subdomains) are not names.
            (
                "alice@Alice http://x.com/Bob https://sub.Alice.com?user=Bob#Alice",
                "alice@Alice http://x.com/Bob https://sub.Alice.com?user=Bob#Alice",
                [],
            ),
            # Whole words only, case-sensitive; short and ambiguous names skipped.
            ("Bobby bob Al Sam", "Bobby bob Al Sam", []),
        ]
        for text, expected, ids in cases:
            with self.subTest(text=text):
                self.assertEqual(bot.mention_participants(text, participants), (expected, ids))
        self.assertEqual(bot.mention_participants("Al", {14: "Al"}), ("Al", []))
        self.assertEqual(bot.mention_participants("x", {}), ("x", []))
        # Respect Discord's allowed_mentions.users cap.
        with patch.object(bot, "DISCORD_MAX_ALLOWED_MENTIONS", 2):
            self.assertEqual(
                bot.mention_participants("Alice Bob Alice B Alice", participants),
                ("<@11> <@13> Alice B <@11>", [11, 13]),
            )

    def test_get_trigger(self):
        bot_user = SimpleNamespace(id=1, name="Bot")
        alice = SimpleNamespace(id=2, name="Alice")
        guild = SimpleNamespace(id=10)

        def reply_to(author):
            resolved = SimpleNamespace(author=author) if author else SimpleNamespace()
            return SimpleNamespace(resolved=resolved)

        cases = [
            (FakeMessage("<@1> hi", alice, mentions=[bot_user], guild=guild), "mention"),
            # Replies to the bot are always "reply", even with the reply ping on.
            (FakeMessage("hi", alice, mentions=[bot_user], guild=guild,
                         reference=reply_to(bot_user)), "reply"),
            (FakeMessage("hi", alice, guild=guild, reference=reply_to(bot_user)), "reply"),
            (FakeMessage("hi", alice), "dm"),
            (FakeMessage("hi", alice, guild=guild), None),
            (FakeMessage("hi", alice, guild=guild, reference=reply_to(alice)), None),
            # Deleted replied-to message (no author) or one Discord didn't include.
            (FakeMessage("hi", alice, guild=guild, reference=reply_to(None)), None),
            (FakeMessage("hi", alice, guild=guild,
                         reference=SimpleNamespace(resolved=None)), None),
        ]
        for message, expected in cases:
            with self.subTest(content=message.content, expected=expected):
                self.assertEqual(bot.get_trigger(message, bot_user), expected)

    def test_split_short_newline_space_hard_limit_and_whitespace(self):
        self.assertEqual(bot.split_discord_message("short", 10), ["short"])
        self.assertEqual(bot.split_discord_message("123456\n7890", 10), ["123456", "7890"])
        self.assertEqual(bot.split_discord_message("1234567890\nabc", 10), ["1234567890", "abc"])
        self.assertEqual(bot.split_discord_message("1234567890\n", 10), ["1234567890"])
        # Preserve leading indentation after a newline split.
        self.assertEqual(bot.split_discord_message("123456\n    code", 10), ["123456", "    code"])
        self.assertEqual(bot.split_discord_message("123456 7890", 10), ["123456", "7890"])
        self.assertEqual(bot.split_discord_message("1234567890 abc", 10), ["1234567890", "abc"])
        self.assertEqual(bot.split_discord_message("12345678901", 10), ["1234567890", "1"])
        # Avoid bisecting a <@id> mention on hard splits, while still making progress if at index 0.
        self.assertEqual(
            bot.split_discord_message("aaaaaaaa<@1234567890>", 15),
            ["aaaaaaaa", "<@1234567890>"],
        )
        self.assertEqual(
            bot.split_discord_message("<@12345678901>", 10),
            ["<@12345678", "901>"],
        )
        self.assertEqual(bot.split_discord_message("          x", 10), ["x"])
        self.assertEqual(bot.split_discord_message("1234567890 ", 10), ["1234567890"])

    def test_cooldown_disabled_blocked_expired_and_stale_cleanup(self):
        with patch.object(bot, "USER_COOLDOWN_SECONDS", 0):
            self.assertIsNone(bot.record_user_request(1, 1.0))
            self.assertEqual(bot._last_request, {})

        with patch.object(bot, "USER_COOLDOWN_SECONDS", 5):
            bot._last_request.update({2: 1.0, 3: 9.0})
            self.assertIsNone(bot.record_user_request(1, 10.0))
            self.assertNotIn(2, bot._last_request)
            self.assertEqual(bot.record_user_request(1, 12.0), 3.0)
            self.assertIsNone(bot.record_user_request(1, 15.0))
            self.assertEqual(bot._last_request[1], 15.0)


class ContextTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_shot_and_empty_prompt(self):
        bot_user = SimpleNamespace(id=1, name="Bot")
        author = SimpleNamespace(id=2, name="Alice")
        message = FakeMessage("<@1> hello", author, mentions=[bot_user])
        self.assertEqual(
            await bot.build_context_messages(message, bot_user, 1),
            ([{"role": "user", "content": "Alice: hello"}], {2: "Alice"}),
        )
        message.content = "<@1>"
        self.assertEqual(await bot.build_context_messages(message, bot_user, 1), ([], {}))
        # Passing a pre-cleaned prompt avoids re-cleaning the triggering message.
        with patch.object(bot, "clean_message_content", side_effect=AssertionError("should not clean")):
            self.assertEqual(
                await bot.build_context_messages(message, bot_user, 1, prompt="precleaned"),
                ([{"role": "user", "content": "Alice: precleaned"}], {2: "Alice"}),
            )

    async def test_history_is_oldest_first_and_skips_empty_messages(self):
        bot_user = SimpleNamespace(id=1, name="Bot")
        alice = SimpleNamespace(id=2, name="fallback", display_name="Alice")
        bob = SimpleNamespace(id=3, name="Bob")
        oldest = FakeMessage("old", alice)
        assistant = FakeMessage("answer", bot_user)
        empty = FakeMessage("   ", bob)
        channel = FakeChannel([empty, assistant, oldest])
        trigger = FakeMessage("<@1> now", bob, mentions=[bot_user], channel=channel)
        self.assertEqual(
            await bot.build_context_messages(trigger, bot_user, 4),
            (
                [
                    {"role": "user", "content": "Alice: old"},
                    {"role": "assistant", "content": "answer"},
                    {"role": "user", "content": "Bob: now"},
                ],
                {2: "Alice", 3: "Bob"},
            ),
        )

    async def test_history_alternates_roles_and_skips_status_replies(self):
        bot_user = SimpleNamespace(id=1, name="Bot")
        alice = SimpleNamespace(id=2, name="Alice")
        bob = SimpleNamespace(id=3, name="Bob")
        carol = SimpleNamespace(id=4, name="Carol")
        dave = SimpleNamespace(id=5, name="Dave")
        helper_bot = SimpleNamespace(id=6, name="Helper", bot=True)
        erin = SimpleNamespace(id=7, name="Erin")
        history = [  # oldest-first here; FakeChannel yields newest-first
            # Dropped as a leading assistant turn, so Erin isn't a participant.
            FakeMessage("stale answer <@7>", bot_user, mentions=[erin]),
            FakeMessage("hi <@4> and <@6>", alice, mentions=[carol, helper_bot]),
            FakeMessage("hey", bob),
            FakeMessage("part one for <@5>", bot_user, mentions=[dave]),
            FakeMessage(bot.MSG_API_ERROR, bot_user),
            FakeMessage("part two", bot_user),
            FakeMessage(bot.MSG_BUSY, bot_user),
            FakeMessage("more", alice),
        ]
        channel = FakeChannel(list(reversed(history)))
        trigger = FakeMessage("<@1> go", bob, mentions=[bot_user], channel=channel)
        messages, participants = await bot.build_context_messages(
            trigger, bot_user, len(history) + 1
        )
        self.assertEqual(
            messages,
            [
                {"role": "user", "content": "Alice: hi Carol and Helper\nBob: hey"},
                {"role": "assistant", "content": "part one for Dave\npart two"},
                {"role": "user", "content": "Alice: more\nBob: go"},
            ],
        )
        # Other bots are never participants, so the reply can't ping them.
        self.assertEqual(participants, {2: "Alice", 4: "Carol", 3: "Bob", 5: "Dave"})

    async def test_history_http_error_degrades_to_trigger(self):
        error = discord.HTTPException(RawResponse(), "history failed")
        bot_user = SimpleNamespace(id=1, name="Bot")
        author = SimpleNamespace(id=2, name="Alice")
        channel = FakeChannel(history_error=error)
        trigger = FakeMessage("<@1> hello", author, mentions=[bot_user], channel=channel)
        self.assertEqual(
            await bot.build_context_messages(trigger, bot_user, 3),
            ([{"role": "user", "content": "Alice: hello"}], {2: "Alice"}),
        )


class MembershipTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        bot._membership_cache.clear()

    def tearDown(self):
        bot._membership_cache.clear()

    def make_client(self, guilds):
        return SimpleNamespace(get_guild=lambda guild_id: guilds.get(guild_id))

    def guild(self, members=(), error=None):
        async def fetch_member(user_id):
            if error is not None:
                raise error
            if user_id not in members:
                raise discord.NotFound(RawResponse(), "Unknown Member")
            return SimpleNamespace(id=user_id)

        return SimpleNamespace(fetch_member=AsyncMock(side_effect=fetch_member))

    async def test_member_of_any_allowed_guild_is_accepted_and_cached(self):
        other, home = self.guild(), self.guild(members={2})
        # Guild 12 is allowed but the bot isn't in it.
        client = self.make_client({10: other, 11: home})
        with patch.object(bot, "allowed_guilds", {10, 11, 12}):
            self.assertTrue(await bot.is_allowed_guild_member(client, 2))
            self.assertTrue(await bot.is_allowed_guild_member(client, 2))
        home.fetch_member.assert_awaited_once_with(2)

    async def test_non_member_is_rejected_cached_and_expires(self):
        home = self.guild()
        client = self.make_client({10: home})
        with (
            patch.object(bot, "allowed_guilds", {10}),
            patch.object(bot.time, "monotonic", return_value=100.0) as clock,
        ):
            self.assertFalse(await bot.is_allowed_guild_member(client, 2))
            self.assertFalse(await bot.is_allowed_guild_member(client, 2))
            self.assertEqual(home.fetch_member.await_count, 1)
            clock.return_value = 100.0 + bot.MEMBERSHIP_CACHE_SECONDS
            self.assertFalse(await bot.is_allowed_guild_member(client, 2))
            self.assertEqual(home.fetch_member.await_count, 2)

    async def test_lookup_errors_fail_closed_without_caching(self):
        error = discord.HTTPException(RawResponse(), "rate limited")
        failing, home = self.guild(error=error), self.guild(members={2})
        with patch.object(bot, "allowed_guilds", {10}):
            client = self.make_client({10: failing})
            self.assertFalse(await bot.is_allowed_guild_member(client, 2))
            self.assertNotIn(2, bot._membership_cache)
        # An unavailable guild or no loaded guilds must also fail closed without caching.
        unavailable = SimpleNamespace(unavailable=True, fetch_member=AsyncMock())
        with patch.object(bot, "allowed_guilds", {10}):
            self.assertFalse(await bot.is_allowed_guild_member(self.make_client({10: unavailable}), 2))
            self.assertNotIn(2, bot._membership_cache)
            self.assertFalse(await bot.is_allowed_guild_member(self.make_client({}), 2))
            self.assertNotIn(2, bot._membership_cache)
        # A failure in one guild doesn't block membership found in another.
        with patch.object(bot, "allowed_guilds", {10, 11}):
            client = self.make_client({10: failing, 11: home})
            self.assertTrue(await bot.is_allowed_guild_member(client, 2))

    async def test_concurrent_lookups_coalesce_and_cache_is_bounded(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def slow_fetch(user_id):
            started.set()
            await release.wait()
            return SimpleNamespace(id=user_id)

        home = SimpleNamespace(fetch_member=AsyncMock(side_effect=slow_fetch))
        client = self.make_client({10: home})
        with patch.object(bot, "allowed_guilds", {10}):
            first = asyncio.create_task(bot.is_allowed_guild_member(client, 2))
            await asyncio.wait_for(started.wait(), 1)
            second = asyncio.create_task(bot.is_allowed_guild_member(client, 2))
            await asyncio.sleep(0)
            release.set()
            self.assertEqual(await asyncio.gather(first, second), [True, True])
        home.fetch_member.assert_awaited_once_with(2)

        # Cache evicts oldest entries once MEMBERSHIP_CACHE_MAX_SIZE is reached.
        bot._membership_cache.clear()
        fast_home = self.guild(members={10, 20, 30})
        fast_client = self.make_client({10: fast_home})
        with (
            patch.object(bot, "allowed_guilds", {10}),
            patch.object(bot, "MEMBERSHIP_CACHE_MAX_SIZE", 2),
        ):
            for uid in (10, 20, 30):
                self.assertTrue(await bot.is_allowed_guild_member(fast_client, uid))
        self.assertEqual(list(bot._membership_cache), [20, 30])


class ClientEventTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        bot._last_request.clear()
        bot._last_busy_reply.clear()
        bot._active_users.clear()
        bot._membership_cache.clear()

    def tearDown(self):
        self.assertEqual(bot._active_users, set())

    def make_client(self, user=None):
        client = bot.create_bot()
        client._connection.user = user
        return client

    async def test_mentions_are_disabled_for_every_fresh_client(self):
        for _ in range(2):
            client = self.make_client()
            self.assertEqual(client.allowed_mentions.to_dict(), {"parse": []})
            self.assertFalse(client.allowed_mentions.replied_user)

    async def test_other_bots_and_webhooks_cannot_trigger_requests(self):
        user = SimpleNamespace(id=1, name="Bot")
        client = self.make_client(user)
        with patch.object(bot, "query_llm", AsyncMock()) as query:
            for is_bot, webhook_id in ((True, None), (True, 123), (False, 123)):
                author = SimpleNamespace(id=2, name="Other", bot=is_bot)
                message = FakeMessage(
                    "<@1> hello", author, mentions=[user], webhook_id=webhook_id
                )
                await client.on_message(message)
                message.reply.assert_not_awaited()
                message.add_reaction.assert_not_awaited()
            query.assert_not_awaited()
        self.assertEqual(bot._last_request, {})

    async def test_lifecycle_events_and_ready_branches(self):
        user = SimpleNamespace(id=1, name="Bot")
        client = self.make_client(user)
        with patch.object(bot, "allowed_guilds", {10}):
            await client.on_ready()
        with patch.object(bot, "allowed_guilds", set()):
            await client.on_ready()
        client._connection.user = None
        await client.on_ready()
        await client.on_disconnect()
        await client.on_resumed()

    async def test_disconnect_burst_requests_one_fresh_gateway_session(self):
        recycle_requested = asyncio.Event()
        client = bot.create_bot(recycle_requested)
        client.close = AsyncMock()

        # The first timestamp ages out. The next five all fit in the window and
        # trigger a recycle; further disconnect events must not close it twice.
        with patch.object(bot.time, "monotonic", side_effect=[0, 61, 62, 63, 64, 65, 66]):
            for _ in range(7):
                await client.on_disconnect()

        self.assertTrue(recycle_requested.is_set())
        client.close.assert_awaited_once()

    async def test_on_message_ignores_unusable_messages(self):
        user = SimpleNamespace(id=1, name="Bot")
        author = SimpleNamespace(id=2, name="Alice")
        client = self.make_client(None)
        message = FakeMessage("hello", author)
        await client.on_message(message)

        client._connection.user = user
        self_message = FakeMessage("<@1> hello", user, mentions=[user])
        await client.on_message(self_message)
        unmentioned = FakeMessage("hello", author, guild=SimpleNamespace(id=10))
        await client.on_message(unmentioned)
        for ignored in (message, self_message, unmentioned):
            ignored.reply.assert_not_awaited()
            ignored.channel.send.assert_not_awaited()

    async def test_on_message_answers_replies_and_dms_but_not_system_messages(self):
        user = SimpleNamespace(id=1, name="Bot")
        author = SimpleNamespace(id=2, name="Alice")
        guild = SimpleNamespace(id=10)
        reply_ref = SimpleNamespace(resolved=SimpleNamespace(author=user))
        client = self.make_client(user)
        with (
            patch.object(bot, "allowed_guilds", set()),
            patch.object(bot, "USER_COOLDOWN_SECONDS", 0),
            patch.object(bot, "MAX_CONTEXT_MESSAGES", 1),
            patch.object(bot, "query_llm", AsyncMock(return_value="answer")) as query,
        ):
            reply = FakeMessage("and then?", author, guild=guild, reference=reply_ref)
            await client.on_message(reply)
            dm = FakeMessage("hello", author)
            await client.on_message(dm)
            self.assertEqual(query.await_count, 2)
            reply.channel.send.assert_awaited_once()
            dm.channel.send.assert_awaited_once()

            # A pin notice references the pinned bot message but isn't a request.
            pin = FakeMessage("", author, guild=guild, reference=reply_ref, system=True)
            await client.on_message(pin)
            # Text-less replies (with or without reply ping) and DMs get no usage hint.
            empty_reply = FakeMessage("", author, guild=guild, reference=reply_ref)
            await client.on_message(empty_reply)
            empty_ping_reply = FakeMessage(
                "", author, mentions=[user], guild=guild, reference=reply_ref
            )
            await client.on_message(empty_ping_reply)
            empty_dm = FakeMessage("", author)
            await client.on_message(empty_dm)
            self.assertEqual(query.await_count, 2)
            for message in (pin, empty_reply, empty_ping_reply, empty_dm):
                message.reply.assert_not_awaited()
                message.channel.send.assert_not_awaited()

        with (
            patch.object(bot, "allowed_guilds", {10}),
            patch.object(bot, "USER_COOLDOWN_SECONDS", 0),
            patch.object(bot, "MAX_CONTEXT_MESSAGES", 1),
            patch.object(bot, "query_llm", AsyncMock(return_value="answer")) as query,
            patch.object(bot, "is_allowed_guild_member", AsyncMock(return_value=False)) as member,
        ):
            outsider_dm = FakeMessage("hello", author)
            await client.on_message(outsider_dm)
            member.assert_awaited_once_with(client, author.id)
            outsider_dm.reply.assert_not_awaited()
            outsider_dm.channel.send.assert_not_awaited()

            member.return_value = True
            member_dm = FakeMessage("hello", author)
            await client.on_message(member_dm)
            query.assert_awaited_once()
            member_dm.channel.send.assert_awaited_once()

    async def test_on_message_enforces_guild_allowlist_and_rejects_empty_prompt(self):
        user = SimpleNamespace(id=1, name="Bot")
        author = SimpleNamespace(id=2, name="Alice")
        client = self.make_client(user)

        with patch.object(bot, "allowed_guilds", {10}):
            wrong_guild = FakeMessage(
                "<@1> hello", author, mentions=[user], guild=SimpleNamespace(id=11)
            )
            await client.on_message(wrong_guild)
            dm = FakeMessage("<@1> hello", author, mentions=[user])
            await client.on_message(dm)
            wrong_guild.reply.assert_not_awaited()
            dm.reply.assert_not_awaited()

        with patch.object(bot, "allowed_guilds", set()), patch.object(
            bot, "USER_COOLDOWN_SECONDS", 5
        ):
            empty = FakeMessage("<@1>", author, mentions=[user])
            await client.on_message(empty)
            empty.reply.assert_awaited_once_with(bot.MSG_EMPTY_PROMPT)
            # Repeated bare mentions inside the cooldown get no further hints.
            repeat = FakeMessage("<@1>", author, mentions=[user])
            await client.on_message(repeat)
            repeat.reply.assert_not_awaited()

        with patch.object(bot, "allowed_guilds", set()), patch.object(
            bot, "USER_COOLDOWN_SECONDS", 0
        ):
            forbidden = FakeMessage("<@1>", author, mentions=[user])
            forbidden.reply.side_effect = discord.Forbidden(RawResponse(), "denied")
            await client.on_message(forbidden)
            forbidden.reply.assert_awaited_once()

    async def test_on_message_cooldown_reacts_and_ignores_reaction_failure(self):
        user = SimpleNamespace(id=1, name="Bot")
        author = SimpleNamespace(id=2, name="Alice")
        client = self.make_client(user)

        for error in (None, discord.HTTPException(RawResponse(), "reaction failed")):
            with self.subTest(error=error), patch.object(
                bot, "record_user_request", return_value=2.0
            ):
                message = FakeMessage("<@1> hello", author, mentions=[user])
                message.add_reaction.side_effect = error
                await client.on_message(message)
                message.add_reaction.assert_awaited_once_with("🕒")
                message.reply.assert_not_awaited()

    async def test_on_message_queries_and_sends_all_chunks(self):
        user = SimpleNamespace(id=1, name="Bot")
        author = SimpleNamespace(id=2, name="Alice")
        guild = SimpleNamespace(id=10)
        channel = FakeChannel()
        message = FakeMessage(
            "<@1> hello", author, mentions=[user], channel=channel, guild=guild
        )
        client = self.make_client(user)
        context = [{"role": "user", "content": "hello"}]
        participants = {2: "Alice", 3: "Bob"}
        with (
            patch.object(bot, "allowed_guilds", {10}),
            patch.object(bot, "record_user_request", return_value=None),
            patch.object(
                bot, "build_context_messages", AsyncMock(return_value=(context, participants))
            ) as build,
            patch.object(bot, "query_llm", AsyncMock(return_value="Hi Bob\nsecond")) as query,
            patch.object(
                bot, "split_discord_message", side_effect=lambda text: text.split("\n")
            ) as split,
        ):
            await client.on_message(message)
        build.assert_awaited_once_with(message, user, bot.MAX_CONTEXT_MESSAGES, prompt="hello")
        query.assert_awaited_once_with(context)
        split.assert_called_once_with("Hi <@3>\nsecond")
        message.to_reference.assert_called_once_with(fail_if_not_exists=False)
        message.reply.assert_not_awaited()
        first, second = channel.send.await_args_list
        self.assertEqual(first.args, ("Hi <@3>",))
        self.assertIs(first.kwargs["reference"], message.outgoing_reference)
        self.assertEqual(second.args, ("second",))
        self.assertNotIn("reference", second.kwargs)
        for sent in (first, second):
            # Only the named participant may be pinged; the client default
            # (AllowedMentions.none()) still blocks everyone, roles, and replies.
            merged = client._connection.allowed_mentions.merge(sent.kwargs["allowed_mentions"])
            self.assertEqual(
                merged.to_dict(),
                {"parse": [], "users": [3]},
            )

    async def test_reply_without_participant_names_pings_no_one(self):
        user = SimpleNamespace(id=1, name="Bot")
        message = FakeMessage("<@1> hello", SimpleNamespace(id=2, name="Alice"), mentions=[user])
        client = self.make_client(user)
        with (
            patch.object(bot, "allowed_guilds", set()),
            patch.object(bot, "USER_COOLDOWN_SECONDS", 0),
            patch.object(bot, "MAX_CONTEXT_MESSAGES", 1),
            patch.object(bot, "query_llm", AsyncMock(return_value="@everyone hello")),
        ):
            await client.on_message(message)
        sent = message.channel.send.await_args
        self.assertEqual(sent.args, ("@everyone hello",))
        merged = client._connection.allowed_mentions.merge(sent.kwargs["allowed_mentions"])
        self.assertEqual(merged.to_dict(), {"parse": [], "users": []})

    async def test_status_replies_do_not_rewrite_or_ping_participants(self):
        user = SimpleNamespace(id=1, name="Bot")
        author = SimpleNamespace(id=2, name="server")
        message = FakeMessage("<@1> hello", author, mentions=[user])
        client = self.make_client(user)
        with (
            patch.object(bot, "allowed_guilds", set()),
            patch.object(bot, "USER_COOLDOWN_SECONDS", 0),
            patch.object(bot, "MAX_CONTEXT_MESSAGES", 1),
            patch.object(bot, "query_llm", AsyncMock(return_value=bot.MSG_API_ERROR)),
        ):
            await client.on_message(message)
        sent = message.channel.send.await_args
        self.assertEqual(sent.args, (bot.MSG_API_ERROR,))
        merged = client._connection.allowed_mentions.merge(sent.kwargs["allowed_mentions"])
        self.assertEqual(merged.to_dict(), {"parse": []})

    async def test_typing_and_send_http_errors_degrade_cleanly(self):
        user = SimpleNamespace(id=1, name="Bot")
        author = SimpleNamespace(id=2, name="Alice")
        client = self.make_client(user)

        # A typing failure must not abort generation or delivery.
        typing_channel = FakeChannel(typing_error=discord.Forbidden(RawResponse(), "no typing"))
        msg_typing = FakeMessage("<@1> hello", author, mentions=[user], channel=typing_channel)
        with (
            patch.object(bot, "allowed_guilds", set()),
            patch.object(bot, "USER_COOLDOWN_SECONDS", 0),
            patch.object(bot, "MAX_CONTEXT_MESSAGES", 1),
            patch.object(bot, "query_llm", AsyncMock(return_value="answer")),
        ):
            await client.on_message(msg_typing)
        typing_channel.send.assert_awaited_once()
        self.assertEqual(bot._active_users, set())

        # A send failure logs cleanly, stops remaining chunks, and releases capacity.
        send_channel = FakeChannel()
        send_channel.send.side_effect = discord.Forbidden(RawResponse(), "no send")
        msg_send = FakeMessage("<@1> hello", author, mentions=[user], channel=send_channel)
        with (
            patch.object(bot, "allowed_guilds", set()),
            patch.object(bot, "USER_COOLDOWN_SECONDS", 0),
            patch.object(bot, "MAX_CONTEXT_MESSAGES", 1),
            patch.object(bot, "query_llm", AsyncMock(return_value="x" * 2005)),
        ):
            await client.on_message(msg_send)
        send_channel.send.assert_awaited_once()
        self.assertEqual(bot._active_users, set())

    async def test_mention_expansion_retruncates_to_max_response_chars(self):
        user = SimpleNamespace(id=1, name="Bot")
        author = SimpleNamespace(id=222222222222222222, name="Bob")
        other = SimpleNamespace(id=333333333333333333, name="Cal")
        message = FakeMessage("<@1> hi", author, mentions=[user, other])
        client = self.make_client(user)
        with (
            patch.object(bot, "allowed_guilds", set()),
            patch.object(bot, "USER_COOLDOWN_SECONDS", 0),
            patch.object(bot, "MAX_CONTEXT_MESSAGES", 1),
            patch.object(bot, "MAX_RESPONSE_CHARS", 28),
            patch.object(bot, "query_llm", AsyncMock(return_value="Hi Bob and Cal")),
        ):
            await client.on_message(message)
        sent = message.channel.send.await_args
        self.assertLessEqual(len(sent.args[0]), 28)
        self.assertIn("<@222222222222222222>", sent.args[0])
        self.assertNotIn("<@333333333333333333>", sent.args[0])
        merged = client._connection.allowed_mentions.merge(sent.kwargs["allowed_mentions"])
        self.assertEqual(merged.to_dict(), {"parse": [], "users": [222222222222222222]})

    async def test_busy_replies_are_throttled_per_user(self):
        user = SimpleNamespace(id=1, name="Bot")
        client = self.make_client(user)
        bot._active_users.add(99)
        try:
            with (
                patch.object(bot, "allowed_guilds", set()),
                patch.object(bot, "MAX_CONCURRENT_REQUESTS", 1),
                patch.object(bot.time, "monotonic", return_value=100.0) as clock,
            ):
                first = FakeMessage("<@1> one", SimpleNamespace(id=2), mentions=[user])
                second = FakeMessage("<@1> two", SimpleNamespace(id=2), mentions=[user])
                later = FakeMessage("<@1> three", SimpleNamespace(id=2), mentions=[user])
                await client.on_message(first)
                await client.on_message(second)
                clock.return_value = 100.0 + bot.BUSY_REPLY_COOLDOWN_SECONDS
                await client.on_message(later)
            first.reply.assert_awaited_once_with(bot.MSG_BUSY)
            second.reply.assert_not_awaited()
            later.reply.assert_awaited_once_with(bot.MSG_BUSY)
        finally:
            bot._active_users.clear()

    async def test_client_closed_during_generation_drops_reply_cleanly(self):
        user = SimpleNamespace(id=1, name="Bot")
        client = self.make_client(user)
        message = FakeMessage("<@1> hi", SimpleNamespace(id=2, name="Alice"), mentions=[user])

        async def close_mid_query(messages):
            await client.close()
            return "late answer"

        with (
            patch.object(bot, "allowed_guilds", set()),
            patch.object(bot, "USER_COOLDOWN_SECONDS", 0),
            patch.object(bot, "MAX_CONTEXT_MESSAGES", 1),
            patch.object(bot, "query_llm", AsyncMock(side_effect=close_mid_query)),
        ):
            await client.on_message(message)
        message.channel.send.assert_not_awaited()
        self.assertEqual(bot._active_users, set())

    async def test_global_limit_rejects_without_queue_or_cooldown_across_clients(self):
        user = SimpleNamespace(id=1, name="Bot")
        first = FakeMessage("<@1> first", SimpleNamespace(id=2), mentions=[user])
        second = FakeMessage("<@1> second", SimpleNamespace(id=3), mentions=[user])
        client = self.make_client(user)
        started, release = asyncio.Event(), asyncio.Event()

        async def generate(messages):
            started.set()
            await release.wait()
            return "answer"

        with (
            patch.object(bot, "allowed_guilds", set()),
            patch.object(bot, "MAX_CONCURRENT_REQUESTS", 1),
            patch.object(bot, "USER_COOLDOWN_SECONDS", 5),
            patch.object(bot, "MAX_CONTEXT_MESSAGES", 1),
            patch.object(bot, "query_llm", AsyncMock(side_effect=generate)) as query,
        ):
            task = asyncio.create_task(client.on_message(first))
            try:
                await asyncio.wait_for(started.wait(), 1)
                # A replacement client must share the existing request budget.
                replacement = self.make_client(user)
                await asyncio.wait_for(replacement.on_message(second), 1)
                self.assertIn("busy", second.reply.call_args.args[0])
                self.assertNotIn(3, bot._last_request)
                self.assertEqual(query.await_count, 1)
                self.assertEqual(bot._active_users, {2})
            finally:
                release.set()
                await task
            self.assertEqual(bot._active_users, set())
            await replacement.on_message(second)
            self.assertEqual(query.await_count, 2)

    async def test_per_user_limit_with_cooldown_disabled_and_global_capacity_available(self):
        user = SimpleNamespace(id=1, name="Bot")
        author = SimpleNamespace(id=2)
        first = FakeMessage("<@1> first", author, mentions=[user])
        duplicate = FakeMessage("<@1> again", author, mentions=[user])
        other = FakeMessage("<@1> other", SimpleNamespace(id=3), mentions=[user])
        overflow = FakeMessage("<@1> overflow", SimpleNamespace(id=4), mentions=[user])
        client = self.make_client(user)
        started, release = asyncio.Event(), asyncio.Event()

        async def generate(messages):
            started.set()
            await release.wait()
            return "answer"

        with (
            patch.object(bot, "allowed_guilds", set()),
            patch.object(bot, "MAX_CONCURRENT_REQUESTS", 2),
            patch.object(bot, "USER_COOLDOWN_SECONDS", 0),
            patch.object(bot, "MAX_CONTEXT_MESSAGES", 1),
            patch.object(bot, "query_llm", AsyncMock(side_effect=generate)) as query,
        ):
            tasks = [asyncio.create_task(client.on_message(first))]
            try:
                await asyncio.wait_for(started.wait(), 1)
                await asyncio.wait_for(client.on_message(duplicate), 1)
                self.assertIn("busy", duplicate.reply.call_args.args[0])
                self.assertEqual(query.await_count, 1)
                started.clear()
                tasks.append(asyncio.create_task(client.on_message(other)))
                await asyncio.wait_for(started.wait(), 1)
                self.assertEqual(bot._active_users, {2, 3})
                await asyncio.wait_for(client.on_message(overflow), 1)
                self.assertIn("busy", overflow.reply.call_args.args[0])
                self.assertEqual(query.await_count, 2)
            finally:
                release.set()
                await asyncio.gather(*tasks)

    async def test_capacity_held_during_history_and_delivery_and_released_on_cancellation(self):
        for stage in ("history", "query", "reply", "send"):
            with self.subTest(stage=stage):
                user = SimpleNamespace(id=1, name="Bot")
                client = self.make_client(user)
                message = FakeMessage("<@1> hello", SimpleNamespace(id=2), mentions=[user])
                rejected = FakeMessage("<@1> hi", SimpleNamespace(id=3), mentions=[user])
                started = asyncio.Event()

                async def block(*args, **kwargs):
                    started.set()
                    await asyncio.Event().wait()

                build = AsyncMock(return_value=([{"role": "user", "content": "hello"}], {}))
                query = AsyncMock(return_value="x" * 2001)
                target, call_number = stage_target(stage, build, query, message)
                target.side_effect = on_call(call_number, block)
                with (
                    patch.object(bot, "allowed_guilds", set()),
                    patch.object(bot, "MAX_CONCURRENT_REQUESTS", 1),
                    patch.object(bot, "USER_COOLDOWN_SECONDS", 0),
                    patch.object(bot, "build_context_messages", build),
                    patch.object(bot, "query_llm", query),
                ):
                    task = asyncio.create_task(client.on_message(message))
                    try:
                        await asyncio.wait_for(started.wait(), 1)
                        self.assertEqual(bot._active_users, {2})
                        # Failed busy notifications must not disturb the active slot.
                        rejected.reply.side_effect = discord.Forbidden(RawResponse(), "denied")
                        await client.on_message(rejected)
                        self.assertEqual(bot._active_users, {2})
                    finally:
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                    self.assertEqual(bot._active_users, set())

    async def test_capacity_released_on_history_api_and_delivery_failures(self):
        for stage in ("history", "query", "reply", "send"):
            with self.subTest(stage=stage):
                user = SimpleNamespace(id=1, name="Bot")
                client = self.make_client(user)
                message = FakeMessage("<@1> hello", SimpleNamespace(id=2), mentions=[user])
                build = AsyncMock(return_value=([{"role": "user", "content": "hello"}], {}))
                query = AsyncMock(return_value="x" * 2001)
                target, call_number = stage_target(stage, build, query, message)

                async def fail(*args, **kwargs):
                    raise RuntimeError("failed")

                target.side_effect = on_call(call_number, fail)
                with (
                    patch.object(bot, "allowed_guilds", set()),
                    patch.object(bot, "USER_COOLDOWN_SECONDS", 0),
                    patch.object(bot, "build_context_messages", build),
                    patch.object(bot, "query_llm", query),
                ):
                    with self.assertRaisesRegex(RuntimeError, "failed"):
                        await client.on_message(message)
                    self.assertEqual(bot._active_users, set())
                    target.side_effect = None
                    await client.on_message(message)


class SupervisionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        bot._http_session = None

    def make_loop(self, *, add_signal_handler=None, time=None):
        return SimpleNamespace(
            add_signal_handler=add_signal_handler or Mock(),
            remove_signal_handler=Mock(),
            time=time or Mock(return_value=0.0),
        )

    async def test_clean_exit_and_signal_handler_closes_running_client(self):
        callbacks = []
        fake_loop = self.make_loop(
            add_signal_handler=Mock(side_effect=lambda sig, callback: callbacks.append(callback))
        )
        client = FakeSupervisedClient()

        async def start_and_signal():
            # Repeated signals reuse the single tracked close task.
            callbacks[0]()
            callbacks[0]()
            await asyncio.sleep(0)

        client.start_effect = start_and_signal
        with (
            patch.object(bot.asyncio, "get_running_loop", return_value=fake_loop),
            patch.object(bot, "create_bot", return_value=client),
            patch.object(bot, "_close_http_session", AsyncMock()) as close_http,
        ):
            exit_code = await bot.run_supervised()
        self.assertEqual(exit_code, 0)
        self.assertTrue(client.closed)
        self.assertGreaterEqual(client.close_calls, 1)
        close_http.assert_awaited_once()
        self.assertEqual(
            {call.args[0] for call in fake_loop.add_signal_handler.call_args_list},
            {signal.SIGINT, signal.SIGTERM},
        )
        self.assertEqual(
            {call.args[0] for call in fake_loop.remove_signal_handler.call_args_list},
            {signal.SIGINT, signal.SIGTERM},
        )

    async def test_signal_before_client_creation_skips_loop(self):
        fake_loop = self.make_loop(
            add_signal_handler=Mock(side_effect=lambda sig, callback: callback())
        )
        with (
            patch.object(bot.asyncio, "get_running_loop", return_value=fake_loop),
            patch.object(bot, "create_bot") as create,
            patch.object(bot, "_close_http_session", AsyncMock()),
        ):
            self.assertEqual(await bot.run_supervised(), 0)
        create.assert_not_called()

    async def test_unsupported_signal_handlers_and_fatal_startup(self):
        fake_loop = self.make_loop(add_signal_handler=Mock(side_effect=NotImplementedError))
        client = FakeSupervisedClient(discord.LoginFailure("bad token"))
        with (
            patch.object(bot.asyncio, "get_running_loop", return_value=fake_loop),
            patch.object(bot, "create_bot", return_value=client),
            patch.object(bot, "_close_http_session", AsyncMock()),
        ):
            exit_code = await bot.run_supervised()
        self.assertEqual(exit_code, 1)
        self.assertTrue(client.closed)
        fake_loop.remove_signal_handler.assert_not_called()

    async def test_cancellation_closes_client_in_finally(self):
        fake_loop = self.make_loop()
        client = FakeSupervisedClient(asyncio.CancelledError(), close_on_exit=False)
        with (
            patch.object(bot.asyncio, "get_running_loop", return_value=fake_loop),
            patch.object(bot, "create_bot", return_value=client),
            patch.object(bot, "_close_http_session", AsyncMock()),
        ):
            self.assertEqual(await bot.run_supervised(), 0)
        self.assertEqual(client.close_calls, 1)

    async def test_exception_retries_after_timeout_and_resets_stable_backoff(self):
        fake_loop = self.make_loop(time=Mock(side_effect=[0.0, 61.0, 62.0]))
        failed = FakeSupervisedClient(RuntimeError("gateway down"))
        clean = FakeSupervisedClient()
        async def timeout(awaitable, *, timeout):
            awaitable.close()
            raise asyncio.TimeoutError

        with (
            patch.object(bot.asyncio, "get_running_loop", return_value=fake_loop),
            patch.object(bot, "create_bot", side_effect=[failed, clean]),
            patch.object(bot.asyncio, "wait_for", AsyncMock(side_effect=timeout)) as wait,
            patch.object(bot, "_close_http_session", AsyncMock()),
        ):
            await bot.run_supervised()
        wait.assert_awaited_once()
        self.assertGreaterEqual(wait.call_args.kwargs["timeout"], 0.8)
        self.assertLessEqual(wait.call_args.kwargs["timeout"], 1.2)
        self.assertTrue(clean.started)

    async def test_exception_retries_when_wait_completes(self):
        fake_loop = self.make_loop(time=Mock(side_effect=[0.0, 1.0, 2.0]))
        failed = FakeSupervisedClient(RuntimeError("gateway down"))
        clean = FakeSupervisedClient()
        async def finish_wait(awaitable, *, timeout):
            awaitable.close()
            return True

        with (
            patch.object(bot.asyncio, "get_running_loop", return_value=fake_loop),
            patch.object(bot, "create_bot", side_effect=[failed, clean]),
            patch.object(bot.asyncio, "wait_for", AsyncMock(side_effect=finish_wait)) as wait,
            patch.object(bot, "_close_http_session", AsyncMock()),
        ):
            await bot.run_supervised()
        wait.assert_awaited_once()
        self.assertGreaterEqual(wait.call_args.kwargs["timeout"], 0.8)
        self.assertLessEqual(wait.call_args.kwargs["timeout"], 1.2)
        self.assertTrue(clean.started)

    async def test_requested_gateway_recycle_starts_a_fresh_client(self):
        fake_loop = self.make_loop(time=Mock(side_effect=[0.0, 61.0, 62.0]))
        recycled = FakeSupervisedClient()
        clean = FakeSupervisedClient()
        clients = iter((recycled, clean))

        def create(recycle_requested):
            client = next(clients)
            if client is recycled:
                client.start_effect = recycle_requested.set
            return client

        async def timeout(awaitable, *, timeout):
            awaitable.close()
            raise asyncio.TimeoutError

        with (
            patch.object(bot.asyncio, "get_running_loop", return_value=fake_loop),
            patch.object(bot, "create_bot", side_effect=create),
            patch.object(bot.asyncio, "wait_for", AsyncMock(side_effect=timeout)) as wait,
            patch.object(bot, "_close_http_session", AsyncMock()),
        ):
            await bot.run_supervised()
        wait.assert_awaited_once()
        self.assertTrue(recycled.started)
        self.assertTrue(clean.started)

    async def test_exception_after_signal_does_not_restart(self):
        callbacks = []
        fake_loop = self.make_loop(
            add_signal_handler=Mock(side_effect=lambda sig, callback: callbacks.append(callback))
        )

        def signal_then_fail():
            callbacks[0]()
            raise RuntimeError("gateway down")

        client = FakeSupervisedClient(signal_then_fail)
        with (
            patch.object(bot.asyncio, "get_running_loop", return_value=fake_loop),
            patch.object(bot, "create_bot", return_value=client) as create,
            patch.object(bot, "_close_http_session", AsyncMock()),
        ):
            await bot.run_supervised()
        create.assert_called_once()
        await asyncio.sleep(0)


if __name__ == "__main__":
    unittest.main()
