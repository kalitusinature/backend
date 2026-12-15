import uuid

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from .models import (
    CustomerProfile,
    WebsiteAnalyticsEvent,
    WebsiteAnalyticsSession,
)


class WebsiteAnalyticsCollectionTests(TestCase):
    endpoint = "/api/v1/analytics/events/"

    def setUp(self):
        self.client = APIClient()
        self.payload = {
            "visitor_id": str(uuid.uuid4()),
            "session_id": str(uuid.uuid4()),
            "event_name": WebsiteAnalyticsEvent.EventName.PAGE_VIEW,
            "page_path": "/menu",
            "device_type": WebsiteAnalyticsSession.DeviceType.MOBILE,
        }

    def test_collects_anonymous_page_view_without_request_query_string(self):
        response = self.client.post(
            self.endpoint,
            {**self.payload, "referrer_host": "search.example"},
            format="json",
        )

        self.assertEqual(response.status_code, 202, response.data)
        session = WebsiteAnalyticsSession.objects.get()
        event = WebsiteAnalyticsEvent.objects.get()
        self.assertEqual(session.current_path, "/menu")
        self.assertEqual(session.referrer_host, "search.example")
        self.assertEqual(event.page_path, "/menu")
        self.assertEqual(event.referrer_host, "search.example")

    def test_rejects_query_strings_in_stored_paths(self):
        response = self.client.post(
            self.endpoint,
            {**self.payload, "page_path": "/menu?email=guest@example.com"},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(WebsiteAnalyticsSession.objects.exists())
        self.assertFalse(WebsiteAnalyticsEvent.objects.exists())

    def test_heartbeat_refreshes_session_without_creating_an_event(self):
        response = self.client.post(
            self.endpoint,
            {**self.payload, "event_name": WebsiteAnalyticsEvent.EventName.HEARTBEAT},
            format="json",
        )

        self.assertEqual(response.status_code, 202, response.data)
        self.assertEqual(WebsiteAnalyticsSession.objects.count(), 1)
        self.assertFalse(WebsiteAnalyticsEvent.objects.exists())

    def test_links_event_to_authenticated_customer_profile(self):
        user = get_user_model().objects.create_user(
            username="analytics-customer",
            password="secure-test-password",
        )
        customer = CustomerProfile.objects.create(
            user=user,
            full_name="Analytics Customer",
            phone="+256700000000",
        )
        token = Token.objects.create(user=user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")

        response = self.client.post(self.endpoint, self.payload, format="json")

        self.assertEqual(response.status_code, 202, response.data)
        self.assertEqual(WebsiteAnalyticsSession.objects.get().customer, customer)


class WebsiteTrafficDashboardTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(
            username="traffic-admin",
            email="traffic-admin@example.com",
            password="secure-test-password",
        )
        token = Token.objects.create(user=self.user)
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
        self.endpoint = "/api/v1/staff/analytics/traffic/"

    def test_returns_selected_period_metrics_and_chart_data(self):
        session = WebsiteAnalyticsSession.objects.create(
            session_id=uuid.uuid4(),
            visitor_id=uuid.uuid4(),
            current_path="/cottages",
            last_seen_at=timezone.now(),
        )
        WebsiteAnalyticsEvent.objects.create(
            session=session,
            event_name=WebsiteAnalyticsEvent.EventName.PAGE_VIEW,
            page_path="/cottages",
        )

        response = self.client.get(self.endpoint, {"days": 7})

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["days"], 7)
        self.assertEqual(response.data["metrics"]["visitors"], 1)
        self.assertEqual(response.data["metrics"]["page_views"], 1)
        self.assertEqual(len(response.data["traffic_by_day"]), 7)
        self.assertEqual(response.data["top_pages"][0]["page_path"], "/cottages")

    def test_rejects_unavailable_reporting_period(self):
        response = self.client.get(self.endpoint, {"days": 14})

        self.assertEqual(response.status_code, 400)

    def test_requires_staff_traffic_page_access(self):
        staff_user = get_user_model().objects.create_user(
            username="staff-without-traffic-access",
            password="secure-test-password",
            is_staff=True,
        )
        token = Token.objects.create(user=staff_user)
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")

        response = client.get(self.endpoint)

        self.assertEqual(response.status_code, 403)
