
from django.core.exceptions import ValidationError
from django.db import models
from django.contrib.auth import get_user_model
import uuid
from django.conf import settings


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
