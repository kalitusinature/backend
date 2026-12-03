import hashlib
from urllib.parse import parse_qs

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer
from django.db import transaction
from django.utils import timezone

from purchasing.models import FinanceEmployee

from .models import (
    StaffCommunicationPresence,
    StaffCommunicationSocketTicket,
    StaffConversationMessage,
    StaffProfile,
)


class StaffCommunicationConsumer(AsyncJsonWebsocketConsumer):
    async def connect(self):
        query = parse_qs(self.scope.get("query_string", b"").decode("utf-8"))
        ticket = query.get("ticket", [""])[0]
        self.user = await self.consume_ticket(ticket)
        if not self.user:
            await self.close(code=4401)
            return

        self.user_group = f"staff_communication_user_{self.user.pk}"
        self.directory_group = "staff_communication_directory"
        await self.channel_layer.group_add(self.user_group, self.channel_name)
        await self.channel_layer.group_add(self.directory_group, self.channel_name)
        await self.accept()
        status = await self.update_presence()
        await self.channel_layer.group_send(
            self.directory_group,
            {
                "type": "directory.event",
                "payload": {
                    "type": "presence.updated",
                    "user_id": self.user.pk,
                    "status": status,
                    "is_online": True,
                },
            },
        )

    async def disconnect(self, close_code):
        if getattr(self, "user", None):
            await self.channel_layer.group_discard(self.user_group, self.channel_name)
            await self.channel_layer.group_discard(self.directory_group, self.channel_name)

    async def receive_json(self, content, **kwargs):
        if content.get("type") == "heartbeat":
            await self.update_presence()

    async def communication_event(self, event):
        payload = event.get("payload", {})
        if (
            payload.get("type") == "message.created"
            and payload.get("recipient_id") == self.user.pk
        ):
            delivery = await self.mark_message_delivered(
                payload.get("message", {}).get("id")
            )
            if delivery:
                await self.channel_layer.group_send(
                    f"staff_communication_user_{delivery['sender_id']}",
                    {
                        "type": "communication.event",
                        "payload": {
                            "type": "message.delivered",
                            "conversation_id": delivery["conversation_id"],
                            "message_id": delivery["message_id"],
                            "delivered_at": delivery["delivered_at"],
                        },
                    },
                )
                payload["message"]["delivered_at"] = delivery["delivered_at"]
        await self.send_json(payload)

    async def directory_event(self, event):
        await self.send_json(event.get("payload", {}))

    @database_sync_to_async
    def consume_ticket(self, plain_ticket):
        if not plain_ticket:
            return None
        token_hash = hashlib.sha256(plain_ticket.encode("utf-8")).hexdigest()
        now = timezone.now()
        with transaction.atomic():
            ticket = (
                StaffCommunicationSocketTicket.objects.select_for_update()
                .select_related("user")
                .filter(
                    token_hash=token_hash,
                    used_at__isnull=True,
                    expires_at__gt=now,
                )
                .first()
            )
            if not ticket:
                return None
            user = ticket.user
            if (
                not user.is_active
                or not user.is_staff
                or not FinanceEmployee.objects.filter(user=user, is_active=True).exists()
                or StaffProfile.objects.filter(
                    user=user,
                    must_change_password=True,
                ).exists()
            ):
                return None
            ticket.used_at = now
            ticket.save(update_fields=("used_at",))
            return user

    @database_sync_to_async
    def update_presence(self):
        presence, _ = StaffCommunicationPresence.objects.get_or_create(user=self.user)
        presence.last_seen_at = timezone.now()
        presence.save(update_fields=("last_seen_at",))
        return presence.status

    @database_sync_to_async
    def mark_message_delivered(self, message_id):
        if not message_id:
            return None
        message = (
            StaffConversationMessage.objects.select_related("conversation")
            .filter(
                pk=message_id,
                conversation__participants__user=self.user,
            )
            .exclude(sender=self.user)
            .first()
        )
        if not message or message.delivered_at:
            return None
        message.delivered_at = timezone.now()
        message.save(update_fields=("delivered_at",))
        return {
            "sender_id": message.sender_id,
            "conversation_id": str(message.conversation_id),
            "message_id": message.pk,
            "delivered_at": message.delivered_at.isoformat(),
        }
