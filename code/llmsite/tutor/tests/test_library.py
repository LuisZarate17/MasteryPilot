"""Course baseline libraries and section libraries.

Uses the shared world of test_schools_sections: Alpha School has Algebra 1
(Ms. A's section and Ms. C's) and Biology (Mr. B's); Beta School has its own
Algebra 1 (Mr. D's). Every test runs against a temporary CURRICULUM_ROOT with
the search rebuild stubbed (see base.LibraryTestCase).
"""

import hashlib
import os
from types import SimpleNamespace
from unittest import mock

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.urls import reverse

from .. import library
from ..models import BaselineExclusion, Course, CurriculumFile, Section
from ..utils import (
    can_manage_baseline, can_manage_section_files, can_open_section_library,
    can_toggle_exclusions, can_view_file,
)
from .base import LibraryTestCase
from .test_schools_sections import SchoolsWorldMixin


class LibraryWorld(SchoolsWorldMixin, LibraryTestCase):
    def setUp(self):
        super().setUp()
        self.build_world()
        self.da = self.make_admin("lib_da")
        self.boss = self.make_school_admin("lib_boss", self.alpha)
        self.beta_boss = self.make_school_admin("lib_beta_boss", self.beta)
        self.course_url = reverse("course_library", args=[self.algebra.id])
        self.section_url = reverse("section_library", args=[self.a_algebra.id])

    def make_file(self, course, section, name, content, user=None):
        saved, error, _ = library.store_upload(
            self.upload_file(name, content), course=course, section=section,
            user=user or self.boss, replace=False,
        )
        self.assertIsNone(error)
        return saved

    def path_of(self, course, section, name):
        school = str(course.school_id)
        if section is None:
            return os.path.join(self.root, school, str(course.id), "baseline", name)
        return os.path.join(self.root, school, str(course.id), "sections", str(section.id), name)

    def read(self, path):
        with open(path, "rb") as handle:
            return handle.read()

    def as_user(self, user):
        self.client.force_login(user)
        return user


class PermissionHelperTests(LibraryWorld):
    def test_helpers_match_the_agreed_matrix(self):
        sec = self.a_algebra
        for user, baseline, manage, toggle in [
            (self.da, True, True, False),
            (self.boss, True, True, True),
            (self.beta_boss, False, False, False),
            (self.ms_a, False, True, True),
            (self.ms_c, False, False, False),
            (self.mr_b, False, False, False),
            (self.ada, False, False, False),
        ]:
            with self.subTest(user=user.username):
                self.assertEqual(can_manage_baseline(user, self.algebra), baseline)
                self.assertEqual(can_manage_section_files(user, sec), manage)
                self.assertEqual(can_toggle_exclusions(user, sec), toggle)
                self.assertEqual(can_open_section_library(user, sec), manage or toggle)

    def test_a_district_admin_who_is_also_the_teacher_may_toggle(self):
        teacher_admin = self.make_admin("lib_teacher_admin")
        from ..models import TeacherProfile
        profile = TeacherProfile.objects.create(user=teacher_admin)
        section = self.make_section(self.biology, profile)

        self.assertTrue(can_toggle_exclusions(teacher_admin, section))
        self.assertFalse(can_toggle_exclusions(teacher_admin, self.a_algebra))

    def test_can_view_file(self):
        baseline = self.make_file(self.algebra, None, "ch1.txt", b"one")
        own = self.make_file(self.algebra, self.a_algebra, "notes.txt", b"notes")
        for user, sees_baseline, sees_own in [
            (self.da, True, True),
            (self.boss, True, True),
            (self.beta_boss, False, False),
            (self.ms_a, True, True),
            (self.ms_c, True, False),
            (self.mr_b, False, False),
            (self.ada, False, False),
        ]:
            with self.subTest(user=user.username):
                self.assertEqual(can_view_file(user, baseline), sees_baseline)
                self.assertEqual(can_view_file(user, own), sees_own)


class CoursePageAccessTests(LibraryWorld):
    allowed = ("da", "boss")
    refused = ("beta_boss", "ms_a", "ms_c", "mr_b", "ada")

    def test_the_page_is_for_the_district_admin_and_the_schools_admin_only(self):
        for name in self.allowed:
            with self.subTest(user=name):
                self.as_user(getattr(self, name))
                self.assertEqual(self.client.get(self.course_url).status_code, 200)
        for name in self.refused:
            with self.subTest(user=name):
                self.as_user(getattr(self, name))
                self.assertEqual(self.client.get(self.course_url).status_code, 404)

    def test_upload_is_allowed_to_the_same_people_and_changes_nothing_for_the_rest(self):
        for name in self.refused:
            with self.subTest(user=name):
                self.as_user(getattr(self, name))
                response = self.post_upload(self.course_url, f"{name}.txt", name.encode())
                self.assertEqual(response.status_code, 404)
        self.assertFalse(CurriculumFile.objects.exists())
        self.assertEqual(self.folder_listing(), [])
        self.rebuild.assert_not_called()

        for name in self.allowed:
            with self.subTest(user=name):
                self.as_user(getattr(self, name))
                response = self.post_upload(self.course_url, f"{name}.txt", name.encode())
                self.assertEqual(response.status_code, 302)
        self.assertEqual(
            set(CurriculumFile.objects.values_list("name", flat=True)), {"da.txt", "boss.txt"},
        )

    def test_delete_is_allowed_to_the_same_people_and_changes_nothing_for_the_rest(self):
        saved = self.make_file(self.algebra, None, "ch1.txt", b"one")
        path = self.path_of(self.algebra, None, "ch1.txt")
        for name in self.refused:
            with self.subTest(user=name):
                self.as_user(getattr(self, name))
                response = self.client.post(
                    self.course_url, {"action": "delete", "file_id": saved.id, "confirm": "1"},
                )
                self.assertEqual(response.status_code, 404)
                self.assertTrue(CurriculumFile.objects.filter(pk=saved.pk).exists())
                self.assertTrue(os.path.exists(path))

        self.as_user(self.da)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                self.course_url, {"action": "delete", "file_id": saved.id, "confirm": "1"},
            )
        self.assertFalse(CurriculumFile.objects.exists())

    def test_anonymous_requests_go_to_login(self):
        saved = self.make_file(self.algebra, None, "ch1.txt", b"one")
        for url in (
            self.course_url, self.section_url, reverse("library_file", args=[saved.id]),
        ):
            for method in ("get", "post"):
                if method == "post" and "file" in url:
                    continue
                with self.subTest(url=url, method=method):
                    response = getattr(self.client, method)(url)
                    self.assertEqual(response.status_code, 302)
                    self.assertTrue(response["Location"].startswith("/login/"))

    def test_an_unknown_or_oversized_id_is_a_404(self):
        self.as_user(self.da)
        for url in (
            reverse("course_library", args=[10**9]),
            f"/library/course/{2**70}/",
            reverse("section_library", args=[10**9]),
            f"/library/section/{2**70}/",
            reverse("library_file", args=[10**9]),
            f"/library/file/{2**70}/",
        ):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 404)

    def test_the_page_lists_baseline_files_and_sections(self):
        self.make_file(self.algebra, None, "ch1.txt", b"one", user=self.boss)
        self.as_user(self.da)

        response = self.client.get(self.course_url)

        self.assertContains(response, "ch1.txt")
        self.assertContains(response, "Algebra 1")
        self.assertContains(response, "Alpha School")
        self.assertContains(response, 'accept=".txt,.md,.json,.pdf,.docx"')
        self.assertContains(response, 'name="replace"')
        self.assertContains(response, reverse("section_library", args=[self.a_algebra.id]))
        self.assertContains(response, reverse("section_library", args=[self.c_algebra.id]))
        self.assertNotContains(response, reverse("section_library", args=[self.b_biology.id]))

    def test_file_names_are_escaped(self):
        # A name that survives get_valid_filename cannot hold markup, but a row
        # can be created any way at all; the template must not trust it.
        CurriculumFile.objects.create(
            course=self.algebra, name="<script>alert(1)</script>.txt", sha256="0" * 64, size=1,
        )
        self.as_user(self.da)

        response = self.client.get(self.course_url)

        self.assertNotContains(response, "<script>alert(1)</script>")
        self.assertContains(response, "&lt;script&gt;")


class SectionPageAccessTests(LibraryWorld):
    allowed = ("da", "boss", "ms_a")
    refused = ("beta_boss", "ms_c", "mr_b", "mr_d", "ada")

    def test_the_page_is_for_the_sections_teacher_and_the_admins(self):
        for name in self.allowed:
            with self.subTest(user=name):
                self.as_user(getattr(self, name))
                self.assertEqual(self.client.get(self.section_url).status_code, 200)
        for name in self.refused:
            with self.subTest(user=name):
                self.as_user(getattr(self, name))
                self.assertEqual(self.client.get(self.section_url).status_code, 404)

    def test_upload_and_delete_follow_the_same_rule(self):
        own = self.make_file(self.algebra, self.a_algebra, "notes.txt", b"notes")
        for name in self.refused:
            with self.subTest(user=name):
                self.as_user(getattr(self, name))
                self.assertEqual(
                    self.post_upload(self.section_url, f"{name}.txt", name.encode()).status_code, 404,
                )
                self.assertEqual(
                    self.client.post(
                        self.section_url, {"action": "delete", "file_id": own.id, "confirm": "1"},
                    ).status_code,
                    404,
                )
        self.assertEqual(list(CurriculumFile.objects.all()), [own])

        for name in self.allowed:
            with self.subTest(user=name):
                self.as_user(getattr(self, name))
                self.assertEqual(
                    self.post_upload(self.section_url, f"{name}.txt", name.encode()).status_code, 302,
                )
        self.assertEqual(
            set(CurriculumFile.objects.values_list("name", flat=True)),
            {"notes.txt", "da.txt", "boss.txt", "ms_a.txt"},
        )

    def test_the_teacher_deletes_their_own_sections_file(self):
        own = self.make_file(self.algebra, self.a_algebra, "notes.txt", b"notes", user=self.ms_a)
        self.as_user(self.ms_a)

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.section_url, {"action": "delete", "file_id": own.id, "confirm": "1"})

        self.assertFalse(CurriculumFile.objects.exists())
        self.assertFalse(os.path.exists(self.path_of(self.algebra, self.a_algebra, "notes.txt")))

    def test_a_teacher_cannot_delete_a_baseline_file_through_their_section(self):
        baseline = self.make_file(self.algebra, None, "ch1.txt", b"one")
        self.as_user(self.ms_a)

        response = self.client.post(
            self.section_url, {"action": "delete", "file_id": baseline.id, "confirm": "1"},
        )

        self.assertEqual([level for level, _ in self.shown(response)], ["error"])
        self.assertTrue(CurriculumFile.objects.filter(pk=baseline.pk).exists())

    def test_a_section_cannot_delete_another_sections_file_by_id(self):
        theirs = self.make_file(self.algebra, self.c_algebra, "theirs.txt", b"theirs", user=self.ms_c)
        self.as_user(self.ms_a)

        self.client.post(self.section_url, {"action": "delete", "file_id": theirs.id, "confirm": "1"})

        self.assertTrue(CurriculumFile.objects.filter(pk=theirs.pk).exists())

    def test_the_page_shows_state_and_a_toggle_to_those_who_may(self):
        on = self.make_file(self.algebra, None, "on.txt", b"on")
        off = self.make_file(self.algebra, None, "off.txt", b"off")
        BaselineExclusion.objects.create(section=self.a_algebra, file=off)
        self.make_file(self.algebra, self.a_algebra, "notes.txt", b"notes")
        self.as_user(self.ms_a)

        response = self.client.get(self.section_url)

        self.assertEqual(
            [(f.name, is_on) for f, is_on in response.context["baseline"]],
            [("off.txt", False), ("on.txt", True)],
        )
        self.assertContains(response, "notes.txt")
        self.assertContains(response, 'value="exclude"')
        self.assertContains(response, 'value="include"')
        self.assertContains(response, 'name="replace"')

    def test_the_district_admin_sees_no_toggle(self):
        self.make_file(self.algebra, None, "on.txt", b"on")
        self.as_user(self.da)

        response = self.client.get(self.section_url)

        self.assertContains(response, "on.txt")
        self.assertNotContains(response, 'value="exclude"')
        self.assertNotContains(response, 'value="include"')
        self.assertContains(response, 'name="replace"')  # but may add files

    def test_the_link_to_the_baseline_is_for_those_who_manage_it(self):
        baseline_link = f'href="{self.course_url}"'
        self.as_user(self.ms_a)
        self.assertNotContains(self.client.get(self.section_url), baseline_link)
        self.as_user(self.boss)
        self.assertContains(self.client.get(self.section_url), baseline_link)


class FileViewTests(LibraryWorld):
    def body(self, response):
        return b"".join(response.streaming_content)

    def test_who_may_read_a_baseline_file(self):
        saved = self.make_file(self.algebra, None, "ch1.txt", b"chapter one")
        url = reverse("library_file", args=[saved.id])
        for user, status in [
            (self.da, 200), (self.boss, 200), (self.ms_a, 200), (self.ms_c, 200),
            (self.beta_boss, 404), (self.mr_b, 404), (self.mr_d, 404), (self.ada, 404),
        ]:
            with self.subTest(user=user.username):
                self.as_user(user)
                response = self.client.get(url)
                self.assertEqual(response.status_code, status)
                if status == 200:
                    self.assertEqual(self.body(response), b"chapter one")

    def test_who_may_read_a_section_file(self):
        saved = self.make_file(self.algebra, self.a_algebra, "notes.txt", b"my notes")
        url = reverse("library_file", args=[saved.id])
        for user, status in [
            (self.da, 200), (self.boss, 200), (self.ms_a, 200),
            (self.ms_c, 404), (self.beta_boss, 404), (self.mr_b, 404), (self.ada, 404),
        ]:
            with self.subTest(user=user.username):
                self.as_user(user)
                self.assertEqual(self.client.get(url).status_code, status)

    def test_a_row_whose_file_is_missing_is_a_404(self):
        saved = self.make_file(self.algebra, None, "ch1.txt", b"one")
        os.remove(self.path_of(self.algebra, None, "ch1.txt"))
        self.as_user(self.da)

        self.assertEqual(self.client.get(reverse("library_file", args=[saved.id])).status_code, 404)

    def test_reading_is_get_only(self):
        saved = self.make_file(self.algebra, None, "ch1.txt", b"one")
        self.as_user(self.da)

        self.assertEqual(self.client.post(reverse("library_file", args=[saved.id])).status_code, 405)

    def test_the_file_is_shown_inline_under_its_own_name(self):
        saved = self.make_file(self.algebra, None, "ch1.txt", b"one")
        self.as_user(self.da)

        response = self.client.get(reverse("library_file", args=[saved.id]))

        self.assertTrue(response["Content-Disposition"].startswith("inline"))
        self.assertIn("ch1.txt", response["Content-Disposition"])
        response.close()


class StorageTests(LibraryWorld):
    def test_files_land_at_id_based_paths(self):
        self.as_user(self.boss)
        self.post_upload(self.course_url, "ch1.txt", b"one")
        self.post_upload(self.section_url, "notes.txt", b"notes")

        baseline = self.path_of(self.algebra, None, "ch1.txt")
        section = self.path_of(self.algebra, self.a_algebra, "notes.txt")
        self.assertEqual(self.read(baseline), b"one")
        self.assertEqual(self.read(section), b"notes")
        self.assertEqual(
            self.folder_listing(),
            sorted([os.path.relpath(baseline, self.root), os.path.relpath(section, self.root)]),
        )
        self.assertIn(os.path.join(str(self.alpha.id), str(self.algebra.id), "baseline"), baseline)
        self.assertIn(os.path.join("sections", str(self.a_algebra.id)), section)

    def test_the_row_records_what_was_stored(self):
        self.as_user(self.boss)
        self.post_upload(self.course_url, "ch1.txt", b"one")

        saved = CurriculumFile.objects.get()

        self.assertEqual(saved.course, self.algebra)
        self.assertIsNone(saved.section)
        self.assertTrue(saved.is_baseline)
        self.assertEqual(saved.name, "ch1.txt")
        self.assertEqual(saved.size, 3)
        self.assertEqual(saved.sha256, hashlib.sha256(b"one").hexdigest())
        self.assertEqual(saved.uploaded_by, self.boss)
        self.assertEqual(saved.path(), self.path_of(self.algebra, None, "ch1.txt"))

    def test_the_same_name_is_fine_in_different_folders(self):
        self.as_user(self.boss)
        self.post_upload(self.course_url, "notes.txt", b"baseline notes")
        self.post_upload(self.section_url, "notes.txt", b"section notes")
        self.post_upload(reverse("section_library", args=[self.c_algebra.id]), "notes.txt", b"c notes")
        self.post_upload(reverse("course_library", args=[self.biology.id]), "notes.txt", b"bio notes")

        self.assertEqual(CurriculumFile.objects.filter(name="notes.txt").count(), 4)
        self.assertEqual(len(self.folder_listing()), 4)

    def test_the_same_bytes_are_fine_in_a_different_course(self):
        self.as_user(self.boss)
        self.post_upload(self.course_url, "ch1.txt", b"same bytes")
        response = self.post_upload(
            reverse("course_library", args=[self.biology.id]), "ch1.txt", b"same bytes",
        )

        self.assertEqual([level for level, _ in self.shown(response)], ["success"])
        self.assertEqual(CurriculumFile.objects.count(), 2)

    def test_unsafe_names_are_neutralised_into_the_folder(self):
        saved, error, _ = library.store_upload(
            SimpleNamespace(
                name="../../evil.txt", size=1, content_type="text/plain", chunks=lambda: [b"x"],
            ),
            course=self.algebra, section=None, user=self.boss, replace=False,
        )

        self.assertIsNone(error)
        self.assertEqual(saved.name, "evil.txt")
        self.assertEqual(self.folder_listing(), [os.path.relpath(saved.path(), self.root)])

    def test_unusable_names_are_refused(self):
        for name in ("..", ".", "", "x" * 300 + ".txt"):
            with self.subTest(name=name[:20]):
                saved, error, replaced = library.store_upload(
                    SimpleNamespace(name=name, size=1, content_type="text/plain", chunks=lambda: [b"x"]),
                    course=self.algebra, section=None, user=self.boss, replace=False,
                )
                self.assertIsNone(saved)
                self.assertIn("not allowed", error)
        self.assertFalse(CurriculumFile.objects.exists())
        self.assertEqual(self.folder_listing(), [])

    def test_a_file_over_the_size_limit_is_refused(self):
        self.as_user(self.boss)

        with mock.patch.object(library, "MAX_UPLOAD_SIZE", 5):
            response = self.post_upload(self.course_url, "big.txt", b"123456")

        self.assertEqual(self.shown(response), [("error", "That file is too large. The limit is 100 MB.")])
        self.assertFalse(CurriculumFile.objects.exists())
        self.assertEqual(self.folder_listing(), [])
        self.rebuild.assert_not_called()

    def test_no_file_chosen_is_an_error(self):
        self.as_user(self.boss)

        response = self.client.post(self.course_url, {"action": "upload"})

        self.assertEqual(self.shown(response), [("error", "Choose a file to upload.")])

    def test_an_unknown_action_is_reported_and_changes_nothing(self):
        self.as_user(self.boss)

        response = self.client.post(self.course_url, {"action": "explode"})

        self.assertEqual(self.shown(response), [("error", "Unknown action.")])
        response = self.client.post(self.section_url, {})
        self.assertEqual(self.shown(response), [("error", "Unknown action.")])

    def test_a_failed_move_rolls_the_row_back_and_leaves_no_temp_file(self):
        self.as_user(self.boss)

        with mock.patch.object(library.os, "replace", side_effect=PermissionError("locked")):
            response = self.post_upload(self.course_url, "ch1.txt", b"one")

        self.assertEqual([level for level, _ in self.shown(response)], ["error"])
        self.assertFalse(CurriculumFile.objects.exists())
        self.assertEqual(self.folder_listing(), [])
        self.rebuild.assert_not_called()


class ReplaceTests(LibraryWorld):
    def test_the_same_name_is_refused_without_the_checkbox(self):
        self.make_file(self.algebra, None, "ch1.txt", b"one")
        self.as_user(self.boss)

        response = self.post_upload(self.course_url, "ch1.txt", b"two")

        self.assertEqual(
            self.shown(response),
            [("error", "A file named ch1.txt already exists here. Tick “Replace” to overwrite it.")],
        )
        self.assertEqual(self.read(self.path_of(self.algebra, None, "ch1.txt")), b"one")
        self.assertEqual(CurriculumFile.objects.get().size, 3)
        self.assertEqual(self.folder_listing(), [os.path.relpath(self.path_of(self.algebra, None, "ch1.txt"), self.root)])
        self.rebuild.assert_not_called()

    def test_the_checkbox_replaces_and_updates_the_row(self):
        original = self.make_file(self.algebra, None, "ch1.txt", b"one", user=self.boss)
        before = original.uploaded_at
        self.as_user(self.da)

        response = self.post_upload(self.course_url, "ch1.txt", b"second version", replace=True)

        self.assertEqual(self.shown(response), [("success", "Replaced ch1.txt.")])
        saved = CurriculumFile.objects.get()
        self.assertEqual(saved.pk, original.pk)
        self.assertEqual(self.read(saved.path()), b"second version")
        self.assertEqual(saved.size, len(b"second version"))
        self.assertNotEqual(saved.sha256, original.sha256)
        self.assertEqual(saved.uploaded_by, self.da)
        self.assertGreater(saved.uploaded_at, before)
        self.assertEqual(self.folder_listing(), [os.path.relpath(saved.path(), self.root)])
        self.assertEqual(self.invalidations, [self.algebra.id])

    def test_replace_on_a_new_name_is_just_an_upload(self):
        self.as_user(self.boss)

        response = self.post_upload(self.course_url, "ch1.txt", b"one", replace=True)

        self.assertEqual(self.shown(response), [("success", "Uploaded ch1.txt.")])

    def test_the_teacher_replaces_their_own_sections_file(self):
        self.make_file(self.algebra, self.a_algebra, "notes.txt", b"v1", user=self.ms_a)
        self.as_user(self.ms_a)

        response = self.post_upload(self.section_url, "notes.txt", b"version two", replace=True)

        self.assertEqual(self.shown(response), [("success", "Replaced notes.txt.")])
        self.assertEqual(self.read(self.path_of(self.algebra, self.a_algebra, "notes.txt")), b"version two")
        self.assertEqual(CurriculumFile.objects.get().uploaded_by, self.ms_a)

    def test_another_teacher_cannot_replace_it(self):
        self.make_file(self.algebra, self.a_algebra, "notes.txt", b"v1", user=self.ms_a)
        self.as_user(self.ms_c)

        response = self.post_upload(self.section_url, "notes.txt", b"hijack", replace=True)

        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.read(self.path_of(self.algebra, self.a_algebra, "notes.txt")), b"v1")

    def test_a_teacher_cannot_replace_a_baseline_file_by_naming_it_in_their_section(self):
        self.make_file(self.algebra, None, "ch1.txt", b"one")
        self.as_user(self.ms_a)

        self.post_upload(self.section_url, "ch1.txt", b"hijack", replace=True)

        # The section's file is a separate one in its own folder; the baseline's is untouched.
        self.assertEqual(self.read(self.path_of(self.algebra, None, "ch1.txt")), b"one")
        self.assertEqual(self.read(self.path_of(self.algebra, self.a_algebra, "ch1.txt")), b"hijack")
        self.assertEqual(CurriculumFile.objects.get(section=None, name="ch1.txt").size, 3)

    def test_replacing_with_the_files_own_bytes_changes_nothing(self):
        original = self.make_file(self.algebra, None, "ch1.txt", b"one")
        self.as_user(self.da)

        response = self.post_upload(self.course_url, "ch1.txt", b"one", replace=True)

        self.assertEqual(self.shown(response), [("info", "ch1.txt is already identical; nothing changed.")])
        saved = CurriculumFile.objects.get()
        self.assertEqual(saved.uploaded_at, original.uploaded_at)
        self.assertEqual(saved.uploaded_by, self.boss)
        self.assertEqual(len(self.folder_listing()), 1)
        self.rebuild.assert_not_called()
        self.assertEqual(self.invalidations, [])

    def test_replacing_with_the_same_bytes_puts_back_a_file_missing_from_disk(self):
        saved = self.make_file(self.algebra, None, "ch1.txt", b"one")
        os.remove(saved.path())
        self.as_user(self.da)

        response = self.post_upload(self.course_url, "ch1.txt", b"one", replace=True)

        self.assertEqual(self.shown(response)[0], ("success", "Replaced ch1.txt."))
        self.assertEqual(CurriculumFile.objects.count(), 1)
        self.assertEqual(self.read(saved.path()), b"one")
        self.assertEqual(self.client.get(reverse("library_file", args=[saved.id])).status_code, 200)

    def test_a_name_differing_only_in_case_beyond_ascii_is_the_same_file(self):
        original = self.make_file(self.algebra, None, "Étude.txt", b"one")
        self.as_user(self.boss)

        refused = self.post_upload(self.course_url, "étude.txt", b"two")
        replaced = self.post_upload(self.course_url, "étude.txt", b"two", replace=True)

        self.assertEqual(
            self.shown(refused),
            [("error", "A file named Étude.txt already exists here. Tick “Replace” to overwrite it.")],
        )
        self.assertEqual(self.shown(replaced), [("success", "Replaced Étude.txt.")])
        saved = CurriculumFile.objects.get()
        self.assertEqual(saved.pk, original.pk)
        self.assertEqual(saved.name, "Étude.txt")
        self.assertEqual(self.read(saved.path()), b"two")
        self.assertEqual(len(self.folder_listing()), 1)

    def test_a_name_differing_only_in_case_is_the_same_file(self):
        self.make_file(self.algebra, None, "Ch1.txt", b"one")
        self.as_user(self.boss)

        refused = self.post_upload(self.course_url, "ch1.txt", b"two")
        replaced = self.post_upload(self.course_url, "ch1.txt", b"two", replace=True)

        self.assertEqual([level for level, _ in self.shown(refused)], ["error"])
        self.assertEqual(self.shown(replaced), [("success", "Replaced Ch1.txt.")])
        self.assertEqual(CurriculumFile.objects.count(), 1)
        self.assertEqual(len(self.folder_listing()), 1)


class DuplicateTests(LibraryWorld):
    def assert_refused(self, response, text):
        self.assertEqual(self.shown(response), [("error", text)])
        self.rebuild.assert_not_called()
        self.assertEqual(self.invalidations, [])

    def test_a_baseline_file_may_not_repeat_another_baseline_file(self):
        self.make_file(self.algebra, None, "ch1.txt", b"same")
        self.as_user(self.boss)

        response = self.post_upload(self.course_url, "ch1-copy.txt", b"same")

        self.assert_refused(
            response, "This file is identical to ch1.txt, already in the Algebra 1 baseline.",
        )
        self.assertEqual(CurriculumFile.objects.count(), 1)
        self.assertEqual(len(self.folder_listing()), 1)

    def test_a_section_file_may_not_repeat_a_baseline_file(self):
        self.make_file(self.algebra, None, "ch1.txt", b"same")
        self.as_user(self.ms_a)

        response = self.post_upload(self.section_url, "mine.txt", b"same")

        self.assert_refused(response, "This file is identical to ch1.txt in the Algebra 1 baseline.")
        self.assertEqual(CurriculumFile.objects.count(), 1)
        self.assertEqual(len(self.folder_listing()), 1)

    def test_a_section_file_may_not_repeat_another_file_of_the_section(self):
        self.make_file(self.algebra, self.a_algebra, "notes.txt", b"same")
        self.as_user(self.ms_a)

        response = self.post_upload(self.section_url, "again.txt", b"same")

        self.assert_refused(response, "This file is identical to notes.txt, already in this section.")
        self.assertEqual(CurriculumFile.objects.count(), 1)

    def test_a_section_file_may_repeat_another_sections_file(self):
        self.make_file(self.algebra, self.c_algebra, "theirs.txt", b"same", user=self.ms_c)
        self.as_user(self.ms_a)

        response = self.post_upload(self.section_url, "mine.txt", b"same")

        self.assertEqual([level for level, _ in self.shown(response)], ["success"])

    def test_a_baseline_file_may_repeat_a_section_file(self):
        self.make_file(self.algebra, self.a_algebra, "notes.txt", b"same", user=self.ms_a)
        self.as_user(self.boss)

        response = self.post_upload(self.course_url, "ch1.txt", b"same")

        self.assertEqual([level for level, _ in self.shown(response)], ["success"])

    def test_replacing_with_the_bytes_of_another_file_is_refused(self):
        self.make_file(self.algebra, None, "ch1.txt", b"one")
        self.make_file(self.algebra, None, "ch2.txt", b"two")
        self.as_user(self.boss)

        response = self.post_upload(self.course_url, "ch2.txt", b"one", replace=True)

        self.assert_refused(
            response, "This file is identical to ch1.txt, already in the Algebra 1 baseline.",
        )
        self.assertEqual(self.read(self.path_of(self.algebra, None, "ch2.txt")), b"two")

    def test_a_refused_upload_leaves_no_row_no_temp_file_and_no_rebuild(self):
        self.make_file(self.algebra, None, "ch1.txt", b"same")
        self.as_user(self.boss)

        self.post_upload(self.course_url, "ch1.txt", b"different")           # exists, no replace
        self.post_upload(self.course_url, "copy.txt", b"same")               # duplicate
        self.post_upload(self.course_url, "run.exe", b"MZ", "application/octet-stream")  # type

        self.assertEqual(CurriculumFile.objects.count(), 1)
        self.assertEqual(
            self.folder_listing(),
            [os.path.relpath(self.path_of(self.algebra, None, "ch1.txt"), self.root)],
        )
        self.rebuild.assert_not_called()


class ExclusionTests(LibraryWorld):
    def setUp(self):
        super().setUp()
        self.ch1 = self.make_file(self.algebra, None, "ch1.txt", b"one")
        self.own = self.make_file(self.algebra, self.a_algebra, "notes.txt", b"notes")
        self.other_course = self.make_file(self.biology, None, "cells.txt", b"cells")

    def toggle(self, action, file_id, user=None):
        if user is not None:
            self.as_user(user)
        return self.client.post(self.section_url, {"action": action, "file_id": file_id})

    def test_the_school_admin_and_the_teacher_switch_a_baseline_file_off_and_on(self):
        for user in (self.boss, self.ms_a):
            with self.subTest(user=user.username):
                response = self.toggle("exclude", self.ch1.id, user)
                self.assertEqual(self.shown(response), [("success", "ch1.txt is now off for this section.")])
                self.assertTrue(
                    BaselineExclusion.objects.filter(section=self.a_algebra, file=self.ch1).exists()
                )
                response = self.toggle("include", self.ch1.id)
                self.assertEqual(self.shown(response), [("success", "ch1.txt is now on for this section.")])
                self.assertFalse(BaselineExclusion.objects.exists())

    def test_it_is_per_section(self):
        self.toggle("exclude", self.ch1.id, self.ms_a)

        self.assertEqual(BaselineExclusion.objects.get().section, self.a_algebra)
        self.assertFalse(BaselineExclusion.objects.filter(section=self.c_algebra).exists())

    def test_the_district_admin_is_refused_and_nothing_changes(self):
        response = self.toggle("exclude", self.ch1.id, self.da)

        self.assertEqual([level for level, _ in self.shown(response)], ["error"])
        self.assertFalse(BaselineExclusion.objects.exists())
        BaselineExclusion.objects.create(section=self.a_algebra, file=self.ch1)
        self.toggle("include", self.ch1.id)
        self.assertEqual(BaselineExclusion.objects.count(), 1)

    def test_everyone_else_gets_a_404(self):
        for user in (self.ms_c, self.mr_b, self.beta_boss, self.ada):
            with self.subTest(user=user.username):
                self.assertEqual(self.toggle("exclude", self.ch1.id, user).status_code, 404)
        self.assertFalse(BaselineExclusion.objects.exists())

    def test_only_a_baseline_file_of_this_course_can_be_switched_off(self):
        self.as_user(self.ms_a)
        for file_id in (self.own.id, self.other_course.id, 10**9, "junk", 2**70):
            with self.subTest(file_id=file_id):
                response = self.toggle("exclude", file_id)
                self.assertEqual(self.shown(response), [("error", "That baseline file was not found.")])
        self.assertFalse(BaselineExclusion.objects.exists())

    def test_switching_off_twice_is_harmless(self):
        self.toggle("exclude", self.ch1.id, self.ms_a)
        response = self.toggle("exclude", self.ch1.id)

        self.assertEqual(BaselineExclusion.objects.count(), 1)
        self.assertEqual([level for level, _ in self.shown(response)], ["success"])

    def test_switching_on_what_is_already_on_is_harmless(self):
        response = self.toggle("include", self.ch1.id, self.ms_a)

        self.assertEqual([level for level, _ in self.shown(response)], ["success"])
        self.assertFalse(BaselineExclusion.objects.exists())

    def test_toggling_does_not_rebuild_the_index(self):
        self.rebuild.reset_mock()
        self.invalidations.clear()

        self.toggle("exclude", self.ch1.id, self.ms_a)
        self.toggle("include", self.ch1.id)

        self.rebuild.assert_not_called()
        self.assertEqual(self.invalidations, [])

    def test_the_database_allows_one_exclusion_per_section_and_file(self):
        BaselineExclusion.objects.create(section=self.a_algebra, file=self.ch1)

        with self.assertRaises(IntegrityError), transaction.atomic():
            BaselineExclusion.objects.create(section=self.a_algebra, file=self.ch1)
        BaselineExclusion.objects.create(section=self.c_algebra, file=self.ch1)

    def test_a_section_file_cannot_be_an_exclusion(self):
        exclusion = BaselineExclusion(section=self.a_algebra, file=self.own)

        with self.assertRaises(ValidationError):
            exclusion.clean()
        with self.assertRaises(ValidationError):
            exclusion.save()
        self.assertFalse(BaselineExclusion.objects.exists())

    def test_another_courses_file_cannot_be_an_exclusion(self):
        exclusion = BaselineExclusion(section=self.a_algebra, file=self.other_course)

        with self.assertRaises(ValidationError):
            exclusion.clean()
        with self.assertRaises(ValidationError):
            exclusion.save()
        self.assertFalse(BaselineExclusion.objects.exists())


class DeleteTests(LibraryWorld):
    def test_deleting_a_baseline_file_asks_first_and_counts_the_sections_that_switched_it_off(self):
        ch1 = self.make_file(self.algebra, None, "ch1.txt", b"one")
        BaselineExclusion.objects.create(section=self.a_algebra, file=ch1)
        BaselineExclusion.objects.create(section=self.c_algebra, file=ch1)
        self.as_user(self.boss)

        response = self.client.post(self.course_url, {"action": "delete", "file_id": ch1.id})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Delete ch1.txt?")
        self.assertContains(response, "2 sections had switched it off.")
        self.assertTrue(CurriculumFile.objects.exists())
        self.assertTrue(os.path.exists(ch1.path()))
        self.rebuild.assert_not_called()

    def test_one_section_reads_naturally(self):
        ch1 = self.make_file(self.algebra, None, "ch1.txt", b"one")
        BaselineExclusion.objects.create(section=self.a_algebra, file=ch1)
        self.as_user(self.boss)

        response = self.client.post(self.course_url, {"action": "delete", "file_id": ch1.id})

        self.assertContains(response, "1 section had switched it off.")

    def test_a_confirmed_delete_removes_the_row_the_exclusions_and_the_file(self):
        ch1 = self.make_file(self.algebra, None, "ch1.txt", b"one")
        keep = self.make_file(self.algebra, None, "ch2.txt", b"two")
        BaselineExclusion.objects.create(section=self.a_algebra, file=ch1)
        BaselineExclusion.objects.create(section=self.a_algebra, file=keep)
        path = ch1.path()
        self.as_user(self.boss)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                self.course_url, {"action": "delete", "file_id": ch1.id, "confirm": "1"},
            )

        self.assertEqual(self.shown(response), [("success", "Deleted ch1.txt.")])
        self.assertEqual(list(CurriculumFile.objects.all()), [keep])
        self.assertEqual(list(BaselineExclusion.objects.values_list("file_id", flat=True)), [keep.id])
        self.assertFalse(os.path.exists(path))
        self.assertTrue(os.path.exists(keep.path()))
        self.assertEqual(self.invalidations, [self.algebra.id])
        self.rebuild.assert_called_once_with(self.folder_of(self.algebra))

    def test_deleting_a_section_file_rebuilds_the_index(self):
        own = self.make_file(self.algebra, self.a_algebra, "notes.txt", b"notes")
        self.as_user(self.ms_a)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                self.section_url, {"action": "delete", "file_id": own.id, "confirm": "1"},
            )

        self.assertEqual(self.shown(response), [("success", "Deleted notes.txt.")])
        self.rebuild.assert_called_once_with(self.folder_of(self.algebra))

    def test_the_section_delete_also_asks_first(self):
        own = self.make_file(self.algebra, self.a_algebra, "notes.txt", b"notes")
        self.as_user(self.ms_a)

        response = self.client.post(self.section_url, {"action": "delete", "file_id": own.id})

        self.assertContains(response, "Delete notes.txt?")
        self.assertTrue(CurriculumFile.objects.exists())
        self.rebuild.assert_not_called()

    def test_deleting_a_file_that_is_not_there_changes_nothing(self):
        self.as_user(self.boss)

        response = self.client.post(
            self.course_url, {"action": "delete", "file_id": 10**9, "confirm": "1"},
        )

        self.assertEqual(self.shown(response), [("error", "That file was not found.")])
        self.rebuild.assert_not_called()

    def test_a_failed_rebuild_is_reported_not_raised(self):
        ch1 = self.make_file(self.algebra, None, "ch1.txt", b"one")
        self.rebuild.side_effect = RuntimeError("embedder would not load")
        self.as_user(self.boss)

        with self.assertLogs("tutor.library", level="WARNING"):
            response = self.client.post(
                self.course_url, {"action": "delete", "file_id": ch1.id, "confirm": "1"},
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual([level for level, _ in self.shown(response)], ["success", "warning"])
        self.assertIn("search index could not be updated", self.shown(response)[1][1])

    def test_the_file_stays_on_disk_until_the_delete_commits(self):
        ch1 = self.make_file(self.algebra, None, "ch1.txt", b"one")
        path = ch1.path()

        ch1.delete()
        self.assertTrue(os.path.exists(path))  # the test's transaction never commits

        gone = self.make_file(self.algebra, None, "ch2.txt", b"two")
        with self.captureOnCommitCallbacks(execute=True):
            gone.delete()
        self.assertFalse(os.path.exists(gone.path()))

    def test_a_file_already_gone_from_disk_does_not_break_the_delete(self):
        ch1 = self.make_file(self.algebra, None, "ch1.txt", b"one")
        os.remove(ch1.path())

        with self.captureOnCommitCallbacks(execute=True):
            ch1.delete()

        self.assertFalse(CurriculumFile.objects.exists())

    def test_nothing_outside_the_curriculum_root_is_ever_removed(self):
        outside = os.path.join(self.base, "outside.txt")
        with open(outside, "wb") as handle:
            handle.write(b"precious")
        # A row no upload could make: its name climbs out of the library folder
        # and out of the root. The folder is root/<school>/<course>/baseline.
        sneaky = CurriculumFile.objects.create(
            course=self.algebra, name="../../../../outside.txt", sha256="0" * 64, size=1,
        )
        self.assertEqual(os.path.realpath(sneaky.path()), os.path.realpath(outside))

        with self.captureOnCommitCallbacks(execute=True):
            sneaky.delete()

        self.assertTrue(os.path.exists(outside))

    def test_a_symlink_out_of_the_root_is_not_followed(self):
        outside = os.path.join(self.base, "outside.txt")
        with open(outside, "wb") as handle:
            handle.write(b"precious")
        ch1 = self.make_file(self.algebra, None, "ch1.txt", b"one")
        os.remove(ch1.path())
        try:
            os.symlink(outside, ch1.path())
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are not available here")

        with self.captureOnCommitCallbacks(execute=True):
            ch1.delete()

        self.assertTrue(os.path.exists(outside))

    def test_replacing_through_a_symlink_out_of_the_folder_is_refused(self):
        outside = os.path.join(self.base, "outside.txt")
        with open(outside, "wb") as handle:
            handle.write(b"precious")
        ch1 = self.make_file(self.algebra, None, "ch1.txt", b"one")
        os.remove(ch1.path())
        try:
            os.symlink(outside, ch1.path())
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are not available here")
        self.as_user(self.boss)

        response = self.post_upload(self.course_url, "ch1.txt", b"overwritten", replace=True)

        self.assertEqual(self.shown(response), [("error", "That file name is not allowed.")])
        self.assertEqual(self.read(outside), b"precious")
        self.assertEqual(CurriculumFile.objects.get().sha256, ch1.sha256)


class CascadeTests(LibraryWorld):
    def setUp(self):
        super().setUp()
        self.ch1 = self.make_file(self.algebra, None, "ch1.txt", b"one")
        self.notes = self.make_file(self.algebra, self.a_algebra, "notes.txt", b"notes")
        self.theirs = self.make_file(self.algebra, self.c_algebra, "theirs.txt", b"theirs")
        self.cells = self.make_file(self.biology, None, "cells.txt", b"cells")
        BaselineExclusion.objects.create(section=self.a_algebra, file=self.ch1)
        self.school_url = reverse("manage_school", args=[self.alpha.id])

    def test_deleting_a_course_deletes_its_files_rows_and_bytes(self):
        paths = [f.path() for f in (self.ch1, self.notes, self.theirs)]
        with self.captureOnCommitCallbacks(execute=True):
            self.algebra.delete()

        self.assertEqual(list(CurriculumFile.objects.all()), [self.cells])
        self.assertFalse(BaselineExclusion.objects.exists())
        for path in paths:
            self.assertFalse(os.path.exists(path))
        self.assertTrue(os.path.exists(self.cells.path()))

    def test_deleting_a_section_deletes_only_its_own_files(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.a_algebra.delete()

        self.assertEqual(
            set(CurriculumFile.objects.values_list("name", flat=True)),
            {"ch1.txt", "theirs.txt", "cells.txt"},
        )
        self.assertFalse(os.path.exists(self.notes.path()))
        self.assertTrue(os.path.exists(self.ch1.path()))
        # Its exclusions go with it; the baseline file stays.
        self.assertFalse(BaselineExclusion.objects.exists())

    def test_deleting_a_school_deletes_its_files(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.alpha.delete()

        self.assertFalse(CurriculumFile.objects.exists())
        self.assertEqual(self.folder_listing(), [])

    def test_the_course_delete_page_counts_the_files_and_deletes_nothing(self):
        self.as_user(self.boss)

        response = self.client.post(
            self.school_url, {"action": "course_delete", "course_id": self.algebra.id},
        )

        self.assertContains(response, "It also deletes 3 curriculum files.")
        self.assertEqual(CurriculumFile.objects.count(), 4)
        self.rebuild.assert_not_called()

    def test_the_section_delete_page_counts_the_files(self):
        self.as_user(self.boss)

        response = self.client.post(
            self.school_url, {"action": "section_delete", "section_id": self.a_algebra.id},
        )

        self.assertContains(response, "It also deletes 1 curriculum file.")

    def test_the_school_delete_page_counts_the_files(self):
        self.as_user(self.da)
        self.alpha.admins.all().delete()

        response = self.client.post(
            reverse("manage_schools"), {"action": "delete", "school_id": self.alpha.id},
        )

        self.assertContains(response, "It also deletes 4 curriculum files.")

    def test_a_confirmed_course_delete_removes_the_files_and_drops_the_index(self):
        self.as_user(self.boss)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                self.school_url,
                {"action": "course_delete", "course_id": self.algebra.id, "confirm": "1"},
            )

        self.assertEqual([level for level, _ in self.shown(response)], ["success"])
        self.assertEqual(list(CurriculumFile.objects.all()), [self.cells])
        self.assertEqual(
            self.folder_listing(), [os.path.relpath(self.cells.path(), self.root)],
        )
        self.assertEqual(self.dropped, [(self.algebra.id, self.index_dir)])
        self.assertEqual(self.invalidations, [])
        self.rebuild.assert_not_called()

    def test_a_confirmed_section_delete_refreshes_the_index(self):
        self.as_user(self.boss)

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                self.school_url,
                {"action": "section_delete", "section_id": self.a_algebra.id, "confirm": "1"},
            )

        self.rebuild.assert_called_once_with(self.folder_of(self.algebra))

    def test_a_failed_rebuild_after_a_section_delete_warns(self):
        self.rebuild.side_effect = RuntimeError("embedder would not load")
        self.as_user(self.boss)

        with self.assertLogs("tutor.library", level="WARNING"):
            response = self.client.post(
                self.school_url,
                {"action": "section_delete", "section_id": self.a_algebra.id, "confirm": "1"},
            )

        self.assertEqual([level for level, _ in self.shown(response)], ["success", "warning"])

    def test_deleting_a_course_with_no_files_leaves_the_index_alone(self):
        empty = self.make_course(self.alpha, "Chemistry")
        self.as_user(self.boss)

        self.client.post(
            self.school_url, {"action": "course_delete", "course_id": empty.id, "confirm": "1"},
        )

        self.rebuild.assert_not_called()


class ModelRuleTests(LibraryWorld):
    def test_a_section_file_takes_its_course_from_the_section(self):
        saved = CurriculumFile.objects.create(
            course=self.biology, section=self.a_algebra, name="x.txt", sha256="1" * 64, size=1,
        )

        self.assertEqual(saved.course, self.algebra)

    def test_clean_refuses_a_section_of_another_course(self):
        row = CurriculumFile(
            course=self.biology, section=self.a_algebra, name="x.txt", sha256="1" * 64, size=1,
        )

        with self.assertRaises(ValidationError):
            row.clean()

    def test_the_database_keeps_names_unique_per_folder(self):
        def make(course, section, name):
            return CurriculumFile.objects.create(
                course=course, section=section, name=name, sha256="1" * 64, size=1,
            )

        make(self.algebra, None, "a.txt")
        make(self.algebra, self.a_algebra, "a.txt")
        make(self.biology, None, "a.txt")
        with self.assertRaises(IntegrityError), transaction.atomic():
            make(self.algebra, None, "a.txt")
        with self.assertRaises(IntegrityError), transaction.atomic():
            make(self.algebra, self.a_algebra, "a.txt")

    def test_the_uploader_account_going_away_keeps_the_file(self):
        saved = self.make_file(self.algebra, None, "ch1.txt", b"one", user=self.boss)

        self.boss.delete()

        saved.refresh_from_db()
        self.assertIsNone(saved.uploaded_by)

    def test_the_admin_cannot_add_rows(self):
        from django.contrib import admin

        for model in (CurriculumFile, BaselineExclusion):
            with self.subTest(model=model.__name__):
                self.assertFalse(admin.site._registry[model].has_add_permission(None))


class DjangoAdminTests(LibraryWorld):
    def test_a_file_row_can_be_viewed_and_deleted_but_not_changed(self):
        saved = self.make_file(self.algebra, self.a_algebra, "notes.txt", b"notes")
        self.client.force_login(self.make_superuser("lib_super"))
        url = reverse("admin:tutor_curriculumfile_change", args=[saved.id])

        self.assertEqual(self.client.get(url).status_code, 200)
        response = self.client.post(url, {
            "course": self.biology.id, "section": "", "name": "renamed.txt",
            "sha256": saved.sha256, "size": saved.size,
        })

        self.assertEqual(response.status_code, 403)
        saved.refresh_from_db()
        self.assertEqual((saved.name, saved.course, saved.section), ("notes.txt", self.algebra, self.a_algebra))

    def test_deleting_a_file_row_in_the_admin_removes_its_bytes(self):
        saved = self.make_file(self.algebra, self.a_algebra, "notes.txt", b"notes")
        path = saved.path()
        self.client.force_login(self.make_superuser("lib_super"))

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("admin:tutor_curriculumfile_delete", args=[saved.id]), {"post": "yes"},
            )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(CurriculumFile.objects.exists())
        self.assertFalse(os.path.exists(path))

    def test_an_exclusion_cannot_be_changed_in_the_admin(self):
        from django.contrib import admin

        self.assertFalse(admin.site._registry[BaselineExclusion].has_change_permission(None))


class TeacherAccountDeleteTests(LibraryWorld):
    def delete_account(self, user):
        self.as_user(self.da)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(reverse("account_delete"), {"user_id": user.id})

    def test_deleting_a_teacher_removes_their_files_and_refreshes_the_index(self):
        mine = self.make_file(self.algebra, self.a_algebra, "notes.txt", b"notes", user=self.ms_a)
        other = self.make_file(self.algebra, None, "ch1.txt", b"one")
        path = mine.path()

        self.delete_account(self.ms_a)

        self.assertEqual(list(CurriculumFile.objects.values_list("pk", flat=True)), [other.pk])
        self.assertFalse(os.path.exists(path))
        self.assertTrue(os.path.exists(other.path()))
        self.assertEqual(self.invalidations, [self.algebra.id])
        self.rebuild.assert_called_once_with(self.folder_of(self.algebra))

    def test_a_failed_refresh_after_deleting_a_teacher_warns(self):
        self.make_file(self.algebra, self.a_algebra, "notes.txt", b"notes", user=self.ms_a)
        self.rebuild.side_effect = RuntimeError("embedder would not load")

        with self.assertLogs("tutor.library", level="WARNING"):
            response = self.delete_account(self.ms_a)

        self.assertEqual(response.status_code, 302)
        levels = [m.level_tag for m in response.wsgi_request._messages._queued_messages]
        self.assertEqual(levels, ["success", "warning"])

    def test_deleting_a_teacher_with_no_files_does_not_refresh_the_index(self):
        self.make_file(self.algebra, None, "ch1.txt", b"one")

        self.delete_account(self.ms_a)

        self.assertFalse(Section.objects.filter(pk=self.a_algebra.pk).exists())
        self.assertEqual(CurriculumFile.objects.count(), 1)
        self.rebuild.assert_not_called()
        self.assertEqual(self.invalidations, [])


class IndexRefreshTests(LibraryWorld):
    def test_an_upload_invalidates_and_rebuilds_for_the_curriculum_root(self):
        self.as_user(self.boss)

        self.post_upload(self.course_url, "ch1.txt", b"one")

        self.assertEqual(self.invalidations, [self.algebra.id])
        self.rebuild.assert_called_once_with(self.folder_of(self.algebra))

    def test_a_failed_rebuild_does_not_fail_the_upload_and_says_so(self):
        self.rebuild.side_effect = RuntimeError("embedder would not load")
        self.as_user(self.boss)

        with self.assertLogs("tutor.library", level="WARNING"):
            response = self.post_upload(self.course_url, "ch1.txt", b"one")

        self.assertEqual(response.status_code, 302)
        self.assertTrue(os.path.exists(self.path_of(self.algebra, None, "ch1.txt")))
        found = self.shown(response)
        self.assertEqual([level for level, _ in found], ["success", "warning"])
        self.assertEqual(found[0][1], "Uploaded ch1.txt.")
        self.assertIn("search index could not be updated", found[1][1])

    def test_a_good_rebuild_adds_no_warning(self):
        self.as_user(self.boss)

        response = self.post_upload(self.section_url, "notes.txt", b"notes")

        self.assertEqual([level for level, _ in self.shown(response)], ["success"])


class DashboardLibrariesTests(LibraryWorld):
    def link(self, name, obj):
        return f'href="{reverse(name, args=[obj.id])}"'

    def test_the_district_admin_sees_every_course_grouped_by_school(self):
        self.as_user(self.da)

        response = self.client.get(reverse("dashboard"))

        for course in (self.algebra, self.biology, self.beta_algebra):
            self.assertContains(response, self.link("course_library", course))
        self.assertEqual(
            [(school.name, [c.name for c in courses]) for school, courses in response.context["library_courses"]],
            [("Alpha School", ["Algebra 1", "Biology"]), ("Beta School", ["Algebra 1"])],
        )
        self.assertNotContains(response, "/library/section/")

    def test_a_school_admin_sees_only_their_schools_courses(self):
        self.as_user(self.boss)

        response = self.client.get(reverse("dashboard"))

        self.assertContains(response, self.link("course_library", self.algebra))
        self.assertContains(response, self.link("course_library", self.biology))
        self.assertNotContains(response, self.link("course_library", self.beta_algebra))
        self.assertNotContains(response, "/library/section/")

    def test_a_teacher_sees_only_their_own_sections(self):
        self.as_user(self.ms_a)

        response = self.client.get(reverse("dashboard"))

        self.assertContains(response, self.link("section_library", self.a_algebra))
        self.assertNotContains(response, self.link("section_library", self.c_algebra))
        self.assertNotContains(response, self.link("section_library", self.b_biology))
        self.assertNotContains(response, self.link("section_library", self.d_algebra))
        self.assertNotContains(response, "/library/course/")

    def test_the_old_upload_form_is_gone_from_the_dashboard(self):
        self.as_user(self.da)

        response = self.client.get(reverse("dashboard"))

        self.assertNotContains(response, 'type="file"')
        self.assertContains(response, "Libraries")

    def test_the_school_page_links_to_each_library(self):
        self.as_user(self.boss)

        response = self.client.get(reverse("manage_school", args=[self.alpha.id]))

        for course in (self.algebra, self.biology):
            self.assertContains(response, self.link("course_library", course))
        for section in (self.a_algebra, self.b_biology, self.c_algebra):
            self.assertContains(response, self.link("section_library", section))


class UrlsTests(LibraryWorld):
    def test_the_old_shared_library_urls_are_gone(self):
        from django.urls import NoReverseMatch

        for name in ("upload_curriculum", "curriculum_delete", "curriculum_view"):
            with self.subTest(name=name), self.assertRaises(NoReverseMatch):
                reverse(name, args=["x.txt"] if name == "curriculum_view" else [])

    def test_every_course_and_section_has_a_page(self):
        self.as_user(self.da)
        for course in Course.objects.all():
            self.assertEqual(self.client.get(reverse("course_library", args=[course.id])).status_code, 200)
        for section in Section.objects.all():
            self.assertEqual(self.client.get(reverse("section_library", args=[section.id])).status_code, 200)
