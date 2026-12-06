from django.contrib.auth import get_user_model
from django.test import TestCase

from accounts.models import Payment, Profile
from selfmirror.views import _settle_razorpay_payment


User = get_user_model()


class RazorpaySettlementTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="payment-owner",
            email="payment-owner@example.com",
            password="StrongPassword123!",
        )
        self.payment = Payment.objects.create(
            user=self.user,
            plan="mini",
            amount=19900,
            credits=10,
            razorpay_order_id="order_test_001",
            status="created",
        )
        self.entity = {
            "id": "pay_test_001",
            "order_id": "order_test_001",
            "status": "captured",
            "currency": "INR",
            "amount": 19900,
        }

    def test_captured_payment_credits_wallet_once(self):
        success, _ = _settle_razorpay_payment(
            order_id=self.payment.razorpay_order_id,
            payment_entity=self.entity,
            user_id=self.user.pk,
        )
        self.assertTrue(success)

        success_again, message = _settle_razorpay_payment(
            order_id=self.payment.razorpay_order_id,
            payment_entity=self.entity,
            user_id=self.user.pk,
        )
        self.assertTrue(success_again)
        self.assertIn("already processed", message)

        self.assertEqual(Profile.objects.get(user=self.user).credits, 10)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, "paid")
        self.assertEqual(self.payment.razorpay_payment_id, "pay_test_001")

    def test_amount_mismatch_does_not_credit_wallet(self):
        entity = {**self.entity, "amount": 100}
        success, _ = _settle_razorpay_payment(
            order_id=self.payment.razorpay_order_id,
            payment_entity=entity,
            user_id=self.user.pk,
        )
        self.assertFalse(success)
        self.assertEqual(Profile.objects.get(user=self.user).credits, 0)

    def test_order_mismatch_does_not_credit_wallet(self):
        entity = {**self.entity, "order_id": "order_other"}
        success, _ = _settle_razorpay_payment(
            order_id=self.payment.razorpay_order_id,
            payment_entity=entity,
            user_id=self.user.pk,
        )
        self.assertFalse(success)
        self.assertEqual(Profile.objects.get(user=self.user).credits, 0)

    def test_wrong_user_cannot_settle_another_users_order(self):
        other_user = User.objects.create_user(
            username="other-payment-user",
            email="other-payment-user@example.com",
            password="StrongPassword123!",
        )
        success, _ = _settle_razorpay_payment(
            order_id=self.payment.razorpay_order_id,
            payment_entity=self.entity,
            user_id=other_user.pk,
        )
        self.assertFalse(success)
        self.assertEqual(Profile.objects.get(user=self.user).credits, 0)
        self.assertEqual(Profile.objects.get(user=other_user).credits, 0)
    def test_uncaptured_payment_does_not_credit_wallet(self):
        entity = {**self.entity, "status": "authorized"}
        success, _ = _settle_razorpay_payment(
            order_id=self.payment.razorpay_order_id,
            payment_entity=entity,
            user_id=self.user.pk,
        )
        self.assertFalse(success)
        self.assertEqual(Profile.objects.get(user=self.user).credits, 0)

    def test_currency_mismatch_does_not_credit_wallet(self):
        entity = {**self.entity, "currency": "USD"}
        success, _ = _settle_razorpay_payment(
            order_id=self.payment.razorpay_order_id,
            payment_entity=entity,
            user_id=self.user.pk,
        )
        self.assertFalse(success)
        self.assertEqual(Profile.objects.get(user=self.user).credits, 0)

    def test_same_payment_id_cannot_be_reused_for_another_order(self):
        first_success, _ = _settle_razorpay_payment(
            order_id=self.payment.razorpay_order_id,
            payment_entity=self.entity,
            user_id=self.user.pk,
        )
        self.assertTrue(first_success)

        second_payment = Payment.objects.create(
            user=self.user,
            plan="mini",
            amount=19900,
            credits=10,
            razorpay_order_id="order_test_002",
            status="created",
        )
        reused_entity = {**self.entity, "order_id": second_payment.razorpay_order_id}
        second_success, _ = _settle_razorpay_payment(
            order_id=second_payment.razorpay_order_id,
            payment_entity=reused_entity,
            user_id=self.user.pk,
        )
        self.assertFalse(second_success)
        self.assertEqual(Profile.objects.get(user=self.user).credits, 10)



from unittest import mock

from django.test import override_settings
from django.urls import reverse

from selfmirror import views as payment_views


class RazorpayCaptureAndSyncTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="capture-user",
            email="capture-user@example.com",
            password="StrongPassword123!",
        )
        self.payment = Payment.objects.create(
            user=self.user,
            plan="mini",
            amount=4900,
            credits=1,
            razorpay_order_id="order_cap_001",
            status="created",
        )

    def _client_with(self, fetch_results, order_items=None):
        client = mock.Mock()
        client.payment.fetch.side_effect = fetch_results
        client.order.payments.return_value = {"items": order_items or []}
        return client

    def test_authorized_payment_is_captured_then_returned(self):
        authorized = {"id": "pay_1", "status": "authorized", "amount": 4900, "currency": "INR"}
        captured = {**authorized, "status": "captured"}
        client = self._client_with([authorized, captured])

        with mock.patch.object(payment_views.time, "sleep"):
            result = payment_views._fetch_settleable_payment(client, "pay_1", 4900)

        self.assertEqual(result["status"], "captured")
        client.payment.capture.assert_called_once()

    def test_already_captured_payment_is_not_captured_again(self):
        captured = {"id": "pay_1", "status": "captured", "amount": 4900, "currency": "INR"}
        client = self._client_with([captured])

        result = payment_views._fetch_settleable_payment(client, "pay_1", 4900)

        self.assertEqual(result["status"], "captured")
        client.payment.capture.assert_not_called()

    def test_sync_credits_wallet_even_if_throttle_cache_is_down(self):
        item = {
            "id": "pay_sync_1",
            "order_id": "order_cap_001",
            "status": "captured",
            "amount": 4900,
            "currency": "INR",
        }
        client = self._client_with([], order_items=[item])

        with mock.patch.object(payment_views, "razorpay_client", return_value=client), \
             mock.patch.object(payment_views.cache, "add", side_effect=RuntimeError("cache down")):
            payment_views.sync_one_pending_payment(self.payment)

        self.assertEqual(Profile.objects.get(user=self.user).credits, 1)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, "paid")

    def test_sync_captures_authorized_order_payment(self):
        authorized = {
            "id": "pay_sync_2",
            "order_id": "order_cap_001",
            "status": "authorized",
            "amount": 4900,
            "currency": "INR",
        }
        captured = {**authorized, "status": "captured"}
        client = self._client_with([authorized, captured], order_items=[authorized])

        with mock.patch.object(payment_views, "razorpay_client", return_value=client), \
             mock.patch.object(payment_views.time, "sleep"):
            payment_views.sync_one_pending_payment(self.payment)

        self.assertEqual(Profile.objects.get(user=self.user).credits, 1)

    @override_settings(
        STORAGES={
            "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
            "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
        }
    )
    def test_pricing_page_shows_new_balance_right_after_return(self):
        item = {
            "id": "pay_page_1",
            "order_id": "order_cap_001",
            "status": "captured",
            "amount": 4900,
            "currency": "INR",
        }
        client = self._client_with([], order_items=[item])
        self.client.force_login(self.user)

        with mock.patch.object(payment_views, "razorpay_client", return_value=client):
            response = self.client.get(
                reverse("premium"),
                {"payment": "success", "order_id": "order_cap_001"},
            )

        self.assertContains(response, "1 Credits")
        self.assertEqual(response.context["payment_state"], "success")

    def test_old_abandoned_orders_are_not_synced(self):
        from datetime import timedelta
        from django.utils import timezone

        Payment.objects.filter(pk=self.payment.pk).update(
            created_at=timezone.now() - timedelta(days=3)
        )
        client = self._client_with([])

        with mock.patch.object(payment_views, "razorpay_client", return_value=client):
            payment_views.sync_pending_payments(self.user)

        client.order.payments.assert_not_called()

    @override_settings(RAZORPAY_WEBHOOK_SECRET="whsec")
    def test_webhook_for_unknown_order_returns_200(self):
        import json as _json

        body = _json.dumps({
            "event": "payment.captured",
            "payload": {"payment": {"entity": {
                "id": "pay_x", "order_id": "order_unknown",
                "status": "captured", "currency": "INR", "amount": 100,
            }}},
        })
        client = mock.Mock()
        with mock.patch.object(payment_views, "razorpay_client", return_value=client):
            response = self.client.post(
                reverse("razorpay_webhook"),
                data=body,
                content_type="application/json",
                HTTP_X_RAZORPAY_SIGNATURE="sig",
            )
        self.assertEqual(response.status_code, 200)


    @override_settings(
        STORAGES={
            "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
            "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
        }
    )
    def test_popup_state_shown_even_without_order_id_in_url(self):
        item = {
            "id": "pay_noid_1",
            "order_id": "order_cap_001",
            "status": "captured",
            "amount": 4900,
            "currency": "INR",
        }
        client = self._client_with([], order_items=[item])
        self.client.force_login(self.user)

        with mock.patch.object(payment_views, "razorpay_client", return_value=client):
            response = self.client.get(reverse("premium"))

        self.assertEqual(response.context["payment_state"], "success")
        self.assertEqual(response.context["payment_order_id"], "order_cap_001")