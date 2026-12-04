from django.db import transaction

from .models import Profile, UserUsage


class CreditManager:
    """
    Centralized credit management.

    All credit deductions and additions are performed inside
    database transactions with row-level locking.
    """

    @staticmethod
    @transaction.atomic
    def can_generate(user):
        """
        Preliminary check only.

        The actual credit decision must always happen inside
        consume_generation().
        """
        usage = UserUsage.objects.get(user=user)
        profile = Profile.objects.get(user=user)

        if not usage.signup_free_used:
            return True

        return profile.credits > 0

    @staticmethod
    @transaction.atomic
    def consume_generation(user):
        """
        Consume one generation.

        Returns:
            'signup'  - free signup generation used
            'credit'  - one purchased credit deducted
            None      - insufficient credits
        """
        profile = (
            Profile.objects
            .select_for_update()
            .get(user=user)
        )

        usage = (
            UserUsage.objects
            .select_for_update()
            .get(user=user)
        )

        # Signup's complimentary generation.
        if not usage.signup_free_used:
            usage.signup_free_used = True
            usage.total_generations += 1

            usage.save(
                update_fields=[
                    "signup_free_used",
                    "total_generations",
                    "updated_at",
                ]
            )

            return "signup"

        # Purchased credit.
        if profile.credits > 0:
            profile.credits -= 1

            profile.save(
                update_fields=[
                    "credits",
                    "updated_at",
                ]
            )

            usage.total_generations += 1

            usage.save(
                update_fields=[
                    "total_generations",
                    "updated_at",
                ]
            )

            return "credit"

        return None

    @staticmethod
    @transaction.atomic
    def refund_signup_generation(user):
        """
        Give back the free signup generation after a failed job.

        The caller must make sure this runs only once per failed job
        (the worker does this by marking the job as refunded while
        holding a lock on the job row).

        Returns:
            True  - the free generation was restored
            False - nothing to restore
        """
        usage = (
            UserUsage.objects
            .select_for_update()
            .get(user=user)
        )

        if not usage.signup_free_used:
            return False

        usage.signup_free_used = False
        usage.total_generations = max(0, usage.total_generations - 1)

        usage.save(
            update_fields=[
                "signup_free_used",
                "total_generations",
                "updated_at",
            ]
        )

        return True

    @staticmethod
    @transaction.atomic
    def can_evolve(user):
        """
        Preliminary Style Evolution credit check.
        """
        profile = Profile.objects.get(user=user)
        return profile.credits > 0

    @staticmethod
    @transaction.atomic
    def consume_style_evolution(user):
        """
        Deduct one credit for Style Evolution.

        Returns:
            'credit' - successfully deducted
            None     - insufficient credits
        """
        profile = (
            Profile.objects
            .select_for_update()
            .get(user=user)
        )

        usage = (
            UserUsage.objects
            .select_for_update()
            .get(user=user)
        )

        if profile.credits <= 0:
            return None

        profile.credits -= 1

        profile.save(
            update_fields=[
                "credits",
                "updated_at",
            ]
        )

        usage.total_style_evolutions += 1

        usage.save(
            update_fields=[
                "total_style_evolutions",
                "updated_at",
            ]
        )

        return "credit"

    @staticmethod
    @transaction.atomic
    def consume_piece_generation(user):
        """
        Deduct one purchased credit for Style My Piece.

        Returns:
            Remaining credits after deduction.
            None if the user is unauthenticated or has no credits.
        """
        if not user or not user.is_authenticated:
            return None

        profile = (
            Profile.objects
            .select_for_update()
            .get(user=user)
        )

        usage = (
            UserUsage.objects
            .select_for_update()
            .get(user=user)
        )

        if profile.credits <= 0:
            return None

        profile.credits -= 1

        profile.save(
            update_fields=[
                "credits",
                "updated_at",
            ]
        )

        usage.total_generations += 1

        usage.save(
            update_fields=[
                "total_generations",
                "updated_at",
            ]
        )

        return profile.credits

    @staticmethod
    @transaction.atomic
    def add_credits(user, amount):
        """
        Add credits safely.

        Used for successful purchases and failed-generation refunds.
        Only positive integer amounts are accepted.
        """
        if isinstance(amount, bool) or not isinstance(amount, int):
            raise ValueError("Credit amount must be a positive integer.")

        if amount <= 0:
            raise ValueError("Credit amount must be greater than zero.")

        profile = (
            Profile.objects
            .select_for_update()
            .get(user=user)
        )

        profile.credits += amount

        profile.save(
            update_fields=[
                "credits",
                "updated_at",
            ]
        )

        return profile.credits