from django.contrib import admin
from .throttle import ThrottledAdminAuthenticationForm
from .models import (
    BaselineExclusion, Chat, Course, CurriculumFile, Enrollment, Quiz, QuizAnswer, School, SchoolAdminProfile,
    Section, Session, StudentProfile, StudentProgress,
)

# The admin's own sign-in page would otherwise be an unthrottled way to guess passwords.
admin.site.login_form = ThrottledAdminAuthenticationForm

admin.site.register(StudentProfile)
admin.site.register(StudentProgress)
admin.site.register(Session)
admin.site.register(Chat)
admin.site.register(Quiz)
admin.site.register(QuizAnswer)
admin.site.register(School)
admin.site.register(SchoolAdminProfile)
admin.site.register(Course)
admin.site.register(Section)
admin.site.register(Enrollment)


class LibraryRowAdmin(admin.ModelAdmin):
    """A row without its file on disk is worse than no row, so nothing is added here."""

    def has_add_permission(self, request):
        return False


class CurriculumFileAdmin(LibraryRowAdmin):
    """Viewing and deleting only: renaming or moving a row would break its link to the bytes."""

    def has_change_permission(self, request, obj=None):
        return False


class BaselineExclusionAdmin(LibraryRowAdmin):
    """An exclusion edited onto another course's file would be invalid, so it is not editable."""

    def has_change_permission(self, request, obj=None):
        return False


admin.site.register(CurriculumFile, CurriculumFileAdmin)
admin.site.register(BaselineExclusion, BaselineExclusionAdmin)
