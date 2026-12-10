"""The quiz title: the tutor names a quiz's topic, and it reaches the quiz card.

The title is a "title" field beside "test" in the quiz JSON. It sits beside
"test" and not inside it because every loop over "test" treats each entry as a
question to grade, so a title inside it would be graded as a question. It is
model text, so the server cleans it (one short line, text only) and a quiz
without one is still a quiz: the card falls back to a heading built from its
size (static/js/quiz-card.js).
"""

import json
import random
import shutil
import subprocess
from pathlib import Path
from unittest import SkipTest

from django.test import SimpleTestCase

from languagemodel import TUTOR_SYSTEM_PROMPT

from ..models import Chat as DBChat, Quiz
from ..views.chat import (
    QUIZ_TITLE_MAX,
    _parse_quiz_json,
    _redact_quiz,
    _try_extract_quiz_json,
    shuffle_quiz,
)
from .test_quiz_integrity import QuizChatTestCase, has_correct_key, quiz_reply

TUTOR = Path(__file__).resolve().parents[1]
STATIC = TUTOR.parent / "static"
SCRIPT = STATIC / "js" / "quiz-card.js"
TEMPLATES = TUTOR / "templates"
NODE = shutil.which("node")


def titled(title, n=3):
    """quiz_reply(n) with a "title" beside "test"."""
    return json.dumps({"title": title, **json.loads(quiz_reply(n))})


class ParsingTests(SimpleTestCase):
    def test_a_title_is_kept_beside_test(self):
        parsed = _parse_quiz_json(titled("Adding fractions"))

        self.assertEqual(parsed["title"], "Adding fractions")
        self.assertEqual(set(parsed["test"]), {"q1", "q2", "q3"})
        self.assertNotIn("title", parsed["test"])

    def test_a_quiz_without_a_title_has_no_title_key(self):
        parsed = _parse_quiz_json(quiz_reply())

        self.assertNotIn("title", parsed)
        self.assertIsNotNone(_try_extract_quiz_json(quiz_reply()))

    def test_a_title_inside_test_is_not_a_question(self):
        reply = json.loads(quiz_reply())
        reply["test"]["title"] = "Doubling"

        parsed = _parse_quiz_json(json.dumps(reply))

        self.assertEqual(parsed["title"], "Doubling")
        self.assertNotIn("title", parsed["test"])
        self.assertIsNotNone(_try_extract_quiz_json(json.dumps(reply)))

    def test_a_title_beside_flat_questions_is_not_a_question(self):
        reply = {"title": "Doubling", **json.loads(quiz_reply())["test"]}

        parsed = _parse_quiz_json(json.dumps(reply))

        self.assertEqual(parsed["title"], "Doubling")
        self.assertEqual(set(parsed["test"]), {"q1", "q2", "q3"})
        self.assertIsNotNone(_try_extract_quiz_json(json.dumps(reply)))

    def test_a_title_is_one_short_line(self):
        parsed = _parse_quiz_json(titled("  Adding\n\n  fractions \t today  "))
        self.assertEqual(parsed["title"], "Adding fractions today")

        parsed = _parse_quiz_json(titled("x" * 500))
        self.assertEqual(len(parsed["title"]), QUIZ_TITLE_MAX)

    def test_a_title_that_is_not_text_is_dropped_and_the_quiz_still_works(self):
        for bad in (None, 7, ["a"], {"a": 1}, "", "   \n "):
            with self.subTest(bad=bad):
                text = titled(bad)
                self.assertNotIn("title", _parse_quiz_json(text))
                self.assertIsNotNone(_try_extract_quiz_json(text))

    def test_markup_in_a_title_is_kept_as_text_for_the_page_to_escape(self):
        # The server does not try to sanitise HTML; the page shows it with
        # textContent. Pinned so nobody assumes the server did it.
        parsed = _parse_quiz_json(titled("<img src=x onerror=alert(1)>"))
        self.assertEqual(parsed["title"], "<img src=x onerror=alert(1)>")


class ShuffleAndRedactTests(SimpleTestCase):
    def test_shuffling_keeps_the_title_first(self):
        quiz = _parse_quiz_json(titled("Doubling"))

        shuffled = shuffle_quiz(quiz, rng=random.Random(1))

        self.assertEqual(list(shuffled)[0], "title")
        self.assertEqual(shuffled["title"], "Doubling")

    def test_shuffling_a_quiz_without_a_title_adds_none(self):
        shuffled = shuffle_quiz(_parse_quiz_json(quiz_reply()), rng=random.Random(1))
        self.assertNotIn("title", shuffled)

    def test_redacting_keeps_the_title_and_drops_the_key(self):
        redacted = _redact_quiz(_parse_quiz_json(titled("Doubling")))

        self.assertEqual(redacted["title"], "Doubling")
        self.assertFalse(has_correct_key(redacted))


class TitleThroughTheChatTests(QuizChatTestCase):
    def test_the_student_is_sent_the_title_and_no_answer_key(self):
        response = self.ask_for_quiz(titled("Adding fractions"))

        quiz = json.loads(json.loads(response.content)["model_text"])
        self.assertEqual(quiz["title"], "Adding fractions")
        self.assertFalse(has_correct_key(quiz))

    def test_the_title_is_stored_with_the_quiz_and_in_the_history_row(self):
        self.ask_for_quiz(titled("Adding fractions"))

        quiz = Quiz.objects.get(session=self.session, status="active")
        self.assertEqual(quiz.quiz_json["title"], "Adding fractions")
        stored = DBChat.objects.filter(session=self.session, role="assistant").last()
        self.assertEqual(json.loads(stored.message), quiz.quiz_json)

    def test_history_for_the_owner_still_has_the_title_without_the_key(self):
        self.ask_for_quiz(titled("Adding fractions"))

        shown = [
            json.loads(m["text"]) for m in self.messages()["messages"]
            if m["role"] == "assistant" and m["text"].lstrip().startswith("{")
        ]

        self.assertEqual(shown[-1]["title"], "Adding fractions")
        self.assertFalse(has_correct_key(shown[-1]))

    def test_the_title_is_not_graded_as_a_question(self):
        self.ask_for_quiz(titled("Adding fractions"))
        quiz = Quiz.objects.get(session=self.session, status="active")

        response = self.grade(self.right_answers(quiz))

        self.assertEqual(response.status_code, 200)
        body = json.loads(response.content)
        self.assertEqual(set(json.loads(body["model_text"])), {"q1", "q2", "q3"})
        self.assertEqual(set(body["quiz"]), {"q1", "q2", "q3"})
        quiz.refresh_from_db()
        self.assertEqual((quiz.earned_pts, quiz.possible_pts), (3.0, 3.0))

    def test_a_quiz_with_no_title_still_works_end_to_end(self):
        response = self.ask_for_quiz()

        quiz = json.loads(json.loads(response.content)["model_text"])
        self.assertNotIn("title", quiz)
        self.assertEqual(set(quiz["test"]), {"q1", "q2", "q3"})


class PromptTests(SimpleTestCase):
    def test_the_prompt_asks_for_a_title_beside_test(self):
        schema = TUTOR_SYSTEM_PROMPT.split("QUIZ MODE", 1)[1]

        self.assertIn('"title"', schema)
        self.assertLess(schema.index('"title"'), schema.index('"test"'))
        self.assertIn('never inside it', schema)


NODE_RUNNER = """
const fns = require(process.argv[1]);
const job = JSON.parse(process.argv[2]);
console.log(JSON.stringify(job.map(([fn, ...args]) => fns[fn](...args))));
"""


def run_node(calls):
    if not NODE:
        raise SkipTest("node is not installed, so quiz-card.js cannot be run")
    done = subprocess.run(
        [NODE, "-e", NODE_RUNNER, str(SCRIPT), json.dumps(calls)],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    if done.returncode != 0:
        raise AssertionError(f"node failed: {done.stderr}")
    return json.loads(done.stdout)


class QuizCardScriptTests(SimpleTestCase):
    def test_a_title_is_read_as_one_short_line(self):
        out = run_node([
            ["quizTitleOf", {"title": "  Adding \n fractions  "}],
            ["quizTitleOf", {"title": "x" * 500}],
        ])

        self.assertEqual(out[0], "Adding fractions")
        self.assertEqual(len(out[1]), 80)

    def test_anything_that_is_not_a_text_title_reads_as_none(self):
        out = run_node([
            ["quizTitleOf", None],
            ["quizTitleOf", "Adding fractions"],
            ["quizTitleOf", {}],
            ["quizTitleOf", {"title": 7}],
            ["quizTitleOf", {"title": ["a"]}],
            ["quizTitleOf", {"title": "  "}],
        ])

        self.assertEqual(out, [""] * 6)

    def test_the_heading_is_the_title_or_the_size_of_the_quiz(self):
        out = run_node([
            ["quizHeading", "Adding fractions", 3],
            ["quizHeading", "", 3],
            ["quizHeading", "   ", 4],
            ["quizHeading", None, 1],
        ])

        self.assertEqual(out, [
            "Adding fractions",
            "Quick quiz · 3 questions",
            "Quick quiz · 4 questions",
            "Quick quiz · 1 question",
        ])


class ChatPageWiringTests(SimpleTestCase):
    """The page is not run, so its wiring is pinned by reading the source."""

    source = (TEMPLATES / "chat.html").read_text(encoding="utf-8")

    def test_the_page_loads_the_quiz_card_script(self):
        self.assertIn("{% static 'js/quiz-card.js' %}", self.source)

    def test_the_heading_is_set_as_text_not_markup(self):
        script = SCRIPT.read_text(encoding="utf-8")

        self.assertIn('quizEl("h2", "", heading)', script)
        self.assertIn("var heading = quizHeading(title, entries.length);", script)
        self.assertNotIn("innerHTML = heading", script)
        self.assertNotIn("innerHTML = title", script)

    def test_the_title_is_read_from_the_quiz_reply(self):
        self.assertIn(
            "showQuizCard(quizObj, quizTitleOf(tryParseJSON(data.model_text)), data.model_text)",
            self.source,
        )
