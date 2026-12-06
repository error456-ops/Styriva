from types import SimpleNamespace

from django.core.cache import cache
from django.test import RequestFactory, SimpleTestCase, override_settings

from .abuse_protection import _client_ip, is_rate_limited


class FakeSession(dict):
    def __init__(self, key):
        super().__init__()
        self.session_key = key

    def create(self):
        self.session_key = "created-session"


@override_settings(CACHES={
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "styriva-abuse-tests",
    }
})
class AbuseProtectionTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.factory = RequestFactory()

    def tearDown(self):
        cache.clear()

    def make_request(self, session_key, ip="192.0.2.10", user=None):
        request = self.factory.post("/ai-test/")
        request.session = FakeSession(session_key)
        request.user = user or SimpleNamespace(is_authenticated=False)
        request.META["REMOTE_ADDR"] = ip
        return request

    def test_session_limit_allows_twelve_and_blocks_thirteenth_per_endpoint(self):
        results = [
            is_rate_limited(self.make_request("same-session"))
            for _ in range(13)
        ]
        self.assertEqual(results, [False] * 12 + [True])

    def test_styling_endpoints_have_independent_session_buckets(self):
        first = self.make_request("same-session")
        second = self.make_request("same-session")
        first.path = "/generate/"
        second.path = "/style-my-piece/"
        self.assertFalse(is_rate_limited(first))
        self.assertFalse(is_rate_limited(second))

    def test_numeric_piece_ids_share_one_endpoint_bucket(self):
        results = []
        for index in range(13):
            request = self.make_request("same-session")
            request.path = f"/style-my-piece/{index + 1}/next/"
            results.append(is_rate_limited(request))
        self.assertEqual(results, [False] * 12 + [True])

    def test_authenticated_user_limit_applies_across_sessions(self):
        user = SimpleNamespace(is_authenticated=True, pk=987654)
        results = [
            is_rate_limited(
                self.make_request(f"session-{i}", ip=f"198.51.100.{i + 1}", user=user)
            )
            for i in range(21)
        ]
        self.assertEqual(results[:20], [False] * 20)
        self.assertTrue(results[20])

    def test_ip_limit_applies_across_guest_sessions(self):
        results = [
            is_rate_limited(
                self.make_request(f"guest-session-{i}", ip="203.0.113.25")
            )
            for i in range(61)
        ]
        self.assertEqual(results[:60], [False] * 60)
        self.assertTrue(results[60])

    @override_settings(TRUST_X_FORWARDED_FOR=False)
    def test_forwarded_for_is_ignored_unless_explicitly_trusted(self):
        request = self.make_request("proxy-session", ip="192.0.2.44")
        request.META["HTTP_X_FORWARDED_FOR"] = "203.0.113.99"
        self.assertEqual(_client_ip(request), "192.0.2.44")


class ConsultationOwnershipTests(SimpleTestCase):
    def test_authenticated_user_cannot_access_another_users_consultation(self):
        from types import SimpleNamespace
        from .views import can_access_consultation

        request = RequestFactory().get("/result/1/")
        request.user = SimpleNamespace(is_authenticated=True, id=100)
        request.session = {}
        consultation = SimpleNamespace(id=1, user_id=200)

        self.assertFalse(can_access_consultation(request, consultation))

    def test_consultation_owner_can_access_their_consultation(self):
        from types import SimpleNamespace
        from .views import can_access_consultation

        request = RequestFactory().get("/result/1/")
        request.user = SimpleNamespace(is_authenticated=True, id=100)
        request.session = {}
        consultation = SimpleNamespace(id=1, user_id=100)

        self.assertTrue(can_access_consultation(request, consultation))

    def test_guest_can_only_access_consultations_in_their_session(self):
        from types import SimpleNamespace
        from .views import can_access_consultation

        request = RequestFactory().get("/result/1/")
        request.user = SimpleNamespace(is_authenticated=False, id=None)
        request.session = {"consultation_ids": [1, 3]}

        self.assertTrue(can_access_consultation(request, SimpleNamespace(id=1, user_id=None)))
        self.assertFalse(can_access_consultation(request, SimpleNamespace(id=2, user_id=None)))


from django.contrib.auth import get_user_model
from django.test import TestCase
from .models import PieceStyling


class PieceOwnershipTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.owner = User.objects.create_user(
            username="piece-owner", password="StrongPassword123!"
        )
        self.other_user = User.objects.create_user(
            username="piece-other", password="StrongPassword123!"
        )
        self.piece = PieceStyling.objects.create(
            user=self.owner, garment_image="test-garment.jpg", garment_type="top"
        )

    def test_owner_can_access_piece(self):
        from .views import get_piece_for_request
        request = RequestFactory().get("/style-my-piece/")
        request.user = self.owner
        request.session = {}
        self.assertEqual(get_piece_for_request(request, self.piece.pk), self.piece)

    def test_other_user_cannot_access_piece(self):
        from .views import get_piece_for_request
        request = RequestFactory().get("/style-my-piece/")
        request.user = self.other_user
        request.session = {}
        self.assertIsNone(get_piece_for_request(request, self.piece.pk))

    def test_guest_cannot_access_account_owned_piece_even_if_id_is_in_session(self):
        from types import SimpleNamespace
        from .views import get_piece_for_request
        request = RequestFactory().get("/style-my-piece/")
        request.user = SimpleNamespace(is_authenticated=False, id=None)
        request.session = {"style_my_piece_ids": [self.piece.pk]}
        self.assertIsNone(get_piece_for_request(request, self.piece.pk))


class PrivateMediaOwnershipTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.owner = User.objects.create_user(
            username="media-owner", password="StrongPassword123!"
        )
        self.other_user = User.objects.create_user(
            username="media-other", password="StrongPassword123!"
        )
        from .models import StyleConsultation, GeneratedLook
        self.consultation = StyleConsultation.objects.create(
            user=self.owner,
            occasion="casual",
            vibe="minimal",
            weather="mild",
            user_model_photo="user_model_photos/owner-photo.jpg",
        )
        self.look = GeneratedLook.objects.create(
            consultation=self.consultation,
            title="Private outfit",
            generated_image="generated_looks/owner-look.jpg",
        )

    def test_owner_can_resolve_their_generated_image(self):
        from media_manager.private_media import _find_authorized_field
        request = RequestFactory().get("/private-media/")
        request.user = self.owner
        request.session = {}
        field_file = _find_authorized_field(
            request, "generated_looks/owner-look.jpg"
        )
        self.assertEqual(field_file.name, "generated_looks/owner-look.jpg")

    def test_other_user_cannot_resolve_generated_image(self):
        from django.http import Http404
        from media_manager.private_media import _find_authorized_field
        request = RequestFactory().get("/private-media/")
        request.user = self.other_user
        request.session = {}
        with self.assertRaises(Http404):
            _find_authorized_field(
                request, "generated_looks/owner-look.jpg"
            )

    def test_guest_without_owning_session_cannot_resolve_user_image(self):
        from types import SimpleNamespace
        from django.http import Http404
        from media_manager.private_media import _find_authorized_field
        request = RequestFactory().get("/private-media/")
        request.user = SimpleNamespace(is_authenticated=False, id=None)
        request.session = {"consultation_ids": []}
        with self.assertRaises(Http404):
            _find_authorized_field(
                request, "user_model_photos/owner-photo.jpg"
            )


class PieceGenerationAllowanceTests(SimpleTestCase):
    def test_first_six_style_my_piece_looks_are_free(self):
        from .views import piece_generation_requires_credit

        self.assertEqual(
            [piece_generation_requires_credit(count) for count in range(6)],
            [False] * 6,
        )

    def test_seventh_style_my_piece_look_requires_shared_wallet_credit(self):
        from .views import piece_generation_requires_credit

        self.assertTrue(piece_generation_requires_credit(6))
        self.assertTrue(piece_generation_requires_credit(7))


class PieceUsageIsolationTests(TestCase):
    def test_wardrobe_pipeline_results_do_not_consume_style_my_piece_free_allowance(self):
        from django.contrib.auth import get_user_model
        from .models import PieceStyling, PieceStylingResult, StyleConsultation, GeneratedLook
        from .views import get_account_piece_look_usage

        user = get_user_model().objects.create_user(
            username="usage-isolation",
            password="StrongPassword123!",
        )
        piece = PieceStyling.objects.create(
            user=user,
            garment_image="piece_styling/garments/test.jpg",
            garment_type="top",
        )
        for order in range(1, 7):
            PieceStylingResult.objects.create(
                piece_styling=piece,
                title=f"Piece look {order}",
                description="Test result",
                order=order,
            )

        consultation = StyleConsultation.objects.create(
            user=user,
            occasion="casual",
            vibe="minimal",
            weather="mild",
            user_model_photo="user_model_photos/test.jpg",
        )
        GeneratedLook.objects.create(
            consultation=consultation,
            title="Wardrobe pipeline look",
        )

        # Only Style My Piece results count toward its six-look free allowance.
        self.assertEqual(get_account_piece_look_usage(user), 6)
