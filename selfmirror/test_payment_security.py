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

