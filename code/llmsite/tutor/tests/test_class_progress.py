"""Staff numbers and flags are per class.

A teacher's view of a student's progress, and the Struggling/Failing list, are
worked out only from the chats the teacher may read: chats in their own
sections whose owner is still enrolled there. Admins' numbers stay
whole-student; only teachers get an Intervention list. The student's own
totals, and the cached StudentProgress row, stay whole-student.
"""

from datetime import datetime, timedelta

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from ..models import Chat, Enrollment, Quiz, SchoolAdminProfile, Session, StudentProgress
from ..utils import (
    calculate_activity_streak, calculate_student_progress, progress_by_class,
    progress_metrics, teacher_sessions, visible_sessions,
)
from .base import MasteryPilotTestCase
from .test_progress_numbers import graded_quiz

ALGEBRA = "sam-algebra"
BIOLOGY = "sam-biology"
LOOSE = "sam-no-class"


class ClassWorld(MasteryPilotTestCase):
    """Lincoln School. Ms. A teaches Algebra 1, Mr. B Biology and Ms. Lee
    Chemistry (she is also Lincoln's school admin).

    sam is in Ms. A's and Mr. B's classes: 5/5 in Algebra, 0/5 in Biology and
    2/5 in a chat with no class, so 7/15 overall. kim is in Ms. A's and Ms.
    Lee's classes: 1/5 in Algebra and 3/5 in Chemistry.
    """

    def setUp(self):
        self.school = self.make_school("Lincoln")
        self.algebra = self.make_course(self.school, "Algebra 1")
        self.biology = self.make_course(self.school, "Biology")
        self.chemistry = self.make_course(self.school, "Chemistry")

        self.ms_a = self.make_teacher("ms_a", display_name="Ms. A")
        self.mr_b = self.make_teacher("mr_b", display_name="Mr. B")
        self.ms_lee = self.make_teacher("ms_lee", display_name="Ms. Lee")
        self.a_algebra = self.make_section(self.algebra, self.ms_a)
        self.b_biology = self.make_section(self.biology, self.mr_b)
        self.lee_chemistry = self.make_section(self.chemistry, self.ms_lee)

        SchoolAdminProfile.objects.create(user=self.ms_lee, school=self.school)
        self.school_admin = self.make_school_admin("boss", school=self.school)
        self.district = self.make_admin("district")

        self.sam = self.make_student("sam", school=self.school)
        self.kim = self.make_student("kim", school=self.school)
        self.enrol(self.sam, self.a_algebra)
        self.enrol(self.sam, self.b_biology)
        self.enrol(self.kim, self.a_algebra)
        self.enrol(self.kim, self.lee_chemistry)

        now = timezone.now()
        self.s_algebra = self.chat(self.sam, ALGEBRA, self.a_algebra, 5, 5, now - timedelta(hours=3))
        self.s_biology = self.chat(self.sam, BIOLOGY, self.b_biology, 0, 5, now - timedelta(hours=2))
        self.s_loose = self.chat(self.sam, LOOSE, None, 2, 5, now - timedelta(hours=1))
        self.chat(self.kim, "kim-algebra", self.a_algebra, 1, 5)
        self.chat(self.kim, "kim-chemistry", self.lee_chemistry, 3, 5)

    def chat(self, owner, title, section, earned, possible, created=None):
        """A chat with one student message and one graded quiz."""
        session = self.make_session(owner, title, section=section)
        if created is not None:
            Session.objects.filter(pk=session.pk).update(created_at=created)
        self.make_chat(session, "user", f"hello from {title}")
        graded_quiz(session, earned=earned, possible=possible)
        return session

    def progress(self, viewer, student=None):
        self.client.force_login(viewer)
        response = self.client.get(
            reverse("progress_detail"), {"student_id": student.id} if student else {}
        )
        self.assertEqual(response.status_code, 200)
        return response

    def dashboard(self, viewer):
        self.client.force_login(viewer)
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)
        return response

    def flags(self, viewer):
        """{(username, level, section label)} on *viewer*'s dashboard."""
        return {
            (profile.user.username, level, str(section))
            for profile, level, _count, section in self.dashboard(viewer).context["intervention_list"]
        }


class StaffNumbersTests(ClassWorld):
    def test_a_teachers_numbers_count_only_their_class(self):
        metrics = self.progress(self.ms_a, self.sam).context["metrics"]

        self.assertEqual(metrics["quiz_average"], 100)
        self.assertEqual(metrics["total_sessions"], 1)
        self.assertEqual(metrics["total_quizzes"], 1)
        self.assertEqual(metrics["total_messages"], 1)
        # The class-less chat is sam's newest, but Ms. A may not read it.
        self.assertEqual(metrics["current_module"], ALGEBRA)

    def test_another_teachers_numbers_are_theirs_alone(self):
        metrics = self.progress(self.mr_b, self.sam).context["metrics"]

        self.assertEqual(metrics["quiz_average"], 0)
        self.assertEqual(metrics["total_sessions"], 1)
        self.assertEqual(metrics["current_module"], BIOLOGY)

    def test_an_admins_numbers_are_whole_student(self):
        for viewer in (self.school_admin, self.district):
            with self.subTest(viewer=viewer.username):
                metrics = self.progress(viewer, self.sam).context["metrics"]

                self.assertAlmostEqual(metrics["quiz_average"], 7 / 15 * 100)
                self.assertEqual(metrics["total_sessions"], 3)
                self.assertEqual(metrics["total_quizzes"], 3)
                self.assertEqual(metrics["total_messages"], 3)
                self.assertEqual(metrics["current_module"], LOOSE)

    def test_viewing_a_student_leaves_the_cached_row_whole_student(self):
        self.progress(self.ms_a, self.sam)

        row = self.sam.progress
        self.assertAlmostEqual(float(row.quiz_average), 7 / 15, places=2)
        self.assertEqual(row.total_sessions, 3)

    def test_the_students_own_page_is_whole_student(self):
        metrics = self.progress(self.sam).context["metrics"]

        self.assertAlmostEqual(metrics["quiz_average"], 7 / 15 * 100)
        self.assertEqual(metrics["total_sessions"], 3)
        self.assertEqual(metrics["current_module"], LOOSE)

    def test_the_landing_page_still_shows_whole_student_totals(self):
        self.client.force_login(self.sam)
        response = self.client.get(reverse("landing"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["progress"].total_sessions, 3)
        self.assertAlmostEqual(float(response.context["quiz_avg"]), 7 / 15 * 100, delta=0.5)

    def test_a_teachers_activity_numbers_come_from_their_class(self):
        # sam last worked in Algebra three days ago and is active in Biology
        # today, where he also walked away from a quiz.
        old = timezone.now() - timedelta(days=3)
        Chat.objects.filter(session=self.s_algebra).update(created_at=old)
        Quiz.objects.filter(session=self.s_algebra).update(started_at=old)
        Quiz.objects.create(session=self.s_biology, status="submitted", quiz_json={"test": {}})

        ms_a = self.progress(self.ms_a, self.sam).context["metrics"]
        mr_b = self.progress(self.mr_b, self.sam).context["metrics"]

        self.assertEqual(ms_a["abandoned_quizzes"], 0)
        self.assertEqual(ms_a["activity_streak"], 0)
        self.assertAlmostEqual(
            datetime.fromisoformat(ms_a["last_activity"]).timestamp(), old.timestamp(), delta=1
        )
        self.assertEqual(mr_b["abandoned_quizzes"], 1)
        self.assertEqual(mr_b["activity_streak"], 1)

    def test_a_student_who_left_the_class_drops_out_of_the_teachers_numbers(self):
        # sam moves out of Ms. A's Algebra but stays in her Geometry class.
        geometry = self.make_course(self.school, "Geometry")
        a_geometry = self.make_section(geometry, self.ms_a)
        self.enrol(self.sam, a_geometry)
        self.chat(self.sam, "sam-geometry", a_geometry, 3, 5)
        Enrollment.objects.filter(student__user=self.sam, section=self.a_algebra).delete()

        metrics = self.progress(self.ms_a, self.sam).context["metrics"]

        self.assertEqual(metrics["total_sessions"], 1)
        self.assertAlmostEqual(metrics["quiz_average"], 60)
        self.assertEqual(metrics["current_module"], "sam-geometry")


class ClassRowsTests(ClassWorld):
    @staticmethod
    def summary(response):
        return [
            (row["label"], row["total_sessions"], row["total_quizzes"], row["quiz_average"])
            for row in response.context["class_rows"]
        ]

    def test_a_teacher_gets_only_their_class(self):
        response = self.progress(self.ms_a, self.sam)

        self.assertEqual(self.summary(response), [("Algebra 1 — Ms. A", 1, 1, 100)])
        self.assertEqual(response.context["class_rows"][0]["section"], self.a_algebra)
        self.assertContains(response, "By class")

    def test_an_admin_gets_every_row_with_no_class_last(self):
        for viewer in (self.school_admin, self.district):
            with self.subTest(viewer=viewer.username):
                response = self.progress(viewer, self.sam)

                self.assertEqual(self.summary(response), [
                    ("Algebra 1 — Ms. A", 1, 1, 100),
                    ("Biology — Mr. B", 1, 1, 0),
                    ("No class", 1, 1, 40),
                ])
                self.assertIsNone(response.context["class_rows"][-1]["section"])

    def test_the_students_own_page_gets_every_row(self):
        response = self.progress(self.sam)

        self.assertEqual(self.summary(response), [
            ("Algebra 1 — Ms. A", 1, 1, 100),
            ("Biology — Mr. B", 1, 1, 0),
            ("No class", 1, 1, 40),
        ])
        self.assertContains(response, "No class")

    def test_a_teacher_who_is_also_school_admin_sees_everything_on_their_schools_students(self):
        response = self.progress(self.ms_lee, self.sam)

        self.assertEqual(len(response.context["class_rows"]), 3)
        self.assertEqual(response.context["metrics"]["total_sessions"], 3)

    def test_rows_are_ordered_by_course_name_then_section_id(self):
        # A second Algebra section, made after Ms. A's, sorts after it.
        other = self.make_teacher("ms_z", display_name="Ms. Z")
        z_algebra = self.make_section(self.algebra, other)
        self.chat(self.sam, "sam-algebra-z", z_algebra, 1, 2)

        rows = progress_by_class(Session.objects.filter(owner=self.sam))

        self.assertEqual(
            [row["label"] for row in rows],
            ["Algebra 1 — Ms. A", "Algebra 1 — Ms. Z", "Biology — Mr. B", "No class"],
        )

    def test_a_class_without_possible_points_has_no_average(self):
        session = self.make_session(self.kim, "kim-quizless", section=self.a_algebra)
        Session.objects.filter(owner=self.kim).exclude(pk=session.pk).delete()

        rows = progress_by_class(Session.objects.filter(owner=self.kim))

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["total_sessions"], 1)
        self.assertEqual(rows[0]["total_quizzes"], 0)
        self.assertIsNone(rows[0]["quiz_average"])

    def test_an_empty_average_shows_a_dash(self):
        Session.objects.filter(owner=self.sam, section=self.a_algebra).update(section=None)
        Quiz.objects.filter(session__owner=self.sam).delete()

        response = self.progress(self.sam)

        self.assertEqual(len(response.context["class_rows"]), 2)
        self.assertEqual(
            {row["label"]: row["quiz_average"] for row in response.context["class_rows"]},
            {"Biology — Mr. B": None, "No class": None},
        )

    def test_no_chats_means_no_table(self):
        newcomer = self.make_student("newcomer", school=self.school)

        response = self.progress(newcomer)

        self.assertEqual(response.context["class_rows"], [])
        self.assertNotContains(response, "By class")

    def test_row_counts_use_a_fixed_number_of_queries(self):
        sessions = Session.objects.filter(owner=self.sam)
        with CaptureQueriesContext(connection) as few:
            progress_by_class(sessions)
        for n in range(6):
            self.chat(self.sam, f"extra-{n}", self.a_algebra, 1, 1)
        with CaptureQueriesContext(connection) as many:
            progress_by_class(sessions)

        self.assertEqual(len(few), len(many))


class InterventionPerClassTests(ClassWorld):
    def test_a_student_failing_one_class_is_flagged_by_that_teacher_only(self):
        self.assertEqual(self.flags(self.mr_b), {("sam", 1, "Biology — Mr. B")})
        # Ms. A sees sam at 100% in her class, but kim at 20%.
        self.assertEqual(self.flags(self.ms_a), {("kim", 1, "Algebra 1 — Ms. A")})

    def test_the_alert_is_set_when_anyone_is_failing(self):
        self.assertTrue(self.dashboard(self.mr_b).context["intervention_alert"])

    def test_struggling_is_not_an_alert(self):
        response = self.dashboard(self.ms_lee)

        self.assertEqual(
            {(p.user.username, level) for p, level, _, _ in response.context["intervention_list"]},
            {("kim", 0)},
        )
        self.assertFalse(response.context["intervention_alert"])

    def test_the_class_is_shown_in_the_roster(self):
        response = self.dashboard(self.mr_b)

        self.assertContains(response, '<span class="roster-class-name">Biology</span>')
        self.assertContains(response, ">Classes</th>")

    def test_the_question_count_is_for_the_class(self):
        entry = self.dashboard(self.mr_b).context["intervention_list"][0]

        self.assertEqual(entry[2], 5)
        self.assertIsInstance(entry[2], int)

    def test_a_chat_with_no_class_never_flags(self):
        loner = self.make_student("loner", school=self.school)
        self.chat(loner, "loner-chat", None, 0, 10)

        for viewer in (self.ms_a, self.mr_b, self.ms_lee, self.school_admin, self.district):
            with self.subTest(viewer=viewer.username):
                self.assertNotIn("loner", {name for name, _, _ in self.flags(viewer)})

    def test_a_student_who_left_the_section_stops_flagging(self):
        self.assertIn(("sam", 1, "Biology — Mr. B"), self.flags(self.mr_b))

        Enrollment.objects.filter(student__user=self.sam, section=self.b_biology).delete()

        self.assertEqual(self.flags(self.mr_b), set())

    def test_the_minimum_applies_per_class(self):
        # 4 questions at 0% in each of two classes: 8 in all, but 4 per class.
        pat = self.make_student("pat", school=self.school)
        self.enrol(pat, self.a_algebra)
        self.enrol(pat, self.b_biology)
        self.chat(pat, "pat-algebra", self.a_algebra, 0, 4)
        self.chat(pat, "pat-biology", self.b_biology, 0, 4)

        for viewer in (self.ms_a, self.mr_b):
            with self.subTest(viewer=viewer.username):
                self.assertNotIn("pat", {name for name, _, _ in self.flags(viewer)})

    def test_the_minimum_counts_questions_across_a_classs_quizzes(self):
        pat = self.make_student("pat", school=self.school)
        self.enrol(pat, self.b_biology)
        self.chat(pat, "pat-one", self.b_biology, 0, 3)
        self.chat(pat, "pat-two", self.b_biology, 0, 2)

        self.assertIn(("pat", 1, "Biology — Mr. B"), self.flags(self.mr_b))

    def test_a_teacher_who_is_also_school_admin_is_flagged_only_for_their_own_sections(self):
        # kim is 20% in Ms. A's Algebra and 60% in Ms. Lee's Chemistry; sam is 0%
        # in Biology. Ms. Lee is Lincoln's school admin, but flags follow what she teaches.
        self.assertEqual(self.flags(self.ms_lee), {("kim", 0, "Chemistry — Ms. Lee")})

    def test_entries_are_ordered_by_student_name_then_course(self):
        # kim is Failing in Algebra and Struggling in Chemistry: both are Ms. A's
        # once Ms. A also teaches Chemistry.
        other = self.make_section(self.chemistry, self.ms_a)
        Enrollment.objects.filter(student__user=self.kim, section=self.lee_chemistry).delete()
        self.enrol(self.kim, other)
        self.chat(self.kim, "kim-chem-a", other, 3, 5)
        zed = self.make_student("aaron", school=self.school)
        self.enrol(zed, self.a_algebra)
        self.chat(zed, "aaron-algebra", self.a_algebra, 0, 5)

        entries = self.dashboard(self.ms_a).context["intervention_list"]

        self.assertEqual(
            [(e[0].user.username, e[3].course.name) for e in entries],
            [("aaron", "Algebra 1"), ("kim", "Algebra 1"), ("kim", "Chemistry")],
        )


class AdminsHaveNoInterventionTests(ClassWorld):
    def test_admins_get_an_empty_list_and_no_section(self):
        for viewer in (self.school_admin, self.district):
            with self.subTest(viewer=viewer.username):
                response = self.dashboard(viewer)

                self.assertEqual(response.context["intervention_list"], [])
                self.assertFalse(response.context["intervention_alert"])
                self.assertFalse(response.context["shows_intervention"])
                self.assertNotContains(response, "section-intervention")
                self.assertNotContains(response, 'data-section="intervention"')

    def test_a_superuser_gets_none_either(self):
        response = self.dashboard(self.make_superuser("root"))

        self.assertEqual(response.context["intervention_list"], [])
        self.assertNotContains(response, "section-intervention")

    def test_teachers_get_the_roster_panel_not_an_intervention_tab(self):
        for viewer in (self.ms_a, self.ms_lee):
            with self.subTest(viewer=viewer.username):
                response = self.dashboard(viewer)

                self.assertTrue(response.context["shows_intervention"])
                self.assertContains(response, 'id="roster-panel"')
                self.assertNotContains(response, 'id="section-intervention"')
                self.assertNotContains(response, 'data-section="intervention"')

    def test_a_teacher_with_nothing_flagged_still_gets_the_panel(self):
        Quiz.objects.all().delete()
        response = self.dashboard(self.mr_b)

        self.assertEqual(response.context["intervention_list"], [])
        self.assertContains(response, 'id="roster-panel"')


class FlagQueryCountTests(ClassWorld):
    def add_flagged_students(self, count):
        for n in range(count):
            student = self.make_student(f"extra{n}", school=self.school)
            self.enrol(student, self.b_biology)
            self.chat(student, f"extra{n}-biology", self.b_biology, 0, 5)

    def queries(self):
        self.client.force_login(self.mr_b)
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)
        return len(queries), len(response.context["intervention_list"])

    def test_the_count_does_not_grow_with_the_number_of_students(self):
        one_count, one_flagged = self.queries()
        self.add_flagged_students(3)
        four_count, four_flagged = self.queries()

        self.assertEqual((one_flagged, four_flagged), (1, 4))
        self.assertEqual(one_count, four_count)


class HelperTests(ClassWorld):
    def test_teacher_sessions_are_the_teachers_own_enrolled_chats(self):
        self.assertEqual(
            set(teacher_sessions(self.ms_a).values_list("title", flat=True)),
            {ALGEBRA, "kim-algebra"},
        )

    def test_teacher_sessions_drop_a_student_who_left(self):
        Enrollment.objects.filter(student__user=self.kim, section=self.a_algebra).delete()

        self.assertEqual(
            set(teacher_sessions(self.ms_a).values_list("title", flat=True)), {ALGEBRA}
        )

    def test_teacher_sessions_are_empty_for_everyone_else(self):
        from django.contrib.auth.models import AnonymousUser

        for user in (self.school_admin, self.district, self.sam, AnonymousUser()):
            with self.subTest(user=str(user)):
                self.assertFalse(teacher_sessions(user).exists())

    def test_visible_sessions_for_a_teacher_is_teacher_sessions(self):
        self.assertEqual(
            set(visible_sessions(self.mr_b)), set(teacher_sessions(self.mr_b))
        )

    def test_visible_sessions_for_a_dual_role_user_is_the_union(self):
        titles = set(visible_sessions(self.ms_lee).values_list("title", flat=True))

        self.assertEqual(
            titles, {ALGEBRA, BIOLOGY, LOOSE, "kim-algebra", "kim-chemistry"}
        )

    def test_progress_metrics_saves_nothing(self):
        before = list(StudentProgress.objects.values())

        progress_metrics(Session.objects.filter(owner=self.sam))

        self.assertEqual(list(StudentProgress.objects.values()), before)

    def test_progress_metrics_over_all_chats_matches_calculate_student_progress(self):
        whole = calculate_student_progress(self.sam)

        self.assertEqual(progress_metrics(Session.objects.filter(owner=self.sam)), whole)

    def test_the_streak_follows_the_chats_it_is_given(self):
        # Only the Algebra chat is from today; push the rest out of the streak.
        old = timezone.now() - timedelta(days=10)
        Chat.objects.filter(session__owner=self.sam).exclude(session=self.s_algebra).update(created_at=old)
        Quiz.objects.filter(session__owner=self.sam).exclude(session=self.s_algebra).update(started_at=old)

        self.assertEqual(
            progress_metrics(Session.objects.filter(pk=self.s_biology.pk))["activity_streak"], 0
        )
        self.assertEqual(
            progress_metrics(Session.objects.filter(pk=self.s_algebra.pk))["activity_streak"], 1
        )
        self.assertEqual(calculate_activity_streak(self.sam), 1)
