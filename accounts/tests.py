from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from .models import AuthThrottleBucket

User = get_user_model()


class AuthenticationSecurityTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="account-holder",
            email="account-holder@example.com",
            password="StrongPassword123!",
        )

    def test_failed_login_message_does_not_reveal_account_existence(self):
        known = self.client.post(reverse("login"), {
            "email": "account-holder@example.com",
            "password": "incorrect-password",
        })
        unknown = self.client.post(reverse("login"), {
            "email": "nobody@example.com",
            "password": "incorrect-password",
        })

        self.assertEqual(known.status_code, 200)
        self.assertEqual(unknown.status_code, 200)
        self.assertContains(known, "Invalid email or password.")
        self.assertContains(unknown, "Invalid email or password.")

    def test_login_is_throttled_after_repeated_failures(self):
        payload = {
            "email": "account-holder@example.com",
            "password": "incorrect-password",
        }
        for _ in range(8):
            response = self.client.post(reverse("login"), payload)
            self.assertEqual(response.status_code, 200)

        blocked = self.client.post(reverse("login"), payload)
        self.assertEqual(blocked.status_code, 429)

    def test_signup_is_throttled_by_peer_ip(self):
        payload = {"username": "", "email": "", "password1": "", "password2": ""}
        for _ in range(10):
            response = self.client.post(reverse("signup"), payload)
            self.assertEqual(response.status_code, 200)

        blocked = self.client.post(reverse("signup"), payload)
        self.assertEqual(blocked.status_code, 429)

    def test_logout_requires_post_and_clears_session(self):
        self.client.force_login(self.user)

        get_response = self.client.get(reverse("logout"))
        self.assertEqual(get_response.status_code, 405)
        self.assertTrue(self.client.session.get("_auth_user_id"))

        post_response = self.client.post(reverse("logout"))
        self.assertEqual(post_response.status_code, 302)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_successful_login_authenticates_user(self):
        response = self.client.post(reverse("login"), {
            "email": "account-holder@example.com",
            "password": "StrongPassword123!",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(int(self.client.session["_auth_user_id"]), self.user.pk)

    def test_throttle_storage_does_not_contain_raw_email_or_ip(self):
        self.client.post(reverse("login"), {
            "email": "account-holder@example.com",
            "password": "incorrect-password",
        })
        keys = list(AuthThrottleBucket.objects.values_list("key", flat=True))
        self.assertTrue(keys)
        self.assertNotIn("account-holder@example.com", "".join(keys))
        self.assertNotIn("127.0.0.1", "".join(keys))
