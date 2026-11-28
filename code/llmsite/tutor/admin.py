from django.contrib import admin
from .models import (
    Chat, Course, Enrollment, Quiz, QuizAnswer, School, SchoolAdminProfile,
    Section, Session, StudentProfile, StudentProgress,
)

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
