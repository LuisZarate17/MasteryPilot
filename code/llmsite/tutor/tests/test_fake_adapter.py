"""The test fake refuses what the real model would refuse.

Real Mistral chat templates reject a history that does not alternate
user/assistant, so FakeAdapter.send_message raises on one. These pin that, so
a code path that builds a bad history keeps failing in tests.
"""

from django.test import SimpleTestCase

from .base import FakeAdapter


def history(*roles):
    return [{"role": role, "content": f"{role} {n}"} for n, role in enumerate(roles)]


class FakeAdapterHistoryTests(SimpleTestCase):
    def send(self, *roles):
        return FakeAdapter().send_message(None, None, history(*roles), "next")

    def test_a_normal_history_is_accepted(self):
        reply, updated = self.send("system", "user", "assistant")

        self.assertEqual(reply, "Assistant reply")
        self.assertEqual(
            [m["role"] for m in updated],
            ["system", "user", "assistant", "user", "assistant"],
        )

    def test_two_user_turns_in_a_row_are_refused(self):
        with self.assertRaisesRegex(AssertionError, "two 'user' turns in a row at position 2"):
            self.send("system", "user", "user", "assistant")

    def test_a_history_ending_in_a_user_turn_is_refused(self):
        with self.assertRaises(AssertionError):
            self.send("system", "user", "assistant", "user")

    def test_two_assistant_turns_in_a_row_are_refused(self):
        with self.assertRaisesRegex(AssertionError, "two 'assistant' turns in a row at position 3"):
            self.send("system", "user", "assistant", "assistant")

    def test_a_history_without_a_system_row_is_refused(self):
        with self.assertRaisesRegex(AssertionError, "leading system prompt"):
            self.send("user", "assistant")
