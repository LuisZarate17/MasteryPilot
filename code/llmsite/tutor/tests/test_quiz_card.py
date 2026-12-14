"""The quiz card: one inline card in the chat log, skippable and resumable.

static/js/quiz-card.js builds the card and holds the pure rules (the blank-
question line, which quiz a reload may bring back). Both run for real under Node
when it is installed, the card against a small fake DOM. The page wiring in
chat.html is not run, so it is pinned by reading the source, as in
test_chat_accessibility.py.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path
from unittest import SkipTest

from django.test import SimpleTestCase

TUTOR = Path(__file__).resolve().parents[1]
STATIC = TUTOR.parent / "static"
SCRIPT = STATIC / "js" / "quiz-card.js"
STYLE = STATIC / "css" / "quiz-card.css"
CHAT_HTML = TUTOR / "templates" / "chat.html"
NODE = shutil.which("node")

FAKE_DOM = """
const fns = require(process.argv[1]);
function element(tagName) {
  const el = {
    tagName: tagName.toUpperCase(), className: "", attributes: {}, children: [],
    handlers: {}, innerHTML: "", _text: "", disabled: false, focused: false,
    appendChild(child) { this.children.push(child); return child; },
    setAttribute(name, value) { this.attributes[name] = String(value); },
    removeAttribute(name) { delete this.attributes[name]; },
    addEventListener(type, fn) { (this.handlers[type] = this.handlers[type] || []).push(fn); },
    fire(type) { (this.handlers[type] || []).forEach(fn => fn({ preventDefault() {} })); },
    focus() { this.focused = true; },
  };
  Object.defineProperty(el, "textContent", {
    get() { return this._text + this.children.map(c => c.textContent).join(""); },
    set(value) { this._text = String(value); this.children = []; },
  });
  return el;
}
global.document = {
  createElement: element,
  createTextNode: t => ({ tagName: "#text", className: "", children: [], textContent: String(t) }),
};
function all(node, test, out = []) {
  if (test(node)) out.push(node);
  (node.children || []).forEach(c => all(c, test, out));
  return out;
}
const byTag = (node, tag) => all(node, n => n.tagName === tag);
const byClass = (node, cls) => all(node, n => n.className.split(" ").includes(cls));
"""


def run_card(snippet, data):
    if not NODE:
        raise SkipTest("node is not installed, so quiz-card.js cannot be run")
    done = subprocess.run(
        [NODE, "-e", FAKE_DOM + snippet, str(SCRIPT), json.dumps(data)],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    if done.returncode != 0:
        raise AssertionError(f"node failed: {done.stderr}")
    return json.loads(done.stdout)


QUIZ = {
    "q1": {"type": "multiple-choice", "question": "What is 1+1?", "answers": ["1", "2", "3", "4"]},
    "q2": {"type": "short-answer", "question": "Name a prime."},
    "q3": {"type": "multiple-choice", "question": "What is 2+2?", "answers": ["4", "5"]},
}

BUILD = """
const data = JSON.parse(process.argv[2]);
const calls = [];
const card = fns.buildQuizCard(data.quiz, data.title, {
  renderInline: t => "<em>" + t + "</em>",
  onSubmit: () => calls.push("submit"),
  onFoldChange: f => calls.push("fold:" + f),
});
const form = card.form;
"""


class NodeCalls:
    def call(self, calls):
        if not NODE:
            raise SkipTest("node is not installed, so quiz-card.js cannot be run")
        runner = (
            "const fns = require(process.argv[1]);"
            "const job = JSON.parse(process.argv[2]);"
            "console.log(JSON.stringify(job.map(([fn, ...args]) => fns[fn](...args))));"
        )
        done = subprocess.run(
            [NODE, "-e", runner, str(SCRIPT), json.dumps(calls)],
            capture_output=True, text=True, encoding="utf-8", timeout=60,
        )
        if done.returncode != 0:
            raise AssertionError(f"node failed: {done.stderr}")
        return json.loads(done.stdout)


class NodeHelperTests(NodeCalls, SimpleTestCase):
    def test_options_are_lettered_from_a(self):
        self.assertEqual(self.call([["quizOptionLetter", i] for i in (0, 1, 3)]), ["A", "B", "D"])

    def test_a_quiz_is_counted_by_its_object_valued_entries(self):
        self.assertEqual(
            self.call([["quizQuestionCount", {"title": "x", "q1": {}, "q2": {"a": 1}, "n": None}]]),
            [2],
        )

    def test_the_count_line(self):
        self.assertEqual(self.call([["quizCountText", 2, 3]]), ["2 of 3 answered"])

    def test_the_blank_line_names_the_blank_questions(self):
        out = self.call([
            ["quizBlankPrompt", []],
            ["quizBlankPrompt", [3]],
            ["quizBlankPrompt", [1, 3]],
            ["quizBlankPrompt", [1, 2, 3]],
            ["quizBlankPrompt", [1, 2, 3, 4]],
        ])

        self.assertEqual(out, [
            "",
            "Question 3 is blank. Check anyway?",
            "Questions 1 and 3 are blank. Check anyway?",
            "Questions 1, 2 and 3 are blank. Check anyway?",
            "4 questions are blank. Check anyway?",
        ])


def attempt(quiz_id, status="active", has_submission=False):
    return {"quiz_id": quiz_id, "status": status, "has_submission": has_submission, "items": []}


class ResumeTargetTests(NodeCalls, SimpleTestCase):
    def target(self, ids, attempts):
        return self.call([["quizResumeTarget", ids, attempts]])[0]

    def test_the_quiz_still_waiting_is_brought_back(self):
        self.assertEqual(self.target(["a"], [attempt("a")]), 0)
        self.assertEqual(
            self.target(["a", "b"], [attempt("a", "graded", True), attempt("b")]), 1
        )

    def test_it_is_found_by_id_not_by_position(self):
        # The attempts list is in a different order from the messages.
        self.assertEqual(self.target(["a", "b"], [attempt("b"), attempt("a", "graded", True)]), 1)

    def test_a_quiz_a_newer_one_replaced_is_not_brought_back(self):
        # Replaced quizzes are "submitted" with no answer, and the server will
        # grade only the newest quiz, so answering this one would mark the
        # student against questions they never saw.
        self.assertEqual(self.target(["a"], [attempt("a", "submitted")]), -1)

    def test_a_graded_or_answered_quiz_is_not_brought_back(self):
        self.assertEqual(self.target(["a"], [attempt("a", "graded", True)]), -1)
        self.assertEqual(self.target(["a"], [attempt("a", "active", True)]), -1)

    def test_only_the_newest_quiz_message_can_be_the_live_one(self):
        self.assertEqual(self.target(["a", "b"], [attempt("a"), attempt("b", "submitted")]), -1)

    def test_a_message_that_is_no_stored_quiz_is_skipped_not_paired(self):
        # A broken quiz-shaped message after the live one has no quiz id; the
        # live quiz is still the one the server will grade.
        self.assertEqual(self.target(["a", None], [attempt("a")]), 0)
        # And one before it never shifts the live quiz onto another's attempt.
        self.assertEqual(self.target([None, "b"], [attempt("b")]), 1)

    def test_an_id_the_server_does_not_know_is_left_read_only(self):
        self.assertEqual(self.target(["x"], [attempt("a")]), -1)
        self.assertEqual(self.target(["a"], []), -1)
        self.assertEqual(self.target(["a"], None), -1)
        self.assertEqual(self.target([None], [attempt("a")]), -1)
        self.assertEqual(self.target([], []), -1)

    def test_the_attempt_for_an_id(self):
        out = self.call([
            ["quizAttemptFor", "b", [attempt("a"), attempt("b", "graded", True)]],
            ["quizAttemptFor", "z", [attempt("a")]],
            ["quizAttemptFor", None, [attempt("a")]],
            ["quizAttemptFor", "a", None],
        ])
        self.assertEqual([out[0]["quiz_id"], out[1], out[2], out[3]], ["b", None, None, None])


class CardTests(SimpleTestCase):
    def test_a_fieldset_with_a_legend_per_question_and_lettered_options(self):
        out = run_card(BUILD + """
        console.log(JSON.stringify({
          label: form.attributes["aria-labelledby"],
          headingId: byTag(form, "H2")[0].id,
          heading: byTag(form, "H2")[0].textContent,
          fieldsets: byTag(form, "FIELDSET").length,
          legends: byTag(form, "LEGEND").map(l => l.textContent),
          questions: byClass(form, "quiz-q__text").map(t => t.innerHTML),
          keys: byClass(form, "quiz-opt__key").map(k => k.textContent),
          keyHidden: byClass(form, "quiz-opt__key").every(k => k.attributes["aria-hidden"] === "true"),
          radios: byTag(form, "INPUT").filter(i => i.type === "radio").length,
          preChecked: byTag(form, "INPUT").filter(i => i.checked).length,
          text: byTag(form, "INPUT").filter(i => i.type === "text").length,
          rendered: byClass(form, "quiz-q__text")[0].innerHTML,
          count: byClass(form, "quiz-count")[0].textContent,
        }));
        """, {"quiz": QUIZ, "title": "Adding things"})

        self.assertEqual(out["label"], out["headingId"])
        self.assertEqual(out["heading"], "Adding things")
        self.assertEqual(out["fieldsets"], 3)
        self.assertEqual(out["legends"], ["Question 1", "Question 2", "Question 3"])
        self.assertEqual(out["questions"], [
            "<em>What is 1+1?</em>", "<em>Name a prime.</em>", "<em>What is 2+2?</em>",
        ])
        self.assertEqual(out["keys"], ["A", "B", "C", "D", "A", "B"])
        self.assertTrue(out["keyHidden"])
        self.assertEqual(out["radios"], 6)
        self.assertEqual(out["text"], 1)
        # Nothing is pre-selected: a keyboard user who tabs to Check has
        # answered nothing.
        self.assertEqual(out["preChecked"], 0)
        # Question text only ever goes through the sanitising renderer.
        self.assertEqual(out["rendered"], "<em>What is 1+1?</em>")
        self.assertEqual(out["count"], "0 of 3 answered")

    def test_a_card_with_no_title_is_headed_by_its_size(self):
        out = run_card(BUILD + 'console.log(JSON.stringify(byTag(form, "H2")[0].textContent));',
                       {"quiz": QUIZ, "title": ""})

        self.assertEqual(out, "Quick quiz · 3 questions")

    def test_the_question_id_and_text_are_never_markup(self):
        hostile = {'q"><img src=x onerror=1>': {
            "type": "multiple-choice", "question": "Q", "answers": ["a"],
        }}
        out = run_card(BUILD + """
        const radio = byTag(form, "INPUT")[0];
        console.log(JSON.stringify({ name: radio.attributes.name, html: form.innerHTML }));
        """, {"quiz": hostile, "title": "<b>x</b>"})

        self.assertEqual(out["name"], 'q"><img src=x onerror=1>')
        self.assertEqual(out["html"], "")

    def test_the_count_follows_the_answers(self):
        out = run_card(BUILD + """
        const radios = byTag(form, "INPUT").filter(i => i.type === "radio");
        radios[1].checked = true;
        form.fire("change");
        const one = byClass(form, "quiz-count")[0].textContent;
        const text = byTag(form, "INPUT").filter(i => i.type === "text")[0];
        text.value = "  ";
        form.fire("input");
        const blankText = byClass(form, "quiz-count")[0].textContent;
        text.value = "7";
        form.fire("input");
        console.log(JSON.stringify({
          one, blankText, two: byClass(form, "quiz-count")[0].textContent,
          pips: byClass(form, "quiz-pips")[0].children.map(p => p.className),
        }));
        """, {"quiz": QUIZ, "title": "T"})

        self.assertEqual(out["one"], "1 of 3 answered")
        self.assertEqual(out["blankText"], "1 of 3 answered")
        self.assertEqual(out["two"], "2 of 3 answered")
        self.assertEqual(out["pips"], ["on", "on", ""])

    def test_checking_with_blanks_asks_once_then_goes_ahead(self):
        out = run_card(BUILD + """
        const radios = byTag(form, "INPUT").filter(i => i.type === "radio");
        const check = byTag(form, "BUTTON").filter(b => b.type === "submit")[0];
        const note = byClass(form, "quiz-note")[0];
        radios[0].checked = true;
        form.fire("change");
        const first = card.holdForBlanks();
        const firstNote = note.textContent, firstLabel = check.textContent;
        const second = card.holdForBlanks();
        radios[4].checked = true;
        form.fire("change");
        const afterChange = { note: note.textContent, label: check.textContent };
        console.log(JSON.stringify({ first, firstNote, firstLabel, second, afterChange,
          third: card.holdForBlanks(), thirdNote: note.textContent }));
        """, {"quiz": QUIZ, "title": "T"})

        self.assertTrue(out["first"])
        self.assertEqual(out["firstNote"], "Questions 2 and 3 are blank. Check anyway?")
        self.assertEqual(out["firstLabel"], "Check anyway")
        self.assertFalse(out["second"])
        # Answering one more question starts the question afresh.
        self.assertEqual(out["afterChange"], {"note": "", "label": "Check my answers"})
        self.assertTrue(out["third"])
        self.assertEqual(out["thirdNote"], "Question 2 is blank. Check anyway?")

    def test_a_quiz_with_nothing_answered_cannot_be_checked(self):
        out = run_card(BUILD + """
        console.log(JSON.stringify({
          held: [card.holdForBlanks(), card.holdForBlanks()],
          note: byClass(form, "quiz-note")[0].textContent,
        }));
        """, {"quiz": QUIZ, "title": "T"})

        # Grading an empty answer set is refused by the server, so the card
        # says so instead of offering "Check anyway".
        self.assertEqual(out["held"], [True, True])
        self.assertEqual(out["note"], "Answer at least one question first.")

    def test_skip_folds_the_same_card_and_continue_opens_it(self):
        out = run_card(BUILD + """
        const radios = byTag(form, "INPUT").filter(i => i.type === "radio");
        radios[1].checked = true;
        const skip = byTag(form, "BUTTON").filter(b => b.textContent === "Skip this quiz")[0];
        const cont = byTag(form, "BUTTON").filter(b => b.textContent === "Continue")[0];
        skip.fire("click");
        const folded = { attr: "data-folded" in form.attributes, is: card.isFolded(), contFocus: cont.focused };
        cont.fire("click");
        console.log(JSON.stringify({
          folded, open: "data-folded" in form.attributes, is: card.isFolded(),
          kept: radios[1].checked, firstFocus: radios[0].focused, calls,
          contLabel: cont.attributes["aria-label"],
        }));
        """, {"quiz": QUIZ, "title": "Adding things"})

        self.assertEqual(out["folded"], {"attr": True, "is": True, "contFocus": True})
        self.assertFalse(out["open"])
        self.assertFalse(out["is"])
        self.assertTrue(out["kept"])
        self.assertTrue(out["firstFocus"])
        self.assertEqual(out["calls"], ["fold:true", "fold:false"])
        self.assertEqual(out["contLabel"], "Continue quiz: Adding things")

    def test_submitting_asks_the_page_to_grade_and_busy_stops_a_second_click(self):
        out = run_card(BUILD + """
        form.fire("submit");
        card.setBusy(true);
        const buttons = byTag(form, "BUTTON");
        const busy = buttons
          .filter(b => ["Skip this quiz", "Check my answers"].includes(b.textContent))
          .map(b => b.disabled);
        const attr = form.attributes["aria-busy"];
        card.setBusy(false);
        console.log(JSON.stringify({ calls, busy, attr, after: form.attributes["aria-busy"] }));
        """, {"quiz": QUIZ, "title": "T"})

        self.assertEqual(out["calls"], ["submit"])
        self.assertEqual(out["busy"], [True, True])
        self.assertEqual(out["attr"], "true")
        self.assertEqual(out["after"], "false")


class PageWiringTests(SimpleTestCase):
    source = CHAT_HTML.read_text(encoding="utf-8")

    def test_the_old_panel_above_the_log_is_gone(self):
        for gone in ('id="quizCard"', 'id="quizForm"', 'id="submitQuizBtn"', "quizCard."):
            with self.subTest(gone=gone):
                self.assertNotIn(gone, self.source)

    def test_the_page_loads_the_card_stylesheet(self):
        self.assertIn("{% static 'css/quiz-card.css' %}", self.source)

    def test_a_new_card_retires_the_old_one_so_only_one_is_live(self):
        body = self.source.split("function showQuizCard(", 1)[1].split("async function gradeQuiz", 1)[0]

        self.assertLess(body.index("retireQuizCard();"), body.index("activeQuizText = text;"))

    def test_a_graded_quiz_replaces_its_card_and_clears_the_state(self):
        body = self.source.split("async function gradeQuiz()", 1)[1].split(
            "// --- Chat status: thinking, getting ready, failed ---", 1
        )[0]

        # Without the clear, the finished-quiz branch below would still see the
        # card and add a second quiz message after the graded one.
        self.assertRegex(
            body,
            r"ui\.form\.replaceWith\(result\.el\);\s*"
            r"clearQuizState\(\);",
        )

    def test_a_finished_quiz_is_retired_only_by_the_guarded_block(self):
        body = self.source.split("async function gradeQuiz()", 1)[1].split(
            "// --- Chat status: thinking, getting ready, failed ---", 1
        )[0]

        self.assertEqual(body.count("retireQuizCard();"), 1)
        self.assertRegex(
            body,
            r"if \(epoch === chatEpoch && quizUi === ui\) \{\s*"
            r"(?://[^\n]*\s*)*if \(finished\) retireQuizCard\(\);\s*else \{\s*ui\.setBusy\(false\);",
        )

    def test_the_card_goes_with_the_log_in_every_place_the_log_is_cleared(self):
        clears = [m.start() for m in re.finditer(r'chatLog\.innerHTML = "";', self.source)]

        self.assertEqual(len(clears), 3)
        for at in clears:
            with self.subTest(at=at):
                self.assertIn("clearQuizState();", self.source[at:at + 120])

    def test_a_waiting_quiz_is_resumed_only_by_the_tested_rule(self):
        body = self.source.split("async function loadSessionMessages(", 1)[1]

        self.assertIn("quizResumeTarget(quizIds, quizAttempts)", body)
        self.assertIn("quizAttemptFor(msg.quiz_id, quizAttempts)", body)
        # A stale cached quiz-card.js has no lookup; the page must not throw.
        self.assertIn('typeof quizAttemptFor === "function"', body)
        self.assertNotIn("quizAttemptIndex", self.source)
        self.assertIn("{ focus: false }", body)

    def test_a_quiz_open_on_the_page_holds_the_composer_and_a_folded_one_does_not(self):
        body = self.source.split("function quizBlocksChat()", 1)[1].split("}", 1)[0]

        self.assertIn("quizActive && !(quizUi && quizUi.isFolded())", body)
        self.assertIn("if (quizBlocksChat()) return;", self.source)

    def test_the_inline_renderer_keeps_the_sanitiser(self):
        body = self.source.split("function renderMarkdownWithMath(", 1)[1].split("function ", 1)[0]

        self.assertIn("marked.parseInline", body)
        self.assertIn("DOMPurify.sanitize(html", body)

    def test_the_stylesheet_hides_a_folded_cards_questions(self):
        css = STYLE.read_text(encoding="utf-8")

        self.assertIn(".quiz-card[data-folded]", css)
        self.assertIn(".quiz-opt input", css)
        self.assertRegex(css, r"\.quiz-opt:has\(input:checked\)")


class ResultHelperTests(NodeCalls, SimpleTestCase):
    def test_the_score_counts_only_rows_marked_correct(self):
        rows = [{"is_correct": True}, {"is_correct": False}, {"is_correct": None}, {"is_correct": True}]

        self.assertEqual(self.call([["quizScore", rows], ["quizScore", []], ["quizScore", None]]), [
            {"correct": 2, "total": 4}, {"correct": 0, "total": 0}, {"correct": 0, "total": 0},
        ])

    def test_the_line_under_the_score_is_one_of_three_fixed_strings(self):
        out = self.call([["quizScoreLine", 3, 3], ["quizScoreLine", 2, 3], ["quizScoreLine", 0, 3]])

        self.assertEqual(out, [
            "Every answer was right.",
            "Some are right. The ones marked Not yet are worth another look.",
            "None were right this time. Pick one and go over it with the tutor.",
        ])

    def test_a_quiz_with_no_rows_is_not_called_all_right(self):
        self.assertEqual(self.call([["quizScoreLine", 0, 0]]), [
            "None were right this time. Pick one and go over it with the tutor.",
        ])

    def test_go_over_puts_the_students_answer_in_the_message(self):
        out = self.call([
            ["quizGoOverText", 3, "1/2"],
            ["quizGoOverText", 2, ""],
            ["quizGoOverText", 2, "   "],
            ["quizGoOverText", 1, "x" * 500],
        ])

        self.assertEqual(out[0], "Can we go over question 3? I answered 1/2.")
        self.assertEqual(out[1], "Can we go over question 2? I left it blank.")
        self.assertEqual(out[2], out[1])
        self.assertEqual(out[3], "Can we go over question 1? I answered " + "x" * 300 + ".")

    def test_rows_are_used_only_when_they_line_up_with_the_questions(self):
        quiz = {"title": "t", "q1": {"question": "a"}, "q2": {"question": "b"}}
        rows = lambda *qids: [{"qid": q} for q in qids]

        out = self.call([
            ["quizResultRows", quiz, rows("q2", "q1")],
            ["quizResultRows", quiz, rows("q1")],
            ["quizResultRows", quiz, rows("q1", "q2", "q3")],
            ["quizResultRows", quiz, rows("q1", "q9")],
            ["quizResultRows", quiz, None],
            ["quizResultRows", {"title": "t"}, []],
        ])

        # In question order whatever order the rows came in; anything else is null.
        self.assertEqual([r["qid"] for r in out[0]], ["q1", "q2"])
        self.assertEqual(out[1:], [None, None, None, None, None])


RESULT_ITEMS = [
    {"qid": "q1", "student_answer": "2", "correct_answer": "2", "is_correct": True},
    {"qid": "q2", "student_answer": "<b>x</b>", "correct_answer": "7", "is_correct": False},
    {"qid": "q3", "student_answer": "", "correct_answer": "4", "is_correct": False},
]

RESULT = """
const data = JSON.parse(process.argv[2]);
const sent = [];
const card = fns.buildQuizResult(data.quiz, data.items, {
  renderInline: t => "<em>" + t + "</em>",
  onGoOver: t => { sent.push(t); return data.refuse || ""; },
  onKeepGoing: () => { sent.push("keep"); return ""; },
  onAnother: () => { sent.push("again"); return ""; },
});
const el = card && card.el;
const rows = el ? byClass(el, "quiz-r") : [];
const button = (root, text) => byTag(root, "BUTTON").find(b => b.textContent === text);
"""


class ResultCardTests(SimpleTestCase):
    def test_the_score_heading_labels_the_card_and_can_take_focus(self):
        out = run_card(RESULT + """
        const h2 = byTag(el, "H2")[0];
        card.focusHeading();
        console.log(JSON.stringify({
          label: el.attributes["aria-labelledby"], id: h2.id, text: h2.textContent,
          live: el.attributes["aria-live"],
          tabindex: h2.attributes.tabindex, focused: h2.focused,
          line: byTag(el, "P")[0].textContent,
          big: byClass(el, "quiz-result__score")[0].attributes["aria-hidden"],
        }));
        """, {"quiz": QUIZ, "items": RESULT_ITEMS})

        self.assertEqual(out["text"], "You got 1 of 3")
        self.assertEqual(out["label"], out["id"])
        self.assertEqual(out["tabindex"], "-1")
        self.assertEqual(out["live"], "off")
        self.assertTrue(out["focused"])
        self.assertEqual(out["line"], "Some are right. The ones marked Not yet are worth another look.")
        # The big number is decoration: the heading says it in words.
        self.assertEqual(out["big"], "true")

    def test_each_question_has_a_worded_badge_and_its_answers(self):
        out = run_card(RESULT + """
        console.log(JSON.stringify({
          badges: byClass(el, "quiz-badge").map(b => b.textContent),
          icons: byClass(el, "quiz-badge").every(b => b.innerHTML.includes('aria-hidden="true"')),
          retry: rows.map(r => r.className.includes("quiz-r--retry")),
          labels: rows.map(r => byTag(r, "DT").map(d => d.textContent)),
          questions: rows.map(r => byClass(r, "quiz-r__n")[0].textContent),
          correct: byClass(el, "quiz-ans__key").map(d => d.innerHTML),
          correctText: byClass(el, "quiz-ans__key").map(d => d.textContent),
        }));
        """, {"quiz": QUIZ, "items": RESULT_ITEMS})

        self.assertEqual(out["badges"], ["Correct", "Not yet", "Not yet"])
        self.assertTrue(out["icons"])
        self.assertEqual(out["retry"], [False, True, True])
        self.assertEqual(out["labels"], [
            ["Your answer"], ["Your answer", "Correct answer"], ["Your answer", "Correct answer"],
        ])
        self.assertEqual(out["questions"], ["Question 1", "Question 2", "Question 3"])
        # The correct answer of a multiple-choice question is option text, so it
        # goes through the sanitising renderer like the options did; a typed
        # (short-answer) one is plain text.
        self.assertEqual(out["correct"], ["", "<em>4</em>"])
        self.assertEqual(out["correctText"][0], "7")

    def test_a_typed_answer_is_text_and_a_blank_one_says_so(self):
        out = run_card(RESULT + """
        const answer = r => byTag(r, "DD")[0];
        console.log(JSON.stringify({
          typed: { html: answer(rows[1]).innerHTML, text: answer(rows[1]).textContent },
          chosen: answer(rows[0]).innerHTML,
          blank: answer(rows[2]).innerHTML,
        }));
        """, {"quiz": {**QUIZ, "q2": {"type": "short-answer", "question": "Name a prime."}},
              "items": RESULT_ITEMS})

        # What a student typed never becomes markup (a short answer is text).
        self.assertEqual(out["typed"], {"html": "", "text": "<b>x</b>"})
        self.assertEqual(out["chosen"], "<em>2</em>")
        self.assertEqual(out["blank"], "<em>No answer</em>")

    def test_only_a_missed_question_offers_to_go_over_it(self):
        out = run_card(RESULT + """
        console.log(JSON.stringify(rows.map(r => byTag(r, "BUTTON").map(b => b.textContent))));
        """, {"quiz": QUIZ, "items": RESULT_ITEMS})

        self.assertEqual(out, [
            [], ["Go over question 2 with the tutor"], ["Go over question 3 with the tutor"],
        ])

    def test_go_over_sends_the_answer_and_a_refusal_is_shown_beside_the_button(self):
        out = run_card(RESULT + """
        button(rows[1], "Go over question 2 with the tutor").fire("click");
        button(rows[2], "Go over question 3 with the tutor").fire("click");
        console.log(JSON.stringify({
          sent, notes: rows.map(r => byClass(r, "quiz-note").map(n => n.textContent)),
          live: rows.map(r => byClass(r, "quiz-note").map(n => n.attributes.role)),
        }));
        """, {"quiz": QUIZ, "items": RESULT_ITEMS, "refuse": "Send or clear the message in the box first."})

        self.assertEqual(out["sent"], [
            "Can we go over question 2? I answered <b>x</b>.",
            "Can we go over question 3? I left it blank.",
        ])
        self.assertEqual(out["notes"], [[], ["Send or clear the message in the box first."],
                                        ["Send or clear the message in the box first."]])
        self.assertEqual(out["live"], [[], ["status"], ["status"]])

    def test_keep_going_and_quiz_me_again_call_the_page(self):
        out = run_card(RESULT + """
        button(el, "Keep going").fire("click");
        button(el, "Quiz me again").fire("click");
        console.log(JSON.stringify({ sent, caveat: byClass(el, "quiz-result__caveat")[0].textContent }));
        """, {"quiz": QUIZ, "items": RESULT_ITEMS})

        self.assertEqual(out["sent"], ["keep", "again"])
        self.assertIn("can occasionally have a wrong answer key", out["caveat"])
        self.assertIn("ask your teacher", out["caveat"])

    def test_rows_that_do_not_line_up_build_no_card(self):
        out = run_card(RESULT + "console.log(JSON.stringify(card));",
                       {"quiz": QUIZ, "items": RESULT_ITEMS[:2]})

        self.assertIsNone(out)


class ResultWiringTests(SimpleTestCase):
    source = CHAT_HTML.read_text(encoding="utf-8")

    def test_no_third_person_wording_is_left_on_the_page(self):
        for gone in ("Student answer", "Student answered", "Result: Correct", "Result: Incorrect"):
            with self.subTest(gone=gone):
                self.assertNotIn(gone, self.source)

    def test_the_buttons_send_only_through_the_form_and_only_when_it_is_free(self):
        body = self.source.split("function sendFromResult(", 1)[1].split("\n  }\n", 1)[0]

        busy = body.index("chatInput.disabled || sendButton.disabled")
        draft = body.index("chatInput.value.trim()")
        send = body.index("chatInput.value = text;")
        # Nothing is written to the box before both checks: a draft is never replaced.
        self.assertLess(busy, send)
        self.assertLess(draft, send)
        self.assertLess(send, body.index("chatForm.requestSubmit();"))
        self.assertIn('onAnother: () => sendFromResult("Quiz me again")', self.source)
        self.assertIn("onGoOver: sendFromResult,", self.source)

    def test_a_reload_shows_a_result_card_only_for_an_answered_quiz_whose_rows_line_up(self):
        body = self.source.split("async function loadSessionMessages(", 1)[1]

        self.assertIn("attempt && attempt.has_submission", body)
        self.assertIn("buildResultCard(quizObj, attempt.items)", body)
        self.assertIn("appendLogItem(result.el);", body)
        # No result (unanswered, replaced, or rows that do not match): the old text.
        self.assertIn("appendMessage(msg.role, msg.text);", body)

    def test_a_page_with_an_older_script_falls_back_to_the_read_only_quiz(self):
        body = self.source.split("function buildResultCard(", 1)[1].split("\n  }\n", 1)[0]

        self.assertIn('typeof buildQuizResult !== "function"', body)
        self.assertLess(body.index("return null;"), body.index("return buildQuizResult("))

    def test_the_live_result_is_built_from_the_servers_rows(self):
        body = self.source.split("async function gradeQuiz()", 1)[1].split(
            "// --- Chat status: thinking, getting ready, failed ---", 1
        )[0]

        self.assertIn("buildResultCard(quizObj, data.items)", body)
        self.assertNotIn("buildLocalQuizAttempt", self.source)

    def test_only_the_newest_result_keeps_its_buttons(self):
        css = STYLE.read_text(encoding="utf-8")

        self.assertIn(".quiz-result:has(~ .quiz-result, ~ .quiz-card) .quiz-result__foot", css)
        self.assertIn(".quiz-result:has(~ .quiz-result, ~ .quiz-card) .quiz-r .quiz-btn", css)
