"""A quiz is a quiz however the model wrote it, and its answer key never leaves early.

The model is asked for {"test": {"q1": ...}} and sometimes writes the same quiz
another way: the questions in a list, under "quiz" or "questions", the whole
quiz wrapped in a string, a raw newline inside a question. The chat pages are
forgiving and drew a card from those; the server only knew the one form, so it
did not recognise the rest and sent them on with `correct` still in them.

Now the server alone decides what a quiz is and sends one normalized form, and
the pages draw a card only from that form. These tests pin both halves:

* the server reads every way the model writes a quiz as the same quiz;
* no reply and no stored message reaches its owner with an answer key in it,
  whatever its shape, even one the server cannot read at all;
* a page draws a card only from text the server would send, so it can never
  draw one the server did not redact (run for real under Node when installed).
"""

import json
import shutil
import subprocess
from pathlib import Path
from unittest import SkipTest

from django.test import SimpleTestCase
from django.urls import reverse

from ..models import Chat as DBChat, Quiz, Section
from ..views import chat
from .base import FakeAdapter, MasteryPilotTestCase
from .test_chat import LoadedModel

TEMPLATES = Path(__file__).resolve().parents[1] / "templates"
NODE = shutil.which("node")

MC = {"question": "What is 2 + 2?", "type": "multiple-choice",
      "answers": ["3", "4", "5"], "correct": "1"}
SHORT = {"question": "What is 3 + 3?", "type": "short-answer", "correct": "6"}
FLAT = {"q1": MC, "q2": SHORT}
CANONICAL = {"test": FLAT}

# Every way the model has been seen to write the quiz above, and the two
# damaged-JSON ways the pages used to repair.
SHAPES = {
    "standard": json.dumps({"test": FLAT}),
    "questions as a list": json.dumps({"questions": [MC, SHORT]}),
    "test as a list": json.dumps({"test": [MC, SHORT]}),
    "quiz as a list": json.dumps({"quiz": [MC, SHORT]}),
    "quiz as an object": json.dumps({"quiz": FLAT}),
    "questions as an object": json.dumps({"questions": FLAT}),
    "test wrapped in a string": json.dumps({"test": json.dumps(FLAT)}),
    "quiz wrapped in a string": json.dumps({"quiz": json.dumps(FLAT)}),
    "list wrapped in a string": json.dumps({"questions": json.dumps([MC, SHORT])}),
    "wrapper inside a wrapper": json.dumps({"quiz": {"questions": [MC, SHORT]}}),
    "flat q1 q2 keys": json.dumps(FLAT),
    "fenced, with talk around it": "Here you go:\n```json\n" + json.dumps(CANONICAL) + "\n```\nGood luck!",
    "talk around it, no fence": "Sure! " + json.dumps(CANONICAL) + " Let me know.",
    "raw newline inside a string": json.dumps(CANONICAL).replace("What is 2", "What is\n2"),
    "raw tab inside a string": json.dumps(CANONICAL).replace("What is 2", "What\tis 2"),
    "trailing commas": '{"test": {"q1": {"question": "What is 2 + 2?", "type": "short-answer", '
                       '"correct": "4",}, "q2": {"question": "What is 3 + 3?", "type": "short-answer", '
                       '"correct": "6",},},}',
    "single quotes": "{'test': {'q1': {'question': 'What is 2 + 2?', 'type': 'short-answer', "
                     "'correct': '4'}, 'q2': {'question': 'What is 3 + 3?', 'type': 'short-answer', "
                     "'correct': '6'}}}",
    "single quotes and an apostrophe": "{'test': {'q1': {'question': \"What's 2 + 2?\", "
                                       "'type': 'short-answer', 'correct': '4'}}}",
}

# Text that is not a quiz and has no key: left exactly as it is.
NOT_QUIZZES = {
    "prose with one question key": '{"question": "why"}',
    "a q-word key that is not q1": json.dumps({"quote": {"text": "Practice makes perfect", "by": "Sam"}}),
    "questions that are only text": json.dumps({"test": {"q1": "hello"}}),
    "a list of strings": json.dumps({"questions": ["What is 2 + 2?", "Why?"]}),
    "empty wrapper": json.dumps({"test": []}),
    "plain words": "Let's add the fractions first.",
    "prose that says correct": "Yes, correct: 8 is the sum.",
    "prose with braces that says correct": "The set {1, 2} is small, and correct: yes.",
    "a number": "42",
}

# Not a quiz this module can read, yet it carries an answer key.
UNREADABLE_WITH_KEY = {
    "cut off": '{"test": {"q1": {"question": "What is 2 + 2?", "correct": "1"',
    "no quiz inside": '{"answer": {"correct": "1"}}',
    "key inside an unreadable string": '{"test": "{\\"q1\\": {\\"correct\\": \\"1\\"} oops"}',
    "single-quoted key": "{'oops': {'correct': 1",
    "a bare list of questions": json.dumps([MC, SHORT]),
    "keys without quotes": '{test: {q1: {question: "What is 2 + 2?", correct: "1"}}}',
    "very deep nesting": '{"test": {"q1": {"question": "x", "correct": "1", "deep": '
                         + '{"a": ' * 600 + "1" + "}" * 600 + "}}}",
    "nesting just over the limit": '{"test": {"q1": {"question": "x", "correct": "1", "deep": '
                                   + '{"a": ' * 25 + "1" + "}" * 25 + "}}}",
}


def sent_as(raw):
    """The quiz the server sends for *raw*: normalized, answer key removed."""
    return json.dumps(chat._redact_quiz(chat._parse_quiz_json(raw)), ensure_ascii=False)


def server_sends(raw):
    """The text a student's page gets for *raw*, live or on reload."""
    if chat._parse_quiz_json(raw):
        return sent_as(raw)
    if chat._carries_answer_key(raw):
        return chat.UNREADABLE_QUIZ_MESSAGE
    return raw


class QuizShapeParsingTests(SimpleTestCase):
    def test_every_way_of_writing_a_quiz_is_the_same_quiz(self):
        for name, raw in SHAPES.items():
            with self.subTest(name):
                parsed = chat._parse_quiz_json(raw)

                self.assertIsNotNone(parsed)
                self.assertEqual(list(parsed), ["test"])
                self.assertTrue(all("correct" in q for q in parsed["test"].values()))
                if "apostrophe" in name:
                    self.assertEqual(parsed["test"]["q1"]["question"], "What's 2 + 2?")
                else:
                    self.assertEqual(sorted(parsed["test"]), ["q1", "q2"])
                    self.assertEqual(parsed["test"]["q2"], SHORT)

    def test_lists_are_numbered_q1_q2_in_order(self):
        parsed = chat._parse_quiz_json(SHAPES["questions as a list"])

        self.assertEqual(parsed, CANONICAL)

    def test_a_title_is_kept_wherever_it_sits(self):
        for name, raw in {
            "beside the list": json.dumps({"title": "Adding", "questions": [MC, SHORT]}),
            "beside the wrapper": json.dumps({"title": "Adding", "test": FLAT}),
            "inside the wrapper": json.dumps({"quiz": {"title": "Adding", "questions": [MC, SHORT]}}),
            "beside flat keys": json.dumps({"title": "Adding", **FLAT}),
        }.items():
            with self.subTest(name):
                self.assertEqual(chat._parse_quiz_json(raw), {"title": "Adding", "test": FLAT})

    def test_a_canonical_quiz_parses_to_itself(self):
        # Pairing a message with its Quiz row compares these for equality.
        for stored in (CANONICAL, {"title": "Adding", "test": FLAT}):
            with self.subTest(stored):
                self.assertEqual(chat._parse_quiz_json(json.dumps(stored)), stored)

    def test_what_is_not_a_quiz_is_not_one(self):
        for name, raw in NOT_QUIZZES.items():
            with self.subTest(name):
                self.assertIsNone(chat._parse_quiz_json(raw))
                self.assertFalse(chat._carries_answer_key(raw))

    def test_an_answer_key_with_no_quiz_around_it_is_noticed(self):
        for name, raw in UNREADABLE_WITH_KEY.items():
            with self.subTest(name):
                self.assertIsNone(chat._parse_quiz_json(raw))
                self.assertTrue(chat._carries_answer_key(raw))

    def test_a_quiz_is_never_reported_as_a_loose_key(self):
        for name, raw in SHAPES.items():
            with self.subTest(name):
                self.assertFalse(chat._carries_answer_key(raw))

    def test_wrappers_nested_past_the_limit_never_carry_a_key_out(self):
        raw = '{"test": ' * 6 + json.dumps(FLAT) + "}" * 6

        if chat._parse_quiz_json(raw) is None:
            self.assertTrue(chat._carries_answer_key(raw))
        else:
            self.assertNotIn("correct", sent_as(raw))

    def test_a_quiz_nested_far_deeper_than_a_quiz_is_not_a_quiz(self):
        # Copying or walking it would raise RecursionError, a 500 on the reply
        # and on every later reload of that chat.
        for depth in (25, 600):
            raw = ('{"test": {"q1": {"question": "x", "correct": "1", "deep": '
                   + '{"a": ' * depth + "1" + "}" * depth + "}}}")
            with self.subTest(depth=depth):
                self.assertIsNone(chat._parse_quiz_json(raw))
                self.assertTrue(chat._carries_answer_key(raw))

    def test_a_normal_quiz_is_nowhere_near_the_depth_limit(self):
        self.assertFalse(chat._too_deep(CANONICAL))
        self.assertTrue(chat._too_deep([[[[[[1]]]]]], limit=3))

    def test_redacting_any_shape_removes_every_key(self):
        for name, raw in SHAPES.items():
            with self.subTest(name):
                self.assertNotIn("correct", sent_as(raw))


class Scripted(FakeAdapter):
    """Answers every request with the same text."""

    def __init__(self, reply):
        super().__init__()
        self.reply = reply

    def send_message(self, model, tokenizer, messages, new_message,
                     ledger=None, waiting_on=None, quiz_result=None, scope=None):
        self.send_message_calls.append(new_message)
        return self.reply, list(messages)


class AnswerKeyNeverReachesBrowserTests(MasteryPilotTestCase):
    def setUp(self):
        self.teacher = self.make_teacher("shape_teacher")
        self.student = self.make_student("shape_student", teacher=self.teacher.teacherprofile)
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

    def test_a_new_quiz_in_any_shape_is_sent_without_its_key_and_can_be_graded(self):
        for name, raw in SHAPES.items():
            if "apostrophe" in name:
                continue  # one question, checked below
            with self.subTest(name):
                session, body = self.chat_with(self.student, raw)

                self.assertFalse(body.get("error"), body)
                self.assertNotIn("correct", body["model_text"])
                sent = json.loads(body["model_text"])
                self.assertEqual(sorted(sent["test"]), ["q1", "q2"])
                self.assertEqual(Quiz.objects.filter(session=session).count(), 1)

    def test_the_apostrophe_quiz_is_one_graded_question(self):
        session, body = self.chat_with(self.student, SHAPES["single quotes and an apostrophe"])

        self.assertFalse(body.get("error"), body)
        self.assertNotIn("correct", body["model_text"])
        self.assertEqual(Quiz.objects.filter(session=session).count(), 1)

    def test_a_quiz_in_a_shape_the_server_cannot_grade_fails_instead_of_leaking(self):
        raw = json.dumps({"questions": [{"question": "", "correct": "1", "answers": ["a", "b"]}]})

        session, body = self.chat_with(self.student, raw)

        self.assertTrue(body.get("error"))
        self.assertEqual(body["model_text"], chat.QUIZ_FAILED_MESSAGE)
        self.assertFalse(DBChat.objects.filter(session=session, role="assistant", message=raw).exists())

    def test_an_answer_key_the_server_cannot_read_is_a_failed_reply(self):
        for name, raw in UNREADABLE_WITH_KEY.items():
            with self.subTest(name):
                session, body = self.chat_with(self.student, raw)

                self.assertTrue(body.get("error"))
                self.assertEqual(body["model_text"], chat.QUIZ_FAILED_MESSAGE)
                self.assertNotIn("correct", body["model_text"])
                self.assertFalse(DBChat.objects.filter(session=session, role="assistant", message=raw).exists())

    def test_a_reply_that_is_not_a_quiz_is_sent_as_it_is(self):
        for name, raw in NOT_QUIZZES.items():
            with self.subTest(name):
                session, body = self.chat_with(self.student, raw, message="why")

                self.assertFalse(body.get("error"), body)
                self.assertEqual(body["model_text"], raw)
                self.assertFalse(Quiz.objects.filter(session=session).exists())

    # Reload

    def test_a_stored_quiz_in_any_shape_reloads_without_its_key_for_its_owner(self):
        for name, raw in SHAPES.items():
            for owner_name, owner in (("student", self.student), ("teacher in a test chat", self.teacher)):
                with self.subTest(name, owner=owner_name):
                    session = self.stored_reply(owner, raw)

                    text = self.messages(owner, session)[-1]["text"]

                    self.assertNotIn("correct", text)
                    self.assertEqual(json.loads(text), json.loads(sent_as(raw)))

    def test_staff_reading_a_students_chat_still_see_the_key_in_the_normal_form(self):
        for name, raw in SHAPES.items():
            with self.subTest(name):
                session = self.stored_reply(self.student, raw, in_class=True)

                text = self.messages(self.teacher, session)[-1]["text"]

                self.assertEqual(json.loads(text), chat._parse_quiz_json(raw))
                self.assertIn("correct", text)

    def test_a_stored_key_the_server_cannot_read_is_withheld_from_its_owner(self):
        for name, raw in UNREADABLE_WITH_KEY.items():
            with self.subTest(name):
                session = self.stored_reply(self.student, raw, in_class=True)

                self.assertEqual(self.messages(self.student, session)[-1]["text"],
                                 chat.UNREADABLE_QUIZ_MESSAGE)
                self.assertEqual(self.messages(self.teacher, session)[-1]["text"], raw)

    def test_a_students_own_message_is_never_withheld(self):
        session = self.make_session(self.student)
        self.bootstrap_session(session)
        typed = 'what does {"correct": 1 mean?'
        self.make_chat(session, "user", typed)

        self.assertEqual(self.messages(self.student, session)[-1]["text"], typed)

    def test_prose_json_is_not_rewritten_into_a_quiz(self):
        session = self.stored_reply(self.student, '{"question": "why"}')

        self.assertEqual(self.messages(self.student, session)[-1]["text"], '{"question": "why"}')


def function_source(source, name):
    """The text of `function name(...) {...}` in *source*, by matching braces."""
    start = source.index(f"function {name}(")
    depth = 0
    for index in range(source.index("{", start), len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[start:index + 1]
    raise AssertionError(f"function {name} never closes")


def pages_draw(template, entry, texts):
    """For each text, whether the page's own quiz reader draws a card from it."""
    if not NODE:
        raise SkipTest("node is not installed, so the page code cannot be run")
    source = (TEMPLATES / template).read_text(encoding="utf-8")
    script = (function_source(source, "tryParseJSON") + "\n" + function_source(source, entry) + "\n"
              + "const texts = JSON.parse(require('fs').readFileSync(0, 'utf8'));\n"
              + f"process.stdout.write(JSON.stringify(texts.map(t => !!{entry}(t))));")
    done = subprocess.run([NODE, "-e", script], input=json.dumps(texts), capture_output=True,
                          text=True, encoding="utf-8", timeout=60)
    if done.returncode != 0:
        raise AssertionError(f"node failed: {done.stderr}")
    return json.loads(done.stdout)


READERS = (("chat.html", "extractQuizObject"), ("chat_history.html", "parseQuizJson"))


class PagesDrawOnlyWhatTheServerSendsTests(SimpleTestCase):
    def test_a_page_draws_a_card_only_from_a_quiz_the_server_recognises_and_sends_as_it_is(self):
        # Text the pages are handed: whatever the server sends for each reply.
        # Raw model text is checked too where the server reads it as a quiz.
        raws = list(SHAPES.values()) + list(NOT_QUIZZES.values())
        texts = raws + [server_sends(raw) for raw in raws + list(UNREADABLE_WITH_KEY.values())]
        for template, entry in READERS:
            for text, draws in zip(texts, pages_draw(template, entry, texts)):
                if draws:
                    with self.subTest(template=template, text=text[:60]):
                        parsed = chat._parse_quiz_json(text)
                        self.assertIsNotNone(parsed)
                        self.assertEqual(json.loads(text), parsed)

    def test_every_quiz_the_server_sends_is_drawn_as_a_card(self):
        texts = [sent_as(raw) for raw in SHAPES.values()]
        for template, entry in READERS:
            with self.subTest(template=template):
                self.assertEqual(pages_draw(template, entry, texts), [True] * len(texts))

    def test_what_is_not_a_quiz_is_not_drawn(self):
        texts = list(NOT_QUIZZES.values())
        for template, entry in READERS:
            with self.subTest(template=template):
                self.assertEqual(pages_draw(template, entry, texts), [False] * len(texts))

    def test_the_pages_do_not_repair_json_themselves(self):
        # Repairing was how a page drew a card from text the server had not read.
        for template, _ in READERS:
            with self.subTest(template=template):
                source = (TEMPLATES / template).read_text(encoding="utf-8")
                self.assertNotIn(".replace(", function_source(source, "tryParseJSON"))

    def test_valid_quiz_text_with_quoted_words_inside_is_read_as_it_is(self):
        quiz = {"test": {"q1": {"question": "Say : 'hello' to Sam", "type": "short-answer"}}}

        for template, entry in READERS:
            with self.subTest(template=template):
                self.assertEqual(pages_draw(template, entry, [json.dumps(quiz)]), [True])
