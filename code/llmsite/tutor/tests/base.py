"""Shared base class and fixture helpers for the tutor test suite.

Two settings are pinned on the base class rather than left to the environment:

* ``SECURE_SSL_REDIRECT`` — a developer with ``DJANGO_SECURE_SSL_REDIRECT=1`` in
  their .env turns every single test into a 301. That regression already
  happened once (commit 710e960); pinning it here means it cannot happen again.
* ``PASSWORD_HASHERS`` — PBKDF2 at full iterations dominates the runtime of a
  suite that creates this many users. The auth password *validators* still
  apply, so signup/account_create tests keep exercising the real rules.

Note on isolation: the repo-root .env sets ADMIN_PASS, so migration 0002 seeds
an ``admin`` superuser into the local test database that CI will not have.
Assert on explicit usernames, never on absolute counts.
"""

import os
import shutil
import tempfile
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings

import rag

from ..models import (
    AdminProfile, Chat, Course, Enrollment, Quiz, School, SchoolAdminProfile,
    Section, Session, StudentProfile, TeacherProfile,
)

PASSWORD = "ComplexPass123!"

# Whether requirements-llm.txt is installed in the interpreter running this
# suite. Both answers are legitimate and both are exercised in CI: tests.yml
# installs requirements.txt alone, rag-verify installs the stack on top.
#
# A test that reads this to *skip* itself is almost always wrong — a skipped
# test proves nothing, and the eight tests that once depended on the stack
# being absent now establish the condition they need instead. Use it to pick
# which assertion is meaningful, not whether to run.
try:
    import faiss  # noqa: F401
    import sentence_transformers  # noqa: F401

    HAS_RAG_STACK = True
except ImportError:
    HAS_RAG_STACK = False

SKIP_REASON = "requirements-llm.txt is not installed (run the rag-verify workflow)"


def stub_course_indexes(test):
    """Replace rag's per-course registry with recorders, for the length of *test*.

    Sets on *test*:
      course_index_calls  (key, folder, index_dir) per rag.course_index call
      invalidations       keys whose index was invalidated, in order
      rebuild             one mock behind every index's ensure_curriculum_loaded
                          (called with the course folder)
      dropped             (key, index_dir) per rag.drop_course_index call
    """
    test.course_index_calls = []
    test.invalidations = []
    test.dropped = []
    test.rebuild = mock.Mock()
    indexes = {}

    def course_index(key, curriculum_path, index_dir):
        test.course_index_calls.append((key, curriculum_path, index_dir))
        if key not in indexes:
            index = mock.Mock()
            index.invalidate.side_effect = lambda: test.invalidations.append(key)
            index.ensure_curriculum_loaded = test.rebuild
            indexes[key] = index
        return indexes[key]

    for name, replacement in (
        ("course_index", course_index),
        ("drop_course_index", lambda key, index_dir: test.dropped.append((key, index_dir))),
    ):
        patcher = mock.patch.object(rag, name, replacement)
        patcher.start()
        test.addCleanup(patcher.stop)
    test.course_indexes = indexes


@override_settings(
    SECURE_SSL_REDIRECT=False,
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
)
class MasteryPilotTestCase(TestCase):
    """Base class for every test in this suite.

    Every test runs with the per-course search indexes stubbed (see
    stub_course_indexes), so none builds a real index or writes into the real
    RAG_INDEX_DIR.
    """

    def _pre_setup(self):
        # Not setUp: most subclasses define their own without calling super().
        super()._pre_setup()
        stub_course_indexes(self)

    # ── User / role fixtures ─────────────────────────────────────────────────
    # Roles are profile rows, not Django Groups — see tutor/utils.py.

    @staticmethod
    def make_user(username, **kwargs):
        User = get_user_model()
        kwargs.setdefault("password", PASSWORD)
        kwargs.setdefault("email", f"{username}@example.com")
        return User.objects.create_user(username=username, **kwargs)

    @classmethod
    def make_student(cls, username="student", teacher=None, **profile_kwargs):
        """A student. With *teacher* (a TeacherProfile), enrol them in that
        teacher's section of "Test Course" at "Test School" (made on demand)."""
        user = cls.make_user(username)
        profile_kwargs.setdefault("display_name", username.title())
        if teacher is not None:
            school = cls.make_school("Test School")
            profile_kwargs.setdefault("school", school)
        StudentProfile.objects.create(user=user, **profile_kwargs)
        if teacher is not None:
            course = cls.make_course(school, "Test Course")
            cls.enrol(user, cls.make_section(course, teacher))
        return user

    @staticmethod
    def make_school(name="Test School"):
        return School.objects.get_or_create(name=name)[0]

    @staticmethod
    def make_course(school, name="Test Course"):
        return Course.objects.get_or_create(school=school, name=name)[0]

    @staticmethod
    def make_section(course, teacher):
        """*teacher* is a TeacherProfile or the teacher's User."""
        if not isinstance(teacher, TeacherProfile):
            teacher = teacher.teacherprofile
        # A teacher can only teach where they work.
        teacher.schools.add(course.school)
        return Section.objects.get_or_create(course=course, teacher=teacher)[0]

    @staticmethod
    def enrol(student, section):
        """*student* is a StudentProfile or the student's User."""
        if not isinstance(student, StudentProfile):
            student = student.studentprofile
        return Enrollment.objects.create(student=student, section=section)

    @classmethod
    def make_school_admin(cls, username="school_admin", school=None, **profile_kwargs):
        user = cls.make_user(username)
        profile_kwargs.setdefault("display_name", username.title())
        SchoolAdminProfile.objects.create(
            user=user, school=school or cls.make_school(), **profile_kwargs
        )
        return user

    @classmethod
    def make_teacher(cls, username="teacher", **profile_kwargs):
        user = cls.make_user(username)
        profile_kwargs.setdefault("display_name", username.title())
        TeacherProfile.objects.create(user=user, **profile_kwargs)
        return user

    @classmethod
    def make_admin(cls, username="admin_user", **profile_kwargs):
        user = cls.make_user(username)
        profile_kwargs.setdefault("display_name", username.title())
        AdminProfile.objects.create(user=user, **profile_kwargs)
        return user

    @classmethod
    def make_superuser(cls, username="superuser"):
        """A superuser with *no* AdminProfile.

        utils.is_admin short-circuits on is_superuser, so this user is an admin
        despite having no profile row. Worth exercising separately.
        """
        User = get_user_model()
        return User.objects.create_superuser(
            username=username, email=f"{username}@example.com", password=PASSWORD
        )

    # ── Content fixtures ─────────────────────────────────────────────────────

    @staticmethod
    def make_session(owner, title="Test session", section=None):
        return Session.objects.create(owner=owner, title=title, section=section)

    @staticmethod
    def make_chat(session, role, message):
        return Chat.objects.create(session=session, role=role, message=message)

    @classmethod
    def bootstrap_session(cls, session):
        """Persist the rows start_chat writes: system prompt, bootstrap turn, greeting.

        api_chat refuses a session without a leading system row, so any test
        that chats needs a history shaped like a real one.
        """
        cls.make_chat(session, "system", "SYSTEM PROMPT")
        cls.make_chat(session, "user", "Here is your student information ...")
        cls.make_chat(session, "assistant", "Hello!")

    @staticmethod
    def make_quiz(session, test, status="active"):
        """Create a Quiz. *test* is the inner dict, i.e. {"q1": {...}}."""
        return Quiz.objects.create(
            session=session, status=status, quiz_json={"test": test}
        )

    @staticmethod
    def mc_question(question="What is 2 + 2?", answers=None, correct="0", **extra):
        """A multiple-choice question dict in the shape the model emits.

        ``correct`` is a *string, 0-based* index — the convention the tutor
        system prompt asks for and that api_grade_quiz reconciles against the
        1-based value the radio inputs submit.
        """
        return {
            "question": question,
            "type": "multiple-choice",
            "answers": answers if answers is not None else ["4", "5", "6", "7"],
            "correct": correct,
            **extra,
        }

    # ── Session helper ───────────────────────────────────────────────────────

    def set_active_session(self, session):
        """Put *session* in the Django session, as the chat UI does."""
        s = self.client.session
        s["session_id"] = str(session.id)
        s.save()


class LibraryTestCase(MasteryPilotTestCase):
    """A temporary CURRICULUM_ROOT and RAG_INDEX_DIR, with search rebuilds stubbed.

    The real CURRICULUM_ROOT is inside the repository, and a delete test
    pointed at it would remove real files. Uploads and deletes rebuild a
    course's index, which needs an embedder the test run has not got; the real
    rebuild is exercised in test_rag. The stub is in the base class: see
    stub_course_indexes for what ``self.rebuild``, ``self.invalidations`` and
    ``self.dropped`` record. ``self.base`` is the directory *above* the root,
    for tests that check nothing escapes it.
    """

    def setUp(self):
        super().setUp()
        self.base = tempfile.mkdtemp(prefix="library-")
        self.addCleanup(shutil.rmtree, self.base, True)
        self.root = os.path.join(self.base, "curriculum")
        os.makedirs(self.root)
        self.index_dir = os.path.join(self.base, "rag_indexes")
        override = override_settings(CURRICULUM_ROOT=self.root, RAG_INDEX_DIR=self.index_dir)
        override.enable()
        self.addCleanup(override.disable)

    def folder_of(self, course):
        """The folder holding *course*'s baseline and section libraries."""
        return os.path.join(self.root, str(course.school_id), str(course.id))

    @staticmethod
    def upload_file(name="a.txt", content=b"alpha", content_type="text/plain"):
        return SimpleUploadedFile(name, content, content_type=content_type)

    def post_upload(self, url, name="a.txt", content=b"alpha", content_type="text/plain",
                    replace=False, **extra):
        data = {"action": "upload", "file": self.upload_file(name, content, content_type)}
        if replace:
            data["replace"] = "1"
        return self.client.post(url, data, **extra)

    @staticmethod
    def shown(response):
        """The (level, text) messages *response*'s own request added.

        Not get_messages(): a message nobody has displayed yet is carried to
        the next request in a cookie, so a test that makes several requests
        would see the earlier ones' messages too.
        """
        return [(m.level_tag, str(m)) for m in response.wsgi_request._messages._queued_messages]

    def folder_listing(self):
        """Every file under the root, as paths relative to it."""
        found = []
        for folder, _, names in os.walk(self.root):
            found += [os.path.relpath(os.path.join(folder, n), self.root) for n in names]
        return sorted(found)


class FakeAdapter:
    """Stand-in for languagemodel.Adapter.

    Patch it in with ``patch("tutor.views.chat._adapter", return_value=...)``.
    Note that ``tutor.views.chat.get_adapter`` does not exist as a name — the
    real import happens inside ``_adapter()`` on every call — so ``_adapter``
    is the only view-layer seam.
    """

    def __init__(self, reply="Assistant reply", greeting="Hello!", title="Derived title"):
        self._reply = reply
        self._greeting = greeting
        self._title = title
        self.start_chat_calls = []
        self.send_message_calls = []
        self.derive_title_calls = []
        self.ledgers_seen = []
        self.waiting_on_seen = []
        self.quiz_results_seen = []
        self.start_chat_scopes = []
        self.scopes_seen = []

    def init_model(self):
        return object(), object()

    def start_chat(self, model, tokenizer, student_name, student_school, student_grade,
                   student_classes, scope=None):
        self.start_chat_calls.append(
            {
                "name": student_name,
                "school": student_school,
                "grade": student_grade,
                "classes": student_classes,
            }
        )
        self.start_chat_scopes.append(scope)
        messages = [
            {"role": "system", "content": "SYSTEM PROMPT"},
            {"role": "user", "content": "Here is your student information ..."},
            {"role": "assistant", "content": self._greeting},
        ]
        return self._greeting, messages

    def send_message(self, model, tokenizer, messages, new_message, ledger=None,
                     waiting_on=None, quiz_result=None, scope=None):
        # The tutor's rules are the first row of every real conversation; a code
        # path that reaches the model without them is a bug.
        if not messages or messages[0].get("role") != "system":
            raise AssertionError("send_message called without a leading system prompt")
        # Real Mistral chat templates reject a history that does not alternate
        # user/assistant, so a code path that builds one must fail here too and
        # not only in production. The last row has to be an assistant turn
        # because new_message is appended as the next user turn.
        for position, row in enumerate(messages[1:], start=1):
            expected = "user" if position % 2 == 1 else "assistant"
            role = row.get("role")
            if role != expected:
                raise AssertionError(
                    f"send_message got two {role!r} turns in a row at position "
                    f"{position}; real chat templates (Mistral) require strict "
                    f"alternation (expected {expected!r})"
                )
        if len(messages) > 1 and messages[-1].get("role") != "assistant":
            raise AssertionError(
                f"send_message history ends with a {messages[-1].get('role')!r} "
                f"turn at position {len(messages) - 1}; new_message is appended "
                f"as a user turn, so the last row must be 'assistant'"
            )
        self.send_message_calls.append(new_message)
        # What the view handed over as conversation state. Recorded rather than
        # ignored so a test can assert both reach the adapter.
        self.ledgers_seen.append(list(ledger or []))
        self.waiting_on_seen.append(waiting_on or "")
        self.quiz_results_seen.append(quiz_result or "")
        self.scopes_seen.append(scope)
        updated = list(messages) + [
            {"role": "user", "content": new_message},
            {"role": "assistant", "content": self._reply},
        ]
        return self._reply, updated

    def derive_session_title(self, model, tokenizer, first_message):
        self.derive_title_calls.append(first_message)
        return self._title
