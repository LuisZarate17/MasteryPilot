"""Course baseline libraries and section libraries.

A course has a baseline library that every one of its sections shares, and each
section has a library of its own. The district admin and the school's admin
run the baseline; a section's teacher, and those two, manage the section's own
files; the school admin and the section's teacher (not the district admin)
choose which baseline files the section uses.

Like the management screens, every change is a POST with an `action` field
that reports its outcome with a message and redirects, a delete asks first,
and anyone who may not use a page or action gets a 404, so ids reveal nothing.
"""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import FileResponse, Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods
import os

from ..library import delete_file, refresh_course_index, store_upload
from ..models import BaselineExclusion, Course, CurriculumFile, Section
from ..utils import (
    can_manage_baseline, can_manage_section_files, can_open_section_library,
    can_toggle_exclusions, can_view_file,
)
from .curriculum import _INDEX_NOT_UPDATED
from .school import _confirm_delete, _count, _find


def _refresh_index_after_change(request, course_id):
    """Rebuild that course's search index, warning if it could not be."""
    if not refresh_course_index(course_id):
        messages.warning(request, _INDEX_NOT_UPDATED)


def _upload(request, course, section):
    """Handle the upload form of a baseline (*section* None) or a section library."""
    uploaded = request.FILES.get("file")
    if not uploaded:
        messages.error(request, "Choose a file to upload.")
        return

    replace = request.POST.get("replace") in ("1", "on")
    saved, problem, replaced = store_upload(
        uploaded, course=course, section=section, user=request.user, replace=replace,
    )
    if saved is None:
        messages.error(request, problem)
    elif problem:
        # Replacing a file with its own bytes: nothing changed, nothing to reindex.
        messages.info(request, problem)
    else:
        messages.success(request, f"Replaced {saved.name}." if replaced else f"Uploaded {saved.name}.")
        _refresh_index_after_change(request, course.id)


def _delete_confirmed(request, curriculum_file):
    name = curriculum_file.name
    delete_file(curriculum_file)
    messages.success(request, f"Deleted {name}.")
    _refresh_index_after_change(request, curriculum_file.course_id)


# ── A course's baseline ──────────────────────────────────────────────────────

def _baseline_upload(request, course):
    _upload(request, course, None)


def _baseline_delete(request, course):
    curriculum_file = _find(course.files.filter(section=None), request.POST.get("file_id"))
    if curriculum_file is None:
        messages.error(request, "That file was not found.")
        return None

    if request.POST.get("confirm") != "1":
        switched_off = curriculum_file.exclusions.count()
        return _confirm_delete(
            request,
            f"Delete {curriculum_file.name}?",
            [
                f"It is removed from the {course.name} baseline, so every section of the course loses it.",
                f"{_count(switched_off, 'section')} had switched it off.",
                "This cannot be undone.",
            ],
            {"action": "delete", "file_id": curriculum_file.id},
            reverse("course_library", args=[course.id]),
            f"Back to {course.name}",
        )

    _delete_confirmed(request, curriculum_file)
    return None


BASELINE_ACTIONS = {
    "upload": _baseline_upload,
    "delete": _baseline_delete,
}


def _course_for(user, raw_id):
    """The Course whose baseline *user* may manage, or a 404 (the same for 'no such id')."""
    course = _find(Course.objects.select_related("school"), raw_id)
    if course is None or not can_manage_baseline(user, course):
        raise Http404("Not found")
    return course


@require_http_methods(["GET", "POST"])
@login_required
def course_library(request, course_id):
    course = _course_for(request.user, course_id)

    if request.method == "POST":
        handler = BASELINE_ACTIONS.get(request.POST.get("action"))
        if handler is None:
            messages.error(request, "Unknown action.")
        else:
            response = handler(request, course)
            if response is not None:
                return response
        return redirect("course_library", course_id=course.id)

    return render(request, "library/course.html", {
        "course": course,
        "files": course.files.filter(section=None).select_related("uploaded_by"),
        "sections": course.sections.select_related("teacher__user").order_by("teacher__display_name", "id"),
    })


# ── One section ──────────────────────────────────────────────────────────────

def _section_upload(request, section):
    if not can_manage_section_files(request.user, section):
        messages.error(request, "You cannot add files to this section.")
        return
    _upload(request, section.course, section)


def _section_delete(request, section):
    if not can_manage_section_files(request.user, section):
        messages.error(request, "You cannot delete files from this section.")
        return None
    curriculum_file = _find(section.files.all(), request.POST.get("file_id"))
    if curriculum_file is None:
        messages.error(request, "That file was not found.")
        return None

    if request.POST.get("confirm") != "1":
        return _confirm_delete(
            request,
            f"Delete {curriculum_file.name}?",
            [f"It is removed from {section}'s library.", "This cannot be undone."],
            {"action": "delete", "file_id": curriculum_file.id},
            reverse("section_library", args=[section.id]),
            f"Back to {section}",
        )

    _delete_confirmed(request, curriculum_file)
    return None


def _baseline_file_of(request, section):
    """The baseline file of the section's course the POST names, else None after reporting."""
    if not can_toggle_exclusions(request.user, section):
        messages.error(request, "Only the school admin and the section's teacher can choose which baseline files it uses.")
        return None
    curriculum_file = _find(
        section.course.files.filter(section=None), request.POST.get("file_id"),
    )
    if curriculum_file is None:
        messages.error(request, "That baseline file was not found.")
    return curriculum_file


def _section_exclude(request, section):
    curriculum_file = _baseline_file_of(request, section)
    if curriculum_file is None:
        return
    BaselineExclusion.objects.get_or_create(section=section, file=curriculum_file)
    messages.success(request, f"{curriculum_file.name} is now off for this section.")


def _section_include(request, section):
    curriculum_file = _baseline_file_of(request, section)
    if curriculum_file is None:
        return
    BaselineExclusion.objects.filter(section=section, file=curriculum_file).delete()
    messages.success(request, f"{curriculum_file.name} is now on for this section.")


SECTION_ACTIONS = {
    "upload": _section_upload,
    "delete": _section_delete,
    "exclude": _section_exclude,
    "include": _section_include,
}


@require_http_methods(["GET", "POST"])
@login_required
def section_library(request, section_id):
    section = _find(
        Section.objects.select_related("course__school", "teacher__user"), section_id,
    )
    if section is None or not can_open_section_library(request.user, section):
        raise Http404("Not found")

    if request.method == "POST":
        handler = SECTION_ACTIONS.get(request.POST.get("action"))
        if handler is None:
            messages.error(request, "Unknown action.")
        else:
            response = handler(request, section)
            if response is not None:
                return response
        return redirect("section_library", section_id=section.id)

    course = section.course
    switched_off = set(section.exclusions.values_list("file_id", flat=True))
    baseline = [
        (f, f.id not in switched_off)
        for f in course.files.filter(section=None).select_related("uploaded_by")
    ]
    return render(request, "library/section.html", {
        "section": section,
        "course": course,
        "baseline": baseline,
        "files": section.files.select_related("uploaded_by"),
        "can_toggle": can_toggle_exclusions(request.user, section),
        "can_manage": can_manage_section_files(request.user, section),
        "can_see_course": can_manage_baseline(request.user, course),
        # Only the section's own teacher; an admin who can open the page but
        # does not teach it has no test chat there.
        "can_try_tutor": section.teacher.user_id == request.user.id,
    })


# ── Reading a file ───────────────────────────────────────────────────────────

@require_GET
@login_required
def library_file(request, file_id):
    curriculum_file = _find(
        CurriculumFile.objects.select_related("course__school", "section__course__school", "section__teacher"),
        file_id,
    )
    if curriculum_file is None or not can_view_file(request.user, curriculum_file):
        raise Http404("Not found")

    path = curriculum_file.path()
    if not os.path.isfile(path):
        raise Http404("File not found")

    return FileResponse(open(path, "rb"), as_attachment=False, filename=curriculum_file.name)
