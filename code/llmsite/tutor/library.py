"""Storing and removing the documents in course and section libraries, and
what a class's chat may search.

A document is written to a temporary file beside its destination first, so a
refused upload (a duplicate, a bad name) leaves nothing behind and a replaced
document is never half-written. Only once the checks pass is the database row
saved and the temporary file moved into place, inside one transaction: if the
move fails the row change is rolled back too.
"""

from django.conf import settings
from django.core.exceptions import SuspiciousFileOperation
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.text import get_valid_filename
from dataclasses import dataclass
import hashlib
import logging
import os
import tempfile

from .models import Course, CurriculumFile, Section, library_folder

logger = logging.getLogger(__name__)


# Extension -> content types a browser might plausibly send for it.
#
# The extension is the real control: it decides which extractor rag.py runs,
# and these files are only ever read as text, never executed. The content type
# is client-supplied and trivially forged, so it is a guard against an obvious
# mistake — uploading a spreadsheet named .txt — and not a security boundary.
# It is a set per extension because browsers disagree: Firefox sends
# application/octet-stream for .md, Chrome sends text/markdown or nothing at
# all, and a strict single-value match rejected all of them.
#
# rag.EXTRACTORS is the other half of this list. Anything indexable that is
# missing here can only reach the corpus by someone copying it onto the server
# by hand, which is how md, docx and json sat unreachable through the UI while
# being fully supported and tested underneath.
ALLOWED_UPLOAD_TYPES = {
    "txt": {"text/plain", "application/octet-stream", ""},
    "md": {"text/markdown", "text/x-markdown", "text/plain", "application/octet-stream", ""},
    "json": {"application/json", "text/json", "text/plain", "application/octet-stream", ""},
    "pdf": {"application/pdf", "application/x-pdf"},
    "docx": {
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/octet-stream",
    },
}

MAX_UPLOAD_SIZE = 100 * 1024 * 1024  # 100 MB

MAX_NAME_LENGTH = 255  # CurriculumFile.name


def _declared_type(uploaded):
    """Content type without parameters, lowercased. 'text/plain; charset=x' -> 'text/plain'."""
    return (uploaded.content_type or "").split(";")[0].strip().lower()


def checked_name(uploaded):
    """(file name, None) if *uploaded* may be stored, else (None, why not)."""
    if uploaded.size > MAX_UPLOAD_SIZE:
        return None, "That file is too large. The limit is 100 MB."

    try:
        name = get_valid_filename(os.path.basename(uploaded.name or ""))
    except SuspiciousFileOperation:
        # Empty, "." and ".." have no usable name.
        return None, "That file name is not allowed."
    if not name or name in {".", ".."} or len(name) > MAX_NAME_LENGTH:
        return None, "That file name is not allowed."

    # os.path.splitext, so a double extension cannot sneak past.
    ext = os.path.splitext(name)[1].lstrip(".").lower()
    if ext not in ALLOWED_UPLOAD_TYPES:
        return None, (
            "Unsupported file type. Upload one of: "
            + ", ".join(f".{e}" for e in ALLOWED_UPLOAD_TYPES) + "."
        )

    # The declared content type has to be plausible for that extension.
    if _declared_type(uploaded) not in ALLOWED_UPLOAD_TYPES[ext]:
        return None, f"{name} does not look like a .{ext} file."
    return name, None


def _inside(path, folder):
    return os.path.dirname(os.path.realpath(path)) == os.path.realpath(folder)


def _duplicate_message(course, section, sha256, existing):
    """Why a file with these bytes is refused, or None if its bytes are new.

    A section's file may not repeat a baseline file of the course or another
    file of the section; a baseline file may not repeat another baseline file.
    *existing*, the file being replaced, never counts.
    """
    same = CurriculumFile.objects.filter(course=course, sha256=sha256)
    if existing is not None:
        same = same.exclude(pk=existing.pk)
    twin = same.filter(section=None).first()
    if twin is not None:
        if section is None:
            return f"This file is identical to {twin.name}, already in the {course.name} baseline."
        return f"This file is identical to {twin.name} in the {course.name} baseline."
    if section is not None:
        twin = same.filter(section=section).first()
        if twin is not None:
            return f"This file is identical to {twin.name}, already in this section."
    return None


def store_upload(uploaded, *, course, section, user, replace):
    """Save *uploaded* into the library of *section*, or of *course*'s baseline if None.

    Returns (CurriculumFile or None, error message or None, replaced). A
    refusal is (None, why, False). The one case that is neither a refusal nor
    a change is replacing a file with its own bytes, which returns the file
    with a message saying nothing changed.
    """
    name, error = checked_name(uploaded)
    if error:
        return None, error, False

    folder = library_folder(course.school_id, course.id, section.id if section else None)
    # The folders this call creates are taken away again unless a file ends up
    # saved in them, so a refused upload leaves no empty folder behind.
    created = _missing_folders(folder)
    result = (None, None, False)
    try:
        os.makedirs(folder, exist_ok=True)
        result = _store_in_folder(
            uploaded, name, folder, course=course, section=section, user=user, replace=replace,
        )
        return result
    finally:
        if result[0] is None:
            _remove_empty_folders(created)


def _missing_folders(folder):
    """*folder* and those of its parents that do not exist yet, innermost first.

    Stops at the curriculum root, which is never included, and never goes
    outside it.
    """
    root = os.path.abspath(str(settings.CURRICULUM_ROOT))
    missing = []
    path = os.path.abspath(folder)
    while path.startswith(root + os.sep) and not os.path.exists(path):
        missing.append(path)
        path = os.path.dirname(path)
    return missing


def _remove_empty_folders(folders):
    """Remove *folders*, innermost first, stopping at the first that will not go.

    os.rmdir only removes an empty folder, so a folder that has since received
    a file (another upload racing this one) is left alone. Never raises.
    """
    for path in folders:
        try:
            os.rmdir(path)
        except OSError:
            return


def _store_in_folder(uploaded, name, folder, *, course, section, user, replace):
    """The part of store_upload that runs once *folder* exists."""
    root = os.path.realpath(str(settings.CURRICULUM_ROOT))
    if not os.path.realpath(folder).startswith(root + os.sep):
        return None, "That file name is not allowed.", False

    # Case-insensitive, because the disk may be: two names differing only in
    # case would otherwise be two rows for one file. Matched here rather than
    # with name__iexact, which SQLite only folds for ASCII.
    existing = next(
        (f for f in CurriculumFile.objects.filter(course=course, section=section)
         if f.name.casefold() == name.casefold()),
        None,
    )
    if existing is not None:
        name = existing.name
    destination = os.path.join(folder, name)
    if not _inside(destination, folder):
        return None, "That file name is not allowed.", False

    if existing is not None and not replace:
        return None, (
            f"A file named {name} already exists here. "
            "Tick “Replace” to overwrite it."
        ), False

    try:
        temp = tempfile.NamedTemporaryFile(dir=folder, prefix=".upload-", suffix=".part", delete=False)
    except FileNotFoundError:
        # A refused upload that made this new folder a moment ago may just have
        # removed it again (see store_upload); make it once more.
        os.makedirs(folder, exist_ok=True)
        temp = tempfile.NamedTemporaryFile(dir=folder, prefix=".upload-", suffix=".part", delete=False)
    try:
        digest = hashlib.sha256()
        size = 0
        with temp:
            for chunk in uploaded.chunks():
                temp.write(chunk)
                digest.update(chunk)
                size += len(chunk)
                if size > MAX_UPLOAD_SIZE:
                    return None, "That file is too large. The limit is 100 MB.", False
        sha256 = digest.hexdigest()

        # A row whose bytes have gone missing is repaired by saving them again.
        if existing is not None and existing.sha256 == sha256 and os.path.isfile(destination):
            return existing, f"{name} is already identical; nothing changed.", False

        duplicate = _duplicate_message(course, section, sha256, existing)
        if duplicate:
            return None, duplicate, False

        os.chmod(temp.name, 0o644)
        try:
            with transaction.atomic():
                if existing is not None:
                    existing.sha256 = sha256
                    existing.size = size
                    existing.uploaded_by = user
                    existing.uploaded_at = timezone.now()
                    saved = existing
                else:
                    saved = CurriculumFile(
                        course=course, section=section, name=name, sha256=sha256,
                        size=size, uploaded_by=user,
                    )
                saved.save()
                os.replace(temp.name, destination)
        except IntegrityError:
            # Someone uploaded the same name between the check and the save.
            return None, f"A file named {name} already exists here.", False
        except OSError:
            logger.warning("Could not store %s", destination, exc_info=True)
            return None, f"{name} could not be saved. Try again.", False
        return saved, None, existing is not None
    finally:
        try:
            os.remove(temp.name)
        except FileNotFoundError:
            pass


def delete_file(curriculum_file):
    """Delete the row, its exclusions and (once committed) its bytes on disk."""
    with transaction.atomic():
        curriculum_file.delete()


# ── What a class's chat may search ───────────────────────────────────────────

CURRICULUM_NOTICE = "Your teacher hasn't added curriculum for this class yet."
NO_CLASS_NOTICE = (
    "This chat isn't linked to a class, so the tutor is answering from general knowledge."
)
NOT_IN_A_CLASS = "You're not in a class yet. Ask your school to add you to one."


@dataclass(frozen=True)
class SearchScope:
    """Which files of which course one chat may draw on.

    *folder* is the course's folder (holding baseline/ and sections/), *index_dir*
    where its search index is kept, and *allowed_files* the paths inside *folder*
    that may be searched, "/" separated.
    """
    course_id: int
    folder: str
    index_dir: str
    allowed_files: frozenset


def chat_sections(user):
    """The sections *user* can chat in.

    The ones they are enrolled in as a student, plus the ones they teach: a
    teacher's chats are test chats, which only they see. A teacher taken off a
    section loses it here, so session_scope gives their old chat in it no files.
    """
    return (
        Section.objects
        .filter(Q(enrollments__student__user=user) | Q(teacher__user=user))
        .select_related("course__school", "teacher__user")
        .distinct()
        .order_by("course__name", "id")
    )


def course_folder(school_id, course_id):
    """The folder holding a course's baseline and section libraries."""
    return os.path.dirname(library_folder(school_id, course_id))


def search_scope(section):
    """What a chat in *section* may search, or None when it has no section.

    The course's baseline files except those the section has switched off,
    plus the section's own files. Never another section's or course's files.
    """
    if section is None:
        return None
    switched_off = set(section.exclusions.values_list("file_id", flat=True))
    allowed = {
        f"baseline/{name}"
        for pk, name in section.course.files.filter(section=None).values_list("id", "name")
        if pk not in switched_off
    }
    allowed.update(
        f"sections/{section.id}/{name}"
        for name in section.files.values_list("name", flat=True)
    )
    return SearchScope(
        course_id=section.course_id,
        folder=course_folder(section.course.school_id, section.course_id),
        index_dir=str(settings.RAG_INDEX_DIR),
        allowed_files=frozenset(allowed),
    )


def session_scope(session):
    """The scope of *session*'s chat, now.

    The section counts only while its owner is still in it, so a student who
    left the class or a teacher taken off it stops searching its files.
    """
    if session.section_id is None:
        return None
    if not chat_sections(session.owner).filter(pk=session.section_id).exists():
        return None
    return search_scope(session.section)


def curriculum_notice(scope):
    """The notice for a chat that has nothing to search, else None.

    Two cases: no class at all (none chosen, one the user has left, or a chat
    from before classes), and a class whose files are all missing or switched off.
    """
    if scope is None:
        return NO_CLASS_NOTICE
    if not scope.allowed_files:
        return CURRICULUM_NOTICE
    return None


# ── The search indexes ───────────────────────────────────────────────────────

def refresh_course_index(course_id):
    """Rebuild the search index of one course after its files changed.

    Returns True when the index now matches the folder and False when it could
    not be updated; it never raises, because the file change itself has
    already happened and must not be reported as a failure.

    The rebuild is slow (tens of seconds for a textbook), so it is done in the
    request of the staff member who changed the library rather than in the
    first student's chat. Chatting re-checks the folder, which is what catches
    a server restart or a rebuild that failed here. invalidate() comes first so
    the rebuild cannot be skipped as current.

    Imported here rather than at module scope: rag is import-safe, but this
    keeps the dependency visible at the call sites that create it.
    """
    try:
        import rag

        school_id = Course.objects.filter(pk=course_id).values_list("school_id", flat=True).first()
        if school_id is None:
            # Deleted; its index is dropped when the delete commits (models.py).
            return True
        folder = course_folder(school_id, course_id)
        index = rag.course_index(course_id, folder, str(settings.RAG_INDEX_DIR))
        index.invalidate()
        index.ensure_curriculum_loaded(folder)
    except Exception as exc:
        # The RAG stack is optional; the dashboard must work without it.
        logger.warning("Could not rebuild the RAG index for course %s: %s", course_id, exc)
        return False
    return True
