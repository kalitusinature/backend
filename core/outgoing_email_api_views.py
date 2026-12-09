import json

from django.db import transaction
from django.db.models import Q
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils.dateparse import parse_date
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import (
    OutgoingEmail,
    OutgoingEmailAttachment,
    OutgoingEmailDraft,
)
from .outgoing_email_service import (
    MAX_ATTACHMENT_COUNT,
    MAX_TOTAL_ATTACHMENT_SIZE,
    _payload_hash,
    create_outgoing_email,
    existing_idempotent_email,
    retry_outgoing_email,
    send_outgoing_email,
    validate_email_fields,
    validate_idempotency_key,
    _validated_attachments,
)
from .staff_api_views import StaffApiMixin


class OutgoingEmailPagination(PageNumberPagination):
    page_size = 25
    page_size_query_param = "page_size"
    max_page_size = 100


def _request_values(data):
    values = {}
    for key in ("to", "cc", "bcc", "subject", "body_html", "body_text"):
        if key not in data:
            continue
        value = data.get(key)
        if hasattr(data, "getlist"):
            multiple = data.getlist(key)
            if len(multiple) > 1 and key in {"to", "cc", "bcc"}:
                value = multiple
        values[key] = value
    return values


def _uploaded_files(request):
    if not hasattr(request.FILES, "getlist"):
        return []
    return _validated_attachments(request.FILES.getlist("attachments"))


def _attachment_ids(value):
    if value in (None, ""):
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValidationError(
                {"remove_attachment_ids": "Must be a JSON array of attachment IDs."}
            ) from exc
    if not isinstance(value, (list, tuple)):
        raise ValidationError(
            {"remove_attachment_ids": "Must be a JSON array of attachment IDs."}
        )
    try:
        ids = [int(item) for item in value]
    except (TypeError, ValueError) as exc:
        raise ValidationError(
            {"remove_attachment_ids": "Attachment IDs must be positive integers."}
        ) from exc
    if any(item <= 0 for item in ids) or len(ids) != len(set(ids)):
        raise ValidationError(
            {"remove_attachment_ids": "Attachment IDs must be unique positive integers."}
        )
    return ids


def _actor_data(user):
    if user is None:
        return None
    return {
        "id": user.pk,
        "username": user.get_username(),
        "name": user.get_full_name() or user.get_username(),
    }


def _attachment_data(attachment, *, draft=False):
    if draft:
        path = "staff_api_outgoing_email_draft_attachment_download"
        kwargs = {"pk": attachment.draft_id, "attachment_id": attachment.pk}
    else:
        path = "staff_api_outgoing_email_attachment_download"
        kwargs = {"pk": attachment.email_id, "attachment_id": attachment.pk}
    return {
        "id": attachment.pk,
        "file_name": attachment.file_name,
        "content_type": attachment.content_type,
        "size_bytes": attachment.size_bytes,
        "download_url": reverse(path, kwargs=kwargs),
    }


def _email_data(email):
    attachments = email.attachments.all()
    attempts = email.attempts.select_related("initiated_by").all()
    return {
        "id": email.pk,
        "status": email.status,
        "to": email.to,
        "cc": email.cc,
        "bcc": email.bcc,
        "from_email": email.from_email,
        "subject": email.subject,
        "body_html": email.body_html,
        "body_text": email.body_text,
        "sent_at": email.sent_at,
        "created_at": email.created_at,
        "updated_at": email.updated_at,
        "attempt_count": email.attempt_count,
        "last_error": email.last_error,
        "created_by": _actor_data(email.created_by),
        "last_attempt_by": _actor_data(email.last_attempt_by),
        "attempts": [
            {
                "id": attempt.pk,
                "status": attempt.status,
                "initiated_by": _actor_data(attempt.initiated_by),
                "started_at": attempt.started_at,
                "completed_at": attempt.completed_at,
                "error": attempt.error,
            }
            for attempt in attempts
        ],
        "attachments": [
            _attachment_data(attachment) for attachment in attachments
        ],
    }


def _draft_data(draft):
    return {
        "id": draft.pk,
        "status": draft.status,
        "to": draft.to,
        "cc": draft.cc,
        "bcc": draft.bcc,
        "subject": draft.subject,
        "body_html": draft.body_html,
        "body_text": draft.body_text,
        "created_at": draft.created_at,
        "updated_at": draft.updated_at,
        "created_by": _actor_data(draft.created_by),
        "updated_by": _actor_data(draft.updated_by),
        "sent_email_id": draft.sent_email_id,
        "attachments": [
            _attachment_data(attachment, draft=True)
            for attachment in draft.attachments.all()
        ],
    }


def _paginate(request, queryset, serializer):
    paginator = OutgoingEmailPagination()
    page = paginator.paginate_queryset(queryset, request)
    return paginator.get_paginated_response([serializer(item) for item in page])


def _email_filters(request, queryset):
    search = request.query_params.get("q", "").strip()
    if len(search) > 200:
        raise ValidationError({"q": "Must not exceed 200 characters."})
    if search:
        queryset = queryset.filter(
            Q(subject__icontains=search)
            | Q(body_text__icontains=search)
            | Q(body_html__icontains=search)
            | Q(recipient_search__icontains=search)
        )
    status_filter = request.query_params.get("status", "").strip()
    if status_filter:
        if status_filter not in OutgoingEmail.Status.values:
            raise ValidationError({"status": "Unknown email status."})
        queryset = queryset.filter(status=status_filter)
    for parameter, lookup in (
        ("sent_after", "sent_at__date__gte"),
        ("sent_before", "sent_at__date__lte"),
    ):
        value = request.query_params.get(parameter, "").strip()
        if value:
            parsed = parse_date(value)
            if parsed is None:
                raise ValidationError({parameter: "Use YYYY-MM-DD format."})
            queryset = queryset.filter(**{lookup: parsed})
    return queryset


class StaffOutgoingEmailListCreate(StaffApiMixin, APIView):
    def get(self, request):
        queryset = OutgoingEmail.objects.select_related(
            "created_by", "last_attempt_by"
        ).prefetch_related("attachments", "attempts__initiated_by")
        queryset = _email_filters(request, queryset)
        return _paginate(request, queryset, _email_data)

    def post(self, request):
        fields = validate_email_fields(_request_values(request.data), require_complete=True)
        attachments = _uploaded_files(request)
        key = validate_idempotency_key(request.headers.get("Idempotency-Key", ""))
        email, attempt, created = create_outgoing_email(
            request.user, fields, attachments, key
        )
        if not created:
            return Response(_email_data(email), status=status.HTTP_200_OK)
        send_outgoing_email(email, attempt)
        email.refresh_from_db()
        return Response(_email_data(email), status=status.HTTP_201_CREATED)


class StaffOutgoingEmailDetail(StaffApiMixin, APIView):
    def get(self, request, pk):
        email = get_object_or_404(
            OutgoingEmail.objects.select_related(
                "created_by", "last_attempt_by"
            ).prefetch_related("attachments", "attempts__initiated_by"),
            pk=pk,
        )
        return Response(_email_data(email))


class StaffOutgoingEmailRetry(StaffApiMixin, APIView):
    def post(self, request, pk):
        email = get_object_or_404(OutgoingEmail, pk=pk)
        updated, retried = retry_outgoing_email(email, request.user)
        if not retried:
            return Response(
                {"detail": "Only failed emails can be retried."},
                status=status.HTTP_409_CONFLICT,
            )
        updated = OutgoingEmail.objects.select_related(
            "created_by", "last_attempt_by"
        ).prefetch_related("attachments", "attempts__initiated_by").get(pk=updated.pk)
        return Response(_email_data(updated))


class StaffOutgoingEmailAttachmentDownload(StaffApiMixin, APIView):
    def get(self, request, pk, attachment_id):
        attachment = get_object_or_404(
            OutgoingEmailAttachment.objects.filter(email_id=pk).select_related("email"),
            pk=attachment_id,
        )
        return _attachment_response(attachment)


def _attachment_response(attachment):
    response = FileResponse(
        iter([bytes(attachment.content)]),
        as_attachment=True,
        filename=attachment.file_name,
        content_type=attachment.content_type,
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response


class StaffOutgoingEmailDraftListCreate(StaffApiMixin, APIView):
    def get(self, request):
        queryset = OutgoingEmailDraft.objects.filter(
            created_by=request.user, status=OutgoingEmailDraft.Status.DRAFT
        ).select_related("created_by", "updated_by").prefetch_related("attachments")
        search = request.query_params.get("q", "").strip()
        if len(search) > 200:
            raise ValidationError({"q": "Must not exceed 200 characters."})
        if search:
            queryset = queryset.filter(
                Q(subject__icontains=search)
                | Q(body_text__icontains=search)
                | Q(body_html__icontains=search)
            )
        return _paginate(request, queryset, _draft_data)

    def post(self, request):
        fields = validate_email_fields(_request_values(request.data), require_complete=False)
        attachments = _uploaded_files(request)
        with transaction.atomic():
            draft = OutgoingEmailDraft.objects.create(
                created_by=request.user,
                updated_by=request.user,
                **fields,
            )
            for attachment in attachments:
                OutgoingEmailAttachment.objects.create(draft=draft, **attachment)
        draft = OutgoingEmailDraft.objects.select_related(
            "created_by", "updated_by"
        ).prefetch_related("attachments").get(pk=draft.pk)
        return Response(_draft_data(draft), status=status.HTTP_201_CREATED)


class StaffOutgoingEmailDraftDetail(StaffApiMixin, APIView):
    def _get_draft(self, request, pk, *, lock=False):
        queryset = OutgoingEmailDraft.objects.filter(
            pk=pk, created_by=request.user
        )
        if lock:
            queryset = queryset.select_for_update()
        else:
            queryset = queryset.select_related("created_by", "updated_by")
        return get_object_or_404(queryset)

    def get(self, request, pk):
        draft = self._get_draft(request, pk)
        return Response(_draft_data(draft))

    def patch(self, request, pk):
        return self._update(request, pk)

    def put(self, request, pk):
        return self._update(request, pk)

    def _update(self, request, pk):
        uploaded = _uploaded_files(request)
        with transaction.atomic():
            draft = self._get_draft(request, pk, lock=True)
            if draft.status != OutgoingEmailDraft.Status.DRAFT:
                return Response(
                    {"detail": "A sent draft cannot be changed."},
                    status=status.HTTP_409_CONFLICT,
                )
            values = {
                "to": draft.to,
                "cc": draft.cc,
                "bcc": draft.bcc,
                "subject": draft.subject,
                "body_html": draft.body_html,
                "body_text": draft.body_text,
            }
            values.update(_request_values(request.data))
            fields = validate_email_fields(values, require_complete=False)
            for field in ("to", "cc", "bcc", "subject", "body_html", "body_text"):
                if field in request.data:
                    setattr(draft, field, fields[field])
            draft.updated_by = request.user
            draft.save()
            remove_attachment_ids = _attachment_ids(
                request.data.get("remove_attachment_ids")
            )
            if remove_attachment_ids:
                draft.attachments.filter(pk__in=remove_attachment_ids).delete()
            if request.data.get("clear_attachments") in (True, "true", "1", 1):
                draft.attachments.all().delete()
            for attachment in uploaded:
                OutgoingEmailAttachment.objects.create(draft=draft, **attachment)
        draft = OutgoingEmailDraft.objects.select_related(
            "created_by", "updated_by"
        ).prefetch_related("attachments").get(pk=draft.pk)
        return Response(_draft_data(draft))

    def delete(self, request, pk):
        with transaction.atomic():
            draft = self._get_draft(request, pk, lock=True)
            if draft.status != OutgoingEmailDraft.Status.DRAFT:
                return Response(
                    {"detail": "A sent draft cannot be deleted."},
                    status=status.HTTP_409_CONFLICT,
                )
            draft.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class StaffOutgoingEmailDraftSend(StaffApiMixin, APIView):
    def post(self, request, pk):
        key = validate_idempotency_key(request.headers.get("Idempotency-Key", ""))
        with transaction.atomic():
            draft = get_object_or_404(
                OutgoingEmailDraft.objects.select_for_update()
                .filter(pk=pk, created_by=request.user)
                .prefetch_related("attachments"),
                pk=pk,
            )
            if draft.status == OutgoingEmailDraft.Status.SENT:
                email = draft.sent_email
                if email.idempotency_key != key:
                    return Response(
                        {"detail": "This draft has already been sent."},
                        status=status.HTTP_409_CONFLICT,
                    )
                return Response(_email_data(email), status=status.HTTP_200_OK)
            values = {
                "to": draft.to,
                "cc": draft.cc,
                "bcc": draft.bcc,
                "subject": draft.subject,
                "body_html": draft.body_html,
                "body_text": draft.body_text,
            }
            values.update(_request_values(request.data))
            fields = validate_email_fields(values, require_complete=True)
            for field in ("to", "cc", "bcc", "subject", "body_html", "body_text"):
                if field in request.data:
                    setattr(draft, field, fields[field])
            draft.updated_by = request.user
            draft.save()
            remove_attachment_ids = _attachment_ids(
                request.data.get("remove_attachment_ids")
            )
            if remove_attachment_ids:
                draft.attachments.filter(pk__in=remove_attachment_ids).delete()
            for attachment in _uploaded_files(request):
                OutgoingEmailAttachment.objects.create(draft=draft, **attachment)
            draft_attachments = list(draft.attachments.all())
            if len(draft_attachments) > MAX_ATTACHMENT_COUNT or sum(
                item.size_bytes for item in draft_attachments
            ) > MAX_TOTAL_ATTACHMENT_SIZE:
                raise ValidationError({"attachments": "Draft attachments exceed limits."})
            attachments = [
                {
                    "file_name": item.file_name,
                    "content_type": item.content_type,
                    "size_bytes": item.size_bytes,
                    "content": bytes(item.content),
                }
                for item in draft_attachments
            ]
            payload_hash = _payload_hash(fields, attachments)
            email = existing_idempotent_email(request.user, key, payload_hash)
            if email is not None:
                draft.status = OutgoingEmailDraft.Status.SENT
                draft.sent_email = email
                draft.updated_by = request.user
                draft.save(
                    update_fields=("status", "sent_email", "updated_by", "updated_at")
                )
                draft.attachments.all().delete()
                return Response(
                    _email_data(email), status=status.HTTP_200_OK
                )
            email, attempt, created = create_outgoing_email(
                request.user, fields, attachments, key, draft=draft
            )
        if not created:
            return Response(_email_data(email), status=status.HTTP_200_OK)
        send_outgoing_email(email, attempt)
        email.refresh_from_db()
        return Response(_email_data(email), status=status.HTTP_201_CREATED)


class StaffOutgoingEmailSend(StaffOutgoingEmailListCreate):
    def post(self, request):
        draft_id = request.data.get("draft_id")
        remove_attachment_ids = request.data.get("remove_attachment_ids")
        if draft_id in (None, ""):
            if remove_attachment_ids not in (None, ""):
                raise ValidationError(
                    {"remove_attachment_ids": "Requires a draft_id."}
                )
            return super().post(request)
        try:
            draft_id = int(draft_id)
        except (TypeError, ValueError) as exc:
            raise ValidationError({"draft_id": "Must be a positive integer."}) from exc
        if draft_id < 1:
            raise ValidationError({"draft_id": "Must be a positive integer."})
        return StaffOutgoingEmailDraftSend().post(request, pk=draft_id)


class StaffOutgoingEmailDraftAttachmentDownload(StaffApiMixin, APIView):
    def get(self, request, pk, attachment_id):
        attachment = get_object_or_404(
            OutgoingEmailAttachment.objects.filter(
                draft__pk=pk, draft__created_by=request.user
            ),
            pk=attachment_id,
        )
        return _attachment_response(attachment)
