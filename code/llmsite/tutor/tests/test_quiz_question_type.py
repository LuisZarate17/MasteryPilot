"""The question `type` is read one way, by the card, the checks and the grader.

The model is asked for `"type": "multiple-choice"`. A reply with another
spelling ("Multiple Choice", "short_answer"), or none, used to pass the usable
check, be drawn by the card with no input (it draws only the two exact words),
and be graded wrong and saved; and the grader treated "Multiple Choice" as typed
text while the usable check treated it as a choice, so a card that did draw
radios would have marked the right one wrong. Now one function decides, from the
spelling and the shape (options or not):

* a question with an `answers` list, or a type that reads "multiple-choice", is
  a choice question; anything else is typed;
* the copy sent to the student, and the quiz sent back after grading, carry the
  standard `type`, so the card draws an input for every usable question;
* the stored quiz and the parser keep the words the model wrote, because
  pairing a chat message with its stored quiz compares them for equality.
"""

import json
import random

from django.test import SimpleTestCase
from django.urls import reverse

from ..models import Quiz, QuizAnswer, Section
from ..views import chat
from .base import MasteryPilotTestCase
from .test_chat import LoadedModel
from .test_quiz_card import BUILD, run_card
from .test_quiz_shapes import Scripted

CHOICE_SPELLINGS = (
    "multiple-choice", "Multiple Choice", "Multiple-Choice", "MULTIPLE_CHOICE",
    "multiple choice", " multiple-choice ", "multiple_choice",
    # not a spelling of it, but it has options, so it is a choice question
    "true-false", "mcq", "", None, 5,
)
TYPED_SPELLINGS = (
    "short-answer", "Short Answer", "Short-Answer", "short_answer", "SHORT  ANSWER",
    " short-answer ", "open-ended", "text", "", None, 5,
)


def mc(**fields):
    """A choice question whose right answer is "4" (index 1)."""
    return {"question": "What is 2 + 2?", "answers": ["3", "4", "5"], "correct": "1", **fields}


def typed(**fields):
    return {"question": "What is 3 + 3?", "correct": "6", **fields}


def quiz_of(*questions):
    return {"test": {f"q{i}": q for i, q in enumerate(questions, 1)}}


class CardTypeTests(SimpleTestCase):
    def test_a_question_with_options_is_a_choice_question_whatever_its_type(self):
        for declared in CHOICE_SPELLINGS:
            with self.subTest(type=declared):
                question = mc() if declared is None else mc(type=declared)
                self.assertEqual(chat._card_type(question), "multiple-choice")
                self.assertTrue(chat._is_choice_question(question))

    def test_a_question_without_options_is_typed_whatever_its_type(self):
        for declared in TYPED_SPELLINGS:
            with self.subTest(type=declared):
                question = typed() if declared is None else typed(type=declared)
                self.assertEqual(chat._card_type(question), "short-answer")
                self.assertFalse(chat._is_choice_question(question))

    def test_short_answer_with_a_stray_options_list_stays_typed(self):
        for declared in ("Short Answer", " short-answer ", "SHORT_ANSWER"):
            with self.subTest(type=declared):
                question = typed(type=declared, answers=["x", "y"])

                self.assertEqual(chat._card_type(question), "short-answer")
                self.assertFalse(chat._is_choice_question(question))

    def test_a_choice_type_with_no_options_is_not_a_question_that_can_be_asked(self):
        for declared in ("multiple-choice", "Multiple Choice", "multiple_choice", " Multiple-Choice "):
            with self.subTest(type=declared):
                question = typed(type=declared)

                self.assertFalse(chat._is_usable_quiz(quiz_of(question)))
                self.assertFalse(chat._is_usable_quiz(quiz_of(mc(), question)))

    def test_every_usable_spelling_is_usable(self):
        for declared in CHOICE_SPELLINGS:
            with self.subTest(choice=declared):
                question = mc() if declared is None else mc(type=declared)
                self.assertTrue(chat._is_usable_quiz(quiz_of(question)))
        for declared in TYPED_SPELLINGS:
            with self.subTest(typed=declared):
                question = typed() if declared is None else typed(type=declared)
                self.assertTrue(chat._is_usable_quiz(quiz_of(question)))

    def test_a_choice_question_still_needs_a_key_that_points_at_an_option(self):
        for declared in ("Multiple Choice", None):
            with self.subTest(type=declared):
                bad = mc(correct="7") if declared is None else mc(type=declared, correct="7")
                self.assertFalse(chat._is_usable_quiz(quiz_of(bad)))

    def test_the_parser_leaves_the_words_the_model_wrote(self):
        raw = json.dumps({"test": {"q1": mc(type="Multiple Choice"), "q2": typed(type="Short Answer")}})

        parsed = chat._parse_quiz_json(raw)

        self.assertEqual(parsed["test"]["q1"]["type"], "Multiple Choice")
        self.assertEqual(parsed["test"]["q2"]["type"], "Short Answer")


class StudentCopyTests(SimpleTestCase):
    def test_the_student_copy_carries_the_standard_type_for_every_question(self):
        quiz = quiz_of(
            mc(), mc(type="Multiple Choice"), mc(type="true-false"), mc(type=5),
            typed(), typed(type="Short Answer"), typed(type="short_answer"), typed(type=None),
        )

        shown = chat._redact_quiz(quiz)["test"]

        self.assertEqual(
            [shown[f"q{i}"]["type"] for i in range(1, 9)],
            ["multiple-choice"] * 4 + ["short-answer"] * 4)

    def test_it_is_still_an_allowlist_that_sends_no_key(self):
        question = mc(type="Multiple Choice", explanation="4", answer="4", solution="four")

        shown = chat._redact_quiz(quiz_of(question))["test"]["q1"]

        self.assertEqual(set(shown), {"question", "type", "answers"})
        self.assertEqual(shown["answers"], ["3", "4", "5"])

    def test_a_typed_question_sends_no_options(self):
        shown = chat._redact_quiz(quiz_of(typed(type="Short Answer")))["test"]["q1"]

        self.assertEqual(shown, {"question": "What is 3 + 3?", "type": "short-answer"})

    def test_an_entry_that_is_not_a_question_passes_through_untouched(self):
        # The parser lets one through (the usable check refuses the quiz);
        # a stored quiz or a staff reload can still hold it.
        quiz = {"test": {"q1": "oops", "q2": mc(type="Multiple Choice")}}

        shown = chat._with_card_types(quiz)

        self.assertEqual(shown["test"]["q1"], "oops")
        self.assertEqual(shown["test"]["q2"]["type"], "multiple-choice")

    def test_the_quiz_sent_back_after_grading_carries_the_standard_type_and_the_key(self):
        quiz = quiz_of(mc(type="Multiple Choice"), typed(type="Short Answer"))

        shown = chat._with_card_types(quiz)

        self.assertEqual(shown["test"]["q1"]["type"], "multiple-choice")
        self.assertEqual(shown["test"]["q2"]["type"], "short-answer")
        self.assertEqual(shown["test"]["q1"]["correct"], "1")
        self.assertEqual(quiz["test"]["q1"]["type"], "Multiple Choice")  # the original is left alone


class GradingTests(MasteryPilotTestCase):
    def setUp(self):
        self.student = self.make_student("type_student")
        self.client.force_login(self.student)
        self.session = self.make_session(self.student)
        self.set_active_session(self.session)

    def grade(self, answers):
        return self.client.post(
            reverse("api_grade_quiz"),
            data=json.dumps({"answers": answers, "session_id": str(self.session.id)}),
            content_type="application/json")

    def test_the_right_radio_is_right_whatever_the_type_is_spelled(self):
        for declared in CHOICE_SPELLINGS:
            with self.subTest(type=declared):
                Quiz.objects.filter(session=self.session).delete()
                question = mc() if declared is None else mc(type=declared)
                self.make_quiz(self.session, {"q1": question})

                body = self.grade({"q1": "2"}).json()

                self.assertEqual(json.loads(body["model_text"])["q1"], "correct")

    def test_a_wrong_radio_is_still_wrong_and_shows_the_option_text(self):
        self.make_quiz(self.session, {"q1": mc(type="Multiple Choice")})

        body = self.grade({"q1": "1"}).json()

        self.assertEqual(
            json.loads(body["model_text"])["q1"], "incorrect: Your answer: 3. Correct: 4")

    def test_a_typed_answer_is_right_whatever_the_type_is_spelled(self):
        for declared in TYPED_SPELLINGS:
            with self.subTest(type=declared):
                Quiz.objects.filter(session=self.session).delete()
                question = typed() if declared is None else typed(type=declared)
                self.make_quiz(self.session, {"q1": question})

                body = self.grade({"q1": "6"}).json()

                self.assertEqual(json.loads(body["model_text"])["q1"], "correct")

    def test_a_typed_numeric_answer_is_not_read_as_an_option_number(self):
        # The #39 rule, with a spelling it did not know: "2" typed is the text 2.
        self.make_quiz(self.session, {"q1": typed(type="Short Answer", correct="2")})

        body = self.grade({"q1": "2"}).json()

        self.assertEqual(json.loads(body["model_text"])["q1"], "correct")

    def test_a_mixed_quiz_in_odd_spellings_is_fully_gradable(self):
        quiz = self.make_quiz(self.session, {
            "q1": mc(), "q2": mc(type="Multiple Choice"), "q3": typed(), "q4": typed(type="short_answer")})

        body = self.grade({"q1": "2", "q2": "2", "q3": "6", "q4": "6"}).json()

        quiz.refresh_from_db()
        self.assertEqual((quiz.earned_pts, quiz.possible_pts), (4.0, 4.0))
        self.assertEqual({row["qid"]: row["is_correct"] for row in body["items"]},
                         {"q1": True, "q2": True, "q3": True, "q4": True})

    def test_the_quiz_sent_back_after_grading_has_the_standard_types(self):
        self.make_quiz(self.session, {"q1": mc(type="Multiple Choice"), "q2": typed()})

        body = self.grade({"q1": "2", "q2": "6"}).json()

        self.assertEqual(
            [body["quiz"][qid]["type"] for qid in ("q1", "q2")], ["multiple-choice", "short-answer"])

    def test_the_stored_quiz_keeps_the_words_the_model_wrote(self):
        quiz = self.make_quiz(self.session, {"q1": mc(type="Multiple Choice")})

        self.grade({"q1": "2"})

        quiz.refresh_from_db()
        self.assertEqual(quiz.quiz_json["test"]["q1"]["type"], "Multiple Choice")
        self.assertEqual(QuizAnswer.objects.filter(quiz=quiz).count(), 1)

    def test_shuffling_keeps_the_key_with_its_option_for_every_choice_spelling(self):
        for declared in ("Multiple Choice", "true-false", None):
            for seed in range(20):
                with self.subTest(type=declared, seed=seed):
                    question = mc() if declared is None else mc(type=declared)

                    shuffled = chat.shuffle_quiz(quiz_of(question), random.Random(seed))["test"]["q1"]

                    self.assertEqual(shuffled["answers"][int(shuffled["correct"])], "4")


class LiveAndReloadTests(MasteryPilotTestCase):
    """What a student's browser is sent, live and on reload, for odd spellings."""

    ODD = {"title": "T", "test": {
        "q1": mc(type="Multiple Choice"),
        "q2": typed(type="Short Answer"),
        "q3": mc(),
        "q4": typed(type="short_answer"),
    }}

    def setUp(self):
        self.teacher = self.make_teacher("type_teacher")
        self.student = self.make_student("type_live_student", teacher=self.teacher.teacherprofile)
        self.client.force_login(self.student)
        self.session = self.make_session(self.student)
        self.set_active_session(self.session)
        self.bootstrap_session(self.session)

    def ask(self, raw):
        with LoadedModel(Scripted(raw)):
            response = self.client.post(
                reverse("api_chat"), data=json.dumps({"message": "quiz me"}),
                content_type="application/json")
        return response.json()

    def test_a_live_quiz_is_sent_with_the_standard_type_and_no_key(self):
        body = self.ask(json.dumps(self.ODD))

        self.assertFalse(body.get("error"), body)
        sent = json.loads(body["model_text"])["test"]
        self.assertEqual([sent[q]["type"] for q in ("q1", "q2", "q3", "q4")],
                         ["multiple-choice", "short-answer", "multiple-choice", "short-answer"])
        self.assertNotIn("correct", body["model_text"])
        self.assertNotIn("answers", sent["q2"])

    def test_a_live_quiz_is_stored_in_the_model_s_own_words_and_can_be_answered_in_full(self):
        self.ask(json.dumps(self.ODD))
        (quiz,) = Quiz.objects.filter(session=self.session)
        test = quiz.quiz_json["test"]
        self.assertEqual(test["q1"]["type"], "Multiple Choice")
        answers = {
            "q1": str(int(test["q1"]["correct"]) + 1), "q2": "6",
            "q3": str(int(test["q3"]["correct"]) + 1), "q4": "6"}

        body = self.client.post(
            reverse("api_grade_quiz"),
            data=json.dumps({"answers": answers, "session_id": str(self.session.id)}),
            content_type="application/json").json()

        quiz.refresh_from_db()
        self.assertEqual((quiz.earned_pts, quiz.possible_pts), (4.0, 4.0))
        self.assertTrue(all(row["is_correct"] for row in body["items"]))

    def messages(self, viewer, session):
        self.client.force_login(viewer)
        response = self.client.get(reverse("api_session_messages", args=[session.id]))
        self.assertEqual(response.status_code, 200)
        return response.json()["messages"]

    def stored_quiz_chat(self, owner, raw, quiz_json):
        section = Section.objects.get(teacher=self.teacher.teacherprofile)
        session = self.make_session(owner, section=section)
        self.bootstrap_session(session)
        self.make_chat(session, "user", "quiz me")
        self.make_chat(session, "assistant", raw)
        quiz = Quiz.objects.create(session=session, status="active", quiz_json=quiz_json)
        return session, quiz

    def test_an_old_stored_quiz_reloads_as_a_card_that_can_be_answered(self):
        raw = json.dumps(self.ODD)
        session, quiz = self.stored_quiz_chat(self.student, raw, self.ODD)

        messages = self.messages(self.student, session)

        quiz_message = next(m for m in messages if m["role"] == "assistant" and m["text"].startswith("{"))
        self.assertEqual(quiz_message["quiz_id"], str(quiz.id))  # still paired with its quiz
        shown = json.loads(quiz_message["text"])["test"]
        self.assertEqual([shown[q]["type"] for q in ("q1", "q2", "q3", "q4")],
                         ["multiple-choice", "short-answer", "multiple-choice", "short-answer"])
        self.assertNotIn("correct", quiz_message["text"])

    def test_an_answered_quiz_reloads_with_the_standard_types_and_its_key(self):
        raw = json.dumps(self.ODD)
        session, quiz = self.stored_quiz_chat(self.student, raw, self.ODD)
        self.client.post(
            reverse("api_grade_quiz"),
            data=json.dumps({"answers": {"q1": "1"}, "session_id": str(session.id)}),
            content_type="application/json")

        messages = self.messages(self.student, session)

        quiz_message = next(m for m in messages if m["role"] == "assistant" and m["text"].startswith("{"))
        shown = json.loads(quiz_message["text"])["test"]
        self.assertEqual(shown["q1"]["type"], "multiple-choice")
        self.assertEqual(shown["q2"]["type"], "short-answer")
        self.assertEqual(shown["q1"]["correct"], "1")

    def test_a_teacher_reading_the_chat_sees_the_standard_types_and_the_key(self):
        raw = json.dumps(self.ODD)
        session, quiz = self.stored_quiz_chat(self.student, raw, self.ODD)

        messages = self.messages(self.teacher, session)

        quiz_message = next(m for m in messages if m["role"] == "assistant" and m["text"].startswith("{"))
        shown = json.loads(quiz_message["text"])["test"]
        self.assertEqual(shown["q1"]["type"], "multiple-choice")
        self.assertEqual(shown["q1"]["correct"], "1")


class CardDrawsEveryQuestionTests(SimpleTestCase):
    """What the page's card (run under Node) makes of what the server sends."""

    def test_every_question_gets_an_input_whatever_its_type_was_spelled(self):
        quiz = quiz_of(
            mc(), mc(type="Multiple Choice"), mc(type="true-false"), mc(type=5),
            typed(), typed(type="Short Answer"), typed(type="short_answer"), typed(type=None),
        )
        sent = chat._redact_quiz(quiz)["test"]

        out = run_card(BUILD + """
        console.log(JSON.stringify({
          fieldsets: byTag(form, "FIELDSET").length,
          radios: byTag(form, "INPUT").filter(i => i.type === "radio").length,
          text: byTag(form, "INPUT").filter(i => i.type === "text").length,
          count: byClass(form, "quiz-count")[0].textContent,
        }));
        """, {"quiz": sent, "title": "T"})

        self.assertEqual(out["fieldsets"], 8)
        self.assertEqual(out["radios"], 4 * 3)
        self.assertEqual(out["text"], 4)
        self.assertEqual(out["count"], "0 of 8 answered")
