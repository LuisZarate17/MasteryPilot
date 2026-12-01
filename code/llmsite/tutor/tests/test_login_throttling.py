"""Login throttling: per-account and per-address locks, on /login/ and /admin/login/."""

from datetime import timedelta

from django.contrib.auth import authenticate
from django.test import RequestFactory, override_settings
from django.urls import reverse
from django.utils import timezone

from ..models import FailedLogin
from ..throttle import client_address, record_failure
from .base import PASSWORD, MasteryPilotTestCase
from .test_account_admin import NEW_PASSWORD

ADDRESS = "10.0.0.5"
OTHER_ADDRESS = "10.0.0.6"
WRONG = "not-the-password"


# The flag is read from the environment, so pin it; subclasses inherit this.
@override_settings(TRUST_X_FORWARDED_FOR=False)
class ThrottleTestCase(MasteryPilotTestCase):
    def attempt(self, username, password, address=ADDRESS, url="/login/", **extra):
        return self.client.post(
            url, {"username": username, "password": password}, REMOTE_ADDR=address, **extra
        )

    def fail(self, username, times, address=ADDRESS, **extra):
        for _ in range(times):
            self.attempt(username, WRONG, address, **extra)

    def signed_in(self):
        return "_auth_user_id" in self.client.session

    def assertLocked(self, response, minutes=None):
        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.signed_in())
        text = "Too many failed sign-ins. Try again in about "
        if minutes is None:
            self.assertContains(response, text)
        else:
            unit = "minute" if minutes == 1 else "minutes"
            self.assertContains(response, f"{text}{minutes} {unit}.")

    def assertNotLocked(self, response):
        self.assertNotContains(response, "Too many failed sign-ins")

    @staticmethod
    def age(delta):
        """Move every failure back in time by *delta*."""
        for row in FailedLogin.objects.all():
            row.at -= delta
            row.save()

    @staticmethod
    def set_ages(minutes_ago):
        """Give the failures, in creation order, these ages in minutes."""
        now = timezone.now()
        for row, minutes in zip(FailedLogin.objects.order_by("id"), minutes_ago):
            row.at = now - timedelta(minutes=minutes)
            row.save()


class AccountLockTests(ThrottleTestCase):
    def setUp(self):
        self.sam = self.make_student("sam")

    def test_nine_wrong_passwords_then_the_right_one_signs_in(self):
        self.fail("sam", 9)

        response = self.attempt("sam", PASSWORD)

        self.assertEqual(response.status_code, 302)
        self.assertTrue(self.signed_in())

    def test_the_tenth_wrong_password_is_an_ordinary_failure(self):
        self.fail("sam", 9)

        response = self.attempt("sam", WRONG)

        self.assertNotLocked(response)
        self.assertContains(response, "Please enter a correct username and password")
        self.assertEqual(FailedLogin.objects.count(), 10)

    def test_the_eleventh_attempt_is_refused_whatever_the_password(self):
        self.fail("sam", 10)

        self.assertLocked(self.attempt("sam", WRONG), minutes=15)
        self.assertLocked(self.attempt("sam", PASSWORD), minutes=15)

    def test_a_refused_attempt_adds_no_rows(self):
        self.fail("sam", 10)

        self.attempt("sam", WRONG)
        self.attempt("sam", PASSWORD)

        self.assertEqual(FailedLogin.objects.count(), 10)

    def test_the_lock_applies_from_another_address(self):
        self.fail("sam", 10)

        self.assertLocked(self.attempt("sam", PASSWORD, address=OTHER_ADDRESS))

    def test_another_account_from_the_same_address_is_unaffected(self):
        self.make_student("kim")
        self.fail("sam", 10)

        response = self.attempt("kim", PASSWORD)

        self.assertEqual(response.status_code, 302)
        self.assertTrue(self.signed_in())

    def test_the_right_password_works_once_the_failures_are_older_than_the_window(self):
        self.fail("sam", 10)
        self.age(timedelta(minutes=15, seconds=1))

        response = self.attempt("sam", PASSWORD)

        self.assertEqual(response.status_code, 302)
        self.assertTrue(self.signed_in())

    def test_the_minutes_shrink_as_the_failures_age(self):
        self.fail("sam", 10)
        self.set_ages([10] + [1] * 9)

        # Ten in the window and a limit of ten: the lock ends when the oldest ages out.
        self.assertLocked(self.attempt("sam", PASSWORD), minutes=5)

    def test_the_lock_ends_when_enough_failures_age_out_not_necessarily_the_oldest(self):
        for _ in range(12):
            FailedLogin.objects.create(username="sam", address=ADDRESS)
        # Twelve in the window with a limit of ten: it takes the third-oldest
        # (8 minutes ago) to age out, which is 7 minutes away.
        self.set_ages([14, 12, 8] + [1] * 9)

        self.assertLocked(self.attempt("sam", PASSWORD), minutes=7)

    def test_a_partial_minute_rounds_up_and_one_minute_is_singular(self):
        self.fail("sam", 10)
        self.set_ages([14.5] + [1] * 9)

        self.assertLocked(self.attempt("sam", PASSWORD), minutes=1)

    def test_exactly_the_limit_locks_and_one_fewer_does_not(self):
        for _ in range(9):
            FailedLogin.objects.create(username="sam", address="")
        self.assertNotLocked(self.attempt("sam", WRONG))

        # That attempt was the tenth failure.
        self.assertLocked(self.attempt("sam", PASSWORD))

    def test_failures_typed_in_another_case_count_toward_the_account(self):
        self.fail("SAM", 10)

        self.assertLocked(self.attempt("sam", PASSWORD))
        self.assertEqual(set(FailedLogin.objects.values_list("username", flat=True)), {"sam"})

    def test_a_locked_account_is_refused_whatever_case_it_is_typed_in(self):
        self.fail("sam", 10)

        self.assertLocked(self.attempt("SAM", WRONG))
        self.assertEqual(FailedLogin.objects.count(), 10)

    def test_a_successful_login_records_nothing(self):
        self.attempt("sam", PASSWORD)

        self.assertEqual(FailedLogin.objects.count(), 0)

    def test_a_success_does_not_reset_the_count(self):
        self.fail("sam", 5)
        self.attempt("sam", PASSWORD)

        self.assertEqual(FailedLogin.objects.count(), 5)


class AddressLockTests(ThrottleTestCase):
    def setUp(self):
        self.sam = self.make_student("sam")

    def spray(self, count, address=ADDRESS):
        for i in range(count):
            self.attempt(f"nobody{i}", WRONG, address)

    def test_fifty_failures_across_usernames_lock_the_address_for_everyone(self):
        self.spray(50)

        self.assertLocked(self.attempt("sam", PASSWORD))
        self.assertEqual(FailedLogin.objects.count(), 50)

    def test_forty_nine_do_not(self):
        self.spray(49)

        response = self.attempt("sam", PASSWORD)

        self.assertEqual(response.status_code, 302)

    def test_another_address_still_works(self):
        self.spray(50)

        response = self.attempt("sam", PASSWORD, address=OTHER_ADDRESS)

        self.assertEqual(response.status_code, 302)

    def test_requests_with_no_usable_address_share_no_limit(self):
        # Behind a unix socket every REMOTE_ADDR can be empty; counting those
        # together would lock the whole site after 50 failures.
        self.spray(50, address="")

        response = self.attempt("sam", PASSWORD, address="")

        self.assertEqual(response.status_code, 302)

    def test_the_address_lock_clears_with_time(self):
        self.spray(50)
        self.age(timedelta(minutes=16))

        response = self.attempt("sam", PASSWORD)

        self.assertEqual(response.status_code, 302)


class BackendTests(ThrottleTestCase):
    """authenticate() itself, which the forms' own lock check normally pre-empts."""

    def setUp(self):
        self.sam = self.make_student("sam")
        self.kim = self.make_student("kim")

    @staticmethod
    def request(address=ADDRESS):
        return RequestFactory().post("/login/", REMOTE_ADDR=address)

    def test_a_locked_account_is_refused_with_the_right_password_and_not_recorded(self):
        for _ in range(10):
            FailedLogin.objects.create(username="sam", address=ADDRESS)

        user = authenticate(self.request(OTHER_ADDRESS), username="sam", password=PASSWORD)

        self.assertIsNone(user)
        self.assertEqual(FailedLogin.objects.count(), 10)

    def test_a_locked_address_is_refused_for_another_account_and_not_recorded(self):
        for i in range(50):
            FailedLogin.objects.create(username=f"nobody{i}", address=ADDRESS)

        user = authenticate(self.request(), username="kim", password=PASSWORD)

        self.assertIsNone(user)
        self.assertEqual(FailedLogin.objects.count(), 50)

    def test_when_not_locked_the_right_password_works_and_a_wrong_one_records_one_row(self):
        request = self.request()

        self.assertEqual(authenticate(request, username="sam", password=PASSWORD), self.sam)
        self.assertEqual(FailedLogin.objects.count(), 0)

        self.assertIsNone(authenticate(request, username="sam", password=WRONG))
        failure = FailedLogin.objects.get()
        self.assertEqual((failure.username, failure.address), ("sam", ADDRESS))


class AdminLoginTests(ThrottleTestCase):
    def setUp(self):
        self.boss = self.make_superuser("boss")

    def test_ten_wrong_passwords_lock_the_admin_login(self):
        for _ in range(10):
            self.attempt("boss", WRONG, url="/admin/login/")

        response = self.attempt("boss", PASSWORD, url="/admin/login/")

        self.assertLocked(response)
        self.assertEqual(FailedLogin.objects.count(), 10)

    def test_the_admin_login_works_below_the_limit(self):
        for _ in range(9):
            self.attempt("boss", WRONG, url="/admin/login/")

        response = self.attempt("boss", PASSWORD, url="/admin/login/")

        self.assertEqual(response.status_code, 302)
        self.assertTrue(self.signed_in())

    def test_failures_on_either_page_count_toward_the_same_account(self):
        for _ in range(5):
            self.attempt("boss", WRONG, url="/admin/login/")
            self.attempt("boss", WRONG)

        self.assertLocked(self.attempt("boss", PASSWORD))


class ForwardedForTests(ThrottleTestCase):
    def setUp(self):
        self.sam = self.make_student("sam")

    def test_the_header_is_ignored_by_default(self):
        for i in range(50):
            self.attempt(f"nobody{i}", WRONG, HTTP_X_FORWARDED_FOR=f"203.0.113.{i}")

        self.assertLocked(self.attempt("sam", PASSWORD, HTTP_X_FORWARDED_FOR="203.0.113.200"))
        self.assertEqual(set(FailedLogin.objects.values_list("address", flat=True)), {ADDRESS})

    @override_settings(TRUST_X_FORWARDED_FOR=True)
    def test_the_rightmost_entry_is_used_when_trusted(self):
        self.attempt("sam", WRONG, HTTP_X_FORWARDED_FOR="1.2.3.4, 198.51.100.7")

        self.assertEqual(FailedLogin.objects.get().address, "198.51.100.7")

    @override_settings(TRUST_X_FORWARDED_FOR=True)
    def test_a_client_cannot_escape_the_limit_by_writing_the_leftmost_entry(self):
        for i in range(50):
            self.attempt(
                f"nobody{i}", WRONG, HTTP_X_FORWARDED_FOR=f"203.0.113.{i}, 198.51.100.7"
            )

        response = self.attempt("sam", PASSWORD, HTTP_X_FORWARDED_FOR="9.9.9.9, 198.51.100.7")

        self.assertLocked(response)

    @override_settings(TRUST_X_FORWARDED_FOR=True)
    def test_a_junk_value_falls_back_to_the_socket_address(self):
        self.attempt("sam", WRONG, HTTP_X_FORWARDED_FOR="not an address")

        self.assertEqual(FailedLogin.objects.get().address, ADDRESS)

    @override_settings(TRUST_X_FORWARDED_FOR=True)
    def test_no_header_uses_the_socket_address(self):
        self.attempt("sam", WRONG)

        self.assertEqual(FailedLogin.objects.get().address, ADDRESS)

    @override_settings(TRUST_X_FORWARDED_FOR=True)
    def test_an_ipv6_entry_is_accepted(self):
        self.attempt("sam", WRONG, HTTP_X_FORWARDED_FOR="2001:db8::1")

        self.assertEqual(FailedLogin.objects.get().address, "2001:db8::1")

    def test_an_unusable_socket_address_gives_an_empty_one(self):
        request = self.client.get("/login/", REMOTE_ADDR="garbage").wsgi_request

        self.assertEqual(client_address(request), "")


class NoRequestTests(ThrottleTestCase):
    def setUp(self):
        self.sam = self.make_student("sam")

    def test_authenticate_without_a_request_is_not_throttled_and_records_nothing(self):
        for _ in range(15):
            self.assertIsNone(authenticate(username="sam", password=WRONG))

        self.assertEqual(FailedLogin.objects.count(), 0)
        self.assertEqual(authenticate(username="sam", password=PASSWORD), self.sam)

    def test_client_login_ignores_a_lock(self):
        self.fail("sam", 10)

        self.assertTrue(self.client.login(username="sam", password=PASSWORD))


class PruningTests(ThrottleTestCase):
    def test_old_rows_are_deleted_when_a_failure_is_recorded(self):
        old = FailedLogin.objects.create(username="x", address=ADDRESS)
        old.at = timezone.now() - timedelta(minutes=16)
        old.save()
        fresh = FailedLogin.objects.create(username="y", address=ADDRESS)

        record_failure("Z", ADDRESS)

        self.assertEqual(
            set(FailedLogin.objects.values_list("username", flat=True)), {"y", "z"}
        )
        self.assertTrue(FailedLogin.objects.filter(pk=fresh.pk).exists())


class AdminUnlockTests(ThrottleTestCase):
    def setUp(self):
        self.admin = self.make_admin("unlock_admin")
        self.sam = self.make_student("sam")
        self.kim = self.make_student("kim")
        self.fail("sam", 10)
        self.fail("kim", 3)
        self.assertLocked(self.attempt("sam", PASSWORD))

    def test_setting_a_new_password_unlocks_that_account_only(self):
        self.client.force_login(self.admin)
        self.client.post(reverse("account_password_edit"), {
            "user_id": self.sam.id,
            "password": NEW_PASSWORD,
            "password_confirm": NEW_PASSWORD,
        })
        self.client.logout()

        self.assertFalse(FailedLogin.objects.filter(username="sam").exists())
        self.assertEqual(FailedLogin.objects.filter(username="kim").count(), 3)
        self.assertEqual(self.attempt("sam", NEW_PASSWORD).status_code, 302)

    def test_a_rejected_password_does_not_unlock(self):
        self.client.force_login(self.admin)
        self.client.post(reverse("account_password_edit"), {
            "user_id": self.sam.id,
            "password": "1",
            "password_confirm": "1",
        })

        self.assertEqual(FailedLogin.objects.filter(username="sam").count(), 10)

    def test_student_edit_with_a_password_unlocks_that_account(self):
        self.client.force_login(self.admin)
        self.client.post(reverse("student_edit"), {
            "student_id": self.sam.studentprofile.id,
            "school": "",
            "password": NEW_PASSWORD,
            "password_confirm": NEW_PASSWORD,
        })
        self.client.logout()

        self.assertFalse(FailedLogin.objects.filter(username="sam").exists())
        self.assertEqual(FailedLogin.objects.filter(username="kim").count(), 3)
        self.assertEqual(self.attempt("sam", NEW_PASSWORD).status_code, 302)

    def test_student_edit_without_a_password_leaves_the_lock(self):
        self.client.force_login(self.admin)
        self.client.post(reverse("student_edit"), {
            "student_id": self.sam.studentprofile.id,
            "school": "",
        })

        self.assertEqual(FailedLogin.objects.filter(username="sam").count(), 10)
