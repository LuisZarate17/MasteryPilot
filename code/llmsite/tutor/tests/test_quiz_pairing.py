"""Which quiz row each quiz message in a reloaded chat belongs to.

api_session_messages used to pair the Nth quiz-shaped message with the Nth Quiz
row. One message with no row (a reply that parsed but was not a usable quiz) or
one row with no message (the Quiz was saved, then saving the chat message
failed) shifted every later pair by one: a card showed another quiz's result, a
resumed quiz could be graded against the wrong questions, and an unanswered
quiz's answer key could reach its owner. Now a message belongs to the Quiz whose
stored JSON it is, and each message says so in `quiz_id`.
"""

import json
from datetime import timedelta
from pathlib import Path

from django.test import SimpleTestCase
from django.urls import reverse
from django.utils import timezone

from ..models import Quiz, QuizAnswer
from .base import MasteryPilotTestCase


class QuizPairingTests(MasteryPilotTestCase):
    def setUp(self):
        self.teacher = self.make_teacher("pair_teacher")
        self.student = self.make_student("pair_student", teacher=self.teacher.teacherprofile)
        self.session = self.make_session(
            self.student, section=self.student.studentprofile.enrollments.get().section
        )
        self.bootstrap_session(self.session)

    def quiz_test(self, label, n=2, correct="0"):
        return {
            f"q{i}": self.mc_question(f"{label} {i}?", correct=correct)
            for i in range(1, n + 1)
        }

    def answered(self, test, status="graded"):
        quiz = self.make_quiz(self.session, test, status=status)
        QuizAnswer.objects.create(
            quiz=quiz,
            answers_json={qid: "1" for qid in test},
            graded_json={qid: {"isCorrect": True} for qid in test},
        )
        return quiz

    def say(self, test):
        self.make_chat(self.session, "assistant", json.dumps({"test": test}))

    def payload(self, user=None):
        self.client.force_login(user or self.student)
        response = self.client.get(reverse("api_session_messages", args=[self.session.id]))
        self.assertEqual(response.status_code, 200)
        return json.loads(response.content)

    def quiz_messages(self, data):
        return [m for m in data["messages"] if m["role"] != "user" and '"test"' in m["text"]]

    def ids_by_label(self, data):
        return {
            json.loads(m["text"])["test"]["q1"]["question"].split()[0]: m["quiz_id"]
            for m in self.quiz_messages(data)
        }

    def test_a_message_with_no_quiz_row_does_not_shift_the_pairs_after_it(self):
        a, c = self.quiz_test("Alpha"), self.quiz_test("Gamma")
        broken = self.quiz_test("Broken")
        broken["q1"]["correct"] = "9"  # parses, but is not a usable quiz: no row
        qa = self.answered(a)
        self.say(a)
        self.say(broken)
        qc = self.answered(c)
        self.say(c)

        ids = self.ids_by_label(self.payload())

        self.assertEqual(ids, {"Alpha": str(qa.id), "Broken": None, "Gamma": str(qc.id)})

    def test_a_quiz_row_with_no_message_does_not_unlock_the_next_quiz_key(self):
        self.answered(self.quiz_test("Orphan"))
        live = self.make_quiz(self.session, self.quiz_test("Live", correct="2"), status="active")
        self.say(self.quiz_test("Live", correct="2"))

        data = self.payload()
        (message,) = self.quiz_messages(data)

        self.assertEqual(message["quiz_id"], str(live.id))
        self.assertNotIn("correct", message["text"])

    def test_quizzes_of_the_same_size_are_told_apart_by_content(self):
        first, second = self.quiz_test("First"), self.quiz_test("Second")
        qa = self.make_quiz(self.session, first, status="submitted")
        qb = self.make_quiz(self.session, second, status="active")
        # The rows come back in the other order from the messages.
        Quiz.objects.filter(id=qa.id).update(started_at=timezone.now() + timedelta(minutes=5))
        self.say(first)
        self.say(second)

        ids = self.ids_by_label(self.payload())

        self.assertEqual(ids, {"First": str(qa.id), "Second": str(qb.id)})

    def test_two_identical_quizzes_are_paired_in_order(self):
        same = self.quiz_test("Same")
        q1 = self.make_quiz(self.session, same, status="submitted")
        q2 = self.make_quiz(self.session, same, status="active")
        self.say(same)
        self.say(same)

        messages = self.quiz_messages(self.payload())

        self.assertEqual([m["quiz_id"] for m in messages], [str(q1.id), str(q2.id)])

    def test_a_message_that_is_not_the_stored_quiz_pairs_with_nothing_and_stays_redacted(self):
        stored = self.quiz_test("Stored")
        self.make_quiz(self.session, stored, status="active")
        # Same questions, different option order: not what was stored.
        shown = json.loads(json.dumps(stored))
        shown["q1"]["answers"] = list(reversed(shown["q1"]["answers"]))
        self.say(shown)

        (message,) = self.quiz_messages(self.payload())

        self.assertIsNone(message["quiz_id"])
        self.assertNotIn("correct", message["text"])

    def test_an_answered_quiz_shows_its_key_to_its_owner(self):
        a = self.quiz_test("Alpha")
        qa = self.answered(a)
        self.say(a)

        (message,) = self.quiz_messages(self.payload())

        self.assertEqual(message["quiz_id"], str(qa.id))
        self.assertIn("correct", message["text"])

    def test_staff_reading_the_chat_get_the_key_and_the_pairing(self):
        a = self.quiz_test("Alpha")
        qa = self.make_quiz(self.session, a, status="active")
        self.say(a)

        (message,) = self.quiz_messages(self.payload(self.teacher))

        self.assertEqual(message["quiz_id"], str(qa.id))
        self.assertIn("correct", message["text"])

    def test_messages_that_are_not_quizzes_have_no_quiz_id(self):
        self.make_chat(self.session, "user", "Quiz me")
        self.make_chat(self.session, "assistant", "Sure, one moment.")

        data = self.payload()

        self.assertTrue(all(m["quiz_id"] is None for m in data["messages"]))

    def test_a_quiz_stored_by_the_app_is_paired_with_its_own_message(self):
        """The real write path: shuffled options, a title, non-ASCII text."""
        from ..views.chat import _maybe_persist_quiz

        reply = json.dumps({
            "title": "Fractions \u00bd",
            "test": {
                "q1": self.mc_question("What is \u00bd + \u00bd?", ["1", "2", "3", "4"], "0"),
                "q2": {"type": "short-answer", "question": "Name a fraction.", "correct": "1/2"},
            },
        })
        text = _maybe_persist_quiz(self.session, reply)
        self.make_chat(self.session, "assistant", text)

        (message,) = self.quiz_messages(self.payload(self.teacher))

        self.assertEqual(message["quiz_id"], str(Quiz.objects.get(session=self.session).id))

    def test_the_attempt_list_is_unchanged(self):
        a = self.quiz_test("Alpha")
        qa = self.answered(a)
        self.say(a)

        attempts = self.payload()["quiz_attempts"]

        self.assertEqual([x["quiz_id"] for x in attempts], [str(qa.id)])


class HistoryPagePairingTests(SimpleTestCase):
    """chat_history.html is not run here, so it is pinned by reading the source."""

    def test_the_staff_page_pairs_each_message_by_its_quiz_id(self):
        source = (Path(__file__).resolve().parents[1] / "templates" / "chat_history.html"
                  ).read_text(encoding="utf-8")

        self.assertIn("attempt = quizAttemptFor(msg.quiz_id, quizAttempts);", source)
        self.assertNotIn("quizAttemptIndex", source)
