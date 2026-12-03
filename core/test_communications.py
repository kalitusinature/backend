from datetime import timedelta

from asgiref.sync import async_to_sync, sync_to_async
from channels.testing import WebsocketCommunicator
from django.contrib.auth import get_user_model
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from purchasing.models import FinanceEmployee

from .models import (
    StaffCommunicationCall,
    StaffCommunicationPresence,
    StaffCommunicationSettings,
    StaffConversationMessage,
)


User = get_user_model()
COMMUNICATIONS_URL = "/api/v1/staff/communications/"


def create_linked_staff(username, name=None):
    user = User.objects.create_user(
        username=username,
        password="staff-password",
        is_staff=True,
    )
    FinanceEmployee.objects.create(
        user=user,
        name=name or username.title(),
        employee_number=f"EMP-{username}",
    )
    return user


def authenticated_client(user):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=user).key}")
    return client


class StaffCommunicationApiTests(TestCase):
    def setUp(self):
        self.alice = create_linked_staff("alice", "Alice A")
        self.bob = create_linked_staff("bob", "Bob B")
        self.outsider = create_linked_staff("outsider", "Outsider")
        self.alice_client = authenticated_client(self.alice)
        self.bob_client = authenticated_client(self.bob)
        self.settings = StaffCommunicationSettings.objects.create(
            messaging_enabled=True,
            voice_enabled=True,
            livekit_test_succeeded=True,
        )

    def test_direct_messages_are_persisted_private_and_read_state_is_tracked(self):
        conversation_response = self.alice_client.post(
            f"{COMMUNICATIONS_URL}conversations/",
            {"user_id": self.bob.pk},
            format="json",
        )
        self.assertEqual(conversation_response.status_code, 200, conversation_response.data)
        conversation_id = conversation_response.data["id"]

        message_response = self.alice_client.post(
            f"{COMMUNICATIONS_URL}conversations/{conversation_id}/messages/",
            {"content": "Please review the stock report."},
            format="json",
        )
        self.assertEqual(message_response.status_code, 201, message_response.data)
        self.assertEqual(StaffConversationMessage.objects.count(), 1)

        unread = self.bob_client.get(f"{COMMUNICATIONS_URL}unread/")
        self.assertEqual(unread.data["unread_count"], 1)
        messages = self.bob_client.get(
            f"{COMMUNICATIONS_URL}conversations/{conversation_id}/messages/"
        )
        self.assertEqual(messages.status_code, 200, messages.data)
        self.assertEqual(messages.data["messages"][0]["content"], "Please review the stock report.")

        read = self.bob_client.post(
            f"{COMMUNICATIONS_URL}conversations/{conversation_id}/read/",
            {},
            format="json",
        )
        self.assertEqual(read.status_code, 200, read.data)
        self.assertEqual(
            self.alice_client.get(f"{COMMUNICATIONS_URL}unread/").data["unread_count"],
            0,
        )

        outsider_client = authenticated_client(self.outsider)
        denied = outsider_client.get(
            f"{COMMUNICATIONS_URL}conversations/{conversation_id}/messages/"
        )
        self.assertEqual(denied.status_code, 404)

    def test_unlinked_staff_can_communicate_and_directory_shows_name_and_username(self):
        unlinked = User.objects.create_user(
            username="unlinked",
            password="staff-password",
            is_staff=True,
            first_name="Morgan",
            last_name="Unlinked",
        )
        another_unlinked = User.objects.create_user(
            username="another.staff",
            password="staff-password",
            is_staff=True,
            first_name="Taylor",
            last_name="Staff",
        )
        unlinked_client = authenticated_client(unlinked)
        response = unlinked_client.get(f"{COMMUNICATIONS_URL}directory/")
        self.assertEqual(response.status_code, 200, response.data)
        directory_user = next(
            user for user in response.data if user["id"] == another_unlinked.pk
        )
        self.assertEqual(directory_user["name"], "Taylor Staff")
        self.assertEqual(directory_user["username"], "another.staff")
        self.assertTrue(any(user["id"] == self.alice.pk for user in response.data))

        conversation = unlinked_client.post(
            f"{COMMUNICATIONS_URL}conversations/",
            {"user_id": another_unlinked.pk},
            format="json",
        )
        self.assertEqual(conversation.status_code, 200, conversation.data)
        self.assertEqual(conversation.data["user"]["name"], "Taylor Staff")
        self.assertEqual(conversation.data["user"]["username"], "another.staff")
        conversation_id = conversation.data["id"]
        empty_message = unlinked_client.post(
            f"{COMMUNICATIONS_URL}conversations/{conversation_id}/messages/",
            {"content": "  "},
            format="json",
        )
        self.assertEqual(empty_message.status_code, 400)
        too_long = unlinked_client.post(
            f"{COMMUNICATIONS_URL}conversations/{conversation_id}/messages/",
            {"content": "x" * 4001},
            format="json",
        )
        self.assertEqual(too_long.status_code, 400)
        sent = unlinked_client.post(
            f"{COMMUNICATIONS_URL}conversations/{conversation_id}/messages/",
            {"content": "Hello, Taylor."},
            format="json",
        )
        self.assertEqual(sent.status_code, 201, sent.data)

        non_staff = User.objects.create_user(
            username="not-staff",
            password="customer-password",
        )
        non_staff_response = authenticated_client(non_staff).get(
            f"{COMMUNICATIONS_URL}directory/"
        )
        self.assertEqual(non_staff_response.status_code, 403)

    def test_communication_settings_are_admin_controlled_and_preferences_persist(self):
        non_admin_settings = self.alice_client.get(f"{COMMUNICATIONS_URL}settings/")
        self.assertEqual(non_admin_settings.status_code, 200)
        self.assertFalse(non_admin_settings.data["can_manage"])
        denied_update = self.alice_client.patch(
            f"{COMMUNICATIONS_URL}settings/",
            {"messaging_enabled": False},
            format="json",
        )
        self.assertEqual(denied_update.status_code, 403)

        administrator = User.objects.create_superuser(
            username="communication-admin",
            email="communication-admin@example.test",
            password="admin-password",
        )
        admin_client = authenticated_client(administrator)
        saved = admin_client.patch(
            f"{COMMUNICATIONS_URL}settings/",
            {"messaging_enabled": False, "voice_enabled": False},
            format="json",
        )
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertFalse(saved.data["messaging_enabled"])
        self.assertFalse(saved.data["voice_enabled"])

        preference = self.alice_client.patch(
            f"{COMMUNICATIONS_URL}preferences/",
            {"notify_messages": False, "notify_calls": False},
            format="json",
        )
        self.assertEqual(preference.status_code, 200, preference.data)
        self.assertFalse(preference.data["notify_messages"])
        self.assertFalse(preference.data["notify_calls"])
        presence = self.alice_client.patch(
            f"{COMMUNICATIONS_URL}presence/",
            {"status": StaffCommunicationPresence.Status.BUSY},
            format="json",
        )
        self.assertEqual(presence.status_code, 200, presence.data)
        self.assertEqual(presence.data["status"], StaffCommunicationPresence.Status.BUSY)

    @override_settings(
        LIVEKIT_URL="wss://rtc.example.test",
        LIVEKIT_API_KEY="test-key-0123456789-abcdefgh",
        LIVEKIT_API_SECRET="test-secret-0123456789-abcdefgh-xyz",
    )
    def test_call_requires_acceptance_before_scoped_tokens_are_issued(self):
        call_response = self.alice_client.post(
            f"{COMMUNICATIONS_URL}calls/",
            {"user_id": self.bob.pk},
            format="json",
        )
        self.assertEqual(call_response.status_code, 201, call_response.data)
        call_id = call_response.data["id"]

        premature_token = self.alice_client.get(
            f"{COMMUNICATIONS_URL}calls/{call_id}/token/"
        )
        self.assertEqual(premature_token.status_code, 404)

        accepted = self.bob_client.post(
            f"{COMMUNICATIONS_URL}calls/{call_id}/action/",
            {"action": "accept"},
            format="json",
        )
        self.assertEqual(accepted.status_code, 200, accepted.data)
        self.assertEqual(accepted.data["status"], StaffCommunicationCall.Status.ACCEPTED)

        for client in (self.alice_client, self.bob_client):
            token_response = client.get(f"{COMMUNICATIONS_URL}calls/{call_id}/token/")
            self.assertEqual(token_response.status_code, 200, token_response.data)
            self.assertEqual(token_response.data["url"], "wss://rtc.example.test")
            self.assertTrue(token_response.data["token"])

        ended = self.alice_client.post(
            f"{COMMUNICATIONS_URL}calls/{call_id}/action/",
            {"action": "end"},
            format="json",
        )
        self.assertEqual(ended.status_code, 200, ended.data)
        self.assertEqual(ended.data["status"], StaffCommunicationCall.Status.ENDED)

    @override_settings(LIVEKIT_URL="", LIVEKIT_API_KEY="", LIVEKIT_API_SECRET="")
    def test_calls_are_unavailable_without_backend_credentials(self):
        response = self.alice_client.post(
            f"{COMMUNICATIONS_URL}calls/",
            {"user_id": self.bob.pk},
            format="json",
        )
        self.assertEqual(response.status_code, 403)

    @override_settings(
        LIVEKIT_URL="wss://rtc.example.test",
        LIVEKIT_API_KEY="test-key-0123456789-abcdefgh",
        LIVEKIT_API_SECRET="test-secret-0123456789-abcdefgh-xyz",
    )
    def test_active_call_conflicts_and_expired_ringing_calls_are_released(self):
        first_call = self.alice_client.post(
            f"{COMMUNICATIONS_URL}calls/",
            {"user_id": self.bob.pk},
            format="json",
        )
        self.assertEqual(first_call.status_code, 201, first_call.data)

        busy_call = self.bob_client.post(
            f"{COMMUNICATIONS_URL}calls/",
            {"user_id": self.outsider.pk},
            format="json",
        )
        self.assertEqual(busy_call.status_code, 409, busy_call.data)

        call = StaffCommunicationCall.objects.get(pk=first_call.data["id"])
        call.created_at = timezone.now() - timedelta(seconds=60)
        call.save(update_fields=("created_at",))
        next_call = self.bob_client.post(
            f"{COMMUNICATIONS_URL}calls/",
            {"user_id": self.outsider.pk},
            format="json",
        )
        self.assertEqual(next_call.status_code, 201, next_call.data)
        call.refresh_from_db()
        self.assertEqual(call.status, StaffCommunicationCall.Status.MISSED)


class StaffCommunicationWebSocketTests(TransactionTestCase):
    reset_sequences = True

    @override_settings(
        CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
        LIVEKIT_URL="wss://rtc.example.test",
        LIVEKIT_API_KEY="test-key-0123456789-abcdefgh",
        LIVEKIT_API_SECRET="test-secret-0123456789-abcdefgh-xyz",
    )
    def test_call_events_are_serialized_for_each_participant(self):
        from kalitusi_backend.asgi import application

        alice = create_linked_staff("call-alice", "Alice")
        bob = create_linked_staff("call-bob", "Bob")
        StaffCommunicationSettings.objects.create(
            voice_enabled=True,
            livekit_test_succeeded=True,
        )
        alice_client = authenticated_client(alice)
        bob_client = authenticated_client(bob)
        alice_ticket = alice_client.post(
            f"{COMMUNICATIONS_URL}socket-ticket/", {}, format="json"
        ).data["ticket"]
        bob_ticket = bob_client.post(
            f"{COMMUNICATIONS_URL}socket-ticket/", {}, format="json"
        ).data["ticket"]

        async def exchange_call_events():
            headers = [(b"origin", b"https://admin.kalitusi.com")]
            alice_socket = WebsocketCommunicator(
                application,
                f"/ws/staff/communications/?ticket={alice_ticket}",
                headers=headers,
            )
            bob_socket = WebsocketCommunicator(
                application,
                f"/ws/staff/communications/?ticket={bob_ticket}",
                headers=headers,
            )
            alice_connected, _ = await alice_socket.connect()
            bob_connected, _ = await bob_socket.connect()
            self.assertTrue(alice_connected)
            self.assertTrue(bob_connected)

            async def receive_call_event(socket, expected_type):
                while True:
                    event = await socket.receive_json_from(timeout=1)
                    if event["type"] == expected_type:
                        return event

            call_response = await sync_to_async(alice_client.post, thread_sensitive=True)(
                f"{COMMUNICATIONS_URL}calls/",
                {"user_id": bob.pk},
                format="json",
            )
            self.assertEqual(call_response.status_code, 201, call_response.data)
            alice_invite = await receive_call_event(alice_socket, "call.updated")
            bob_invite = await receive_call_event(bob_socket, "call.invited")
            self.assertEqual(alice_invite["call"]["other_user"]["id"], bob.pk)
            self.assertEqual(bob_invite["call"]["other_user"]["id"], alice.pk)

            accepted = await sync_to_async(bob_client.post, thread_sensitive=True)(
                f"{COMMUNICATIONS_URL}calls/{call_response.data['id']}/action/",
                {"action": "accept"},
                format="json",
            )
            self.assertEqual(accepted.status_code, 200, accepted.data)
            alice_update = await receive_call_event(alice_socket, "call.updated")
            bob_update = await receive_call_event(bob_socket, "call.updated")
            self.assertEqual(alice_update["call"]["other_user"]["id"], bob.pk)
            self.assertEqual(bob_update["call"]["other_user"]["id"], alice.pk)
            await alice_socket.disconnect()
            await bob_socket.disconnect()

        async_to_sync(exchange_call_events)()

    @override_settings(
        CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}
    )
    def test_message_events_are_serialized_for_each_recipient(self):
        from kalitusi_backend.asgi import application

        alice = create_linked_staff("message-alice", "Alice")
        bob = create_linked_staff("message-bob", "Bob")
        StaffCommunicationSettings.objects.create(messaging_enabled=True)
        alice_client = authenticated_client(alice)
        bob_client = authenticated_client(bob)
        conversation_response = alice_client.post(
            f"{COMMUNICATIONS_URL}conversations/",
            {"user_id": bob.pk},
            format="json",
        )
        self.assertEqual(conversation_response.status_code, 200, conversation_response.data)
        conversation_id = conversation_response.data["id"]
        alice_ticket = alice_client.post(
            f"{COMMUNICATIONS_URL}socket-ticket/", {}, format="json"
        ).data["ticket"]
        bob_ticket = bob_client.post(
            f"{COMMUNICATIONS_URL}socket-ticket/", {}, format="json"
        ).data["ticket"]

        async def exchange_message():
            headers = [(b"origin", b"https://admin.kalitusi.com")]
            alice_socket = WebsocketCommunicator(
                application,
                f"/ws/staff/communications/?ticket={alice_ticket}",
                headers=headers,
            )
            bob_socket = WebsocketCommunicator(
                application,
                f"/ws/staff/communications/?ticket={bob_ticket}",
                headers=headers,
            )
            alice_connected, _ = await alice_socket.connect()
            bob_connected, _ = await bob_socket.connect()
            self.assertTrue(alice_connected)
            self.assertTrue(bob_connected)

            async def receive_message_event(socket):
                while True:
                    event = await socket.receive_json_from(timeout=1)
                    if event["type"] == "message.created":
                        return event

            response = await sync_to_async(alice_client.post, thread_sensitive=True)(
                f"{COMMUNICATIONS_URL}conversations/{conversation_id}/messages/",
                {"content": "Hello Bob"},
                format="json",
            )
            self.assertEqual(response.status_code, 201, response.data)
            alice_event = await receive_message_event(alice_socket)
            bob_event = await receive_message_event(bob_socket)
            self.assertEqual(alice_event["type"], "message.created")
            self.assertEqual(bob_event["type"], "message.created")
            self.assertTrue(alice_event["message"]["is_mine"])
            self.assertFalse(bob_event["message"]["is_mine"])
            await alice_socket.disconnect()
            await bob_socket.disconnect()

        async_to_sync(exchange_message)()

    def test_socket_ticket_is_one_time_and_presence_updates_on_connect(self):
        from kalitusi_backend.asgi import application

        user = User.objects.create_user(
            username="socket-user",
            password="staff-password",
            is_staff=True,
        )
        client = authenticated_client(user)
        ticket_response = client.post(f"{COMMUNICATIONS_URL}socket-ticket/", {}, format="json")
        self.assertEqual(ticket_response.status_code, 200, ticket_response.data)
        ticket = ticket_response.data["ticket"]

        async def connect_twice():
            path = f"/ws/staff/communications/?ticket={ticket}"
            headers = [(b"origin", b"https://admin.kalitusi.com")]
            first = WebsocketCommunicator(application, path, headers=headers)
            connected, _ = await first.connect()
            self.assertTrue(connected)
            await first.disconnect()

            second = WebsocketCommunicator(application, path, headers=headers)
            connected, close_code = await second.connect()
            self.assertFalse(connected)
            self.assertEqual(close_code, 4401)

        async_to_sync(connect_twice)()
        self.assertTrue(
            StaffCommunicationPresence.objects.filter(user=user).exists()
        )
