import hashlib
import secrets
from datetime import timedelta

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from .models import (
    StaffCommunicationPresence,
    StaffCommunicationSettings,
    StaffCommunicationSocketTicket,
    StaffConversation,
    StaffConversationParticipant,
)


SOCKET_TICKET_TTL = timedelta(seconds=60)
PRESENCE_TTL = timedelta(seconds=75)


def get_communication_settings():
    settings_record, _ = StaffCommunicationSettings.objects.get_or_create(pk=1)
    return settings_record


def communication_settings_payload(settings_record=None):
    settings_record = settings_record or get_communication_settings()
    return {
        "messaging_enabled": settings_record.messaging_enabled,
    }


def active_staff_user(user_id):
    return (
        get_user_model()._default_manager.filter(
            pk=user_id,
            is_active=True,
            is_staff=True,
        )
        .exclude(staff_profile__must_change_password=True)
        .select_related("finance_employee", "finance_employee__department", "finance_employee__position")
        .first()
    )


def user_display_payload(user, now=None):
    now = now or timezone.now()
    employee = getattr(user, "finance_employee", None)
    presence = getattr(user, "communication_presence", None)
    online = bool(
        presence
        and presence.last_seen_at >= now - PRESENCE_TTL
    )
    return {
        "id": user.pk,
        "name": employee.name if employee else (user.get_full_name() or user.username),
        "username": user.username,
        "email": user.email,
        "department": employee.department.name if employee and employee.department_id else "",
        "position": employee.position.name if employee and employee.position_id else "",
        "status": presence.status if presence and online else "offline",
        "is_online": online,
    }


def create_or_get_conversation(user_a, user_b):
    first_id, second_id = sorted((user_a.pk, user_b.pk))
    pair_key = f"{first_id}:{second_id}"
    with transaction.atomic():
        conversation, created = StaffConversation.objects.get_or_create(
            pair_key=pair_key
        )
        if created:
            StaffConversationParticipant.objects.bulk_create(
                [
                    StaffConversationParticipant(conversation=conversation, user_id=first_id),
                    StaffConversationParticipant(conversation=conversation, user_id=second_id),
                ]
            )
        return conversation


def publish_user_event(user_id, event):
    def send():
        channel_layer = get_channel_layer()
        async_to_sync(channel_layer.group_send)(
            f"staff_communication_user_{user_id}",
            {"type": "communication.event", "payload": event},
        )

    transaction.on_commit(send)


def publish_presence_event(user_id, status):
    def send():
        channel_layer = get_channel_layer()
        async_to_sync(channel_layer.group_send)(
            "staff_communication_directory",
            {
                "type": "directory.event",
                "payload": {
                    "type": "presence.updated",
                    "user_id": user_id,
                    "status": status,
                },
            },
        )

    transaction.on_commit(send)


def create_socket_ticket(user):
    plain_token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(plain_token.encode("utf-8")).hexdigest()
    expires_at = timezone.now() + SOCKET_TICKET_TTL
    StaffCommunicationSocketTicket.objects.create(
        user=user,
        token_hash=token_hash,
        expires_at=expires_at,
    )
    return plain_token, expires_at
