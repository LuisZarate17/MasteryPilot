"""How a tutor reply is laid out: the citation chip and the separated question.

splitCitation and separateFinalQuestion are pure string functions, so they are
run for real under Node when it is installed. markQuestion and citationChip
touch the DOM, and the templates wire everything together, so those are pinned
by reading the sources as text, the way test_chat_accessibility.py does.
"""

import json
import shutil
import subprocess
from pathlib import Path
from unittest import SkipTest

from django.test import SimpleTestCase

TUTOR = Path(__file__).resolve().parents[1]
STATIC = TUTOR.parent / "static"
SCRIPT = STATIC / "js" / "tutor-reply.js"
STYLE = STATIC / "css" / "tutor-reply.css"
TEMPLATES = TUTOR / "templates"
NODE = shutil.which("node")

# Reads {"fn": name, "inputs": [...]} as JSON on stdin, prints the results.
RUNNER = """
const fns = require(process.argv[1]);
let raw = "";
process.stdin.on("data", chunk => raw += chunk);
process.stdin.on("end", () => {
  const job = JSON.parse(raw);
  console.log(JSON.stringify(job.inputs.map(input => fns[job.fn](input))));
});
"""


def run_node(fn, inputs):
    if not NODE:
        raise SkipTest("node is not installed, so tutor-reply.js cannot be run")
    done = subprocess.run(
        [NODE, "-e", RUNNER, str(SCRIPT)],
        input=json.dumps({"fn": fn, "inputs": inputs}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    if done.returncode != 0:
        raise AssertionError(f"node failed: {done.stderr}")
    return json.loads(done.stdout)


# Runs a snippet against a minimal fake DOM and prints its result as JSON. The
# snippet gets the script's functions as `fns` and the input as `data`.
DOM_RUNNER = """
const fns = require(process.argv[1]);
const data = JSON.parse(process.argv[2]);
function element(tagName, text) {
  const el = {
    tagName: tagName.toUpperCase(), className: "", title: "", attributes: {},
    children: [], classes: [], _text: text || "",
    appendChild(child) { this.children.push(child); return child; },
    setAttribute(name, value) { this.attributes[name] = String(value); },
    classList: { add(name) { el.classes.push(name); } },
  };
  Object.defineProperty(el, "textContent", {
    get() { return this._text + this.children.map(c => c.textContent).join(""); },
    set(value) { this._text = String(value); this.children = []; },
  });
  Object.defineProperty(el, "lastElementChild", {
    get() { return this.children.filter(c => c.tagName).slice(-1)[0] || null; },
  });
  return el;
}
global.document = {
  createElement: tag => element(tag),
  createElementNS: (ns, tag) => element(tag),
  createTextNode: text => ({ textContent: String(text) }),
};
function describe(node) {
  return {
    tag: node.tagName || null, className: node.className, title: node.title,
    attributes: node.attributes, text: node.textContent,
    children: (node.children || []).map(describe),
  };
}
"""


def run_dom(snippet, data):
    if not NODE:
        raise SkipTest("node is not installed, so tutor-reply.js cannot be run")
    done = subprocess.run(
        [NODE, "-e", DOM_RUNNER + snippet, str(SCRIPT), json.dumps(data)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    if done.returncode != 0:
        raise AssertionError(f"node failed: {done.stderr}")
    return json.loads(done.stdout)


class SplitCitationTests(SimpleTestCase):
    def split(self, text):
        return run_node("splitCitation", [text])[0]

    def test_a_closing_citation_is_split_off_the_question(self):
        result = self.split("Nice work. What is x? This is covered in algebra_linear_equations.md.")

        self.assertEqual(result["body"], "Nice work. What is x?")
        self.assertEqual(result["source"], "algebra_linear_equations.md")

    def test_a_name_with_spaces_is_kept_whole(self):
        result = self.split("Try again? This is covered in Chapter 2.pdf.")

        self.assertEqual(result["body"], "Try again?")
        self.assertEqual(result["source"], "Chapter 2.pdf")

    def test_the_phrase_matches_in_any_case(self):
        for text in (
            "Why? THIS IS COVERED IN notes.md.",
            "Why? this is covered in notes.md.",
        ):
            with self.subTest(text=text):
                result = self.split(text)
                self.assertEqual(result["body"], "Why?")
                self.assertEqual(result["source"], "notes.md")

    def test_the_extension_may_be_in_any_case(self):
        result = self.split("Why? This is covered in NOTES.MD.")

        self.assertEqual(result["source"], "NOTES.MD")

    def test_the_final_period_is_optional(self):
        result = self.split("Why? This is covered in notes.md")

        self.assertEqual(result["body"], "Why?")
        self.assertEqual(result["source"], "notes.md")

    def test_every_allowed_extension_matches(self):
        for ext in ("md", "txt", "pdf", "json", "docx"):
            with self.subTest(ext=ext):
                result = self.split(f"Why? This is covered in unit_1.{ext}.")
                self.assertEqual(result["body"], "Why?")
                self.assertEqual(result["source"], f"unit_1.{ext}")

    def test_trailing_whitespace_after_the_citation_is_ignored(self):
        result = self.split("Why?\n\nThis is covered in notes.md.  \n")

        self.assertEqual(result["body"], "Why?")
        self.assertEqual(result["source"], "notes.md")

    def test_a_reply_with_no_citation_is_unchanged(self):
        text = "Good start. What is the next step?"

        self.assertEqual(self.split(text), {"body": text, "source": None})

    def test_the_phrase_in_the_middle_is_not_a_citation(self):
        text = "This is covered in notes.md. Now try the next one."

        self.assertEqual(self.split(text), {"body": text, "source": None})

    def test_only_the_last_mention_can_be_the_citation(self):
        text = ("This is covered in class, so think back. What is 2 + 2? "
                "This is covered in arithmetic.md.")

        self.assertEqual(self.split(text), {
            "body": "This is covered in class, so think back. What is 2 + 2?",
            "source": "arithmetic.md",
        })

    def test_the_citation_has_to_start_a_sentence(self):
        for text in (
            "Ok. Since this is covered in a.md.",
            "Q? This is covered in a.md and this is covered in b.pdf.",
        ):
            with self.subTest(text=text):
                self.assertEqual(self.split(text), {"body": text, "source": None})

    def test_a_citation_after_a_newline_or_sentence_end_counts(self):
        for text in ("Ok!  This is covered in a.md.", "Ok\nThis is covered in a.md."):
            with self.subTest(text=text):
                self.assertEqual(self.split(text)["source"], "a.md")

    def test_the_name_may_not_run_across_sentences(self):
        text = "Ok. This is covered in a.md. See b.pdf."

        self.assertEqual(self.split(text), {"body": text, "source": None})

    def test_two_files_in_one_name_are_still_a_citation(self):
        result = self.split("Ok. This is covered in a.md and b.md.")

        self.assertEqual(result["source"], "a.md and b.md")

    def test_a_citation_only_reply_keeps_its_text(self):
        for text in ("This is covered in notes.md.", "  \n This is covered in notes.md."):
            with self.subTest(text=text):
                self.assertEqual(self.split(text), {"body": text, "source": None})

    def test_windows_line_endings_are_handled_like_unix_ones(self):
        result = self.split("Why?\r\n\r\nThis is covered in notes.md.\r\n")

        self.assertEqual(result, {"body": "Why?", "source": "notes.md"})

    def test_the_body_comes_back_with_unix_line_endings(self):
        # The body is what separateFinalQuestion and markdown see next.
        result = self.split("Good.\r\n\r\nWhat next? This is covered in notes.md.")

        self.assertEqual(result, {"body": "Good.\n\nWhat next?", "source": "notes.md"})

    def test_a_file_type_that_is_not_allowed_is_not_a_citation(self):
        text = "Why? This is covered in setup.exe."

        self.assertEqual(self.split(text), {"body": text, "source": None})

    def test_empty_and_blank_text_is_unchanged(self):
        for text in ("", "   \n"):
            with self.subTest(text=text):
                self.assertEqual(self.split(text), {"body": text, "source": None})


class SeparateFinalQuestionTests(SimpleTestCase):
    def separate(self, text):
        return run_node("separateFinalQuestion", [text])[0]

    def assertUnchanged(self, text):
        self.assertEqual(self.separate(text), text)

    def test_the_closing_question_gets_its_own_paragraph(self):
        self.assertEqual(
            self.separate("Good start. What is the next step?"),
            "Good start.\n\nWhat is the next step?",
        )

    def test_it_splits_at_the_last_boundary(self):
        self.assertEqual(
            self.separate("Right! You added 2. Now what do you do next?"),
            "Right! You added 2.\n\nNow what do you do next?",
        )

    def test_a_single_sentence_question_is_unchanged(self):
        self.assertUnchanged("What is the next step?")

    def test_a_dot_inside_a_number_is_not_a_boundary(self):
        self.assertUnchanged("x = 0.5 so what is next?")

    def test_a_dot_inside_a_name_is_not_a_boundary(self):
        self.assertUnchanged("Is x.y the next value?")

    def test_a_list_item_is_unchanged(self):
        for text in (
            "Steps:\n\n- Add 2. Then what is next?",
            "Steps:\n\n* Add 2. Then what is next?",
            "Steps:\n\n+ Add 2. Then what is next?",
            "Steps:\n\n1. Add 2. Then what is next?",
        ):
            with self.subTest(text=text):
                self.assertUnchanged(text)

    def test_a_heading_quote_or_math_block_is_unchanged(self):
        for text in (
            "# Add 2. Then what is next?",
            "> Add 2. Then what is next?",
            "$$ Add 2. Then what is next?",
        ):
            with self.subTest(text=text):
                self.assertUnchanged(text)

    def test_a_paragraph_inside_an_unclosed_code_fence_is_unchanged(self):
        self.assertUnchanged("Try this:\n\n```python\nx = 1\n\nDone. Is x equal to one?")

    def test_text_that_ends_with_a_code_fence_is_unchanged(self):
        self.assertUnchanged("Good start. What is next?\n\n```\nx = 1\n```")

    def test_a_paragraph_after_a_closed_code_fence_is_split(self):
        self.assertEqual(
            self.separate("```\nx = 1\n```\n\nGood. What is x?"),
            "```\nx = 1\n```\n\nGood.\n\nWhat is x?",
        )

    def test_a_last_paragraph_that_is_not_a_question_is_unchanged(self):
        self.assertUnchanged("Is it 4? Yes, it is 4.")

    def test_a_multi_line_last_paragraph_is_unchanged(self):
        self.assertUnchanged("Good start. What is\nthe next step?")

    def test_only_the_last_paragraph_is_split(self):
        self.assertEqual(
            self.separate("First idea. Second idea.\n\nGood. What is next?"),
            "First idea. Second idea.\n\nGood.\n\nWhat is next?",
        )

    def test_empty_text_is_unchanged(self):
        self.assertUnchanged("")

    def test_a_boundary_inside_inline_code_is_not_split(self):
        self.assertEqual(
            self.separate("Ok. Is `a. b` right?"), "Ok.\n\nIs `a. b` right?"
        )
        self.assertUnchanged("Is `a. b` right?")

    def test_a_boundary_inside_inline_math_is_not_split(self):
        self.assertEqual(
            self.separate("Ok. Is $a. b$ true?"), "Ok.\n\nIs $a. b$ true?"
        )
        self.assertEqual(
            self.separate("Ok. Is $$a. b$$ true?"), "Ok.\n\nIs $$a. b$$ true?"
        )
        self.assertUnchanged("Is $a. b$ true?")

    def test_math_in_the_final_question_still_splits_before_it(self):
        self.assertEqual(
            self.separate("Great. What is $x$ if $2x = 8$?"),
            "Great.\n\nWhat is $x$ if $2x = 8$?",
        )

    def test_an_unclosed_dollar_is_not_a_math_span(self):
        self.assertEqual(
            self.separate("It costs $5. What is left?"),
            "It costs $5.\n\nWhat is left?",
        )

    def test_windows_line_endings_are_handled_like_unix_ones(self):
        self.assertEqual(
            self.separate("One.\r\n\r\nGood. What is next?"),
            "One.\n\nGood.\n\nWhat is next?",
        )


class DomHelperTests(SimpleTestCase):
    """markQuestion and citationChip, run against a minimal fake DOM."""

    def test_the_chip_shows_the_name_as_text_not_html(self):
        name = "a <b>.md"
        chip = run_dom("console.log(JSON.stringify(describe(fns.citationChip(data))));", name)

        self.assertEqual(chip["tag"], "DIV")
        self.assertEqual(chip["className"], "tutor-cite")
        self.assertEqual(chip["title"], name)
        icon, label = chip["children"]
        self.assertEqual(icon["tag"], "SVG")
        self.assertEqual(icon["attributes"]["aria-hidden"], "true")
        self.assertEqual(label["tag"], "SPAN")
        prefix, bold = label["children"]
        self.assertEqual(prefix["text"], "From your class materials: ")
        self.assertEqual(bold["tag"], "B")
        self.assertEqual(bold["text"], name)
        self.assertEqual(bold["children"], [])

    def mark(self, last_child):
        """Classes markQuestion adds to a bubble whose last child is last_child."""
        snippet = """
        const bubble = element("div");
        if (data) bubble.appendChild(element(data.tag, data.text));
        fns.markQuestion(bubble);
        console.log(JSON.stringify(bubble.children.length ? bubble.children[0].classes : []));
        """
        return run_dom(snippet, last_child)

    def test_a_closing_question_paragraph_is_marked(self):
        for text in ("What is x?", "What is x?  ", " What is x? \n"):
            with self.subTest(text=text):
                self.assertEqual(self.mark({"tag": "p", "text": text}), ["tutor-ask"])

    def test_a_paragraph_that_is_not_a_question_is_not_marked(self):
        for text in ("What is x.", "Is x? Yes.", "", "x?!"):
            with self.subTest(text=text):
                self.assertEqual(self.mark({"tag": "p", "text": text}), [])

    def test_a_last_child_that_is_not_a_paragraph_is_not_marked(self):
        self.assertEqual(self.mark({"tag": "div", "text": "What is x?"}), [])
        self.assertEqual(self.mark({"tag": "li", "text": "What is x?"}), [])

    def test_an_empty_bubble_is_not_marked(self):
        self.assertEqual(self.mark(None), [])


class TutorReplySourceTests(SimpleTestCase):
    """The DOM helpers and the page wiring, pinned as text."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.script = SCRIPT.read_text(encoding="utf-8")
        cls.style = STYLE.read_text(encoding="utf-8")
        cls.pages = {
            name: (TEMPLATES / name).read_text(encoding="utf-8")
            for name in ("chat.html", "chat_history.html")
        }

    def test_both_pages_link_the_stylesheet_and_the_script(self):
        for name, source in self.pages.items():
            with self.subTest(page=name):
                self.assertIn("{% static 'css/tutor-reply.css' %}", source)
                self.assertIn("{% static 'js/tutor-reply.js' %}", source)

    def test_the_script_loads_before_the_inline_script(self):
        for name, source in self.pages.items():
            with self.subTest(page=name):
                self.assertLess(
                    source.index("js/tutor-reply.js"), source.index("<script>")
                )

    def test_both_pages_lay_out_a_reply_with_every_helper(self):
        for name, source in self.pages.items():
            body = source[source.index("function renderTutorReply("):]
            for call in ("splitCitation(", "separateFinalQuestion(", "markQuestion(", "citationChip("):
                with self.subTest(page=name, call=call):
                    self.assertIn(call, body)

    def test_both_pages_send_normal_replies_through_the_layout(self):
        for name, source in self.pages.items():
            with self.subTest(page=name):
                self.assertIn('renderTutorReply(div, text || "")', source)
                self.assertNotIn("formatTeacherMessage", source)

    def test_both_pages_still_draw_quiz_replies_as_quizzes(self):
        for name, source in self.pages.items():
            with self.subTest(page=name):
                body = source[source.index("function appendMessage("):source.index("function renderTutorReply(")]
                self.assertIn('const quizObj = parseQuizJson(text || "");', body)
                self.assertIn("if (quizObj) {", body)
                # The student page shows only an unanswered quiz this way (an answered
                # one is a result card); the transcript page still shows both.
                self.assertIn(
                    "renderReadOnlyQuiz(quizObj)" if name == "chat.html"
                    else "renderReadOnlyQuiz(quizObj, quizAttempt)",
                    body,
                )
                self.assertLess(body.index("if (quizObj) {"), body.index("renderTutorReply("))

    def test_the_student_page_still_renders_markdown_for_the_reply(self):
        source = self.pages["chat.html"]
        body = source[source.index("function renderTutorReply("):]

        self.assertIn("renderMarkdownWithMath(separateFinalQuestion(body))", body)

    def test_the_transcript_page_puts_reply_text_in_as_text(self):
        source = self.pages["chat_history.html"]
        body = source[source.index("function renderTutorReply("):]

        self.assertIn("p.textContent = part;", body)
        self.assertNotIn("innerHTML", body.split("function renderReadOnlyQuiz(")[0])

    def test_the_chip_is_built_from_text_never_html(self):
        self.assertNotIn("innerHTML", self.script)
        chip = self.script[self.script.index("function citationChip("):]
        self.assertIn("createElement(", chip)
        self.assertIn("createElementNS(", chip)
        self.assertIn("name.textContent = source;", chip)
        self.assertIn('setAttribute("aria-hidden", "true")', chip)

    def test_the_script_exports_its_functions_for_node(self):
        self.assertIn('if (typeof module !== "undefined" && module.exports) {', self.script)
        self.assertIn(
            "module.exports = { splitCitation, separateFinalQuestion, markQuestion, citationChip };",
            self.script,
        )

    def test_the_stylesheet_defines_the_question_and_the_chip(self):
        self.assertRegex(self.style, r"\.tutor-ask\s*\{[^}]*font-weight:\s*600")
        self.assertRegex(self.style, r"\.tutor-cite\s*\{[^}]*border-radius:\s*9999px")

    def test_a_long_file_name_wraps_instead_of_widening_the_chat(self):
        # A nowrap file name set the chat column's minimum width, and on a
        # phone the whole chat became wider than the screen.
        self.assertRegex(self.style, r"\.tutor-cite span\s*\{[^}]*overflow-wrap:\s*anywhere")
        self.assertNotRegex(self.style, r"white-space:\s*nowrap")
