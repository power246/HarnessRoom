import contextlib
import json
import unittest
from email.message import Message
from unittest.mock import patch

from harnessroom.adapters import RetryLater
from harnessroom.adapters.astrbot import AstrBotAdapter


class AstrBotDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.adapter = AstrBotAdapter("http://127.0.0.1:6185", token_file="local-token")
        self.project = "/shared/project"
        self.session = "native-webchat-session"
        self.marker = "[HarnessRoom message abc123]"
        self.text = f"{self.marker}\n保持原文"
        self.details = {
            "project": {"project_id": "native-project"},
            "session": {"platform_id": "webchat"},
            "history": [],
        }
        self.project_lookup = patch.object(self.adapter, "_need_project", return_value={"project_id": "native-project"})
        self.project_lookup.start()
        self.addCleanup(self.project_lookup.stop)

    def test_replay_finds_the_exact_saved_user_message_across_pages(self):
        generated_quote = {"content": {"type": "bot", "message": [{"text": self.text}]}}
        saved_request = {"llm_checkpoint_id": "original",
                         "content": {"type": "user", "message": [{"type": "plain", "text": self.text}]}}
        with (
            patch.object(self.adapter, "session_details", side_effect=[
                {**self.details, "history": [generated_quote], "has_more": True},
                {**self.details, "history": [saved_request], "has_more": False},
            ]) as details,
            patch.object(self.adapter, "_authorized") as submit,
        ):
            self.assertEqual(self.adapter.deliver(self.project, self.session, self.text), "original")
        self.assertEqual(details.call_count, 2)
        submit.assert_not_called()

    def test_delivery_waits_on_a_running_native_session(self):
        with (
            patch.object(self.adapter, "session_details", return_value={**self.details, "active_runs": ["run"]}),
            patch.object(self.adapter, "_authorized") as submit,
        ):
            with self.assertRaises(RetryLater):
                self.adapter.deliver(self.project, self.session, self.text)
        submit.assert_not_called()

    def test_web_reply_uses_checkpoint_even_for_identical_prompts(self):
        def row(row_id, checkpoint, who, text):
            return {"id": row_id, "llm_checkpoint_id": checkpoint, "content": json.dumps({
                "type": who, "message": [{"type": "plain", "text": text}],
            })}

        history = [row(1, "first", "user", "相同的问题"), row(2, "first", "bot", "第一轮回答"),
                   row(3, "other", "user", "相同的问题"), row(4, "other", "bot", "私人回答")]
        with patch.object(self.adapter, "session_details", return_value={**self.details, "history": history}):
            answer = self.adapter.chat_reply(self.project, self.session, {"user": 1, "checkpoint": "first"}, "相同的问题")
        self.assertEqual(answer, "第一轮回答")

    def test_delivery_returns_the_native_checkpoint_without_waiting_for_assistant(self):
        class NativeResponse:
            headers = Message()
            headers["Content-Type"] = "text/event-stream"

            def __iter__(self):
                yield b'data: {"type":"session_id","session_id":"native-webchat-session"}\n'
                yield b'data: {"type":"user_message_saved","data":{"id":42,"llm_checkpoint_id":"original"}}\n'
                raise AssertionError("Delivery must return after native acceptance.")

        @contextlib.contextmanager
        def accepted(method, route, payload):
            self.assertEqual(method, "POST")
            self.assertEqual(route, "/chat")
            self.assertEqual(payload, {"session_id": self.session, "message": self.text})
            yield NativeResponse()

        with (
            patch.object(self.adapter, "session_details", return_value=self.details),
            patch.object(self.adapter, "_authorized", side_effect=accepted),
        ):
            self.assertEqual(self.adapter.deliver(self.project, self.session, self.text),
                             {"user": 42, "checkpoint": "original"})
