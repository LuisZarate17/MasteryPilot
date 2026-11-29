"""The search-index refresh after a library change, and chat transcript export.

The library screens themselves are in library.py.
"""

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required, user_passes_test
from django.http import HttpResponse, HttpResponseBadRequest, JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_GET
import csv
import json
import logging
import re

# Re-exported: the upload rules moved to tutor/library.py, and callers and
# tests still import them from here.
from ..library import ALLOWED_UPLOAD_TYPES, MAX_UPLOAD_SIZE, _declared_type  # noqa: F401
from ..models import Chat as DBChat, Session, StudentProfile
from ..utils import can_view_student, is_admin, is_teacher_or_admin
from .chat import _visible_chats

logger = logging.getLogger(__name__)


_INDEX_NOT_UPDATED = (
    "The tutor's search index could not be updated; it will be rebuilt when "
    "the next chat starts."
)


def _refresh_rag_index():
    """Rebuild the retrieval index after the curriculum changed.

    Returns True when the index now matches the folder and False when it could
    not be updated; it never raises, because the file change itself has
    already happened and must not be reported as a failure.

    The rebuild is slow (tens of seconds for the textbook), so it is done here,
    in the request of the staff member who changed the curriculum, rather than
    in the first student's "New session". Opening a session still re-checks the
    folder, which is what catches a server restart or a rebuild that failed
    here. invalidate() comes first so the rebuild cannot be skipped as current.

    Imported here rather than at module scope: rag is import-safe, but this
    keeps the dependency visible at the two call sites that create it.
    """
    try:
        import rag

        rag.invalidate()
        rag.ensure_curriculum_loaded(str(settings.CURRICULUM_ROOT))
    except Exception as exc:
        # The RAG stack is optional; the dashboard must work without it.
        logger.warning("Could not rebuild the RAG index: %s", exc)
        return False
    return True


def _refresh_after_files_deleted(request, files):
    """Rebuild the search index if a delete just removed *files* curriculum documents."""
    if files and not _refresh_rag_index():
        messages.warning(request, _INDEX_NOT_UPDATED)


# A spreadsheet runs a cell that starts with one of these as a formula, and
# the message, title and names in an export are all written by students.
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _csv_safe(value):
    """*value* with a leading ' if a spreadsheet would read it as a formula."""
    if isinstance(value, str) and value.startswith(_CSV_FORMULA_PREFIXES):
        return "'" + value
    return value


@login_required
@user_passes_test(is_teacher_or_admin)
@require_GET
def api_export_chats(request):
    export_format = (request.GET.get("format") or "csv").strip().lower()
    if export_format not in {"csv", "json"}:
        return HttpResponseBadRequest("format must be csv or json")

    student_id_raw = request.GET.get("student_id")
    try:
        student_id = int(student_id_raw)
    except (TypeError, ValueError):
        return HttpResponseBadRequest("student_id is required")

    User = get_user_model()
    try:
        target_user = User.objects.get(id=student_id)
    except User.DoesNotExist:
        return JsonResponse({"error": "Student not found"}, status=404)

    try:
        target_student = StudentProfile.objects.get(user=target_user)
    except StudentProfile.DoesNotExist:
        return JsonResponse({"error": "Student not found"}, status=404)

    # The district admin can export any student; everyone else only the
    # students they can see.
    if not is_admin(request.user):
        if not can_view_student(request.user, target_student):
            return JsonResponse({"error": "Access denied"}, status=403)

    sessions = list(
        Session.objects.filter(owner=target_user).order_by("created_at", "id")
    )
    session_ids = [s.id for s in sessions]
    # Export what the student and the tutor actually said, matching what
    # api_session_messages shows on screen.
    #
    # Two kinds of row are backend scaffolding rather than conversation. The
    # system prompt is stored once per session and is byte-identical every
    # time — a 330-message export of 64 sessions was 62% repetitions of the
    # same 2,608 characters — and it lives in source, so exporting it tells a
    # teacher nothing while making the file harder to read. The bootstrap turn
    # is persisted with role="user" so the model sees the conversation it had,
    # but the student never typed it. _visible_chats drops both, per session.
    chats_by_session = {}
    for chat in (
        DBChat.objects
        .filter(session_id__in=session_ids)
        .select_related("session")
        .order_by("session__created_at", "created_at", "id")
    ):
        chats_by_session.setdefault(chat.session_id, []).append(chat)
    chats = [
        chat
        for session_chats in chats_by_session.values()
        for chat in _visible_chats(session_chats)
    ]

    exported_at = timezone.now()
    exported_at_iso = exported_at.isoformat()
    timestamp = exported_at.strftime("%Y%m%d_%H%M%S")
    safe_username = re.sub(r"[^A-Za-z0-9_-]", "_", target_user.username)
    filename = f"chat_export_{safe_username}_{timestamp}.{export_format}"

    if export_format == "csv":
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        writer = csv.writer(response)
        writer.writerow([
            "student_id",
            "student_username",
            "student_name",
            "session_id",
            "session_title",
            "session_created_at",
            "message_created_at",
            "role",
            "message",
        ])

        student_name = target_student.display_name or target_user.get_full_name() or target_user.username
        for chat in chats:
            writer.writerow([
                target_user.id,
                _csv_safe(target_user.username),
                _csv_safe(student_name),
                str(chat.session_id),
                _csv_safe(chat.session.title),
                chat.session.created_at.isoformat(),
                chat.created_at.isoformat(),
                chat.role,
                _csv_safe(chat.message),
            ])
        return response

    session_payload = {
        str(s.id): {
            "id": str(s.id),
            "title": s.title,
            "created_at": s.created_at.isoformat(),
            "messages": [],
        }
        for s in sessions
    }

    for chat in chats:
        session_payload[str(chat.session_id)]["messages"].append({
            "id": str(chat.id),
            "role": chat.role,
            "text": chat.message,
            "created_at": chat.created_at.isoformat(),
        })

    payload = {
        "exported_at": exported_at_iso,
        "student": {
            "id": target_user.id,
            "username": target_user.username,
            "name": target_student.display_name or target_user.get_full_name() or target_user.username,
            "email": target_user.email,
        },
        "sessions": list(session_payload.values()),
    }

    response = HttpResponse(
        json.dumps(payload, indent=2),
        content_type="application/json; charset=utf-8",
    )
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response
