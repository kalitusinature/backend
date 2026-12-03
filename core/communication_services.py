import hashlib
import secrets
from datetime import timedelta

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from purchasing.models import FinanceEmployee

from .models import (
    StaffCommunicationCall,
    StaffCommunicationCallEvent,
    StaffCommunicationPresence,
    StaffCommunicationSettings,
    StaffCommunicationSocketTicket,
    StaffConversation,
    StaffConversationParticipant,
)


SOCKET_TICKET_TTL = timedelta(seconds=60)
PRESENCE_TTL = timedelta(seconds=75)
CALL_RING_TTL = timedelta(seconds=45)
ACTIVE_CALL_STATUSES = (
    StaffCommunicationCall.Status.RINGING,
    StaffCommunicationCall.Status.ACCEPTED,
)


def get_communication_settings():
    settings_record, _ = StaffCommunicationSettings.objects.get_or_create(pk=1)
    return settings_record


def is_livekit_configured():
    return bool(
        settings.LIVEKIT_URL
        and settings.LIVEKIT_API_KEY
        and settings.LIVEKIT_API_SECRET
    )


def livekit_api_url():
    if settings.LIVEKIT_URL.startswith("wss://"):
        return "https://" + settings.LIVEKIT_URL[6:]
    if settings.LIVEKIT_URL.startswith("ws://"):
        return "http://" + settings.LIVEKIT_URL[5:]
    return settings.LIVEKIT_URL


def communication_settings_payload(settings_record=None):
    settings_record = settings_record or get_communication_settings()
    livekit_configured = is_livekit_configured()
    return {
        "messaging_enabled": settings_record.messaging_enabled,
        "voice_enabled": settings_record.voice_enabled,
        "voice_available": voice_feature_enabled(settings_record),
        "livekit_configured": livekit_configured,
        "livekit_status": (
            "Not configured"
            if not livekit_configured
            else "Connected"
            if settings_record.livekit_test_succeeded
            else "Not connected"
            if settings_record.livekit_tested_at
            else "Not tested"
        ),
        "livekit_tested_at": (
            settings_record.livekit_tested_at.isoformat()
            if settings_record.livekit_tested_at
            else None
        ),
        "livekit_url": settings.LIVEKIT_URL,
    }


def voice_feature_enabled(settings_record=None):
    settings_record = settings_record or get_communication_settings()
    return (
        settings_record.voice_enabled
        and settings_record.livekit_test_succeeded
        and is_livekit_configured()
    )


def active_employee_for_user(user):
    if not user.is_active or not user.is_staff:
        return None
    return (
        FinanceEmployee.objects.filter(user=user, is_active=True)
        .select_related("department", "position")
        .first()
    )


def active_staff_user(user_id):
    return (
        get_user_model()._default_manager.filter(
            pk=user_id,
            is_active=True,
            is_staff=True,
            finance_employee__is_active=True,
        )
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


def publish_call_event(call, event_type="call.updated"):
    publish_user_event(
        call.caller_id,
        {"type": event_type, "call": call_payload(call, for_user=call.caller)},
    )
    publish_user_event(
        call.recipient_id,
        {"type": event_type, "call": call_payload(call, for_user=call.recipient)},
    )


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


def record_call_event(call, event, actor=None, details=None):
    StaffCommunicationCallEvent.objects.create(
        call=call,
        actor=actor,
        event=event,
        details=details or {},
    )


def call_payload(call, for_user=None):
    other_user = (
        call.recipient if for_user and call.caller_id == for_user.pk else call.caller
    )
    return {
        "id": str(call.pk),
        "conversation_id": str(call.conversation_id),
        "caller": user_display_payload(call.caller),
        "recipient": user_display_payload(call.recipient),
        "other_user": user_display_payload(other_user),
        "status": call.status,
        "created_at": call.created_at.isoformat(),
        "accepted_at": call.accepted_at.isoformat() if call.accepted_at else None,
        "ended_at": call.ended_at.isoformat() if call.ended_at else None,
        "end_reason": call.end_reason,
    }


def expire_ringing_calls(user):
    cutoff = timezone.now() - CALL_RING_TTL
    stale_calls = list(
        StaffCommunicationCall.objects.filter(
            Q(caller=user) | Q(recipient=user),
            status=StaffCommunicationCall.Status.RINGING,
            created_at__lt=cutoff,
        ).select_related("caller", "recipient", "conversation")
    )
    for call in stale_calls:
        with transaction.atomic():
            locked_call = StaffCommunicationCall.objects.select_for_update().get(pk=call.pk)
            if (
                locked_call.status != StaffCommunicationCall.Status.RINGING
                or locked_call.created_at >= cutoff
            ):
                continue
            locked_call.status = StaffCommunicationCall.Status.MISSED
            locked_call.ended_at = timezone.now()
            locked_call.end_reason = "ring_timeout"
            locked_call.save(update_fields=("status", "ended_at", "end_reason"))
            record_call_event(locked_call, "missed", details={"reason": "ring_timeout"})
            publish_call_event(locked_call)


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
