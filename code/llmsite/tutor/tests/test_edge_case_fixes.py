"""Four small edge cases that used to give a blank page, a 500 or a stray folder.

* the progress page showed no dates (it was handed ISO strings, not datetimes)
* a JSON body that is not an object (``[]``, ``"x"``, ``5``) was a 500
* a student_id past 64 bits made api_list_sessions a 500
* an upload refused after its folder was made left the empty folder on disk

Uses the shared world of test_schools_sections: ada is in Ms. A's Algebra 1
(Alpha School) and Mr. B's Biology, and dee is in nothing.
"""

import json
import os
from datetime import datetime, timezone as dt_timezone
from unittest import mock

from django.urls import reverse

from .. import library
from ..models import Chat, Session
from .base import LibraryTestCase, MasteryPilotTestCase
from .test_chat import LoadedModel
from .test_schools_sections import SchoolsWorldMixin

NOT_AN_OBJECT = ["[]", '"x"', "5", "null", "true"]


class ProgressDatesTests(SchoolsWorldMixin, MasteryPilotTestCase):
    WHEN = datetime(2026, 1, 5, 15, 4, tzinfo=dt_timezone.utc)

    def setUp(self):
        self.build_world()
        self.session = self.make_session(self.ada, "Fractions", section=self.a_algebra)
        self.make_chat(self.session, "user", "Help me with fractions")
        # created_at is set on save, so the known time is written afterwards.
        Session.objects.filter(pk=self.session.pk).update(created_at=self.WHEN)
        Chat.objects.filter(session=self.session).update(created_at=self.WHEN)

    def assert_dates_shown(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "January 5, 2026 3:04 PM")
        self.assertContains(response, "Jan 5, 2026")
        self.assertNotContains(response, "No activity yet")

    def test_a_student_sees_their_last_activity_and_the_chat_date(self):
        self.client.force_login(self.ada)

        self.assert_dates_shown(self.client.get(reverse("progress_detail")))

    def test_a_teacher_viewing_the_student_sees_the_same_dates(self):
        self.client.force_login(self.ms_a)

        response = self.client.get(reverse("progress_detail"), {"student_id": self.ada.id})

        self.assert_dates_shown(response)

    def test_a_user_with_no_activity_sees_no_activity_yet(self):
        self.client.force_login(self.dee)

        response = self.client.get(reverse("progress_detail"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No activity yet")
        self.assertIsNone(response.context["last_activity"])

    def test_the_json_summary_still_returns_an_iso_string(self):
        self.client.force_login(self.ada)

        data = self.client.get(reverse("progress_summary")).json()

        self.assertEqual(data["last_activity"], self.WHEN.isoformat())


class NonObjectBodyTests(SchoolsWorldMixin, MasteryPilotTestCase):
    def setUp(self):
        self.build_world()
        self.session = self.make_session(self.ada, "Original title", section=self.a_algebra)
        self.bootstrap_session(self.session)
        self.client.force_login(self.ada)
        self.urls = {
            "new_session": reverse("api_new_session"),
            "chat": reverse("api_chat"),
            "grade_quiz": reverse("api_grade_quiz"),
            "rename": reverse("api_rename_session", args=[self.session.id]),
        }

    def post(self, url, body):
        return self.client.post(url, data=body, content_type="application/json")

    def test_every_endpoint_refuses_a_body_that_is_not_an_object(self):
        for name, url in self.urls.items():
            for body in NOT_AN_OBJECT:
                with self.subTest(endpoint=name, body=body):
                    with LoadedModel():
                        response = self.post(url, body)
                    self.assertEqual(response.status_code, 400)
                    # grade-quiz gave a 400 before the fix too ("Session not
                    # found"), so the message is what shows the check ran.
                    self.assertEqual(response.content.decode(), "Expected a JSON object")

    def test_a_refused_new_session_creates_no_session(self):
        before = Session.objects.count()

        for body in NOT_AN_OBJECT:
            with self.subTest(body=body):
                self.post(self.urls["new_session"], body)

        self.assertEqual(Session.objects.count(), before)

    def test_a_refused_rename_leaves_the_title_alone(self):
        for body in NOT_AN_OBJECT:
            with self.subTest(body=body):
                self.post(self.urls["rename"], body)

        self.session.refresh_from_db()
        self.assertEqual(self.session.title, "Original title")

    def test_a_normal_rename_still_works(self):
        response = self.post(self.urls["rename"], json.dumps({"title": "New"}))

        self.assertEqual(response.status_code, 200)
        self.session.refresh_from_db()
        self.assertEqual(self.session.title, "New")

    def test_an_empty_body_is_still_treated_as_an_empty_object(self):
        # ada is in two classes, so this stops at "Pick a class", not at the body.
        response = self.post(self.urls["new_session"], "")

        self.assertEqual(response.status_code, 400)
        self.assertNotIn("Expected a JSON object", response.content.decode())

        response = self.post(self.urls["rename"], "")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.content.decode(), "title is required")

    def test_a_normal_new_session_still_works(self):
        with LoadedModel():
            response = self.post(
                self.urls["new_session"], json.dumps({"section_id": self.a_algebra.id})
            )

        self.assertEqual(response.status_code, 200)


class HugeStudentIdTests(SchoolsWorldMixin, MasteryPilotTestCase):
    HUGE = [2 ** 63, -(2 ** 63) - 1, 99999999999999999999, -99999999999999999999]

    def setUp(self):
        self.build_world()
        self.boss = self.make_school_admin("huge_boss", self.alpha)
        self.da = self.make_admin("huge_district")
        self.session = self.make_session(self.ada, "Ada's chat", section=self.a_algebra)
        self.url = reverse("api_list_sessions")

    def staff(self):
        return {"teacher": self.ms_a, "school admin": self.boss, "district admin": self.da}

    def test_an_id_past_64_bits_lists_nothing(self):
        for label, user in self.staff().items():
            self.client.force_login(user)
            for student_id in self.HUGE:
                with self.subTest(user=label, student_id=student_id):
                    response = self.client.get(self.url, {"student_id": student_id})

                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json(), {"sessions": []})

    def test_the_largest_valid_id_is_not_a_server_error(self):
        for label, user in self.staff().items():
            self.client.force_login(user)
            with self.subTest(user=label):
                response = self.client.get(self.url, {"student_id": 2 ** 63 - 1})

                self.assertLess(response.status_code, 500)

    def test_a_normal_id_still_lists_that_students_chats(self):
        for label, user in self.staff().items():
            self.client.force_login(user)
            with self.subTest(user=label):
                response = self.client.get(self.url, {"student_id": self.ada.id})

                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    [s["title"] for s in response.json()["sessions"]], ["Ada's chat"]
                )


class RefusedUploadFolderTests(SchoolsWorldMixin, LibraryTestCase):
    def setUp(self):
        super().setUp()
        self.build_world()
        self.boss = self.make_school_admin("fold_boss", self.alpha)
        self.baseline_dir = os.path.join(self.folder_of(self.algebra), "baseline")
        self.sections_dir = os.path.join(self.folder_of(self.algebra), "sections")
        self.section_dir = os.path.join(self.sections_dir, str(self.a_algebra.id))

    def store(self, name, content, section, replace=False):
        return library.store_upload(
            self.upload_file(name, content), course=self.algebra, section=section,
            user=self.boss, replace=replace,
        )

    def add_baseline(self, name="base.txt", content=b"baseline bytes"):
        saved, error, _ = self.store(name, content, None)
        self.assertIsNone(error)
        return saved

    def test_a_duplicate_of_a_baseline_file_leaves_no_section_folders(self):
        self.add_baseline()

        saved, error, _ = self.store("copy.txt", b"baseline bytes", self.a_algebra)

        self.assertIsNone(saved)
        self.assertIn("identical", error)
        self.assertFalse(os.path.exists(self.section_dir))
        self.assertFalse(os.path.exists(self.sections_dir))
        self.assertTrue(os.path.isdir(self.baseline_dir))

    def test_a_refusal_into_a_folder_holding_a_file_keeps_both(self):
        self.add_baseline()
        kept, error, _ = self.store("mine.txt", b"section bytes", self.a_algebra)
        self.assertIsNone(error)

        saved, _, _ = self.store("copy.txt", b"baseline bytes", self.a_algebra)
        self.assertIsNone(saved)
        saved, _, _ = self.store("mine.txt", b"other bytes", self.a_algebra)
        self.assertIsNone(saved)

        self.assertEqual(os.listdir(self.section_dir), ["mine.txt"])

    def test_a_refusal_into_a_folder_that_was_already_there_keeps_it(self):
        self.add_baseline()
        os.makedirs(self.section_dir)

        saved, _, _ = self.store("copy.txt", b"baseline bytes", self.a_algebra)

        self.assertIsNone(saved)
        self.assertTrue(os.path.isdir(self.section_dir))

    def test_a_new_folder_that_another_upload_filled_meanwhile_is_kept(self):
        # This call made the folder, but another upload saved a file in it
        # before this one was refused: only an empty folder may be removed.
        def other_upload_lands_then_refuse(*args, **kwargs):
            with open(os.path.join(self.section_dir, "other.txt"), "wb") as f:
                f.write(b"other bytes")
            return "Refused for this test."

        with mock.patch("tutor.library._duplicate_message", side_effect=other_upload_lands_then_refuse):
            saved, error, _ = self.store("new.txt", b"new bytes", self.a_algebra)

        self.assertIsNone(saved)
        self.assertEqual(error, "Refused for this test.")
        self.assertEqual(os.listdir(self.section_dir), ["other.txt"])

    def test_a_first_upload_creates_the_folder_with_the_file(self):
        saved, error, replaced = self.store("first.txt", b"first bytes", self.a_algebra)

        self.assertIsNone(error)
        self.assertIsNotNone(saved)
        self.assertFalse(replaced)
        self.assertEqual(os.listdir(self.section_dir), ["first.txt"])

    def test_an_upload_that_changes_nothing_keeps_the_folders(self):
        self.store("same.txt", b"same bytes", self.a_algebra)

        saved, message, _ = self.store("same.txt", b"same bytes", self.a_algebra, replace=True)

        self.assertIsNotNone(saved)
        self.assertIn("nothing changed", message)
        self.assertTrue(os.path.isfile(os.path.join(self.section_dir, "same.txt")))

    def test_an_error_while_saving_still_propagates_and_removes_the_new_folders(self):
        self.add_baseline()

        with mock.patch("tutor.library.tempfile.NamedTemporaryFile", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                self.store("new.txt", b"new bytes", self.a_algebra)

        self.assertFalse(os.path.exists(self.sections_dir))
        self.assertTrue(os.path.isdir(self.baseline_dir))

    def test_the_curriculum_root_is_never_removed(self):
        with mock.patch("tutor.library.tempfile.NamedTemporaryFile", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                self.store("new.txt", b"new bytes", self.a_algebra)

        # Every folder this call made is gone, down to the root and no further.
        self.assertTrue(os.path.isdir(self.root))
        self.assertEqual(os.listdir(self.root), [])

    def test_a_root_this_upload_had_to_make_is_kept(self):
        # A root that does not exist yet is made by the upload, and still is
        # not one of the folders taken away again.
        new_root = os.path.join(self.root, "not-there-yet")
        with self.settings(CURRICULUM_ROOT=new_root):
            with mock.patch("tutor.library.tempfile.NamedTemporaryFile", side_effect=OSError("disk")):
                with self.assertRaises(OSError):
                    self.store("new.txt", b"new bytes", self.a_algebra)

        self.assertTrue(os.path.isdir(new_root))
        self.assertEqual(os.listdir(new_root), [])

    def test_an_upload_whose_new_folder_vanishes_still_saves(self):
        # Another upload, refused, may remove the new section folder between
        # this upload making it and putting its temporary file in it.
        real = library.tempfile.NamedTemporaryFile
        calls = []

        def folder_removed_first(*args, **kwargs):
            calls.append(kwargs["dir"])
            if len(calls) == 1:
                os.rmdir(kwargs["dir"])
            return real(*args, **kwargs)

        with mock.patch("tutor.library.tempfile.NamedTemporaryFile", side_effect=folder_removed_first):
            saved, error, _ = self.store("first.txt", b"first bytes", self.a_algebra)

        self.assertIsNone(error)
        self.assertIsNotNone(saved)
        self.assertEqual(len(calls), 2)
        self.assertEqual(os.listdir(self.section_dir), ["first.txt"])
