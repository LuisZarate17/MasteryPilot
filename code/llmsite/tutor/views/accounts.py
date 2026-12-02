"""Signup, the staff dashboard, and account administration."""

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model, login
from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max, Prefetch, Q, Sum
from django.http import Http404
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from ..forms import SignupForm
from ..models import (
    AdminProfile, Chat, Course, CurriculumFile, Enrollment, Quiz, School, SchoolAdminProfile, Section,
    StudentProfile, TeacherProfile,
)
from ..utils import (
    is_admin, is_school_admin, is_teacher_or_admin, school_admin_school, teacher_sessions,
    visible_students,
)
from ..throttle import clear_account
from .curriculum import _refresh_after_files_deleted

# Fewest graded questions before a low quiz average flags a student for
# intervention; one wrong answer on a one-question quiz is not a trend.
MIN_GRADED_QUESTIONS_FOR_FLAG = 5

# A student's standing in one class, worst first. "support" and "checkin" are
# the two that flag a student; "thin" and "none" mean there is too little quiz
# evidence to judge either way.
ROSTER_BANDS = ("support", "checkin", "ok", "thin", "none")
ROSTER_LABELS = {
    "support": "Needs support",
    "checkin": "Check in",
    "ok": "On track",
    "thin": "Not enough data yet",
    "none": "No quizzes yet",
}


def _split_full_name(full_name: str) -> tuple[str, str, str]:
    cleaned = (full_name or "").strip()
    if not cleaned:
        return "", "", ""

    parts = cleaned.split(None, 1)
    first_name = parts[0]
    last_name = parts[1] if len(parts) > 1 else ""
    return cleaned, first_name, last_name


def _display_name_for_user(user, explicit_name: str = "") -> str:
    explicit = (explicit_name or "").strip()
    if explicit:
        return explicit

    full_name = (user.get_full_name() or "").strip()
    if full_name:
        return full_name

    return user.username


def _password_problems(password, user) -> list[str]:
    """Messages from the configured password validators; empty means acceptable."""
    try:
        validate_password(password, user=user)
    except ValidationError as exc:
        return list(exc.messages)
    return []


def _may_manage(actor, target) -> bool:
    """Only a superuser may touch a superuser's account."""
    return actor.is_superuser or not target.is_superuser


def _school_from_post(raw):
    """(School or None, found). An empty value means no school and counts as found."""
    if raw in (None, "", "undefined"):
        return None, True
    try:
        return School.objects.get(id=int(raw)), True
    except (ValueError, School.DoesNotExist):
        return None, False


def _roster_band(graded_questions, average):
    # Every question is worth one point, so possible_pts is the number of
    # questions the student has been graded on. A handful of answers is too
    # little evidence to flag anyone.
    if graded_questions <= 0:
        return "none"
    if graded_questions < MIN_GRADED_QUESTIONS_FOR_FLAG:
        return "thin"
    if average < 0.5:
        return "support"
    if average < 0.7:
        return "checkin"
    return "ok"


def _roster_percent(average, band):
    """The average as a whole percent, never rounded across the line its badge is on."""
    if average is None:
        return None
    percent = int(average * 100 + 0.5)
    if band == "support":
        return min(percent, 49)
    if band == "checkin":
        return min(percent, 69)
    return percent


def _last_active_text(moment, today):
    """"Today", "Yesterday", "N days ago" or "Never", by the site's calendar days."""
    if moment is None:
        return "Never"
    days = (today - timezone.localdate(moment)).days
    if days <= 0:
        return "Today"
    if days == 1:
        return "Yesterday"
    return f"{days} days ago"


def _plural(count, singular, plural=None):
    return f"{count} {singular if count == 1 else plural or singular + 's'}"


def _build_roster(user, teacher_profile, students):
    """What a teacher's Students section shows, from two queries.

    One entry per (student, class the teacher teaches): graded questions,
    quiz average, last chat and a band. Only students with at least one of
    the teacher's classes are on it; the rest of an admin's students are not.
    Only chats the teacher may read count (teacher_sessions), so another
    teacher's class never leaks in. *students* carry `shown_enrollments`, as
    dashboard_page prefetches them.
    """
    sessions = teacher_sessions(user)
    totals = {
        (row["session__owner"], row["session__section"]): row
        for row in Quiz.objects.filter(session__in=sessions, status="graded")
        .order_by()
        .values("session__owner", "session__section")
        .annotate(possible=Sum("possible_pts"), earned=Sum("earned_pts"))
    }
    last_chat = {
        (row["session__owner"], row["session__section"]): row["last"]
        for row in Chat.objects.filter(session__in=sessions, role="user")
        .order_by()
        .values("session__owner", "session__section")
        .annotate(last=Max("created_at"))
    }

    today = timezone.localdate()
    band_rank = {band: rank for rank, band in enumerate(ROSTER_BANDS)}
    rows = []
    for profile in students:
        classes = []
        for enrollment in profile.shown_enrollments:
            section = enrollment.section
            if section.teacher_id != teacher_profile.pk:
                continue
            key = (profile.user_id, section.pk)
            row = totals.get(key)
            questions = int(row["possible"] or 0) if row else 0
            average = row["earned"] / row["possible"] if questions else None
            band = _roster_band(questions, average)
            last = last_chat.get(key)
            classes.append({
                "section": section,
                "class_name": section.course.name,
                "questions": questions,
                "average": average,
                "percent": _roster_percent(average, band),
                "band": band,
                "label": ROSTER_LABELS[band],
                "last_active": last,
                "last_active_text": _last_active_text(last, today),
            })
        if not classes:
            # Visible only through being a school or district admin: not
            # this teacher's student, so not on the roster.
            continue
        classes.sort(key=lambda c: (band_rank[c["band"]], c["class_name"].casefold()))
        moments = [c["last_active"] for c in classes if c["last_active"] is not None]
        last_active = max(moments) if moments else None
        rows.append({
            "profile": profile,
            "name": str(profile),
            "classes": classes,
            "worst_band": classes[0]["band"],
            "last_active_text": _last_active_text(last_active, today),
        })
    rows.sort(key=lambda r: (band_rank[r["worst_band"]], r["name"].casefold()))

    flagged = [
        (row, c) for row in rows for c in row["classes"] if c["band"] in ("support", "checkin")
    ]
    cards = sorted(
        flagged,
        key=lambda rc: (band_rank[rc[1]["band"]], rc[1]["average"], rc[0]["name"].casefold()),
    )
    intervention_list = sorted(
        (
            (row["profile"], 1 if c["band"] == "support" else 0, c["questions"], c["section"])
            for row, c in flagged
        ),
        key=lambda e: (str(e[0]).casefold(), e[3].course.name.casefold()),
    )

    # Counted per student: any flagged class makes the student "may need a
    # check-in"; otherwise a thin class makes them "without enough".
    check_in = sum(1 for r in rows if r["worst_band"] in ("support", "checkin"))
    thin = sum(
        1 for r in rows
        if r["worst_band"] not in ("support", "checkin") and any(c["band"] == "thin" for c in r["classes"])
    )
    untried = sum(1 for r in rows if r["classes"] and all(c["band"] == "none" for c in r["classes"]))
    judged = sum(
        1 for r in rows if any(c["band"] not in ("thin", "none") for c in r["classes"])
    )
    total = len(rows)
    summary = (
        f"{_plural(total, 'student')} · {check_in} may need a check-in"
        f" · {thin} without enough quiz answers yet"
        f" · {untried} {'has' if untried == 1 else 'have'} not taken a quiz"
    )
    all_clear = (
        f"No one is below the check-in line. {judged} of {_plural(total, 'student')} "
        f"{'has' if judged == 1 else 'have'} enough quiz answers to judge."
    )
    return {
        "rows": rows,
        "cards": [{"row": row, "klass": c} for row, c in cards],
        "intervention_list": intervention_list,
        "min_questions": MIN_GRADED_QUESTIONS_FOR_FLAG,
        "check_in_count": check_in,
        "nav_label": f"{check_in} {'needs' if check_in == 1 else 'need'} attention",
        "summary": summary,
        "all_clear": all_clear,
    }


def signup(request):
    if not settings.ALLOW_SIGNUP:
        raise Http404("Sign-up is disabled")
    if request.method == "POST":
        form = SignupForm(request.POST)
        if form.is_valid():
            user = form.save()
            # No authenticate() ran, and with two backends login() needs to be told which.
            login(request, user, backend="django.contrib.auth.backends.ModelBackend")
            return redirect("/")
    else:
        form = SignupForm()
    return render(request, "signup.html", {"form": form})


@login_required
@user_passes_test(is_teacher_or_admin)
def dashboard_page(request):
    teachers = TeacherProfile.objects.select_related("user").prefetch_related("schools")
    admins = AdminProfile.objects.select_related("user").all()
    is_admin_flag = is_admin(request.user)
    try:
        teacher_profile = TeacherProfile.objects.get(user=request.user)
    except TeacherProfile.DoesNotExist:
        teacher_profile = None

    is_teacher_flag = teacher_profile is not None

    # Everyone sees the students visible_students allows them: all of them for
    # the district admin, their school's for a school admin, their sections'
    # for a teacher.
    # Each student's enrolments are narrowed to what this viewer may know
    # about, so a teacher is not shown a student's other teachers' courses.
    # They arrive as `shown_enrollments`; the template never sees the rest.
    shown = Enrollment.objects.select_related("section__course", "section__teacher__user")
    if not is_admin_flag:
        scope = Q(pk__in=[])
        if teacher_profile is not None:
            scope |= Q(section__teacher=teacher_profile)
        school = school_admin_school(request.user)
        if school is not None:
            scope |= Q(course__school=school)
        shown = shown.filter(scope)
    students = (
        visible_students(request.user)
        .select_related("user", "school")
        .prefetch_related(Prefetch("enrollments", queryset=shown, to_attr="shown_enrollments"))
    )

    # The libraries this viewer can open: courses' baselines for the district
    # admin (all) and a school admin (their school's), grouped by school, and
    # the sections a teacher teaches.
    library_courses = []
    if is_admin_flag or school_admin_school(request.user) is not None:
        courses = Course.objects.select_related("school")
        if not is_admin_flag:
            courses = courses.filter(school=school_admin_school(request.user))
        by_school = {}
        for course in courses.order_by("school__name", "name"):
            by_school.setdefault(course.school, []).append(course)
        library_courses = list(by_school.items())
    library_sections = []
    if teacher_profile is not None:
        library_sections = list(
            Section.objects.filter(teacher=teacher_profile)
            .select_related("course__school", "teacher__user")
            .order_by("course__school__name", "course__name")
        )

    # The roster is for teachers, and is worked out per class from the chats in
    # the teacher's own sections: one student can be fine in one class and
    # failing in another. Admins who don't teach get none; they open a
    # student's progress page instead.
    intervention_list = []
    intervention_alert = False
    roster = None
    all_students_heading = ""
    if is_teacher_flag:
        students = list(students)
        roster = _build_roster(request.user, teacher_profile, students)
        intervention_list = roster["intervention_list"]
        intervention_alert = any(level == 1 for _, level, _, _ in intervention_list)
        # A teacher who is also an admin keeps the whole-student table below the roster.
        if is_admin_flag:
            all_students_heading = "All students"
        elif school_admin_school(request.user) is not None:
            all_students_heading = "All students in your school"

    context = {
        "intervention_alert": intervention_alert,
        "teachers": teachers,
        "admins": admins,
        "students": students,
        "intervention_list": intervention_list,
        "shows_intervention": is_teacher_flag,
        "roster": roster,
        "all_students_heading": all_students_heading,
        "library_courses": library_courses,
        "library_sections": library_sections,
        # For the "Try your class's tutor" link: staff who teach a section.
        "teaches_a_class": bool(library_sections),
        "is_admin": is_admin_flag,
        "is_teacher": is_teacher_flag,
        "is_school_admin": is_school_admin(request.user),
        # For the "Manage <school>" link.
        "managed_school": school_admin_school(request.user),
    }

    if is_admin_flag:
        # For the account modals' school selects and section checkboxes.
        context["schools"] = School.objects.all()
        context["school_admins"] = SchoolAdminProfile.objects.select_related("user", "school")
        context["sections"] = list(
            Section.objects.select_related("course__school", "teacher__user")
            .order_by("course__school__name", "course__name")
        )

    return render(request, "dashboard_admin_mentor.html", context)


@login_required(login_url="login")
@user_passes_test(is_teacher_or_admin)
def chat_history(request):
    return render(request, "chat_history.html")


@require_http_methods(["POST"])
@login_required
@user_passes_test(is_admin)
def account_create(request):
    User = get_user_model()

    role = (request.POST.get("role") or "").strip()
    username = (request.POST.get("username") or "").strip()
    full_name = (request.POST.get("full_name") or "").strip()
    email = (request.POST.get("email") or "").strip()
    password = request.POST.get("password") or ""

    grade = (request.POST.get("grade") or "").strip()
    school_id_raw = request.POST.get("school")

    if not role or not username or not password:
        messages.error(request, "Role, username and password are required.")
        return redirect("dashboard")

    if role not in ("teacher", "admin", "student"):
        messages.error(request, "Choose teacher, admin or student as the role.")
        return redirect("dashboard")

    if User.objects.filter(username=username).exists():
        messages.error(request, f"The username {username} is already taken.")
        return redirect("dashboard")

    school = None
    if role == "student":
        school, school_found = _school_from_post(school_id_raw)
        if not school_found:
            messages.error(request, "That school was not found.")
            return redirect("dashboard")

    _, first_name, last_name = _split_full_name(full_name)

    # Unsaved user, so the similarity validator can compare against its fields.
    candidate = User(
        username=username,
        email=email,
        first_name=first_name,
        last_name=last_name,
    )
    problems = _password_problems(password, candidate)
    if problems:
        messages.error(request, " ".join(problems))
        return redirect("dashboard")

    user = User.objects.create_user(
        username=username,
        email=email,
        password=password,
        first_name=first_name,
        last_name=last_name,
    )

    display_name = _display_name_for_user(user, full_name)

    if role == "teacher":
        TeacherProfile.objects.create(user=user, display_name=display_name)
    elif role == "admin":
        AdminProfile.objects.create(user=user, display_name=display_name)
    else:
        StudentProfile.objects.create(
            user=user,
            display_name=display_name,
            grade=grade,
            school=school,
        )

    messages.success(request, f"Created {role} account {username}.")
    return redirect("dashboard")


@require_http_methods(["POST"])
@login_required
@user_passes_test(is_admin)
def account_password_edit(request):
    user_id_raw = request.POST.get("user_id")
    pw = request.POST.get("password")
    pwc = request.POST.get("password_confirm")

    # Check the password first: with both fields absent `pw == pwc` is
    # None == None, and set_password(None) would lock the account.
    if not pw:
        messages.error(request, "Enter a new password.")
        return redirect("dashboard")

    if pw != pwc:
        messages.error(request, "The passwords do not match.")
        return redirect("dashboard")

    User = get_user_model()

    try:
        target = User.objects.get(id=int(user_id_raw))
    except (TypeError, ValueError, User.DoesNotExist):
        messages.error(request, "That account was not found.")
        return redirect("dashboard")

    if not _may_manage(request.user, target):
        messages.error(request, "Only a superuser can change a superuser's password.")
        return redirect("dashboard")

    problems = _password_problems(pw, target)
    if problems:
        messages.error(request, " ".join(problems))
        return redirect("dashboard")

    target.set_password(pw)
    target.save()
    clear_account(target.username)
    messages.success(request, f"Password changed for {target.username}.")
    return redirect("dashboard")


@require_http_methods(["POST"])
@login_required
@user_passes_test(is_admin)
def account_delete(request):
    User = get_user_model()

    user_id = request.POST.get("user_id")

    try:
        user = User.objects.get(id=int(user_id))
    except (TypeError, ValueError, User.DoesNotExist):
        messages.error(request, "That account was not found.")
        return redirect("dashboard")

    # Do not let an admin delete themselves
    if user == request.user:
        messages.error(request, "You cannot delete your own account.")
        return redirect("dashboard")

    if not _may_manage(request.user, user):
        messages.error(request, "Only a superuser can delete a superuser account.")
        return redirect("dashboard")

    username = user.username
    # A teacher's account takes their sections, and the sections' documents, with it.
    course_ids = list(
        CurriculumFile.objects.filter(section__teacher__user=user)
        .values_list("course_id", flat=True)
    )
    user.delete()
    messages.success(request, f"Deleted account {username}.")
    _refresh_after_files_deleted(request, course_ids)
    return redirect("dashboard")


@require_http_methods(["POST"])
@login_required
@user_passes_test(is_admin)
def student_edit(request):
    student_id_raw = request.POST.get("student_id")
    school_id_raw = request.POST.get("school")
    section_id_raws = request.POST.getlist("section_ids")
    pw = request.POST.get("password")
    pwc = request.POST.get("password_confirm")

    # Guard against missing or non numeric student id
    try:
        student_id = int(student_id_raw)
    except (TypeError, ValueError):
        return redirect("dashboard")

    try:
        student = StudentProfile.objects.get(id=student_id)
    except StudentProfile.DoesNotExist:
        return redirect("dashboard")

    # The form always posts `school` (empty means no school), so a request
    # without the key is not from the form; saving it would wipe the student's
    # school and sections.
    if "school" not in request.POST:
        messages.error(request, "No school was submitted, so nothing was changed.")
        return redirect("dashboard")

    # A submitted password is checked before anything is saved, so a rejected
    # change does not leave the school or section edits half applied.
    password_submitted = bool(pw or pwc)
    if password_submitted:
        problem = None
        if not _may_manage(request.user, student.user):
            problem = "Only a superuser can change a superuser's password."
        elif pw != pwc:
            problem = "The passwords do not match."
        else:
            problems = _password_problems(pw, student.user)
            if problems:
                problem = " ".join(problems)
        if problem:
            messages.error(request, problem)
            return redirect("dashboard")

    school, school_found = _school_from_post(school_id_raw)
    if not school_found:
        messages.error(request, "That school was not found.")
        return redirect("dashboard")

    # Validate every checked section before changing anything. An id that is
    # not a number or does not fit the database's integer column cannot name a
    # section; the latter would otherwise raise OverflowError in the query.
    section_ids = set()
    for raw in section_id_raws:
        try:
            section_id = int(raw)
        except ValueError:
            section_id = None
        if section_id is None or not -(2**63) <= section_id < 2**63:
            messages.error(request, "One of the sections was not found.")
            return redirect("dashboard")
        section_ids.add(section_id)
    sections = list(
        Section.objects.select_related("course__school", "teacher__user").filter(id__in=section_ids)
    )
    if len(sections) != len(section_ids):
        messages.error(request, "One of the sections was not found.")
        return redirect("dashboard")

    seen_courses = set()
    for section in sections:
        if section.course.school_id != (school.id if school else None):
            messages.error(
                request,
                f"{section} ({section.course.school.name}) is not in the student's school.",
            )
            return redirect("dashboard")
        if section.course_id in seen_courses:
            messages.error(
                request,
                f"Pick only one section of {section.course.name}; a student is in one section per course.",
            )
            return redirect("dashboard")
        seen_courses.add(section.course_id)

    student.school = school
    # Only touch the password when one was actually submitted. The form posts
    # no password fields when the admin is just changing sections, and
    # `pw == pwc` was true for None == None — which called set_password(None)
    # and silently left the account with an unusable password.
    if password_submitted:
        student.user.set_password(pw)
    with transaction.atomic():
        student.save()
        student.user.save()
        student.enrollments.exclude(section__in=sections).delete()
        if password_submitted:
            clear_account(student.user.username)
        already = set(student.enrollments.values_list("section_id", flat=True))
        for section in sections:
            if section.id not in already:
                Enrollment.objects.create(student=student, section=section)

    name = student.display_name or student.user.username
    messages.success(request, f"Saved changes for {name}.")
    return redirect("dashboard")
