"""A quiz's answer never leaves the server early, whatever the model calls it.

#42 removed `correct` from what a student is sent. The model also writes the
answer as `answer`, `correct_answer`, `explanation`, `solution` and more, and
those went to the browser untouched, live and on reload. Now the student's copy
is built from a list of what the card draws (title, question text, type,
options) and everything else stays on the server. These tests pin:

* no field outside that list reaches the owner of a quiz before they answer it,
  on the live reply and on reload, for a student and for a teacher's own chat;
* an option that is not text (where a key can hide) is never sent and makes a
  new quiz unusable;
* a reply the server cannot read as a quiz is withheld when it names an answer
  field, whichever of the known names and spellings it uses;
* nothing that needs the key is broken: grading, the result card, the stored
  quiz and what staff see of someone else's chat.
"""

import json

from django.test import SimpleTestCase
from django.urls import reverse

from ..models import Chat as DBChat, Quiz, Section
from ..views import chat
from .base import MasteryPilotTestCase
from .test_chat import LoadedModel
from .test_quiz_shapes import Scripted

MARK = "SECRET-"
# The other names the model has been seen to give an answer key, plus the bare
# "key". `correct` itself is pinned by test_quiz_shapes and test_quiz_integrity.
FIELDS = [
    "answer", "correct_answer", "correctAnswer", "answer_key",
    "right_answer", "solution", "explanation", "rationale", "correct_option",
    "correct_index", "key",
]


def question_with(field, **extra):
    """A multiple-choice question that also carries *field*, marked."""
    question = {"question": "What is 2 + 2?", "type": "multiple-choice",
                "answers": ["3", "4", "5"], "correct": "1", field: MARK + field}
    question.update(extra)
    return question


def quiz_with(field):
    return {"title": "Adding", "test": {"q1": question_with(field)}}


def short_answer_with(field):
    """A short-answer question that carries *field* beside its real `correct`.

    A short answer with no `correct` at all is not a usable quiz (see
    test_quiz_short_answer_key), so a card is only ever drawn for this one.
    """
    return {"test": {"q1": {"question": "What is 3 + 3?", "type": "short-answer",
                            "correct": "6", field: MARK + field}}}


def beside_the_question(field):
    """A stray non-question entry next to q1 under `test`."""
    return {"test": {"q1": {"question": "What is 2 + 2?", "type": "multiple-choice",
                            "answers": ["3", "4", "5"], "correct": "1"},
                     field: MARK + field}}


def object_options(field):
    """Options written as objects, one carrying *field*."""
    return {"test": {"q1": {"question": "What is 2 + 2?", "type": "multiple-choice",
                            "correct": "1",
                            "answers": [{"text": "3"}, {"text": "4", field: MARK + field}]}}}


class RedactionKeepsOnlyWhatTheCardDrawsTests(SimpleTestCase):
    def test_no_answer_field_survives_on_a_question(self):
        for field in FIELDS:
            with self.subTest(field):
                shown = chat._redact_quiz(quiz_with(field))

                self.assertNotIn(MARK, json.dumps(shown))
                self.assertEqual(shown, {
                    "title": "Adding",
                    "test": {"q1": {"question": "What is 2 + 2?", "type": "multiple-choice",
                                    "answers": ["3", "4", "5"]}},
                })

    def test_a_field_the_model_has_not_been_seen_to_use_is_dropped_too(self):
        shown = chat._redact_quiz({"test": {"q1": question_with("the_one_after_that")}})

        self.assertNotIn(MARK, json.dumps(shown))

    def test_entries_under_test_that_are_not_questions_are_dropped(self):
        for field in FIELDS:
            with self.subTest(field):
                shown = chat._redact_quiz(beside_the_question(field))

                self.assertEqual(list(shown["test"]), ["q1"])
                self.assertNotIn(MARK, json.dumps(shown))

    def test_an_option_that_is_not_text_is_blanked_and_the_list_keeps_its_length(self):
        for field in FIELDS:
            with self.subTest(field):
                shown = chat._redact_quiz(object_options(field))

                self.assertEqual(shown["test"]["q1"]["answers"], ["", ""])
                self.assertNotIn(MARK, json.dumps(shown))

    def test_text_and_number_options_are_kept_as_they_are(self):
        quiz = {"test": {"q1": {"question": "Pick", "type": "multiple-choice",
                                "answers": ["a", 2, 3.5], "correct": "0"}}}

        self.assertEqual(chat._redact_quiz(quiz)["test"]["q1"]["answers"], ["a", 2, 3.5])

    def test_a_true_or_false_or_nested_option_is_blanked(self):
        quiz = {"test": {"q1": {"question": "Pick", "type": "multiple-choice",
                                "answers": [True, None, ["4"], "ok"], "correct": "3"}}}

        self.assertEqual(chat._redact_quiz(quiz)["test"]["q1"]["answers"], ["", "", "", "ok"])

    def test_a_question_that_is_text_only_keeps_its_text(self):
        shown = chat._redact_quiz(short_answer_with("answer"))

        self.assertEqual(shown, {"test": {"q1": {"question": "What is 3 + 3?", "type": "short-answer"}}})

    def test_a_title_that_is_not_text_is_dropped(self):
        shown = chat._redact_quiz({"title": {"answer": MARK}, "test": {"q1": {"question": "x"}}})

        self.assertNotIn("title", shown)
        self.assertNotIn(MARK, json.dumps(shown))

    def test_a_question_field_that_is_not_text_is_dropped(self):
        shown = chat._redact_quiz({"test": {"q1": {"question": {"answer": MARK}, "type": ["x"]}}})

        # No text for the question; the type is the standard one, never the model's value.
        self.assertEqual(shown, {"test": {"q1": {"type": "short-answer"}}})
        self.assertNotIn(MARK, json.dumps(shown))

    def test_the_original_is_left_alone(self):
        original = quiz_with("explanation")

        chat._redact_quiz(original)

        self.assertEqual(original, quiz_with("explanation"))

    def test_something_that_is_not_a_quiz_comes_back_empty(self):
        for value in (None, "text", [1], 3):
            with self.subTest(value=value):
                self.assertEqual(chat._redact_quiz(value), {})


class UsableQuizTests(SimpleTestCase):
    def test_options_that_are_objects_are_not_a_usable_quiz(self):
        self.assertFalse(chat._is_usable_quiz(object_options("answer")))

    def test_options_that_are_text_or_numbers_are_usable(self):
        quiz = {"test": {"q1": {"question": "Pick", "type": "multiple-choice",
                                "answers": ["a", 2], "correct": "1"}}}

        self.assertTrue(chat._is_usable_quiz(quiz))

    def test_extra_fields_do_not_make_a_quiz_unusable(self):
        self.assertTrue(chat._is_usable_quiz(quiz_with("explanation")))


class UnreadableAnswerFieldTests(SimpleTestCase):
    def test_every_known_name_in_text_that_is_not_a_quiz_is_noticed(self):
        for field in FIELDS:
            if field == "key":
                continue
            for style, text in {
                "cut off": '{"test": {"q1": {"question": "x", "%s": "1"' % field,
                "no quiz inside": '{"%s": "1"}' % field,
                "single quotes": "{'oops': {'%s': 1" % field,
                "unquoted": '{test: {q1: {question: "x", %s: "1"}}}' % field,
            }.items():
                with self.subTest(field, style=style):
                    self.assertTrue(chat._carries_answer_key(text))

    def test_the_spelling_does_not_matter(self):
        for text in ('{"CorrectAnswer": "1"', '{"correct answer": "1"', '{"Correct-Answer": "1"',
                     '{"EXPLANATION": "1"', '{"answerKey": "1"', '{"correctOption": 1'):
            with self.subTest(text):
                self.assertTrue(chat._carries_answer_key(text))

    def test_a_key_in_a_reply_that_is_not_a_quiz_is_a_failed_reply_live(self):
        for field in FIELDS:
            if field == "key":
                continue
            with self.subTest(field):
                self.assertTrue(chat._is_unusable_quiz_reply('{"test": {"q1": {"%s": "1"' % field))

    def test_ordinary_words_and_json_without_an_answer_name_are_left_alone(self):
        for text in (
            "Yes, the answer: 4 is right.",
            "An explanation: add the tops.",
            "The set {1, 2} is small, and the solution: yes.",
            '{"key": "value"}',
            '{"name": "Sam", "keyword": "x"}',
            '{"answers_given": 3',
            "the correctness: high",
            r"Half is \frac{1}{2}, solution: x = 2",
            r"Use \sqrt{x}, explanation: it is the root",
            "Step 1, then {a}, answer: 5",
            "He said {hi}, rationale: none",
            'The "Answer": 5',
            "the 'solution': x = 3",
            'A good "Explanation": add the tops.',
            "Here is the \"rationale\": it adds up.",
        ):
            with self.subTest(text):
                self.assertFalse(chat._carries_answer_key(text))

    def test_a_quiz_that_can_be_read_is_never_withheld_by_name(self):
        for field in FIELDS:
            with self.subTest(field):
                self.assertFalse(chat._carries_answer_key(json.dumps(quiz_with(field))))


class AnswerFieldsNeverReachTheBrowserTests(MasteryPilotTestCase):
    def setUp(self):
        self.teacher = self.make_teacher("field_teacher")
        self.student = self.make_student("field_student", teacher=self.teacher.teacherprofile)
        self.section = Section.objects.get(teacher=self.teacher.teacherprofile)

    def chat_with(self, user, reply, message="quiz me"):
        session = self.make_session(user)
        self.bootstrap_session(session)
        self.client.force_login(user)
        self.set_active_session(session)
        with LoadedModel(Scripted(reply)):
            response = self.client.post(
                reverse("api_chat"), data=json.dumps({"message": message}),
                content_type="application/json")
        return session, response.json()

    def stored_reply(self, owner, raw, in_class=False):
        session = self.make_session(owner, section=self.section if in_class else None)
        self.bootstrap_session(session)
        self.make_chat(session, "user", "quiz me")
        self.make_chat(session, "assistant", raw)
        return session

    def messages(self, viewer, session):
        self.client.force_login(viewer)
        response = self.client.get(reverse("api_session_messages", args=[session.id]))
        self.assertEqual(response.status_code, 200)
        return response.json()["messages"]

    # Live reply

    def test_a_new_quiz_is_sent_without_any_answer_field(self):
        for field in FIELDS:
            for name, build in (("multiple choice", quiz_with), ("short answer", short_answer_with)):
                with self.subTest(field, kind=name):
                    session, body = self.chat_with(self.student, json.dumps(build(field)))

                    self.assertFalse(body.get("error"), body)
                    self.assertNotIn(MARK, body["model_text"])
                    self.assertNotIn(field, json.loads(body["model_text"])["test"]["q1"])
                    self.assertEqual(Quiz.objects.filter(session=session).count(), 1)

    def test_the_stored_quiz_and_message_keep_every_field(self):
        session, body = self.chat_with(self.student, json.dumps(quiz_with("explanation")))

        stored = DBChat.objects.filter(session=session, role="assistant").last().message
        quiz = Quiz.objects.get(session=session)
        self.assertIn(MARK + "explanation", stored)
        self.assertEqual(quiz.quiz_json["test"]["q1"]["explanation"], MARK + "explanation")
        self.assertIn("correct", quiz.quiz_json["test"]["q1"])

    def test_options_written_as_objects_are_a_failed_reply_not_a_card(self):
        for field in FIELDS:
            with self.subTest(field):
                raw = json.dumps(object_options(field))

                session, body = self.chat_with(self.student, raw)

                self.assertTrue(body.get("error"))
                self.assertEqual(body["model_text"], chat.QUIZ_FAILED_MESSAGE)
                self.assertFalse(Quiz.objects.filter(session=session).exists())
                self.assertFalse(DBChat.objects.filter(session=session, role="assistant", message=raw).exists())

    def test_an_answer_field_in_text_the_server_cannot_read_is_a_failed_reply(self):
        for field in FIELDS:
            if field == "key":
                continue
            with self.subTest(field):
                raw = '{"test": {"q1": {"question": "What is 2 + 2?", "%s": "4"' % field

                session, body = self.chat_with(self.student, raw)

                self.assertTrue(body.get("error"))
                self.assertEqual(body["model_text"], chat.QUIZ_FAILED_MESSAGE)

    # Reload

    def test_a_stored_quiz_reloads_without_any_answer_field_for_its_owner(self):
        builds = (quiz_with, short_answer_with, beside_the_question, object_options)
        for field in FIELDS:
            for build in builds:
                for owner_name, owner in (("student", self.student), ("teacher in a test chat", self.teacher)):
                    with self.subTest(field, build=build.__name__, owner=owner_name):
                        session = self.stored_reply(owner, json.dumps(build(field)))

                        text = self.messages(owner, session)[-1]["text"]

                        self.assertNotIn(MARK, text)

    def test_a_stored_answer_field_in_unreadable_text_is_withheld_from_its_owner(self):
        for field in FIELDS:
            if field == "key":
                continue
            with self.subTest(field):
                raw = '{"test": {"q1": {"question": "What is 2 + 2?", "%s": "4"' % field
                session = self.stored_reply(self.student, raw, in_class=True)

                self.assertEqual(self.messages(self.student, session)[-1]["text"],
                                 chat.UNREADABLE_QUIZ_MESSAGE)
                self.assertEqual(self.messages(self.teacher, session)[-1]["text"], raw)

    # What still needs the key

    def test_staff_reading_a_students_chat_still_see_every_field(self):
        for field in FIELDS:
            with self.subTest(field):
                session = self.stored_reply(self.student, json.dumps(quiz_with(field)), in_class=True)

                text = self.messages(self.teacher, session)[-1]["text"]

                self.assertEqual(json.loads(text)["test"]["q1"][field], MARK + field)

    def test_a_quiz_with_answer_fields_grades_and_shows_its_result(self):
        session, body = self.chat_with(self.student, json.dumps(quiz_with("explanation")))
        right = int(Quiz.objects.get(session=session).quiz_json["test"]["q1"]["correct"]) + 1

        graded = self.client.post(
            reverse("api_grade_quiz"),
            data=json.dumps({"session_id": str(session.id), "answers": {"q1": str(right)}}),
            content_type="application/json").json()

        self.assertEqual(graded["items"][0]["is_correct"], True)
        self.assertEqual(graded["items"][0]["correct_answer"], "4")
        # Answered, the whole stored quiz comes back, as before.
        self.assertEqual(graded["quiz"]["q1"]["explanation"], MARK + "explanation")

    def test_an_answered_quiz_reloads_in_full_for_its_owner(self):
        session, body = self.chat_with(self.student, json.dumps(quiz_with("explanation")))
        right = int(Quiz.objects.get(session=session).quiz_json["test"]["q1"]["correct"]) + 1
        self.client.post(
            reverse("api_grade_quiz"),
            data=json.dumps({"session_id": str(session.id), "answers": {"q1": str(right)}}),
            content_type="application/json")

        text = self.messages(self.student, session)[-1]["text"]

        self.assertEqual(json.loads(text)["test"]["q1"]["explanation"], MARK + "explanation")

    def test_a_normal_quiz_is_sent_exactly_as_before(self):
        quiz = {"title": "Adding", "test": {
            "q1": {"question": "What is 2 + 2?", "type": "multiple-choice",
                   "answers": ["3", "4", "5"], "correct": "1"},
            "q2": {"question": "What is 3 + 3?", "type": "short-answer", "correct": "6"}}}

        session, body = self.chat_with(self.student, json.dumps(quiz))

        sent = json.loads(body["model_text"])
        self.assertEqual(sent["title"], "Adding")
        self.assertEqual(sent["test"]["q2"], {"question": "What is 3 + 3?", "type": "short-answer"})
        self.assertEqual(sorted(sent["test"]["q1"]), ["answers", "question", "type"])
