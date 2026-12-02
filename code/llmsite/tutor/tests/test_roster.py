"""The teacher's roster on the dashboard.

One card per (student, class) that may need a check-in, a summary line, and a
table with one row per student. Everything is worked out per class from the
chats in the teacher's own sections, and from quiz averages alone. Only students
in a class the teacher teaches are on it. Admins who do not teach keep the old
table and see none of this; a teacher who is also an admin gets the roster for
their own classes with that old table below it.
"""

import re
from datetime import datetime, timedelta, timezone as dt_timezone
from pathlib import Path
from unittest import mock

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from ..models import Chat, SchoolAdminProfile
from ..views.accounts import MIN_GRADED_QUESTIONS_FOR_FLAG
from .base import MasteryPilotTestCase
from .test_progress_numbers import graded_quiz

NOW = datetime(2026, 6, 15, 12, 0, tzinfo=dt_timezone.utc)
ROSTER_CSS = Path(__file__).resolve().parents[2] / "static" / "css" / "roster.css"


class RosterWorld(MasteryPilotTestCase):
    """Lincoln School. Ms. T teaches Algebra 1 and Biology; Mr. O teaches Chemistry."""

    def setUp(self):
        patcher = mock.patch("django.utils.timezone.now", return_value=NOW)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.school = self.make_school("Lincoln")
        self.ms_t = self.make_teacher("ms_t", display_name="Ms. T")
        self.mr_o = self.make_teacher("mr_o", display_name="Mr. O")
        self.algebra = self.make_section(self.make_course(self.school, "Algebra 1"), self.ms_t)
        self.biology = self.make_section(self.make_course(self.school, "Biology"), self.ms_t)
        self.chemistry = self.make_section(self.make_course(self.school, "Chemistry"), self.mr_o)

    def student(self, name, *sections, **profile):
        profile.setdefault("school", self.school)
        user = self.make_student(name, **profile)
        for section in sections:
            self.enrol(user, section)
        return user

    def work(self, student, section, earned, possible, when=None):
        """A chat in *section* holding one graded quiz; *when* dates the student's message."""
        session = self.make_session(student, f"{student.username}-{section.course.name}", section=section)
        chat = self.make_chat(session, "user", "hello")
        if when is not None:
            Chat.objects.filter(pk=chat.pk).update(created_at=when)
        if possible:
            graded_quiz(session, earned=earned, possible=possible)
        return session

    def dashboard(self, viewer=None):
        self.client.force_login(viewer or self.ms_t)
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)
        return response

    def roster(self, viewer=None):
        return self.dashboard(viewer).context["roster"]

    @staticmethod
    def bands(roster, username):
        row = next(r for r in roster["rows"] if r["profile"].user.username == username)
        return {c["class_name"]: c["band"] for c in row["classes"]}

    @staticmethod
    def panel_html(response):
        html = response.content.decode()
        return html[html.index('id="roster-panel"'):html.index('id="roster-table"')]

    @staticmethod
    def table_html(response):
        html = response.content.decode()
        return html[html.index('id="roster-table"'):html.index('id="roster-footnote"')]


class BandTests(RosterWorld):
    def test_bands_and_their_boundaries(self):
        cases = [
            ("none", 0, 0),
            ("thin", 0, 1),
            ("thin", 0, 4),
            ("thin", 4, 4),
            ("support", 0, 5),
            ("support", 4, 10),
            ("support", 49, 100),
            ("checkin", 5, 10),     # exactly 50%
            ("checkin", 3, 5),
            ("checkin", 69, 100),
            ("ok", 7, 10),          # exactly 70%
            ("ok", 5, 5),
        ]
        for band, earned, possible in cases:
            with self.subTest(band=band, earned=earned, possible=possible):
                user = self.student("probe", self.algebra)
                self.work(user, self.algebra, earned, possible)

                self.assertEqual(self.bands(self.roster(), "probe"), {"Algebra 1": band})

                user.delete()

    def test_four_questions_are_thin_and_five_are_judged(self):
        a = self.student("four", self.algebra)
        b = self.student("five", self.algebra)
        self.work(a, self.algebra, 0, 4)
        self.work(b, self.algebra, 0, 5)

        roster = self.roster()

        self.assertEqual(self.bands(roster, "four"), {"Algebra 1": "thin"})
        self.assertEqual(self.bands(roster, "five"), {"Algebra 1": "support"})

    def test_a_classs_quizzes_add_up(self):
        user = self.student("pat", self.algebra)
        self.work(user, self.algebra, 0, 3)
        self.work(user, self.algebra, 1, 2)

        entry = self.roster()["rows"][0]["classes"][0]

        self.assertEqual((entry["questions"], entry["band"], entry["percent"]), (5, "support", 20))

    def test_an_ungraded_quiz_does_not_count(self):
        user = self.student("pat", self.algebra)
        session = self.make_session(user, "x", section=self.algebra)
        self.make_quiz(session, {}, status="submitted")

        self.assertEqual(self.bands(self.roster(), "pat"), {"Algebra 1": "none"})

    def test_the_percent_is_never_rounded_across_the_line_of_its_badge(self):
        user = self.student("edge", self.algebra, self.biology)
        self.work(user, self.algebra, 99.6, 200)     # 49.8% -> support, not "50%"
        self.work(user, self.biology, 139.6, 200)    # 69.8% -> check in, not "70%"

        entries = {c["class_name"]: c for c in self.roster()["rows"][0]["classes"]}

        self.assertEqual(entries["Algebra 1"]["percent"], 49)
        self.assertEqual(entries["Biology"]["percent"], 69)


class PerClassTests(RosterWorld):
    def test_one_student_can_need_support_in_one_class_and_be_on_track_in_another(self):
        sam = self.student("sam", self.algebra, self.biology)
        self.work(sam, self.algebra, 1, 10)
        self.work(sam, self.biology, 9, 10)

        roster = self.roster()

        self.assertEqual(self.bands(roster, "sam"), {"Algebra 1": "support", "Biology": "ok"})
        self.assertEqual(len(roster["rows"]), 1)
        self.assertEqual([(c["row"]["name"], c["klass"]["class_name"]) for c in roster["cards"]],
                         [("Sam", "Algebra 1")])

    def test_another_teachers_class_never_appears(self):
        sam = self.student("sam", self.algebra, self.chemistry)
        self.work(sam, self.algebra, 9, 10)
        self.work(sam, self.chemistry, 0, 10)
        otto = self.student("otto", self.chemistry)
        self.work(otto, self.chemistry, 0, 10)

        response = self.dashboard()
        roster = response.context["roster"]

        self.assertEqual(self.bands(roster, "sam"), {"Algebra 1": "ok"})
        self.assertEqual([r["profile"].user.username for r in roster["rows"]], ["sam"])
        self.assertEqual(roster["cards"], [])
        self.assertNotContains(response, "Chemistry")
        self.assertNotContains(response, "Otto")

    def test_a_student_who_left_the_class_drops_out_of_it(self):
        sam = self.student("sam", self.algebra, self.biology)
        self.work(sam, self.algebra, 0, 10)
        sam.studentprofile.enrollments.filter(section=self.algebra).delete()

        self.assertEqual(self.bands(self.roster(), "sam"), {"Biology": "none"})

    def test_intervention_list_keeps_its_shape(self):
        sam = self.student("sam", self.algebra, self.biology)
        self.work(sam, self.algebra, 1, 10)
        self.work(sam, self.biology, 6, 10)

        entries = self.dashboard().context["intervention_list"]

        self.assertEqual(
            [(p.user.username, level, count, section) for p, level, count, section in entries],
            [("sam", 1, 10, self.algebra), ("sam", 0, 10, self.biology)],
        )


class CardTests(RosterWorld):
    def test_cards_are_support_then_check_in_then_lowest_average_then_name(self):
        for name, section, earned, possible in [
            ("cal", self.algebra, 12, 20),   # 60% check in
            ("dee", self.algebra, 11, 20),   # 55% check in
            ("eve", self.biology, 8, 20),    # 40% support
            ("amy", self.algebra, 8, 20),    # 40% support, ahead of eve by name
            ("bob", self.algebra, 6, 20),    # 30% support
            ("fay", self.algebra, 18, 20),   # on track: no card
        ]:
            self.work(self.student(name, section), section, earned, possible)

        roster = self.roster()

        self.assertEqual(
            [c["row"]["profile"].user.username for c in roster["cards"]],
            ["bob", "amy", "eve", "dee", "cal"],
        )

    def test_a_card_says_who_where_how_bad_and_when(self):
        ada = self.student("ada", self.algebra)
        self.work(ada, self.algebra, 21, 50, when=NOW - timedelta(days=2))

        response = self.dashboard()
        panel = self.panel_html(response)

        self.assertIn('<span class="roster-name">Ada</span>', panel)
        self.assertIn("&middot; Algebra 1", panel)
        self.assertIn("Needs support", panel)
        self.assertIn("Quiz average <b>42%</b> across 50 questions &middot; last active 2 days ago", panel)
        self.assertIn(
            "Based on quiz averages only, once a student has at least "
            f"{MIN_GRADED_QUESTIONS_FOR_FLAG} graded questions in a class. "
            "Read the chats before you decide.",
            panel,
        )
        self.assertIn("May need a check-in", panel)

    def test_the_note_uses_the_minimum_from_the_view(self):
        self.work(self.student("ada", self.algebra), self.algebra, 0, 10)

        with mock.patch("tutor.views.accounts.MIN_GRADED_QUESTIONS_FOR_FLAG", 7):
            panel = self.panel_html(self.dashboard())

        self.assertIn("at least 7 graded questions in a class", panel)

    def test_the_card_links_go_where_the_table_buttons_go(self):
        ada = self.student("ada", self.algebra)
        self.work(ada, self.algebra, 1, 10)

        panel = self.panel_html(self.dashboard())

        self.assertRegex(panel, r'href="/chat/history/\?student_id=%d"[^>]*>Read chats</a>' % ada.id)
        self.assertRegex(panel, r'href="/progress/\?student_id=%d"[^>]*>Progress</a>' % ada.id)

    def test_nothing_flagged_makes_the_panel_one_line(self):
        for name, earned, possible in [("ok1", 9, 10), ("thin1", 0, 3), ("none1", 0, 0)]:
            self.work(self.student(name, self.algebra), self.algebra, earned, possible)

        response = self.dashboard()
        panel = self.panel_html(response)

        self.assertIn(
            "No one is below the check-in line. 1 of 3 students has enough quiz answers to judge.", panel
        )
        self.assertNotIn("roster-card", panel)
        self.assertNotContains(response, "Read the chats before you decide.")

    def test_the_empty_line_uses_have_for_more_than_one(self):
        for name in ("a1", "a2"):
            self.work(self.student(name, self.algebra), self.algebra, 10, 10)
        self.student("a3", self.algebra)

        self.assertIn(
            "2 of 3 students have enough quiz answers to judge.", self.panel_html(self.dashboard())
        )

    def test_the_empty_line_for_one_student(self):
        self.work(self.student("solo", self.algebra), self.algebra, 10, 10)

        self.assertIn(
            "No one is below the check-in line. 1 of 1 student has enough quiz answers to judge.",
            self.panel_html(self.dashboard()),
        )

    def test_judged_counts_a_student_with_any_class_at_five_questions(self):
        sam = self.student("sam", self.algebra, self.biology)
        self.work(sam, self.algebra, 5, 5)
        self.work(sam, self.biology, 1, 2)

        self.assertIn("1 of 1 student has enough", self.panel_html(self.dashboard()))


class SummaryTests(RosterWorld):
    def populate(self):
        specs = {
            "amy": [(self.algebra, 3, 10)],                              # needs support
            "bob": [(self.algebra, 6, 10)],                              # check in
            "cal": [(self.algebra, 9, 10), (self.biology, 1, 10)],       # ok + support
            "dee": [(self.algebra, 3, 4)],                               # thin
            "eve": [(self.algebra, 9, 10), (self.biology, 1, 3)],        # ok + thin
            "fay": [(self.algebra, 10, 10)],                             # ok
            "gus": [(self.algebra, 0, 0)],                               # none
            "hal": [(self.algebra, 0, 0), (self.biology, 0, 0)],         # none + none
            "ivy": [(self.algebra, 0, 0), (self.biology, 10, 10)],       # none + ok
        }
        for name, classes in specs.items():
            user = self.student(name, *{s for s, _, _ in classes})
            for section, earned, possible in classes:
                self.work(user, section, earned, possible)

    def test_counts_are_per_student(self):
        self.populate()

        self.assertEqual(
            self.roster()["summary"],
            "9 students · 3 may need a check-in · 2 without enough quiz answers yet"
            " · 2 have not taken a quiz",
        )

    def test_the_summary_is_on_the_page_under_the_heading(self):
        self.populate()

        response = self.dashboard()

        # The page heading (set by the section switcher) says "Your students"
        # for a teacher, with the summary line straight under it.
        self.assertContains(response, 'title = "Your students";')
        self.assertNotContains(response, "View students in your class.")
        self.assertContains(response, 'id="roster-summary"')
        self.assertContains(response, "9 students · 3 may need a check-in")

    def test_singular(self):
        self.student("gus", self.algebra)

        self.assertEqual(
            self.roster()["summary"],
            "1 student · 0 may need a check-in · 0 without enough quiz answers yet"
            " · 1 has not taken a quiz",
        )

    def test_one_flagged_student(self):
        self.work(self.student("amy", self.algebra), self.algebra, 0, 10)

        self.assertIn("1 student · 1 may need a check-in", self.roster()["summary"])


class TableTests(RosterWorld):
    def test_one_row_per_student_worst_class_first_then_name(self):
        SummaryTests.populate(self)

        response = self.dashboard()
        roster = response.context["roster"]

        self.assertEqual(
            [r["profile"].user.username for r in roster["rows"]],
            ["amy", "cal", "bob", "eve", "fay", "ivy", "dee", "gus", "hal"],
        )
        self.assertEqual(self.table_html(response).count('class="roster-row"'), 9)

    def test_a_row_shows_name_email_grade_and_each_class(self):
        sam = self.student("sam", self.algebra, self.biology, grade="9")
        self.work(sam, self.algebra, 5, 12)
        self.work(sam, self.biology, 2, 3)

        table = self.table_html(self.dashboard())

        self.assertIn('<span class="roster-name">Sam</span>', table)
        self.assertIn("sam@example.com &middot; Grade 9", table)
        self.assertIn("42% &middot; 12&nbsp;q", table)
        self.assertIn("67% &middot; 3&nbsp;q", table)
        self.assertIn("Needs support", table)
        self.assertIn("Not enough data yet", table)
        for heading in ("Student", "Classes", "Last active", "Actions"):
            self.assertIn(f">{heading}</th>", table)

    def test_a_class_with_no_quizzes_has_no_numbers(self):
        self.student("gus", self.algebra)

        table = self.table_html(self.dashboard())

        self.assertIn("No quizzes yet", table)
        self.assertNotIn("roster-nums", table)

    def test_each_row_keeps_the_two_buttons(self):
        sam = self.student("sam", self.algebra)

        table = self.table_html(self.dashboard())

        self.assertIn('class="inline-flex items-center rounded-lg border px-3 py-1 text-xs font-semibold hover:bg-gray-50 chat-history-btn"', table)
        self.assertIn('data-student-id="%d"' % sam.id, table)
        self.assertIn('data-user-id="%d"' % sam.id, table)
        self.assertIn("view-progress-btn", table)

    def test_footnote(self):
        self.student("sam", self.algebra)

        self.assertContains(
            self.dashboard(), "Quiz answer keys are AI-written and occasionally wrong."
        )

    def test_a_pure_teacher_gets_no_all_students_table(self):
        self.student("mine", self.algebra)

        response = self.dashboard()

        self.assertEqual(response.context["all_students_heading"], "")
        self.assertNotContains(response, ">Sections</th>")
        self.assertNotContains(response, "All students")

    def test_a_teacher_who_is_also_school_admin_keeps_the_whole_school_below_the_roster(self):
        SchoolAdminProfile.objects.create(user=self.ms_t, school=self.school)
        mine = self.student("mine", self.algebra)
        self.work(mine, self.algebra, 10, 10)
        self.student("elsewhere", self.chemistry)

        response = self.dashboard()
        roster = response.context["roster"]
        html = response.content.decode()

        # The roster, its summary and its counts cover only their own class.
        self.assertEqual([r["profile"].user.username for r in roster["rows"]], ["mine"])
        self.assertTrue(roster["summary"].startswith("1 student · 0 may need a check-in"))
        self.assertIn("1 of 1 student has enough quiz answers", self.panel_html(response))
        self.assertNotIn("Elsewhere", self.table_html(response))
        # Below it, the table an admin sees, with everyone in the school.
        self.assertEqual(response.context["all_students_heading"], "All students in your school")
        self.assertContains(response, ">All students in your school</h3>")
        for heading in ("Name", "Email", "Grade", "Sections"):
            self.assertContains(response, f">{heading}</th>")
        self.assertGreater(html.index("All students in your school"), html.index('id="roster-footnote"'))
        self.assertIn("Elsewhere", html[html.index("All students in your school"):])

    def test_a_district_admin_who_teaches_keeps_every_student_below_the_roster(self):
        from ..models import AdminProfile

        boss = self.make_teacher("dist_t", display_name="Dist T")
        AdminProfile.objects.create(user=boss)
        physics = self.make_section(self.make_course(self.school, "Physics"), boss)
        mine = self.student("mine", physics)
        self.work(mine, physics, 0, 10)
        self.student("elsewhere", self.chemistry)

        response = self.dashboard(boss)
        roster = response.context["roster"]

        self.assertEqual([r["profile"].user.username for r in roster["rows"]], ["mine"])
        self.assertTrue(roster["summary"].startswith("1 student · 1 may need a check-in"))
        self.assertEqual(response.context["all_students_heading"], "All students")
        self.assertContains(response, ">All students</h3>")
        self.assertContains(response, ">Sections</th>")
        self.assertNotIn("Elsewhere", self.table_html(response))
        self.assertIn("Elsewhere", response.content.decode().split(">All students</h3>")[1])


class LastActiveTests(RosterWorld):
    def last_active(self, student):
        return next(
            r for r in self.roster()["rows"] if r["profile"].user == student
        )["last_active_text"]

    def test_today_yesterday_days_and_never(self):
        cases = [
            ("Today", NOW - timedelta(minutes=5)),
            ("Yesterday", NOW - timedelta(days=1)),
            ("Yesterday", NOW - timedelta(hours=13)),    # 23:00 the evening before
            ("2 days ago", NOW - timedelta(days=2)),
            ("30 days ago", NOW - timedelta(days=30)),
        ]
        for text, when in cases:
            with self.subTest(text=text, when=when):
                user = self.student("probe", self.algebra)
                self.work(user, self.algebra, 10, 10, when=when)

                self.assertEqual(self.last_active(user), text)

                user.delete()

    def test_never(self):
        user = self.student("quiet", self.algebra)

        self.assertEqual(self.last_active(user), "Never")

    def test_it_is_the_latest_across_the_teachers_classes_only(self):
        user = self.student("sam", self.algebra, self.biology, self.chemistry)
        self.work(user, self.algebra, 10, 10, when=NOW - timedelta(days=5))
        self.work(user, self.biology, 10, 10, when=NOW - timedelta(days=3))
        self.work(user, self.chemistry, 10, 10, when=NOW)

        self.assertEqual(self.last_active(user), "3 days ago")

    def test_only_what_the_student_wrote_counts(self):
        user = self.student("sam", self.algebra)
        session = self.work(user, self.algebra, 10, 10, when=NOW - timedelta(days=4))
        reply = self.make_chat(session, "assistant", "hi")
        Chat.objects.filter(pk=reply.pk).update(created_at=NOW)

        self.assertEqual(self.last_active(user), "4 days ago")

    def test_a_card_says_when_too(self):
        user = self.student("sam", self.algebra)
        self.work(user, self.algebra, 0, 10, when=NOW - timedelta(hours=13))

        self.assertIn("last active yesterday", self.panel_html(self.dashboard()))


class NavTests(RosterWorld):
    def test_the_students_button_counts_students_who_may_need_a_check_in(self):
        sam = self.student("sam", self.algebra, self.biology)
        self.work(sam, self.algebra, 0, 10)
        self.work(sam, self.biology, 0, 10)
        self.work(self.student("amy", self.algebra), self.algebra, 6, 10)
        self.work(self.student("fay", self.algebra), self.algebra, 10, 10)

        response = self.dashboard()

        # Two students, though sam has two flagged classes.
        self.assertContains(
            response, '<span class="roster-count" role="img" aria-label="2 need attention">2</span>'
        )

    def test_one_student_reads_needs(self):
        self.work(self.student("amy", self.algebra), self.algebra, 0, 10)

        self.assertContains(self.dashboard(), 'aria-label="1 needs attention"')

    def test_no_badge_when_nobody_is_flagged(self):
        self.work(self.student("fay", self.algebra), self.algebra, 10, 10)

        self.assertNotContains(self.dashboard(), "roster-count")

    def test_teachers_have_no_intervention_button_or_section(self):
        self.work(self.student("amy", self.algebra), self.algebra, 0, 10)

        response = self.dashboard()

        self.assertNotContains(response, 'data-section="intervention"')
        self.assertNotContains(response, "section-intervention")
        self.assertNotContains(response, "Intervention")


class AdminTests(RosterWorld):
    def setUp(self):
        super().setUp()
        self.work(self.student("amy", self.algebra), self.algebra, 0, 10)
        self.boss = self.make_school_admin("boss", school=self.school)
        self.district = self.make_admin("district")

    def test_admins_who_do_not_teach_keep_the_old_table_and_get_no_roster(self):
        for viewer in (self.boss, self.district):
            with self.subTest(viewer=viewer.username):
                response = self.dashboard(viewer)

                self.assertIsNone(response.context["roster"])
                for heading in ("Name", "Email", "Grade", "Sections", "Actions"):
                    self.assertContains(response, f">{heading}</th>")
                self.assertContains(response, "Algebra 1")
                for absent in ("roster-panel", "roster-summary", "roster-table", "roster-count",
                               "Your students", "May need a check-in", "AI-written",
                               "css/roster.css"):
                    self.assertNotContains(response, absent)


class AssetTests(RosterWorld):
    def test_the_stylesheet_is_linked_for_teachers(self):
        self.student("sam", self.algebra)

        html = self.dashboard().content.decode()

        link = '<link rel="stylesheet" href="/static/css/roster.css">'
        self.assertIn(link, html)
        # In the head, so the page is styled from the first paint.
        self.assertLess(html.index(link), html.index("</head>"))

    def test_the_stylesheet_defines_every_badge_and_a_phone_layout(self):
        css = ROSTER_CSS.read_text(encoding="utf-8")

        for band in ("support", "checkin", "ok", "thin", "none"):
            # The whole selector, so ".roster-badge--supportx" does not pass.
            self.assertRegex(css, rf"\.roster-badge--{band}\s*[,{{]")
        self.assertIn("@media (max-width: 48rem)", css)
        self.assertNotIn("\r", css)

    def test_every_badge_has_a_word_and_the_flagged_ones_an_icon(self):
        sam = self.student("sam", self.algebra, self.biology)
        self.work(sam, self.algebra, 0, 10)
        self.work(sam, self.biology, 6, 10)
        self.work(self.student("fay", self.algebra), self.algebra, 10, 10)
        self.work(self.student("dee", self.algebra), self.algebra, 1, 2)
        self.student("gus", self.algebra)

        html = self.dashboard().content.decode()

        for band, label in (("support", "Needs support"), ("checkin", "Check in"), ("ok", "On track")):
            with self.subTest(band=band):
                self.assertRegex(
                    html,
                    r'roster-badge--%s"><svg [^>]*aria-hidden="true"[^>]*>.*?</svg>%s</span>' % (band, label),
                )
        self.assertIn('<span class="roster-badge roster-badge--thin">Not enough data yet</span>', html)
        self.assertIn('<span class="roster-badge roster-badge--none">No quizzes yet</span>', html)


class QueryCountTests(RosterWorld):
    def queries(self):
        self.client.force_login(self.ms_t)
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)
        return len(queries), len(response.context["roster"]["rows"])

    def test_the_count_does_not_grow_with_the_number_of_students(self):
        self.work(self.student("first", self.algebra, self.biology), self.algebra, 0, 10)
        one_count, one_rows = self.queries()

        for n in range(6):
            user = self.student(f"extra{n}", self.algebra, self.biology)
            self.work(user, self.algebra, 0, 10, when=NOW)
            self.work(user, self.biology, 8, 10, when=NOW)
        many_count, many_rows = self.queries()

        self.assertEqual((one_rows, many_rows), (1, 7))
        self.assertEqual(one_count, many_count)
