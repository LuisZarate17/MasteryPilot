"""Management screens for schools, courses, sections and enrolment.

The district admin manages every school; a school admin manages their own.
Every change is a POST that reports its outcome with a message and redirects
back, so a reload never repeats it; a GET never changes anything. Anyone who
may not use a screen gets a 404, so ids do not reveal what exists.

Both screens take an `action` field and dispatch on it, which keeps the URL
list short. Deleting asks first: the first POST renders a confirmation page
that changes nothing, and only a second POST carrying `confirm=1` deletes.
"""

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, Prefetch
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from ..models import (
    AdminProfile, Course, CurriculumFile, Enrollment, School, SchoolAdminProfile, Section,
    StudentProfile, TeacherProfile,
)
from ..utils import is_admin, school_admin_school
from ..throttle import clear_account
from .accounts import _display_name_for_user, _may_manage, _password_problems, _split_full_name
from .curriculum import _refresh_after_files_deleted

MAX_DB_ID = 2**63  # ids are signed 64-bit; a larger one raises OverflowError in a query
MAX_GRADE_LENGTH = 50
MAX_NAME_LENGTH = 200


def _parse_id(raw):
    """The int *raw* spells if it could be a row id, else None."""
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if 0 <= value < MAX_DB_ID else None


def _find(queryset, raw):
    """The row of *queryset* whose id is *raw*, or None."""
    pk = _parse_id(raw)
    return queryset.filter(pk=pk).first() if pk is not None else None


def _checked_name(request, raw, taken, noun):
    """The trimmed name if usable, else None after reporting why.

    *taken* is the queryset the name must be unique within (compared without
    regard to case).
    """
    name = (raw or "").strip()
    if not name:
        messages.error(request, f"Enter a {noun} name.")
        return None
    if "\x00" in name:
        messages.error(request, f"A {noun} name cannot contain a null character.")
        return None
    max_length = taken.model._meta.get_field("name").max_length
    if len(name) > max_length:
        messages.error(request, f"A {noun} name can have at most {max_length} characters.")
        return None
    if taken.filter(name__iexact=name).exists():
        messages.error(request, f"There is already a {noun} called {name}.")
        return None
    return name


def _saved(request, save, noun, name):
    """Run *save*; False after reporting if the database's unique rule refuses it.

    The pre-check in _checked_name can lose a race to a concurrent request, so
    the unique constraint is the real guard. The savepoint keeps the
    connection usable afterwards.
    """
    try:
        with transaction.atomic():
            save()
    except IntegrityError:
        messages.error(request, f"There is already a {noun} called {name}.")
        return False
    return True


def _create_account(request, make_profile):
    """Validate the username, name and password fields, then create the account.

    Applies the rules of account_create. *make_profile(user, display_name)*
    adds the role's profile row. Returns the new User, or None after
    reporting what was wrong.
    """
    User = get_user_model()
    username = (request.POST.get("username") or "").strip()
    full_name = (request.POST.get("full_name") or "").strip()
    password = request.POST.get("password") or ""
    password_confirm = request.POST.get("password_confirm") or ""

    if not username or not password:
        messages.error(request, "Username and password are required.")
        return None
    try:
        User._meta.get_field("username").run_validators(username)
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
        return None
    if User.objects.filter(username=username).exists():
        messages.error(request, f"The username {username} is already taken.")
        return None
    if len(full_name) > MAX_NAME_LENGTH or "\x00" in full_name:
        messages.error(request, f"A name can have at most {MAX_NAME_LENGTH} characters and no null characters.")
        return None
    if password != password_confirm:
        messages.error(request, "The passwords do not match.")
        return None

    _, first_name, last_name = _split_full_name(full_name)
    # The user's first and last name columns are shorter than the display name.
    for part, field in ((first_name, "first_name"), (last_name, "last_name")):
        limit = User._meta.get_field(field).max_length
        if len(part) > limit:
            messages.error(
                request,
                f"The first word and the rest of the name can each have at most {limit} characters.",
            )
            return None
    # Unsaved user, so the similarity validator can compare against its fields.
    candidate = User(username=username, first_name=first_name, last_name=last_name)
    problems = _password_problems(password, candidate)
    if problems:
        messages.error(request, " ".join(problems))
        return None

    with transaction.atomic():
        user = User.objects.create_user(
            username=username, password=password, first_name=first_name, last_name=last_name,
        )
        make_profile(user, _display_name_for_user(user, full_name))
    return user


def _confirm_delete(request, heading, details, fields, cancel_url, cancel_label):
    """The page that asks before a delete; it changes nothing.

    *fields* are echoed back as hidden inputs, so the second POST repeats the
    first with `confirm=1`.
    """
    return render(request, "manage/confirm_delete.html", {
        "heading": heading,
        "details": details,
        "fields": fields,
        "cancel_url": cancel_url,
        "cancel_label": cancel_label,
    })


def _count(number, noun):
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


# ── District admin: the list of schools ─────────────────────────────────────

def _school_create(request):
    name = _checked_name(request, request.POST.get("name"), School.objects.all(), "school")
    if name is not None and _saved(request, lambda: School.objects.create(name=name), "school", name):
        messages.success(request, f"Created school {name}.")
    return redirect("manage_schools")


def _school_rename(request):
    school = _find(School.objects.all(), request.POST.get("school_id"))
    if school is None:
        messages.error(request, "That school was not found.")
        return redirect("manage_schools")
    name = _checked_name(
        request, request.POST.get("name"), School.objects.exclude(pk=school.pk), "school",
    )
    if name is not None:
        old_name, school.name = school.name, name
        if _saved(request, school.save, "school", name):
            messages.success(request, f"Renamed {old_name} to {name}.")
    return redirect("manage_schools")


def _school_delete(request):
    school = _find(School.objects.all(), request.POST.get("school_id"))
    if school is None:
        messages.error(request, "That school was not found.")
        return redirect("manage_schools")

    # Deleting would cascade the school admins' profiles and leave accounts
    # with no role, which the app treats as students.
    if school.admins.exists():
        messages.error(
            request,
            f"{school.name} still has school admins. Delete their accounts from the "
            "dashboard first, then delete the school.",
        )
        return redirect("manage_schools")

    if request.POST.get("confirm") != "1":
        courses = school.courses.count()
        sections = Section.objects.filter(course__school=school).count()
        enrolments = Enrollment.objects.filter(course__school=school).count()
        students = school.students.count()
        files = CurriculumFile.objects.filter(course__school=school).count()
        return _confirm_delete(
            request,
            f"Delete school {school.name}?",
            [
                f"This deletes {_count(courses, 'course')}, {_count(sections, 'section')} "
                f"and {_count(enrolments, 'enrolment')}.",
                f"It also deletes {_count(files, 'curriculum file')}.",
                f"{_count(students, 'student')} keep their accounts and lose their school.",
                "This cannot be undone.",
            ],
            {"action": "delete", "school_id": school.id},
            reverse("manage_schools"),
            "Back to schools",
        )

    name = school.name
    school.delete()
    messages.success(request, f"Deleted school {name}.")
    return redirect("manage_schools")


def _school_admin_appoint(request):
    school = _find(School.objects.all(), request.POST.get("school"))
    if school is None:
        messages.error(request, "That school was not found.")
        return redirect("manage_schools")
    user = _create_account(
        request,
        lambda user, name: SchoolAdminProfile.objects.create(
            user=user, school=school, display_name=name,
        ),
    )
    if user is not None:
        messages.success(request, f"Created school admin {user.username} for {school.name}.")
    return redirect("manage_schools")


SCHOOLS_ACTIONS = {
    "create": _school_create,
    "rename": _school_rename,
    "delete": _school_delete,
    "appoint": _school_admin_appoint,
}


@require_http_methods(["GET", "POST"])
@login_required
def manage_schools(request):
    if not is_admin(request.user):
        raise Http404("Not found")

    if request.method == "POST":
        handler = SCHOOLS_ACTIONS.get(request.POST.get("action"))
        if handler is None:
            messages.error(request, "Unknown action.")
            return redirect("manage_schools")
        return handler(request)

    schools = School.objects.annotate(
        n_courses=Count("courses", distinct=True),
        n_sections=Count("courses__sections", distinct=True),
        n_students=Count("students", distinct=True),
        n_admins=Count("admins", distinct=True),
    )
    return render(request, "manage/schools.html", {"schools": schools})


# ── One school ───────────────────────────────────────────────────────────────
# A handler returns None once it has reported its outcome, or a response to
# show instead (a delete waiting for confirmation).

def _course_create(request, school):
    name = _checked_name(request, request.POST.get("name"), school.courses.all(), "course")
    if name is not None and _saved(
        request, lambda: Course.objects.create(school=school, name=name), "course", name,
    ):
        messages.success(request, f"Created course {name}.")


def _course_rename(request, school):
    course = _find(school.courses.all(), request.POST.get("course_id"))
    if course is None:
        messages.error(request, "That course was not found.")
        return
    name = _checked_name(
        request, request.POST.get("name"), school.courses.exclude(pk=course.pk), "course",
    )
    if name is not None:
        old_name, course.name = course.name, name
        if _saved(request, course.save, "course", name):
            messages.success(request, f"Renamed {old_name} to {name}.")


def _course_delete(request, school):
    course = _find(school.courses.all(), request.POST.get("course_id"))
    if course is None:
        messages.error(request, "That course was not found.")
        return None

    if request.POST.get("confirm") != "1":
        sections = course.sections.count()
        enrolments = course.enrollments.count()
        files = course.files.count()
        return _confirm_delete(
            request,
            f"Delete course {course.name}?",
            [
                f"This deletes {_count(sections, 'section')} and {_count(enrolments, 'enrolment')}.",
                f"It also deletes {_count(files, 'curriculum file')}.",
                "The students keep their accounts. This cannot be undone.",
            ],
            {"action": "course_delete", "course_id": course.id},
            reverse("manage_school", args=[school.id]),
            f"Back to {school.name}",
        )

    name = course.name
    course.delete()
    messages.success(request, f"Deleted course {name}.")
    return None


def _section_add(request, school):
    course = _find(school.courses.all(), request.POST.get("course_id"))
    if course is None:
        messages.error(request, "That course was not found.")
        return
    teacher = _find(school.teachers.all(), request.POST.get("teacher_id"))
    if teacher is None:
        messages.error(request, "That teacher does not work at this school.")
        return
    if course.sections.filter(teacher=teacher).exists():
        messages.error(request, f"{teacher} already has a section of {course.name}.")
        return
    Section.objects.create(course=course, teacher=teacher)
    messages.success(request, f"Added {teacher}'s section of {course.name}.")


def _section_teacher(request, school):
    section = _find(
        Section.objects.filter(course__school=school).select_related("course"),
        request.POST.get("section_id"),
    )
    if section is None:
        messages.error(request, "That section was not found.")
        return
    teacher = _find(school.teachers.all(), request.POST.get("teacher_id"))
    if teacher is None:
        messages.error(request, "That teacher does not work at this school.")
        return
    if section.course.sections.filter(teacher=teacher).exists():
        # Includes the section's current teacher: nothing would change.
        messages.error(request, f"{teacher} already has a section of {section.course.name}.")
        return
    section.teacher = teacher
    section.save()
    messages.success(request, f"{section.course.name} is now taught by {teacher}.")


def _section_delete(request, school):
    section = _find(
        Section.objects.filter(course__school=school).select_related("course", "teacher__user"),
        request.POST.get("section_id"),
    )
    if section is None:
        messages.error(request, "That section was not found.")
        return None

    if request.POST.get("confirm") != "1":
        enrolments = section.enrollments.count()
        files = section.files.count()
        return _confirm_delete(
            request,
            f"Delete section {section}?",
            [
                f"This deletes {_count(enrolments, 'enrolment')}.",
                f"It also deletes {_count(files, 'curriculum file')}.",
                "The students keep their accounts. This cannot be undone.",
            ],
            {"action": "section_delete", "section_id": section.id},
            reverse("manage_school", args=[school.id]),
            f"Back to {school.name}",
        )

    label = str(section)
    # Only a section's own files are in its course's index; without any, the
    # index is already right.
    course_ids = [section.course_id] if section.files.exists() else []
    section.delete()
    messages.success(request, f"Deleted section {label}.")
    _refresh_after_files_deleted(request, course_ids)
    return None


def _enrolment_section(request, school):
    """The section the POST names, which must be in *school*; else None after reporting."""
    section = _find(
        Section.objects.filter(course__school=school).select_related("course", "teacher__user"),
        request.POST.get("section_id"),
    )
    if section is None:
        messages.error(request, "That section was not found.")
    return section


def _enrol_add(request, school):
    section = _enrolment_section(request, school)
    if section is None:
        return

    ids = {_parse_id(raw) for raw in request.POST.getlist("student_ids")}
    if not ids:
        messages.error(request, "Pick at least one student.")
        return
    if None in ids:
        messages.error(request, "One of the students was not found.")
        return
    students = list(school.students.select_related("user").filter(pk__in=ids))
    if len(students) != len(ids):
        messages.error(request, "One of the students is not a student of this school.")
        return

    # All or nothing: if any student cannot be added, none is.
    current = dict(
        Enrollment.objects.filter(course=section.course, student__in=students)
        .values_list("student_id", "section_id")
    )
    elsewhere = [s for s in students if current.get(s.id, section.id) != section.id]
    if elsewhere:
        names = ", ".join(str(s) for s in elsewhere)
        messages.error(
            request,
            f"Nobody was added. Already in another section of {section.course.name}: {names}.",
        )
        return
    to_add = [s for s in students if s.id not in current]
    if not to_add:
        messages.error(request, "Those students are already in this section.")
        return

    try:
        with transaction.atomic():
            for student in to_add:
                Enrollment.objects.create(student=student, section=section)
    except IntegrityError:
        # Someone else enrolled a student in this course since the check above.
        messages.error(request, "Nobody was added. A student was enrolled in this course at the same time; try again.")
        return
    messages.success(request, f"Added {_count(len(to_add), 'student')} to {section}.")


def _enrol_remove(request, school):
    section = _enrolment_section(request, school)
    if section is None:
        return
    enrolment = _find(
        section.enrollments.select_related("student__user"), request.POST.get("enrollment_id"),
    )
    if enrolment is None:
        messages.error(request, "That student is not in this section.")
        return
    student = enrolment.student
    enrolment.delete()
    messages.success(request, f"Removed {student} from {section}.")


def _teacher_add(request, school):
    if not is_admin(request.user):
        messages.error(request, "Only the district admin can change which teachers work at a school.")
        return
    teacher = _find(TeacherProfile.objects.all(), request.POST.get("teacher_id"))
    if teacher is None:
        messages.error(request, "That teacher was not found.")
        return
    if school.teachers.filter(pk=teacher.pk).exists():
        messages.error(request, f"{teacher} already works at {school.name}.")
        return
    school.teachers.add(teacher)
    messages.success(request, f"{teacher} now works at {school.name}.")


def _teacher_remove(request, school):
    if not is_admin(request.user):
        messages.error(request, "Only the district admin can change which teachers work at a school.")
        return
    teacher = _find(school.teachers.all(), request.POST.get("teacher_id"))
    if teacher is None:
        messages.error(request, "That teacher does not work at this school.")
        return
    sections = Section.objects.filter(course__school=school, teacher=teacher).count()
    if sections:
        messages.error(
            request,
            f"{teacher} still has {_count(sections, 'section')} at {school.name}. "
            "Delete or reassign those sections first.",
        )
        return
    school.teachers.remove(teacher)
    messages.success(request, f"{teacher} no longer works at {school.name}.")


def _student_create(request, school):
    grade = (request.POST.get("grade") or "").strip()
    if len(grade) > MAX_GRADE_LENGTH or "\x00" in grade:
        messages.error(request, f"A grade can have at most {MAX_GRADE_LENGTH} characters and no null characters.")
        return
    user = _create_account(
        request,
        lambda user, name: StudentProfile.objects.create(
            user=user, display_name=name, grade=grade, school=school,
        ),
    )
    if user is not None:
        messages.success(request, f"Created student account {user.username}.")


def _student_password(request, school):
    pw = request.POST.get("password")
    pwc = request.POST.get("password_confirm")
    # Check the password first: with both fields absent `pw == pwc` is
    # None == None, and set_password(None) would lock the account.
    if not pw:
        messages.error(request, "Enter a new password.")
        return
    if pw != pwc:
        messages.error(request, "The passwords do not match.")
        return

    # Only students of this school: teacher, school admin and district admin
    # accounts have no StudentProfile here, whatever their ids look like.
    student = _find(school.students.select_related("user"), request.POST.get("student_id"))
    if student is None:
        messages.error(request, "That student was not found in this school.")
        return
    target = student.user
    if not _may_manage(request.user, target):
        messages.error(request, "Only a superuser can change a superuser's password.")
        return
    if not is_admin(request.user):
        # An account that is a student and something more is not the school
        # admin's to manage.
        other_role = (
            TeacherProfile.objects.filter(user=target).exists()
            or AdminProfile.objects.filter(user=target).exists()
            or SchoolAdminProfile.objects.filter(user=target).exists()
        )
        if other_role:
            messages.error(request, "Only the district admin can change that account's password.")
            return
    problems = _password_problems(pw, target)
    if problems:
        messages.error(request, " ".join(problems))
        return
    target.set_password(pw)
    target.save()
    clear_account(target.username)
    messages.success(request, f"Password changed for {target.username}.")


SCHOOL_ACTIONS = {
    "course_create": _course_create,
    "course_rename": _course_rename,
    "course_delete": _course_delete,
    "section_add": _section_add,
    "section_teacher": _section_teacher,
    "section_delete": _section_delete,
    "enrol_add": _enrol_add,
    "enrol_remove": _enrol_remove,
    "teacher_add": _teacher_add,
    "teacher_remove": _teacher_remove,
    "student_create": _student_create,
    "student_password": _student_password,
}


def _school_for(user, raw_id):
    """The School *user* may manage, or a 404 (the same for 'no such id')."""
    school = _find(School.objects.all(), raw_id)
    if school is None:
        raise Http404("Not found")
    if not is_admin(user) and school_admin_school(user) != school:
        raise Http404("Not found")
    return school


@require_http_methods(["GET", "POST"])
@login_required
def manage_school(request, school_id):
    school = _school_for(request.user, school_id)

    if request.method == "POST":
        handler = SCHOOL_ACTIONS.get(request.POST.get("action"))
        if handler is None:
            messages.error(request, "Unknown action.")
        else:
            response = handler(request, school)
            if response is not None:
                return response
        return redirect("manage_school", school_id=school.id)

    students = list(
        school.students.select_related("user").prefetch_related(Prefetch(
            "enrollments",
            queryset=Enrollment.objects.select_related("section__course", "section__teacher__user"),
        ))
    )
    students.sort(key=lambda s: str(s).lower())

    courses = list(school.courses.prefetch_related(Prefetch(
        "sections",
        queryset=Section.objects.select_related("teacher__user").prefetch_related(
            Prefetch("enrollments", queryset=Enrollment.objects.select_related("student__user")),
        ),
    )))
    for course in courses:
        sections = list(course.sections.all())
        in_course = {e.student_id for section in sections for e in section.enrollments.all()}
        for section in sections:
            section.enrolled = sorted(section.enrollments.all(), key=lambda e: str(e.student).lower())
            # Students of the school with no section of this course yet.
            section.addable = [s for s in students if s.id not in in_course]
        course.section_list = sections

    # Only this school's teachers: a school admin never sees the others' names.
    teachers = sorted(school.teachers.select_related("user"), key=lambda t: str(t).lower())
    is_district_admin = is_admin(request.user)
    outside_teachers = []
    if is_district_admin:
        outside_teachers = sorted(
            TeacherProfile.objects.exclude(schools=school).select_related("user"),
            key=lambda t: str(t).lower(),
        )

    return render(request, "manage/school.html", {
        "school": school,
        "courses": courses,
        "students": students,
        "teachers": teachers,
        "outside_teachers": outside_teachers,
        "is_district_admin": is_district_admin,
    })
