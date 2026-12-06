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

    def test_authenticated_login_and_signup_pages_redirect_to_real_homepage(self):
        self.client.force_login(self.user)
        self.assertRedirects(
            self.client.get(reverse("login")),
            reverse("splash"),
            fetch_redirect_response=False,
        )
        self.assertRedirects(
            self.client.get(reverse("signup")),
            reverse("splash"),
            fetch_redirect_response=False,
        )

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


class CreditManagerTests(TestCase):
    def setUp(self):
        from .models import Profile, UserUsage

        self.user = User.objects.create_user(
            username="credit-holder",
            email="credit-holder@example.com",
            password="StrongPassword123!",
        )
        self.profile = Profile.objects.get(user=self.user)
        self.usage = UserUsage.objects.get(user=self.user)

    def test_signup_generation_is_consumed_once_then_paid_credit_is_used(self):
        from .services import CreditManager

        self.profile.credits = 2
        self.profile.save(update_fields=["credits"])

        self.assertEqual(CreditManager.consume_generation(self.user), "signup")
        self.assertEqual(CreditManager.consume_generation(self.user), "credit")

        self.profile.refresh_from_db()
        self.usage.refresh_from_db()
        self.assertEqual(self.profile.credits, 1)
        self.assertTrue(self.usage.signup_free_used)
        self.assertEqual(self.usage.total_generations, 2)

    def test_signup_generation_refund_is_idempotent(self):
        from .services import CreditManager

        self.usage.signup_free_used = True
        self.usage.total_generations = 1
        self.usage.save(update_fields=["signup_free_used", "total_generations"])

        self.assertTrue(CreditManager.refund_signup_generation(self.user))
        self.assertFalse(CreditManager.refund_signup_generation(self.user))

        self.usage.refresh_from_db()
        self.assertFalse(self.usage.signup_free_used)
        self.assertEqual(self.usage.total_generations, 0)

    def test_add_credits_rejects_invalid_amounts(self):
        from .services import CreditManager

        for amount in (0, -1, True, 1.5, "2"):
            with self.subTest(amount=amount):
                with self.assertRaises(ValueError):
                    CreditManager.add_credits(self.user, amount)

        self.profile.refresh_from_db()
        self.assertEqual(self.profile.credits, 0)


    def test_purchased_wallet_is_shared_between_both_styling_pipelines(self):
        from .services import CreditManager

        self.profile.credits = 2
        self.profile.save(update_fields=["credits"])

        # Pipeline 1 uses its separate signup allowance before paid credits.
        self.assertEqual(CreditManager.consume_generation(self.user), "signup")
        self.assertEqual(CreditManager.consume_generation(self.user), "credit")

        # Style My Piece draws its paid generation from the same Profile wallet.
        self.assertEqual(CreditManager.consume_piece_generation(self.user), 0)

        self.profile.refresh_from_db()
        self.assertEqual(self.profile.credits, 0)

    def test_style_evolution_draws_from_the_same_purchased_wallet(self):
        from .services import CreditManager

        self.profile.credits = 1
        self.profile.save(update_fields=["credits"])

        self.assertEqual(CreditManager.consume_style_evolution(self.user), "credit")
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.credits, 0)
