"""A teacher can run test chats in a class they teach.

Test chats are the teacher's own: the tutor treats them like a student's chat in
that class, but nobody else sees them and they count toward nobody's numbers.
They stay out of every staff path without any change to it, because those paths
look at chats of enrolled students and a teacher is not one.

Uses the shared world of test_schools_sections: Alpha School has Algebra 1
(Ms. A's section and Ms. C's) and Biology (Mr. B's); Beta School has its own
Algebra 1 (Mr. D's). ada is in Ms. A's Algebra 1 and Mr. B's Biology, ben in
Ms. C's Algebra 1, dee in nothing.
"""

import json

from django.urls import reverse
from django.utils.html import escape

from .. import library
from ..library import NOT_IN_A_CLASS
from ..models import Quiz, QuizAnswer, Section, Session, StudentProgress, TeacherProfile
from ..utils import (
    calculate_student_progress, can_view_session, teacher_sessions, visible_sessions,
)
from ..views.accounts import MIN_GRADED_QUESTIONS_FOR_FLAG
from .base import LibraryTestCase
from .test_chat import LoadedModel
from .test_schools_sections import SchoolsWorldMixin

BANNER = "Test chat: you see what a student in this class sees."


class TeacherWorld(SchoolsWorldMixin, LibraryTestCase):
    def setUp(self):
        super().setUp()
        self.build_world()
        self.da = self.make_admin("tt_district")
        self.boss = self.make_school_admin("tt_boss", self.alpha)
        self.idle = self.make_teacher("tt_idle")
        # Ms. A also teaches Biology, so she has two classes to choose between.
        self.a_biology = self.make_section(self.biology, self.ms_a)

    # ── Requests ─────────────────────────────────────────────────────────────

    def chat_page(self, user, **query):
        self.client.force_login(user)
        return self.client.get(reverse("chat"), query)

    def post(self, url_name, **body):
        return self.client.post(
            reverse(url_name), data=json.dumps(body), content_type="application/json",
        )

    def start(self, user, adapter=None, **body):
        self.client.force_login(user)
        with LoadedModel(adapter) as used:
            response = self.post("api_new_session", **body)
        return response, used

    def listed(self, user, **query):
        self.client.force_login(user)
        response = self.client.get(reverse("api_list_sessions"), query)
        self.assertEqual(response.status_code, 200)
        return [s["title"] for s in response.json()["sessions"]]

    def messages(self, user, session):
        self.client.force_login(user)
        return self.client.get(reverse("api_session_messages", args=[session.id]))

    def section_ids(self, response):
        return [s.id for s in response.context["sections"]]

    def quiz_session(self, owner, section):
        """A session of *owner*'s holding one unanswered quiz."""
        session = self.make_session(owner, "Quiz chat", section=section)
        self.bootstrap_session(session)
        test = {"q1": self.mc_question("What is 2 + 2?", ["4", "5", "6", "7"], "0")}
        self.make_chat(session, "user", "Quiz me")
        self.make_chat(session, "assistant", json.dumps({"test": test}))
        self.make_quiz(session, test)
        return session


class ChatPageTests(TeacherWorld):
    def test_a_teacher_with_classes_gets_the_page_and_only_their_sections(self):
        response = self.chat_page(self.ms_a)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.section_ids(response), [self.a_algebra.id, self.a_biology.id])

    def test_a_teacher_with_one_class_gets_only_that_class(self):
        response = self.chat_page(self.mr_b)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.section_ids(response), [self.b_biology.id])

    def test_a_teacher_with_no_class_goes_to_the_dashboard(self):
        response = self.chat_page(self.idle)

        self.assertRedirects(response, reverse("dashboard"), fetch_redirect_response=False)

    def test_a_school_admin_who_does_not_teach_goes_to_the_dashboard(self):
        response = self.chat_page(self.boss)

        self.assertRedirects(response, reverse("dashboard"), fetch_redirect_response=False)

    def test_the_district_admin_goes_to_the_dashboard(self):
        response = self.chat_page(self.da)

        self.assertRedirects(response, reverse("dashboard"), fetch_redirect_response=False)

    def test_a_school_admin_who_also_teaches_gets_only_the_sections_they_teach(self):
        TeacherProfile.objects.create(user=self.boss, display_name="Boss")
        taught = self.make_section(self.biology, self.boss)

        response = self.chat_page(self.boss)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.section_ids(response), [taught.id])

    def test_a_student_is_unchanged(self):
        response = self.chat_page(self.ada)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.section_ids(response), [self.a_algebra.id, self.b_biology.id])

    def test_a_student_in_no_class_still_gets_the_not_in_a_class_message(self):
        response = self.chat_page(self.dee)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, escape(NOT_IN_A_CLASS))


class SectionParameterTests(TeacherWorld):
    def selected_options(self, response):
        html = response.content.decode()
        return [
            part.split(">", 1)[0] for part in html.split("<option")[1:]
            if " selected" in part.split(">", 1)[0]
        ]

    def test_the_teachers_own_section_is_preselected(self):
        response = self.chat_page(self.ms_a, section=self.a_biology.id)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["selected_section_id"], self.a_biology.id)
        selected = self.selected_options(response)
        self.assertEqual(len(selected), 1)
        self.assertIn(f'value="{self.a_biology.id}"', selected[0])

    def test_another_teachers_section_is_ignored(self):
        response = self.chat_page(self.ms_a, section=self.c_algebra.id)

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["selected_section_id"])
        self.assertEqual(self.selected_options(response), [])

    def test_junk_is_ignored(self):
        for junk in ("abc", "", "1.5", "-1", "99999999999999999999999", "1 OR 1=1"):
            with self.subTest(section=junk):
                response = self.chat_page(self.ms_a, section=junk)

                self.assertEqual(response.status_code, 200)
                self.assertIsNone(response.context["selected_section_id"])
                self.assertEqual(self.selected_options(response), [])

    def test_a_student_cannot_preselect_a_class_they_are_not_in(self):
        response = self.chat_page(self.ada, section=self.c_algebra.id)

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["selected_section_id"])

    def test_a_student_can_preselect_their_own_class(self):
        response = self.chat_page(self.ada, section=self.b_biology.id)

        self.assertEqual(response.context["selected_section_id"], self.b_biology.id)
        self.assertEqual(len(self.selected_options(response)), 1)

    def test_the_page_opens_a_chat_in_the_preselected_class(self):
        # The page script opens the newest chat in this class, or starts one.
        response = self.chat_page(self.ms_a, section=self.a_biology.id)

        self.assertContains(response, f"const preselectedSectionId = {self.a_biology.id};")
        # The tests can't run the page script; this pins the line that picks
        # the chats in that class (checked in a browser when it was written).
        self.assertContains(
            response, "li.dataset.sectionId === String(preselectedSectionId)"
        )

    def test_with_no_class_named_the_page_opens_the_newest_chat(self):
        for section in (None, self.c_algebra.id, "abc"):
            with self.subTest(section=section):
                params = {} if section is None else {"section": section}
                response = self.chat_page(self.ms_a, **params)

                self.assertContains(response, "const preselectedSectionId = null;")


class BannerTests(TeacherWorld):
    def test_the_teacher_sees_the_banner(self):
        response = self.chat_page(self.ms_a)

        self.assertContains(response, BANNER)
        self.assertContains(response, 'role="note"')
        self.assertContains(response, "don't count toward any student's progress")

    def test_a_student_does_not(self):
        response = self.chat_page(self.ada)

        self.assertNotContains(response, "Test chat:")
        self.assertNotContains(response, 'role="note"')


class NewSessionTests(TeacherWorld):
    def test_a_teacher_in_their_own_section_starts_a_chat_they_own(self):
        response, _ = self.start(self.ms_a, section_id=self.a_biology.id)

        self.assertEqual(response.status_code, 200)
        session = Session.objects.get(owner=self.ms_a)
        self.assertEqual(session.section, self.a_biology)
        self.assertEqual(str(session.id), response.json()["id"])

    def test_another_teachers_section_is_refused(self):
        response, adapter = self.start(self.ms_a, section_id=self.c_algebra.id)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "Pick one of your classes.")
        self.assertEqual(adapter.start_chat_calls, [])
        self.assertFalse(Session.objects.filter(owner=self.ms_a).exists())

    def test_a_teacher_with_one_class_gets_it_picked(self):
        response, _ = self.start(self.mr_b)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Session.objects.get(owner=self.mr_b).section, self.b_biology)

    def test_a_teacher_with_several_classes_must_choose(self):
        response, adapter = self.start(self.ms_a)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "Pick a class for this chat.")
        self.assertEqual(adapter.start_chat_calls, [])

    def test_the_tutor_is_told_the_real_school_and_the_course(self):
        _, adapter = self.start(self.ms_a, section_id=self.a_biology.id)

        self.assertEqual(
            adapter.start_chat_calls,
            [{
                "name": "ms_a",
                "school": "Alpha School",
                "grade": "Not given",
                "classes": "Biology",
            }],
        )

    def test_the_scope_is_that_sections_scope(self):
        _, adapter = self.start(self.ms_a, section_id=self.a_algebra.id)

        self.assertEqual(adapter.start_chat_scopes, [library.search_scope(self.a_algebra)])
        self.assertIsNotNone(adapter.start_chat_scopes[0])

    def test_a_student_is_still_told_their_own_profile(self):
        _, adapter = self.start(self.ada, section_id=self.a_algebra.id)

        call = adapter.start_chat_calls[0]
        self.assertEqual(call["school"], "Alpha School")
        self.assertEqual(call["classes"], "Algebra 1")
        self.assertNotEqual(call["grade"], "Not given")

    def test_a_chat_with_no_section_keeps_the_placeholder_context(self):
        from ..views.chat import _student_context

        self.assertEqual(
            _student_context(self.ms_a),
            ("ms_a", "George Washington High School", "Freshman", "Algebra 2, History, English"),
        )


class ListSessionsTests(TeacherWorld):
    def setUp(self):
        super().setUp()
        self.old = self.make_session(self.ms_a, "Old test", section=self.a_algebra)
        self.new = self.make_session(self.ms_a, "New test", section=self.a_algebra)
        # Same-instant creation would make "newest first" a coin toss.
        Session.objects.filter(pk=self.old.pk).update(created_at="2020-01-01T00:00:00Z")
        self.make_session(self.ada, "Ada algebra", section=self.a_algebra)
        self.make_session(self.mr_b, "Other teacher test", section=self.b_biology)

    def test_a_teacher_without_student_id_gets_only_their_own_chats_newest_first(self):
        self.assertEqual(self.listed(self.ms_a), ["New test", "Old test"])

    def test_each_listed_chat_says_its_class(self):
        # The chat page uses it to open a chat in the class it was opened for.
        self.client.force_login(self.ms_a)

        sessions = self.client.get(reverse("api_list_sessions")).json()["sessions"]

        self.assertEqual([s["section_id"] for s in sessions], [self.a_algebra.id] * 2)

    def test_a_district_admin_without_student_id_gets_their_own_which_are_none(self):
        self.assertEqual(self.listed(self.da), [])

    def test_with_a_student_id_it_is_unchanged(self):
        self.assertEqual(self.listed(self.ms_a, student_id=self.ada.id), ["Ada algebra"])

    def test_a_student_id_the_teacher_may_not_see_is_still_refused(self):
        self.client.force_login(self.ms_a)

        response = self.client.get(reverse("api_list_sessions"), {"student_id": self.ben.id})
        self.assertEqual(response.status_code, 403)
        response = self.client.get(reverse("api_list_sessions"), {"student_id": self.mr_b.id})
        self.assertEqual(response.status_code, 403)

    def test_a_malformed_student_id_is_an_empty_list(self):
        for bad in ("abc", "", "1.5"):
            with self.subTest(student_id=bad):
                self.assertEqual(self.listed(self.ms_a, student_id=bad), [])

    def test_a_student_still_gets_their_own(self):
        self.assertEqual(self.listed(self.ada), ["Ada algebra"])


class SessionMessagesTests(TeacherWorld):
    def key_in(self, response):
        """(whether any message carries the answer key, the keys in quiz_attempts)."""
        body = response.json()
        shown = any('"correct"' in m["text"] for m in body["messages"])
        attempts = [i["correct_answer"] for a in body["quiz_attempts"] for i in a["items"]]
        return shown, attempts

    def test_the_teachers_own_unanswered_quiz_key_is_hidden(self):
        session = self.quiz_session(self.ms_a, self.a_algebra)

        response = self.messages(self.ms_a, session)

        self.assertEqual(response.status_code, 200)
        shown, attempts = self.key_in(response)
        self.assertFalse(shown)
        self.assertEqual(attempts, [""])

    def test_once_answered_the_key_shows(self):
        session = self.quiz_session(self.ms_a, self.a_algebra)
        QuizAnswer.objects.create(
            quiz=session.quizzes.get(), answers_json={"q1": "1"},
            graded_json={"q1": {"isCorrect": True}},
        )

        response = self.messages(self.ms_a, session)

        shown, attempts = self.key_in(response)
        self.assertTrue(shown)
        self.assertEqual(attempts, ["4"])

    def test_a_teacher_reading_a_students_chat_still_sees_the_key(self):
        session = self.quiz_session(self.ada, self.a_algebra)

        response = self.messages(self.ms_a, session)

        self.assertEqual(response.status_code, 200)
        shown, attempts = self.key_in(response)
        self.assertTrue(shown)
        self.assertEqual(attempts, ["4"])

    def test_the_student_still_does_not_see_the_key(self):
        session = self.quiz_session(self.ada, self.a_algebra)

        shown, attempts = self.key_in(self.messages(self.ada, session))

        self.assertFalse(shown)
        self.assertEqual(attempts, [""])

    def test_the_pointer_is_set_for_the_owning_teacher(self):
        session = self.quiz_session(self.ms_a, self.a_algebra)

        self.messages(self.ms_a, session)

        self.assertEqual(self.client.session["session_id"], str(session.id))

    def test_the_pointer_is_not_set_when_staff_read_someone_elses_chat(self):
        session = self.quiz_session(self.ada, self.a_algebra)

        self.messages(self.ms_a, session)

        self.assertNotIn("session_id", self.client.session)


class PrivacyTests(TeacherWorld):
    def setUp(self):
        super().setUp()
        self.test_chat = self.quiz_session(self.ms_a, self.a_algebra)
        self.ada_chat = self.make_session(self.ada, "Ada chat", section=self.a_algebra)
        self.bootstrap_session(self.ada_chat)

    def titles(self, user):
        return {s.title for s in visible_sessions(user)}

    def test_another_teacher_does_not_see_it_and_cannot_open_it(self):
        for other in (self.mr_b, self.ms_c, self.mr_d):
            with self.subTest(teacher=other.username):
                self.assertNotIn(self.test_chat.id, [s.id for s in visible_sessions(other)])
                self.assertFalse(can_view_session(other, self.test_chat))
                self.assertEqual(self.messages(other, self.test_chat).status_code, 403)

    def test_another_teacher_who_has_students_in_the_class_still_cannot(self):
        # Mr. B teaches Biology, where ada is also enrolled; the chat is Algebra.
        self.assertEqual(self.messages(self.mr_b, self.test_chat).status_code, 403)

    def test_the_school_admin_does_not_see_it(self):
        self.assertNotIn(self.test_chat.id, [s.id for s in visible_sessions(self.boss)])
        self.assertEqual(self.messages(self.boss, self.test_chat).status_code, 403)
        self.assertIn(self.ada_chat.id, [s.id for s in visible_sessions(self.boss)])

    def test_the_teachers_own_staff_paths_do_not_include_it(self):
        self.assertNotIn(self.test_chat.id, [s.id for s in teacher_sessions(self.ms_a)])
        self.assertNotIn(self.test_chat.id, [s.id for s in visible_sessions(self.ms_a)])
        self.assertIn(self.ada_chat.id, [s.id for s in teacher_sessions(self.ms_a)])

    def test_the_students_pages_do_not_include_it(self):
        self.assertNotIn("Quiz chat", self.listed(self.ada))
        self.client.force_login(self.ada)
        response = self.client.get(reverse("progress_detail"))
        self.assertNotIn("Quiz chat", [s["title"] for s in response.context["session_history"]])
        self.assertEqual(self.messages(self.ada, self.test_chat).status_code, 403)

    def test_staff_lists_and_exports_of_a_student_do_not_include_it(self):
        for viewer in (self.ms_a, self.boss, self.da):
            with self.subTest(viewer=viewer.username):
                self.assertEqual(self.listed(viewer, student_id=self.ada.id), ["Ada chat"])
                response = self.client.get(
                    reverse("api_export_chats"),
                    {"student_id": self.ada.id, "format": "json"},
                )
                self.assertEqual(
                    [s["title"] for s in response.json()["sessions"]], ["Ada chat"],
                )

    def test_a_teacher_is_not_an_exportable_student(self):
        self.client.force_login(self.boss)

        response = self.client.get(
            reverse("api_export_chats"), {"student_id": self.ms_a.id, "format": "json"},
        )

        self.assertEqual(response.status_code, 404)

    def test_a_test_chat_never_flags_anyone(self):
        quiz = Quiz.objects.create(
            session=self.test_chat, status="graded", quiz_json={"test": {}},
            possible_pts=MIN_GRADED_QUESTIONS_FOR_FLAG * 2, earned_pts=0,
        )
        self.assertEqual(quiz.status, "graded")
        self.client.force_login(self.ms_a)

        response = self.client.get(reverse("dashboard"))

        # The flags are worked out from teacher_sessions; the dashboard also
        # drops owners with no StudentProfile, so check the source directly.
        self.assertFalse(teacher_sessions(self.ms_a).filter(pk=self.test_chat.pk).exists())
        self.assertEqual(response.context["intervention_list"], [])
        self.assertFalse(response.context["intervention_alert"])

    def test_a_students_numbers_are_unaffected(self):
        before = calculate_student_progress(self.ada)
        self.make_chat(self.test_chat, "user", "A teacher question")

        after = calculate_student_progress(self.ada)

        self.assertEqual(before, after)
        self.assertEqual(after["total_sessions"], 1)
        self.assertEqual(after["total_quizzes"], 0)

    def test_a_students_progress_page_for_staff_is_unaffected(self):
        self.client.force_login(self.ms_a)

        response = self.client.get(reverse("progress_detail"), {"student_id": self.ada.id})

        self.assertEqual(response.context["metrics"]["total_sessions"], 1)
        self.assertEqual(
            [s["title"] for s in response.context["session_history"]], ["Ada chat"],
        )


class NoProgressRowTests(TeacherWorld):
    def test_starting_chatting_and_grading_never_make_a_progress_row(self):
        self.client.force_login(self.ms_a)
        with LoadedModel():
            started = self.post("api_new_session", section_id=self.a_algebra.id)
            self.assertEqual(started.status_code, 200)
            session_id = started.json()["id"]
            # The fifth user row (the bootstrap turn is the first) is the one
            # that recalculates progress for a student.
            for n in range(5):
                response = self.post("api_chat", message=f"Question {n}", session_id=session_id)
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("error", response.json())

        session = Session.objects.get(owner=self.ms_a)
        test = {"q1": self.mc_question("What is 2 + 2?", ["4", "5", "6", "7"], "0")}
        self.make_quiz(session, test)
        graded = self.post("api_grade_quiz", answers={"q1": "1"}, session_id=session_id)

        self.assertEqual(graded.status_code, 200)
        self.assertTrue(graded.json()["ok"])
        self.assertEqual(session.quizzes.get().status, "graded")
        self.assertFalse(StudentProgress.objects.filter(user=self.ms_a).exists())
        self.assertEqual(StudentProgress.objects.count(), 0)

    def test_a_student_still_gets_a_progress_row(self):
        self.client.force_login(self.ada)
        with LoadedModel():
            started = self.post("api_new_session", section_id=self.a_algebra.id)
            self.assertEqual(started.status_code, 200)

        self.assertEqual(StudentProgress.objects.get(user=self.ada).total_sessions, 1)

    def test_the_teachers_chat_reaches_the_tutor_with_the_sections_scope(self):
        self.client.force_login(self.ms_a)
        with LoadedModel() as adapter:
            started = self.post("api_new_session", section_id=self.a_algebra.id)
            self.post("api_chat", message="Hi", session_id=started.json()["id"])

        self.assertEqual(adapter.scopes_seen, [library.search_scope(self.a_algebra)])


class TakenOffTheSectionTests(TeacherWorld):
    def setUp(self):
        super().setUp()
        self.old_chat = self.make_session(self.ms_a, "Old test", section=self.a_algebra)
        self.bootstrap_session(self.old_chat)
        self.assertIsNotNone(library.session_scope(self.old_chat))
        # Ms. A is replaced by Mr. B, who works at the same school.
        self.a_algebra.teacher = self.mr_b.teacherprofile
        self.a_algebra.save()

    def test_the_old_chat_has_no_scope(self):
        self.assertIsNone(library.session_scope(self.old_chat))
        self.assertEqual(
            library.curriculum_notice(library.session_scope(self.old_chat)),
            library.NO_CLASS_NOTICE,
        )

    def test_the_old_chat_shows_the_no_class_notice(self):
        response = self.messages(self.ms_a, self.old_chat)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["curriculum_notice"], library.NO_CLASS_NOTICE)

    def test_they_cannot_start_a_new_chat_in_it(self):
        # Ms. A still teaches Biology, so only the taken-off section is refused.
        response, adapter = self.start(self.ms_a, section_id=self.a_algebra.id)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "Pick one of your classes.")
        self.assertEqual(adapter.start_chat_calls, [])

    def test_with_no_section_left_they_are_sent_to_the_dashboard(self):
        Section.objects.filter(teacher=self.ms_a.teacherprofile).delete()

        self.assertRedirects(
            self.chat_page(self.ms_a), reverse("dashboard"), fetch_redirect_response=False,
        )
        response, _ = self.start(self.ms_a)
        self.assertEqual(response.json()["error"], NOT_IN_A_CLASS)

    def test_the_new_teacher_does_not_see_the_old_teachers_chat(self):
        self.assertEqual(self.messages(self.mr_b, self.old_chat).status_code, 403)


class LinkTests(TeacherWorld):
    TRY_DASHBOARD = "Try your class's tutor"
    TRY_SECTION = "Try this class's tutor"

    def dashboard(self, user):
        self.client.force_login(user)
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)
        return response

    def library(self, user, section):
        self.client.force_login(user)
        return self.client.get(reverse("section_library", args=[section.id]))

    def test_the_dashboard_link_is_for_teachers_who_teach_a_class(self):
        response = self.dashboard(self.ms_a)

        self.assertTrue(response.context["teaches_a_class"])
        self.assertContains(response, self.TRY_DASHBOARD)
        self.assertContains(response, f'href="{reverse("chat")}"')

    def test_the_dashboard_link_is_not_shown_to_anyone_else(self):
        for user in (self.idle, self.boss, self.da):
            with self.subTest(user=user.username):
                response = self.dashboard(user)

                self.assertFalse(response.context["teaches_a_class"])
                self.assertNotContains(response, self.TRY_DASHBOARD)

    def test_a_school_admin_who_teaches_gets_the_dashboard_link(self):
        TeacherProfile.objects.create(user=self.boss, display_name="Boss")
        self.make_section(self.biology, self.boss)

        self.assertContains(self.dashboard(self.boss), self.TRY_DASHBOARD)

    def test_the_section_library_link_is_for_that_sections_teacher(self):
        response = self.library(self.ms_a, self.a_algebra)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.TRY_SECTION)
        self.assertContains(response, f'href="/chat/?section={self.a_algebra.id}"')

    def test_the_section_library_link_is_not_shown_to_admins_who_do_not_teach_it(self):
        for user in (self.boss, self.da):
            with self.subTest(user=user.username):
                response = self.library(user, self.a_algebra)

                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, self.TRY_SECTION)

    def test_an_admin_who_teaches_one_section_gets_the_link_on_that_one_only(self):
        TeacherProfile.objects.create(user=self.boss, display_name="Boss")
        mine = self.make_section(self.biology, self.boss)

        self.assertContains(self.library(self.boss, mine), self.TRY_SECTION)
        self.assertNotContains(self.library(self.boss, self.a_algebra), self.TRY_SECTION)

    def test_the_section_library_link_opens_the_chat_with_that_class_chosen(self):
        response = self.chat_page(self.ms_a, section=self.a_biology.id)

        self.assertEqual(response.context["selected_section_id"], self.a_biology.id)
