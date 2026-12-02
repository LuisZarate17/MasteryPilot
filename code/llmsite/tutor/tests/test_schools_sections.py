"""Schools, courses, sections and enrolment: who sees which students.

Before this, a student had one teacher. A student in Ms. A's Algebra 1 and Mr.
B's Biology showed up for whichever teacher was assigned and for nobody else,
so the other teacher saw nobody. Visibility now follows enrolment in a
teacher's section (teachers) or the student's school (school admins).
"""

import csv
import json
import os
import tempfile
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.urls import reverse

from ..models import Course, Enrollment, School, SchoolAdminProfile, Section, StudentProfile
from ..utils import (
    calculate_student_progress, can_view_student, is_admin, is_school_admin,
    is_teacher_or_admin, school_admin_school, visible_students,
)
from ..views.chat import _student_context
from .base import PASSWORD, MasteryPilotTestCase
from .test_progress_numbers import graded_quiz


class SchoolsWorldMixin:
    """Two schools, three teachers and four students.

    Alpha School: Algebra 1 (Ms. A and Ms. C each have a section) and Biology
    (Mr. B). Beta School: Algebra 1 (Mr. D).

    * ada: Alpha, Ms. A's Algebra 1 and Mr. B's Biology
    * ben: Alpha, Ms. C's Algebra 1 (same course as ada, other teacher)
    * cy: Beta, Mr. D's Algebra 1
    * dee: Alpha, enrolled in nothing
    """

    def build_world(self):
        self.alpha = self.make_school("Alpha School")
        self.beta = self.make_school("Beta School")

        self.algebra = self.make_course(self.alpha, "Algebra 1")
        self.biology = self.make_course(self.alpha, "Biology")
        self.beta_algebra = self.make_course(self.beta, "Algebra 1")

        self.ms_a = self.make_teacher("ms_a", display_name="Ms. A")
        self.mr_b = self.make_teacher("mr_b", display_name="Mr. B")
        self.ms_c = self.make_teacher("ms_c", display_name="Ms. C")
        self.mr_d = self.make_teacher("mr_d", display_name="Mr. D")

        self.a_algebra = self.make_section(self.algebra, self.ms_a)
        self.b_biology = self.make_section(self.biology, self.mr_b)
        self.c_algebra = self.make_section(self.algebra, self.ms_c)
        self.d_algebra = self.make_section(self.beta_algebra, self.mr_d)

        self.ada = self.make_student("ada", school=self.alpha)
        self.ben = self.make_student("ben", school=self.alpha)
        self.cy = self.make_student("cy", school=self.beta)
        self.dee = self.make_student("dee", school=self.alpha)

        self.enrol(self.ada, self.a_algebra)
        self.enrol(self.ada, self.b_biology)
        self.enrol(self.ben, self.c_algebra)
        self.enrol(self.cy, self.d_algebra)

    @staticmethod
    def usernames(profiles):
        return {p.user.username for p in profiles}

    def roster(self, user):
        """The usernames on *user*'s dashboard student list."""
        self.client.force_login(user)
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)
        return self.usernames(response.context["students"])


class VisibleStudentsTests(SchoolsWorldMixin, MasteryPilotTestCase):
    def setUp(self):
        self.build_world()

    def test_a_student_in_two_teachers_sections_is_on_both_rosters(self):
        # The old single-teacher link showed this student to one of them only.
        self.assertIn("ada", self.usernames(visible_students(self.ms_a)))
        self.assertIn("ada", self.usernames(visible_students(self.mr_b)))
        self.assertEqual(self.roster(self.ms_a), {"ada"})
        self.assertEqual(self.roster(self.mr_b), {"ada"})

    def test_a_teacher_does_not_see_another_teachers_section_of_the_same_course(self):
        self.assertNotIn("ben", self.usernames(visible_students(self.ms_a)))
        self.assertEqual(self.roster(self.ms_c), {"ben"})

    def test_a_teacher_does_not_see_students_of_another_school(self):
        self.assertNotIn("cy", self.usernames(visible_students(self.ms_a)))
        self.assertEqual(self.roster(self.mr_d), {"cy"})

    def test_a_student_in_two_sections_of_one_teacher_is_listed_once(self):
        self.enrol(self.dee, self.a_algebra)
        self.enrol(self.dee, self.make_section(self.biology, self.ms_a))

        listed = list(visible_students(self.ms_a).filter(user=self.dee))

        self.assertEqual(len(listed), 1)

    def test_a_teacher_with_no_sections_sees_nobody(self):
        newbie = self.make_teacher("newbie")

        self.assertFalse(visible_students(newbie).exists())
        self.assertEqual(self.roster(newbie), set())
        for student in (self.ada, self.ben, self.cy, self.dee):
            self.assertFalse(can_view_student(newbie, student.studentprofile))

    def test_a_teacher_with_a_section_nobody_is_in_sees_nobody(self):
        lonely = self.make_teacher("lonely")
        self.make_section(self.biology, lonely)

        self.assertFalse(visible_students(lonely).exists())

    def test_a_school_admin_sees_every_student_of_their_school_only(self):
        boss = self.make_school_admin("alpha_boss", self.alpha)

        self.assertEqual(self.usernames(visible_students(boss)), {"ada", "ben", "dee"})
        self.assertEqual(self.roster(boss), {"ada", "ben", "dee"})

    def test_a_district_admin_sees_everyone(self):
        for user in (self.make_admin("district"), self.make_superuser("root")):
            with self.subTest(user=user.username):
                self.assertEqual(
                    self.usernames(visible_students(user)), {"ada", "ben", "cy", "dee"}
                )

    def test_a_teacher_who_is_also_a_school_admin_gets_the_union(self):
        # Mr. D teaches in Beta; make him administer Alpha as well.
        SchoolAdminProfile.objects.create(user=self.mr_d, school=self.alpha)

        self.assertEqual(
            self.usernames(visible_students(self.mr_d)), {"ada", "ben", "dee", "cy"}
        )

    def test_a_student_a_profileless_user_and_anonymous_see_nobody(self):
        from django.contrib.auth.models import AnonymousUser

        for user in (self.ada, self.make_user("nobody"), AnonymousUser()):
            with self.subTest(user=str(user)):
                self.assertFalse(visible_students(user).exists())
                self.assertFalse(can_view_student(user, self.ben.studentprofile))

    def test_can_view_student_agrees_with_visible_students(self):
        boss = self.make_school_admin("alpha_boss", self.alpha)
        everyone = [self.ada, self.ben, self.cy, self.dee]
        for viewer in (self.ms_a, self.mr_b, self.ms_c, self.mr_d, boss, self.make_admin("district")):
            visible = visible_students(viewer)
            for student in everyone:
                with self.subTest(viewer=viewer.username, student=student.username):
                    self.assertEqual(
                        can_view_student(viewer, student.studentprofile),
                        visible.filter(pk=student.studentprofile.pk).exists(),
                    )


class SchoolRoleHelperTests(SchoolsWorldMixin, MasteryPilotTestCase):
    def setUp(self):
        self.build_world()

    def test_a_school_admin_is_staff_but_not_the_district_admin(self):
        boss = self.make_school_admin("alpha_boss", self.alpha)

        self.assertTrue(is_school_admin(boss))
        self.assertEqual(school_admin_school(boss), self.alpha)
        self.assertTrue(is_teacher_or_admin(boss))
        self.assertFalse(is_admin(boss))

    def test_other_roles_are_not_school_admins(self):
        from django.contrib.auth.models import AnonymousUser

        for user in (self.ms_a, self.ada, self.make_admin("district"),
                     self.make_superuser("root"), AnonymousUser()):
            with self.subTest(user=str(user)):
                self.assertFalse(is_school_admin(user))
                self.assertIsNone(school_admin_school(user))

    def test_a_school_admin_reaches_the_dashboard_and_is_kept_off_the_chat_page(self):
        boss = self.make_school_admin("alpha_boss", self.alpha)
        self.client.force_login(boss)

        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 200)
        self.assertEqual(self.client.get(reverse("chat")).status_code, 302)

    def test_a_school_admin_cannot_reach_account_administration(self):
        boss = self.make_school_admin("alpha_boss", self.alpha)
        self.client.force_login(boss)

        for name in ("account_create", "account_delete", "student_edit"):
            with self.subTest(view=name):
                self.assertEqual(self.client.post(reverse(name)).status_code, 302)


class EnrollmentTests(SchoolsWorldMixin, MasteryPilotTestCase):
    def setUp(self):
        self.build_world()

    def test_the_course_is_taken_from_the_section(self):
        enrollment = Enrollment.objects.create(
            student=self.dee.studentprofile,
            section=self.b_biology,
            course=self.algebra,
        )

        enrollment.refresh_from_db()
        self.assertEqual(enrollment.course, self.biology)

    def test_the_course_is_overwritten_when_the_section_changes(self):
        enrollment = Enrollment.objects.get(student=self.ben.studentprofile)
        enrollment.section = self.b_biology
        enrollment.save()

        enrollment.refresh_from_db()
        self.assertEqual(enrollment.course, self.biology)

    def test_a_student_cannot_be_in_two_sections_of_one_course(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.enrol(self.ada, self.c_algebra)

        self.assertEqual(Enrollment.objects.filter(student=self.ada.studentprofile).count(), 2)

    def test_clean_rejects_an_enrolment_outside_the_students_school(self):
        cross = Enrollment(student=self.dee.studentprofile, section=self.d_algebra)

        with self.assertRaises(ValidationError):
            cross.clean()

    def test_clean_accepts_an_enrolment_in_the_students_school(self):
        Enrollment(student=self.dee.studentprofile, section=self.a_algebra).clean()

    def test_clean_rejects_a_student_with_no_school(self):
        loner = self.make_student("loner")

        with self.assertRaises(ValidationError):
            Enrollment(student=loner.studentprofile, section=self.a_algebra).clean()

    def test_a_teacher_has_one_section_per_course(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Section.objects.create(course=self.algebra, teacher=self.ms_a.teacherprofile)

    def test_a_school_has_one_course_of_each_name(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Course.objects.create(school=self.alpha, name="Algebra 1")
        # The same name in another school is fine.
        self.assertTrue(Course.objects.filter(school=self.beta, name="Algebra 1").exists())

    def test_school_names_are_unique(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            School.objects.create(name="Alpha School")

    def test_a_section_reads_as_course_and_teacher(self):
        self.assertEqual(str(self.a_algebra), "Algebra 1 — Ms. A")

    def test_deleting_a_teacher_removes_their_sections_and_enrolments_not_students(self):
        self.ms_a.delete()

        self.assertFalse(Section.objects.filter(pk=self.a_algebra.pk).exists())
        self.assertEqual(
            list(Enrollment.objects.filter(student=self.ada.studentprofile).values_list("section", flat=True)),
            [self.b_biology.pk],
        )
        self.assertTrue(StudentProfile.objects.filter(user=self.ada).exists())
        # The other teachers' sections are untouched.
        self.assertTrue(Section.objects.filter(pk=self.c_algebra.pk).exists())

    def test_deleting_a_school_keeps_its_students_without_a_school(self):
        self.alpha.delete()

        self.ada.studentprofile.refresh_from_db()
        self.assertIsNone(self.ada.studentprofile.school)
        self.assertFalse(Enrollment.objects.filter(student=self.ada.studentprofile).exists())


class PersonaTests(SchoolsWorldMixin, MasteryPilotTestCase):
    def setUp(self):
        self.build_world()

    def test_the_persona_has_the_school_name_and_sorted_course_names(self):
        # ada is in Algebra 1 and Biology; enrol order must not matter.
        name, school, grade, classes = _student_context(self.ada)

        self.assertEqual(school, "Alpha School")
        self.assertEqual(classes, "Algebra 1, Biology")

    def test_course_names_are_sorted_by_name_not_enrolment_order(self):
        zoology = self.make_course(self.alpha, "Zoology")
        art = self.make_course(self.alpha, "Art")
        self.enrol(self.dee, self.make_section(zoology, self.ms_a))
        self.enrol(self.dee, self.make_section(art, self.mr_b))

        self.assertEqual(_student_context(self.dee)[3], "Art, Zoology")

    def test_a_student_with_no_school_or_courses_gets_empty_values(self):
        loner = self.make_student("loner", grade="9")

        self.assertEqual(_student_context(loner), ("loner", "", "9", ""))

    def test_a_user_without_a_profile_still_gets_the_placeholders(self):
        name, school, grade, classes = _student_context(self.make_user("staffer"))

        self.assertEqual(school, "George Washington High School")
        self.assertEqual(classes, "Algebra 2, History, English")


class StudentEditSectionsTests(SchoolsWorldMixin, MasteryPilotTestCase):
    def setUp(self):
        self.build_world()
        self.admin = self.make_admin("edit_admin")
        self.client.force_login(self.admin)

    def edit(self, student, school, sections):
        return self.client.post(
            reverse("student_edit"),
            {
                "student_id": student.studentprofile.id,
                "school": school.id if school else "",
                "section_ids": [s.id for s in sections],
            },
            follow=True,
        )

    def enrolled(self, student):
        return set(
            Enrollment.objects.filter(student=student.studentprofile).values_list("section", flat=True)
        )

    def assertShown(self, response, level, fragment):
        shown = [(m.level_tag, str(m)) for m in response.context["messages"]]
        self.assertTrue(
            any(tag == level and fragment in text for tag, text in shown),
            f"No {level!r} message containing {fragment!r}; got {shown}",
        )

    def test_the_checked_sections_become_the_enrolments_exactly(self):
        # ada is in a_algebra and b_biology; checking only b_biology drops
        # the Algebra enrolment.
        response = self.edit(self.ada, self.alpha, [self.b_biology])

        self.assertEqual(self.enrolled(self.ada), {self.b_biology.pk})
        self.assertShown(response, "success", "Saved changes for")

    def test_sections_are_added_and_kept(self):
        self.edit(self.dee, self.alpha, [self.a_algebra, self.b_biology])
        self.assertEqual(self.enrolled(self.dee), {self.a_algebra.pk, self.b_biology.pk})

        # Re-saving the same list changes nothing.
        before = set(Enrollment.objects.filter(student=self.dee.studentprofile).values_list("pk", flat=True))
        self.edit(self.dee, self.alpha, [self.a_algebra, self.b_biology])
        after = set(Enrollment.objects.filter(student=self.dee.studentprofile).values_list("pk", flat=True))
        self.assertEqual(before, after)

    def test_unchecking_everything_clears_the_enrolments(self):
        self.edit(self.ada, self.alpha, [])

        self.assertEqual(self.enrolled(self.ada), set())

    def test_the_school_is_saved_and_can_be_cleared(self):
        self.edit(self.dee, self.beta, [])
        self.dee.studentprofile.refresh_from_db()
        self.assertEqual(self.dee.studentprofile.school, self.beta)

        self.edit(self.dee, None, [])
        self.dee.studentprofile.refresh_from_db()
        self.assertIsNone(self.dee.studentprofile.school)

    def test_two_sections_of_one_course_are_refused_and_nothing_changes(self):
        response = self.edit(self.ada, self.alpha, [self.a_algebra, self.c_algebra])

        self.assertShown(response, "error", "one section")
        self.assertEqual(self.enrolled(self.ada), {self.a_algebra.pk, self.b_biology.pk})

    def test_a_section_from_another_school_is_refused_and_nothing_changes(self):
        response = self.edit(self.ada, self.alpha, [self.a_algebra, self.d_algebra])

        self.assertShown(response, "error", "not in the student's school")
        self.assertEqual(self.enrolled(self.ada), {self.a_algebra.pk, self.b_biology.pk})
        self.ada.studentprofile.refresh_from_db()
        self.assertEqual(self.ada.studentprofile.school, self.alpha)

    def test_changing_school_while_keeping_old_sections_is_refused(self):
        response = self.edit(self.ada, self.beta, [self.a_algebra])

        self.assertShown(response, "error", "not in the student's school")
        self.ada.studentprofile.refresh_from_db()
        self.assertEqual(self.ada.studentprofile.school, self.alpha)

    def test_a_section_for_a_student_with_no_school_is_refused(self):
        response = self.edit(self.dee, None, [self.a_algebra])

        self.assertShown(response, "error", "not in the student's school")
        self.assertEqual(self.enrolled(self.dee), set())

    def test_an_unknown_section_or_school_is_refused(self):
        response = self.client.post(
            reverse("student_edit"),
            {"student_id": self.dee.studentprofile.id, "school": self.alpha.id, "section_ids": ["99999"]},
            follow=True,
        )
        self.assertShown(response, "error", "sections was not found")

        response = self.client.post(
            reverse("student_edit"),
            {"student_id": self.dee.studentprofile.id, "school": "99999"},
            follow=True,
        )
        self.assertShown(response, "error", "school was not found")
        self.dee.studentprofile.refresh_from_db()
        self.assertEqual(self.dee.studentprofile.school, self.alpha)

    def test_a_huge_section_id_is_refused_as_unknown_and_nothing_changes(self):
        data = {
            "student_id": self.ada.studentprofile.id,
            "school": self.alpha.id,
            "section_ids": ["99999999999999999999999"],
        }

        response = self.client.post(reverse("student_edit"), data)
        followed = self.client.post(reverse("student_edit"), data, follow=True)

        self.assertEqual(response.status_code, 302)
        self.assertShown(followed, "error", "sections was not found")
        self.assertEqual(self.enrolled(self.ada), {self.a_algebra.pk, self.b_biology.pk})

    def test_a_post_without_the_school_key_changes_nothing(self):
        response = self.client.post(
            reverse("student_edit"),
            {"student_id": self.ada.studentprofile.id},
            follow=True,
        )

        self.assertShown(response, "error", "No school was submitted")
        self.ada.studentprofile.refresh_from_db()
        self.assertEqual(self.ada.studentprofile.school, self.alpha)
        self.assertEqual(self.enrolled(self.ada), {self.a_algebra.pk, self.b_biology.pk})

    def test_an_empty_school_means_no_school_and_so_no_sections(self):
        response = self.edit(self.ada, None, [self.a_algebra])

        self.assertShown(response, "error", "not in the student's school")
        self.ada.studentprofile.refresh_from_db()
        self.assertEqual(self.ada.studentprofile.school, self.alpha)
        self.assertEqual(self.enrolled(self.ada), {self.a_algebra.pk, self.b_biology.pk})

    def test_the_modal_lists_every_section_and_school(self):
        response = self.client.get(reverse("dashboard"))

        self.assertEqual(len(response.context["sections"]), 4)
        self.assertEqual(len(response.context["schools"]), 2)
        self.assertContains(response, "Alpha School &mdash; Algebra 1 &mdash; Ms. A")
        self.assertContains(response, 'name="section_ids"', count=4)
        self.assertNotContains(response, 'name="teacher_id"')
        self.assertNotContains(response, 'name="classes"')

    def test_the_edit_button_carries_the_students_school_and_sections(self):
        response = self.client.get(reverse("dashboard"))

        ada = self.ada.studentprofile
        ids = ",".join(str(e.section_id) for e in ada.enrollments.order_by("id"))
        self.assertContains(response, f'data-school-id="{self.alpha.id}"')
        self.assertContains(response, f'data-section-ids="{ids}"')
        self.assertNotContains(response, "data-teacher-id")


class AccountCreateSchoolTests(SchoolsWorldMixin, MasteryPilotTestCase):
    def setUp(self):
        self.build_world()
        self.client.force_login(self.make_admin("create_admin"))

    def create(self, **extra):
        data = {
            "role": "student",
            "username": "newkid",
            "email": "newkid@example.com",
            "password": "ComplexPass123!",
            "grade": "9",
            **extra,
        }
        return self.client.post(reverse("account_create"), data)

    def test_a_new_student_can_be_given_a_school(self):
        self.create(school=self.beta.id)

        self.assertEqual(StudentProfile.objects.get(user__username="newkid").school, self.beta)

    def test_the_school_is_optional(self):
        self.create()

        self.assertIsNone(StudentProfile.objects.get(user__username="newkid").school)

    def test_an_unknown_school_creates_nothing(self):
        self.create(school="99999")

        self.assertFalse(get_user_model().objects.filter(username="newkid").exists())


class InterventionVisibilityTests(SchoolsWorldMixin, MasteryPilotTestCase):
    def setUp(self):
        self.build_world()
        # The chats are in each teacher's own section: flags come from them.
        for student, section in (
            (self.ada, self.a_algebra), (self.ada, self.b_biology),
            (self.ben, self.c_algebra), (self.cy, self.d_algebra),
        ):
            graded_quiz(self.make_session(student, section=section), earned=0, possible=5)
            calculate_student_progress(student)

    def flagged(self, user):
        self.client.force_login(user)
        response = self.client.get(reverse("dashboard"))
        return {e[0].user.username for e in response.context["intervention_list"]}

    def test_a_teacher_is_told_only_about_students_in_their_sections(self):
        self.assertEqual(self.flagged(self.ms_a), {"ada"})
        self.assertEqual(self.flagged(self.mr_b), {"ada"})
        self.assertEqual(self.flagged(self.ms_c), {"ben"})

    def test_a_school_admin_who_does_not_teach_has_no_intervention_list(self):
        self.assertEqual(self.flagged(self.make_school_admin("alpha_boss", self.alpha)), set())

    def test_a_district_admin_has_no_intervention_list(self):
        self.assertEqual(self.flagged(self.make_admin("district")), set())


class DashboardEnrolmentVisibilityTests(SchoolsWorldMixin, MasteryPilotTestCase):
    """Each viewer is shown only the enrolments they are entitled to."""

    def setUp(self):
        self.build_world()

    def shown(self, user, student):
        """(response, section ids shown for *student*) on *user*'s dashboard."""
        self.client.force_login(user)
        response = self.client.get(reverse("dashboard"))
        profile = next(s for s in response.context["students"] if s.user == student)
        return response, {e.section_id for e in profile.shown_enrollments}

    def test_a_teacher_sees_only_their_own_sections_of_a_shared_student(self):
        response, ids = self.shown(self.mr_b, self.ada)

        self.assertEqual(ids, {self.b_biology.pk})
        self.assertContains(response, '<span class="roster-class-name">Biology</span>')
        self.assertNotContains(response, "Ms. A")
        self.assertNotContains(response, "Algebra 1")

    def test_the_other_teacher_sees_the_other_side(self):
        response, ids = self.shown(self.ms_a, self.ada)

        self.assertEqual(ids, {self.a_algebra.pk})
        self.assertNotContains(response, "Mr. B")

    def test_a_school_admin_sees_every_enrolment_in_their_school(self):
        boss = self.make_school_admin("alpha_boss", self.alpha)

        response, ids = self.shown(boss, self.ada)

        self.assertEqual(ids, {self.a_algebra.pk, self.b_biology.pk})
        self.assertContains(response, "Algebra 1 \u2014 Ms. A")
        self.assertContains(response, "Biology \u2014 Mr. B")

    def test_a_district_admin_sees_every_enrolment(self):
        response, ids = self.shown(self.make_admin("district"), self.ada)

        self.assertEqual(ids, {self.a_algebra.pk, self.b_biology.pk})
        self.assertContains(response, "Algebra 1 \u2014 Ms. A")
        self.assertContains(response, "Biology \u2014 Mr. B")

    def test_a_teacher_who_is_also_a_school_admin_sees_the_union(self):
        SchoolAdminProfile.objects.create(user=self.mr_b, school=self.alpha)

        _, ada_ids = self.shown(self.mr_b, self.ada)
        _, ben_ids = self.shown(self.mr_b, self.ben)

        self.assertEqual(ada_ids, {self.a_algebra.pk, self.b_biology.pk})
        self.assertEqual(ben_ids, {self.c_algebra.pk})


class ImportStudentsSectionsTests(SchoolsWorldMixin, MasteryPilotTestCase):
    HEADER = ["username", "password", "full_name", "school", "course", "teacher"]

    def setUp(self):
        self.build_world()

    def run_import(self, *rows, header=None):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "students.csv")
            with open(path, "w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow(header or self.HEADER)
                writer.writerows(rows)
            out = StringIO()
            call_command("import_students", path, stdout=out)
            return out.getvalue()

    def assertFailsAndCreatesNothing(self, message, *rows):
        with self.assertRaises(CommandError) as ctx:
            self.run_import(("fine_student", PASSWORD, "Fine Student", "", "", ""), *rows)

        self.assertIn(message, str(ctx.exception))
        self.assertIn("no accounts were changed", str(ctx.exception))
        self.assertFalse(get_user_model().objects.filter(username__in=["fine_student", "newbie"]).exists())
        self.assertEqual(Enrollment.objects.count(), 4)

    def test_a_row_with_school_course_and_teacher_enrols_the_student(self):
        self.run_import(("newbie", PASSWORD, "New Bie", "Alpha School", "Biology", "mr_b"))

        profile = StudentProfile.objects.get(user__username="newbie")
        self.assertEqual(profile.school, self.alpha)
        self.assertEqual([e.section for e in profile.enrollments.all()], [self.b_biology])

    def test_a_row_with_only_a_school_sets_the_school(self):
        self.run_import(("newbie", PASSWORD, "New Bie", "Beta School", "", ""))

        profile = StudentProfile.objects.get(user__username="newbie")
        self.assertEqual(profile.school, self.beta)
        self.assertFalse(profile.enrollments.exists())

    def test_a_row_without_the_new_columns_still_imports(self):
        self.run_import(("newbie", PASSWORD, "New Bie"), header=["username", "password", "full_name"])

        self.assertIsNone(StudentProfile.objects.get(user__username="newbie").school)

    def test_a_second_section_of_the_same_course_replaces_the_first(self):
        self.run_import(("ben", PASSWORD, "Ben", "Alpha School", "Algebra 1", "ms_a"))

        sections = [e.section for e in self.ben.studentprofile.enrollments.all()]
        self.assertEqual(sections, [self.a_algebra])

    def test_enrolments_in_other_courses_are_kept(self):
        self.run_import(("ada", PASSWORD, "Ada", "Alpha School", "Algebra 1", "ms_c"))

        self.assertEqual(
            {e.section for e in self.ada.studentprofile.enrollments.all()},
            {self.c_algebra, self.b_biology},
        )

    def test_moving_a_student_to_another_school_drops_the_old_schools_enrolments(self):
        self.assertTrue(can_view_student(self.ms_a, self.ada.studentprofile))

        self.run_import(("ada", PASSWORD, "Ada", "Beta School", "", ""))

        profile = self.ada.studentprofile
        profile.refresh_from_db()
        self.assertEqual(profile.school, self.beta)
        self.assertFalse(profile.enrollments.exists())
        self.assertFalse(can_view_student(self.ms_a, profile))
        self.assertFalse(can_view_student(self.mr_b, profile))

    def test_moving_a_student_keeps_the_new_rows_own_enrolment(self):
        self.run_import(("ada", PASSWORD, "Ada", "Beta School", "Algebra 1", "mr_d"))

        sections = [e.section for e in self.ada.studentprofile.enrollments.all()]
        self.assertEqual(sections, [self.d_algebra])
        self.assertFalse(can_view_student(self.ms_a, self.ada.studentprofile))
        self.assertTrue(can_view_student(self.mr_d, self.ada.studentprofile))

    def test_a_row_that_keeps_the_school_keeps_the_enrolments(self):
        self.run_import(("ada", PASSWORD, "Ada", "Alpha School", "", ""))

        self.assertEqual(self.ada.studentprofile.enrollments.count(), 2)

    def test_an_unknown_school_fails_the_whole_import(self):
        self.assertFailsAndCreatesNothing(
            "unknown school 'Nowhere High'",
            ("newbie", PASSWORD, "New Bie", "Nowhere High", "", ""),
        )

    def test_an_unknown_course_fails_the_whole_import(self):
        self.assertFailsAndCreatesNothing(
            "has no course 'Chemistry'",
            ("newbie", PASSWORD, "New Bie", "Alpha School", "Chemistry", "mr_b"),
        )

    def test_a_course_from_another_school_fails_the_whole_import(self):
        self.assertFailsAndCreatesNothing(
            "has no course 'Biology'",
            ("newbie", PASSWORD, "New Bie", "Beta School", "Biology", "mr_d"),
        )

    def test_a_teacher_without_a_section_in_the_course_fails_the_whole_import(self):
        self.assertFailsAndCreatesNothing(
            "teacher 'mr_b' has no section of 'Algebra 1'",
            ("newbie", PASSWORD, "New Bie", "Alpha School", "Algebra 1", "mr_b"),
        )

    def test_an_unknown_teacher_fails_the_whole_import(self):
        self.assertFailsAndCreatesNothing(
            "teacher 'ghost' has no section",
            ("newbie", PASSWORD, "New Bie", "Alpha School", "Biology", "ghost"),
        )

    def test_a_course_without_a_teacher_or_school_fails_the_whole_import(self):
        self.assertFailsAndCreatesNothing(
            "course needs both school and teacher",
            ("newbie", PASSWORD, "New Bie", "Alpha School", "Biology", ""),
        )
        self.assertFailsAndCreatesNothing(
            "course needs both school and teacher",
            ("newbie", PASSWORD, "New Bie", "", "Biology", "mr_b"),
        )

    def test_the_error_names_the_line_and_the_username(self):
        with self.assertRaises(CommandError) as ctx:
            self.run_import(("newbie", PASSWORD, "New Bie", "Nowhere High", "", ""))

        self.assertIn("line 2 (newbie)", str(ctx.exception))

    def test_a_classes_column_is_ignored_with_a_warning(self):
        output = self.run_import(
            ("newbie", PASSWORD, "New Bie", "Algebra, Biology"),
            header=["username", "password", "full_name", "classes"],
        )

        self.assertIn("classes column is ignored", output)
        profile = StudentProfile.objects.get(user__username="newbie")
        self.assertFalse(profile.enrollments.exists())

    def test_a_school_admin_username_is_refused(self):
        boss = self.make_school_admin("alpha_boss", self.alpha)

        with self.assertRaises(CommandError) as ctx:
            self.run_import((boss.username, PASSWORD, "Boss", "", "", ""))

        self.assertIn("staff account", str(ctx.exception))
        self.assertFalse(StudentProfile.objects.filter(user=boss).exists())


class SignupHasNoSchoolTests(MasteryPilotTestCase):
    def test_the_signup_form_has_no_school_or_classes_field(self):
        from ..forms import SignupForm

        self.assertNotIn("school", SignupForm().fields)
        self.assertNotIn("classes", SignupForm().fields)


class StudentSessionsJsonTests(SchoolsWorldMixin, MasteryPilotTestCase):
    """The session list endpoint, for the teacher whose roster used to miss a student."""

    def setUp(self):
        self.build_world()
        self.make_session(self.ada, title="Fractions", section=self.a_algebra)
        self.make_session(self.ada, title="Cells", section=self.b_biology)

    def titles(self, user, student):
        self.client.force_login(user)
        response = self.client.get(reverse("api_list_sessions"), {"student_id": student.id})
        return response.status_code, [s["title"] for s in json.loads(response.content).get("sessions", [])]

    def test_both_of_a_students_teachers_can_list_their_sessions(self):
        # Each teacher lists only the chats from their own class.
        self.assertEqual(self.titles(self.ms_a, self.ada), (200, ["Fractions"]))
        self.assertEqual(self.titles(self.mr_b, self.ada), (200, ["Cells"]))

    def test_a_teacher_of_the_same_course_in_another_section_cannot(self):
        self.assertEqual(self.titles(self.ms_c, self.ada)[0], 403)
