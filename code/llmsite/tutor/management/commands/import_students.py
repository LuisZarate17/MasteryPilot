from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from tutor.models import (
    AdminProfile, Course, Enrollment, School, SchoolAdminProfile, Section,
    StudentProfile, TeacherProfile,
)
import csv

REQUIRED_COLUMNS = {"username", "password"}


def _split_full_name(full_name: str) -> tuple[str, str]:
    cleaned = (full_name or "").strip()
    if not cleaned:
        return "", ""

    parts = cleaned.split(None, 1)
    first_name = parts[0]
    last_name = parts[1] if len(parts) > 1 else ""
    return first_name, last_name


class Command(BaseCommand):
    help = (
        "Import student accounts from a CSV file. "
        "Required columns: username, password. Optional: full_name, email, "
        "grade, school, course, teacher. school must name an existing school. "
        "course needs school and teacher too: it enrols the student in that "
        "teacher's section of the course (teacher is a username). "
        "See sample_data/students.sample.csv for the expected columns."
    )

    def add_arguments(self, parser):
        parser.add_argument("csv_path", type=str)
        parser.add_argument(
            "--reset-passwords",
            action="store_true",
            help=(
                "Also set the password on accounts that already exist. "
                "Off by default so an import never silently rotates a "
                "credential a student has already changed."
            ),
        )

    @staticmethod
    def _resolve_school_and_section(row):
        """(school, section, problem) for a row; problem is a message or None.

        Blank school and course columns give (None, None, None). A blank school
        leaves a student's existing school alone.
        """
        school_name = (row.get("school") or "").strip()
        course_name = (row.get("course") or "").strip()
        teacher_name = (row.get("teacher") or "").strip()

        school = None
        if school_name:
            school = School.objects.filter(name=school_name).first()
            if school is None:
                return None, None, f"unknown school {school_name!r}"

        if not course_name:
            return school, None, None

        if school is None or not teacher_name:
            return None, None, "course needs both school and teacher to be given"

        course = Course.objects.filter(school=school, name=course_name).first()
        if course is None:
            return None, None, f"school {school_name!r} has no course {course_name!r}"

        section = Section.objects.filter(
            course=course, teacher__user__username=teacher_name
        ).first()
        if section is None:
            return None, None, (
                f"teacher {teacher_name!r} has no section of "
                f"{course_name!r} at {school_name!r}"
            )
        if not section.teacher.schools.filter(pk=school.pk).exists():
            return None, None, (
                f"teacher {teacher_name!r} does not work at {school_name!r}"
            )
        return school, section, None

    @transaction.atomic
    def handle(self, *args, **options):
        csv_path = options["csv_path"]
        reset_passwords = options["reset_passwords"]

        try:
            # utf-8-sig strips the byte-order mark Excel writes when it saves
            # as CSV. Plain utf-8 would fold it into the first header name and
            # report the "username" column as missing.
            handle_ = open(csv_path, newline="", encoding="utf-8-sig")
        except OSError as exc:
            raise CommandError(f"Could not open {csv_path}: {exc}") from exc

        errors = []

        with handle_ as f:
            reader = csv.DictReader(f)

            missing = REQUIRED_COLUMNS - set(reader.fieldnames or [])
            if missing:
                raise CommandError(
                    f"{csv_path} is missing required column(s): "
                    f"{', '.join(sorted(missing))}. "
                    "See sample_data/students.sample.csv."
                )

            if "classes" in (reader.fieldnames or []):
                self.stdout.write(self.style.WARNING(
                    "The classes column is ignored; enrol students with the "
                    "school, course and teacher columns instead."
                ))

            for line_number, row in enumerate(reader, start=2):
                username = (row.get("username") or "").strip()
                password = row.get("password") or ""

                if not username:
                    errors.append(f"line {line_number}: blank username")
                    continue

                school, section, problem = self._resolve_school_and_section(row)
                if problem:
                    errors.append(f"line {line_number} ({username}): {problem}")
                    continue

                full_name = (row.get("full_name") or "").strip()
                first_name, last_name = _split_full_name(full_name)

                user, created = User.objects.get_or_create(username=username)
                if not created and (
                    user.is_superuser
                    or user.is_staff
                    or TeacherProfile.objects.filter(user=user).exists()
                    or AdminProfile.objects.filter(user=user).exists()
                    or SchoolAdminProfile.objects.filter(user=user).exists()
                ):
                    errors.append(
                        f"line {line_number} ({username}): this username "
                        "belongs to a staff account; refusing to import it "
                        "as a student"
                    )
                    continue
                set_password = created or reset_passwords

                if set_password:
                    try:
                        validate_password(password, user=user)
                    except ValidationError as exc:
                        errors.append(
                            f"line {line_number} ({username}): "
                            f"{' '.join(exc.messages)}"
                        )
                        continue
                    user.set_password(password)

                user.first_name = first_name
                user.last_name = last_name
                user.email = (row.get("email") or "").strip()
                user.save()

                profile, _ = StudentProfile.objects.get_or_create(user=user)
                profile.display_name = (
                    full_name or user.get_full_name() or user.username
                )
                if school is not None:
                    profile.school = school
                profile.grade = row.get("grade", "")
                profile.save()

                if school is not None:
                    # A student's enrolments are all in courses of their
                    # school, so a move drops the ones left behind.
                    profile.enrollments.exclude(course__school=school).delete()

                if section is not None:
                    # One section per course: replace any other enrolment in it.
                    profile.enrollments.filter(course=section.course).delete()
                    Enrollment.objects.create(student=profile, section=section)

                if created:
                    action = "CREATED"
                elif reset_passwords:
                    action = "UPDATED (password reset)"
                else:
                    action = "UPDATED (password unchanged)"
                self.stdout.write(f"{action}: {username}")

        if errors:
            # Inside @transaction.atomic, so raising here rolls the whole import
            # back rather than leaving a half-populated roster behind.
            raise CommandError(
                "Import aborted; no accounts were changed.\n  "
                + "\n  ".join(errors)
            )

        self.stdout.write(self.style.SUCCESS("Import finished!"))
