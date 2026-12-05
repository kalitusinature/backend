import json
import logging
from functools import partial
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from pywebpush import WebPushException, webpush

from .models import (
    StaffNotification,
    StaffNotificationPreference,
    StaffPushSubscription,
)

logger = logging.getLogger(__name__)


PAGE_CATEGORIES = {
    "orders": ("orders",),
    "reservations": ("reservations", "pos"),
    "products": ("products", "purchases"),
    "purchases": ("purchases",),
    "tasks": ("tasks",),
    "employee-self-service": ("employee-self-service",),
    "staff": ("staff", "staff-requests"),
}
PAGE_CATEGORY = {
    "orders": StaffNotification.Category.ORDERS,
    "reservations": StaffNotification.Category.RESERVATIONS,
    "products": StaffNotification.Category.INVENTORY,
    "purchases": StaffNotification.Category.INVENTORY,
    "tasks": StaffNotification.Category.STAFF,
    "employee-self-service": StaffNotification.Category.STAFF,
    "staff": StaffNotification.Category.APPROVALS,
}


def users_with_page_access(pages):
    user_model = get_user_model()
    return (
        user_model._default_manager.filter(is_active=True, is_staff=True)
        .filter(
            Q(is_superuser=True)
            | Q(groups__page_access_grants__page_id__in=pages)
        )
        .exclude(staff_profile__must_change_password=True)
        .distinct()
    )


def notify_users(
    user_ids,
    title,
    body,
    tag,
    page,
    reservation_reference=None,
    task_id=None,
    *,
    category=None,
    priority=StaffNotification.Priority.NORMAL,
    event_key="",
    related_type="",
    related_id="",
    action_url="",
    target_reference="",
):
    recipient_ids = set(user_ids)
    if not recipient_ids:
        return
    category = category or PAGE_CATEGORY.get(page, StaffNotification.Category.SYSTEM)
    transaction.on_commit(
        partial(
            _persist_and_deliver,
            recipient_ids=recipient_ids,
            title=title[:180],
            body=body[:1200],
            tag=tag[:120],
            page=page[:40],
            category=category,
            priority=priority,
            event_key=event_key[:220],
            related_type=related_type[:48],
            related_id=str(related_id)[:80],
            action_url=action_url[:500],
            target_reference=(
                target_reference or reservation_reference or ""
            )[:120],
            task_id=task_id,
        ),
        robust=True,
    )


def _persist_and_deliver(
    *,
    recipient_ids,
    title,
    body,
    tag,
    page,
    category,
    priority,
    event_key,
    related_type,
    related_id,
    action_url,
    target_reference,
    task_id,
):
    user_model = get_user_model()
    users = user_model._default_manager.filter(
        pk__in=recipient_ids,
        is_active=True,
        is_staff=True,
    ).exclude(staff_profile__must_change_password=True)
    preferences = {
        preference.user_id: preference
        for preference in StaffNotificationPreference.objects.filter(
            user_id__in=users.values_list("pk", flat=True)
        )
    }

    for user in users.iterator():
        preference = preferences.get(user.pk)
        allowed_categories = (
            preference.enabled_categories
            if preference and preference.enabled_categories is not None
            else None
        )
        if allowed_categories is not None and category not in allowed_categories:
            continue
        unique_event_key = event_key or ""
        if not unique_event_key:
            unique_event_key = f"event-{uuid4().hex}"
        notification, created = StaffNotification.objects.get_or_create(
            recipient=user,
            event_key=unique_event_key,
            defaults={
                "category": category,
                "priority": priority,
                "title": title,
                "message": body,
                "related_type": related_type,
                "related_id": related_id,
                "action_url": action_url,
                "page": page,
                "target_reference": target_reference,
                "tag": tag,
            },
        )
        if created and preference and not preference.push_enabled:
            continue
        if created:
            _send_push(
                notification,
                task_id=task_id,
            )


def _send_push(notification, *, task_id=None):
    subscriptions = StaffPushSubscription.objects.filter(
        user=notification.recipient,
        user__is_active=True,
    )
    if not subscriptions.exists():
        return
    if not all(
        (
            settings.VAPID_PUBLIC_KEY,
            settings.VAPID_PRIVATE_KEY,
            settings.VAPID_SUBJECT,
        )
    ):
        logger.warning("Web Push is not configured; no staff push was sent.")
        return
    payload_data = {
        "title": notification.title,
        "body": notification.message,
        "tag": notification.tag or str(notification.pk),
        "page": notification.page,
        "url": notification.action_url or "/",
    }
    if notification.target_reference and notification.page == "reservations":
        payload_data["reservation_reference"] = notification.target_reference
    if task_id is not None:
        payload_data["task_id"] = task_id
    delivered = False
    for subscription in subscriptions.iterator():
        try:
            webpush(
                subscription_info={
                    "endpoint": subscription.endpoint,
                    "keys": {
                        "p256dh": subscription.p256dh,
                        "auth": subscription.auth,
                    },
                },
                data=json.dumps(payload_data),
                vapid_private_key=settings.VAPID_PRIVATE_KEY,
                vapid_claims={"sub": settings.VAPID_SUBJECT},
                ttl=3600,
                timeout=10,
            )
            delivered = True
        except WebPushException as error:
            response = error.response
            status_code = response.status_code if response is not None else None
            if status_code in (404, 410):
                subscription_id = subscription.pk
                subscription.delete()
                logger.info(
                    "Removed expired staff push subscription %s.",
                    subscription_id,
                )
            else:
                logger.warning(
                    "Web Push delivery failed for staff subscription %s (status %s).",
                    subscription.pk,
                    status_code,
                    exc_info=True,
                )
    if delivered:
        StaffNotification.objects.filter(pk=notification.pk).update(
            push_status=StaffNotification.PushStatus.SENT
        )
    elif subscriptions.exists():
        StaffNotification.objects.filter(pk=notification.pk).update(
            push_status=StaffNotification.PushStatus.FAILED
        )


def notify_page_users(
    pages,
    title,
    body,
    tag,
    page,
    *,
    category=None,
    priority=StaffNotification.Priority.NORMAL,
    event_key="",
    related_type="",
    related_id="",
    action_url="",
    target_reference="",
):
    notify_users(
        users_with_page_access(pages).values_list("pk", flat=True),
        title,
        body,
        tag,
        page,
        category=category,
        priority=priority,
        event_key=event_key,
        related_type=related_type,
        related_id=related_id,
        action_url=action_url,
        target_reference=target_reference,
    )
