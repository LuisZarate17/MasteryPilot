from .models import (
    TeacherProfile, AdminProfile, SchoolAdminProfile, Section, StudentProfile,
    StudentProgress, Session, Chat, Quiz, QuizAnswer, Enrollment,
)
from django.db.models import Count, Q, Max, Exists, OuterRef, Sum
from django.utils import timezone
from datetime import timedelta
from decimal import Decimal

import csv, io

# Security

def is_teacher_or_admin(user):
    if not user.is_authenticated:
        return False

    if user.is_superuser:
        return True

    is_teacher = TeacherProfile.objects.filter(user=user).exists()
    is_admin = AdminProfile.objects.filter(user=user).exists()
    return is_teacher or is_admin or is_school_admin(user)

def is_admin(user):
    """The district admin: a superuser or an AdminProfile. Sees every student."""
    if not user.is_authenticated:
        return False

    if user.is_superuser:
        return True

    is_admin = AdminProfile.objects.filter(user=user).exists()
    return is_admin

def school_admin_school(user):
    """The School *user* administers, or None if they are not a school admin."""
    if not user.is_authenticated:
        return None

    profile = SchoolAdminProfile.objects.select_related("school").filter(user=user).first()
    return profile.school if profile else None

def is_school_admin(user):
    return school_admin_school(user) is not None

def visible_students(user):
    """The StudentProfiles *user* may see.

    District admin: all. School admin: their school's students. Teacher:
    students enrolled in one of their sections. Someone who is both a teacher
    and a school admin gets the union; anyone else gets none.
    """
    if is_admin(user):
        return StudentProfile.objects.all()
    if not user.is_authenticated:
        return StudentProfile.objects.none()

    scope = Q(pk__in=[])
    school = school_admin_school(user)
    if school is not None:
        scope |= Q(school=school)
    if TeacherProfile.objects.filter(user=user).exists():
        scope |= Q(enrollments__section__teacher__user=user)
    return StudentProfile.objects.filter(scope).distinct()

def can_view_student(user, student_profile):
    """Whether *user* may see *student_profile*; the same rule as visible_students."""
    return visible_students(user).filter(pk=student_profile.pk).exists()

def teacher_sessions(user):
    """The chats a teacher may read: the teacher clause of visible_sessions.

    Chats in a section *user* teaches whose owner is still enrolled in that same
    section. None for anyone without a TeacherProfile, or not logged in.
    """
    if not user.is_authenticated or not TeacherProfile.objects.filter(user=user).exists():
        return Session.objects.none()
    still_enrolled = Enrollment.objects.filter(
        student__user=OuterRef("owner"), section=OuterRef("section")
    )
    return Session.objects.filter(Q(section__teacher__user=user) & Q(Exists(still_enrolled)))

def visible_sessions(user):
    """The chats (Sessions) *user* may read.

    District admin: all. School admin: every chat of their school's students,
    with or without a class. Teacher: only chats in one of their own sections
    whose owner is still enrolled in that same section, so nothing from another
    teacher's class, from a class the student has left, or with no class.
    Someone who is both a teacher and a school admin gets the union; anyone
    else gets none.
    """
    if is_admin(user):
        return Session.objects.all()
    if not user.is_authenticated:
        return Session.objects.none()

    scope = Q(pk__in=[])
    school = school_admin_school(user)
    if school is not None:
        scope |= Q(owner__studentprofile__school=school)
    scope |= Q(pk__in=teacher_sessions(user))
    return Session.objects.filter(scope)

def can_view_session(user, session):
    """Whether *user* may read *session*; the same rule as visible_sessions."""
    return visible_sessions(user).filter(pk=session.pk).exists()

# Curriculum libraries
#
# A course has a baseline library, shared by all its sections, and each section
# has its own. The district admin runs every baseline and may manage any
# section's files, but does not choose which baseline files a section uses:
# that is for the school admin and the section's own teacher.

def can_manage_baseline(user, course):
    """Whether *user* may upload to and delete from *course*'s baseline."""
    return is_admin(user) or school_admin_school(user) == course.school


def can_toggle_exclusions(user, section):
    """Whether *user* may switch baseline files on and off for *section*."""
    if not user.is_authenticated:
        return False
    return (
        school_admin_school(user) == section.course.school
        or section.teacher.user_id == user.id
    )


def can_manage_section_files(user, section):
    """Whether *user* may upload to and delete from *section*'s own library."""
    return (
        is_admin(user)
        or school_admin_school(user) == section.course.school
        or (user.is_authenticated and section.teacher.user_id == user.id)
    )


def can_open_section_library(user, section):
    return can_manage_section_files(user, section) or can_toggle_exclusions(user, section)


def can_view_file(user, curriculum_file):
    """Whether *user* may read the bytes of *curriculum_file*."""
    if curriculum_file.is_baseline:
        course = curriculum_file.course
        return can_manage_baseline(user, course) or (
            user.is_authenticated
            and Section.objects.filter(course=course, teacher__user=user).exists()
        )
    return can_open_section_library(user, curriculum_file.section)

# Quiz Grading

def parse_csv_answers(csv_string: str) -> list[str]:
    f = io.StringIO(csv_string or "")
    rows = list(csv.reader(f))
    return [c.strip() for c in (rows[0] if rows else [])]



# Progress Tracking

def _progress_numbers(sessions):
    """
    Compute progress metrics from only the chats in *sessions*, a Session
    queryset. Uses Option C: Hybrid approach with quiz scores as primary
    signal, session activity as secondary signal.

    Returns (metrics, quiz_average, last_activity): the metrics dict, plus the
    0-1 quiz average and the last-activity datetime that dict reports as a
    percentage and an ISO string.
    """
    total_sessions = sessions.count()

    # Get all user messages
    user_messages = Chat.objects.filter(
        session__in=sessions,
        role='user'
    )
    total_messages = user_messages.count()

    # Get all graded quizzes
    graded_quizzes = Quiz.objects.filter(
        session__in=sessions,
        status='graded'
    )

    total_quizzes = graded_quizzes.count()

    # Quizzes the student walked away from: requesting a new quiz marks the old
    # active one "submitted", and nothing else ever does.
    abandoned_quizzes = Quiz.objects.filter(
        session__in=sessions,
        status='submitted'
    ).count()

    # Calculate quiz average from graded_json
    quiz_average = None
    earned_total = 0.0
    possible_total = 0.0
    for quiz in graded_quizzes:
        earned_total += quiz.earned_pts
        possible_total += quiz.possible_pts

    if possible_total > 0:
        quiz_average = earned_total / possible_total
    
    # Calculate overall completion percentage (Option C: Hybrid)
    # 70% weight on quiz performance, 30% weight on session activity
    quiz_component = 0.0
    if quiz_average is not None:
        # quiz_average is already a 0-1 fraction (earned/possible), so it only
        # needs the weight. Dividing by 100 first made this component 100x too
        # small — a student with every answer right scored 0.7 instead of 70.
        quiz_component = quiz_average * 70.0
    
    # Only sessions where the student actually sent something count. Every
    # session stores a hidden bootstrap row with role="user", so a bare user
    # row proves nothing; _has_student_message looks past it. Imported here
    # because views.chat imports this module.
    from .views.chat import _has_student_message
    active_sessions = sum(1 for s in sessions if _has_student_message(s))

    session_component = 0.0
    if active_sessions > 0:
        # Cap session activity at 10 such sessions for 100% of this component
        session_score = min(active_sessions / 10, 1.0)
        session_component = session_score * 30.0
    
    overall_completion = quiz_component + session_component
    
    # Determine current module (most recent session title)
    current_module = ""
    latest_session = sessions.order_by('-created_at').first()
    if latest_session:
        current_module = latest_session.title
    
    # Find last activity timestamp
    last_activity = None
    last_chat = user_messages.order_by('-created_at').first()
    last_quiz = graded_quizzes.order_by('-started_at').first()
    
    if last_chat and last_quiz:
        last_activity = max(last_chat.created_at, last_quiz.started_at)
    elif last_chat:
        last_activity = last_chat.created_at
    elif last_quiz:
        last_activity = last_quiz.started_at
    
    activity_streak = activity_streak_for_sessions(sessions)

    metrics = {
        'overall_completion_percent': float(overall_completion),
        'current_module': current_module,
        'quiz_average': quiz_average * 100 if quiz_average is not None else None,
        'activity_streak': activity_streak,
        'last_activity': last_activity.isoformat() if last_activity else None,
        'total_sessions': total_sessions,
        'total_quizzes': total_quizzes,
        'total_messages': total_messages,
        'abandoned_quizzes': abandoned_quizzes,
    }
    return metrics, quiz_average, last_activity


def progress_metrics(sessions):
    """
    The progress numbers worked out from only the chats in *sessions*, a
    Session queryset. Saves nothing. Same dict as calculate_student_progress.
    """
    return _progress_numbers(sessions)[0]


def calculate_student_progress(user):
    """
    Compute progress metrics from all of *user*'s chats and save them to the
    user's StudentProgress row.

    Returns the dict of computed metrics.
    """
    # Get or create progress record
    progress, created = StudentProgress.objects.get_or_create(user=user)

    metrics, quiz_average, last_activity = _progress_numbers(
        Session.objects.filter(owner=user)
    )

    # Update progress record
    progress.overall_completion_percent = metrics['overall_completion_percent']
    progress.current_module = metrics['current_module']
    progress.quiz_average = quiz_average
    progress.activity_streak = metrics['activity_streak']
    progress.last_activity = last_activity
    progress.total_sessions = metrics['total_sessions']
    progress.total_quizzes = metrics['total_quizzes']
    progress.total_messages = metrics['total_messages']
    progress.save()

    return metrics


def progress_by_class(sessions):
    """
    One row per class among *sessions* (a Session queryset), plus a "No class"
    row if any of them has no section. Ordered by course name, then section id,
    with "No class" last.

    Each row: label (as in the chat page's class picker), section (the Section
    or None), total_sessions, total_quizzes (graded only), and quiz_average as
    a 0-100 percentage, or None when no points are possible.
    """
    session_counts = {
        row['section']: row['n']
        for row in sessions.order_by().values('section').annotate(n=Count('id'))
    }
    quiz_totals = {
        row['session__section']: row
        for row in Quiz.objects.filter(session__in=sessions, status='graded')
        .order_by()
        .values('session__section')
        .annotate(n=Count('id'), earned=Sum('earned_pts'), possible=Sum('possible_pts'))
    }

    def row_for(label, section, section_id):
        totals = quiz_totals.get(section_id)
        average = None
        if totals and totals['possible']:
            average = totals['earned'] / totals['possible'] * 100
        return {
            'label': label,
            'section': section,
            'total_sessions': session_counts[section_id],
            'total_quizzes': totals['n'] if totals else 0,
            'quiz_average': average,
        }

    sections = Section.objects.filter(
        pk__in=[sid for sid in session_counts if sid is not None]
    ).select_related('course', 'teacher__user')
    rows = [
        row_for(str(section), section, section.pk)
        for section in sorted(sections, key=lambda s: (s.course.name, s.pk))
    ]
    if None in session_counts:
        rows.append(row_for('No class', None, None))
    return rows


def calculate_activity_streak(user):
    """
    Calculate consecutive days with at least one activity (chat or quiz).
    Returns the current streak count.
    """
    return activity_streak_for_sessions(Session.objects.filter(owner=user))


def activity_streak_for_sessions(sessions):
    """The activity streak counted from only the chats in *sessions*."""
    # Get all activity dates (chats and quizzes)
    chat_dates = Chat.objects.filter(
        session__in=sessions,
        role='user'
    ).values_list('created_at', flat=True).order_by('-created_at')

    quiz_dates = Quiz.objects.filter(
        session__in=sessions
    ).values_list('started_at', flat=True).order_by('-started_at')
    
    # Combine and get unique dates
    all_dates = list(chat_dates) + list(quiz_dates)
    if not all_dates:
        return 0
    
    # Convert to date objects (remove time) and get unique sorted dates
    activity_dates = sorted(
        set(dt.date() for dt in all_dates),
        reverse=True
    )
    
    if not activity_dates:
        return 0
    
    # Start counting from most recent date
    streak = 1
    today = timezone.now().date()
    
    # Check if most recent activity was today or yesterday
    most_recent = activity_dates[0]
    if most_recent < today - timedelta(days=1):
        # No activity yesterday or today, streak is broken
        return 0
    
    # Count consecutive days
    for i in range(len(activity_dates) - 1):
        current_date = activity_dates[i]
        next_date = activity_dates[i + 1]
        
        # Check if dates are consecutive (exactly 1 day apart)
        if (current_date - next_date).days == 1:
            streak += 1
        else:
            # Gap found, stop counting
            break
    
    return streak