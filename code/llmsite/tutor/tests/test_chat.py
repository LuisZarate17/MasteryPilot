"""Session bootstrap, auto-titling, and graceful degradation.

Two tiers here:

* No mocking at all. tutor.views.chat.model is None on a machine without the
  LLM extras, so every endpoint takes its "Model unavailable" path. Phase 5
  checked that by hand; this pins it.
* Mocked adapter. patch("tutor.views.chat._adapter") is the only seam —
  `get_adapter` is never bound in that namespace, it is re-imported inside
  _adapter() on each call, so patching it there would raise AttributeError.
  Both module globals must be patched too, since every endpoint gates on them.
"""

from unittest import mock
from unittest.mock import patch

from django.urls import reverse
import json
import threading
from pathlib import Path

from ..views import chat
from ..models import Chat as DBChat, Quiz, Session
from ..views.chat import (
    _has_student_message, _is_bootstrap_user_message, _looks_like_topic_change,
)
from ..library import NOT_IN_A_CLASS
from .base import FakeAdapter, MasteryPilotTestCase


class LoadedModel:
    """Context manager installing a fake adapter plus the two globals."""

    def __init__(self, adapter=None):
        self.adapter = adapter or FakeAdapter()
        self._patches = []

    def __enter__(self):
        self._patches = [
            patch("tutor.views.chat.model", object()),
            patch("tutor.views.chat.tokenizer", object()),
            patch("tutor.views.chat._adapter", return_value=self.adapter),
        ]
        for p in self._patches:
            p.start()
        return self.adapter

    def __exit__(self, *exc):
        for p in reversed(self._patches):
            p.stop()
        return False


class UnloadedModel:
    """The inverse of LoadedModel: generation is unavailable.

    Pinning the globals to None is not enough on its own. Every view calls
    ensure_llm_initialized() first, which sees model is None and loads one — so
    a bare patch is overwritten before the view reads it. With the stack
    installed that meant these tests downloaded Qwen3-4B and ran real
    inference, which is why the rag-verify job took eight minutes and returned
    200 where 503 was expected.

    So the adapter's init is made to fail instead. That is the real condition
    being described — a machine where loading weights does not work — and it
    exercises ensure_llm_initialized's own except branch, which is what sets
    both globals back to None.
    """

    def __init__(self):
        self._patches = []

    def __enter__(self):
        failing = mock.Mock()
        failing.init_model.side_effect = RuntimeError("no weights on this machine")
        self._patches = [
            patch("tutor.views.chat.model", None),
            patch("tutor.views.chat.tokenizer", None),
            # Restored on exit, so the failure cooldown this sets off cannot
            # leak into the next test.
            patch("tutor.views.chat._init_failed_at", None),
            patch("tutor.views.chat._adapter", return_value=failing),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in reversed(self._patches):
            p.stop()
        return False


class BootstrapHelperTests(MasteryPilotTestCase):
    def test_the_generated_bootstrap_turn_is_recognised(self):
        self.assertTrue(
            _is_bootstrap_user_message("Here is your student information:\nName: Ada")
        )

    def test_the_pre_consolidation_shape_is_recognised(self):
        """Sessions written by the old adapters used a bare field list."""
        self.assertTrue(
            _is_bootstrap_user_message("Name: Ada\nSchool: WSU\nGrade: 11\nClasses: Math")
        )

    def test_a_real_question_is_not_a_bootstrap_turn(self):
        for text in ("How do fractions work?", "", None, "Name the largest prime."):
            with self.subTest(text=repr(text)):
                self.assertFalse(_is_bootstrap_user_message(text))

    def test_a_session_with_only_a_bootstrap_turn_has_no_student_message(self):
        student = self.make_student("boot_student")
        session = self.make_session(student)
        self.make_chat(session, "user", "Here is your student information:\nName: Ada")
        self.make_chat(session, "assistant", "Hello!")

        self.assertFalse(_has_student_message(session))

    def test_a_typed_message_counts(self):
        student = self.make_student("boot_student2")
        session = self.make_session(student)
        self.make_chat(session, "user", "Here is your student information:\nName: Ada")
        self.make_chat(session, "assistant", "Hello!")
        self.make_chat(session, "user", "How do fractions work?")

        self.assertTrue(_has_student_message(session))


class SessionInitTests(MasteryPilotTestCase):
    """Promotes the throwaway Phase 5 verification script into a real test."""

    def setUp(self):
        school = self.make_school("WSU")
        teacher = self.make_teacher("init_teacher")
        self.student = self.make_student("init_student", school=school, grade="11")
        for course in ("Algebra", "CS"):
            self.enrol(self.student, self.make_section(self.make_course(school, course), teacher))
        self.client.force_login(self.student)
        self.session = self.make_session(self.student)

    def url(self):
        return reverse("api_session_init", args=[self.session.id])

    def test_the_bootstrap_persists_the_system_prompt_and_greeting(self):
        with LoadedModel():
            response = self.client.post(self.url())

        self.assertEqual(response.status_code, 200)
        roles = list(
            DBChat.objects.filter(session=self.session)
            .order_by("created_at", "id")
            .values_list("role", flat=True)
        )
        self.assertEqual(roles, ["system", "user", "assistant"])

    def test_the_greeting_is_returned_to_the_caller(self):
        with LoadedModel(FakeAdapter(greeting="Hi Ada!")):
            response = self.client.post(self.url())

        self.assertEqual(json.loads(response.content)["model_text"], "Hi Ada!")

    def test_the_students_real_profile_reaches_the_model(self):
        """Regression: this path used to hard-code school, grade and classes.

        The tutor was told the student attended a school they did not, in a
        grade they were not in, taking classes they were not taking.
        """
        with LoadedModel() as adapter:
            self.client.post(self.url())

        self.assertEqual(
            adapter.start_chat_calls,
            [{"name": "init_student", "school": "WSU", "grade": "11", "classes": "Algebra, CS"}],
        )

    def test_the_session_becomes_active_for_subsequent_chat(self):
        with LoadedModel():
            self.client.post(self.url())

        self.assertEqual(self.client.session["session_id"], str(self.session.id))

    def test_another_users_session_is_not_found(self):
        other = self.make_student("init_other")
        session = self.make_session(other)

        with LoadedModel():
            response = self.client.post(reverse("api_session_init", args=[session.id]))

        self.assertEqual(response.status_code, 404)

    def test_an_unavailable_model_reports_service_unavailable(self):
        with UnloadedModel():
            response = self.client.post(self.url())

        self.assertEqual(response.status_code, 503)
        self.assertFalse(DBChat.objects.filter(session=self.session).exists())


class NewSessionTests(MasteryPilotTestCase):
    def setUp(self):
        school = self.make_school("WSU")
        teacher = self.make_teacher("new_teacher")
        self.student = self.make_student("new_student", school=school, grade="12")
        self.enrol(self.student, self.make_section(self.make_course(school, "Calculus"), teacher))
        self.client.force_login(self.student)

    def post(self, **body):
        return self.client.post(
            reverse("api_new_session"),
            data=json.dumps(body),
            content_type="application/json",
        )

    def test_a_session_is_created_and_bootstrapped(self):
        with LoadedModel():
            response = self.post(title="Fractions")

        self.assertEqual(response.status_code, 200)
        session = Session.objects.get(owner=self.student)
        self.assertEqual(session.title, "Fractions")
        self.assertEqual(DBChat.objects.filter(session=session).count(), 3)

    def test_the_default_title_is_used_when_none_is_given(self):
        with LoadedModel():
            self.post()

        self.assertEqual(Session.objects.get(owner=self.student).title, "New session")

    def test_the_profile_reaches_the_model(self):
        with LoadedModel() as adapter:
            self.post()

        self.assertEqual(adapter.start_chat_calls[0]["school"], "WSU")
        self.assertEqual(adapter.start_chat_calls[0]["classes"], "Calculus")

    def test_a_user_without_a_student_profile_cannot_start_a_chat(self):
        # Every chat is in a class, and a user with no profile is in none.
        staff = self.make_user("no_profile")
        self.client.force_login(staff)

        with LoadedModel():
            response = self.post()

        self.assertEqual(response.status_code, 400)
        self.assertEqual(json.loads(response.content)["error"], NOT_IN_A_CLASS)
        self.assertFalse(Session.objects.filter(owner=staff).exists())

    def test_an_unavailable_model_creates_no_session(self):
        """A session with no system prompt would run the model unconstrained."""
        with UnloadedModel():
            response = self.post(title="Offline")

        self.assertEqual(response.status_code, 503)
        self.assertFalse(json.loads(response.content)["ok"])
        self.assertFalse(Session.objects.filter(owner=self.student).exists())

    def test_a_start_chat_failure_is_reported_not_raised(self):
        adapter = FakeAdapter()
        adapter.start_chat = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))

        with LoadedModel(adapter):
            response = self.post()

        self.assertEqual(response.status_code, 503)
        self.assertFalse(Session.objects.filter(owner=self.student).exists())
        self.assertNotIn("boom", response.content.decode())

    def test_a_malformed_body_is_rejected(self):
        response = self.client.post(
            reverse("api_new_session"), data="not json", content_type="application/json"
        )

        self.assertEqual(response.status_code, 400)


class ChatTests(MasteryPilotTestCase):
    def setUp(self):
        self.student = self.make_student("chat_student")
        self.client.force_login(self.student)
        self.session = self.make_session(self.student)
        self.set_active_session(self.session)
        self.bootstrap_session(self.session)

    def send(self, message):
        return self.client.post(
            reverse("api_chat"),
            data=json.dumps({"message": message}),
            content_type="application/json",
        )

    def test_the_exchange_is_persisted(self):
        with LoadedModel(FakeAdapter(reply="Subtract three.")):
            response = self.send("How do I solve x + 3 = 8?")

        self.assertEqual(response.status_code, 200)
        messages = list(
            DBChat.objects.filter(session=self.session)
            .order_by("created_at", "id")
            .values_list("role", "message")
        )
        self.assertEqual(
            messages[3:],  # after the three bootstrap rows
            [("user", "How do I solve x + 3 = 8?"), ("assistant", "Subtract three.")],
        )

    def test_the_step_taught_is_recorded_on_the_session(self):
        with LoadedModel(FakeAdapter(reply="Subtract 7 from both sides. What is 15 / 3?")):
            self.send("How do I solve 3x + 7 = 22?")

        self.session.refresh_from_db()
        self.assertEqual(
            self.session.progress_ledger, ["Subtract 7 from both sides."]
        )

    def test_the_recorded_steps_are_handed_back_on_the_next_turn(self):
        """The point of the ledger: the tutor is told where it is."""
        with LoadedModel(FakeAdapter(reply="Subtract 7 from both sides.")):
            self.send("How do I solve 3x + 7 = 22?")

        adapter = FakeAdapter(reply="Now divide by 3.")
        with LoadedModel(adapter):
            self.send("15")

        self.assertEqual(adapter.ledgers_seen, [["Subtract 7 from both sides."]])

    def test_the_first_turn_of_a_session_carries_an_empty_ledger(self):
        adapter = FakeAdapter(reply="Subtract 7.")
        with LoadedModel(adapter):
            self.send("How do I solve 3x + 7 = 22?")

        self.assertEqual(adapter.ledgers_seen, [[]])

    def test_a_quiz_reply_is_not_recorded_as_a_step(self):
        """A quiz is not a step, and its JSON would be noise in the ledger."""
        quiz = ('{"test": {"q1": {"question": "2+2?", "type": "multiple-choice",'
                ' "answers": ["4", "5"], "correct": "0"}}}')
        with LoadedModel(FakeAdapter(reply=quiz)):
            self.send("Give me a quiz.")

        self.session.refresh_from_db()
        self.assertEqual(self.session.progress_ledger, [])

    def test_a_failed_turn_records_nothing(self):
        with UnloadedModel():
            self.send("How do I solve 3x + 7 = 22?")

        self.session.refresh_from_db()
        self.assertEqual(self.session.progress_ledger, [])

    def test_abandoning_the_problem_clears_the_recorded_steps(self):
        """Otherwise the tutor keeps teaching the problem the student left.

        Measured: with the ledger and without this, abandon-and-switch fell
        from 2 clean runs in 3 to 1 in 5, stalling on the old problem.
        """
        self.session.progress_ledger = ["Subtract 7 from both sides."]
        self.session.save(update_fields=["progress_ledger"])

        adapter = FakeAdapter(reply="Start with the multiplication.")
        with LoadedModel(adapter):
            self.send("Actually forget that, can you help me with 7 + 2 * 3 instead?")

        self.assertEqual(adapter.ledgers_seen, [[]])
        self.session.refresh_from_db()
        self.assertEqual(
            self.session.progress_ledger, ["Start with the multiplication."]
        )

    def test_a_repeated_reply_is_regenerated_once(self):
        """The tutor's commonest measured failure is re-sending its last turn."""
        DBChat.objects.create(
            session=self.session, role="user", message="Can you help with 7 + 2 * 3?",
        )
        DBChat.objects.create(
            session=self.session, role="assistant",
            message="What is the next step in solving 7 + 2 * 3?",
        )

        class Repeating(FakeAdapter):
            """Stalls first, helps when nudged."""

            def send_message(self, model, tokenizer, messages, new_message, ledger=None, waiting_on=None,
                             quiz_result=None, scope=None):
                self.send_message_calls.append(new_message)
                self.ledgers_seen.append(list(ledger or []))
                self.waiting_on_seen.append(waiting_on or "")
                if "Note to the assistant" in new_message:
                    reply = "Multiply 2 by 3 first. What does that give you?"
                else:
                    reply = "What is the next step in solving 7 + 2 * 3?"
                return reply, list(messages)

        adapter = Repeating()
        with LoadedModel(adapter):
            response = self.send("What do I do first?")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["model_text"],
            "Multiply 2 by 3 first. What does that give you?",
        )
        self.assertEqual(len(adapter.send_message_calls), 2)

    def test_the_nudge_never_reaches_the_database(self):
        """It is a note to the model, not something the student typed."""
        DBChat.objects.create(
            session=self.session, role="user", message="Help me with this.",
        )
        DBChat.objects.create(
            session=self.session, role="assistant", message="Same reply.",
        )

        class Stubborn(FakeAdapter):
            def send_message(self, model, tokenizer, messages, new_message, ledger=None, waiting_on=None,
                             quiz_result=None, scope=None):
                self.send_message_calls.append(new_message)
                self.ledgers_seen.append(list(ledger or []))
                self.waiting_on_seen.append(waiting_on or "")
                return "Same reply.", list(messages)

        with LoadedModel(Stubborn()):
            self.send("What do I do first?")

        stored = list(
            DBChat.objects.filter(session=self.session, role="user")
            .values_list("message", flat=True)
        )
        self.assertIn("What do I do first?", stored)
        for message in stored:
            self.assertNotIn("Note to the assistant", message)

    def test_a_quiz_request_never_triggers_both_retries(self):
        """At most one regeneration per message, so worst case stays bounded.

        A repeated prose reply to "quiz me" is already an unparseable quiz, so
        the quiz retry covers it — and the stall nudge asks for a tutoring step,
        which steers the model away from the JSON the quiz retry wants.
        """
        DBChat.objects.create(
            session=self.session, role="user", message="Help me with this.",
        )
        DBChat.objects.create(
            session=self.session, role="assistant", message="Same reply.",
        )

        adapter = FakeAdapter(reply="Same reply.")
        with LoadedModel(adapter):
            self.send("Can you quiz me on fractions?")

        self.assertEqual(len(adapter.send_message_calls), 2)
        for sent in adapter.send_message_calls:
            self.assertNotIn("Note to the assistant", sent)

    def test_a_normal_reply_is_not_regenerated(self):
        DBChat.objects.create(
            session=self.session, role="user", message="Solve 3x + 7 = 22.",
        )
        DBChat.objects.create(
            session=self.session, role="assistant", message="Subtract 7 from both sides.",
        )

        adapter = FakeAdapter(reply="Now divide both sides by 3.")
        with LoadedModel(adapter):
            self.send("15")

        self.assertEqual(len(adapter.send_message_calls), 1)

    def test_an_ordinary_turn_keeps_the_recorded_steps(self):
        self.session.progress_ledger = ["Subtract 7 from both sides."]
        self.session.save(update_fields=["progress_ledger"])

        adapter = FakeAdapter(reply="Now divide by 3.")
        with LoadedModel(adapter):
            self.send("15")

        self.assertEqual(adapter.ledgers_seen, [["Subtract 7 from both sides."]])

    def test_an_empty_message_is_rejected(self):
        self.assertEqual(self.send("   ").status_code, 400)

    def test_chatting_without_an_active_session_is_rejected(self):
        s = self.client.session
        s.pop("session_id", None)
        s.save()

        self.assertEqual(self.send("hello").status_code, 400)

    def test_an_unavailable_model_does_not_persist_an_assistant_turn(self):
        with UnloadedModel():
            response = self.send("hello")

        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content)
        self.assertTrue(payload["error"])
        self.assertIn("Model unavailable", payload["model_text"])
        roles = list(
            DBChat.objects.filter(session=self.session)
            .order_by("created_at", "id")
            .values_list("role", flat=True)
        )
        self.assertEqual(roles[3:], [])  # a failed reply saves nothing

    def test_a_quiz_reply_is_captured_as_an_active_quiz(self):
        quiz = '{"test": {"q1": {"question": "2+2?", "answers": ["4"], "correct": "0"}}}'

        with LoadedModel(FakeAdapter(reply=quiz)):
            self.send("Give me a quiz")

        self.assertEqual(Quiz.objects.filter(session=self.session, status="active").count(), 1)

    def test_a_plain_reply_creates_no_quiz(self):
        with LoadedModel(FakeAdapter(reply="Fractions divide a whole.")):
            self.send("Explain fractions")

        self.assertFalse(Quiz.objects.filter(session=self.session).exists())


class AutoTitleTests(MasteryPilotTestCase):
    """Auto-titling had never actually run before Phase 5 fixed the guard."""

    def setUp(self):
        self.student = self.make_student("title_student")
        self.client.force_login(self.student)
        self.session = self.make_session(self.student, title="New session")
        self.set_active_session(self.session)

    def send(self, message):
        return self.client.post(
            reverse("api_chat"),
            data=json.dumps({"message": message}),
            content_type="application/json",
        )

    def bootstrap(self):
        self.make_chat(self.session, "system", "SYSTEM PROMPT")
        self.make_chat(self.session, "user", "Here is your student information:\nName: Ada")
        self.make_chat(self.session, "assistant", "Hello!")

    def test_the_first_typed_message_titles_the_session(self):
        self.bootstrap()

        with LoadedModel(FakeAdapter(title="Fractions")):
            response = self.send("How do fractions work?")

        self.session.refresh_from_db()
        self.assertEqual(self.session.title, "Fractions")
        self.assertEqual(json.loads(response.content)["session_title"], "Fractions")

    def test_the_bootstrap_turn_alone_does_not_block_titling(self):
        """The old guard counted the bootstrap turn as the student's first
        message, so this condition was false on every request and titling
        never ran at all."""
        self.bootstrap()

        with LoadedModel(FakeAdapter(title="Algebra")) as adapter:
            self.send("Teach me algebra")

        self.assertEqual(adapter.derive_title_calls, ["Teach me algebra"])

    def test_a_second_message_does_not_retitle(self):
        self.bootstrap()
        self.make_chat(self.session, "user", "An earlier real question")

        with LoadedModel(FakeAdapter(title="Should Not Apply")):
            self.send("A follow-up")

        self.session.refresh_from_db()
        self.assertEqual(self.session.title, "New session")

    def test_a_custom_title_is_left_alone(self):
        self.session.title = "My own title"
        self.session.save(update_fields=["title"])
        self.bootstrap()

        with LoadedModel(FakeAdapter(title="Derived")):
            self.send("First question")

        self.session.refresh_from_db()
        self.assertEqual(self.session.title, "My own title")

    def test_an_empty_derived_title_leaves_the_default(self):
        self.bootstrap()

        with LoadedModel(FakeAdapter(title="")):
            response = self.send("gibberish asdf")

        self.session.refresh_from_db()
        self.assertEqual(self.session.title, "New session")
        self.assertNotIn("session_title", json.loads(response.content))


class SessionManagementTests(MasteryPilotTestCase):
    def setUp(self):
        self.student = self.make_student("mgmt_student")
        self.client.force_login(self.student)
        self.session = self.make_session(self.student, title="Original")

    def test_a_session_can_be_renamed(self):
        response = self.client.post(
            reverse("api_rename_session", args=[self.session.id]),
            data=json.dumps({"title": "Renamed"}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        self.session.refresh_from_db()
        self.assertEqual(self.session.title, "Renamed")

    def test_a_session_can_be_deleted(self):
        response = self.client.delete(reverse("api_delete_session", args=[self.session.id]))

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Session.objects.filter(id=self.session.id).exists())

    def test_deleting_a_session_removes_its_messages(self):
        self.make_chat(self.session, "user", "hello")

        self.client.delete(reverse("api_delete_session", args=[self.session.id]))

        self.assertFalse(DBChat.objects.filter(session_id=self.session.id).exists())

    def test_selecting_a_session_makes_it_active(self):
        response = self.client.post(reverse("api_select_session", args=[self.session.id]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.session["session_id"], str(self.session.id))

    def test_reset_clears_the_active_session(self):
        self.set_active_session(self.session)

        self.client.post(reverse("api_reset"))

        self.assertNotIn("session_id", self.client.session)


class RepeatedQuizRegenerationTests(MasteryPilotTestCase):
    """A second quiz request must not hand back the first quiz.

    Complements the unit tests on _is_duplicate_quiz in test_quiz.py: these run
    the whole api_chat path, so they also pin that the variety nudge is sent to
    the model, never stored, and that exactly one regeneration happens.
    """

    QUIZ_A = ('{"test": {"q1": {"question": "What is 2 + 2?", "type": "multiple-choice",'
              ' "answers": ["4", "5"], "correct": "0"}}}')
    QUIZ_B = ('{"test": {"q1": {"question": "What is 9 - 4?", "type": "multiple-choice",'
              ' "answers": ["5", "6"], "correct": "0"}}}')

    def setUp(self):
        self.student = self.make_student("quiz_repeat_student")
        self.client.force_login(self.student)
        self.session = self.make_session(self.student)
        self.set_active_session(self.session)
        self.bootstrap_session(self.session)

    def send(self, message="quiz me"):
        return self.client.post(
            reverse("api_chat"),
            data=json.dumps({"message": message}),
            content_type="application/json",
        )

    def adapter_returning(self, *replies):
        """A FakeAdapter that returns *replies* in order, repeating the last."""
        outer = self

        class Scripted(FakeAdapter):
            def send_message(self, model, tokenizer, messages, new_message,
                             ledger=None, waiting_on=None, quiz_result=None, scope=None):
                self.send_message_calls.append(new_message)
                self.ledgers_seen.append(list(ledger or []))
                index = min(len(self.send_message_calls) - 1, len(replies) - 1)
                return replies[index], list(messages)

        del outer
        return Scripted()

    def test_a_repeated_quiz_is_regenerated(self):
        self.make_quiz(self.session, json.loads(self.QUIZ_A)["test"])

        adapter = self.adapter_returning(self.QUIZ_A, self.QUIZ_B)
        with LoadedModel(adapter):
            response = self.send()

        self.assertEqual(response.status_code, 200)
        self.assertIn("What is 9 - 4?", response.json()["model_text"])
        self.assertEqual(len(adapter.send_message_calls), 2)

    def test_the_variety_nudge_is_sent_to_the_model(self):
        self.make_quiz(self.session, json.loads(self.QUIZ_A)["test"])

        adapter = self.adapter_returning(self.QUIZ_A, self.QUIZ_B)
        with LoadedModel(adapter):
            self.send()

        self.assertIn("already asked", adapter.send_message_calls[1])

    def test_the_nudge_is_never_stored_as_something_the_student_typed(self):
        self.make_quiz(self.session, json.loads(self.QUIZ_A)["test"])

        adapter = self.adapter_returning(self.QUIZ_A, self.QUIZ_B)
        with LoadedModel(adapter):
            self.send("quiz me again")

        stored = list(
            DBChat.objects.filter(session=self.session, role="user")
            .values_list("message", flat=True)
        )
        self.assertIn("quiz me again", stored)
        self.assertFalse([m for m in stored if "Note to the assistant" in m])

    def test_a_fresh_quiz_is_not_regenerated(self):
        """The common path costs nothing extra."""
        self.make_quiz(self.session, json.loads(self.QUIZ_A)["test"])

        adapter = self.adapter_returning(self.QUIZ_B)
        with LoadedModel(adapter):
            response = self.send()

        self.assertEqual(len(adapter.send_message_calls), 1)
        self.assertIn("What is 9 - 4?", response.json()["model_text"])

    def test_a_stubborn_repeat_is_still_delivered(self):
        """Better a repeated quiz the student can answer than prose they cannot."""
        self.make_quiz(self.session, json.loads(self.QUIZ_A)["test"])

        adapter = self.adapter_returning(self.QUIZ_A, self.QUIZ_A)
        with LoadedModel(adapter):
            response = self.send()

        self.assertEqual(response.status_code, 200)
        self.assertIn("What is 2 + 2?", response.json()["model_text"])
        self.assertEqual(len(adapter.send_message_calls), 2, "must not retry twice")

    def test_the_first_quiz_of_a_session_is_never_regenerated(self):
        adapter = self.adapter_returning(self.QUIZ_A)
        with LoadedModel(adapter):
            response = self.send()

        self.assertEqual(len(adapter.send_message_calls), 1)
        self.assertIn("What is 2 + 2?", response.json()["model_text"])


class UnusableQuizReplyTests(MasteryPilotTestCase):
    """A quiz the server cannot grade must never reach the student as a quiz.

    Such a reply used to be saved as an assistant message and sent on, with no
    Quiz row behind it. The card then graded against whatever quiz was still
    active (an older one the student had skipped), or against none.
    """

    BAD = ('{"test": {"q1": {"question": "What is 2 + 2?", "type": "multiple-choice",'
           ' "answers": ["4", "5"], "correct": "7"}}}')  # `correct` out of range
    NO_TEXT = ('{"test": {"q1": {"type": "multiple-choice",'
               ' "answers": ["4", "5"], "correct": "0"}}}')
    GOOD = ('{"test": {"q1": {"question": "What is 3 + 3?", "type": "multiple-choice",'
            ' "answers": ["6", "7"], "correct": "0"}}}')
    OLDER = {"q1": {"question": "What is 9 - 4?", "type": "multiple-choice",
                    "answers": ["5", "6"], "correct": "0"}}

    def setUp(self):
        self.student = self.make_student("unusable_quiz_student")
        self.client.force_login(self.student)
        self.session = self.make_session(self.student)
        self.set_active_session(self.session)
        self.bootstrap_session(self.session)

    def send(self, adapter, message="quiz me"):
        with LoadedModel(adapter):
            return self.client.post(
                reverse("api_chat"),
                data=json.dumps({"message": message}),
                content_type="application/json",
            )

    @staticmethod
    def replying(*replies):
        class Scripted(FakeAdapter):
            def send_message(self, model, tokenizer, messages, new_message,
                             ledger=None, waiting_on=None, quiz_result=None, scope=None):
                self.send_message_calls.append(new_message)
                self.ledgers_seen.append(list(ledger or []))
                index = min(len(self.send_message_calls) - 1, len(replies) - 1)
                return replies[index], list(messages)

        return Scripted()

    def assertFailedQuiz(self, response):
        body = response.json()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body.get("error"))
        self.assertEqual(body["model_text"], chat.QUIZ_FAILED_MESSAGE)
        self.assertIsNone(chat._parse_quiz_json(body["model_text"]))

    def test_a_quiz_that_fails_twice_is_a_failed_reply(self):
        adapter = self.replying(self.BAD, self.BAD)

        response = self.send(adapter)

        self.assertFailedQuiz(response)
        self.assertEqual(len(adapter.send_message_calls), 2, "still only one retry")

    def test_a_failed_quiz_saves_nothing(self):
        before = DBChat.objects.filter(session=self.session).count()

        self.send(self.replying(self.BAD, self.BAD))

        self.assertEqual(DBChat.objects.filter(session=self.session).count(), before)
        self.assertFalse(Quiz.objects.filter(session=self.session).exists())

    def test_an_older_active_quiz_is_left_alone(self):
        older = self.make_quiz(self.session, self.OLDER)

        self.send(self.replying(self.BAD, self.BAD))

        older.refresh_from_db()
        self.assertEqual(older.status, "active")
        self.assertEqual(Quiz.objects.filter(session=self.session).count(), 1)

    def test_a_quiz_with_no_question_text_is_caught_too(self):
        self.assertFailedQuiz(self.send(self.replying(self.NO_TEXT, self.NO_TEXT)))

    def test_a_request_the_quiz_matcher_misses_is_caught_too(self):
        """No retry runs for it, so the check cannot live in the retry."""
        adapter = self.replying(self.BAD)

        response = self.send(adapter, "give me some problems")

        self.assertFailedQuiz(response)
        self.assertEqual(len(adapter.send_message_calls), 1)

    def test_a_broken_quiz_then_prose_is_still_a_failed_quiz(self):
        """The broken quiz is not sent just because the retry was not a quiz."""
        self.assertFailedQuiz(
            self.send(self.replying(self.BAD, "Sure! Which topic would you like?")))

    def test_one_good_question_beside_a_stray_entry_is_still_a_failed_quiz(self):
        """The client draws the good question as a card; the server cannot grade it."""
        mixed = ('{"test": {"q1": {"question": "What is 3 + 3?", "type": "multiple-choice",'
                 ' "answers": ["6", "7"], "correct": "0"}, "note": "good luck"}}')

        self.assertFailedQuiz(self.send(self.replying(mixed, mixed)))

    def test_a_good_retry_is_still_delivered(self):
        adapter = self.replying(self.BAD, self.GOOD)

        response = self.send(adapter)

        body = response.json()
        self.assertNotIn("error", body)
        self.assertIn("What is 3 + 3?", body["model_text"])
        self.assertEqual(Quiz.objects.filter(session=self.session, status="active").count(), 1)

    def test_prose_twice_is_still_an_ordinary_reply(self):
        """No quiz was attempted, so this is not the quiz failure."""
        response = self.send(self.replying("Sure! Which topic?", "What subject?"))

        body = response.json()
        self.assertNotIn("error", body)
        self.assertEqual(body["model_text"], "Sure! Which topic?")

    def test_json_in_an_explanation_is_not_a_failed_quiz(self):
        """Only something the client would draw as a card of questions counts.

        These match the loose quiz-shaped check, but none holds a question
        entry, so the client shows them as text and the student is not failed.
        """
        for reply in ('{"question": "why"}', 'Example: {"quote": "hi", "q": 3}'):
            with self.subTest(reply=reply):
                body = self.send(self.replying(reply), "what is JSON?").json()

                self.assertNotIn("error", body)


class LazyModelLoadTests(MasteryPilotTestCase):
    """The model loads once, from one thread at a time, and a failure backs off."""

    def setUp(self):
        for name in ("model", "tokenizer"):
            patcher = patch(f"tutor.views.chat.{name}", None)
            patcher.start()
            self.addCleanup(patcher.stop)
        chat._init_failed_at = None
        self.addCleanup(setattr, chat, "_init_failed_at", None)

    def test_two_threads_arriving_together_load_the_model_once(self):
        entered = threading.Event()
        release = threading.Event()
        calls = []

        def slow_init():
            calls.append(threading.current_thread().name)
            entered.set()
            release.wait(timeout=5)
            return "the-model", "the-tokenizer"

        adapter = mock.Mock()
        adapter.init_model.side_effect = slow_init
        seen = []

        def request():
            chat.ensure_llm_initialized()
            seen.append((chat.model, chat.tokenizer))

        with patch("tutor.views.chat._adapter", return_value=adapter):
            first = threading.Thread(target=request, name="first")
            second = threading.Thread(target=request, name="second")
            first.start()
            self.assertTrue(entered.wait(timeout=5))
            second.start()
            # Long enough for the second thread to reach the lock (or, with no
            # lock, to start a second load) before the first finishes.
            second.join(timeout=0.3)
            release.set()
            first.join(timeout=5)
            second.join(timeout=5)

        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual(adapter.init_model.call_count, 1)
        self.assertEqual(seen, [("the-model", "the-tokenizer")] * 2)

    def test_a_failed_load_is_not_retried_straight_away(self):
        adapter = mock.Mock()
        adapter.init_model.side_effect = RuntimeError("no GPU")

        with patch("tutor.views.chat._adapter", return_value=adapter),                 self.assertLogs("tutor.views.chat", level="ERROR"):
            chat.ensure_llm_initialized()
            chat.ensure_llm_initialized()

        self.assertEqual(adapter.init_model.call_count, 1)
        self.assertIsNone(chat.model)
        self.assertIsNone(chat.tokenizer)
        self.assertIsNotNone(chat._init_failed_at)

    def test_a_failed_load_is_retried_after_the_cooldown(self):
        adapter = mock.Mock()
        adapter.init_model.side_effect = RuntimeError("no GPU")

        with patch("tutor.views.chat._adapter", return_value=adapter),                 self.assertLogs("tutor.views.chat", level="ERROR"):
            chat.ensure_llm_initialized()
            failed_at = chat._init_failed_at

            with patch(
                "tutor.views.chat.time.monotonic",
                return_value=failed_at + chat.INIT_RETRY_SECONDS - 1,
            ):
                chat.ensure_llm_initialized()
            self.assertEqual(adapter.init_model.call_count, 1)

            with patch(
                "tutor.views.chat.time.monotonic",
                return_value=failed_at + chat.INIT_RETRY_SECONDS + 1,
            ):
                chat.ensure_llm_initialized()
            self.assertEqual(adapter.init_model.call_count, 2)

    def test_a_later_success_clears_the_failure(self):
        adapter = mock.Mock()
        adapter.init_model.side_effect = [RuntimeError("no GPU"), ("m", "t")]

        with patch("tutor.views.chat._adapter", return_value=adapter),                 self.assertLogs("tutor.views.chat", level="ERROR"):
            chat.ensure_llm_initialized()
            failed_at = chat._init_failed_at
            with patch(
                "tutor.views.chat.time.monotonic",
                return_value=failed_at + chat.INIT_RETRY_SECONDS + 1,
            ):
                chat.ensure_llm_initialized()

        self.assertEqual((chat.model, chat.tokenizer), ("m", "t"))
        self.assertIsNone(chat._init_failed_at)

    def test_a_loaded_model_is_not_loaded_again(self):
        adapter = mock.Mock()
        adapter.init_model.return_value = ("m", "t")

        with patch("tutor.views.chat._adapter", return_value=adapter):
            chat.ensure_llm_initialized()
            chat.ensure_llm_initialized()

        self.assertEqual(adapter.init_model.call_count, 1)

    def test_opening_the_chat_page_does_not_load_the_model(self):
        student = self.make_student("page_student")
        self.client.force_login(student)
        adapter = mock.Mock()

        with patch("tutor.views.chat._adapter", return_value=adapter):
            response = self.client.get(reverse("chat"))

        self.assertEqual(response.status_code, 200)
        adapter.init_model.assert_not_called()

    def test_a_new_session_during_the_cooldown_reports_the_tutor_unavailable(self):
        teacher = self.make_teacher("cooldown_teacher")
        student = self.make_student("cooldown_student", teacher=teacher.teacherprofile)
        self.client.force_login(student)
        adapter = mock.Mock()
        chat._init_failed_at = chat.time.monotonic()

        with patch("tutor.views.chat._adapter", return_value=adapter):
            response = self.client.post(
                reverse("api_new_session"),
                data=json.dumps({"title": "Offline"}),
                content_type="application/json",
            )

        self.assertEqual(response.status_code, 503)
        self.assertIn("unavailable", response.json()["error"])
        adapter.init_model.assert_not_called()
        adapter.start_chat.assert_not_called()
        self.assertFalse(Session.objects.filter(owner=student).exists())


def _quiz_text(test):
    return json.dumps({"test": test})


class QuizResultHandoffTests(MasteryPilotTestCase):
    """Grading writes no Chat row, so the tutor is told the score on the next turn."""

    def setUp(self):
        self.student = self.make_student("quiz_result_student")
        self.client.force_login(self.student)
        self.session = self.make_session(self.student)
        self.set_active_session(self.session)
        self.bootstrap_session(self.session)

    def send(self, message="How did I do?"):
        return self.client.post(
            reverse("api_chat"),
            data=json.dumps({"message": message}),
            content_type="application/json",
        )

    def give_quiz(self, status="active"):
        test = {
            "q1": self.mc_question("What is 2 + 2?", ["4", "5", "6", "7"], "0"),
            "q2": self.mc_question("What is 3 + 4?", ["5", "6", "7", "8"], "2"),
        }
        self.make_chat(self.session, "user", "Can you quiz me?")
        self.make_chat(self.session, "assistant", _quiz_text(test))
        return self.make_quiz(self.session, test, status=status)

    def grade(self, answers):
        return self.client.post(
            reverse("api_grade_quiz"),
            data=json.dumps({"answers": answers}),
            content_type="application/json",
        )

    def test_the_score_and_the_missed_question_reach_the_tutor(self):
        self.give_quiz()
        self.assertEqual(self.grade({"q1": "1", "q2": "2"}).status_code, 200)

        adapter = FakeAdapter()
        with LoadedModel(adapter):
            self.send()

        result = adapter.quiz_results_seen[0]
        self.assertIn("1 of 2", result)
        self.assertNotIn("1.0", result)
        self.assertIn("What is 3 + 4?", result)
        self.assertIn("They answered 6", result)
        self.assertIn("the correct answer is 7", result)
        self.assertNotIn("What is 2 + 2?", result)
        self.assertNotIn("every question correctly", result)

    def test_a_blank_answer_is_described_as_left_blank(self):
        self.give_quiz()
        self.grade({"q1": "1", "q2": ""})

        adapter = FakeAdapter()
        with LoadedModel(adapter):
            self.send()

        self.assertIn("They left it blank", adapter.quiz_results_seen[0])

    def test_a_perfect_score_says_so(self):
        self.give_quiz()
        self.grade({"q1": "1", "q2": "3"})

        adapter = FakeAdapter()
        with LoadedModel(adapter):
            self.send()

        result = adapter.quiz_results_seen[0]
        self.assertIn("2 of 2", result)
        self.assertIn("every question correctly", result)
        self.assertNotIn("got these wrong", result)

    def test_a_quiz_not_yet_graded_hands_over_nothing(self):
        self.give_quiz(status="active")

        adapter = FakeAdapter()
        with LoadedModel(adapter):
            self.send()

        self.assertEqual(adapter.quiz_results_seen, [""])

    def test_the_result_is_handed_over_once(self):
        self.give_quiz()
        self.grade({"q1": "1", "q2": "2"})

        adapter = FakeAdapter(reply="You scored 1 of 2.")
        with LoadedModel(adapter):
            self.send("How did I do?")
            self.send("Thanks, what next?")

        self.assertIn("1 of 2", adapter.quiz_results_seen[0])
        self.assertEqual(adapter.quiz_results_seen[1], "")

    def test_the_summary_is_not_saved_as_a_chat_row(self):
        self.give_quiz()
        self.grade({"q1": "1", "q2": "2"})
        before = DBChat.objects.filter(session=self.session).count()

        with LoadedModel(FakeAdapter(reply="You scored 1 of 2.")):
            self.send("How did I do?")

        rows = list(DBChat.objects.filter(session=self.session).order_by("created_at", "id"))
        self.assertEqual(len(rows), before + 2)
        self.assertEqual([r.role for r in rows][-2:], ["user", "assistant"])
        for row in rows:
            self.assertNotIn("has just submitted the quiz", row.message)

    def test_a_failure_building_the_summary_returns_nothing(self):
        self.give_quiz()
        self.grade({"q1": "1", "q2": "2"})

        with patch("tutor.views.chat.Quiz.objects") as objects:
            objects.filter.side_effect = RuntimeError("db")
            self.assertEqual(chat._quiz_result_summary(self.session), "")

    def test_the_ledger_message_carries_a_quiz_result_on_its_own(self):
        import languagemodel

        message = languagemodel.build_ledger_message(
            [], "", quiz_result="The student scored 1 of 2."
        )

        self.assertIn("The student scored 1 of 2.", message)
        self.assertEqual(languagemodel.build_ledger_message([], ""), "")


class TopicChangeTests(MasteryPilotTestCase):
    """Ordinary words must not wipe the step ledger mid-problem."""

    def test_ordinary_phrases_are_not_a_topic_change(self):
        for text in (
            "Should I add instead of subtract?",
            "ok let's do the next step",
        ):
            with self.subTest(text=text):
                self.assertFalse(_looks_like_topic_change(text))

    def test_real_topic_changes_still_are(self):
        for text in (
            "never mind, new problem",
            "let's change the topic",
            "Actually forget that, can you help me with 7 + 2 * 3 instead?",
        ):
            with self.subTest(text=text):
                self.assertTrue(_looks_like_topic_change(text))

    def test_an_ordinary_message_keeps_the_ledger_end_to_end(self):
        student = self.make_student("topic_student")
        self.client.force_login(student)
        session = self.make_session(student)
        self.set_active_session(session)
        self.bootstrap_session(session)
        session.progress_ledger = ["Subtract 7 from both sides."]
        session.save(update_fields=["progress_ledger"])

        adapter = FakeAdapter(reply="Now divide by 3.")
        with LoadedModel(adapter):
            self.client.post(
                reverse("api_chat"),
                data=json.dumps({"message": "Should I add instead of subtract?"}),
                content_type="application/json",
            )

        self.assertEqual(adapter.ledgers_seen, [["Subtract 7 from both sides."]])
        session.refresh_from_db()
        self.assertEqual(
            session.progress_ledger,
            ["Subtract 7 from both sides.", "Now divide by 3."],
        )


class FailedReplyTests(MasteryPilotTestCase):
    """A failed reply saves nothing, so a retry does not stack user turns."""

    def setUp(self):
        self.student = self.make_student("failed_student")
        self.client.force_login(self.student)
        self.session = self.make_session(self.student, title="New session")
        self.set_active_session(self.session)
        self.bootstrap_session(self.session)
        self.baseline = DBChat.objects.filter(session=self.session).count()

    def send(self, message="How do fractions work?"):
        return self.client.post(
            reverse("api_chat"),
            data=json.dumps({"message": message}),
            content_type="application/json",
        )

    def new_rows(self):
        return list(
            DBChat.objects.filter(session=self.session)
            .order_by("created_at", "id")
            .values_list("role", "message")
        )[self.baseline:]

    def unavailable(self):
        return (
            patch("tutor.views.chat.model", None),
            patch("tutor.views.chat.tokenizer", None),
            patch("tutor.views.chat.ensure_llm_initialized"),
        )

    def test_an_unavailable_model_saves_no_rows_however_often_it_is_retried(self):
        p1, p2, p3 = self.unavailable()
        with p1, p2, p3:
            for _ in range(3):
                response = self.send()
                self.assertTrue(response.json()["error"])

        self.assertEqual(self.new_rows(), [])

    def test_a_failed_reply_does_not_run_auto_titling(self):
        p1, p2, p3 = self.unavailable()
        with p1, p2, p3, patch("tutor.views.chat._derive_session_title") as derive:
            self.send()

        derive.assert_not_called()
        self.session.refresh_from_db()
        self.assertEqual(self.session.title, "New session")

    def test_a_later_success_saves_one_exchange_and_titles_the_session(self):
        p1, p2, p3 = self.unavailable()
        with p1, p2, p3:
            self.send()
            self.send()

        adapter = FakeAdapter(reply="A fraction is a part of a whole.", title="Fractions")
        with LoadedModel(adapter):
            response = self.send()

        self.assertNotIn("error", response.json())
        self.assertEqual(
            self.new_rows(),
            [
                ("user", "How do fractions work?"),
                ("assistant", "A fraction is a part of a whole."),
            ],
        )
        self.assertEqual(adapter.derive_title_calls, ["How do fractions work?"])
        self.session.refresh_from_db()
        self.assertEqual(self.session.title, "Fractions")

    def test_a_generation_error_saves_no_user_row(self):
        class Exploding(FakeAdapter):
            def send_message(self, *args, **kwargs):
                raise RuntimeError("out of memory")

        adapter = Exploding()
        with LoadedModel(adapter):
            response = self.send()

        self.assertTrue(response.json()["error"])
        self.assertEqual(self.new_rows(), [])
        self.assertEqual(adapter.derive_title_calls, [])

    def test_the_chat_page_puts_a_failed_message_back_in_the_input(self):
        source = (
            Path(__file__).resolve().parents[1] / "templates" / "chat.html"
        ).read_text(encoding="utf-8")

        self.assertIn("failSend(data.model_text ||", source)
        self.assertIn("const restored = restoreMessage();", source)
        self.assertIn("if (chatInput.value) return false;", source)
        self.assertIn("chatInput.value = text;", source)
        self.assertIn("return div;", source)

    def assert_an_empty_reply_is_an_error(self, reply):
        adapter = FakeAdapter(reply=reply)
        with LoadedModel(adapter):
            response = self.send()

        data = response.json()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(data["error"])
        self.assertEqual(data["model_text"], "The tutor gave an empty reply. Please try again.")
        self.assertEqual(self.new_rows(), [])

    def test_an_empty_reply_saves_no_rows_and_carries_the_error(self):
        self.assert_an_empty_reply_is_an_error("")

    def test_a_whitespace_only_reply_is_treated_as_empty(self):
        self.assert_an_empty_reply_is_an_error("   ")

    def test_a_send_after_an_empty_reply_saves_one_exchange(self):
        with LoadedModel(FakeAdapter(reply="")):
            self.send()

        adapter = FakeAdapter(reply="A fraction is a part of a whole.")
        with LoadedModel(adapter):
            response = self.send()

        self.assertNotIn("error", response.json())
        self.assertEqual(
            self.new_rows(),
            [
                ("user", "How do fractions work?"),
                ("assistant", "A fraction is a part of a whole."),
            ],
        )

    def test_an_empty_reply_does_not_auto_title_the_session(self):
        adapter = FakeAdapter(reply="")
        with LoadedModel(adapter):
            self.send()

        self.assertEqual(adapter.derive_title_calls, [])
        self.session.refresh_from_db()
        self.assertEqual(self.session.title, "New session")
