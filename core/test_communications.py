from asgiref.sync import async_to_sync, sync_to_async
from channels.testing import WebsocketCommunicator
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase, TransactionTestCase, override_settings
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from purchasing.models import FinanceEmployee

from .models import (
    StaffCommunicationCall,
    StaffCommunicationPresence,
    StaffCommunicationSettings,
    StaffConversation,
    StaffConversationMessage,
    StaffConversationParticipant,
)


User = get_user_model()
COMMUNICATIONS_URL = "/api/v1/staff/communications/"


def create_linked_staff(username, name=None):
    user = User.objects.create_user(
        username=username,
        password="staff-password",
        is_staff=True,
    )
    user.groups.add(Group.objects.get(name="Storekeeper"))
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
        storekeeper = Group.objects.get(name="Storekeeper")
        unlinked.groups.add(storekeeper)
        another_unlinked.groups.add(storekeeper)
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
            {"messaging_enabled": False},
            format="json",
        )
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertFalse(saved.data["messaging_enabled"])
        self.assertNotIn("voice_available", saved.data)

        preference = self.alice_client.patch(
            f"{COMMUNICATIONS_URL}preferences/",
            {"notify_messages": False},
            format="json",
        )
        self.assertEqual(preference.status_code, 200, preference.data)
        self.assertFalse(preference.data["notify_messages"])
        self.assertNotIn("notify_calls", preference.data)
        presence = self.alice_client.patch(
            f"{COMMUNICATIONS_URL}presence/",
            {"status": StaffCommunicationPresence.Status.BUSY},
            format="json",
        )
        self.assertEqual(presence.status_code, 200, presence.data)
        self.assertEqual(presence.data["status"], StaffCommunicationPresence.Status.BUSY)

    def test_only_superusers_can_delete_a_conversation_and_its_messages(self):
        conversation_response = self.alice_client.post(
            f"{COMMUNICATIONS_URL}conversations/",
            {"user_id": self.bob.pk},
            format="json",
        )
        conversation_id = conversation_response.data["id"]
        self.alice_client.post(
            f"{COMMUNICATIONS_URL}conversations/{conversation_id}/messages/",
            {"content": "Remove this conversation."},
            format="json",
        )

        denied = self.alice_client.delete(
            f"{COMMUNICATIONS_URL}admin/conversations/{conversation_id}/"
        )
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(StaffConversationMessage.objects.count(), 1)

        administrator = User.objects.create_superuser(
            username="communication-delete-admin",
            email="communication-delete-admin@example.test",
            password="admin-password",
        )
        admin_client = authenticated_client(administrator)
        listed = admin_client.get(
            f"{COMMUNICATIONS_URL}admin/conversations/"
        )
        self.assertEqual(listed.status_code, 200, listed.data)
        self.assertEqual(listed.data[0]["id"], conversation_id)
        self.assertEqual(listed.data[0]["message_count"], 1)
        self.assertEqual(
            {person["id"] for person in listed.data[0]["participants"]},
            {self.alice.pk, self.bob.pk},
        )

        deleted = admin_client.delete(
            f"{COMMUNICATIONS_URL}admin/conversations/{conversation_id}/"
        )
        self.assertEqual(deleted.status_code, 204)
        self.assertFalse(StaffConversationMessage.objects.exists())
        self.assertFalse(StaffConversationParticipant.objects.filter(
            conversation_id=conversation_id,
        ).exists())
        self.assertFalse(StaffConversation.objects.filter(pk=conversation_id).exists())
        self.assertEqual(self.alice_client.get(
            f"{COMMUNICATIONS_URL}conversations/"
        ).data, [])
        self.assertEqual(self.bob_client.get(
            f"{COMMUNICATIONS_URL}conversations/"
        ).data, [])

    def test_deleting_a_chat_preserves_associated_call_history(self):
        conversation_response = self.alice_client.post(
            f"{COMMUNICATIONS_URL}conversations/",
            {"user_id": self.bob.pk},
            format="json",
        )
        conversation_id = conversation_response.data["id"]
        self.alice_client.post(
            f"{COMMUNICATIONS_URL}conversations/{conversation_id}/messages/",
            {"content": "This chat has call history."},
            format="json",
        )
        call = StaffCommunicationCall.objects.create(
            caller=self.alice,
            recipient=self.bob,
            conversation_id=conversation_id,
            room_name="historical-call-room",
        )
        administrator = User.objects.create_superuser(
            username="communication-call-delete-admin",
            email="communication-call-delete-admin@example.test",
            password="admin-password",
        )

        deleted = authenticated_client(administrator).delete(
            f"{COMMUNICATIONS_URL}admin/conversations/{conversation_id}/"
        )

        self.assertEqual(deleted.status_code, 204)
        self.assertTrue(StaffConversation.objects.filter(pk=conversation_id).exists())
        self.assertTrue(StaffCommunicationCall.objects.filter(pk=call.pk).exists())
        self.assertFalse(StaffConversationMessage.objects.exists())
        self.assertFalse(StaffConversationParticipant.objects.filter(
            conversation_id=conversation_id,
        ).exists())

    def test_voice_call_routes_are_removed(self):
        routes = (
            ("get", f"{COMMUNICATIONS_URL}calls/"),
            ("post", f"{COMMUNICATIONS_URL}calls/"),
            ("post", f"{COMMUNICATIONS_URL}calls/ef8b27e7-6a2e-46cf-b664-c59103665ac3/action/"),
            ("get", f"{COMMUNICATIONS_URL}calls/ef8b27e7-6a2e-46cf-b664-c59103665ac3/token/"),
            ("post", f"{COMMUNICATIONS_URL}settings/test-livekit/"),
        )
        for method, path in routes:
            response = self.alice_client.generic(
                method.upper(),
                path,
                data="{}",
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 404, path)


class StaffCommunicationWebSocketTests(TransactionTestCase):
    reset_sequences = True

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
        user.groups.add(Group.objects.get(name="Storekeeper"))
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
