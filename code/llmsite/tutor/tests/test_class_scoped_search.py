"""A chat searches the curriculum of its own class, and nothing else.

Uses the shared world of test_schools_sections: Alpha School has Algebra 1
(Ms. A's section and Ms. C's) and Biology (Mr. B's); Beta School has its own
Algebra 1 (Mr. D's). ada is in Ms. A's Algebra 1 and Mr. B's Biology, ben in
Ms. C's Algebra 1, dee in nothing. Every test runs against a temporary
CURRICULUM_ROOT and RAG_INDEX_DIR with the per-course indexes stubbed (see
base.stub_course_indexes), so nothing here builds a real index.
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

from django.db import connection
from django.db.migrations.loader import MigrationLoader
from django.test import SimpleTestCase
from django.urls import reverse

import rag

from .. import library
from ..library import CURRICULUM_NOTICE, NO_CLASS_NOTICE, NOT_IN_A_CLASS, SearchScope
from ..models import (
    BaselineExclusion, Course, CurriculumFile, Enrollment, Section, Session,
)
from .base import FakeAdapter, LibraryTestCase
from .test_chat import LoadedModel
from .test_schools_sections import SchoolsWorldMixin


class ScopeWorld(SchoolsWorldMixin, LibraryTestCase):
    def setUp(self):
        super().setUp()
        self.build_world()
        self.da = self.make_admin("scope_da")
        self.boss = self.make_school_admin("scope_boss", self.alpha)

    def make_file(self, course, section, name, content=None):
        saved, error, _replaced = library.store_upload(
            self.upload_file(name, content or name.encode()), course=course, section=section,
            user=self.boss, replace=False,
        )
        self.assertIsNone(error)
        return saved

    def allowed(self, section):
        return library.search_scope(section).allowed_files


class SearchScopeTests(ScopeWorld):
    def test_no_section_means_no_scope(self):
        self.assertIsNone(library.search_scope(None))

    def test_the_scope_names_the_course_folder_and_index_directory(self):
        scope = library.search_scope(self.a_algebra)

        self.assertEqual(scope.course_id, self.algebra.id)
        self.assertEqual(scope.folder, self.folder_of(self.algebra))
        self.assertEqual(scope.index_dir, self.index_dir)

    def test_baseline_files_and_the_sections_own_files_are_allowed(self):
        self.make_file(self.algebra, None, "ch1.txt")
        self.make_file(self.algebra, self.a_algebra, "notes.md")

        self.assertEqual(
            self.allowed(self.a_algebra),
            frozenset({"baseline/ch1.txt", f"sections/{self.a_algebra.id}/notes.md"}),
        )

    def test_a_baseline_file_the_section_switched_off_is_left_out(self):
        ch1 = self.make_file(self.algebra, None, "ch1.txt")
        self.make_file(self.algebra, None, "ch2.txt")
        BaselineExclusion.objects.create(section=self.a_algebra, file=ch1)

        self.assertEqual(self.allowed(self.a_algebra), frozenset({"baseline/ch2.txt"}))
        # Switching it off for one section leaves the other as it was.
        self.assertEqual(
            self.allowed(self.c_algebra), frozenset({"baseline/ch1.txt", "baseline/ch2.txt"}),
        )

    def test_other_sections_and_other_courses_files_are_never_allowed(self):
        self.make_file(self.algebra, self.c_algebra, "ms_c.txt")
        self.make_file(self.biology, None, "cells.txt")
        self.make_file(self.biology, self.b_biology, "mr_b.txt")
        self.make_file(self.beta_algebra, None, "beta.txt")

        self.assertEqual(self.allowed(self.a_algebra), frozenset())

    def test_a_course_with_no_files_gives_an_empty_set(self):
        self.assertEqual(self.allowed(self.a_algebra), frozenset())

    def test_the_paths_match_what_the_index_records(self):
        """rag labels a file by its path under the course folder, with "/"."""
        saved = self.make_file(self.algebra, self.a_algebra, "notes.md")

        relative = os.path.relpath(saved.path(), self.folder_of(self.algebra)).replace("\\", "/")

        self.assertIn(relative, self.allowed(self.a_algebra))


class ChatSectionsTests(ScopeWorld):
    def names(self, user):
        return [(s.course.name, s.teacher.display_name) for s in library.chat_sections(user)]

    def test_a_student_gets_the_sections_they_are_enrolled_in(self):
        self.assertEqual(
            self.names(self.ada), [("Algebra 1", "Ms. A"), ("Biology", "Mr. B")],
        )
        self.assertEqual(self.names(self.ben), [("Algebra 1", "Ms. C")])

    def test_a_student_in_nothing_gets_nothing(self):
        self.assertEqual(self.names(self.dee), [])

    def test_a_teachers_own_sections_are_chat_sections(self):
        self.assertEqual(self.names(self.ms_a), [("Algebra 1", "Ms. A")])
        self.assertEqual(self.names(self.mr_b), [("Biology", "Mr. B")])

    def test_nobody_gets_someone_elses_sections(self):
        self.assertNotIn(("Algebra 1", "Ms. C"), self.names(self.ada))
        self.assertNotIn(("Biology", "Mr. B"), self.names(self.ben))

    def test_a_user_with_no_profile_gets_nothing(self):
        self.assertEqual(self.names(self.make_user("plain_user")), [])

    def test_a_section_is_listed_once(self):
        """Two enrolments in the one section are not possible, but a join must not repeat it."""
        self.assertEqual(
            [s.id for s in library.chat_sections(self.ada)].count(self.a_algebra.id), 1,
        )

    def test_sections_are_ordered_by_course_name_then_id(self):
        ids = [s.id for s in library.chat_sections(self.ada)]

        self.assertEqual(ids, [self.a_algebra.id, self.b_biology.id])


class SessionScopeTests(ScopeWorld):
    def session(self, owner, section):
        return Session.objects.create(owner=owner, title="s", section=section)

    def test_a_session_with_no_section_has_no_scope(self):
        self.assertIsNone(library.session_scope(self.session(self.ada, None)))

    def test_a_students_session_uses_their_section(self):
        self.make_file(self.algebra, None, "ch1.txt")

        scope = library.session_scope(self.session(self.ada, self.a_algebra))

        self.assertEqual(scope, library.search_scope(self.a_algebra))

    def test_a_student_who_left_the_class_gets_no_scope(self):
        session = self.session(self.ada, self.a_algebra)
        Enrollment.objects.filter(student__user=self.ada, section=self.a_algebra).delete()

        self.assertIsNone(library.session_scope(session))

    def test_a_teachers_session_in_their_own_section_uses_its_scope(self):
        self.assertEqual(
            library.session_scope(self.session(self.ms_a, self.a_algebra)),
            library.search_scope(self.a_algebra),
        )

    def test_a_teachers_session_in_another_teachers_section_gets_no_scope(self):
        self.assertIsNone(library.session_scope(self.session(self.ms_a, self.c_algebra)))

    def test_a_section_that_was_never_theirs_gives_no_scope(self):
        self.assertIsNone(library.session_scope(self.session(self.ben, self.a_algebra)))

    def test_the_scope_follows_the_files_as_they_change(self):
        session = self.session(self.ada, self.a_algebra)
        ch1 = self.make_file(self.algebra, None, "ch1.txt")
        self.assertEqual(library.session_scope(session).allowed_files, {"baseline/ch1.txt"})

        BaselineExclusion.objects.create(section=self.a_algebra, file=ch1)

        self.assertEqual(library.session_scope(session).allowed_files, frozenset())

    def test_the_notice_is_for_no_scope_or_an_empty_one(self):
        self.assertEqual(library.curriculum_notice(None), NO_CLASS_NOTICE)
        empty = SearchScope(1, "/f", "/i", frozenset())
        self.assertEqual(library.curriculum_notice(empty), CURRICULUM_NOTICE)
        full = SearchScope(1, "/f", "/i", frozenset({"baseline/a.txt"}))
        self.assertIsNone(library.curriculum_notice(full))

    def test_the_notices_say_what_they_should(self):
        self.assertEqual(CURRICULUM_NOTICE, "Your teacher hasn't added curriculum for this class yet.")
        self.assertEqual(
            NO_CLASS_NOTICE,
            "This chat isn't linked to a class, so the tutor is answering from general knowledge.",
        )


class NewSessionSectionTests(ScopeWorld):
    def post(self, **body):
        return self.client.post(
            reverse("api_new_session"), data=json.dumps(body), content_type="application/json",
        )

    def start(self, user, adapter=None, **body):
        self.client.force_login(user)
        with LoadedModel(adapter) as used:
            response = self.post(**body)
        return response, used

    def test_a_student_in_one_class_is_put_in_it(self):
        self.make_file(self.algebra, None, "ch1.txt")

        response, adapter = self.start(self.ben)

        self.assertEqual(response.status_code, 200)
        session = Session.objects.get(owner=self.ben)
        self.assertEqual(session.section, self.c_algebra)
        self.assertEqual(adapter.start_chat_scopes, [library.search_scope(self.c_algebra)])
        self.assertIsNone(response.json()["curriculum_notice"])

    def test_the_tutor_is_told_about_that_class_only(self):
        _, adapter = self.start(self.ada, section_id=self.b_biology.id)

        self.assertEqual(adapter.start_chat_calls[0]["classes"], "Biology")

    def test_a_student_in_several_classes_must_choose(self):
        response, adapter = self.start(self.ada)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "Pick a class for this chat.")
        self.assertEqual(adapter.start_chat_calls, [])
        self.assertFalse(Session.objects.filter(owner=self.ada).exists())

    def test_a_student_can_choose_any_of_their_classes(self):
        for section in (self.a_algebra, self.b_biology):
            with self.subTest(section=str(section)):
                response, _ = self.start(self.ada, section_id=section.id)

                self.assertEqual(response.status_code, 200)
                self.assertTrue(Session.objects.filter(owner=self.ada, section=section).exists())

    def test_someone_elses_section_is_refused_for_a_student(self):
        for section in (self.c_algebra, self.d_algebra):
            with self.subTest(section=str(section)):
                response, adapter = self.start(self.ada, section_id=section.id)

                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()["error"], "Pick one of your classes.")
                self.assertEqual(adapter.start_chat_calls, [])
        self.assertFalse(Session.objects.filter(owner=self.ada).exists())

    def test_a_teacher_cannot_pick_a_section_they_do_not_teach(self):
        for section in (self.c_algebra, self.d_algebra):
            with self.subTest(section=str(section)):
                response, adapter = self.start(self.ms_a, section_id=section.id)

                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()["error"], "Pick one of your classes.")
                self.assertEqual(adapter.start_chat_calls, [])
        self.assertFalse(Session.objects.filter(owner=self.ms_a).exists())

    def test_a_section_id_that_is_not_a_usable_id_is_refused(self):
        for bad in ("abc", "", 1.5, True, [1], {"id": 1}, 10**9, 2**63, 2**70, -2**70, -1):
            with self.subTest(section_id=bad):
                response, adapter = self.start(self.ada, section_id=bad)

                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()["error"], "Pick one of your classes.")
                self.assertEqual(adapter.start_chat_calls, [])
        self.assertFalse(Session.objects.filter(owner=self.ada).exists())

    def test_a_null_section_id_is_the_same_as_none(self):
        response, _ = self.start(self.ben, section_id=None)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Session.objects.get(owner=self.ben).section, self.c_algebra)

    def test_a_teacher_without_a_class_cannot_start_a_chat(self):
        idle = self.make_teacher("idle_teacher")
        response, adapter = self.start(idle)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], NOT_IN_A_CLASS)
        self.assertEqual(adapter.start_chat_calls, [])
        self.assertFalse(Session.objects.filter(owner=idle).exists())

    def test_a_user_in_no_class_cannot_start_a_chat(self):
        response, adapter = self.start(self.dee)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], NOT_IN_A_CLASS)
        self.assertEqual(adapter.start_chat_calls, [])
        self.assertFalse(Session.objects.filter(owner=self.dee).exists())

    def test_naming_a_class_does_not_get_a_user_in_no_class_past_the_refusal(self):
        response, _ = self.start(self.dee, section_id=self.a_algebra.id)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "Pick one of your classes.")
        self.assertFalse(Session.objects.filter(owner=self.dee).exists())

    def test_a_class_with_no_files_gets_the_notice(self):
        response, _ = self.start(self.ben)

        self.assertEqual(response.json()["curriculum_notice"], CURRICULUM_NOTICE)

    def test_a_class_whose_files_are_all_switched_off_gets_the_notice(self):
        BaselineExclusion.objects.create(
            section=self.c_algebra, file=self.make_file(self.algebra, None, "ch1.txt"),
        )

        response, _ = self.start(self.ben)

        self.assertEqual(response.json()["curriculum_notice"], CURRICULUM_NOTICE)

    def test_a_class_with_files_gets_no_notice(self):
        self.make_file(self.algebra, self.c_algebra, "notes.txt")

        response, _ = self.start(self.ben)

        self.assertIsNone(response.json()["curriculum_notice"])

    def test_a_bad_choice_is_refused_before_the_model_is_asked(self):
        """start_chat is the slow part; a refused request must not reach it."""
        response, adapter = self.start(self.ada, section_id=self.d_algebra.id)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(adapter.start_chat_calls, [])


class SessionInitSectionTests(ScopeWorld):
    def init(self, session):
        self.client.force_login(session.owner)
        with LoadedModel() as adapter:
            response = self.client.post(reverse("api_session_init", args=[session.id]))
        return response, adapter

    def test_the_sessions_section_is_the_scope_and_files_mean_no_notice(self):
        self.make_file(self.algebra, None, "ch1.txt")
        session = Session.objects.create(owner=self.ben, section=self.c_algebra)

        response, adapter = self.init(session)

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["curriculum_notice"])
        self.assertEqual(adapter.start_chat_scopes, [library.search_scope(self.c_algebra)])
        self.assertEqual(adapter.start_chat_calls[0]["classes"], "Algebra 1")

    def test_an_old_session_with_no_section_gets_the_notice(self):
        session = Session.objects.create(owner=self.ada)

        response, adapter = self.init(session)

        self.assertEqual(response.json()["curriculum_notice"], NO_CLASS_NOTICE)
        self.assertEqual(adapter.start_chat_scopes, [None])

    def test_a_class_the_student_has_left_gets_the_notice(self):
        self.make_file(self.algebra, None, "ch1.txt")
        session = Session.objects.create(owner=self.ben, section=self.c_algebra)
        Enrollment.objects.filter(student__user=self.ben).delete()

        response, adapter = self.init(session)

        self.assertEqual(response.json()["curriculum_notice"], NO_CLASS_NOTICE)
        self.assertEqual(adapter.start_chat_scopes, [None])

    def test_opening_a_session_that_has_messages_reports_its_notice_too(self):
        session = Session.objects.create(owner=self.ada)
        self.bootstrap_session(session)
        self.client.force_login(self.ada)

        response = self.client.get(reverse("api_session_messages", args=[session.id]))

        self.assertEqual(response.json()["curriculum_notice"], NO_CLASS_NOTICE)

    def test_a_teacher_reading_a_transcript_is_not_shown_the_notice(self):
        session = Session.objects.create(owner=self.ada, section=self.a_algebra)
        self.bootstrap_session(session)
        self.client.force_login(self.ms_a)

        response = self.client.get(reverse("api_session_messages", args=[session.id]))

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["curriculum_notice"])


class SendMessageScopeTests(ScopeWorld):
    def setUp(self):
        super().setUp()
        self.ch1 = self.make_file(self.algebra, None, "ch1.txt")
        self.make_file(self.algebra, self.a_algebra, "notes.txt")
        self.session = Session.objects.create(owner=self.ada, section=self.a_algebra)
        self.bootstrap_session(self.session)
        self.client.force_login(self.ada)
        self.set_active_session(self.session)

    def send(self, adapter, message="what is a fraction"):
        with LoadedModel(adapter):
            return self.client.post(
                reverse("api_chat"), data=json.dumps({"message": message}),
                content_type="application/json",
            )

    def test_the_sessions_scope_is_passed_to_the_adapter(self):
        adapter = FakeAdapter()

        response = self.send(adapter)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(adapter.scopes_seen, [library.search_scope(self.a_algebra)])
        self.assertEqual(
            adapter.scopes_seen[0].allowed_files,
            {"baseline/ch1.txt", f"sections/{self.a_algebra.id}/notes.txt"},
        )

    def test_switching_a_file_off_takes_effect_on_the_next_message_with_no_rebuild(self):
        adapter = FakeAdapter()
        self.send(adapter, "first")
        before = (list(self.invalidations), self.rebuild.call_count, list(self.course_index_calls))

        BaselineExclusion.objects.create(section=self.a_algebra, file=self.ch1)
        self.send(adapter, "second")

        self.assertIn("baseline/ch1.txt", adapter.scopes_seen[0].allowed_files)
        self.assertNotIn("baseline/ch1.txt", adapter.scopes_seen[1].allowed_files)
        self.assertEqual(
            (self.invalidations, self.rebuild.call_count, self.course_index_calls),
            (before[0], before[1], before[2]),
        )

    def test_switching_it_back_on_is_also_immediate(self):
        adapter = FakeAdapter()
        exclusion = BaselineExclusion.objects.create(section=self.a_algebra, file=self.ch1)
        self.send(adapter, "first")

        exclusion.delete()
        self.send(adapter, "second")

        self.assertNotIn("baseline/ch1.txt", adapter.scopes_seen[0].allowed_files)
        self.assertIn("baseline/ch1.txt", adapter.scopes_seen[1].allowed_files)

    def test_a_student_who_left_the_class_searches_nothing_from_then_on(self):
        adapter = FakeAdapter()
        self.send(adapter, "first")

        Enrollment.objects.filter(student__user=self.ada, section=self.a_algebra).delete()
        self.send(adapter, "second")

        self.assertIsNotNone(adapter.scopes_seen[0])
        self.assertIsNone(adapter.scopes_seen[1])

    def test_a_session_with_no_section_searches_nothing(self):
        adapter = FakeAdapter()
        Session.objects.filter(pk=self.session.pk).update(section=None)

        self.send(adapter)

        self.assertEqual(adapter.scopes_seen, [None])

    def test_a_deleted_section_leaves_the_chat_without_a_class(self):
        section_id = self.b_biology.id
        other = Session.objects.create(owner=self.ada, section=self.b_biology)

        with self.captureOnCommitCallbacks(execute=True):
            self.b_biology.delete()

        other.refresh_from_db()
        self.assertIsNone(other.section)
        self.assertFalse(Section.objects.filter(pk=section_id).exists())
        self.assertTrue(Session.objects.filter(pk=other.pk).exists())


class ChatPageSectionPickerTests(ScopeWorld):
    def page(self, user):
        self.client.force_login(user)
        return self.client.get(reverse("chat"))

    def test_a_student_in_several_classes_sees_a_labelled_picker(self):
        response = self.page(self.ada)

        self.assertContains(response, 'id="sessionSection"')
        self.assertContains(response, 'for="sessionSection"')
        self.assertContains(response, "Algebra 1 — Ms. A")
        self.assertContains(response, "Biology — Mr. B")
        self.assertContains(response, f'value="{self.a_algebra.id}"')
        self.assertNotContains(response, "Algebra 1 — Ms. C")

    def test_a_student_in_one_class_sees_no_picker(self):
        self.assertNotContains(self.page(self.ben), 'id="sessionSection"')

    def test_a_student_in_no_class_sees_no_picker(self):
        self.assertNotContains(self.page(self.dee), 'id="sessionSection"')
        self.assertNotContains(self.page(self.dee), 'id="newSession"')

    def test_the_page_has_a_status_region_for_the_notice(self):
        response = self.page(self.ben)

        self.assertContains(response, 'id="curriculumNotice"')
        self.assertContains(response, 'role="status"')

    def test_the_new_chat_request_sends_the_chosen_class(self):
        self.assertContains(self.page(self.ada), "section_id")


class IndexRefreshScopeTests(ScopeWorld):
    """A library change refreshes only the course it happened in."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.da)

    def test_an_upload_refreshes_only_its_course(self):
        self.post_upload(reverse("course_library", args=[self.algebra.id]), "ch1.txt", b"one")

        self.assertEqual(self.invalidations, [self.algebra.id])
        self.rebuild.assert_called_once_with(self.folder_of(self.algebra))
        self.assertEqual([call[0] for call in self.course_index_calls], [self.algebra.id])

    def test_a_section_upload_refreshes_its_course_only(self):
        self.client.force_login(self.ms_c)

        self.post_upload(reverse("section_library", args=[self.c_algebra.id]), "n.txt", b"n")

        self.assertEqual(self.invalidations, [self.algebra.id])
        self.rebuild.assert_called_once_with(self.folder_of(self.algebra))

    def test_a_delete_refreshes_only_its_course(self):
        saved = self.make_file(self.biology, None, "cells.txt")
        self.make_file(self.algebra, None, "ch1.txt")

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                reverse("course_library", args=[self.biology.id]),
                {"action": "delete", "file_id": saved.id, "confirm": "1"},
            )

        self.assertEqual(self.invalidations, [self.biology.id])
        self.rebuild.assert_called_once_with(self.folder_of(self.biology))

    def test_nothing_ever_indexes_the_whole_curriculum_root(self):
        self.post_upload(reverse("course_library", args=[self.algebra.id]), "ch1.txt", b"one")

        for _key, folder, _dir in self.course_index_calls:
            self.assertNotEqual(os.path.normpath(folder), os.path.normpath(self.root))
        for call in self.rebuild.call_args_list:
            self.assertNotEqual(os.path.normpath(call.args[0]), os.path.normpath(self.root))

    def test_switching_files_on_and_off_rebuilds_nothing(self):
        ch1 = self.make_file(self.algebra, None, "ch1.txt")
        self.rebuild.reset_mock()
        self.course_index_calls.clear()
        self.invalidations.clear()
        self.client.force_login(self.ms_a)
        url = reverse("section_library", args=[self.a_algebra.id])

        self.client.post(url, {"action": "exclude", "file_id": ch1.id})
        self.client.post(url, {"action": "include", "file_id": ch1.id})

        self.rebuild.assert_not_called()
        self.assertEqual((self.invalidations, self.course_index_calls, self.dropped), ([], [], []))

    def test_deleting_a_course_drops_its_index_and_leaves_the_others(self):
        self.make_file(self.algebra, None, "ch1.txt")
        self.make_file(self.biology, None, "cells.txt")

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                reverse("manage_school", args=[self.alpha.id]),
                {"action": "course_delete", "course_id": self.biology.id, "confirm": "1"},
            )

        self.assertEqual(self.dropped, [(self.biology.id, self.index_dir)])
        self.assertEqual(self.invalidations, [])

    def test_deleting_a_school_drops_every_one_of_its_courses_indexes(self):
        self.make_file(self.algebra, None, "ch1.txt")
        courses = sorted(self.alpha.courses.values_list("id", flat=True))
        self.alpha.admins.all().delete()

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                reverse("manage_schools"),
                {"action": "delete", "school_id": self.alpha.id, "confirm": "1"},
            )

        self.assertEqual(sorted(key for key, _ in self.dropped), courses)
        self.assertEqual(len(courses), 2)
        self.assertTrue(all(directory == self.index_dir for _, directory in self.dropped))

    def test_deleting_a_section_with_files_refreshes_its_course(self):
        self.make_file(self.algebra, self.c_algebra, "n.txt")

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                reverse("manage_school", args=[self.alpha.id]),
                {"action": "section_delete", "section_id": self.c_algebra.id, "confirm": "1"},
            )

        self.assertEqual(self.invalidations, [self.algebra.id])
        self.rebuild.assert_called_once_with(self.folder_of(self.algebra))

    def test_deleting_a_teacher_refreshes_the_courses_of_their_files(self):
        self.make_file(self.algebra, self.c_algebra, "n.txt")
        self.make_file(self.biology, self.b_biology, "b.txt")

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("account_delete"), {"user_id": self.ms_c.id})

        self.assertEqual(self.invalidations, [self.algebra.id])

    def test_refreshing_a_course_that_is_gone_does_nothing(self):
        self.assertTrue(library.refresh_course_index(10**9))

        self.assertEqual(self.course_index_calls, [])
        self.rebuild.assert_not_called()

    def test_deleting_a_course_outside_any_view_drops_its_index(self):
        """The Django admin path: no view calls anything."""
        course_id = self.biology.id
        with self.captureOnCommitCallbacks(execute=True):
            self.biology.delete()

        self.assertEqual(self.dropped, [(course_id, self.index_dir)])

    def test_the_index_is_dropped_only_once_the_delete_commits(self):
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            self.biology.delete()

        self.assertEqual(self.dropped, [])
        self.assertEqual(len(callbacks), 1)

    def test_a_failing_drop_is_logged_and_does_not_break_the_delete(self):
        with mock.patch.object(rag, "drop_course_index", side_effect=OSError("disk gone")):
            with self.assertLogs("tutor.models", level="ERROR"):
                with self.captureOnCommitCallbacks(execute=True):
                    self.biology.delete()

        self.assertFalse(Course.objects.filter(pk=self.biology.pk).exists())

    def test_a_failed_refresh_is_reported_as_false_not_raised(self):
        self.rebuild.side_effect = RuntimeError("embedder would not load")

        with self.assertLogs("tutor.library", level="WARNING"):
            self.assertFalse(library.refresh_course_index(self.algebra.id))


class SessionSectionFieldTests(ScopeWorld):
    def test_the_migration_is_in_the_graph(self):
        loader = MigrationLoader(connection)

        self.assertIn(("tutor", "0007_session_section"), loader.graph.nodes)
        # Not the leaf any more: later migrations build on it. There is still
        # one tutor leaf, and it comes after this migration.
        leaves = loader.graph.leaf_nodes("tutor")
        self.assertEqual(len(leaves), 1)
        self.assertIn(("tutor", "0007_session_section"), loader.graph.forwards_plan(leaves[0]))

    def test_a_section_is_optional_and_set_null_on_delete(self):
        field = Session._meta.get_field("section")

        self.assertTrue(field.null and field.blank)
        self.assertEqual(field.remote_field.related_name, "sessions")

        session = Session.objects.create(owner=self.ada, section=self.b_biology)
        self.b_biology.delete()
        session.refresh_from_db()
        self.assertIsNone(session.section)

    def test_courses_still_exist_after_their_section_goes(self):
        Session.objects.create(owner=self.ada, section=self.b_biology)
        self.b_biology.delete()

        self.assertTrue(Course.objects.filter(pk=self.biology.pk).exists())
        self.assertFalse(CurriculumFile.objects.exists())


class IndexDirSettingTests(SimpleTestCase):
    """A relative RAG_INDEX_DIR is taken from the project folder, not the working directory."""

    PROJECT = Path(__file__).resolve().parent.parent.parent

    def resolved(self, value):
        env = {**os.environ, "DJANGO_SECRET_KEY": "x", "PYTHONPATH": str(self.PROJECT)}
        if value is None:
            env.pop("RAG_INDEX_DIR", None)
        else:
            env["RAG_INDEX_DIR"] = value
        with tempfile.TemporaryDirectory() as elsewhere:
            done = subprocess.run(
                [sys.executable, "-c", "from llmsite import settings; print(settings.RAG_INDEX_DIR)"],
                env=env, cwd=elsewhere, capture_output=True, text=True, check=True,
            )
        return Path(done.stdout.strip())

    def test_a_relative_value_is_resolved_against_the_project_folder(self):
        self.assertEqual(self.resolved("indexes/here"), self.PROJECT / "indexes" / "here")

    def test_an_absolute_value_is_used_as_it_is(self):
        with tempfile.TemporaryDirectory() as absolute:
            self.assertEqual(self.resolved(absolute), Path(absolute))

    def test_the_default_is_rag_indexes_beside_manage_py(self):
        self.assertEqual(self.resolved(None), self.PROJECT / "rag_indexes")
