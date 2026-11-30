"""The transcript rule: a teacher reads a chat only from their own class.

A teacher may read a chat only if it is in one of their sections and its owner
is still enrolled in that section. School admins (their school's students) and
the district admin read every chat, including chats with no class. The rule is
applied through the four staff paths that show a chat: the session list, a
session's messages, the export and the progress page's recent chats.

A new chat now needs a class, so the second half covers that.
"""

import json
from datetime import timedelta

from django.urls import reverse
from django.utils import timezone

from ..library import NOT_IN_A_CLASS
from ..models import Enrollment, SchoolAdminProfile, Session
from ..utils import can_view_session, visible_sessions
from .base import MasteryPilotTestCase
from .test_chat import LoadedModel

ALGEBRA = "Algebra chat"
BIOLOGY = "Biology chat"
LOOSE = "No class chat"


class TranscriptWorld(MasteryPilotTestCase):
    """Alpha School. ada is in Ms. A's Algebra 1 and Mr. B's Biology and has one
    chat in each plus one with no class. Mr. C also teaches Algebra 1."""

    def setUp(self):
        self.alpha = self.make_school("Alpha School")
        self.algebra = self.make_course(self.alpha, "Algebra 1")
        self.biology = self.make_course(self.alpha, "Biology")

        self.ms_a = self.make_teacher("ms_a")
        self.mr_b = self.make_teacher("mr_b")
        self.mr_c = self.make_teacher("mr_c")
        self.a_algebra = self.make_section(self.algebra, self.ms_a)
        self.b_biology = self.make_section(self.biology, self.mr_b)
        self.c_algebra = self.make_section(self.algebra, self.mr_c)

        self.ada = self.make_student("ada", school=self.alpha)
        self.enrol(self.ada, self.a_algebra)
        self.enrol(self.ada, self.b_biology)

        self.s_algebra = self.make_session(self.ada, ALGEBRA, section=self.a_algebra)
        self.s_biology = self.make_session(self.ada, BIOLOGY, section=self.b_biology)
        self.s_loose = self.make_session(self.ada, LOOSE)
        for session in (self.s_algebra, self.s_biology, self.s_loose):
            self.bootstrap_session(session)
            self.make_chat(session, "user", f"Question in {session.title}")
            self.make_chat(session, "assistant", f"Answer in {session.title}")

        self.school_admin = self.make_school_admin("alpha_admin", school=self.alpha)
        self.district_admin = self.make_admin("district")

    # The four paths, each as the titles *user* gets (or the status code).

    def listed(self, user, student=None):
        self.client.force_login(user)
        response = self.client.get(
            reverse("api_list_sessions"), {"student_id": (student or self.ada).id}
        )
        self.assertEqual(response.status_code, 200)
        return {s["title"] for s in json.loads(response.content)["sessions"]}

    def exported(self, user, student=None):
        self.client.force_login(user)
        response = self.client.get(
            reverse("api_export_chats"),
            {"student_id": (student or self.ada).id, "format": "json"},
        )
        self.assertEqual(response.status_code, 200)
        return {s["title"] for s in json.loads(response.content)["sessions"]}

    def recent(self, user, student=None):
        self.client.force_login(user)
        response = self.client.get(
            reverse("progress_detail"), {"student_id": (student or self.ada).id}
        )
        self.assertEqual(response.status_code, 200)
        return {s["title"] for s in response.context["session_history"]}

    def open_status(self, user, session):
        self.client.force_login(user)
        return self.client.get(reverse("api_session_messages", args=[session.id])).status_code

    def readable(self, user, student=None):
        """The titles *user* can actually open, out of every chat of the student."""
        return {
            s.title for s in Session.objects.filter(owner=student or self.ada)
            if self.open_status(user, s) == 200
        }

    def assert_sees_only(self, user, titles):
        titles = set(titles)
        self.assertEqual(self.listed(user), titles)
        self.assertEqual(self.exported(user), titles)
        self.assertEqual(self.recent(user), titles)
        self.assertEqual(self.readable(user), titles)

    def assert_sees_all(self, user):
        self.assert_sees_only(user, {ALGEBRA, BIOLOGY, LOOSE})


class TeacherSeesOnlyTheirClassTests(TranscriptWorld):
    def test_ms_a_sees_only_the_algebra_chat(self):
        self.assert_sees_only(self.ms_a, {ALGEBRA})

    def test_mr_b_sees_only_the_biology_chat(self):
        self.assert_sees_only(self.mr_b, {BIOLOGY})

    def test_opening_another_classs_or_a_classless_chat_is_refused(self):
        self.assertEqual(self.open_status(self.ms_a, self.s_algebra), 200)
        self.assertEqual(self.open_status(self.ms_a, self.s_biology), 403)
        self.assertEqual(self.open_status(self.ms_a, self.s_loose), 403)
        self.assertEqual(self.open_status(self.mr_b, self.s_biology), 200)
        self.assertEqual(self.open_status(self.mr_b, self.s_algebra), 403)
        self.assertEqual(self.open_status(self.mr_b, self.s_loose), 403)

    def test_a_refused_chat_leaks_nothing(self):
        self.client.force_login(self.ms_a)
        response = self.client.get(reverse("api_session_messages", args=[self.s_biology.id]))

        self.assertEqual(response.status_code, 403)
        self.assertNotIn("Biology", response.content.decode())

    def test_the_progress_numbers_count_only_the_teachers_class(self):
        self.make_chat(self.s_biology, "user", "another question")
        self.client.force_login(self.ms_a)

        response = self.client.get(reverse("progress_detail"), {"student_id": self.ada.id})

        self.assertEqual(response.context["metrics"]["total_sessions"], 1)

    def test_the_current_topic_is_the_newest_chat_the_viewer_may_read(self):
        # The class-less chat is ada's newest, then Biology, then Algebra.
        now = timezone.now()
        for age, session in enumerate((self.s_loose, self.s_biology, self.s_algebra)):
            Session.objects.filter(pk=session.pk).update(created_at=now - timedelta(hours=age))

        def topic(user):
            self.client.force_login(user)
            response = self.client.get(reverse("progress_detail"), {"student_id": self.ada.id})
            return response.context["metrics"]["current_module"], response.content.decode()

        current, page = topic(self.ms_a)
        self.assertEqual(current, ALGEBRA)
        self.assertNotIn(BIOLOGY, page)
        self.assertNotIn(LOOSE, page)
        self.assertEqual(topic(self.mr_b)[0], BIOLOGY)
        self.assertEqual(topic(self.school_admin)[0], LOOSE)

        self.client.force_login(self.ada)
        own = self.client.get(reverse("progress_detail"))
        self.assertEqual(own.context["metrics"]["current_module"], LOOSE)

    def test_a_teacher_of_another_course_cannot_see_the_student_at_all(self):
        self.client.force_login(self.mr_c)

        for name in ("api_list_sessions", "progress_detail"):
            with self.subTest(view=name):
                response = self.client.get(reverse(name), {"student_id": self.ada.id})
                self.assertEqual(response.status_code, 403)
        self.assertEqual(self.open_status(self.mr_c, self.s_algebra), 403)


class AdminsSeeEverythingTests(TranscriptWorld):
    def test_the_school_admin_sees_all_three(self):
        self.assert_sees_all(self.school_admin)

    def test_the_district_admin_sees_all_three(self):
        self.assert_sees_all(self.district_admin)

    def test_a_teacher_who_is_also_the_schools_admin_sees_all_three(self):
        SchoolAdminProfile.objects.create(user=self.ms_a, school=self.alpha)

        self.assert_sees_all(self.ms_a)

    def test_the_school_admin_of_another_school_sees_nothing(self):
        other = self.make_school_admin("beta_admin", school=self.make_school("Beta School"))
        self.client.force_login(other)

        response = self.client.get(reverse("api_list_sessions"), {"student_id": self.ada.id})

        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.open_status(other, self.s_algebra), 403)


class OwnerSeesEverythingTests(TranscriptWorld):
    def test_the_owner_lists_and_opens_all_their_own_chats(self):
        self.client.force_login(self.ada)
        response = self.client.get(reverse("api_list_sessions"))

        self.assertEqual(
            {s["title"] for s in json.loads(response.content)["sessions"]},
            {ALGEBRA, BIOLOGY, LOOSE},
        )
        self.assertEqual(self.readable(self.ada), {ALGEBRA, BIOLOGY, LOOSE})


class LeftTheClassTests(TranscriptWorld):
    def move_ada_to_mr_c(self):
        Enrollment.objects.filter(student=self.ada.studentprofile, section=self.a_algebra).delete()
        self.enrol(self.ada, self.c_algebra)

    def test_neither_the_old_nor_the_new_teacher_reads_the_old_chat(self):
        self.move_ada_to_mr_c()

        # Ms. A can no longer see ada at all, so the list itself is refused.
        self.client.force_login(self.ms_a)
        response = self.client.get(reverse("api_list_sessions"), {"student_id": self.ada.id})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.open_status(self.ms_a, self.s_algebra), 403)

        # Mr. C sees ada, but the old chat is in Ms. A's section, not his.
        self.assertEqual(self.listed(self.mr_c), set())
        self.assertEqual(self.exported(self.mr_c), set())
        self.assertEqual(self.recent(self.mr_c), set())
        self.assertEqual(self.open_status(self.mr_c, self.s_algebra), 403)

    def test_a_chat_in_the_class_the_student_left_is_not_read_by_its_own_teacher_either(self):
        # Ms. A still teaches Algebra 1; ada stays enrolled in Biology only.
        Enrollment.objects.filter(student=self.ada.studentprofile, section=self.a_algebra).delete()

        self.assertEqual(self.open_status(self.ms_a, self.s_algebra), 403)
        self.assertEqual(self.open_status(self.mr_b, self.s_biology), 200)

    def test_the_school_admin_still_reads_the_old_chat(self):
        self.move_ada_to_mr_c()

        self.assert_sees_all(self.school_admin)

    def test_a_new_chat_in_the_new_class_is_read_by_the_new_teacher(self):
        self.move_ada_to_mr_c()
        self.make_session(self.ada, "Fresh start", section=self.c_algebra)

        self.assertEqual(self.listed(self.mr_c), {"Fresh start"})


class DeletedSectionTests(TranscriptWorld):
    def test_a_chat_whose_class_was_deleted_is_for_admins_only(self):
        self.b_biology.delete()
        self.s_biology.refresh_from_db()
        self.assertIsNone(self.s_biology.section)

        self.assertEqual(self.open_status(self.mr_b, self.s_biology), 403)
        self.assertEqual(self.open_status(self.ms_a, self.s_biology), 403)
        self.assertEqual(self.open_status(self.school_admin, self.s_biology), 200)
        self.assertEqual(self.open_status(self.district_admin, self.s_biology), 200)
        self.assertEqual(self.listed(self.ms_a), {ALGEBRA})
        self.assertEqual(self.listed(self.school_admin), {ALGEBRA, BIOLOGY, LOOSE})


class VisibleSessionsTests(TranscriptWorld):
    def titles(self, user):
        return sorted(visible_sessions(user).values_list("title", flat=True))

    def test_a_teacher_gets_their_class_only(self):
        self.assertEqual(self.titles(self.ms_a), [ALGEBRA])
        self.assertEqual(self.titles(self.mr_b), [BIOLOGY])

    def test_the_school_admin_gets_the_schools_chats_and_the_district_admin_all(self):
        everything = sorted([ALGEBRA, BIOLOGY, LOOSE])
        self.assertEqual(self.titles(self.school_admin), everything)
        self.assertEqual(self.titles(self.district_admin), everything)
        self.assertEqual(self.titles(self.make_superuser()), everything)

    def test_a_school_admin_does_not_get_another_schools_chats(self):
        beta = self.make_school("Beta School")
        cy = self.make_student("cy", school=beta)
        self.make_session(cy, "Cy chat")

        self.assertNotIn("Cy chat", self.titles(self.school_admin))
        self.assertIn("Cy chat", self.titles(self.district_admin))

    def test_a_user_who_is_both_has_no_duplicate_rows(self):
        # ada is in two of this teacher's sections, and the user is also the
        # school's admin, so several routes reach the same chats.
        second_course = self.make_course(self.alpha, "Geometry")
        second = self.make_section(second_course, self.ms_a)
        self.enrol(self.ada, second)
        self.make_session(self.ada, "Geometry chat", section=second)
        SchoolAdminProfile.objects.create(user=self.ms_a, school=self.alpha)

        rows = list(visible_sessions(self.ms_a).values_list("id", flat=True))

        self.assertEqual(len(rows), 4)
        self.assertEqual(len(rows), len(set(rows)))

    def test_a_teacher_with_several_students_in_a_section_has_no_duplicates(self):
        ben = self.make_student("ben", school=self.alpha)
        self.enrol(ben, self.a_algebra)
        self.make_session(ben, "Ben chat", section=self.a_algebra)

        rows = list(visible_sessions(self.ms_a).values_list("id", flat=True))

        self.assertEqual(len(rows), len(set(rows)))
        self.assertEqual(self.titles(self.ms_a), sorted([ALGEBRA, "Ben chat"]))

    def test_unauthenticated_gets_none(self):
        from django.contrib.auth.models import AnonymousUser

        self.assertEqual(visible_sessions(AnonymousUser()).count(), 0)
        self.assertFalse(can_view_session(AnonymousUser(), self.s_algebra))

    def test_a_teacher_with_no_sections_gets_none(self):
        newbie = self.make_teacher("newbie")

        self.assertEqual(visible_sessions(newbie).count(), 0)

    def test_a_student_gets_none_here(self):
        # Students read their own chats through the owner path, not this rule.
        self.assertEqual(visible_sessions(self.ada).count(), 0)

    def test_can_view_session_follows_the_same_rule(self):
        self.assertTrue(can_view_session(self.ms_a, self.s_algebra))
        self.assertFalse(can_view_session(self.ms_a, self.s_biology))
        self.assertFalse(can_view_session(self.ms_a, self.s_loose))
        self.assertTrue(can_view_session(self.school_admin, self.s_loose))
        self.assertTrue(can_view_session(self.district_admin, self.s_loose))


class AClassIsRequiredToStartAChatTests(MasteryPilotTestCase):
    def post(self, **body):
        return self.client.post(
            reverse("api_new_session"), data=json.dumps(body), content_type="application/json"
        )

    def test_a_student_in_no_class_is_refused_and_no_session_is_created(self):
        loner = self.make_student("loner")
        self.client.force_login(loner)

        with LoadedModel() as adapter:
            response = self.post(title="Hello")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {"ok": False, "error": NOT_IN_A_CLASS})
        self.assertEqual(adapter.start_chat_calls, [])
        self.assertFalse(Session.objects.filter(owner=loner).exists())

    def test_the_refusal_is_the_documented_sentence(self):
        self.assertEqual(
            NOT_IN_A_CLASS, "You're not in a class yet. Ask your school to add you to one."
        )

    def test_the_chat_page_for_a_student_in_no_class_shows_the_message_and_no_chat(self):
        loner = self.make_student("loner")
        self.client.force_login(loner)

        response = self.client.get(reverse("chat"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "You&#x27;re not in a class yet. Ask your school to add you to one.")
        self.assertContains(response, 'role="status"')
        for absent in (
            'id="chatForm"', 'id="chatInput"', 'id="newSession"', 'id="sessionSection"',
            reverse("api_new_session"), reverse("api_list_sessions"), reverse("api_chat"),
        ):
            with self.subTest(absent=absent):
                self.assertNotContains(response, absent)

    def test_a_student_with_one_class_gets_a_session_in_it(self):
        teacher = self.make_teacher("one_teacher")
        ada = self.make_student("ada", teacher=teacher.teacherprofile)
        section = ada.studentprofile.enrollments.get().section
        self.client.force_login(ada)

        with LoadedModel():
            response = self.post()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Session.objects.get(owner=ada).section, section)

    def test_the_chat_page_for_a_student_with_a_class_is_the_full_page(self):
        teacher = self.make_teacher("one_teacher")
        ada = self.make_student("ada", teacher=teacher.teacherprofile)
        self.client.force_login(ada)

        response = self.client.get(reverse("chat"))

        self.assertContains(response, 'id="chatForm"')
        self.assertContains(response, 'id="newSession"')
        self.assertContains(response, reverse("api_new_session"))
        self.assertNotContains(response, NOT_IN_A_CLASS.replace("'", "&#x27;"))

    def test_a_user_in_no_class_who_names_one_is_still_refused(self):
        loner = self.make_student("loner")
        teacher = self.make_teacher("some_teacher")
        other = self.make_student("other", teacher=teacher.teacherprofile)
        section = other.studentprofile.enrollments.get().section
        self.client.force_login(loner)

        with LoadedModel():
            response = self.post(section_id=section.id)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "Pick one of your classes.")
        self.assertFalse(Session.objects.filter(owner=loner).exists())
