import asyncio
import logging
from datetime import timedelta
from uuid import uuid4

import aiohttp
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from livekit import api as livekit_api
from rest_framework import status
from rest_framework.authentication import TokenAuthentication
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import BasePermission
from rest_framework.response import Response
from rest_framework.views import APIView

from .communication_services import (
    ACTIVE_CALL_STATUSES,
    CALL_RING_TTL,
    active_staff_user,
    call_payload,
    communication_settings_payload,
    create_or_get_conversation,
    create_socket_ticket,
    expire_ringing_calls,
    get_communication_settings,
    is_livekit_configured,
    livekit_api_url,
    publish_presence_event,
    publish_call_event,
    publish_user_event,
    record_call_event,
    user_display_payload,
    voice_feature_enabled,
)
from .models import (
    StaffCommunicationCall,
    StaffCommunicationPreference,
    StaffCommunicationPresence,
    StaffConversation,
    StaffConversationMessage,
    StaffConversationParticipant,
    StaffProfile,
)


logger = logging.getLogger(__name__)
User = get_user_model()


class CallConflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "The call cannot be started in the current state."


class StaffCommunicationPermission(BasePermission):
    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated or not user.is_active or not user.is_staff:
            return False
        return not StaffProfile.objects.filter(
            user=user,
            must_change_password=True,
        ).exists()


class StaffCommunicationAPIView(APIView):
    authentication_classes = (TokenAuthentication,)
    permission_classes = (StaffCommunicationPermission,)

    def require_member(self, user):
        if not user.is_active or not user.is_staff:
            raise PermissionDenied("An active staff login is required to use staff communications.")
        return user

    def require_feature(self, feature):
        config = get_communication_settings()
        if feature == "voice":
            enabled = voice_feature_enabled(config)
        else:
            enabled = config.messaging_enabled
        if not enabled:
            raise PermissionDenied(f"Staff {feature} is disabled in Settings.")


def _message_payload(message, viewer_id):
    return {
        "id": message.pk,
        "conversation_id": str(message.conversation_id),
        "sender_id": message.sender_id,
        "sender_name": (
            message.sender.finance_employee.name
            if hasattr(message.sender, "finance_employee")
            else message.sender.get_full_name() or message.sender.username
        ),
        "content": message.content,
        "created_at": message.created_at.isoformat(),
        "delivered_at": message.delivered_at.isoformat() if message.delivered_at else None,
        "read_at": message.read_at.isoformat() if message.read_at else None,
        "is_mine": message.sender_id == viewer_id,
    }


def _conversation_for_member(request, conversation_id):
    conversation = (
        StaffConversation.objects.filter(
            pk=conversation_id,
            participants__user=request.user,
        )
        .distinct()
        .first()
    )
    if not conversation:
        raise NotFound("Conversation not found.")
    return conversation


def _ensure_conversation(user_a, user_b):
    conversation = create_or_get_conversation(user_a, user_b)
    if not StaffConversationParticipant.objects.filter(
        conversation=conversation,
        user_id=user_a.pk,
    ).exists():
        StaffConversationParticipant.objects.get_or_create(
            conversation=conversation,
            user=user_a,
        )
    if not StaffConversationParticipant.objects.filter(
        conversation=conversation,
        user_id=user_b.pk,
    ).exists():
        StaffConversationParticipant.objects.get_or_create(
            conversation=conversation,
            user=user_b,
        )
    return conversation


class StaffCommunicationSettingsView(StaffCommunicationAPIView):
    def get(self, request):
        payload = communication_settings_payload()
        payload["can_manage"] = request.user.is_superuser
        return Response(payload)

    def patch(self, request):
        if not request.user.is_superuser:
            raise PermissionDenied("Only a superuser can change staff communication settings.")
        communication_settings = get_communication_settings()
        changed = []
        for field in ("messaging_enabled", "voice_enabled"):
            if field not in request.data:
                continue
            value = request.data[field]
            if not isinstance(value, bool):
                raise ValidationError({field: "Choose true or false."})
            setattr(communication_settings, field, value)
            changed.append(field)
        communication_settings.updated_by = request.user
        communication_settings.save(update_fields=tuple(changed + ["updated_by", "updated_at"]))
        payload = communication_settings_payload(communication_settings)
        payload["can_manage"] = True
        return Response(payload)


class StaffCommunicationLiveKitTest(StaffCommunicationAPIView):
    def post(self, request):
        if not request.user.is_superuser:
            raise PermissionDenied("Only a superuser can test LiveKit connectivity.")
        if not is_livekit_configured():
            return Response(
                {"connected": False, "detail": "LiveKit URL, API key, and API secret must be configured on the backend host."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        async def test_connection():
            async with livekit_api.LiveKitAPI(
                livekit_api_url(),
                settings.LIVEKIT_API_KEY,
                settings.LIVEKIT_API_SECRET,
            ) as client:
                await client.room.list_rooms(livekit_api.ListRoomsRequest())

        try:
            asyncio.run(test_connection())
        except (aiohttp.ClientError, asyncio.TimeoutError, livekit_api.TwirpError, ValueError):
            logger.exception("LiveKit connectivity test failed.")
            communication_settings = get_communication_settings()
            communication_settings.livekit_tested_at = timezone.now()
            communication_settings.livekit_test_succeeded = False
            communication_settings.save(
                update_fields=("livekit_tested_at", "livekit_test_succeeded", "updated_at")
            )
            return Response(
                {"connected": False, "detail": "LiveKit connection failed. Check the backend URL and credentials, then review server logs."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        communication_settings = get_communication_settings()
        communication_settings.livekit_tested_at = timezone.now()
        communication_settings.livekit_test_succeeded = True
        communication_settings.save(
            update_fields=("livekit_tested_at", "livekit_test_succeeded", "updated_at")
        )
        return Response({"connected": True, "detail": "LiveKit accepted an authenticated API request."})


class StaffCommunicationSocketTicketView(StaffCommunicationAPIView):
    def post(self, request):
        self.require_member(request.user)
        config = get_communication_settings()
        if not config.messaging_enabled and not (
            voice_feature_enabled(config)
        ):
            raise PermissionDenied("Staff communications are disabled in Settings.")
        ticket, expires_at = create_socket_ticket(request.user)
        return Response(
            {
                "ticket": ticket,
                "expires_at": expires_at.isoformat(),
                "path": "/ws/staff/communications/",
                "user_id": request.user.pk,
            }
        )


class StaffCommunicationDirectory(StaffCommunicationAPIView):
    def get(self, request):
        self.require_member(request.user)
        config = get_communication_settings()
        if not config.messaging_enabled and not (
            voice_feature_enabled(config)
        ):
            raise PermissionDenied("Staff communications are disabled in Settings.")
        query = request.query_params.get("q", "").strip()[:100]
        staff_users = User.objects.filter(
            is_active=True,
            is_staff=True,
        ).exclude(
            Q(pk=request.user.pk) | Q(staff_profile__must_change_password=True)
        ).select_related(
            "finance_employee",
            "finance_employee__department",
            "finance_employee__position",
            "communication_presence",
        )
        if query:
            staff_users = staff_users.filter(
                Q(first_name__icontains=query)
                | Q(last_name__icontains=query)
                | Q(username__icontains=query)
                | Q(email__icontains=query)
                | Q(finance_employee__name__icontains=query)
                | Q(finance_employee__department__name__icontains=query)
                | Q(finance_employee__position__name__icontains=query)
            )
        now = timezone.now()
        return Response(
            [
                user_display_payload(user, now=now)
                for user in staff_users.order_by("first_name", "last_name", "username")[:100]
            ]
        )


class StaffCommunicationConversations(StaffCommunicationAPIView):
    def get(self, request):
        self.require_member(request.user)
        self.require_feature("messaging")
        memberships = (
            StaffConversationParticipant.objects.filter(user=request.user)
            .select_related("conversation")
            .order_by("-conversation__updated_at")[:100]
        )
        results = []
        for membership in memberships:
            conversation = membership.conversation
            partner = (
                conversation.participants.exclude(user=request.user)
                .select_related(
                    "user",
                    "user__finance_employee",
                    "user__finance_employee__department",
                    "user__finance_employee__position",
                    "user__communication_presence",
                )
                .first()
            )
            if not partner:
                continue
            recent = conversation.messages.select_related(
                "sender",
                "sender__finance_employee",
            ).order_by("-created_at", "-id").first()
            unread = conversation.messages.filter(
                ~Q(sender=request.user),
            )
            if membership.last_read_at:
                unread = unread.filter(created_at__gt=membership.last_read_at)
            results.append(
                {
                    "id": str(conversation.pk),
                    "user": user_display_payload(partner.user),
                    "last_message": _message_payload(recent, request.user.pk) if recent else None,
                    "unread_count": unread.count(),
                    "updated_at": conversation.updated_at.isoformat(),
                }
            )
        return Response(results)

    def post(self, request):
        self.require_member(request.user)
        self.require_feature("messaging")
        try:
            user_id = int(request.data.get("user_id"))
        except (TypeError, ValueError):
            raise ValidationError({"user_id": "Choose a valid staff member."})
        if user_id == request.user.pk:
            raise ValidationError({"user_id": "You cannot start a conversation with yourself."})
        other_user = active_staff_user(user_id)
        if not other_user:
            raise NotFound("Active employee login not found.")
        conversation = _ensure_conversation(request.user, other_user)
        partner = user_display_payload(other_user)
        return Response(
            {
                "id": str(conversation.pk),
                "user": partner,
                "last_message": None,
                "unread_count": 0,
                "updated_at": conversation.updated_at.isoformat(),
            },
            status=status.HTTP_200_OK,
        )


class StaffCommunicationMessages(StaffCommunicationAPIView):
    def get(self, request, conversation_id):
        self.require_member(request.user)
        self.require_feature("messaging")
        conversation = _conversation_for_member(request, conversation_id)
        try:
            limit = int(request.query_params.get("limit", 50))
            before_id = request.query_params.get("before")
            before_id = int(before_id) if before_id else None
        except (TypeError, ValueError):
            raise ValidationError({"pagination": "Use numeric limit and before values."})
        if limit < 1 or limit > 100:
            raise ValidationError({"limit": "Choose a page size from 1 to 100."})
        messages = StaffConversationMessage.objects.filter(conversation=conversation)
        if before_id:
            messages = messages.filter(pk__lt=before_id)
        rows = list(
            messages.select_related("sender", "sender__finance_employee")
            .order_by("-created_at", "-id")[: limit + 1]
        )
        has_more = len(rows) > limit
        rows = list(reversed(rows[:limit]))
        return Response(
            {
                "messages": [_message_payload(row, request.user.pk) for row in rows],
                "has_more": has_more,
                "next_before": rows[0].pk if has_more and rows else None,
            }
        )

    def post(self, request, conversation_id):
        self.require_member(request.user)
        self.require_feature("messaging")
        conversation = _conversation_for_member(request, conversation_id)
        content = request.data.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValidationError({"content": "Message text is required."})
        content = content.strip()
        if len(content) > 4000:
            raise ValidationError({"content": "Messages must be 4,000 characters or fewer."})
        message = StaffConversationMessage.objects.create(
            conversation=conversation,
            sender=request.user,
            content=content,
        )
        conversation.updated_at = message.created_at
        conversation.save(update_fields=("updated_at",))
        recipient_id = (
            conversation.participants.exclude(user=request.user)
            .values_list("user_id", flat=True)
            .first()
        )
        if recipient_id is None:
            raise NotFound("Conversation recipient not found.")
        payload = {
            "type": "message.created",
            "recipient_id": recipient_id,
            "message": _message_payload(message, request.user.pk),
        }
        publish_user_event(request.user.pk, payload)
        publish_user_event(
            recipient_id,
            {
                **payload,
                "message": _message_payload(message, recipient_id),
            },
        )
        return Response(payload["message"], status=status.HTTP_201_CREATED)


class StaffCommunicationRead(StaffCommunicationAPIView):
    def post(self, request, conversation_id):
        self.require_member(request.user)
        self.require_feature("messaging")
        conversation = _conversation_for_member(request, conversation_id)
        now = timezone.now()
        participant = StaffConversationParticipant.objects.get(
            conversation=conversation,
            user=request.user,
        )
        participant.last_read_at = now
        participant.save(update_fields=("last_read_at",))
        conversation.messages.filter(
            read_at__isnull=True,
        ).exclude(sender=request.user).update(read_at=now)
        partner_id = (
            conversation.participants.exclude(user=request.user)
            .values_list("user_id", flat=True)
            .first()
        )
        if partner_id:
            publish_user_event(
                partner_id,
                {
                    "type": "message.read",
                    "conversation_id": str(conversation.pk),
                    "reader_id": request.user.pk,
                    "read_at": now.isoformat(),
                },
            )
        return Response({"read_at": now.isoformat()})


class StaffCommunicationUnread(StaffCommunicationAPIView):
    def get(self, request):
        self.require_member(request.user)
        total = 0
        for membership in StaffConversationParticipant.objects.filter(user=request.user):
            unread = membership.conversation.messages.exclude(sender=request.user)
            if membership.last_read_at:
                unread = unread.filter(created_at__gt=membership.last_read_at)
            total += unread.count()
        return Response({"unread_count": total})


class StaffCommunicationPresenceView(StaffCommunicationAPIView):
    def get(self, request):
        self.require_member(request.user)
        presence, _ = StaffCommunicationPresence.objects.get_or_create(user=request.user)
        return Response(
            {
                "status": presence.status,
                "last_seen_at": presence.last_seen_at.isoformat(),
            }
        )

    def patch(self, request):
        self.require_member(request.user)
        presence, _ = StaffCommunicationPresence.objects.get_or_create(user=request.user)
        value = request.data.get("status")
        if value not in StaffCommunicationPresence.Status.values:
            raise ValidationError({"status": "Choose available, away, busy, or do_not_disturb."})
        presence.status = value
        presence.last_seen_at = timezone.now()
        presence.save(update_fields=("status", "last_seen_at"))
        publish_presence_event(request.user.pk, value)
        return Response({"status": presence.status, "last_seen_at": presence.last_seen_at.isoformat()})


class StaffCommunicationPreferencesView(StaffCommunicationAPIView):
    def get(self, request):
        self.require_member(request.user)
        preference, _ = StaffCommunicationPreference.objects.get_or_create(user=request.user)
        return Response(
            {
                "notify_messages": preference.notify_messages,
                "notify_calls": preference.notify_calls,
            }
        )

    def patch(self, request):
        self.require_member(request.user)
        preference, _ = StaffCommunicationPreference.objects.get_or_create(user=request.user)
        changed = []
        for field in ("notify_messages", "notify_calls"):
            if field not in request.data:
                continue
            value = request.data[field]
            if not isinstance(value, bool):
                raise ValidationError({field: "Choose true or false."})
            setattr(preference, field, value)
            changed.append(field)
        if changed:
            preference.save(update_fields=tuple(changed + ["updated_at"]))
        return Response(
            {
                "notify_messages": preference.notify_messages,
                "notify_calls": preference.notify_calls,
            }
        )


class StaffCommunicationCalls(StaffCommunicationAPIView):
    def get(self, request):
        self.require_member(request.user)
        expire_ringing_calls(request.user)
        calls = (
            StaffCommunicationCall.objects.filter(
                Q(caller=request.user) | Q(recipient=request.user)
            )
            .select_related(
                "caller",
                "caller__finance_employee",
                "caller__finance_employee__department",
                "caller__communication_presence",
                "recipient",
                "recipient__finance_employee",
                "recipient__finance_employee__department",
                "recipient__communication_presence",
                "conversation",
            )
            .order_by("-created_at")[:50]
        )
        return Response([call_payload(call, for_user=request.user) for call in calls])

    def post(self, request):
        self.require_member(request.user)
        self.require_feature("voice")
        try:
            recipient_id = int(request.data.get("user_id"))
        except (TypeError, ValueError):
            raise ValidationError({"user_id": "Choose a valid staff member."})
        if recipient_id == request.user.pk:
            raise ValidationError({"user_id": "You cannot call yourself."})
        recipient = active_staff_user(recipient_id)
        if not recipient:
            raise NotFound("Active employee login not found.")
        expire_ringing_calls(request.user)
        expire_ringing_calls(recipient)
        for user in (request.user, recipient):
            presence = getattr(user, "communication_presence", None)
            if presence and presence.status in (
                StaffCommunicationPresence.Status.BUSY,
                StaffCommunicationPresence.Status.DO_NOT_DISTURB,
            ):
                raise CallConflict(f"{user.get_full_name() or user.username} is unavailable.")

        with transaction.atomic():
            list(
                User.objects.select_for_update()
                .filter(pk__in=(request.user.pk, recipient.pk))
                .order_by("pk")
            )
            active_call = StaffCommunicationCall.objects.filter(
                Q(caller_id__in=(request.user.pk, recipient.pk))
                | Q(recipient_id__in=(request.user.pk, recipient.pk)),
                status__in=ACTIVE_CALL_STATUSES,
            ).first()
            if active_call:
                raise CallConflict("One of these staff members is already on a call.")
            conversation = _ensure_conversation(request.user, recipient)
            call = StaffCommunicationCall.objects.create(
                caller=request.user,
                recipient=recipient,
                conversation=conversation,
                room_name=f"kalitusi-{uuid4().hex}",
            )
            record_call_event(call, "ringing", actor=request.user)
            payload = {
                "type": "call.invited",
                "call": call_payload(call, for_user=recipient),
            }
            publish_user_event(recipient.pk, payload)
            publish_user_event(
                request.user.pk,
                {"type": "call.updated", "call": call_payload(call, for_user=request.user)},
            )
        return Response(call_payload(call, for_user=request.user), status=status.HTTP_201_CREATED)


class StaffCommunicationCallAction(StaffCommunicationAPIView):
    def post(self, request, call_id):
        self.require_member(request.user)
        action = request.data.get("action")
        if action not in ("accept", "decline", "cancel", "end", "fail"):
            raise ValidationError({"action": "Choose accept, decline, cancel, end, or fail."})
        now = timezone.now()
        with transaction.atomic():
            call = get_object_or_404(
                StaffCommunicationCall.objects.select_for_update().select_related(
                    "caller",
                    "caller__finance_employee",
                    "caller__communication_presence",
                    "recipient",
                    "recipient__finance_employee",
                    "recipient__communication_presence",
                    "conversation",
                ),
                pk=call_id,
            )
            if request.user.pk not in (call.caller_id, call.recipient_id):
                raise NotFound("Call not found.")
            if action == "accept":
                self.require_feature("voice")
                if request.user.pk != call.recipient_id:
                    raise PermissionDenied("Only the recipient can accept this call.")
                presence = getattr(request.user, "communication_presence", None)
                if presence and presence.status in (
                    StaffCommunicationPresence.Status.BUSY,
                    StaffCommunicationPresence.Status.DO_NOT_DISTURB,
                ):
                    raise CallConflict("Your presence status does not allow accepting calls.")
                if call.status == StaffCommunicationCall.Status.RINGING and call.created_at < now - CALL_RING_TTL:
                    call.status = StaffCommunicationCall.Status.MISSED
                    call.ended_at = now
                    call.end_reason = "ring_timeout"
                    call.save(update_fields=("status", "ended_at", "end_reason"))
                    record_call_event(call, "missed", actor=request.user, details={"reason": "ring_timeout"})
                    publish_call_event(call)
                    return Response({"detail": "This call has expired."}, status=status.HTTP_409_CONFLICT)
                if call.status != StaffCommunicationCall.Status.RINGING:
                    raise ValidationError({"detail": "This call is no longer ringing."})
                call.status = StaffCommunicationCall.Status.ACCEPTED
                call.accepted_at = now
                event = "accepted"
            elif action == "decline":
                if request.user.pk != call.recipient_id:
                    raise PermissionDenied("Only the recipient can decline this call.")
                if call.status != StaffCommunicationCall.Status.RINGING:
                    raise ValidationError({"detail": "This call is no longer ringing."})
                call.status = StaffCommunicationCall.Status.DECLINED
                call.ended_at = now
                call.end_reason = "declined"
                event = "declined"
            elif action == "cancel":
                if request.user.pk != call.caller_id:
                    raise PermissionDenied("Only the caller can cancel this ringing call.")
                if call.status != StaffCommunicationCall.Status.RINGING:
                    raise ValidationError({"detail": "This call is no longer ringing."})
                call.status = StaffCommunicationCall.Status.CANCELLED
                call.ended_at = now
                call.end_reason = "cancelled"
                event = "cancelled"
            else:
                if call.status != StaffCommunicationCall.Status.ACCEPTED:
                    raise ValidationError({"detail": "This call is not active."})
                call.status = StaffCommunicationCall.Status.ENDED if action == "end" else StaffCommunicationCall.Status.FAILED
                call.ended_at = now
                call.end_reason = "ended" if action == "end" else "connection_failed"
                event = call.status
            call.save(update_fields=("status", "accepted_at", "ended_at", "end_reason"))
            record_call_event(call, event, actor=request.user)
            publish_call_event(call)
        return Response(call_payload(call, for_user=request.user))


class StaffCommunicationCallToken(StaffCommunicationAPIView):
    def get(self, request, call_id):
        self.require_member(request.user)
        self.require_feature("voice")
        call = get_object_or_404(
            StaffCommunicationCall.objects.select_related("caller", "recipient"),
            pk=call_id,
            status=StaffCommunicationCall.Status.ACCEPTED,
        )
        if request.user.pk not in (call.caller_id, call.recipient_id):
            raise NotFound("Call not found.")
        participant = call.caller if call.caller_id == request.user.pk else call.recipient
        token = (
            livekit_api.AccessToken(settings.LIVEKIT_API_KEY, settings.LIVEKIT_API_SECRET)
            .with_identity(str(participant.pk))
            .with_name(participant.get_full_name() or participant.username)
            .with_ttl(timedelta(minutes=30))
            .with_grants(
                livekit_api.VideoGrants(
                    room_join=True,
                    room=call.room_name,
                    can_publish=True,
                    can_subscribe=True,
                )
            )
        )
        return Response({"url": settings.LIVEKIT_URL, "token": token.to_jwt()})
