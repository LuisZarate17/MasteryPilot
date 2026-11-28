"""The quiz parser in the two chat pages tries real JSON before it rewrites anything.

The project has no JavaScript test runner, so these read the templates as text,
the way test_chat_accessibility.py does. The server sends well-formed JSON; the
regex rewrites in tryParseJSON are for sloppy model output and corrupt a valid
payload whose strings contain `: 'word'`. chat_history.html once went straight
to the rewrites, so a teacher saw raw text where the student saw a quiz.
"""

import re
from pathlib import Path

from .base import MasteryPilotTestCase

TEMPLATES = Path(__file__).resolve().parents[1] / "templates"


def try_parse_json_body(name):
    source = (TEMPLATES / name).read_text(encoding="utf-8")
    start = source.index("function tryParseJSON(")
    following = re.search(r"\n\s*(?:async )?function \w+\(", source[start + 1:])
    end = start + 1 + following.start() if following else len(source)
    return source[start:end]


class TryParseJsonFastPathTests(MasteryPilotTestCase):
    def assert_plain_parse_comes_first(self, name):
        body = try_parse_json_body(name)

        self.assertIn("JSON.parse(text)", body)
        self.assertIn(".replace(", body)
        self.assertLess(body.index("JSON.parse(text)"), body.index(".replace("))

    def test_the_student_chat_page_parses_valid_json_before_rewriting_it(self):
        self.assert_plain_parse_comes_first("chat.html")

    def test_the_teacher_transcript_viewer_parses_valid_json_before_rewriting_it(self):
        self.assert_plain_parse_comes_first("chat_history.html")
