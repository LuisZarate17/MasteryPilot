# code/llmsite/tutor/apps.py
from django.apps import AppConfig


class TutorConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'tutor'

    def ready(self):
        # Importing connects the user_login_failed receiver.
        from . import throttle  # noqa: F401
