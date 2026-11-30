"""The library screens' coupling to the search index, and what they accept.

Uploading or deleting a document has to reach the retrieval index. Without
that, a teacher deletes a file, watches it disappear from the library, and
the tutor carries on quoting it — the failure being that the two views of the
same library disagree and only one of them is visible.

Every test runs against a temporary CURRICULUM_ROOT (see base.LibraryTestCase).
The real one is inside the repository, and a delete test pointed at it would
remove real files. Who may do what is in test_library.
"""

import os
import re
from pathlib import Path
from unittest import mock

from django.urls import reverse

import rag

from ..models import CurriculumFile
from .base import LibraryTestCase


class CurriculumInvalidationTests(LibraryTestCase):
    def setUp(self):
        super().setUp()
        self.course = self.make_course(self.make_school("Alpha School"), "Algebra 1")
        self.url = reverse("course_library", args=[self.course.id])
        self.client.force_login(self.make_admin())

    def upload(self, name, content_type, content=b"Fractions divide a whole."):
        self.post_upload(self.url, name, content, content_type)
        return CurriculumFile.objects.filter(course=self.course, name=name).exists()

    def seed(self, name="doomed.txt", content=b"content"):
        self.post_upload(self.url, name, content)
        self.rebuild.reset_mock()
        self.invalidations.clear()
        return CurriculumFile.objects.get(name=name)

    def delete(self, saved):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                self.url, {"action": "delete", "file_id": saved.id, "confirm": "1"},
            )

    def test_deleting_a_document_invalidates_the_index(self):
        saved = self.seed()
        path = saved.path()

        self.delete(saved)

        self.assertFalse(os.path.exists(path))
        self.assertEqual(self.invalidations, [self.course.id])

    def test_uploading_a_document_invalidates_the_index(self):
        self.post_upload(self.url, "new.txt", b"Fractions divide a whole.")

        self.assertTrue(os.path.exists(CurriculumFile.objects.get().path()))
        self.assertEqual(self.invalidations, [self.course.id])

    def test_deleting_something_that_is_not_there_changes_nothing(self):
        self.client.post(self.url, {"action": "delete", "file_id": 10**9, "confirm": "1"})

        self.assertEqual(self.invalidations, [])

    def test_a_rejected_upload_does_not_invalidate(self):
        """Nothing reached the corpus, so nothing needs reindexing."""
        self.post_upload(self.url, "script.exe", b"MZ", "application/octet-stream")

        self.assertEqual(self.invalidations, [])

    def test_every_indexable_format_can_be_uploaded(self):
        """rag knew how to read these long before the dashboard would accept them.

        md, docx and json had working, tested extractors that no upload could
        ever reach — the only way in was copying a file onto the server by hand.
        """
        cases = [
            ("a.txt", "text/plain"),
            ("b.md", "text/markdown"),
            ("c.json", "application/json"),
            ("d.pdf", "application/pdf"),
            ("e.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
        ]
        for name, content_type in cases:
            with self.subTest(name=name):
                self.assertTrue(self.upload(name, content_type, name.encode()))

    def test_every_uploadable_extension_has_an_extractor(self):
        """The two lists have to agree, or an upload is accepted and never read."""
        from tutor.views.curriculum import ALLOWED_UPLOAD_TYPES

        uploadable = {f".{ext}" for ext in ALLOWED_UPLOAD_TYPES}

        self.assertTrue(uploadable <= set(rag.EXTRACTORS), uploadable - set(rag.EXTRACTORS))

    def test_the_file_pickers_offer_exactly_the_uploadable_extensions(self):
        """The dialog hides any file the `accept` list leaves out, so it must match.

        Both upload forms share one partial.
        """
        from tutor.views.curriculum import ALLOWED_UPLOAD_TYPES

        template = Path(__file__).resolve().parent.parent / "templates" / "library" / "_upload_form.html"
        accept = re.search(r'type="file"[^>]*?accept="([^"]*)"', template.read_text(encoding="utf-8"), re.S)

        self.assertIsNotNone(accept, "no file input with an accept attribute found")
        offered = {item.strip() for item in accept.group(1).split(",")}
        self.assertEqual(offered, {f".{ext}" for ext in ALLOWED_UPLOAD_TYPES})

    def test_both_upload_pages_use_that_form(self):
        section = self.make_section(self.course, self.make_teacher("cur_teacher"))

        for url in (self.url, reverse("section_library", args=[section.id])):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertContains(response, 'accept=".txt,.md,.json,.pdf,.docx"')

    def test_browser_content_type_variants_are_accepted(self):
        """Firefox sends octet-stream for .md; Chrome sends text/markdown or nothing."""
        for content_type in ("text/markdown", "text/plain", "application/octet-stream", ""):
            with self.subTest(content_type=content_type):
                name = f"n{len(content_type)}.md"
                self.assertTrue(self.upload(name, content_type, name.encode()))

    def test_a_charset_parameter_does_not_defeat_the_check(self):
        self.assertTrue(self.upload("charset.txt", "text/plain; charset=utf-8"))

    def test_an_unsupported_extension_is_still_refused(self):
        self.assertFalse(self.upload("macro.xlsm", "application/vnd.ms-excel.sheet.macroEnabled.12"))

    def test_a_double_extension_does_not_get_past_the_check(self):
        self.assertFalse(self.upload("notes.txt.exe", "text/plain"))

    def test_a_content_type_implausible_for_its_extension_is_refused(self):
        self.assertFalse(self.upload("claims.pdf", "text/plain"))

    def test_a_failure_to_invalidate_does_not_break_the_upload(self):
        """The RAG stack is optional; the library has to work without it."""
        with mock.patch.object(rag, "course_index", side_effect=ImportError("no faiss here")):
            with self.assertLogs("tutor.library", level="WARNING"):
                response = self.post_upload(self.url, "new.txt", b"content")

        self.assertEqual(response.status_code, 302)
        self.assertTrue(CurriculumFile.objects.filter(name="new.txt").exists())

    def test_uploading_a_document_rebuilds_the_index_for_its_course(self):
        self.post_upload(self.url, "new.txt", b"Fractions divide a whole.")

        self.rebuild.assert_called_once_with(self.folder_of(self.course))

    def test_deleting_a_document_rebuilds_the_index_for_its_course(self):
        saved = self.seed()

        self.delete(saved)

        self.rebuild.assert_called_once_with(self.folder_of(self.course))

    def test_a_rejected_upload_does_not_rebuild(self):
        self.post_upload(self.url, "script.exe", b"MZ", "application/octet-stream")

        self.rebuild.assert_not_called()

    def test_a_failed_rebuild_does_not_fail_the_upload_and_says_so(self):
        self.rebuild.side_effect = RuntimeError("embedder would not load")

        with self.assertLogs("tutor.library", level="WARNING"):
            response = self.post_upload(self.url, "new.txt", b"content")

        self.assertEqual(response.status_code, 302)
        self.assertTrue(CurriculumFile.objects.filter(name="new.txt").exists())
        found = self.shown(response)
        self.assertEqual([level for level, _ in found], ["success", "warning"])
        self.assertEqual(found[0][1], "Uploaded new.txt.")
        self.assertIn("search index could not be updated", found[1][1])

    def test_a_failed_rebuild_does_not_fail_the_delete_and_says_so(self):
        saved = self.seed()
        path = saved.path()
        self.rebuild.side_effect = RuntimeError("embedder would not load")

        with self.assertLogs("tutor.library", level="WARNING"):
            response = self.delete(saved)

        self.assertEqual(response.status_code, 302)
        self.assertFalse(os.path.exists(path))
        self.assertEqual([level for level, _ in self.shown(response)], ["success", "warning"])

    def test_a_good_rebuild_adds_no_warning(self):
        response = self.post_upload(self.url, "new.txt", b"content")

        self.assertEqual([level for level, _ in self.shown(response)], ["success"])
