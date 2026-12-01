"""The school management screens: who may use them, and what each action does.

Two screens: /manage/schools/ (district admin) and /manage/school/<id>/ (the
district admin, or the admin of that school). Anyone else gets a 404 so ids do
not reveal what exists; a visitor who is not logged in is sent to the login.
"""

import csv
import os
import re
import tempfile
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.urls import reverse

from ..models import (
    Course, Enrollment, School, SchoolAdminProfile, Section, StudentProfile, TeacherProfile,
)
from ..models import FailedLogin
from .base import PASSWORD, MasteryPilotTestCase

NEW_PASSWORD = "BrandNewPass456!"
WEAK_PASSWORD = "1"
HUGE_ID = "12345678901234567890123"  # 23 digits: past a signed 64-bit integer


class SchoolManagementCase(MasteryPilotTestCase):
    """Alpha (Algebra 1 with two sections, Biology) and Beta (Algebra 1).

    ada and ben are Alpha students, cy is a Beta student. alpha_admin and
    beta_admin each run their own school.
    """

    def setUp(self):
        self.alpha = self.make_school("Alpha School")
        self.beta = self.make_school("Beta School")
        self.algebra = self.make_course(self.alpha, "Algebra 1")
        self.biology = self.make_course(self.alpha, "Biology")
        self.beta_algebra = self.make_course(self.beta, "Algebra 1")

        self.ms_a = self.make_teacher("ms_a", display_name="Ms. A")
        self.mr_b = self.make_teacher("mr_b", display_name="Mr. B")
        self.a_algebra = self.make_section(self.algebra, self.ms_a)
        self.b_algebra = self.make_section(self.algebra, self.mr_b)
        self.beta_section = self.make_section(self.beta_algebra, self.ms_a)

        self.ada = self.make_student("ada", school=self.alpha)
        self.ben = self.make_student("ben", school=self.alpha)
        self.cy = self.make_student("cy", school=self.beta)
        self.plain = self.make_student("plain")

        self.district = self.make_admin("district")
        self.alpha_admin = self.make_school_admin("alpha_admin", self.alpha)
        self.beta_admin = self.make_school_admin("beta_admin", self.beta)

        self.schools_url = reverse("manage_schools")
        self.alpha_url = reverse("manage_school", args=[self.alpha.id])

    # ── helpers ──────────────────────────────────────────────────────────────

    def login(self, user):
        self.client.force_login(user)

    def post(self, url, data, follow=True):
        return self.client.post(url, data, follow=follow)

    def act(self, action, **data):
        """POST an action to Alpha's page and follow the redirect."""
        return self.post(self.alpha_url, {"action": action, **data})

    @staticmethod
    def shown(response):
        return [(m.level_tag, str(m)) for m in response.context["messages"]]

    def assertShown(self, response, level, fragment):
        shown = self.shown(response)
        self.assertTrue(
            any(tag == level and fragment in text for tag, text in shown),
            f"No {level!r} message containing {fragment!r}; got {shown}",
        )

    def snapshot(self):
        """Everything these screens can change."""
        User = get_user_model()
        return (
            list(School.objects.order_by("id").values_list("id", "name")),
            list(Course.objects.order_by("id").values_list("id", "school_id", "name")),
            list(Section.objects.order_by("id").values_list("id", "course_id", "teacher_id")),
            list(Enrollment.objects.order_by("id").values_list("id", "student_id", "section_id", "course_id")),
            list(User.objects.order_by("id").values_list("id", "username", "password")),
            list(StudentProfile.objects.order_by("id").values_list("id", "school_id")),
            list(SchoolAdminProfile.objects.order_by("id").values_list("id", "school_id")),
            list(TeacherProfile.schools.through.objects.order_by("id").values_list("teacherprofile_id", "school_id")),
        )

    def profile(self, user):
        return StudentProfile.objects.get(user=user)

    def password_works(self, user, password):
        user.refresh_from_db()
        return user.check_password(password)

    def gamma(self):
        """A school with no admin: 1 course, 1 section, 1 enrolment, 1 student."""
        gamma = self.make_school("Gamma School")
        course = self.make_course(gamma, "Chemistry")
        section = self.make_section(course, self.ms_a)
        student = self.make_student("gus", school=gamma)
        self.enrol(student, section)
        return gamma, course, section, student


# ── Access ───────────────────────────────────────────────────────────────────

class AccessTests(SchoolManagementCase):
    def schools_posts(self):
        return {
            "create": {"name": "Delta"},
            "rename": {"school_id": self.beta.id, "name": "Beta Renamed"},
            "delete": {"school_id": self.beta.id, "confirm": "1"},
            "appoint": {
                "school": self.beta.id, "username": "newadmin",
                "password": PASSWORD, "password_confirm": PASSWORD,
            },
        }

    def school_posts(self, tag):
        return {
            "course_create": {"name": f"Course {tag}"},
            "course_rename": {"course_id": self.biology.id, "name": f"Biology {tag}"},
            "course_delete": {"course_id": self.biology.id},
            "section_add": {"course_id": self.biology.id, "teacher_id": self.mr_b.teacherprofile.id},
            "teacher_add": {"teacher_id": self.ms_a.teacherprofile.id},
            "teacher_remove": {"teacher_id": self.ms_a.teacherprofile.id},
            "section_teacher": {"section_id": self.b_algebra.id, "teacher_id": self.mr_b.teacherprofile.id},
            "section_delete": {"section_id": self.b_algebra.id},
            "enrol_add": {"section_id": self.a_algebra.id, "student_ids": [self.ben.studentprofile.id]},
            "enrol_remove": {"section_id": self.a_algebra.id, "enrollment_id": "1"},
            "student_create": {
                "username": f"new_{tag}", "password": PASSWORD, "password_confirm": PASSWORD,
            },
            "student_password": {
                "student_id": self.ada.studentprofile.id,
                "password": NEW_PASSWORD, "password_confirm": NEW_PASSWORD,
            },
        }

    def test_schools_screen_is_district_admin_only(self):
        denied = {
            "anonymous": None,
            "student": self.plain,
            "teacher": self.ms_a,
            "school admin": self.alpha_admin,
        }
        for who, user in denied.items():
            self.client.logout()
            if user is not None:
                self.login(user)
            before = self.snapshot()
            requests = [("GET", None)] + [("POST", {"action": a, **d}) for a, d in self.schools_posts().items()]
            for method, data in requests:
                with self.subTest(who=who, method=method, action=(data or {}).get("action")):
                    if method == "GET":
                        response = self.client.get(self.schools_url)
                    else:
                        response = self.client.post(self.schools_url, data)
                    if user is None:
                        self.assertEqual(response.status_code, 302)
                        self.assertIn("/login/", response["Location"])
                    else:
                        self.assertEqual(response.status_code, 404)
            self.assertEqual(self.snapshot(), before)

        self.login(self.district)
        self.assertEqual(self.client.get(self.schools_url).status_code, 200)
        for action, data in self.schools_posts().items():
            with self.subTest(who="district", action=action):
                response = self.client.post(self.schools_url, {"action": action, **data})
                self.assertIn(response.status_code, (200, 302))

    def test_superuser_may_use_the_schools_screen(self):
        self.login(self.make_superuser())
        self.assertEqual(self.client.get(self.schools_url).status_code, 200)

    def test_school_screen_denied_to_everyone_but_its_admins(self):
        denied = {
            "anonymous": None,
            "student": self.plain,
            "teacher": self.ms_a,
            "school admin of another school": self.beta_admin,
        }
        for who, user in denied.items():
            self.client.logout()
            if user is not None:
                self.login(user)
            before = self.snapshot()
            requests = [("GET", None)] + [("POST", {"action": a, **d}) for a, d in self.school_posts("x").items()]
            for method, data in requests:
                with self.subTest(who=who, method=method, action=(data or {}).get("action")):
                    if method == "GET":
                        response = self.client.get(self.alpha_url)
                    else:
                        response = self.client.post(self.alpha_url, data)
                    if user is None:
                        self.assertEqual(response.status_code, 302)
                        self.assertIn("/login/", response["Location"])
                    else:
                        self.assertEqual(response.status_code, 404)
            self.assertEqual(self.snapshot(), before)

    def test_school_screen_open_to_its_admin_and_the_district_admin(self):
        for who, user in {"own school admin": self.alpha_admin, "district admin": self.district}.items():
            self.login(user)
            with self.subTest(who=who, method="GET"):
                self.assertEqual(self.client.get(self.alpha_url).status_code, 200)
            for action, data in self.school_posts(user.username).items():
                with self.subTest(who=who, action=action):
                    response = self.client.post(self.alpha_url, {"action": action, **data})
                    self.assertIn(response.status_code, (200, 302))

    def test_a_missing_school_is_a_404_for_everyone(self):
        missing = reverse("manage_school", args=[999999])
        for user in (self.district, self.alpha_admin):
            self.login(user)
            with self.subTest(user=user.username):
                self.assertEqual(self.client.get(missing).status_code, 404)
                self.assertEqual(self.client.post(missing, {"action": "course_create", "name": "X"}).status_code, 404)


# ── Schools ──────────────────────────────────────────────────────────────────

class SchoolListTests(SchoolManagementCase):
    def setUp(self):
        super().setUp()
        self.login(self.district)

    def test_list_shows_counts_and_links_to_each_school(self):
        self.enrol(self.ada, self.a_algebra)
        response = self.client.get(self.schools_url)
        self.assertContains(response, self.alpha_url)
        self.assertContains(response, reverse("manage_school", args=[self.beta.id]))
        row = next(s for s in response.context["schools"] if s.id == self.alpha.id)
        self.assertEqual(
            (row.n_courses, row.n_sections, row.n_students, row.n_admins), (2, 2, 2, 1),
        )

    def test_create(self):
        response = self.post(self.schools_url, {"action": "create", "name": "  Gamma  "})
        self.assertShown(response, "success", "Created school Gamma")
        self.assertTrue(School.objects.filter(name="Gamma").exists())

    def test_create_refuses_a_duplicate_in_any_case(self):
        before = self.snapshot()
        response = self.post(self.schools_url, {"action": "create", "name": "alpha SCHOOL"})
        self.assertShown(response, "error", "already a school")
        self.assertEqual(self.snapshot(), before)

    def test_create_refuses_blank_and_too_long_names(self):
        before = self.snapshot()
        for name in ("", "   ", "x" * 201):
            with self.subTest(name=name[:10]):
                response = self.post(self.schools_url, {"action": "create", "name": name})
                self.assertEqual(len(self.shown(response)), 1)
                self.assertShown(response, "error", "school name")
        self.assertEqual(self.snapshot(), before)

    def test_rename(self):
        response = self.post(self.schools_url, {"action": "rename", "school_id": self.beta.id, "name": "Beta Prep"})
        self.assertShown(response, "success", "Renamed Beta School to Beta Prep")
        self.beta.refresh_from_db()
        self.assertEqual(self.beta.name, "Beta Prep")

    def test_rename_may_change_only_the_case_of_its_own_name(self):
        self.post(self.schools_url, {"action": "rename", "school_id": self.beta.id, "name": "BETA SCHOOL"})
        self.beta.refresh_from_db()
        self.assertEqual(self.beta.name, "BETA SCHOOL")

    def test_rename_refuses_another_schools_name_and_blank(self):
        for name in ("alpha school", ""):
            with self.subTest(name=name):
                response = self.post(
                    self.schools_url, {"action": "rename", "school_id": self.beta.id, "name": name},
                )
                self.assertShown(response, "error", "school")
                self.beta.refresh_from_db()
                self.assertEqual(self.beta.name, "Beta School")

    def test_delete_asks_first_and_changes_nothing(self):
        gamma, *_ = self.gamma()
        before = self.snapshot()
        response = self.post(self.schools_url, {"action": "delete", "school_id": gamma.id}, follow=False)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Delete school Gamma School?")
        self.assertContains(response, "1 course, 1 section and 1 enrolment")
        self.assertContains(response, "1 student keep their accounts and lose their school")
        self.assertEqual(self.snapshot(), before)

    def test_confirmed_delete_removes_the_school_and_keeps_the_students(self):
        gamma, course, section, student = self.gamma()
        response = self.post(self.schools_url, {"action": "delete", "school_id": gamma.id, "confirm": "1"})
        self.assertShown(response, "success", "Deleted school Gamma School")
        self.assertFalse(School.objects.filter(id=gamma.id).exists())
        self.assertFalse(Course.objects.filter(id=course.id).exists())
        self.assertFalse(Section.objects.filter(id=section.id).exists())
        self.assertFalse(Enrollment.objects.filter(course_id=course.id).exists())
        self.assertIsNone(self.profile(student).school)

    def test_delete_is_refused_while_the_school_has_admins(self):
        before = self.snapshot()
        for confirm in ({}, {"confirm": "1"}):
            with self.subTest(confirm=confirm):
                response = self.post(
                    self.schools_url, {"action": "delete", "school_id": self.alpha.id, **confirm},
                )
                self.assertShown(response, "error", "still has school admins")
                self.assertShown(response, "error", "Delete their accounts")
                self.assertEqual(self.snapshot(), before)

    def test_delete_works_once_the_admin_account_is_deleted(self):
        self.post(reverse("account_delete"), {"user_id": self.alpha_admin.id})
        response = self.post(self.schools_url, {"action": "delete", "school_id": self.alpha.id, "confirm": "1"})
        self.assertShown(response, "success", "Deleted school Alpha School")
        self.assertFalse(School.objects.filter(id=self.alpha.id).exists())

    def test_unknown_action(self):
        before = self.snapshot()
        response = self.post(self.schools_url, {"action": "explode"})
        self.assertShown(response, "error", "Unknown action")
        self.assertEqual(self.snapshot(), before)


class AppointSchoolAdminTests(SchoolManagementCase):
    def setUp(self):
        super().setUp()
        self.login(self.district)

    def appoint(self, **overrides):
        data = {
            "action": "appoint", "school": self.beta.id, "username": "new_admin",
            "full_name": "Nora Admin", "password": NEW_PASSWORD, "password_confirm": NEW_PASSWORD,
        }
        data.update(overrides)
        return self.post(self.schools_url, data)

    def test_creates_the_account_and_profile(self):
        response = self.appoint()
        self.assertShown(response, "success", "Created school admin new_admin for Beta School")
        user = get_user_model().objects.get(username="new_admin")
        self.assertTrue(user.check_password(NEW_PASSWORD))
        profile = SchoolAdminProfile.objects.get(user=user)
        self.assertEqual((profile.school, profile.display_name), (self.beta, "Nora Admin"))
        self.assertFalse(TeacherProfile.objects.filter(user=user).exists())
        self.assertFalse(StudentProfile.objects.filter(user=user).exists())

    def test_the_new_admin_can_use_their_own_school_only(self):
        self.appoint()
        self.client.logout()
        self.assertTrue(self.client.login(username="new_admin", password=NEW_PASSWORD))
        self.assertEqual(self.client.get(reverse("manage_school", args=[self.beta.id])).status_code, 200)
        self.assertEqual(self.client.get(self.alpha_url).status_code, 404)
        self.assertEqual(self.client.get(self.schools_url).status_code, 404)

    def test_refused_inputs_create_nothing(self):
        cases = {
            "weak password": ({"password": WEAK_PASSWORD, "password_confirm": WEAK_PASSWORD}, "too short"),
            "mismatch": ({"password_confirm": "Different123!"}, "do not match"),
            "taken username": ({"username": "ada"}, "already taken"),
            "no username": ({"username": ""}, "required"),
            "no password": ({"password": "", "password_confirm": ""}, "required"),
            "bad username": ({"username": "has space"}, "valid username"),
            "unknown school": ({"school": "999999"}, "school was not found"),
            "no school": ({"school": ""}, "school was not found"),
            "huge school id": ({"school": HUGE_ID}, "school was not found"),
        }
        for name, (overrides, fragment) in cases.items():
            with self.subTest(case=name):
                before = self.snapshot()
                response = self.appoint(**overrides)
                self.assertShown(response, "error", fragment)
                self.assertEqual(self.snapshot(), before)

    def test_a_password_like_the_username_is_refused(self):
        response = self.appoint(username="newadmin99", password="newadmin99", password_confirm="newadmin99")
        self.assertEqual(self.shown(response)[0][0], "error")
        self.assertFalse(get_user_model().objects.filter(username="newadmin99").exists())

    def test_district_admin_can_list_change_the_password_of_and_delete_the_account(self):
        self.appoint()
        user = get_user_model().objects.get(username="new_admin")

        dashboard = self.client.get(reverse("dashboard"))
        self.assertContains(dashboard, "School admins")
        self.assertIn(user.schooladminprofile, list(dashboard.context["school_admins"]))
        self.assertContains(dashboard, 'data-user-id="%d"' % user.id)

        response = self.post(reverse("account_password_edit"), {
            "user_id": user.id, "password": "AnotherPass789!", "password_confirm": "AnotherPass789!",
        })
        self.assertShown(response, "success", "Password changed for new_admin")
        self.assertTrue(self.password_works(user, "AnotherPass789!"))

        response = self.post(reverse("account_delete"), {"user_id": user.id})
        self.assertShown(response, "success", "Deleted account new_admin")
        self.assertFalse(get_user_model().objects.filter(username="new_admin").exists())
        self.assertFalse(SchoolAdminProfile.objects.filter(school=self.beta, display_name="Nora Admin").exists())


class ExistingAccountViewsTests(SchoolManagementCase):
    """account_password_edit and account_delete already handle a school admin."""

    def setUp(self):
        super().setUp()
        self.login(self.district)

    def test_password_edit(self):
        response = self.post(reverse("account_password_edit"), {
            "user_id": self.alpha_admin.id, "password": NEW_PASSWORD, "password_confirm": NEW_PASSWORD,
        })
        self.assertShown(response, "success", "Password changed for alpha_admin")
        self.assertTrue(self.password_works(self.alpha_admin, NEW_PASSWORD))

    def test_delete_removes_the_account_and_its_profile_and_nothing_else(self):
        response = self.post(reverse("account_delete"), {"user_id": self.alpha_admin.id})
        self.assertShown(response, "success", "Deleted account alpha_admin")
        self.assertFalse(get_user_model().objects.filter(username="alpha_admin").exists())
        self.assertFalse(SchoolAdminProfile.objects.filter(school=self.alpha).exists())
        self.assertTrue(School.objects.filter(id=self.alpha.id).exists())
        self.assertTrue(SchoolAdminProfile.objects.filter(school=self.beta).exists())

    def test_a_school_admin_cannot_use_them(self):
        self.client.logout()
        self.login(self.alpha_admin)
        before = self.snapshot()
        for name, data in {
            "account_delete": {"user_id": self.beta_admin.id},
            "account_password_edit": {
                "user_id": self.beta_admin.id, "password": NEW_PASSWORD, "password_confirm": NEW_PASSWORD,
            },
        }.items():
            with self.subTest(view=name):
                self.client.post(reverse(name), data)
                self.assertEqual(self.snapshot(), before)


# ── Courses and sections ─────────────────────────────────────────────────────

class CourseTests(SchoolManagementCase):
    def setUp(self):
        super().setUp()
        self.login(self.alpha_admin)

    def test_create(self):
        response = self.act("course_create", name=" Chemistry ")
        self.assertShown(response, "success", "Created course Chemistry")
        self.assertTrue(Course.objects.filter(school=self.alpha, name="Chemistry").exists())

    def test_create_refuses_a_duplicate_in_the_school_but_not_in_another(self):
        before = self.snapshot()
        response = self.act("course_create", name="algebra 1")
        self.assertShown(response, "error", "already a course")
        self.assertEqual(self.snapshot(), before)
        # Beta has its own "Algebra 1"; a new Beta course may share Alpha's name.
        self.client.logout()
        self.login(self.beta_admin)
        response = self.post(reverse("manage_school", args=[self.beta.id]), {"action": "course_create", "name": "Biology"})
        self.assertShown(response, "success", "Created course Biology")

    def test_create_refuses_blank(self):
        before = self.snapshot()
        response = self.act("course_create", name="  ")
        self.assertShown(response, "error", "course name")
        self.assertEqual(self.snapshot(), before)

    def test_rename(self):
        response = self.act("course_rename", course_id=self.biology.id, name="Life Science")
        self.assertShown(response, "success", "Renamed Biology to Life Science")
        self.biology.refresh_from_db()
        self.assertEqual(self.biology.name, "Life Science")

    def test_rename_refuses_a_sibling_name_and_allows_its_own_case(self):
        response = self.act("course_rename", course_id=self.biology.id, name="ALGEBRA 1")
        self.assertShown(response, "error", "already a course")
        self.biology.refresh_from_db()
        self.assertEqual(self.biology.name, "Biology")
        self.act("course_rename", course_id=self.biology.id, name="BIOLOGY")
        self.biology.refresh_from_db()
        self.assertEqual(self.biology.name, "BIOLOGY")

    def test_rename_of_another_schools_course_is_refused(self):
        response = self.act("course_rename", course_id=self.beta_algebra.id, name="Hijacked")
        self.assertShown(response, "error", "course was not found")
        self.beta_algebra.refresh_from_db()
        self.assertEqual(self.beta_algebra.name, "Algebra 1")

    def test_delete_asks_first_with_counts(self):
        self.enrol(self.ada, self.a_algebra)
        before = self.snapshot()
        response = self.post(
            self.alpha_url, {"action": "course_delete", "course_id": self.algebra.id}, follow=False,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Delete course Algebra 1?")
        self.assertContains(response, "2 sections and 1 enrolment")
        self.assertEqual(self.snapshot(), before)

    def test_confirmed_delete_removes_sections_and_enrolments_not_students(self):
        self.enrol(self.ada, self.a_algebra)
        response = self.act("course_delete", course_id=self.algebra.id, confirm="1")
        self.assertShown(response, "success", "Deleted course Algebra 1")
        self.assertFalse(Course.objects.filter(id=self.algebra.id).exists())
        self.assertFalse(Section.objects.filter(course_id=self.algebra.id).exists())
        self.assertFalse(Enrollment.objects.exists())
        self.assertEqual(self.profile(self.ada).school, self.alpha)
        self.assertTrue(Course.objects.filter(id=self.beta_algebra.id).exists())

    def test_delete_of_another_schools_course_is_refused(self):
        before = self.snapshot()
        for extra in ({}, {"confirm": "1"}):
            response = self.act("course_delete", course_id=self.beta_algebra.id, **extra)
            self.assertShown(response, "error", "course was not found")
        self.assertEqual(self.snapshot(), before)


class SectionTests(SchoolManagementCase):
    def setUp(self):
        super().setUp()
        self.login(self.alpha_admin)
        self.ms_c = self.make_teacher("ms_c", display_name="Ms. C")
        self.ms_c.teacherprofile.schools.add(self.alpha)

    def test_add_a_section_with_a_teacher_of_the_school(self):
        response = self.act("section_add", course_id=self.biology.id, teacher_id=self.ms_c.teacherprofile.id)
        self.assertShown(response, "success", "Added Ms. C's section of Biology")
        self.assertTrue(Section.objects.filter(course=self.biology, teacher=self.ms_c.teacherprofile).exists())

    def test_add_refuses_a_duplicate_course_and_teacher(self):
        before = self.snapshot()
        response = self.act("section_add", course_id=self.algebra.id, teacher_id=self.ms_a.teacherprofile.id)
        self.assertShown(response, "error", "Ms. A already has a section of Algebra 1")
        self.assertEqual(self.snapshot(), before)

    def test_add_refuses_an_unknown_teacher_or_a_course_of_another_school(self):
        before = self.snapshot()
        response = self.act("section_add", course_id=self.biology.id, teacher_id="999999")
        self.assertShown(response, "error", "does not work at this school")
        response = self.act("section_add", course_id=self.beta_algebra.id, teacher_id=self.ms_c.teacherprofile.id)
        self.assertShown(response, "error", "course was not found")
        self.assertEqual(self.snapshot(), before)

    def test_change_teacher(self):
        response = self.act("section_teacher", section_id=self.a_algebra.id, teacher_id=self.ms_c.teacherprofile.id)
        self.assertShown(response, "success", "Algebra 1 is now taught by Ms. C")
        self.a_algebra.refresh_from_db()
        self.assertEqual(self.a_algebra.teacher, self.ms_c.teacherprofile)

    def test_change_teacher_refuses_a_duplicate_and_a_no_op(self):
        for teacher in (self.mr_b, self.ms_a):
            with self.subTest(teacher=teacher.username):
                before = self.snapshot()
                response = self.act(
                    "section_teacher", section_id=self.a_algebra.id, teacher_id=teacher.teacherprofile.id,
                )
                self.assertShown(response, "error", "already has a section of Algebra 1")
                self.assertEqual(self.snapshot(), before)

    def test_change_teacher_of_another_schools_section_is_refused(self):
        before = self.snapshot()
        response = self.act(
            "section_teacher", section_id=self.beta_section.id, teacher_id=self.ms_c.teacherprofile.id,
        )
        self.assertShown(response, "error", "section was not found")
        self.assertEqual(self.snapshot(), before)

    def test_delete_asks_first_with_counts(self):
        self.enrol(self.ada, self.a_algebra)
        self.enrol(self.ben, self.b_algebra)
        before = self.snapshot()
        response = self.post(
            self.alpha_url, {"action": "section_delete", "section_id": self.a_algebra.id}, follow=False,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "This deletes 1 enrolment.")
        self.assertEqual(self.snapshot(), before)

    def test_confirmed_delete_removes_only_that_section(self):
        self.enrol(self.ada, self.a_algebra)
        self.enrol(self.ben, self.b_algebra)
        response = self.act("section_delete", section_id=self.a_algebra.id, confirm="1")
        self.assertShown(response, "success", "Deleted section")
        self.assertFalse(Section.objects.filter(id=self.a_algebra.id).exists())
        self.assertTrue(Section.objects.filter(id=self.b_algebra.id).exists())
        self.assertEqual(list(Enrollment.objects.values_list("section_id", flat=True)), [self.b_algebra.id])

    def test_delete_of_another_schools_section_is_refused(self):
        before = self.snapshot()
        for extra in ({}, {"confirm": "1"}):
            response = self.act("section_delete", section_id=self.beta_section.id, **extra)
            self.assertShown(response, "error", "section was not found")
        self.assertEqual(self.snapshot(), before)


# ── Enrolment ────────────────────────────────────────────────────────────────

class EnrolmentTests(SchoolManagementCase):
    def setUp(self):
        super().setUp()
        self.login(self.alpha_admin)
        self.ada_id = self.profile(self.ada).id
        self.ben_id = self.profile(self.ben).id
        self.cy_id = self.profile(self.cy).id

    def enrolled(self, section):
        return set(Enrollment.objects.filter(section=section).values_list("student_id", flat=True))

    def test_add_several_students(self):
        response = self.act("enrol_add", section_id=self.a_algebra.id, student_ids=[self.ada_id, self.ben_id])
        self.assertShown(response, "success", "Added 2 students")
        self.assertEqual(self.enrolled(self.a_algebra), {self.ada_id, self.ben_id})
        # The enrolment's course is filled in, so the one-section-per-course rule holds.
        self.assertEqual(Enrollment.objects.filter(course=self.algebra).count(), 2)

    def test_a_student_of_another_school_is_refused_and_nobody_is_added(self):
        before = self.snapshot()
        response = self.act("enrol_add", section_id=self.a_algebra.id, student_ids=[self.ada_id, self.cy_id])
        self.assertShown(response, "error", "not a student of this school")
        self.assertEqual(self.snapshot(), before)

    def test_a_student_without_a_school_is_refused(self):
        before = self.snapshot()
        self.act("enrol_add", section_id=self.a_algebra.id, student_ids=[self.profile(self.plain).id])
        self.assertEqual(self.snapshot(), before)

    def test_a_student_in_another_section_of_the_course_is_refused_for_the_whole_post(self):
        self.enrol(self.ada, self.b_algebra)
        before = self.snapshot()
        response = self.act("enrol_add", section_id=self.a_algebra.id, student_ids=[self.ada_id, self.ben_id])
        self.assertShown(response, "error", "Nobody was added")
        self.assertShown(response, "error", "Ada")
        self.assertNotIn("Ben", " ".join(text for _, text in self.shown(response)))
        self.assertEqual(self.snapshot(), before)

    def test_a_student_already_in_this_section_is_skipped(self):
        self.enrol(self.ada, self.a_algebra)
        response = self.act("enrol_add", section_id=self.a_algebra.id, student_ids=[self.ada_id, self.ben_id])
        self.assertShown(response, "success", "Added 1 student ")
        self.assertEqual(self.enrolled(self.a_algebra), {self.ada_id, self.ben_id})
        response = self.act("enrol_add", section_id=self.a_algebra.id, student_ids=[self.ada_id])
        self.assertShown(response, "error", "already in this section")

    def test_the_same_student_twice_in_one_post(self):
        response = self.act("enrol_add", section_id=self.a_algebra.id, student_ids=[self.ada_id, self.ada_id])
        self.assertShown(response, "success", "Added 1 student ")

    def test_nothing_picked_and_junk_ids_are_refused(self):
        before = self.snapshot()
        response = self.act("enrol_add", section_id=self.a_algebra.id)
        self.assertShown(response, "error", "at least one")
        for junk in ("abc", "", HUGE_ID, "-1"):
            with self.subTest(junk=junk):
                response = self.act("enrol_add", section_id=self.a_algebra.id, student_ids=[self.ada_id, junk])
                self.assertShown(response, "error", "was not found")
        self.assertEqual(self.snapshot(), before)

    def test_a_section_of_another_school_or_a_stale_one_is_an_error_not_a_404(self):
        before = self.snapshot()
        for action, extra in (
            ("enrol_add", {"student_ids": [self.ada_id]}),
            ("enrol_remove", {"enrollment_id": "1"}),
        ):
            for section_id in (self.beta_section.id, "999999", "abc", HUGE_ID, ""):
                with self.subTest(action=action, section_id=section_id):
                    response = self.post(
                        self.alpha_url, {"action": action, "section_id": section_id, **extra},
                    )
                    self.assertEqual(response.redirect_chain, [(self.alpha_url, 302)])
                    self.assertShown(response, "error", "That section was not found.")
        self.assertEqual(self.snapshot(), before)

    def test_remove(self):
        enrolment = self.enrol(self.ada, self.a_algebra)
        other = self.enrol(self.ben, self.a_algebra)
        response = self.act("enrol_remove", section_id=self.a_algebra.id, enrollment_id=enrolment.id)
        self.assertShown(response, "success", "Removed Ada")
        self.assertEqual(list(Enrollment.objects.values_list("id", flat=True)), [other.id])
        self.assertEqual(self.profile(self.ada).school, self.alpha)

    def test_remove_refuses_an_enrolment_of_another_section(self):
        elsewhere = self.enrol(self.ben, self.b_algebra)
        before = self.snapshot()
        response = self.act("enrol_remove", section_id=self.a_algebra.id, enrollment_id=elsewhere.id)
        self.assertShown(response, "error", "not in this section")
        self.assertEqual(self.snapshot(), before)

    def test_the_page_offers_only_students_not_yet_in_the_course(self):
        self.enrol(self.ada, self.a_algebra)
        response = self.client.get(self.alpha_url)
        course = next(c for c in response.context["courses"] if c.id == self.algebra.id)
        for section in course.section_list:
            self.assertEqual([s.id for s in section.addable], [self.ben_id])
        self.assertContains(response, "Remove")


# ── Students ─────────────────────────────────────────────────────────────────

class StudentTests(SchoolManagementCase):
    def setUp(self):
        super().setUp()
        self.login(self.alpha_admin)

    def create(self, **overrides):
        data = {
            "username": "newkid", "full_name": "New Kid", "grade": "7",
            "password": NEW_PASSWORD, "password_confirm": NEW_PASSWORD,
        }
        data.update(overrides)
        return self.act("student_create", **data)

    def test_create_in_this_school(self):
        response = self.create()
        self.assertShown(response, "success", "Created student account newkid")
        user = get_user_model().objects.get(username="newkid")
        profile = self.profile(user)
        self.assertEqual((profile.school, profile.grade, profile.display_name), (self.alpha, "7", "New Kid"))
        self.assertTrue(user.check_password(NEW_PASSWORD))
        self.client.logout()
        self.assertTrue(self.client.login(username="newkid", password=NEW_PASSWORD))

    def test_the_district_admin_creates_into_the_school_of_the_page(self):
        self.client.logout()
        self.login(self.district)
        self.create(username="byadmin")
        self.assertEqual(self.profile(get_user_model().objects.get(username="byadmin")).school, self.alpha)

    def test_refused_inputs_create_nothing(self):
        cases = {
            "weak password": ({"password": WEAK_PASSWORD, "password_confirm": WEAK_PASSWORD}, "too short"),
            "mismatch": ({"password_confirm": "Different123!"}, "do not match"),
            "taken username": ({"username": "cy"}, "already taken"),
            "blank username": ({"username": "  "}, "required"),
            "blank password": ({"password": "", "password_confirm": ""}, "required"),
            "long grade": ({"grade": "9" * 51}, "grade"),
        }
        for name, (overrides, fragment) in cases.items():
            with self.subTest(case=name):
                before = self.snapshot()
                response = self.create(**overrides)
                self.assertShown(response, "error", fragment)
                self.assertEqual(self.snapshot(), before)

    def reset(self, student_id, password=NEW_PASSWORD, confirm=None):
        return self.act(
            "student_password", student_id=student_id, password=password,
            password_confirm=password if confirm is None else confirm,
        )

    def test_reset_for_a_student_of_this_school(self):
        response = self.reset(self.profile(self.ada).id)
        self.assertShown(response, "success", "Password changed for ada")
        self.assertTrue(self.password_works(self.ada, NEW_PASSWORD))

    def test_reset_unlocks_a_locked_student_and_only_that_student(self):
        for _ in range(10):
            FailedLogin.objects.create(username="ada", address="10.0.0.5")
        for _ in range(3):
            FailedLogin.objects.create(username="ben", address="10.0.0.5")

        self.reset(self.profile(self.ada).id)

        self.assertFalse(FailedLogin.objects.filter(username="ada").exists())
        self.assertEqual(FailedLogin.objects.filter(username="ben").count(), 3)
        self.client.logout()
        response = self.client.post(
            "/login/", {"username": "ada", "password": NEW_PASSWORD}, REMOTE_ADDR="10.0.0.5"
        )
        self.assertEqual(response.status_code, 302)

    def test_reset_refuses_weak_mismatched_and_empty_passwords(self):
        ada_id = self.profile(self.ada).id
        for name, (password, confirm) in {
            "weak": (WEAK_PASSWORD, None),
            "mismatch": (NEW_PASSWORD, "Different123!"),
            "empty": ("", ""),
        }.items():
            with self.subTest(case=name):
                self.reset(ada_id, password, confirm)
                self.assertTrue(self.password_works(self.ada, PASSWORD))

    def test_reset_without_any_password_field_leaves_the_account_alone(self):
        self.act("student_password", student_id=self.profile(self.ada).id)
        self.assertTrue(self.password_works(self.ada, PASSWORD))

    def test_reset_for_a_student_of_another_school_is_refused(self):
        before = self.snapshot()
        response = self.reset(self.profile(self.cy).id)
        self.assertShown(response, "error", "not found in this school")
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(self.password_works(self.cy, PASSWORD))

    def test_reset_for_staff_accounts_is_refused(self):
        # Neither the profile id nor the user id of a staff account names a
        # student here, even if the number happens to match some student.
        targets = {
            "teacher": self.ms_a,
            "school admin": self.alpha_admin,
            "district admin": self.district,
        }
        for name, user in targets.items():
            for ident in (user.id, getattr(user, "teacherprofile", None) and user.teacherprofile.id):
                if ident is None:
                    continue
                with self.subTest(target=name, ident=ident):
                    self.reset(ident)
                    self.assertTrue(self.password_works(user, PASSWORD))

    def test_reset_is_refused_for_a_student_who_also_holds_another_role(self):
        TeacherProfile.objects.create(user=self.ada, display_name="Ada the teacher")
        response = self.reset(self.profile(self.ada).id)
        self.assertShown(response, "error", "district admin")
        self.assertTrue(self.password_works(self.ada, PASSWORD))
        # The district admin may.
        self.client.logout()
        self.login(self.district)
        self.reset(self.profile(self.ada).id)
        self.assertTrue(self.password_works(self.ada, NEW_PASSWORD))

    def test_the_school_page_lists_this_schools_students_only(self):
        response = self.client.get(self.alpha_url)
        self.assertEqual({s.user.username for s in response.context["students"]}, {"ada", "ben"})


# ── GET, odd ids, navigation ─────────────────────────────────────────────────

class SafetyTests(SchoolManagementCase):
    def test_get_never_changes_anything(self):
        self.enrol(self.ada, self.a_algebra)
        self.login(self.district)
        before = self.snapshot()
        params = {
            "action": "delete", "school_id": self.beta.id, "confirm": "1", "name": "X",
            "course_id": self.algebra.id, "section_id": self.a_algebra.id,
        }
        for url in (self.schools_url, self.alpha_url, reverse("manage_school", args=[self.beta.id])):
            for query in ({}, params, {**params, "action": "course_delete"}, {**params, "action": "enrol_add"}):
                with self.subTest(url=url, action=query.get("action")):
                    self.assertEqual(self.client.get(url, query).status_code, 200)
                    self.assertEqual(self.snapshot(), before)

    def test_a_huge_id_in_the_path_is_a_404(self):
        for user in (self.district, self.alpha_admin):
            self.login(user)
            url = reverse("manage_school", args=[int(HUGE_ID)])
            with self.subTest(user=user.username):
                self.assertEqual(self.client.get(url).status_code, 404)
                self.assertEqual(self.client.post(url, {"action": "course_create", "name": "X"}).status_code, 404)

    def test_a_huge_id_in_any_form_field_is_an_error_never_a_500(self):
        before = self.snapshot()
        self.login(self.district)
        for action, fields in {
            "rename": ("school_id",), "delete": ("school_id",), "appoint": ("school",),
        }.items():
            for field in fields:
                with self.subTest(screen="schools", action=action):
                    data = {"action": action, field: HUGE_ID, "name": "X", "username": "u",
                            "password": NEW_PASSWORD, "password_confirm": NEW_PASSWORD, "confirm": "1"}
                    response = self.post(self.schools_url, data)
                    self.assertShown(response, "error", "not found")

        ids = ("course_id", "section_id", "teacher_id", "student_id", "enrollment_id")
        for action in (
            "course_rename", "course_delete", "section_add", "section_teacher", "section_delete",
            "enrol_add", "enrol_remove", "student_password",
        ):
            data = {field: HUGE_ID for field in ids}
            data.update(
                action=action, name="X", confirm="1", student_ids=[HUGE_ID],
                password=NEW_PASSWORD, password_confirm=NEW_PASSWORD,
            )
            with self.subTest(screen="school", action=action):
                response = self.post(self.alpha_url, data, follow=False)
                self.assertIn(response.status_code, (302, 404))
        self.assertEqual(self.snapshot(), before)

    def test_ids_that_are_not_numbers_are_errors_too(self):
        self.login(self.alpha_admin)
        before = self.snapshot()
        for junk in ("abc", "", "1.5", "-3", "1e5"):
            data = {field: junk for field in ("course_id", "teacher_id", "student_id", "section_id")}
            for action in ("course_rename", "course_delete", "section_add", "section_teacher", "student_password"):
                with self.subTest(junk=junk, action=action):
                    response = self.post(self.alpha_url, {
                        **data, "action": action, "name": "X", "confirm": "1",
                        "password": NEW_PASSWORD, "password_confirm": NEW_PASSWORD,
                    }, follow=False)
                    self.assertIn(response.status_code, (302, 404))
        self.assertEqual(self.snapshot(), before)


class NavigationTests(SchoolManagementCase):
    def dashboard(self, user):
        self.client.logout()
        self.login(user)
        return self.client.get(reverse("dashboard"))

    def test_district_admin_sees_manage_schools(self):
        response = self.dashboard(self.district)
        self.assertContains(response, f'href="{self.schools_url}"')
        self.assertContains(response, "Manage schools")
        self.assertNotContains(response, "Manage Alpha School")

    def test_school_admin_sees_manage_their_school_only(self):
        response = self.dashboard(self.alpha_admin)
        self.assertContains(response, f'href="{self.alpha_url}"')
        self.assertContains(response, "Manage Alpha School")
        self.assertNotContains(response, f'href="{self.schools_url}"')
        self.assertNotContains(response, reverse("manage_school", args=[self.beta.id]))

    def test_teacher_sees_neither(self):
        response = self.dashboard(self.ms_a)
        self.assertNotContains(response, "/manage/")
        self.assertNotContains(response, "Manage schools")
        self.assertNotContains(response, "Manage Alpha School")

    def test_school_page_links_back(self):
        self.login(self.alpha_admin)
        response = self.client.get(self.alpha_url)
        self.assertContains(response, f'href="{reverse("dashboard")}"')
        self.assertNotContains(response, f'href="{self.schools_url}"')

        self.login(self.district)
        response = self.client.get(self.alpha_url)
        self.assertContains(response, f'href="{reverse("dashboard")}"')
        self.assertContains(response, f'href="{self.schools_url}"')

    def test_schools_page_links_to_the_dashboard(self):
        self.login(self.district)
        self.assertContains(self.client.get(self.schools_url), f'href="{reverse("dashboard")}"')


# ── Hardening ────────────────────────────────────────────────────────────────

NUL = chr(0)


class HardeningTests(SchoolManagementCase):
    def setUp(self):
        super().setUp()
        self.login(self.district)

    def school_post(self, **data):
        return self.post(self.schools_url, data)

    # A superuser account is only a superuser to change.

    def test_only_a_superuser_may_reset_a_superuser_students_password(self):
        sue = self.make_student("sue", school=self.alpha)
        sue.is_superuser = True
        sue.save()
        sue_id = self.profile(sue).id
        for who in (self.district, self.alpha_admin):
            self.client.logout()
            self.login(who)
            with self.subTest(who=who.username):
                before = self.snapshot()
                response = self.act(
                    "student_password", student_id=sue_id,
                    password=NEW_PASSWORD, password_confirm=NEW_PASSWORD,
                )
                self.assertShown(response, "error", "Only a superuser can change a superuser")
                self.assertEqual(self.snapshot(), before)
                self.assertTrue(self.password_works(sue, PASSWORD))

        self.client.logout()
        self.login(self.make_superuser("root"))
        response = self.act(
            "student_password", student_id=sue_id, password=NEW_PASSWORD, password_confirm=NEW_PASSWORD,
        )
        self.assertShown(response, "success", "Password changed for sue")
        self.assertTrue(self.password_works(sue, NEW_PASSWORD))

    # Names

    def test_a_null_character_in_a_school_or_course_name_is_refused(self):
        before = self.snapshot()
        response = self.school_post(action="create", name=f"Bad{NUL}School")
        self.assertShown(response, "error", "null character")
        response = self.school_post(action="rename", school_id=self.beta.id, name=f"Bad{NUL}")
        self.assertShown(response, "error", "null character")
        response = self.act("course_create", name=f"Bad{NUL}Course")
        self.assertShown(response, "error", "null character")
        response = self.act("course_rename", course_id=self.biology.id, name=f"Bad{NUL}")
        self.assertShown(response, "error", "null character")
        self.assertEqual(self.snapshot(), before)

    def test_account_names_too_long_for_the_user_model_are_refused(self):
        first_too_long = "a" * 151
        last_too_long = "Ann " + "b" * 151  # first word fine, the rest 151 characters
        for label, name in (("first", first_too_long), ("last", last_too_long), ("nul", f"Ann{NUL}")):
            for action, url, extra in (
                ("appoint", self.schools_url, {"school": self.beta.id}),
                ("student_create", self.alpha_url, {}),
            ):
                with self.subTest(part=label, action=action):
                    before = self.snapshot()
                    response = self.post(url, {
                        "action": action, "username": f"long_{label}_{action}", "full_name": name,
                        "password": NEW_PASSWORD, "password_confirm": NEW_PASSWORD, **extra,
                    })
                    self.assertEqual(self.shown(response)[0][0], "error")
                    self.assertEqual(self.snapshot(), before)

    def test_names_of_exactly_the_user_model_limit_are_accepted(self):
        name = "a" * 150 + " " + "b" * 49  # 200 characters: first 150, last 49
        response = self.act(
            "student_create", username="edge", full_name=name,
            password=NEW_PASSWORD, password_confirm=NEW_PASSWORD,
        )
        self.assertShown(response, "success", "Created student account edge")

    # A concurrent request can take the name between the check and the save.

    def test_a_unique_name_lost_to_a_race_is_a_message_not_a_500(self):
        from unittest.mock import patch

        from django.db import IntegrityError

        before = self.snapshot()
        with patch.object(School, "save", side_effect=IntegrityError):
            response = self.school_post(action="create", name="Raced School")
            self.assertShown(response, "error", "There is already a school called Raced School")
            response = self.school_post(action="rename", school_id=self.beta.id, name="Raced Again")
            self.assertShown(response, "error", "There is already a school called Raced Again")
        with patch.object(Course, "save", side_effect=IntegrityError):
            response = self.act("course_create", name="Raced Course")
            self.assertShown(response, "error", "There is already a course called Raced Course")
            response = self.act("course_rename", course_id=self.biology.id, name="Raced Again")
            self.assertShown(response, "error", "There is already a course called Raced Again")
        self.assertEqual(self.snapshot(), before)
        # The connection is still usable afterwards.
        response = self.school_post(action="create", name="After")
        self.assertShown(response, "success", "Created school After")


# ── Teachers work at schools ─────────────────────────────────────────────────

class TeacherSchoolTests(SchoolManagementCase):
    def setUp(self):
        super().setUp()
        # Works only at Beta; nothing ties this teacher to Alpha.
        self.zed = self.make_teacher("zed", display_name="Zed Outsider")
        self.make_section(self.make_course(self.beta, "Art"), self.zed)
        self.zed_id = self.zed.teacherprofile.id

    def test_a_school_admin_sees_only_their_schools_teachers_anywhere_on_the_page(self):
        self.login(self.alpha_admin)
        response = self.client.get(self.alpha_url)
        self.assertEqual({t.user.username for t in response.context["teachers"]}, {"ms_a", "mr_b"})
        self.assertContains(response, "Ms. A")
        self.assertContains(response, "Mr. B")
        self.assertNotContains(response, "Zed Outsider")
        self.assertNotContains(response, "zed")
        self.assertEqual(response.context["outside_teachers"], [])
        # Every teacher option on the page is one of this school's teachers.
        ids = {t.id for t in response.context["teachers"]}
        option_ids = {int(v) for v in re.findall(r'<option value="(\d+)"', response.content.decode())}
        self.assertTrue(option_ids <= ids, option_ids - ids)

    def test_the_district_admin_can_pick_an_outside_teacher_only_to_add_them(self):
        self.login(self.district)
        response = self.client.get(self.alpha_url)
        self.assertEqual([t.id for t in response.context["outside_teachers"]], [self.zed_id])
        self.assertEqual({t.user.username for t in response.context["teachers"]}, {"ms_a", "mr_b"})

    def test_a_teacher_outside_the_school_cannot_be_given_a_section(self):
        course_id = self.biology.id
        section_id = self.b_algebra.id
        for who in (self.alpha_admin, self.district):
            self.client.logout()
            self.login(who)
            for action, data in (
                ("section_add", {"course_id": course_id}),
                ("section_teacher", {"section_id": section_id}),
            ):
                with self.subTest(who=who.username, action=action):
                    before = self.snapshot()
                    response = self.act(action, teacher_id=self.zed_id, **data)
                    self.assertShown(response, "error", "does not work at this school")
                    self.assertEqual(self.snapshot(), before)

    def test_the_district_admin_adds_a_teacher_then_a_section_works(self):
        self.login(self.district)
        response = self.act("teacher_add", teacher_id=self.zed_id)
        self.assertShown(response, "success", "Zed Outsider now works at Alpha School")
        self.assertIn(self.alpha, self.zed.teacherprofile.schools.all())
        self.assertIn(self.beta, self.zed.teacherprofile.schools.all())
        response = self.act("section_add", course_id=self.biology.id, teacher_id=self.zed_id)
        self.assertShown(response, "success", "section of Biology")

    def test_adding_a_teacher_twice_or_an_unknown_one_is_an_error(self):
        self.login(self.district)
        for teacher_id, fragment in (
            (self.ms_a.teacherprofile.id, "already works at"),
            ("999999", "not found"),
            (HUGE_ID, "not found"),
            ("abc", "not found"),
        ):
            with self.subTest(teacher_id=teacher_id):
                before = self.snapshot()
                response = self.act("teacher_add", teacher_id=teacher_id)
                self.assertShown(response, "error", fragment)
                self.assertEqual(self.snapshot(), before)

    def test_the_district_admin_removes_a_teacher_with_no_section_there(self):
        self.login(self.district)
        self.act("teacher_add", teacher_id=self.zed_id)
        response = self.act("teacher_remove", teacher_id=self.zed_id)
        self.assertShown(response, "success", "no longer works at Alpha School")
        self.assertEqual(list(self.zed.teacherprofile.schools.all()), [self.beta])

    def test_removal_is_refused_while_the_teacher_has_a_section_there(self):
        self.login(self.district)
        before = self.snapshot()
        response = self.act("teacher_remove", teacher_id=self.ms_a.teacherprofile.id)
        self.assertShown(response, "error", "still has 1 section at Alpha School")
        self.assertShown(response, "error", "Delete or reassign")
        self.assertEqual(self.snapshot(), before)

    def test_removing_a_teacher_who_does_not_work_there_is_an_error(self):
        self.login(self.district)
        before = self.snapshot()
        response = self.act("teacher_remove", teacher_id=self.zed_id)
        self.assertShown(response, "error", "does not work at this school")
        self.assertEqual(self.snapshot(), before)

    def test_a_school_admin_cannot_add_or_remove_teachers_even_by_crafting_a_post(self):
        self.login(self.alpha_admin)
        before = self.snapshot()
        for action, teacher_id in (("teacher_add", self.zed_id), ("teacher_remove", self.mr_b.teacherprofile.id)):
            with self.subTest(action=action):
                response = self.act(action, teacher_id=teacher_id)
                self.assertShown(response, "error", "Only the district admin")
                self.assertEqual(self.snapshot(), before)

    def test_only_the_district_admin_gets_the_add_and_remove_controls(self):
        self.login(self.alpha_admin)
        html = self.client.get(self.alpha_url).content.decode()
        self.assertNotIn('value="teacher_add"', html)
        self.assertNotIn('value="teacher_remove"', html)
        self.client.logout()
        self.login(self.district)
        html = self.client.get(self.alpha_url).content.decode()
        self.assertIn('value="teacher_add"', html)
        self.assertIn('value="teacher_remove"', html)

    def test_a_teacher_at_two_schools_appears_on_both_pages_and_can_teach_in_each(self):
        self.assertEqual(set(self.ms_a.teacherprofile.schools.all()), {self.alpha, self.beta})
        art = self.make_course(self.beta, "Music")
        for school, admin in ((self.alpha, self.alpha_admin), (self.beta, self.beta_admin)):
            self.client.logout()
            self.login(admin)
            url = reverse("manage_school", args=[school.id])
            response = self.client.get(url)
            self.assertIn("ms_a", {t.user.username for t in response.context["teachers"]})
        response = self.post(
            reverse("manage_school", args=[self.beta.id]),
            {"action": "section_add", "course_id": art.id, "teacher_id": self.ms_a.teacherprofile.id},
        )
        self.assertShown(response, "success", "section of Music")
        self.assertEqual(Section.objects.filter(teacher=self.ms_a.teacherprofile).count(), 3)

    def test_section_clean_requires_the_teacher_to_work_at_the_courses_school(self):
        with self.assertRaises(ValidationError):
            Section(course=self.biology, teacher=self.zed.teacherprofile).clean()
        Section(course=self.biology, teacher=self.ms_a.teacherprofile).clean()

    def test_the_dashboard_lists_each_teachers_schools(self):
        self.login(self.district)
        response = self.client.get(reverse("dashboard"))
        self.assertContains(response, "Alpha School, Beta School")

    def test_import_refuses_a_teacher_who_does_not_work_at_the_school(self):
        # A section made behind the views' back, as old data could have.
        Section.objects.create(course=self.biology, teacher=self.zed.teacherprofile)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "students.csv")
            with open(path, "w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow(["username", "password", "school", "course", "teacher"])
                writer.writerow(["newbie", PASSWORD, "Alpha School", "Biology", "zed"])
            with self.assertRaises(CommandError) as ctx:
                call_command("import_students", path, stdout=StringIO())
        self.assertIn("does not work at 'Alpha School'", str(ctx.exception))
        self.assertFalse(get_user_model().objects.filter(username="newbie").exists())
