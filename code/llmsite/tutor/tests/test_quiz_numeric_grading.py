"""Grading a short answer whose key is a number.

The option-number rule (the student's 1-based radio value against the model's
0-based `correct`) belongs to choice questions only. A short answer is typed
text, so a key of "7" must match a typed 7.
"""

import json

from django.urls import reverse

from ..models import QuizAnswer
from .base import MasteryPilotTestCase


class GradingTestCase(MasteryPilotTestCase):
    def setUp(self):
        self.student = self.make_student("numeric_student")
        self.client.force_login(self.student)
        self.session = self.make_session(self.student)
        self.set_active_session(self.session)

    @staticmethod
    def short(key, **extra):
        return {"question": "How many?", "type": "short-answer", "correct": key, **extra}

    def grade(self, question, typed):
        """Grade a one-question quiz; return the first result row."""
        self.make_quiz(self.session, {"q1": question})
        response = self.client.post(
            reverse("api_grade_quiz"),
            data=json.dumps({"answers": {"q1": typed}}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        return json.loads(response.content)["items"][0]


class NumericShortAnswerTests(GradingTestCase):
    def assertGrades(self, key, typed, expected):
        item = self.grade(self.short(key), typed)
        self.assertEqual(item["is_correct"], expected, f"key {key!r}, typed {typed!r}")

    def test_the_identical_number_is_correct(self):
        self.assertGrades("7", "7", True)
        stored = QuizAnswer.objects.get(quiz__session=self.session).graded_json
        self.assertTrue(stored["q1"]["isCorrect"])

    def test_the_number_one_higher_is_not_correct(self):
        # The option-number rule used to accept this one.
        self.assertGrades("7", "8", False)

    def test_the_number_one_lower_is_not_correct(self):
        self.assertGrades("7", "6", False)

    def test_zero_is_a_number_like_any_other(self):
        self.assertGrades("0", "0", True)
        self.assertGrades("0", "1", False)

    def test_spaces_around_the_answer_are_ignored(self):
        self.assertGrades("7", " 7 ", True)

    def test_a_leading_zero_is_the_same_number(self):
        self.assertGrades("7", "07", True)
        self.assertGrades("07", "7", True)

    def test_a_trailing_decimal_zero_is_the_same_number(self):
        self.assertGrades("7", "7.0", True)
        self.assertGrades("3.5", "3.50", True)
        self.assertGrades("0.5", ".5", True)

    def test_a_different_decimal_is_not_correct(self):
        self.assertGrades("3.5", "3.4", False)
        self.assertGrades("3.5", "35", False)

    def test_negative_numbers_compare_with_their_sign(self):
        self.assertGrades("-3", "-3", True)
        self.assertGrades("-3", "3", False)
        self.assertGrades("3", "-3", False)

    def test_a_number_with_a_unit_or_separator_stays_text(self):
        self.assertGrades("1,000", "1000", False)
        self.assertGrades("1,000", "1,000", True)
        self.assertGrades("7 cm", "7", False)

    def test_nan_and_infinity_are_text_not_numbers(self):
        self.assertGrades("nan", "nan", True)   # equal as text
        self.assertGrades("nan", "NaN", True)
        self.assertGrades("7", "nan", False)
        self.assertGrades("inf", "7", False)

    def test_exponent_notation_is_not_read_as_a_number(self):
        self.assertGrades("100", "1e2", False)

    def test_a_blank_answer_is_wrong_even_for_a_zero_key(self):
        self.assertGrades("0", "", False)

    def test_a_huge_digit_string_does_not_crash_grading(self):
        self.assertGrades("7", "9" * 5000, False)
        self.assertGrades("9" * 5000, "9" * 5000, True)

    def test_the_old_comma_separated_answers_grade_the_same_way(self):
        self.make_quiz(self.session, {"q1": self.short("7"), "q2": self.short("12")})
        response = self.client.post(
            reverse("api_grade_quiz"),
            data=json.dumps({"answers": "7,12"}),
            content_type="application/json",
        )
        items = json.loads(response.content)["items"]
        self.assertEqual([i["is_correct"] for i in items], [True, True])

    def test_a_typed_number_is_shown_as_typed_not_as_an_option(self):
        item = self.grade(self.short("2", answers=["a", "b", "c"]), "2")
        self.assertEqual(item["student_answer"], "2")
        self.assertEqual(item["correct_answer"], "2")
        self.assertTrue(item["is_correct"])


class ChoiceQuestionStillUsesOptionNumbersTests(GradingTestCase):
    def test_a_numeric_option_is_picked_by_its_position_not_its_text(self):
        # Options are "4", "5", "6", "7"; key "3" is the last one, text "7".
        question = self.mc_question(correct="3")
        item = self.grade(question, "4")   # radio 4 = fourth option
        self.assertTrue(item["is_correct"])
        self.assertEqual(item["student_answer"], "7")
        self.assertEqual(item["correct_answer"], "7")

    def test_the_option_whose_text_equals_the_key_is_not_correct(self):
        question = self.mc_question(correct="3")
        item = self.grade(question, "3")   # third option, text "6"
        self.assertFalse(item["is_correct"])
        self.assertEqual(item["student_answer"], "6")
        self.assertEqual(item["correct_answer"], "7")

    def test_every_position_lines_up(self):
        for key in range(4):
            for radio in range(1, 5):
                item = self.grade(self.mc_question(correct=str(key)), str(radio))
                self.assertEqual(item["is_correct"], radio - 1 == key, (key, radio))

    def test_an_untyped_question_with_options_still_uses_option_numbers(self):
        question = {"question": "Pick", "answers": ["x", "y"], "correct": "1"}
        self.assertTrue(self.grade(question, "2")["is_correct"])

    def test_a_short_answer_type_wins_over_a_stray_options_list(self):
        # The card draws a text box for this one, so it is typed text.
        question = self.short("1", answers=["x", "y"])
        self.assertTrue(self.grade(question, "1")["is_correct"])


class ReloadShowsTheSameGradeTests(GradingTestCase):
    def test_a_reload_returns_the_row_the_live_result_had(self):
        question = self.short("7")
        live = self.grade(question, "7")
        response = self.client.get(
            reverse("api_session_messages", args=[self.session.id]))
        reloaded = json.loads(response.content)["quiz_attempts"][0]["items"][0]
        self.assertEqual(reloaded, live)
        self.assertTrue(reloaded["is_correct"])


class ShuffleLeavesTypedKeysAloneTests(GradingTestCase):
    def test_a_short_answer_with_a_stray_options_list_keeps_its_key(self):
        from ..views.chat import shuffle_quiz

        question = self.short("1", answers=["a", "b", "c", "d"])
        for _ in range(20):
            shuffled = shuffle_quiz({"test": {"q1": question}})["test"]["q1"]
            self.assertEqual(shuffled["correct"], "1")
            self.assertEqual(shuffled["answers"], ["a", "b", "c", "d"])
