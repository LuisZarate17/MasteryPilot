"""Tutoring chat: LLM bootstrap, sessions, messages, and quizzes."""

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import RequestDataTooBig
from django.http import HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods
from datetime import timedelta
from decimal import Decimal
import json
import logging
import math
import random
import re
import threading
import time
import uuid

from ..library import (
    NOT_IN_A_CLASS, chat_sections, curriculum_notice, search_scope, session_scope,
)
from ..models import Chat as DBChat, Quiz, QuizAnswer, Session
from ..models import Course, StudentProfile
from ..utils import (
    calculate_student_progress, can_view_session, can_view_student, is_admin,
    is_teacher_or_admin, parse_csv_answers, visible_sessions,
)

logger = logging.getLogger(__name__)

# SQLite does not enforce CharField max_length, so the views have to.
MAX_TITLE_LENGTH = Session._meta.get_field("title").max_length

# A student's message is a question, not a document; the model's context is
# finite and every message is stored and replayed on later turns.
MAX_MESSAGE_CHARS = 4000

# Each new session runs a model generation, so starting them is rate limited.
MAX_NEW_SESSIONS_PER_MINUTE = 10


model = None


tokenizer = None

# Serialises the model load; a failed load is not retried for this long.
INIT_RETRY_SECONDS = 60
_init_lock = threading.Lock()
_init_failed_at = None


def _adapter():
    """The LLM adapter for settings.LLM_MODULE.

    Imported lazily: languagemodel pulls in transformers and torch, which are
    optional (requirements-llm.txt) and absent when running the test suite.
    """
    from languagemodel import get_adapter

    return get_adapter(settings.LLM_MODULE)


def _derive_session_title(first_message: str) -> str:
    try:
        return _adapter().derive_session_title(model, tokenizer, first_message)
    except Exception:
        logger.exception("Could not derive a session title")
        return ""


def ensure_llm_initialized():
    """Load the model and tokenizer if they are not loaded yet.

    Safe to call multiple times and from several threads: the load runs under
    a lock, so concurrent first requests share one copy of the weights. Leaves
    both None on failure so callers can return "Model unavailable" rather than
    raising, and does not try again for INIT_RETRY_SECONDS so a machine that
    cannot load the model does not repeat the attempt on every request.
    """
    global model, tokenizer, _init_failed_at
    if model is not None and tokenizer is not None:
        return
    with _init_lock:
        if model is not None and tokenizer is not None:
            return
        if (
            _init_failed_at is not None
            and time.monotonic() - _init_failed_at < INIT_RETRY_SECONDS
        ):
            return
        try:
            model, tokenizer = _adapter().init_model()
            _init_failed_at = None
        except Exception:
            logger.exception("Failed to initialise the local model")
            model = tokenizer = None
            _init_failed_at = time.monotonic()


def _is_bootstrap_user_message(text: str) -> bool:
    """True if *text* opens like the student-information turn start_chat sends.

    Text only, so a student can type the same words: never use this to decide
    what is shown or exported. _visible_chats does that, by position.
    """
    if not text:
        return False
    stripped = text.lstrip()
    if stripped.startswith("Here is your student information"):
        return True
    # Bare "Name:/School:/Grade:" shape, written by adapters predating the
    # consolidation in languagemodel.py.
    if stripped.startswith("Name:") and "School:" in stripped and "Grade:" in stripped:
        return True
    return False


def _visible_chats(chats):
    """The rows of one session, in order, that are conversation rather than scaffolding.

    Two kinds of row are not. role="system" is the tutor instructions block.
    The bootstrap turn start_chat sends is stored with role="user" so the
    model sees the conversation it really had, but the student never typed it.

    Only the first non-system row of a session can be the bootstrap turn, and
    it is one when it directly follows the system row or, for sessions written
    before the system row existed, when it has the bootstrap's shape. That
    slot is written when the session is created, so a student cannot put
    anything in it; every later row is shown whatever it says. Matching text
    on any row instead let a student hide a message from their teacher and
    from exports by opening it with the bootstrap's words.

    Deliberately narrower than languagemodel.student_turns ("every user row
    before the first assistant row"). For oversight, hiding too little is the
    safe failure: with an empty greeting, which is not persisted, that wider
    rule would hide the student's first message.
    """
    visible = []
    previous_role = None
    seen_first_row = False
    for chat in chats:
        if chat.role == "system":
            previous_role = "system"
            continue
        is_bootstrap = (
            not seen_first_row
            and chat.role == "user"
            and (previous_role == "system" or _is_bootstrap_user_message(chat.message))
        )
        seen_first_row = True
        previous_role = chat.role
        if not is_bootstrap:
            visible.append(chat)
    return visible


def _has_student_message(session) -> bool:
    """True once the student has sent a message of their own."""
    chats = DBChat.objects.filter(session=session).order_by("created_at", "id")
    return any(chat.role == "user" for chat in _visible_chats(chats))


def _student_context(user, section=None):
    """The (name, school, grade, classes) the tutor persona is built from.

    A chat in a *section* is told about that one class rather than every class
    the student is in. A user without a StudentProfile is a teacher in a test
    chat: they get the section's real school, no grade and that class's name,
    which is what a student there would be told. With no section (staff
    accounts and the superuser can open a session too) they get placeholders.
    """
    name = user.get_full_name() or user.username
    try:
        profile = user.studentprofile
        school = profile.school.name if profile.school_id else ""
        if section is not None:
            classes = section.course.name
        else:
            classes = ", ".join(
                Course.objects.filter(enrollments__student=profile)
                .order_by("name")
                .values_list("name", flat=True)
            )
        return name, school, profile.grade, classes
    except StudentProfile.DoesNotExist:
        if section is not None:
            return name, section.course.school.name, "Not given", section.course.name
        return (
            name,
            "George Washington High School",
            "Freshman",
            "Algebra 2, History, English",
        )


def _refresh_progress(user):
    """Recompute *user*'s progress numbers, if they are a student.

    A teacher's test chats are not progress: without a StudentProfile there is
    nothing to record, and calculating would create a StudentProgress row.
    """
    if StudentProfile.objects.filter(user=user).exists():
        calculate_student_progress(user)


def _current_session(request):
    """The caller's active Session, or None. Ownership-scoped, like everywhere else."""
    session_id = request.session.get("session_id")
    if not session_id:
        return None
    try:
        return Session.objects.get(id=session_id, owner=request.user)
    except Session.DoesNotExist:
        return None


def _resolve_session(request, data):
    """The Session a request is about, or None.

    The body's session_id wins: the cookie pointer is moved by whichever tab
    last selected a session, so it cannot say which session *this* tab is
    typing into. A body id that is malformed, missing or not the caller's
    resolves to None rather than falling back to the cookie, which would put
    the message in a session the student was not looking at. Only a body with
    no session_id (older clients) uses the cookie pointer.
    """
    if isinstance(data, dict) and "session_id" in data:
        try:
            session_id = uuid.UUID(str(data["session_id"]))
        except ValueError:
            return None
        return Session.objects.filter(id=session_id, owner=request.user).first()
    return _current_session(request)


def _load_messages_from_db(session):
    """Reconstruct the LLM messages list from DB for *session*."""
    chats = DBChat.objects.filter(session=session).order_by("created_at", "id")
    return [{"role": c.role, "content": c.message} for c in chats]


_NOT_JSON = object()
_QUIZ_WRAPPER_KEYS = ("test", "quiz", "questions")
_FLAT_QUESTION_KEY = re.compile(r"q\d+", re.IGNORECASE)
_MAX_QUIZ_NESTING = 3
# A real quiz is four levels deep. Anything far deeper is not one, and copying
# or walking it would run out of stack.
_MAX_QUIZ_DEPTH = 20


def _loads_lenient(text):
    """The JSON value in *text*, repairing sloppy model output, or _NOT_JSON.

    Tries the text as it is, then single quotes written as keys and values
    (the repair the chat pages used to make), then every quote swapped. A raw
    newline or tab inside a string is accepted as it is (strict=False).
    """
    repaired = re.sub(r"'([A-Za-z0-9_]+)'\s*:", r'"\1":', text)
    repaired = re.sub(r":\s*'([^']*)'", r': "\1"', repaired)
    attempts = (
        text,
        re.sub(r",\s*([}\]])", r"\1", repaired),
        re.sub(r",\s*([}\]])", r"\1", text.replace("'", '"')),
    )
    for attempt in attempts:
        try:
            return json.loads(attempt, strict=False)
        except (ValueError, RecursionError):
            continue
    return _NOT_JSON


def _json_in_text(text: str):
    """The JSON value model *text* carries, or _NOT_JSON.

    Handles a fenced code block and commentary around the value: it is the
    whole text, or else the largest {...} inside it.
    """
    m = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", text, re.IGNORECASE)
    candidate = (m.group(1) if m else text).strip()
    value = _loads_lenient(candidate)
    if value is _NOT_JSON:
        brace_match = re.search(r"\{[\s\S]*\}", candidate)
        if brace_match:
            value = _loads_lenient(brace_match.group(0))
    return value


def _unwrap_questions(value, depth=0):
    """(questions, title) found in *value*, or None.

    *questions* maps a question id to its question. The model writes the same
    quiz many ways: questions in an object or in a list (numbered q1, q2 ...
    here), under "test", "quiz" or "questions", the whole thing wrapped in a
    string, or no wrapper at all with q1, q2 as the top-level keys. A quiz needs
    at least one question that is an object.
    """
    if depth > _MAX_QUIZ_NESTING:
        return None
    if isinstance(value, str):
        inner = _json_in_text(value)
        return None if inner is _NOT_JSON else _unwrap_questions(inner, depth + 1)
    if isinstance(value, list):
        questions = {f"q{i}": item for i, item in enumerate(value, 1)}
        return (questions, "") if _has_question(questions) else None
    if not isinstance(value, dict):
        return None

    title = _clean_quiz_title(value.get("title"))
    for key in _QUIZ_WRAPPER_KEYS:
        if value.get(key):
            found = _unwrap_questions(value[key], depth + 1)
            if found:
                return found[0], title or found[1]

    # No wrapper. At the top only q1, q2 ... keys make questions; below a
    # wrapper the object is the questions, a title beside them aside.
    if depth == 0 and not any(_FLAT_QUESTION_KEY.fullmatch(k) for k in value):
        return None
    questions = {k: v for k, v in value.items() if k != "title"}
    return (questions, title) if _has_question(questions) else None


def _has_question(questions) -> bool:
    return any(isinstance(question, dict) for question in questions.values())


def _too_deep(value, limit=_MAX_QUIZ_DEPTH) -> bool:
    """True if *value* has objects or lists nested more than *limit* deep.

    Walked with a stack, not by recursion, since deep nesting is what it guards
    against.
    """
    stack = [(value, 0)]
    while stack:
        node, depth = stack.pop()
        if isinstance(node, dict):
            children = node.values()
        elif isinstance(node, list):
            children = node
        else:
            continue
        if depth >= limit:
            return True
        stack.extend((child, depth + 1) for child in children)
    return False


def _parse_quiz_json(text: str):
    """
    Lenient parse of a quiz out of model text.
    Handles fenced code blocks and extraneous surrounding text.
    Returns a normalized dict like {"test": {...}}, with a "title" beside "test"
    when the model gave one, or None. Does not check that
    the quiz is usable: _try_extract_quiz_json does. This one decides whether
    a message *looks like* a quiz, and it is the only place that decides: the
    chat pages draw a card only from the normalized form this returns, so an
    answer key is never left unredacted because a quiz was shaped unusually.
    """
    if not text or not isinstance(text, str):
        return None
    value = _json_in_text(text)
    if not isinstance(value, dict):
        return None
    found = _unwrap_questions(value)
    if not found or _too_deep(found[0]):
        return None
    return _with_title({"test": found[0]}, found[1])


QUIZ_TITLE_MAX = 80


def _clean_quiz_title(value) -> str:
    """The model's quiz title as one short plain line, or "" if it gave none.

    Model text, so only a string counts, whitespace (newlines included) is
    collapsed and the length is capped. It is shown as text, never as markup.
    """
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:QUIZ_TITLE_MAX].strip()


def _with_title(quiz_json, title):
    """*quiz_json* with "title" first when there is one; unchanged otherwise.

    The title sits beside "test", not inside it: every loop over "test" treats
    each entry as a question to grade.
    """
    if not title:
        return quiz_json
    return {"title": title, **quiz_json}


def _valid_correct_index(correct, answers) -> bool:
    """True if *correct* is an in-range 0-based index into *answers*."""
    if isinstance(correct, bool) or not isinstance(correct, (str, int)):
        return False
    text = str(correct).strip()
    return bool(re.fullmatch(r"\d+", text)) and int(text) < len(answers)


def _declared_type(qdata) -> str:
    """The question's `type` as lowercase words joined by hyphens.

    "Multiple Choice", "multiple_choice" and " MULTIPLE-CHOICE " all read
    "multiple-choice"; a missing or non-text type reads "".
    """
    declared = qdata.get("type")
    if not isinstance(declared, str):
        return ""
    return re.sub(r"[\s_]+", "-", declared.strip().lower())


def _card_type(qdata) -> str:
    """"multiple-choice" or "short-answer": what the card draws for *qdata*.

    The one place that reads a question's type, so the card, the usable check
    and the grader cannot disagree. A question that says it is short-answer is;
    one that says it is multiple-choice, or has an `answers` list whatever it
    says (or does not say), is a choice question; anything else is typed.
    """
    declared = _declared_type(qdata)
    if declared == "short-answer":
        return "short-answer"
    if declared == "multiple-choice" or isinstance(qdata.get("answers"), list):
        return "multiple-choice"
    return "short-answer"


def _with_card_types(quiz_json):
    """*quiz_json* with every question's `type` set to what the card draws.

    A copy: the stored quiz keeps the words the model wrote, because pairing a
    chat message with its quiz compares them. For a quiz sent whole (after it
    is answered, or to staff), so the result card reads the standard type.
    """
    test = (quiz_json or {}).get("test")
    if not isinstance(test, dict):
        return quiz_json
    return {**quiz_json, "test": {
        qid: {**qdata, "type": _card_type(qdata)} if isinstance(qdata, dict) else qdata
        for qid, qdata in test.items()
    }}


def _has_usable_key(correct) -> bool:
    """True if *correct* is a key a typed answer can be graded against.

    Text with something in it, or a number (0 is a real answer). True and
    False count as numbers here, and grading turns them into the text "True" and
    "False". A missing key, None, blank text, a list or a dict is not one:
    grading would compare every answer with the text "None" (or nothing) and
    mark it wrong.
    """
    if isinstance(correct, (int, float)):
        return math.isfinite(correct)
    return isinstance(correct, str) and bool(correct.strip())


def _is_usable_quiz(quiz_json) -> bool:
    """A quiz the student can actually be asked and graded on.

    `test` must be a non-empty dict whose questions are dicts with question
    text. A multiple-choice question (or any question carrying an `answers`
    list) must have a non-empty list of options and a `correct` that is an
    in-range 0-based index; otherwise grading would mark every attempt wrong.
    A question with no `answers` list and not typed multiple-choice (short
    answer) needs its text and a `correct` that can be typed (_has_usable_key):
    a key written only as `answer` or `explanation` is not read as one.
    """
    test = (quiz_json or {}).get("test")
    if not isinstance(test, dict) or not test:
        return False
    for qdata in test.values():
        if not isinstance(qdata, dict):
            return False
        question = qdata.get("question")
        if not isinstance(question, str) or not question.strip():
            return False
        answers = qdata.get("answers")
        is_mc = _declared_type(qdata) == "multiple-choice"
        if is_mc or isinstance(answers, list):
            if not isinstance(answers, list) or not answers:
                return False
            # An option the card cannot draw as text is no option; the question
            # could be asked but never answered the way the key expects.
            if not all(_is_plain_answer(answer) for answer in answers):
                return False
            if not _valid_correct_index(qdata.get("correct"), answers):
                return False
        elif not _has_usable_key(qdata.get("correct")):
            return False
    return True


def _try_extract_quiz_json(text: str):
    """The quiz in *text* as {"test": {...}}, or None if there is no usable one.

    A reply that parses but is malformed (missing question text, `correct` out
    of range, empty options) is None, so the caller treats it as unparseable and
    the existing quiz retry runs instead of persisting something ungradable.
    """
    quiz_json = _parse_quiz_json(text)
    return quiz_json if _is_usable_quiz(quiz_json) else None


QUIZ_FAILED_MESSAGE = "I couldn't make a quiz this time. Please try again."


# The names the model has been seen to give an answer key, written the way it
# writes them: `correct_answer`, `correctAnswer` and `correct answer` all match.
# Only text that cannot be read as a quiz is checked against these, because a
# quiz that can be read is cut down to what the card draws instead. A bare
# "key" is left out: it is far too common a word in ordinary JSON.
ANSWER_KEY_NAMES = (
    "correct", "answer", "correct_answer", "answer_key", "right_answer",
    "solution", "explanation", "rationale", "correct_option", "correct_index",
    "correct_choice",
)
_KEY_NAME = "(?:" + "|".join(name.replace("_", "[_ -]?") for name in ANSWER_KEY_NAMES) + ")"
# A name followed by a colon, quoted (any quoting) anywhere, or bare right after
# a { or a comma in text that has braces (a key written without quotes). A
# plain "that is correct: 4" has neither.
_ANSWER_KEY_QUOTED = re.compile(r"""[\\"']correct[\\"']+\s*:""", re.IGNORECASE)
_ANSWER_KEY_BARE = re.compile(r"[{,]\s*correct\s*:", re.IGNORECASE)
# Every other name needs a brace in the text too: an unreadable quiz always has
# one, and ordinary prose such as 'The "Answer": 5' does not.
_ANSWER_KEY_QUOTED_OTHER = re.compile(r"""[\\"']""" + _KEY_NAME + r"""[\\"']+\s*:""", re.IGNORECASE)
# Any other name written without quotes only counts in text that also has a
# `question` key: "\\frac{1}{2}, solution: x = 2" is ordinary maths, not a quiz.
_ANSWER_KEY_BARE_OTHER = re.compile(r"[{,]\s*" + _KEY_NAME + r"\s*:", re.IGNORECASE)
_QUESTION_KEY = re.compile(r"""[{,]\s*[\\"']*question[\\"']*\s*:""", re.IGNORECASE)
UNREADABLE_QUIZ_MESSAGE = "This quiz can't be shown."


def _carries_answer_key(text) -> bool:
    """True if *text* is not a quiz this module can read but has an answer key.

    The last line of defence for the key: a `"correct":` field, or another
    answer field named in ANSWER_KEY_NAMES, in something that did not parse as
    a quiz is withheld rather than guessed at, so a shape nobody thought of
    cannot carry a key to the browser.
    """
    if not isinstance(text, str):
        return False
    has_key = (_ANSWER_KEY_QUOTED.search(text)
               or ("{" in text and (_ANSWER_KEY_BARE.search(text)
                                    or _ANSWER_KEY_QUOTED_OTHER.search(text)))
               or (_QUESTION_KEY.search(text) and _ANSWER_KEY_BARE_OTHER.search(text)))
    return bool(has_key) and _parse_quiz_json(text) is None


def _is_unusable_quiz_reply(text: str) -> bool:
    """True if *text* is a set of quiz questions that cannot be graded.

    The client draws a card from any reply with question entries in it. A card
    with no Quiz row behind it is graded against whatever quiz is still active
    (an older one the student skipped), or against none. A reply that is not
    quiz-shaped but still carries an answer key counts too: it is not sent.
    Something with no question entry and no key is not a card and is not
    caught here.
    """
    parsed = _parse_quiz_json(text)
    if not parsed:
        return _carries_answer_key(text)
    test = parsed.get("test")
    has_questions = isinstance(test, dict) and any(
        isinstance(value, dict) for value in test.values())
    return has_questions and not _is_usable_quiz(parsed)


def _is_plain_answer(value) -> bool:
    """True if *value* is an option the card can draw: text or a number."""
    return isinstance(value, (str, int, float)) and not isinstance(value, bool)


def _redact_quiz(quiz_json):
    """What a student may be shown of *quiz_json* before answering it.

    A list of what is let through, not of what is hidden: the model writes the
    key as `correct`, `answer`, `correct_answer`, `explanation`, `solution` and
    whatever it thinks of next, so only the fields the card draws are kept.
    That is the title, and for each question its text, its type and its
    options. The rest stays on the server: the stored quiz and the teacher's
    view keep everything, and grading reads the stored quiz.

    An option that is not text or a number is blanked, not kept: it is where a
    key written as {"text": "4", "correct": true} would hide. The list keeps
    its length, since the card numbers its radio buttons by position.
    """
    if not isinstance(quiz_json, dict):
        return {}
    shown = {}
    title = quiz_json.get("title")
    if isinstance(title, str):
        shown["title"] = title
    shown["test"] = {}
    test = quiz_json.get("test")
    for qid, qdata in (test.items() if isinstance(test, dict) else ()):
        if not isinstance(qdata, dict):
            continue
        question = {}
        if isinstance(qdata.get("question"), str):
            question["question"] = qdata["question"]
        question["type"] = _card_type(qdata)
        if isinstance(qdata.get("answers"), list):
            question["answers"] = [
                answer if _is_plain_answer(answer) else "" for answer in qdata["answers"]
            ]
        shown["test"][qid] = question
    return shown


def _quiz_questions(quiz_json):
    """Normalised question texts from a parsed quiz, for comparison.

    Casefolded with whitespace collapsed, because a model asked for another
    quiz will happily re-emit the same questions with different capitalisation
    or spacing and that is not a different quiz.
    """
    test = (quiz_json or {}).get("test") or {}
    texts = set()
    for item in test.values():
        if isinstance(item, dict):
            question = item.get("question")
            if isinstance(question, str) and question.strip():
                texts.add(" ".join(question.split()).casefold())
    return texts


# Above this fraction of shared questions, a "new" quiz is the old one back.
# Not strict equality: the model tends to re-emit two of three questions
# verbatim and reword the third, which is still not a second quiz. Not a
# lower bar either — one question in common between two three-question
# quizzes on the same topic is ordinary overlap, not a repeat.
_QUIZ_DUPLICATE_RATIO = 0.6


def _is_duplicate_quiz(quiz_json, session):
    """True if this quiz mostly repeats one already asked in *session*.

    The model is handed the whole conversation, its own previous quiz included,
    so on a second request it often just returns that quiz again. Nothing else
    catches this: the stall check that would have is deliberately skipped for
    quiz requests (see below), and _try_extract_quiz_json only cares whether
    the JSON parses.
    """
    incoming = _quiz_questions(quiz_json)
    if not incoming or session is None:
        return False

    for previous in Quiz.objects.filter(session=session).values_list("quiz_json", flat=True):
        seen = _quiz_questions(previous)
        if not seen:
            continue
        overlap = len(incoming & seen) / len(incoming)
        if overlap >= _QUIZ_DUPLICATE_RATIO:
            return True
    return False


# Phrasings that mean "give me a quiz". Used only to decide whether an
# unparseable reply is worth regenerating, so over-matching costs one extra
# generation and under-matching costs nothing that was not already broken.
_QUIZ_REQUEST = re.compile(
    r"\b(quiz|test me|test my|practice (question|problem)s?|assessment"
    r"|check my (understanding|knowledge))\b",
    re.IGNORECASE,
)


def _looks_like_quiz_request(text: str) -> bool:
    return bool(text and _QUIZ_REQUEST.search(text))


# The student abandoning the current problem for a different one. The ledger
# tells the tutor to continue from the last completed step, and asking it in
# the same breath to ignore that list when the topic changes does not work:
# with the ledger in place, the abandon-and-switch scenario went from 2 clean
# runs in 3 to 1 in 5, stalling on the old problem while the student asked
# about a new one. Clearing the ledger enforces server-side what the prompt
# could only request.
#
# Bare "instead" and "let's do" are deliberately absent. They turn up in
# ordinary mid-problem messages ("add instead of subtract?", "ok let's do the
# next step"), and a false match wipes the steps the student has just learned.
_TOPIC_CHANGE = re.compile(
    r"\b(forget (that|it|this)|never ?mind|different (problem|question)"
    r"|new (problem|question|topic)|change (the )?(topic|subject)"
    r"|something else|move on)\b",
    re.IGNORECASE,
)


def _looks_like_topic_change(text: str) -> bool:
    return bool(text and _TOPIC_CHANGE.search(text))


# Two replies this similar are the same reply. The measured failure is literal:
# the tutor re-sent its previous turn word for word when the student asked
# "what do I do first?" instead of answering.
STALL_RATIO = 0.95

# Appended to the student's message on the one retry. Written as a note to the
# assistant rather than as words the student said; the same fold the curriculum
# context and the ledger use, and it never reaches the database - api_chat
# persists the student's own message, and the retry runs on a copy of history.
STALL_NUDGE = (
    "[Note to the assistant: your previous reply did not help the student move "
    "forward, and repeating it will not either. Do not repeat it. Name the "
    "specific next operation to perform, or give a worked example of the same "
    "kind of step, then ask one short question.]"
)

QUIZ_VARIETY_NUDGE = (
    "[Note to the assistant: you have already asked this student these exact "
    "questions in this session. Write a completely new quiz. Keep the same "
    "topic and difficulty, but every question must be one you have not asked "
    "before — different numbers, different wording, different sub-skill. Reply "
    "with the quiz JSON only.]"
)


def _last_assistant_message(messages):
    for message in reversed(messages or ()):
        if message.get("role") == "assistant":
            return message.get("content") or ""
    return ""


def _quiz_result_summary(session) -> str:
    """What the student scored on the session's latest quiz, as plain text.

    Grading writes the result to the Quiz and QuizAnswer rows and to no Chat
    row, so the next tutor turn would otherwise have no idea how the student
    did. "" when the latest quiz is not graded yet, and on any failure: the
    summary is a courtesy to the tutor and must not fail the student's turn.
    """
    try:
        quiz = Quiz.objects.filter(session=session).order_by("-started_at").first()
        if quiz is None or quiz.status != "graded":
            return ""
        answer = quiz.answers.order_by("-submitted_at").first()
        if answer is None:
            return ""

        def whole(value):
            value = float(value)
            return int(value) if value == int(value) else value

        def clip(value, limit):
            value = " ".join(str(value or "").split())
            return value if len(value) <= limit else value[:limit].rstrip() + "..."

        graded = answer.graded_json or {}
        test = (quiz.quiz_json or {}).get("test") or {}
        lines = [
            "The student has just submitted the quiz above and scored "
            f"{whole(quiz.earned_pts)} of {whole(quiz.possible_pts)}."
        ]
        wrong = []
        for qid, qdata in test.items():
            result = graded.get(qid) or {}
            if result.get("isCorrect"):
                continue
            question = clip((qdata or {}).get("question"), 200)
            student = clip(result.get("studentAnswer"), 100)
            correct = clip(result.get("correctAnswer"), 100)
            if student:
                wrong.append(
                    f"- {question} They answered {student}; "
                    f"the correct answer is {correct}."
                )
            else:
                wrong.append(
                    f"- {question} They left it blank; "
                    f"the correct answer is {correct}."
                )
        if wrong:
            lines.append("They got these wrong:")
            lines.extend(wrong)
            lines.append(
                "Tell them their score, then go over what they got wrong "
                "before moving on."
            )
        else:
            lines.append("They answered every question correctly.")
            lines.append("Tell them their score, congratulate them and move on.")
        return "\n".join(lines)
    except Exception:
        logger.exception("Building the quiz result summary failed")
        return ""


def _is_stalled(reply, previous, ratio=STALL_RATIO):
    """True when this reply repeats the previous one.

    Uses difflib rather than equality because the model paraphrases itself:
    "What is the next step in solving 7 + 2 * 3?" against the identical
    question with one word moved is the same failure.
    """
    if not reply or not previous:
        return False
    from difflib import SequenceMatcher

    return SequenceMatcher(None, reply.strip(), previous.strip()).ratio() >= ratio


def shuffle_quiz(quiz_json, rng=None):
    """Randomise answer order and move `correct` to follow it.

    Measured 2026-08-13: the model put the correct answer first in 9 of 13
    quizzes (11 of 12 on Qwen3-8B), so a student who always picked the first
    option scored about 70% without reading the question. Instructing the model
    to vary the position is a request a 4B model is free to ignore, and it
    ignored several others. This does not ask.

    Only well-formed multiple-choice questions are touched: a numeric `correct`
    that indexes the `answers` list. Anything else — a short-answer question (even
    one with a stray `answers` list, which the card draws as a text box), a
    correct value that is answer text rather than an index, an index out of
    range — is passed through untouched, because grading falls back to string
    comparison for those and reordering would break it.
    """
    rng = rng or random
    test = (quiz_json or {}).get("test") or {}
    if not isinstance(test, dict):
        return quiz_json

    shuffled = {}
    for qid, qdata in test.items():
        qdata = dict(qdata or {})
        answers = qdata.get("answers")
        correct = str(qdata.get("correct", "")).strip()

        if (_is_choice_question(qdata) and len(answers) > 1
                and re.fullmatch(r"\d+", correct) and 0 <= int(correct) < len(answers)):
            was = int(correct)
            order = list(range(len(answers)))
            rng.shuffle(order)
            qdata["answers"] = [answers[i] for i in order]
            # order[j] is the old index now sitting at position j, so the new
            # home of the correct answer is wherever `was` ended up.
            qdata["correct"] = str(order.index(was))

        shuffled[qid] = qdata

    return _with_title({"test": shuffled}, _clean_quiz_title((quiz_json or {}).get("title")))


def _maybe_persist_quiz(session, assistant_reply_text):
    """
    If the assistant reply parses as a quiz JSON, supersede any existing
    active quiz on this session and create a new active Quiz row so the
    grading endpoint has something to score.

    Returns the canonical JSON text of the stored quiz, or None. Callers should
    send that text on to the student and persist it as the assistant's message:
    the options are shuffled here, so the raw reply and the stored quiz no
    longer agree about which index is correct, and the client grades against
    what it was shown.
    """
    quiz_json = _try_extract_quiz_json(assistant_reply_text)
    if not quiz_json:
        return None
    quiz_json = shuffle_quiz(quiz_json)
    Quiz.objects.filter(session=session, status="active").update(
        status="submitted",
        ended_at=timezone.now(),
    )
    Quiz.objects.create(
        session=session,
        status="active",
        quiz_json=quiz_json,
    )
    return json.dumps(quiz_json, ensure_ascii=False)


@login_required(login_url="login")
def chat_page(request):
    sections = list(chat_sections(request.user))
    # Staff chat only in a class they teach; with none there is nothing to try.
    if is_teacher_or_admin(request.user) and not sections:
        return redirect("dashboard")

    # ?section=<id> preselects one of the user's own classes. Anything else is
    # ignored rather than reported.
    selected_section_id = None
    try:
        wanted = int(request.GET.get("section"))
    except (TypeError, ValueError):
        wanted = None
    if wanted is not None and any(section.id == wanted for section in sections):
        selected_section_id = wanted

    return render(request, "chat.html", {
        "sections": sections,
        "selected_section_id": selected_section_id,
        "is_test_chat": not StudentProfile.objects.filter(user=request.user).exists(),
        "not_in_a_class": NOT_IN_A_CLASS,
    })


_INT64_MIN, _INT64_MAX = -(2 ** 63), 2 ** 63 - 1


def _chosen_section(user, data):
    """(section, None) for the class a new chat is in, or (None, error message).

    A section is named by section_id and must be one of the user's own. Left
    out, it is the user's only class; a user in several has to choose, and one
    in none cannot start a chat.
    """
    sections = list(chat_sections(user))
    raw = data.get("section_id")
    if raw is None:
        if len(sections) == 1:
            return sections[0], None
        if sections:
            return None, "Pick a class for this chat."
        return None, NOT_IN_A_CLASS
    # bool is an int in Python, and an id past 64 bits would overflow the query.
    if isinstance(raw, bool) or not isinstance(raw, int) or not _INT64_MIN <= raw <= _INT64_MAX:
        return None, "Pick one of your classes."
    for section in sections:
        if section.id == raw:
            return section, None
    return None, "Pick one of your classes."


@require_http_methods(["POST"])
@login_required
def api_new_session(request):
    try:
        data = json.loads(request.body.decode("utf-8")) if request.body else {}
    except RequestDataTooBig:
        # Over DATA_UPLOAD_MAX_MEMORY_SIZE; say so rather than "Invalid JSON".
        return JsonResponse({"ok": False, "error": "Request is too large."}, status=413)
    except Exception:
        return HttpResponseBadRequest("Invalid JSON")
    if not isinstance(data, dict):
        return HttpResponseBadRequest("Expected a JSON object")

    recent = Session.objects.filter(
        owner=request.user, created_at__gte=timezone.now() - timedelta(minutes=1)
    ).count()
    if recent >= MAX_NEW_SESSIONS_PER_MINUTE:
        return JsonResponse(
            {"ok": False, "error": "You're starting chats too quickly; wait a minute and try again."},
            status=429,
        )

    title = (data.get("title") or "New session").strip() or "New session"
    if len(title) > MAX_TITLE_LENGTH:
        return HttpResponseBadRequest(f"title must be at most {MAX_TITLE_LENGTH} characters")

    section, problem = _chosen_section(request.user, data)
    if problem:
        return JsonResponse({"ok": False, "error": problem}, status=400)
    scope = search_scope(section)

    name, school, grade, classes = _student_context(request.user, section)

    ensure_llm_initialized()

    # The session row is created only once the tutor's rules exist to put in
    # it: a session with no system prompt would run the model unconstrained.
    unavailable = JsonResponse(
        {"ok": False, "error": "The tutor is unavailable right now. Please try again in a moment."},
        status=503,
    )
    if model is None or tokenizer is None:
        return unavailable
    try:
        assistant_msg, messages = _adapter().start_chat(
            model, tokenizer, name, school, grade, classes, scope=scope
        )
    except Exception:
        logger.exception("start_chat failed")
        return unavailable

    session = Session.objects.create(owner=request.user, title=title, section=section)
    request.session['session_id'] = str(session.id)

    # persist messages to DB
    for m in messages:
        role = m.get("role")
        content = m.get("content")
        if content:
            DBChat.objects.create(session=session, role=role, message=content)

    try:
        _refresh_progress(request.user)
    except Exception:
        logger.exception("Progress calculation failed")

    return JsonResponse({
        "ok": True,
        "id": str(session.id),
        "title": session.title,
        "createdAt": session.created_at.isoformat(),
        "model_text": assistant_msg,
        "curriculum_notice": curriculum_notice(scope),
    })


@require_http_methods(["POST"])
@login_required
def api_chat(request):
    try:
        data = json.loads(request.body.decode("utf-8"))
    except RequestDataTooBig:
        # Over DATA_UPLOAD_MAX_MEMORY_SIZE; say so rather than "Invalid JSON".
        return HttpResponse("Request is too large", status=413)
    except Exception:
        return HttpResponseBadRequest("Invalid JSON")
    if not isinstance(data, dict):
        return HttpResponseBadRequest("Expected a JSON object")

    msg = (data.get("message") or "").strip()
    if not msg:
        return HttpResponseBadRequest("message is required")
    if len(msg) > MAX_MESSAGE_CHARS:
        return HttpResponseBadRequest(
            f"Message is too long (max {MAX_MESSAGE_CHARS} characters)"
        )

    active_session = _resolve_session(request, data)
    if active_session is None:
        return HttpResponseBadRequest("No active chat, initialize first")

    chat = _load_messages_from_db(active_session)
    if not chat or chat[0]["role"] != "system":
        # Without the tutor's rules the model would answer unconstrained.
        return JsonResponse({"ok": False, "error": "Session not initialised"}, status=409)

    # The steps already taught, so the tutor is told where it is rather than
    # having to infer it from the transcript. Read before generation, written
    # back after it.
    ledger = active_session.progress_ledger or []
    if ledger and _looks_like_topic_change(msg):
        logger.info("Student changed problem - clearing the progress ledger")
        ledger = []
        active_session.progress_ledger = []
        active_session.save(update_fields=["progress_ledger"])

    ensure_llm_initialized()

    assistant_reply_text = None
    error_occurred = False

    if model is None or tokenizer is None:
        assistant_reply_text = "Model unavailable. Please try again later."
        error_occurred = True
    else:
        # send_message appends to the list it is given, so a retry needs the
        # history as it was rather than the history plus a discarded turn.
        history = list(chat)
        # The question the tutor last asked and has not had answered. Tracked
        # apart from the ledger: a pending question is not a taught step, but
        # it is the state of the conversation, and leaving it out entirely left
        # the tutor with nothing to go on when a student asked for direction.
        previous = _last_assistant_message(history)
        # Worked out per message, so a file switched off or a class left takes
        # effect on the very next reply.
        scope = session_scope(active_session)
        waiting_on = ""
        # A quiz is not a question the tutor is waiting on: it is answered in
        # the quiz form, and its JSON would be handed to pending_question as if
        # it were prose.
        quiz_result = ""
        if _try_extract_quiz_json(previous) is None:
            if not _looks_like_topic_change(msg):
                from languagemodel import pending_question

                waiting_on = pending_question(previous)
        else:
            # The tutor's last turn was a quiz, so the student may have just
            # submitted it. Grading writes no Chat row, so hand the result over
            # here; it rides on this turn only and is never persisted.
            quiz_result = _quiz_result_summary(active_session)
        try:
            assistant_reply_text, messages = _adapter().send_message(
                model, tokenizer, chat, msg, ledger=ledger, waiting_on=waiting_on,
                quiz_result=quiz_result, scope=scope,
            )

            # The tutor's commonest failure is repeating its previous reply
            # word for word when the student asks for direction instead of
            # answering. The prompt now forbids it, but the prompt forbade
            # several things it went on to do, so this checks. One regeneration
            # on the failure path only.
            #
            # Skipped for quiz requests, and not only to bound the work at two
            # generations. A repeated prose reply to "quiz me" is already an
            # unparseable quiz, so the retry below catches it — and STALL_NUDGE
            # asks for "the specific next operation to perform, then one short
            # question", which steers the model away from emitting JSON. The
            # two retries would fight each other.
            if not _looks_like_quiz_request(msg) and _is_stalled(
                    assistant_reply_text, previous):
                logger.info("Reply repeated the previous one - regenerating once")
                nudged, _ = _adapter().send_message(
                    model, tokenizer, list(history), f"{msg}\n\n{STALL_NUDGE}",
                    ledger=ledger, waiting_on=waiting_on, quiz_result=quiz_result,
                    scope=scope,
                )
                if nudged and not _is_stalled(nudged, previous):
                    assistant_reply_text = nudged
                else:
                    logger.warning("Regenerated reply repeated it too - sending as is")

            # Two ways a quiz request goes wrong, both fixed by asking again.
            #
            # It does not parse: no Quiz row is written, the client renders it
            # as an ordinary chat bubble, and the student is left with a
            # question they cannot submit. Measured at 3 in 16.
            #
            # Or it parses and is the previous quiz. The model is handed the
            # whole conversation including its own last quiz, and on "give me
            # another one" it often returns that. The stall check above would
            # have caught a verbatim repeat, but it is skipped for quiz
            # requests, so nothing did.
            #
            # One regeneration covers whichever happened — never two, so the
            # worst case stays one extra generation as before.
            if _looks_like_quiz_request(msg):
                parsed = _try_extract_quiz_json(assistant_reply_text)
                quiz_session = active_session

                if parsed is None:
                    reason, nudge = "did not produce JSON", msg
                elif _is_duplicate_quiz(parsed, quiz_session):
                    reason, nudge = "repeated an earlier quiz", f"{msg}\n\n{QUIZ_VARIETY_NUDGE}"
                else:
                    reason = nudge = None

                if reason:
                    logger.info("Quiz request %s - regenerating once", reason)
                    retry_text, _ = _adapter().send_message(
                        model, tokenizer, list(history), nudge, ledger=ledger, scope=scope
                    )
                    retry_parsed = _try_extract_quiz_json(retry_text)
                    if retry_parsed is not None and not _is_duplicate_quiz(
                            retry_parsed, quiz_session):
                        assistant_reply_text = retry_text
                    elif retry_parsed is not None and parsed is None:
                        # Still a repeat, but at least it parses now, so the
                        # student gets a usable quiz instead of loose prose.
                        assistant_reply_text = retry_text
                        logger.warning("Regenerated quiz parses but repeats an "
                                       "earlier one - sending it anyway")
                    else:
                        logger.warning("Regenerated quiz %s either - sending the "
                                       "first reply", reason)
        except Exception:
            logger.exception("send_message failed")
            assistant_reply_text = "Model error, please try again later."
            error_occurred = True

    # An empty reply is a failed reply. Treated as a success it saved the
    # student's message with no answer after it, which is the same two user
    # turns in a row described below.
    if not error_occurred and not (assistant_reply_text or "").strip():
        logger.warning("The model returned an empty reply")
        assistant_reply_text = "The tutor gave an empty reply. Please try again."
        error_occurred = True

    # Questions the server cannot grade are a failed reply, not a quiz: a quiz
    # request that failed its one retry, or a reply the request matcher never
    # flagged, ends up here. Saved and sent on, it became a card with no Quiz
    # row, which graded against an older active quiz or none. Nothing is saved,
    # as for any failed reply, and the client offers the student a retry.
    if not error_occurred and _is_unusable_quiz_reply(assistant_reply_text):
        logger.warning("The reply is a quiz the server cannot grade - failing it")
        assistant_reply_text = QUIZ_FAILED_MESSAGE
        error_occurred = True

    # Persist to DB: only persist user + assistant when there was no model error.
    # A failed reply saves nothing, the student's message included. Saved alone
    # it left two user turns in a row in the history (Mistral's chat template
    # requires strict alternation) and one more copy of the message per retry.
    # The client puts the text back in the input box so the student can resend.
    new_session_title = None
    try:
        session = active_session

        # Auto-title from the first user message if title is still the
        # default. Ask the LLM for a 1-3 word topic; if it returns empty
        # (gibberish / no clear topic) leave the title alone.
        #
        # "First" means the first message the student actually typed. The
        # bootstrap turn start_chat persists is also role="user", so a bare
        # .exists() check here was true on every request and auto-titling
        # never ran.
        if (not error_occurred and session.title in ("", "New session")
                and not _has_student_message(session)):
            try:
                derived = _derive_session_title(msg)
            except Exception:
                logger.exception("Auto-titling failed")
                derived = ""
            if derived:
                session.title = derived[:MAX_TITLE_LENGTH]
                session.save(update_fields=["title"])
                new_session_title = session.title

        if not error_occurred:
            DBChat.objects.create(session=session, role="user", message=msg)
        if not error_occurred and assistant_reply_text:
            # Persist the quiz first: it shuffles the options, so the text
            # stored as the assistant's message has to be the stored quiz
            # rather than the raw reply. Otherwise the student is shown one
            # ordering and graded against another, and the history view
            # disagrees with both.
            canonical = None
            try:
                canonical = _maybe_persist_quiz(session, assistant_reply_text)
                if canonical:
                    assistant_reply_text = canonical
            except Exception:
                logger.exception("Quiz persistence failed")
            DBChat.objects.create(session=session, role="assistant", message=assistant_reply_text)

            # Record the step just taught, unless the reply was a quiz —
            # a quiz is not a step in a problem, and its JSON would fill
            # the ledger with noise the next turn has to read past.
            if not canonical:
                try:
                    from languagemodel import extend_ledger

                    session.progress_ledger = extend_ledger(
                        session.progress_ledger, assistant_reply_text
                    )
                    session.save(update_fields=["progress_ledger"])
                except Exception:
                    logger.exception("Ledger update failed")

        user_message_count = DBChat.objects.filter(session=session, role="user").count()
        if user_message_count % 5 == 0:
            _refresh_progress(request.user)
    except Exception:
        logger.exception("Chat persistence or progress calculation failed")

    # The student must not be handed the answer key before answering. The
    # canonical quiz (key included) is what was stored; this is what is sent.
    # Redacting whatever parses as a quiz, rather than only `canonical`, also
    # covers a reply whose persistence failed and a persistence error after
    # `canonical` was assigned.
    response_text = assistant_reply_text
    if response_text and not error_occurred:
        quiz_in_reply = _parse_quiz_json(response_text)
        if quiz_in_reply:
            response_text = json.dumps(_redact_quiz(quiz_in_reply), ensure_ascii=False)

    payload = {"ok": True, "model_text": response_text}
    if new_session_title:
        payload["session_title"] = new_session_title
    if error_occurred:
        payload["error"] = True
    return JsonResponse(payload)


@require_http_methods(["POST"])
@login_required
def api_reset(request):
    request.session.pop("session_id", None)
    return JsonResponse({"ok": True})


@login_required
def api_list_sessions(request):
    """Return the current user's own sessions, or a student's for teacher/admin.

    Staff name the student with student_id; without it they get their own
    chats, which for a teacher are their test chats.
    """
    if not is_teacher_or_admin(request.user) or "student_id" not in request.GET:
        sessions = Session.objects.filter(owner=request.user).order_by("-created_at")
    else:
        student_id_raw = request.GET.get("student_id")
        try:
            student_id = int(student_id_raw)
        except (TypeError, ValueError):
            return JsonResponse({"sessions": []})
        # An id past 64 bits would overflow the query below; no user has one.
        if not _INT64_MIN <= student_id <= _INT64_MAX:
            return JsonResponse({"sessions": []})

        # Staff other than the district admin may only list sessions for
        # students they can see, matching api_session_messages,
        # api_export_chats and progress_detail. Without this any teacher could
        # enumerate any user's sessions by id — including other teachers' and
        # admins'.
        if not is_admin(request.user):
            try:
                student_profile = StudentProfile.objects.get(user_id=student_id)
            except StudentProfile.DoesNotExist:
                return JsonResponse({"error": "Access denied"}, status=403)

            if not can_view_student(request.user, student_profile):
                return JsonResponse({"error": "Access denied"}, status=403)

        # Even a student a teacher can see only shows the chats that teacher may
        # read (see visible_sessions).
        sessions = visible_sessions(request.user).filter(owner_id=student_id).order_by("-created_at")

    data = [
        {"id": str(s.id), "title": s.title, "created_at": s.created_at.isoformat(),
         "section_id": s.section_id}
        for s in sessions
    ]
    return JsonResponse({"sessions": data})


_PLAIN_NUMBER = re.compile(r"[+-]?(\d+\.?\d*|\.\d+)")
# An option number is short; a longer digit string is never one, and int() of
# thousands of digits raises.
_OPTION_NUMBER = re.compile(r"\d{1,9}")


def _is_choice_question(qdata) -> bool:
    """True if the student answers *qdata* by picking one of its options.

    That is _card_type: radio buttons for a question with an `answers` list
    unless it says it is short-answer, a text box for the rest. Only a choice
    question has option numbers: the radio value is 1-based, the
    model's `correct` is 0-based. A typed answer is never an option number.
    """
    if not isinstance(qdata, dict):
        return False
    answers = qdata.get("answers")
    if not isinstance(answers, list) or not answers:
        return False
    return _card_type(qdata) == "multiple-choice"


def _option_text(qdata, raw, base):
    """The option *raw* points at, or *raw* itself.

    *base* is 0 for the model's `correct` and 1 for a radio value. A typed
    answer, or a number outside the options, comes back unchanged.
    """
    if _is_choice_question(qdata) and _OPTION_NUMBER.fullmatch(raw):
        index = int(raw) - base
        if 0 <= index < len(qdata["answers"]):
            return str(qdata["answers"][index])
    return raw


def _answer_is_correct(qdata, user, key) -> bool:
    """Whether the stripped *user* answer matches the stripped *key*.

    A choice question compares the 1-based radio value with the 0-based key.
    Anything typed compares as text, ignoring case, except that two plain
    numbers compare as numbers (07 is 7, 7.0 is 7). "nan", "1e5" and "1,000"
    are not plain numbers and stay text.
    """
    if not user:
        return False
    if (_is_choice_question(qdata) and _OPTION_NUMBER.fullmatch(user)
            and _OPTION_NUMBER.fullmatch(key)):
        return int(user) - 1 == int(key)
    if _PLAIN_NUMBER.fullmatch(user) and _PLAIN_NUMBER.fullmatch(key):
        return Decimal(user) == Decimal(key)
    return user.lower() == key.lower()


def _quiz_attempt_items(test, quiz_answer, hide_key=False):
    """One row per question: what the student answered and whether it was right.

    The shape the result card reads. Both api_session_messages (a reload) and
    api_grade_quiz (the live result) build their rows here, so a quiz looks the
    same just after grading and after a reload. quiz_answer is the QuizAnswer
    row, or None for a quiz not yet answered; hide_key withholds the correct
    answer of a quiz its owner has not answered.
    """
    items = []
    if not isinstance(test, dict):
        return items
    for qid, qdata in test.items():
        qdata = qdata or {}
        correct_raw = str(qdata.get("correct", "")).strip()

        correct_display = _option_text(qdata, correct_raw, 0)

        user_display = ""
        is_correct = None

        if quiz_answer:
            answers_json = quiz_answer.answers_json or {}
            graded_json = quiz_answer.graded_json or {}
            user_raw = str(answers_json.get(qid, "")).strip()
            user_display = _option_text(qdata, user_raw, 1)

            grade_item = graded_json.get(qid)
            if isinstance(grade_item, dict) and "isCorrect" in grade_item:
                is_correct = bool(grade_item.get("isCorrect"))

        if hide_key:
            correct_display = ""

        items.append({
            "qid": qid,
            "student_answer": user_display,
            "correct_answer": correct_display,
            "is_correct": is_correct,
        })
    return items


def _pair_quizzes(messages, quizzes):
    """For each message, (parsed quiz, the Quiz row it is), either maybe None.

    A quiz message is the canonical JSON of the quiz _maybe_persist_quiz stored,
    so it belongs to the Quiz whose stored JSON it parses to. Counting quizzes
    instead drifted by one as soon as a message had no row (a reply that parsed
    but was not usable) or a row had no message, and every later quiz was
    paired with its neighbour's attempt. Two identical quizzes are paired in
    order. A quiz message that is not exactly a stored quiz (one from before
    quizzes were stored this way) pairs with nothing.
    """
    unused = list(quizzes)
    paired = []
    for message in messages:
        parsed = None if message["role"] == "user" else _parse_quiz_json(message["text"])
        match = None
        if parsed:
            match = next((q for q in unused if q.quiz_json == parsed), None)
            if match:
                unused.remove(match)
        paired.append((parsed, match))
    return paired


@login_required
@require_GET
def api_session_messages(request, session_id):
    try:
        session = Session.objects.select_related("owner").get(id=session_id)
    except Session.DoesNotExist:
        return HttpResponseBadRequest("Session not found or not owned by user")
    
    allowed = False

    if session.owner_id == request.user.id:
        allowed = True
    elif is_teacher_or_admin(request.user):
        allowed = True
        # Staff other than the district admin may read only the chats that
        # visible_sessions gives them: a teacher's own classes, not the
        # student's other chats.
        if not is_admin(request.user) and not can_view_session(request.user, session):
            return JsonResponse({"error": "Access denied"}, status=403)

    if not allowed:
        return JsonResponse({"error": "Access denied"}, status=403)

    chats = DBChat.objects.filter(session=session).order_by("created_at", "id")  # keep chronological order
    # Hide bootstrap messages from the UI. They are persisted so the LLM can
    # reconstruct context in _load_messages_from_db, but they must never be
    # shown to the student when viewing chat history (issue #35): the system
    # prompt and the student-information turn sent before the first reply.
    messages = [{"role": c.role, "text": c.message} for c in _visible_chats(chats)]

    quizzes = list(Quiz.objects.filter(session=session).order_by("started_at", "id"))
    quiz_answers = [quiz.answers.order_by("-submitted_at").first() for quiz in quizzes]
    answer_of = {quiz.id: answer for quiz, answer in zip(quizzes, quiz_answers)}

    # Each message says which Quiz it is, so the pages never count quizzes.
    paired = _pair_quizzes(messages, quizzes)
    for message, (parsed, quiz) in zip(messages, paired):
        message["quiz_id"] = str(quiz.id) if quiz else None

    # The owner must not see the answer key of a quiz they have not answered,
    # whether a student or a teacher in a test chat. Staff reading someone
    # else's chat always see it. A quiz-shaped message that is no stored quiz,
    # or one whose quiz is unanswered, is redacted: a mismatch costs the
    # student a highlight and never leaks a key.
    hide_unanswered_keys = session.owner_id == request.user.id
    for message, (parsed, quiz) in zip(messages, paired):
        if parsed:
            # Always the normalized quiz, the shape the pages draw a card from.
            answered = quiz is not None and answer_of[quiz.id] is not None
            shown = (_with_card_types(parsed) if answered or not hide_unanswered_keys
                     else _redact_quiz(parsed))
            message["text"] = json.dumps(shown, ensure_ascii=False)
        elif (hide_unanswered_keys and message["role"] != "user"
                and _carries_answer_key(message["text"])):
            message["text"] = UNREADABLE_QUIZ_MESSAGE

    quiz_attempts = []
    for quiz, quiz_answer in zip(quizzes, quiz_answers):
        test = (quiz.quiz_json or {}).get("test") or {}
        quiz_attempts.append({
            "quiz_id": str(quiz.id),
            "status": quiz.status,
            "has_submission": quiz_answer is not None,
            "items": _quiz_attempt_items(
                test, quiz_answer, hide_key=hide_unanswered_keys and quiz_answer is None),
        })

    # set the active session for subsequent api_chat persistence
    if session.owner_id == request.user.id:
        request.session['session_id'] = str(session.id)

    # The page shows the notice for the chat it has open, so switching to a
    # session that already has messages updates it too. Only the owner's page
    # does that; a teacher reading a transcript has no use for it.
    notice = None
    if session.owner_id == request.user.id:
        notice = curriculum_notice(session_scope(session))

    return JsonResponse({
        "ok": True, "messages": messages, "quiz_attempts": quiz_attempts,
        "curriculum_notice": notice,
    })


@require_http_methods(["POST"])
@login_required
def api_session_init(request, session_id):
    """
    Initialize an existing session (StartChat + persist first messages).
    Use this when the session exists but has no messages yet.
    """
    try:
        session = Session.objects.get(id=session_id, owner=request.user)
    except Session.DoesNotExist:
        return JsonResponse({"ok": False, "error": "Session not found"}, status=404)

    # A second system prompt appended mid-history would contradict the first.
    if DBChat.objects.filter(session=session).exists():
        return JsonResponse({"ok": False, "error": "Session already initialised"}, status=409)

    # Same persona source as api_new_session. This used to hard-code a school,
    # grade and class list, so a session bootstrapped through this path told the
    # tutor things about the student that were simply untrue.
    scope = session_scope(session)
    name, school, grade, classes = _student_context(
        request.user, session.section if scope is not None else None
    )

    ensure_llm_initialized()
    if model is None or tokenizer is None:
        return JsonResponse({"ok": False, "error": "Model unavailable"}, status=503)

    try:
        assistant_msg, messages = _adapter().start_chat(
            model, tokenizer, name, school, grade, classes, scope=scope
        )
    except Exception:
        logger.exception("start_chat failed")
        return JsonResponse(
            {"ok": False, "error": "The tutor could not start this session."}, status=500
        )

    for msg in messages:
        role = msg.get("role")
        content = msg.get("content")
        if content:
            DBChat.objects.create(session=session, role=role, message=content)

    request.session['session_id'] = str(session.id)

    return JsonResponse({
        "ok": True,
        "model_text": assistant_msg or "Hello!",
        "curriculum_notice": curriculum_notice(scope),
    })


@require_http_methods(["DELETE"])
@login_required
def api_delete_session(request, session_id):
    session = get_object_or_404(Session, id=session_id, owner=request.user)
    session.delete()
    return JsonResponse({"ok": True, "status": "deleted"})


@require_http_methods(["POST"])
@login_required
def api_rename_session(request, session_id):
    try:
        data = json.loads(request.body.decode("utf-8")) if request.body else {}
    except Exception:
        return HttpResponseBadRequest("Invalid JSON")
    if not isinstance(data, dict):
        return HttpResponseBadRequest("Expected a JSON object")
    new_title = (data.get("title") or "").strip()
    if not new_title:
        return HttpResponseBadRequest("title is required")
    if len(new_title) > MAX_TITLE_LENGTH:
        return HttpResponseBadRequest(f"title must be at most {MAX_TITLE_LENGTH} characters")
    session = get_object_or_404(Session, id=session_id, owner=request.user)
    session.title = new_title
    session.save(update_fields=["title"])
    return JsonResponse({"ok": True, "id": str(session.id), "title": session.title})


@require_http_methods(["POST"])
@login_required
def api_select_session(request, session_id):
    """
    Select an existing DB session. Sets request.session['session_id'] so
    subsequent api_chat calls persist messages to the correct session.
    """
    try:
        session = Session.objects.get(id=session_id, owner=request.user)
    except Session.DoesNotExist:
        return JsonResponse({"ok": False, "error": "Session not found"}, status=404)

    request.session['session_id'] = str(session.id)

    return JsonResponse({"ok": True})


@require_http_methods(["POST"])
@login_required
def api_grade_quiz(request):
    try:
        data = json.loads(request.body.decode("utf-8"))
    except Exception:
        return HttpResponseBadRequest("Invalid JSON")
    if not isinstance(data, dict):
        return HttpResponseBadRequest("Expected a JSON object")

    session = _resolve_session(request, data)
    if session is None:
        return HttpResponseBadRequest("Session not found")

    quiz =Quiz.objects.filter(session=session, status="active").order_by("-started_at").first()
    if quiz is None:
        return JsonResponse({
            "ok": True,
            "model_text": "No active quiz",
            "error": True
        })
    
    quiz_obj = quiz.quiz_json
    # A quiz stored before its questions were checked at creation can still be
    # active. Grading it would score every answer against a missing key, mark it
    # wrong and feed the dashboard average, so it is closed unscored instead.
    if not _is_usable_quiz(quiz_obj):
        quiz.status = "submitted"
        quiz.ended_at = timezone.now()
        quiz.save(update_fields=["status", "ended_at"])
        return JsonResponse({
            "ok": True,
            "model_text": "No active quiz",
            "error": True
        })

    test = (quiz_obj or {}).get("test") or {}
    q_items = list(test.items())

    # New clients send {qid: "<1-based option>"}, so a skipped question cannot
    # shift the answers after it onto the wrong question. A string is the old
    # positional CSV, kept for clients that have not reloaded.
    raw_answers = data.get("answers")
    answers_by_qid = None
    answers = []
    if isinstance(raw_answers, dict):
        if not raw_answers:
            return HttpResponseBadRequest("answers is required")
        answers_by_qid = {str(k): v for k, v in raw_answers.items()}
    elif isinstance(raw_answers, str):
        csv_string = raw_answers.strip()
        if not csv_string:
            return HttpResponseBadRequest("answers is required")
        answers = parse_csv_answers(csv_string)
    elif raw_answers is None:
        return HttpResponseBadRequest("answers is required")
    else:
        return HttpResponseBadRequest("answers must be an object or a string")

    total_points = 0.0
    earned_points = 0.0
    graded_feedback = {}  # qid -> message (for frontend modal)
    graded_json = {}      # qid -> structured grading (for persistence/analytics)
    answers_json = {}     # qid -> raw submitted answer token

    for idx, (qid, qdata) in enumerate(q_items):
        correct = qdata.get("correct")

        # Every question is worth one point. The model's own `points` is not
        # read: float() accepts "nan", "inf" and negatives, which poison the
        # averages built from these totals.
        possible = 1.0

        total_points += possible
        if answers_by_qid is not None:
            user_ans = answers_by_qid.get(qid)
            if user_ans is None:
                user_ans = ""
        else:
            user_ans = answers[idx] if idx < len(answers) else ""

        # Normalize strings
        user_ans_str = str(user_ans).strip()
        correct_str = str(correct).strip()

        is_correct = _answer_is_correct(qdata, user_ans_str, correct_str)

        # Human-friendly versions: a choice question shows the option's text.
        correct_display = _option_text(qdata, correct_str, 0)
        user_display = _option_text(qdata, user_ans_str, 1)

        if is_correct:
            feedback = "correct"
        else:
            if user_display:
                feedback = f"incorrect: Your answer: {user_display}. Correct: {correct_display}"
            else:
                feedback = f"incorrect: Answer was {correct_display}"

        earned_points += possible if is_correct else 0
        graded_feedback[qid] = feedback
        graded_json[qid] = {
            "isCorrect": is_correct,
            "studentAnswer": user_display,
            "correctAnswer": correct_display,
        }
        answers_json[qid] = user_ans_str
        
    quiz.possible_pts = total_points
    quiz.earned_pts = earned_points
    quiz.status = "graded"
    quiz.ended_at = timezone.now()
    quiz.save(update_fields=["status", "possible_pts", "earned_pts", "ended_at"])

    quiz_answer = QuizAnswer.objects.create(
        quiz=quiz,
        answers_json=answers_json,
        graded_json=graded_json,
    )

    # Refresh cached StudentProgress so the dashboard quiz_average reflects
    # this attempt immediately. A recompute failure must not fail grading.
    try:
        _refresh_progress(request.user)
    except Exception:
        logger.exception("Progress recompute after grading failed")

    # Return structured JSON (frontend will parse and display it)
    feedback_json = json.dumps(graded_feedback)
    # The full quiz, answer key included, now that it has been answered: the
    # student's view was sent it without `correct` and re-renders from this.
    # `items` is the same per-question result a reload gets, for the result card.
    return JsonResponse({
        "ok": True,
        "model_text": feedback_json,
        "quiz": _with_card_types({"test": test})["test"],
        "items": _quiz_attempt_items(test, quiz_answer),
    })
