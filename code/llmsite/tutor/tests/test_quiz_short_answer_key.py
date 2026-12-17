"""A short-answer question with no usable key is not a quiz.

A typed question has no options to check a key against, so the server only
needed its text, and a question whose key sat in `answer` or `explanation` (no
`correct`) was drawn as a card, graded against the text "None", marked wrong,
saved and counted in the dashboard average. Now:

* a quiz with any question that has no options and no usable `correct` is
  unusable: the reply is retried once, then fails as a reply (the red banner)
  with no Quiz row and no message saved;
* a stored quiz like that, from before this check, is closed unscored when the
  student submits it, instead of being graded;
* `0`, `"0"` and `true`/`false` are keys like any other.
"""

import json
import math

from django.test import SimpleTestCase
from django.urls import reverse

from ..models import Chat as DBChat, Quiz, QuizAnswer
from ..views import chat
from .base import FakeAdapter, MasteryPilotTestCase
from .test_chat import LoadedModel
from .test_quiz_shapes import Scripted


def short(**fields):
    return {"question": "What is 3 + 3?", "type": "short-answer", **fields}


def quiz_of(*questions):
    return {"test": {f"q{i}": q for i, q in enumerate(questions, 1)}}


MC = {"question": "What is 2 + 2?", "type": "multiple-choice",
      "answers": ["3", "4", "5"], "correct": "1"}


class Sequence(FakeAdapter):
    """Gives each request the next reply in turn (the last one repeats)."""

    def __init__(self, *replies):
        super().__init__()
        self.replies = list(replies)

    def send_message(self, model, tokenizer, messages, new_message,
                     ledger=None, waiting_on=None, quiz_result=None, scope=None):
        self.send_message_calls.append(new_message)
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        return reply, list(messages)


class UsableKeyTests(SimpleTestCase):
    def test_text_numbers_and_true_false_are_keys(self):
        for key in ("Paris", "0", " 7 ", 0, 7, 2.5, -1, True, False):
            with self.subTest(key=key):
                self.assertTrue(chat._has_usable_key(key))

    def test_nothing_that_would_grade_against_none_is_a_key(self):
        for key in (None, "", "   ", "\n", [], ["a"], {}, {"a": 1}, math.nan, math.inf):
            with self.subTest(key=key):
                self.assertFalse(chat._has_usable_key(key))

    def test_a_short_answer_needs_a_key(self):
        for fields in ({}, {"correct": None}, {"correct": ""}, {"correct": "  "},
                       {"answer": "6"}, {"explanation": "Because 3 + 3 is 6."},
                       {"answer": "6", "explanation": "x"}):
            with self.subTest(fields=fields):
                self.assertFalse(chat._is_usable_quiz(quiz_of(short(**fields))))

    def test_a_short_answer_with_a_key_is_usable(self):
        for key in ("6", 6, 0, "0", 2.5, "six", True):
            with self.subTest(key=key):
                self.assertTrue(chat._is_usable_quiz(quiz_of(short(correct=key))))

    def test_one_keyless_question_makes_the_whole_quiz_unusable(self):
        self.assertTrue(chat._is_usable_quiz(quiz_of(MC, short(correct="6"))))
        self.assertFalse(chat._is_usable_quiz(quiz_of(MC, short(answer="6"))))

    def test_an_untyped_question_with_no_options_needs_a_key_too(self):
        self.assertFalse(chat._is_usable_quiz(quiz_of({"question": "Name a prime."})))
        self.assertTrue(chat._is_usable_quiz(quiz_of({"question": "Name a prime.", "correct": "7"})))

    def test_a_multiple_choice_rule_is_unchanged(self):
        self.assertFalse(chat._is_usable_quiz(quiz_of({**MC, "correct": "7"})))
        self.assertFalse(chat._is_usable_quiz(quiz_of({k: v for k, v in MC.items() if k != "correct"})))


class LiveReplyTests(MasteryPilotTestCase):
    def setUp(self):
        self.student = self.make_student("keyless_student")
        self.client.force_login(self.student)
        self.session = self.make_session(self.student)
        self.set_active_session(self.session)
        self.bootstrap_session(self.session)

    def ask(self, adapter):
        with LoadedModel(adapter):
            response = self.client.post(
                reverse("api_chat"), data=json.dumps({"message": "quiz me"}),
                content_type="application/json")
        self.assertEqual(response.status_code, 200)
        return response.json()

    def assertFailedAndNothingSaved(self, body, raw):
        self.assertTrue(body.get("error"), body)
        self.assertEqual(body["model_text"], chat.QUIZ_FAILED_MESSAGE)
        self.assertFalse(Quiz.objects.filter(session=self.session).exists())
        self.assertFalse(DBChat.objects.filter(session=self.session, role="assistant", message=raw).exists())

    def test_a_keyless_short_answer_quiz_is_a_failed_reply_and_saves_nothing(self):
        for name, question in (("answer", short(answer="6")),
                               ("explanation", short(explanation="3 + 3 is 6")),
                               ("no key at all", short())):
            with self.subTest(name):
                raw = json.dumps(quiz_of(question, short(question="Capital of France?", answer="Paris")))

                body = self.ask(Scripted(raw))

                self.assertFailedAndNothingSaved(body, raw)

    def test_the_quiz_is_asked_for_again_before_it_gives_up(self):
        keyless = json.dumps(quiz_of(short(answer="6")))
        adapter = Scripted(keyless)

        self.ask(adapter)

        self.assertEqual(len(adapter.send_message_calls), 2)

    def test_a_good_second_try_is_the_quiz_that_is_saved(self):
        keyless = json.dumps(quiz_of(short(answer="6")))
        good = json.dumps(quiz_of(short(correct="6")))

        body = self.ask(Sequence(keyless, good))

        self.assertFalse(body.get("error"), body)
        (quiz,) = Quiz.objects.filter(session=self.session)
        self.assertEqual(quiz.quiz_json["test"]["q1"]["correct"], "6")

    def test_zero_is_a_usable_key_live(self):
        for key in (0, "0"):
            with self.subTest(key=key):
                Quiz.objects.filter(session=self.session).delete()

                body = self.ask(Scripted(json.dumps(quiz_of(short(correct=key)))))

                self.assertFalse(body.get("error"), body)
                self.assertEqual(Quiz.objects.filter(session=self.session).count(), 1)

    def test_a_failed_quiz_never_reaches_the_dashboard_average(self):
        self.ask(Scripted(json.dumps(quiz_of(short(answer="6")))))

        self.assertFalse(Quiz.objects.filter(session=self.session, status="graded").exists())
        self.assertFalse(QuizAnswer.objects.filter(quiz__session=self.session).exists())


class StoredQuizTests(MasteryPilotTestCase):
    """A keyless quiz stored before the check is not graded against "None"."""

    def setUp(self):
        self.student = self.make_student("stored_keyless_student")
        self.client.force_login(self.student)
        self.session = self.make_session(self.student)
        self.set_active_session(self.session)

    def grade(self, answers):
        return self.client.post(
            reverse("api_grade_quiz"),
            data=json.dumps({"answers": answers, "session_id": str(self.session.id)}),
            content_type="application/json")

    def test_submitting_it_scores_nothing_and_saves_no_attempt(self):
        quiz = self.make_quiz(self.session, {"q1": short(answer="6"), "q2": short(explanation="Paris")})

        response = self.grade({"q1": "6", "q2": "Paris"})

        body = response.json()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["error"])
        self.assertNotIn("items", body)
        quiz.refresh_from_db()
        self.assertEqual(quiz.status, "submitted")
        self.assertEqual((quiz.earned_pts, quiz.possible_pts), (0.0, 0.0))
        self.assertFalse(QuizAnswer.objects.filter(quiz=quiz).exists())

    def test_it_is_closed_so_the_student_is_not_stuck_on_it(self):
        self.make_quiz(self.session, {"q1": short(answer="6")})
        self.grade({"q1": "6"})

        self.assertFalse(Quiz.objects.filter(session=self.session, status="active").exists())
        self.assertEqual(self.grade({"q1": "6"}).json()["model_text"], "No active quiz")

    def test_a_quiz_with_a_key_is_still_graded(self):
        quiz = self.make_quiz(self.session, {"q1": short(correct="6"), "q2": short(correct=0)})

        body = self.grade({"q1": "6", "q2": "0"}).json()

        self.assertNotIn("error", body)
        quiz.refresh_from_db()
        self.assertEqual((quiz.status, quiz.earned_pts, quiz.possible_pts), ("graded", 2.0, 2.0))

    def test_an_already_graded_one_still_reloads(self):
        quiz = self.make_quiz(self.session, {"q1": short(answer="6")}, status="graded")
        QuizAnswer.objects.create(quiz=quiz, answers_json={"q1": "6"},
                                  graded_json={"q1": {"isCorrect": False}})
        self.make_chat(self.session, "assistant", json.dumps({"test": quiz.quiz_json["test"]}))

        response = self.client.get(reverse("api_session_messages", args=[self.session.id]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["quiz_attempts"][0]["items"][0]["student_answer"], "6")
