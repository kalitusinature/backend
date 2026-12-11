from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Count, Prefetch, Q
from django.utils import timezone
from rest_framework import status
from rest_framework.authentication import TokenAuthentication
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import BasePermission
from rest_framework.response import Response
from rest_framework.views import APIView

from .communication_services import (
    active_staff_user,
    communication_settings_payload,
    create_or_get_conversation,
    create_socket_ticket,
    get_communication_settings,
    publish_presence_event,
    publish_user_event,
    user_display_payload,
)
from .models import (
    StaffCommunicationPreference,
    StaffCommunicationPresence,
    StaffConversation,
    StaffConversationMessage,
    StaffConversationParticipant,
    StaffProfile,
)
from .page_access import page_access_for_request, user_has_page_access

User = get_user_model()


class StaffCommunicationPermission(BasePermission):
    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated or not user.is_active or not user.is_staff:
            return False
        password_check_satisfied = not StaffProfile.objects.filter(
            user=user,
            must_change_password=True,
        ).exists()
        pages = page_access_for_request(request)
        return password_check_satisfied and (
            pages is None or user_has_page_access(user, pages)
        )


class StaffCommunicationAPIView(APIView):
    authentication_classes = (TokenAuthentication,)
    permission_classes = (StaffCommunicationPermission,)

    def require_member(self, user):
        if not user.is_active or not user.is_staff:
            raise PermissionDenied("An active staff login is required to use staff communications.")
        return user

    def require_messaging_enabled(self):
        if not get_communication_settings().messaging_enabled:
            raise PermissionDenied("Staff messaging is disabled in Settings.")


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
        for field in ("messaging_enabled",):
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


class StaffCommunicationSocketTicketView(StaffCommunicationAPIView):
    def post(self, request):
        self.require_member(request.user)
        self.require_messaging_enabled()
        ticket, expires_at = create_socket_ticket(request.user)
        return Response(
            {
                "ticket": ticket,
                "expires_at": expires_at.isoformat(),
                "path": "/ws/staff/communications/",
            }
        )


class StaffCommunicationDirectory(StaffCommunicationAPIView):
    def get(self, request):
        self.require_member(request.user)
        self.require_messaging_enabled()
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
        self.require_messaging_enabled()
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
        self.require_messaging_enabled()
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


class StaffCommunicationAdminConversations(StaffCommunicationAPIView):
    def get(self, request):
        if not request.user.is_superuser:
            raise PermissionDenied("Only a superuser can manage staff conversations.")
        participants = StaffConversationParticipant.objects.select_related(
            "user",
            "user__finance_employee",
            "user__finance_employee__department",
            "user__finance_employee__position",
            "user__communication_presence",
        )
        conversations = (
            StaffConversation.objects.annotate(message_count=Count("messages"))
            .filter(message_count__gt=0)
            .prefetch_related(Prefetch("participants", queryset=participants))
            .order_by("-updated_at", "-id")
        )
        now = timezone.now()
        return Response([
            {
                "id": str(conversation.pk),
                "participants": [
                    user_display_payload(participant.user, now=now)
                    for participant in conversation.participants.all()
                ],
                "message_count": conversation.message_count,
                "updated_at": conversation.updated_at.isoformat(),
            }
            for conversation in conversations
        ])


class StaffCommunicationAdminConversationDetail(StaffCommunicationAPIView):
    @transaction.atomic
    def delete(self, request, conversation_id):
        if not request.user.is_superuser:
            raise PermissionDenied("Only a superuser can delete staff conversations.")
        conversation = (
            StaffConversation.objects.select_for_update()
            .filter(pk=conversation_id)
            .first()
        )
        if not conversation:
            raise NotFound("Conversation not found.")

        participant_ids = list(
            conversation.participants.values_list("user_id", flat=True)
        )
        conversation.messages.all().delete()
        conversation.participants.all().delete()
        if not conversation.calls.exists():
            conversation.delete()

        event = {
            "type": "conversation.deleted",
            "conversation_id": str(conversation_id),
        }
        for participant_id in participant_ids:
            publish_user_event(participant_id, event)
        return Response(status=status.HTTP_204_NO_CONTENT)


class StaffCommunicationMessages(StaffCommunicationAPIView):
    def get(self, request, conversation_id):
        self.require_member(request.user)
        self.require_messaging_enabled()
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
        self.require_messaging_enabled()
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
        self.require_messaging_enabled()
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
            }
        )

    def patch(self, request):
        self.require_member(request.user)
        preference, _ = StaffCommunicationPreference.objects.get_or_create(user=request.user)
        changed = []
        for field in ("notify_messages",):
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
            }
        )
