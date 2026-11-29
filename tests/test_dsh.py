import unittest
from contextlib import nullcontext
from unittest.mock import patch

from harnessroom.adapters import RetryLater
from harnessroom.adapters.dsh import DshAdapter


class DshDeliveryTests(unittest.TestCase):
    def test_blank_conversation_waits_for_first_native_prompt_before_routing_more(self):
        adapter = DshAdapter(".")
        session = "session-created"
        project = "test-project"
        first = "[HarnessRoom message 11aa]\nFirst prompt"
        second = "[HarnessRoom message 22bb]\nSecond prompt"
        first_marker = first.splitlines()[0]
        binding = "harnessroom:FriendMessage:test"
        with (
            patch.object(adapter, "_workspace", return_value=({"sessionIds": [session]}, set())),
            patch.object(adapter, "_first_message_lines", return_value=[]) as native_history,
            patch.object(adapter, "_followup", side_effect=[False, True]) as followup,
            patch.object(adapter, "_bindings", return_value={session: binding}),
            patch.object(adapter, "_request", return_value=nullcontext(None)),
            patch.object(adapter, "_json", return_value={"sessionId": session}),
            patch.object(adapter, "_inbound", return_value=session) as inbound,
        ):
            adapter.deliver(project, session, first)
            with self.assertRaises(RetryLater):
                adapter.deliver(project, session, second)
            native_history.return_value = ["Ingress header", first_marker]
            adapter.deliver(project, session, first)
            adapter.deliver(project, session, second)
        inbound.assert_called_once_with(binding, first, "ack")
        self.assertEqual(followup.call_count, 2)
