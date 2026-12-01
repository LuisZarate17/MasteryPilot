
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models.signals import post_delete
from django.dispatch import receiver
from django.contrib.auth import get_user_model
from django.utils import timezone
import logging
import os
import uuid
from django.conf import settings

logger = logging.getLogger(__name__)


class Session(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(get_user_model(), on_delete=models.CASCADE, related_name="sessions")
    title = models.CharField(max_length=200, default="New session")
    created_at = models.DateTimeField(auto_now_add=True)
    # Steps the tutor has already taught in this session, oldest first, as
    # short plain-text lines.
    #
    # The tutor holds no state of its own: it re-derives where it is by reading
    # the transcript every turn, and measurement showed it is good at following
    # position it is *told* and bad at position it must *infer*. Across 12
    # scripted runs it repeated its previous reply verbatim 7 times, worst when
    # the student answered incorrectly. This is what it gets told instead.
    #
    # A list of strings rather than a related model: it is written once per
    # turn, read whole, never queried across sessions, and dies with the
    # session. A table would buy nothing.
    progress_ledger = models.JSONField(default=list, blank=True)
    # The class this chat belongs to. It decides which curriculum the tutor may
    # draw on. Null for chats from before classes, and after the section is
    # deleted; such a chat searches nothing.
    section = models.ForeignKey(
        "Section", null=True, blank=True, on_delete=models.SET_NULL, related_name="sessions",
    )


class Chat(models.Model):
    ROLE = (("user","User"),("assistant","Assistant"),("system","System"))
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name='chats')
    role = models.CharField(max_length=10, choices=ROLE, default="user", db_index=True)
    message = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]
        indexes = [models.Index(fields=["session","created_at"])]

class Quiz(models.Model):
    STATUS = (("active","Active"),("submitted","Submitted"),("graded","Graded"))
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name='quizzes')
    status = models.CharField(max_length=10, choices=STATUS, default="active", db_index=True)
    possible_pts = models.FloatField(default=0.0)
    earned_pts = models.FloatField(default=0.0)
    quiz_json = models.JSONField()            # items, keys, etc.
    started_at = models.DateTimeField(auto_now_add=True)
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["session"],
                condition=models.Q(status="active"),
                name="one_active_quiz_per_session",
            )
        ]


class QuizAnswer(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    quiz = models.ForeignKey(Quiz, on_delete=models.CASCADE, related_name='answers')
    # map item_id/index -> user answer object
    answers_json = models.JSONField()          # {"1":{"choiceId":"B"},"2":{"choiceIds":["A","D"]},...}
    graded_json = models.JSONField(null=True, blank=True)  # per-item isCorrect, correctAnswer, rationale
    submitted_at = models.DateTimeField(auto_now_add=True)



class TeacherProfile(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    display_name = models.CharField(max_length=200, blank=True)
    # The schools this teacher works at. Only the district admin sets it, and a
    # teacher can only be given a section in a school they work at.
    schools = models.ManyToManyField("School", blank=True, related_name="teachers")
    
    def __str__(self):
        return self.display_name or self.user.get_full_name() or self.user.username
    
class School(models.Model):
    name = models.CharField(max_length=200, unique=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class StudentProfile(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    display_name = models.CharField(max_length=200, blank=True)
    school = models.ForeignKey(
        School,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="students",
    )
    grade = models.CharField(max_length=50, blank=True)

    def __str__(self):
        return self.display_name or self.user.get_full_name() or self.user.username

class AdminProfile(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    display_name = models.CharField(max_length=200, blank=True)


class SchoolAdminProfile(models.Model):
    """Staff who see every student of one school; the district admin is AdminProfile."""
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    school = models.ForeignKey(School, on_delete=models.CASCADE, related_name="admins")
    display_name = models.CharField(max_length=200, blank=True)

    def __str__(self):
        return self.display_name or self.user.get_full_name() or self.user.username


class Course(models.Model):
    school = models.ForeignKey(School, on_delete=models.CASCADE, related_name="courses")
    name = models.CharField(max_length=200)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["school", "name"], name="unique_course_name_per_school"),
        ]

    def __str__(self):
        return self.name


class Section(models.Model):
    """One teacher's teaching of one course. Class periods are not modelled."""
    course = models.ForeignKey(Course, on_delete=models.CASCADE, related_name="sections")
    teacher = models.ForeignKey(TeacherProfile, on_delete=models.CASCADE, related_name="sections")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["course", "teacher"], name="one_section_per_teacher_per_course"),
        ]

    def clean(self):
        super().clean()
        # The teacher works at the school the course belongs to. Only checked
        # here (forms, the Django admin), not on every save().
        if self.course_id and self.teacher_id:
            if not self.teacher.schools.filter(pk=self.course.school_id).exists():
                raise ValidationError("The teacher must work at the course's school.")

    def __str__(self):
        return f"{self.course.name} — {self.teacher}"


class Enrollment(models.Model):
    student = models.ForeignKey(StudentProfile, on_delete=models.CASCADE, related_name="enrollments")
    section = models.ForeignKey(Section, on_delete=models.CASCADE, related_name="enrollments")
    # Denormalised from section.course so the database can enforce that a
    # student is in at most one section of a course. save() always sets it.
    course = models.ForeignKey(Course, on_delete=models.CASCADE, related_name="enrollments")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["student", "course"], name="one_section_per_course_per_student"),
        ]

    def clean(self):
        super().clean()
        # A student's enrolments are all in courses of the student's school.
        # Only checked here (forms, the Django admin), not on every save().
        if self.section_id and self.student_id:
            if self.section.course.school_id != self.student.school_id:
                raise ValidationError("The section must be in the student's school.")

    def save(self, *args, **kwargs):
        self.course_id = self.section.course_id
        super().save(*args, **kwargs)


def library_folder(school_id, course_id, section_id=None):
    """The directory a library's files live in, under CURRICULUM_ROOT.

    Ids, not names, so renaming a school, course or teacher never moves a file
    and no name can build a path that leads somewhere else.
    """
    base = os.path.join(str(settings.CURRICULUM_ROOT), str(school_id), str(course_id))
    if section_id is None:
        return os.path.join(base, "baseline")
    return os.path.join(base, "sections", str(section_id))


class CurriculumFile(models.Model):
    """One uploaded document: in a course's baseline, or in one section's own library."""
    course = models.ForeignKey(Course, on_delete=models.CASCADE, related_name="files")
    # Null means the file is in the course's baseline, which every section of
    # the course shares. Denormalised course, as on Enrollment.
    section = models.ForeignKey(
        Section, on_delete=models.CASCADE, null=True, blank=True, related_name="files",
    )
    name = models.CharField(max_length=255)
    sha256 = models.CharField(max_length=64, db_index=True)
    size = models.PositiveBigIntegerField()
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+",
    )
    uploaded_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["course", "name"],
                condition=models.Q(section__isnull=True),
                name="unique_baseline_file_name",
            ),
            models.UniqueConstraint(
                fields=["section", "name"],
                condition=models.Q(section__isnull=False),
                name="unique_section_file_name",
            ),
        ]

    def clean(self):
        super().clean()
        if self.section_id and self.course_id and self.section.course_id != self.course_id:
            raise ValidationError("The section must belong to the course.")

    def save(self, *args, **kwargs):
        if self.section_id:
            self.course_id = self.section.course_id
        super().save(*args, **kwargs)

    @property
    def is_baseline(self):
        return self.section_id is None

    def folder(self):
        return library_folder(self.course.school_id, self.course_id, self.section_id)

    def path(self):
        return os.path.join(self.folder(), self.name)

    def __str__(self):
        return self.name


class BaselineExclusion(models.Model):
    """A section has switched one of its course's baseline files off."""
    section = models.ForeignKey(Section, on_delete=models.CASCADE, related_name="exclusions")
    file = models.ForeignKey(CurriculumFile, on_delete=models.CASCADE, related_name="exclusions")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["section", "file"], name="one_exclusion_per_section_file"),
        ]

    def clean(self):
        super().clean()
        if self.section_id and self.file_id:
            if self.file.section_id is not None or self.file.course_id != self.section.course_id:
                raise ValidationError("Only a baseline file of the section's course can be switched off.")

    def save(self, *args, **kwargs):
        # Not just in forms: a section file, or another course's, must never
        # get in, whichever code path creates the row.
        self.clean()
        super().save(*args, **kwargs)


@receiver(post_delete, sender=Course)
def drop_index_of_deleted_course(sender, instance, **kwargs):
    """Delete a course's search index files when the course is deleted.

    Waits for the commit, like remove_file_from_disk, and covers every way a
    course goes: the management screens, a school's cascade and the Django
    admin. A failure is logged and never stops the delete.
    """
    course_id = instance.pk

    def drop():
        try:
            import rag

            rag.drop_course_index(course_id, str(settings.RAG_INDEX_DIR))
        except Exception:
            logger.exception("Could not remove the search index of course %s", course_id)

    transaction.on_commit(drop)


@receiver(post_delete, sender=CurriculumFile)
def remove_file_from_disk(sender, instance, **kwargs):
    """Delete the document's bytes when its row goes, cascades included.

    Waits for the commit, so a rolled-back delete keeps its file. Nothing
    outside CURRICULUM_ROOT is ever removed.
    """
    try:
        path = os.path.realpath(instance.path())
    except Course.DoesNotExist:
        return
    root = os.path.realpath(str(settings.CURRICULUM_ROOT))
    if not path.startswith(root + os.sep):
        return

    def remove():
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError:
            logger.warning("Could not remove %s from disk", path, exc_info=True)

    transaction.on_commit(remove)


class StudentProgress(models.Model):
    """
    Caches computed progress metrics for students.
    Updated on quiz submissions, session completions, and via backfill jobs.
    """
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="progress",
        db_index=True
    )
    overall_completion_percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=0.00,
        help_text="Weighted completion based on quiz scores and session activity"
    )
    current_module = models.CharField(
        max_length=200,
        blank=True,
        help_text="Current topic/module - inferred from most recent session title"
    )
    quiz_average = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Average quiz score across all graded quizzes"
    )
    activity_streak = models.IntegerField(
        default=0,
        help_text="Consecutive days with at least one activity"
    )
    last_activity = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Timestamp of most recent chat or quiz activity"
    )
    total_sessions = models.IntegerField(
        default=0,
        help_text="Total number of chat sessions created"
    )
    total_quizzes = models.IntegerField(
        default=0,
        help_text="Total number of quizzes completed"
    )
    total_messages = models.IntegerField(
        default=0,
        help_text="Total number of user messages sent"
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=['user', 'updated_at']),
        ]
        verbose_name_plural = "Student Progress"

    def __str__(self):
        return f"Progress for {self.user.username}: {self.overall_completion_percent}%"


class FailedLogin(models.Model):
    """One wrong-password attempt, kept only long enough to count recent ones.

    See tutor/throttle.py. Rows older than LOGIN_FAILURE_WINDOW are deleted
    whenever a new failure is recorded.
    """

    username = models.CharField(max_length=150, help_text="Casefolded")
    address = models.CharField(max_length=45, blank=True, help_text="IPv4 or IPv6 text; empty if unknown")
    at = models.DateTimeField(default=timezone.now)

    class Meta:
        indexes = [
            models.Index(fields=['at']),  # pruning filters on `at` alone
            models.Index(fields=['username', 'at']),
            models.Index(fields=['address', 'at']),
        ]

    def __str__(self):
        return f"{self.username} from {self.address or 'unknown'} at {self.at:%Y-%m-%d %H:%M:%S}"
