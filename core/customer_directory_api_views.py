import logging

from django.db import transaction
from django.db.models import Count, Max, Q, Value
from django.db.models.functions import Coalesce, Lower
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.exceptions import NotFound
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import (
    ChatConversation,
    ChatEmailVerification,
    CustomerProfile,
    CustomerReview,
    LodgeReservation,
    Order,
    OrderItem,
    OrderEmailVerification,
    SalesDocument,
    ServiceInquiry,
    SupportTicket,
    WebsiteAnalyticsSession,
)
from .staff_api_serializers import _delete_cloudinary_image
from .staff_api_views import StaffApiMixin, StaffSuperuserPermission


logger = logging.getLogger(__name__)


class CustomerDirectoryPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 100


def _empty_activity():
    return {
        "counts": {
            "orders": 0,
            "reservations": 0,
            "reviews": 0,
            "chats": 0,
            "support_tickets": 0,
            "service_inquiries": 0,
        },
        "last_activity": None,
        "full_name": "",
        "phone": "",
    }


def _activity_by_email(emails):
    normalized_emails = {email.strip().casefold() for email in emails if email}
    activity = {email: _empty_activity() for email in normalized_emails}
    if not activity:
        return activity

    sources = (
        (Order, "email", "guest_name", "phone", "orders"),
        (LodgeReservation, "email", "guest_name", "phone", "reservations"),
        (ChatConversation, "email", "guest_name", None, "chats"),
        (SupportTicket, "email", "name", "phone", "support_tickets"),
        (ServiceInquiry, "email", "name", "phone", "service_inquiries"),
    )
    for model, email_field, name_field, phone_field, count_key in sources:
        rows = (
            model.objects.annotate(directory_email=Lower(email_field))
            .filter(directory_email__in=normalized_emails)
            .values("directory_email")
            .annotate(
                record_count=Count("pk"),
                latest_activity=Max("created_at"),
                contact_name=Max(name_field) if name_field else Value(""),
                contact_phone=Max(phone_field) if phone_field else Value(""),
            )
        )
        for row in rows:
            target = activity[row["directory_email"]]
            target["counts"][count_key] = row["record_count"]
            if row["latest_activity"] and (
                target["last_activity"] is None
                or row["latest_activity"] > target["last_activity"]
            ):
                target["last_activity"] = row["latest_activity"]
            if row["contact_name"] and not target["full_name"]:
                target["full_name"] = row["contact_name"]
            if row["contact_phone"] and not target["phone"]:
                target["phone"] = row["contact_phone"]

    review_rows = (
        CustomerReview.objects.annotate(
            directory_email=Coalesce(Lower("order__email"), Lower("reservation__email"))
        )
        .filter(directory_email__in=normalized_emails)
        .values("directory_email")
        .annotate(
            record_count=Count("pk"),
            latest_activity=Max("created_at"),
        )
    )
    for row in review_rows:
        target = activity[row["directory_email"]]
        target["counts"]["reviews"] = row["record_count"]
        if row["latest_activity"] and (
            target["last_activity"] is None
            or row["latest_activity"] > target["last_activity"]
        ):
            target["last_activity"] = row["latest_activity"]

    return activity


def _guest_email_query(search):
    account_emails = (
        CustomerProfile.objects.annotate(directory_email=Lower("user__email"))
        .values("directory_email")
    )
    sources = (
        (Order, "guest_name", "phone"),
        (LodgeReservation, "guest_name", "phone"),
        (ChatConversation, "guest_name", None),
        (SupportTicket, "name", "phone"),
        (ServiceInquiry, "name", "phone"),
    )
    email_queries = []
    for model, name_field, phone_field in sources:
        queryset = (
            model.objects.exclude(email="")
            .annotate(directory_email=Lower("email"))
            .exclude(directory_email__in=account_emails)
        )
        if search:
            filters = Q(email__icontains=search) | Q(**{f"{name_field}__icontains": search})
            if phone_field:
                filters |= Q(**{f"{phone_field}__icontains": search})
            queryset = queryset.filter(filters)
        email_queries.append(
            queryset.order_by().values_list("directory_email", flat=True)
        )
    return email_queries[0].union(*email_queries[1:]).order_by("directory_email")


def _serialize_order(order):
    return {
        "id": order.pk,
        "number": order.number,
        "status": order.status,
        "order_type": order.order_type,
        "location": order.location,
        "guest_name": order.guest_name,
        "phone": order.phone,
        "email": order.email,
        "business_name": order.business_name,
        "contact_person": order.contact_person,
        "delivery_address": order.delivery_address,
        "delivery_notes": order.delivery_notes,
        "order_date": order.order_date,
        "required_delivery_date": order.required_delivery_date,
        "payment_due_date": order.payment_due_date,
        "discount_ugx": order.discount_ugx,
        "tax_rate_percent": order.tax_rate_percent,
        "tax_ugx": order.tax_ugx,
        "delivery_charge_ugx": order.delivery_charge_ugx,
        "payment_method": order.payment_method,
        "payment_status": order.payment_status,
        "note": order.note,
        "cancellation_reason": order.cancellation_reason,
        "total_ugx": order.total_ugx,
        "created_at": order.created_at,
        "items": [
            {
                "product_name": item.product_name,
                "unit_price_ugx": item.unit_price_ugx,
                "quantity": item.quantity,
                "line_total_ugx": item.line_total_ugx,
                "preparation_instructions": item.preparation_instructions,
            }
            for item in order.items.all()
        ],
        "payments": [
            {
                "amount_ugx": payment.amount_ugx,
                "method": payment.method,
                "transaction_reference": payment.transaction_reference,
                "status": payment.status,
                "verified_at": payment.verified_at,
            }
            for payment in order.payments.all()
        ],
    }


def _serialize_reservation(reservation):
    return {
        "id": reservation.pk,
        "reference": reservation.reference,
        "lodge": reservation.lodge.name,
        "status": reservation.status,
        "guest_name": reservation.guest_name,
        "email": reservation.email,
        "phone": reservation.phone,
        "check_in": reservation.check_in,
        "check_out": reservation.check_out,
        "adults": reservation.adults,
        "children": reservation.children,
        "total_due_ugx": reservation.total_due_ugx,
        "nightly_rate_ugx": reservation.nightly_rate_ugx,
        "note": reservation.note,
        "cancellation_reason": reservation.cancellation_reason,
        "occasion": reservation.occasion,
        "source": reservation.source,
        "created_at": reservation.created_at,
        "payments": [
            {
                "amount_ugx": payment.amount_ugx,
                "method": payment.method,
                "transaction_reference": payment.transaction_reference,
                "status": payment.status,
                "verified_at": payment.verified_at,
            }
            for payment in reservation.payments.all()
        ],
    }


def _customer_details(email, profile=None):
    normalized_email = email.strip()
    orders = (
        list(
            Order.objects.filter(email__iexact=normalized_email)
            .prefetch_related("items", "payments")
            .order_by("-created_at")
        )
        if normalized_email
        else []
    )
    reservations = (
        list(
            LodgeReservation.objects.filter(email__iexact=normalized_email)
            .select_related("lodge")
            .prefetch_related("payments")
            .order_by("-created_at")
        )
        if normalized_email
        else []
    )
    order_ids = [order.pk for order in orders]
    reservation_ids = [reservation.pk for reservation in reservations]
    reviews = (
        CustomerReview.objects.filter(
            Q(order_id__in=order_ids) | Q(reservation_id__in=reservation_ids)
        )
        .select_related("product", "lodge")
        .order_by("-created_at")
    )
    conversations = (
        ChatConversation.objects.filter(email__iexact=normalized_email)
        .prefetch_related("messages")
        .order_by("-updated_at")
        if normalized_email
        else ChatConversation.objects.none()
    )
    support_tickets = (
        SupportTicket.objects.filter(email__iexact=normalized_email)
        .order_by("-created_at")
        if normalized_email
        else SupportTicket.objects.none()
    )
    inquiries = (
        ServiceInquiry.objects.filter(email__iexact=normalized_email)
        .order_by("-created_at")
        if normalized_email
        else ServiceInquiry.objects.none()
    )
    sales_documents = (
        SalesDocument.objects.filter(
            Q(customer_email__iexact=normalized_email)
            | Q(invoice_email_recipient__iexact=normalized_email)
            | Q(external_order_id__in=order_ids)
            | Q(reservation_id__in=reservation_ids)
        )
        .prefetch_related("items")
        .order_by("-created_at")
        if normalized_email
        else SalesDocument.objects.none()
    )
    activity = _activity_by_email([normalized_email]).get(
        normalized_email.casefold(),
        _empty_activity(),
    )

    account = None
    analytics_sessions = []
    if profile:
        user = profile.user
        account = {
            "id": profile.pk,
            "username": user.get_username(),
            "email": user.email,
            "first_name": user.first_name,
            "last_name": user.last_name,
            "full_name": profile.full_name,
            "phone": profile.phone,
            "is_active": user.is_active,
            "date_joined": user.date_joined,
            "last_login": user.last_login,
            "created_at": profile.created_at,
            "updated_at": profile.updated_at,
        }
        analytics_sessions = list(
            WebsiteAnalyticsSession.objects.filter(customer=profile)
            .order_by("-last_seen_at")
            .values(
                "current_path",
                "device_type",
                "started_at",
                "last_seen_at",
            )
        )

    return {
        "customer": {
            "kind": "account" if profile else "guest",
            "account": account,
            "email": normalized_email,
            "full_name": profile.full_name if profile else activity["full_name"],
            "phone": profile.phone if profile else activity["phone"],
            "activity": activity,
        },
        "orders": [_serialize_order(order) for order in orders],
        "reservations": [
            _serialize_reservation(reservation) for reservation in reservations
        ],
        "reviews": [
            {
                "id": review.pk,
                "target_type": "food" if review.product_id else "cottage",
                "target_name": (
                    review.product.name if review.product_id else review.lodge.name
                ),
                "reviewer_name": review.reviewer_name,
                "reviewer_photo_url": review.reviewer_photo_url,
                "rating": review.rating,
                "comment": review.comment,
                "created_at": review.created_at,
            }
            for review in reviews
        ],
        "communications": {
            "chats": [
                {
                    "guest_name": conversation.guest_name,
                    "created_at": conversation.created_at,
                    "updated_at": conversation.updated_at,
                    "messages": [
                        {
                            "sender": message.sender,
                            "body": message.body,
                            "created_at": message.created_at,
                        }
                        for message in conversation.messages.all()
                    ],
                }
                for conversation in conversations
            ],
            "support_tickets": [
                {
                    "name": ticket.name,
                    "email": ticket.email,
                    "phone": ticket.phone,
                    "subject": ticket.subject,
                    "message": ticket.message,
                    "email_sent": ticket.email_sent,
                    "created_at": ticket.created_at,
                }
                for ticket in support_tickets
            ],
            "service_inquiries": [
                {
                    "service_type": inquiry.service_type,
                    "name": inquiry.name,
                    "email": inquiry.email,
                    "phone": inquiry.phone,
                    "message": inquiry.message,
                    "created_at": inquiry.created_at,
                }
                for inquiry in inquiries
            ],
        },
        "sales_documents": [
            {
                "number": document.number,
                "category": document.category,
                "document_type": document.document_type,
                "customer_name": document.customer_name,
                "customer_email": document.customer_email,
                "customer_phone": document.customer_phone,
                "document_date": document.document_date,
                "total_ugx": document.total_ugx,
                "amount_paid_ugx": document.amount_paid_ugx,
                "created_at": document.created_at,
            }
            for document in sales_documents
        ],
        "analytics_sessions": analytics_sessions,
    }


class StaffCustomerDirectory(StaffApiMixin, APIView):
    def get(self, request):
        section = request.query_params.get("section", "accounts")
        if section not in {"accounts", "guests"}:
            raise serializers.ValidationError(
                {"section": "Choose accounts or guests."}
            )

        search = request.query_params.get("q", "").strip()[:100]
        paginator = CustomerDirectoryPagination()
        if section == "accounts":
            profiles = CustomerProfile.objects.select_related("user").filter(
                user__is_staff=False,
                user__is_superuser=False,
            )
            if search:
                profiles = profiles.filter(
                    Q(full_name__icontains=search)
                    | Q(phone__icontains=search)
                    | Q(user__email__icontains=search)
                    | Q(user__username__icontains=search)
                    | Q(user__first_name__icontains=search)
                    | Q(user__last_name__icontains=search)
                )
            profiles = profiles.order_by("-created_at", "-pk")
            page = paginator.paginate_queryset(profiles, request, view=self)
            emails = [profile.user.email for profile in page if profile.user.email]
            activity = _activity_by_email(emails)
            results = [
                {
                    "id": profile.pk,
                    "kind": "account",
                    "username": profile.user.get_username(),
                    "email": profile.user.email,
                    "full_name": profile.full_name,
                    "phone": profile.phone,
                    "is_active": profile.user.is_active,
                    "date_joined": profile.user.date_joined,
                    "last_login": profile.user.last_login,
                    **activity.get(
                        profile.user.email.casefold(),
                        _empty_activity(),
                    ),
                }
                for profile in page
            ]
            return paginator.get_paginated_response(results)

        guest_emails = _guest_email_query(search)
        page = paginator.paginate_queryset(guest_emails, request, view=self)
        emails = list(page)
        activity = _activity_by_email(emails)
        results = [
            {
                "id": email,
                "kind": "guest",
                "username": "",
                "email": email,
                "full_name": activity[email]["full_name"],
                "phone": activity[email]["phone"],
                "is_active": None,
                "date_joined": None,
                "last_login": None,
                **activity[email],
            }
            for email in emails
        ]
        return paginator.get_paginated_response(results)


class StaffCustomerAccountDetail(StaffApiMixin, APIView):
    def get(self, request, pk):
        profile = get_object_or_404(
            CustomerProfile.objects.select_related("user"),
            pk=pk,
            user__is_staff=False,
            user__is_superuser=False,
        )
        return Response(_customer_details(profile.user.email, profile))


class CustomerEmailSerializer(serializers.Serializer):
    email = serializers.EmailField()


class StaffGuestCustomerDetail(StaffApiMixin, APIView):
    def post(self, request):
        serializer = CustomerEmailSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data["email"].strip()
        if CustomerProfile.objects.filter(user__email__iexact=email).exists():
            raise NotFound("This email belongs to a registered customer account.")
        return Response(_customer_details(email))


class CustomerErasureSerializer(serializers.Serializer):
    email = serializers.EmailField(required=False, allow_blank=True)
    profile_id = serializers.IntegerField(min_value=1, required=False)
    confirmation = serializers.CharField(max_length=254)

    def validate(self, attrs):
        if not attrs.get("profile_id") and not attrs.get("email", "").strip():
            raise serializers.ValidationError(
                {"email": "Provide the customer email or account profile ID."}
            )
        return attrs


class StaffCustomerErase(StaffApiMixin, APIView):
    permission_classes = (StaffSuperuserPermission,)

    def post(self, request):
        serializer = CustomerErasureSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        with transaction.atomic():
            profile = None
            if data.get("profile_id"):
                profile = (
                    CustomerProfile.objects.select_for_update()
                    .select_related("user")
                    .filter(
                        pk=data["profile_id"],
                        user__is_staff=False,
                        user__is_superuser=False,
                    )
                    .first()
                )
                if profile is None:
                    raise NotFound("Customer account not found.")
                email = profile.user.email.strip()
                provided_email = data.get("email", "").strip()
                if provided_email and provided_email.casefold() != email.casefold():
                    raise serializers.ValidationError(
                        {"email": "The confirmation email does not match this account."}
                    )
                if email and CustomerProfile.objects.filter(
                    user__email__iexact=email
                ).exclude(pk=profile.pk).exists():
                    raise serializers.ValidationError(
                        {"email": "Multiple customer accounts use this email; resolve duplicates first."}
                    )
                confirmation = email or "DELETE"
                if data["confirmation"].strip().casefold() != confirmation.casefold():
                    raise serializers.ValidationError(
                        {"confirmation": "Enter the customer email exactly to confirm erasure."}
                    )
            else:
                email = data["email"].strip()
                if CustomerProfile.objects.filter(user__email__iexact=email).exists():
                    raise serializers.ValidationError(
                        {"email": "Use the registered customer account record for this email."}
                    )
                if data["confirmation"].strip().casefold() != email.casefold():
                    raise serializers.ValidationError(
                        {"confirmation": "Enter the customer email exactly to confirm erasure."}
                    )

            order_ids = (
                list(
                    Order.objects.filter(email__iexact=email).values_list(
                        "pk", flat=True
                    )
                )
                if email
                else []
            )
            reservation_ids = (
                list(
                    LodgeReservation.objects.filter(email__iexact=email).values_list(
                        "pk", flat=True
                    )
                )
                if email
                else []
            )
            reviews = CustomerReview.objects.filter(
                Q(order_id__in=order_ids) | Q(reservation_id__in=reservation_ids)
            )
            photo_public_ids = list(
                reviews.exclude(reviewer_photo_public_id="")
                .values_list("reviewer_photo_public_id", flat=True)
            )
            deleted_reviews, _ = reviews.delete()
            for public_id in photo_public_ids:
                transaction.on_commit(
                    lambda public_id=public_id: _delete_cloudinary_image(public_id)
                )

            now = timezone.now()
            orders_anonymized = Order.objects.filter(pk__in=order_ids).update(
                guest_name="Anonymized customer",
                phone="",
                email="",
                business_name="",
                contact_person="",
                delivery_address="",
                delivery_notes="",
                note="",
                cancellation_reason="",
                updated_at=now,
            )
            OrderItem.objects.filter(order_id__in=order_ids).update(
                preparation_instructions=""
            )
            reservations_anonymized = LodgeReservation.objects.filter(
                pk__in=reservation_ids
            ).update(
                guest_name="Anonymized customer",
                email="",
                phone="",
                note="",
                cancellation_reason="",
                occasion="",
                updated_at=now,
            )

            sales_documents = (
                SalesDocument.objects.filter(
                    Q(customer_email__iexact=email)
                    | Q(invoice_email_recipient__iexact=email)
                    | Q(external_order_id__in=order_ids)
                    | Q(reservation_id__in=reservation_ids)
                )
                if email
                else SalesDocument.objects.none()
            )
            sales_documents_anonymized = sales_documents.update(
                customer_name="",
                company_name="",
                customer_email="",
                customer_phone="",
                note="",
                invoice_email_recipient="",
                invoice_email_error="",
            )
            chats_deleted = 0
            support_tickets_deleted = 0
            inquiries_deleted = 0
            if email:
                chats_deleted, _ = ChatConversation.objects.filter(
                    email__iexact=email
                ).delete()
                support_tickets_deleted, _ = SupportTicket.objects.filter(
                    email__iexact=email
                ).delete()
                inquiries_deleted, _ = ServiceInquiry.objects.filter(
                    email__iexact=email
                ).delete()
                OrderEmailVerification.objects.filter(email__iexact=email).delete()
                ChatEmailVerification.objects.filter(email__iexact=email).delete()

            profile_id = profile.pk if profile else None
            if profile:
                profile.user.delete()

        result = {
            "erased": True,
            "account_deleted": bool(profile),
            "records": {
                "orders_anonymized": orders_anonymized,
                "reservations_anonymized": reservations_anonymized,
                "sales_documents_anonymized": sales_documents_anonymized,
                "reviews_deleted": deleted_reviews,
                "chats_deleted": chats_deleted,
                "support_tickets_deleted": support_tickets_deleted,
                "service_inquiries_deleted": inquiries_deleted,
            },
            "financial_records_retained": True,
        }
        logger.info(
            "Customer personal data erased by staff user %s (profile %s).",
            request.user.pk,
            profile_id,
        )
        return Response(result, status=status.HTTP_200_OK)
