"""The shared LLM client: provider config, the retired GitHub Models default, and readable failures."""
from __future__ import annotations

import io
import json
import os
import unittest
from contextlib import redirect_stdout
from unittest import mock

import httpx

from coop_night_picker import kook_bot, llm

CLEAN_ENV = {"LLM_API_KEY": "", "LLM_BASE_URL": "", "LLM_MODEL": "", "GITHUB_TOKEN": ""}
REAL_CLIENT = httpx.Client


def answering(handler):
    """Route llm's httpx.Client through a MockTransport that calls ``handler(request)``."""
    return mock.patch.object(llm.httpx, "Client", lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(handler), **kw))


def completion(content, finish_reason="stop"):
    return httpx.Response(200, json={"choices": [{"message": {"content": content}, "finish_reason": finish_reason}]})


class ConfigTest(unittest.TestCase):
    def test_a_key_and_a_base_url_pick_the_provider(self):
        env = dict(CLEAN_ENV, LLM_API_KEY=" sk-test ", LLM_BASE_URL="https://llm.example/v1/chat/completions ", LLM_MODEL="glm-x")
        with mock.patch.dict(os.environ, env):
            self.assertEqual(llm.config(), {"api_key": "sk-test", "base_url": "https://llm.example/v1", "model": "glm-x"})
        with mock.patch.dict(os.environ, dict(env, LLM_MODEL="")):
            self.assertEqual(llm.config()["model"], llm.DEFAULT_MODEL)

    def test_github_models_is_no_longer_a_fallback(self):
        # Retired on 2026-07-30: a GITHUB_TOKEN alone, or a key without a base URL, configures nothing.
        for env in (dict(CLEAN_ENV, GITHUB_TOKEN="ghs_x"), dict(CLEAN_ENV, LLM_API_KEY="k"), dict(CLEAN_ENV, LLM_BASE_URL="https://llm.example")):
            with mock.patch.dict(os.environ, env):
                self.assertIsNone(llm.config(), env)
                self.assertIsNone(llm.chat_json("sys", "user"))
                self.assertEqual(llm.last_error, llm.NOT_CONFIGURED)


class ChatJsonTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, dict(CLEAN_ENV, LLM_API_KEY="sk", LLM_BASE_URL="https://llm.example/v1", LLM_MODEL="m"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_posts_an_openai_chat_request_and_parses_fenced_json(self):
        seen = []

        def handler(request):
            seen.append(request)
            return completion('```json\n{"players": 4}\n```')

        with answering(handler):
            self.assertEqual(llm.chat_json("sys", "four of us", max_tokens=50), {"players": 4})
        [request] = seen
        self.assertEqual(str(request.url), "https://llm.example/v1/chat/completions")
        self.assertEqual(request.headers["authorization"], "Bearer sk")
        body = json.loads(request.content)
        self.assertEqual((body["model"], body["max_tokens"], body["messages"][1]["content"]), ("m", 50, "four of us"))

    def test_a_plain_text_200_names_the_endpoint_instead_of_a_json_traceback(self):
        # What the retired GitHub Models host answers to everything.
        with answering(lambda request: httpx.Response(200, text="OK\r\n", headers={"content-type": "text/plain"})):
            self.assertIsNone(llm.chat_json("sys", "user"))
        self.assertIn("is not a chat completion (text/plain)", llm.last_error)
        self.assertIn("'OK\\r\\n'", llm.last_error)
        self.assertIn("https://llm.example/v1 (m)", llm.last_error)

    def test_http_errors_and_unparseable_replies_are_reported(self):
        with answering(lambda request: httpx.Response(401, text='{"error": "bad key"}')):
            self.assertIsNone(llm.chat_json("sys", "user"))
        self.assertTrue(llm.last_error.startswith("HTTP 401 from https://llm.example/v1 (m)"), llm.last_error)
        with answering(lambda request: completion("sure! here you go", finish_reason="length")):
            self.assertIsNone(llm.chat_json("sys", "user"))
        self.assertIn("finish_reason=length", llm.last_error)

    def test_network_errors_return_none(self):
        def boom(request):
            raise httpx.ConnectError("refused", request=request)

        with answering(boom):
            self.assertIsNone(llm.chat_json("sys", "user"))
        self.assertTrue(llm.last_error.startswith("ConnectError"), llm.last_error)


class BotFallbackTest(unittest.TestCase):
    def test_the_bot_stays_quiet_without_an_llm_and_logs_real_failures(self):
        with mock.patch.dict(os.environ, CLEAN_ENV), redirect_stdout(io.StringIO()) as out:
            self.assertIsNone(kook_bot.call_llm_for_params("想找个轻松下班玩一局的"))
        self.assertEqual(out.getvalue(), "")
        env = dict(CLEAN_ENV, LLM_API_KEY="sk", LLM_BASE_URL="https://llm.example/v1")
        with mock.patch.dict(os.environ, env), answering(lambda r: httpx.Response(500, text="down")), redirect_stdout(io.StringIO()) as out:
            self.assertIsNone(kook_bot.call_llm_for_params("想找个轻松下班玩一局的"))
        self.assertIn("LLM intent parse skipped: HTTP 500", out.getvalue())


if __name__ == "__main__":
    unittest.main()
