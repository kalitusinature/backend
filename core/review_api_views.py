from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Avg, Count, Q
from django.shortcuts import get_object_or_404
from django.utils.dateparse import parse_date
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle, ScopedRateThrottle
from rest_framework.views import APIView

from .models import (
    CustomerProfile,
    CustomerReview,
    Lodge,
    Order,
    Product,
    ReviewRequest,
)
from .review_serializers import (
    CustomerReviewSerializer,
    PublicReviewSubmitSerializer,
    PublicRecentReviewSerializer,
    ReviewRequestCreateSerializer,
    ReviewAccessSubmitSerializer,
    StaffCustomerReviewSerializer,
)
from .staff_api_views import StaffApiMixin
from .staff_api_serializers import (
    _delete_cloudinary_image,
    _new_image_public_id,
    _upload_cloudinary_image,
)
from .review_tokens import (
    new_review_request_token,
    resolve_review_link,
    review_page_url,
    review_request_token_digest,
)
from .category_utils import farm_category_ids


class PublicReviewListCreate(APIView):
    authentication_classes = ()
    permission_classes = (AllowAny,)
    throttle_scope = "review_create"

    def get_throttles(self):
        if self.request.method == "POST":
            return [AnonRateThrottle(), ScopedRateThrottle()]
        return []

    @staticmethod
    def serialize_reviews(reviews):
        reviews = reviews.filter(status=CustomerReview.Status.PUBLISHED)
        summary = reviews.aggregate(
            average_rating=Avg("rating"),
            review_count=Count("id"),
        )
        return {
            "average_rating": summary["average_rating"],
            "review_count": summary["review_count"],
            "reviews": CustomerReviewSerializer(reviews[:100], many=True).data,
        }

class ProductReviewListCreate(PublicReviewListCreate):
    def get(self, request, slug):
        product = get_object_or_404(Product, slug=slug)
        return Response(self.serialize_reviews(product.reviews.all()))


class LodgeReviewListCreate(PublicReviewListCreate):
    def get(self, request, slug):
        lodge = get_object_or_404(Lodge, slug=slug)
        return Response(self.serialize_reviews(lodge.reviews.all()))


class RecentPublicReviews(APIView):
    authentication_classes = ()
    permission_classes = (AllowAny,)

    def get(self, request):
        visible_reviews = CustomerReview.objects.filter(
            status=CustomerReview.Status.PUBLISHED,
        ).filter(
            Q(lodge__isnull=False)
            | Q(product__isnull=False, order__isnull=True)
            | Q(
                order__order_type__in=(
                    Order.OrderType.DINE_IN,
                    Order.OrderType.LODGE,
                )
            )
        )
        summary = visible_reviews.aggregate(
            average_rating=Avg("rating"),
            review_count=Count("id"),
        )
        reviews = visible_reviews.select_related("lodge", "product").order_by(
            "-created_at",
            "-pk",
        )[:6]
        return Response(
            {
                "average_rating": summary["average_rating"],
                "review_count": summary["review_count"],
                "reviews": PublicRecentReviewSerializer(reviews, many=True).data,
            }
        )


class PublicReviewSubmission(APIView):
    authentication_classes = ()
    permission_classes = (AllowAny,)
    throttle_classes = (AnonRateThrottle, ScopedRateThrottle)
    throttle_scope = "review_create"

    def post(self, request):
        serializer = PublicReviewSubmitSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        values = serializer.validated_data
        review_fields = {
            "product": values["product"],
            "reviewer_name": values["reviewer_name"],
            "email": values.get("email", "").strip().lower(),
            "rating": values["rating"],
            "comment": values["comment"],
            "submission_key": values["submission_key"],
        }
        try:
            with transaction.atomic():
                review = CustomerReview.objects.create(**review_fields)
        except IntegrityError:
            existing = CustomerReview.objects.filter(
                submission_key=values["submission_key"],
            ).first()
            if existing is None:
                raise
            same_submission = all(
                getattr(existing, field) == value
                for field, value in review_fields.items()
                if field != "submission_key"
            )
            if not same_submission:
                raise ValidationError(
                    {"submission_key": "This submission key has already been used."}
                )
            return Response(
                {"detail": "This review has already been received.", "status": existing.status}
            )
        return Response(
            {
                "detail": "Thank you. Your review has been received for moderation.",
                "status": review.status,
            },
            status=status.HTTP_201_CREATED,
        )


class StaffReviewPagination(PageNumberPagination):
    page_size = 25
    page_size_query_param = "page_size"
    max_page_size = 100


class StaffReviewList(StaffApiMixin, APIView):
    def get(self, request):
        all_reviews = CustomerReview.objects.all()
        stats = all_reviews.aggregate(
            total=Count("id"),
            pending=Count("id", filter=Q(status=CustomerReview.Status.PENDING)),
            published=Count("id", filter=Q(status=CustomerReview.Status.PUBLISHED)),
            hidden=Count("id", filter=Q(status=CustomerReview.Status.HIDDEN)),
            average_rating=Avg(
                "rating",
                filter=Q(status=CustomerReview.Status.PUBLISHED),
            ),
        )
        reviews = all_reviews.select_related("product", "lodge")

        status_filter = request.query_params.get("status", "").strip()
        if status_filter:
            if status_filter not in CustomerReview.Status.values:
                raise ValidationError({"status": "Choose a valid publication status."})
            reviews = reviews.filter(status=status_filter)

        product_filter = request.query_params.get("product", "").strip()
        if product_filter:
            if not product_filter.isdigit() or int(product_filter) < 1:
                raise ValidationError({"product": "Choose a valid product."})
            reviews = reviews.filter(product_id=int(product_filter))

        rating_filter = request.query_params.get("rating", "").strip()
        if rating_filter:
            if rating_filter not in {"1", "2", "3", "4", "5"}:
                raise ValidationError({"rating": "Choose a rating from 1 to 5."})
            reviews = reviews.filter(rating=int(rating_filter))

        start_value = request.query_params.get("start", "").strip()
        if start_value:
            start_date = parse_date(start_value)
            if start_date is None:
                raise ValidationError({"start": "Use a valid YYYY-MM-DD date."})
            reviews = reviews.filter(created_at__date__gte=start_date)

        end_value = request.query_params.get("end", "").strip()
        if end_value:
            end_date = parse_date(end_value)
            if end_date is None:
                raise ValidationError({"end": "Use a valid YYYY-MM-DD date."})
            reviews = reviews.filter(created_at__date__lte=end_date)

        search = request.query_params.get("search", "").strip()
        if search:
            reviews = reviews.filter(
                Q(reviewer_name__icontains=search)
                | Q(product__name__icontains=search)
                | Q(lodge__name__icontains=search)
            )

        paginator = StaffReviewPagination()
        page = paginator.paginate_queryset(
            reviews.order_by("-created_at", "-pk"),
            request,
            view=self,
        )
        return Response(
            {
                "count": paginator.page.paginator.count,
                "next": paginator.get_next_link(),
                "previous": paginator.get_previous_link(),
                "results": StaffCustomerReviewSerializer(page, many=True).data,
                "stats": {
                    "total": stats["total"],
                    "pending": stats["pending"],
                    "published": stats["published"],
                    "hidden": stats["hidden"],
                    "average_rating": stats["average_rating"],
                },
                "products": list(
                    Product.objects.order_by("name").values("id", "name")
                ),
                "review_url": settings.CUSTOMER_REVIEW_PAGE_URL,
            }
        )


class StaffReviewDetail(StaffApiMixin, APIView):
    def patch(self, request, pk):
        review = get_object_or_404(CustomerReview, pk=pk)
        publication_status = request.data.get("status")
        if publication_status not in CustomerReview.Status.values:
            raise ValidationError({"status": "Choose a valid publication status."})
        review.status = publication_status
        review.save(update_fields=("status",))
        return Response(StaffCustomerReviewSerializer(review).data)

    def delete(self, request, pk):
        review = get_object_or_404(CustomerReview, pk=pk)
        photo_public_id = review.reviewer_photo_public_id
        review.delete()
        if photo_public_id:
            transaction.on_commit(
                lambda: _delete_cloudinary_image(photo_public_id),
                robust=True,
            )
        return Response(status=status.HTTP_204_NO_CONTENT)


def _review_product_group(product, farm_ids):
    if product.categories.filter(pk__in=farm_ids).exists():
        return "farm"
    if product.product_type == Product.ProductType.SERVICE:
        return "service"
    return "food"


def _review_request_status(review_request):
    if review_request.completed_at:
        return "completed"
    if review_request.opened_at:
        return "opened"
    if review_request.sent_at:
        return "sent"
    return "pending"


def _serialize_review_request(review_request):
    review = getattr(review_request, "review", None)
    target = review_request.lodge or review_request.product
    return {
        "id": review_request.pk,
        "customer_name": review_request.customer_name,
        "email": review_request.email,
        "phone": review_request.phone,
        "target_type": review_request.target_type,
        "target_name": target.name,
        "note": review_request.admin_note,
        "created_at": review_request.created_at,
        "sent_at": review_request.sent_at,
        "opened_at": review_request.opened_at,
        "completed_at": review_request.completed_at,
        "status": _review_request_status(review_request),
        "created_by_name": review_request.created_by_name,
        "rating": review.rating if review else None,
        "comment": review.comment if review else "",
    }


class StaffReviewRequestOptions(StaffApiMixin, APIView):
    def get(self, request):
        search = request.query_params.get("search", "").strip()[:100]
        farm_ids = farm_category_ids()
        products = Product.objects.filter(is_available=True).exclude(
            product_type=Product.ProductType.INVENTORY
        ).prefetch_related("categories")
        product_options = [
            {
                "id": product.pk,
                "name": product.name,
                "group": _review_product_group(product, farm_ids),
            }
            for product in products
        ]
        customers = CustomerProfile.objects.select_related("user").filter(
            user__is_staff=False,
            user__is_superuser=False,
        )
        if search:
            customers = customers.filter(
                Q(full_name__icontains=search)
                | Q(phone__icontains=search)
                | Q(user__email__icontains=search)
            )
        return Response(
            {
                "customers": [
                    {
                        "id": profile.pk,
                        "name": profile.full_name,
                        "email": profile.user.email,
                        "phone": profile.phone,
                    }
                    for profile in customers.order_by("full_name", "pk")[:100]
                ],
                "products": product_options,
                "lodges": list(
                    Lodge.objects.filter(is_active=True)
                    .order_by("name")
                    .values("id", "name")
                ),
            }
        )


class StaffReviewRequestListCreate(StaffApiMixin, APIView):
    def get(self, request):
        requests = ReviewRequest.objects.select_related(
            "product",
            "lodge",
            "review",
        )
        status_filter = request.query_params.get("status", "").strip()
        if status_filter not in ("", "pending", "sent", "opened", "completed"):
            raise ValidationError({"status": "Choose a valid request status."})
        search = request.query_params.get("search", "").strip()
        if search:
            requests = requests.filter(
                Q(customer_name__icontains=search)
                | Q(product__name__icontains=search)
                | Q(lodge__name__icontains=search)
            )
        rows = [
            _serialize_review_request(review_request)
            for review_request in requests
        ]
        if status_filter:
            rows = [row for row in rows if row["status"] == status_filter]
        return Response({"results": rows})

    def post(self, request):
        serializer = ReviewRequestCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        values = serializer.validated_data

        customer = None
        if values.get("customer_id"):
            customer = get_object_or_404(
                CustomerProfile.objects.select_related("user"),
                pk=values["customer_id"],
                user__is_staff=False,
                user__is_superuser=False,
            )
            customer_name = customer.full_name
            email = customer.user.email.strip().lower()
            phone = customer.phone
        else:
            customer_name = values["customer_name"].strip()
            email = values.get("email", "").strip().lower()
            phone = values.get("phone", "").strip()

        product = None
        lodge = None
        if values["target_type"] == "accommodation":
            lodge = get_object_or_404(
                Lodge,
                pk=values["target_id"],
                is_active=True,
            )
        else:
            farm_ids = farm_category_ids()
            product = get_object_or_404(
                Product.objects.filter(is_available=True).exclude(
                    product_type=Product.ProductType.INVENTORY
                ).prefetch_related("categories"),
                pk=values["target_id"],
            )
            if _review_product_group(product, farm_ids) != values["target_type"]:
                raise ValidationError(
                    {"target_id": "Choose an item from the selected category."}
                )

        raw_token = new_review_request_token()
        review_request = ReviewRequest.objects.create(
            customer=customer,
            customer_name=customer_name,
            email=email,
            phone=phone,
            product=product,
            lodge=lodge,
            token_digest=review_request_token_digest(raw_token),
            admin_note=values.get("note", "").strip(),
            created_by=request.user,
            created_by_name=request.user.get_full_name() or request.user.get_username(),
        )
        review_request = ReviewRequest.objects.select_related(
            "product",
            "lodge",
        ).get(pk=review_request.pk)
        return Response(
            {
                **_serialize_review_request(review_request),
                "url": review_page_url(raw_token),
            },
            status=status.HTTP_201_CREATED,
        )


class StaffReviewRequestSent(StaffApiMixin, APIView):
    def post(self, request, pk):
        review_request = get_object_or_404(ReviewRequest, pk=pk)
        if review_request.sent_at is None:
            review_request.sent_at = timezone.now()
            review_request.save(update_fields=("sent_at",))
        return Response({"sent_at": review_request.sent_at})


class ReviewAccessView(PublicReviewListCreate):
    def get(self, request):
        context = resolve_review_link(request.query_params.get("token", ""))
        if context is None:
            raise NotFound("This review link is invalid or no longer eligible.")
        if context["kind"] == "assigned":
            review_request = context["review_request"]
            if review_request.opened_at is None:
                review_request.opened_at = timezone.now()
                review_request.save(update_fields=("opened_at",))
        target = context["target"]
        return Response(
            {
                "kind": context["kind"],
                "name": target.name,
                "slug": target.slug,
                "image_url": target.image_url,
                "customer_name": (
                    context["review_request"].customer_name
                    if context["kind"] == "assigned"
                    else ""
                ),
                "can_review": context["review"] is None,
                **self.serialize_reviews(target.reviews.all()),
            }
        )

    def post(self, request):
        serializer = ReviewAccessSubmitSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        token = serializer.validated_data["token"]
        with transaction.atomic():
            context = resolve_review_link(token, for_update=True)
            if context is None:
                raise NotFound("This review link is invalid or no longer eligible.")
            if context["review"] is not None:
                raise ValidationError(
                    {"detail": "This completed visit was already reviewed."}
                )

            if context["kind"] == "assigned":
                review_request = context["review_request"]
                review_fields = {
                    "reviewer_name": review_request.customer_name,
                    "email": review_request.email,
                    "review_request": review_request,
                    "rating": serializer.validated_data["rating"],
                    "comment": serializer.validated_data["comment"],
                }
                if review_request.product_id:
                    review_fields["product"] = review_request.product
                else:
                    review_fields["lodge"] = review_request.lodge
            else:
                review_fields = {
                    "reviewer_name": (
                        context["order"].guest_name
                        if context["kind"] == "product"
                        else context["reservation"].guest_name
                    ),
                    "rating": serializer.validated_data["rating"],
                    "comment": serializer.validated_data["comment"],
                }
            upload_result = None
            image_file = serializer.validated_data.get("image_file")
            if image_file:
                upload_result = _upload_cloudinary_image(
                    image_file,
                    _new_image_public_id("guest-reviews"),
                )
                review_fields.update(
                    reviewer_photo_url=upload_result["secure_url"],
                    reviewer_photo_public_id=upload_result["public_id"],
                )
            if context["kind"] == "product":
                review_fields.update(
                    product=context["target"],
                    order=context["order"],
                )
            elif context["kind"] == "lodge":
                review_fields.update(
                    lodge=context["target"],
                    reservation=context["reservation"],
                )

            review_lookup = {
                key: review_fields[key]
                for key in ("product", "order", "lodge", "reservation")
                if key in review_fields
            }
            if context["kind"] == "assigned":
                review_lookup = {"review_request": context["review_request"]}
            try:
                with transaction.atomic():
                    review = CustomerReview.objects.create(**review_fields)
            except IntegrityError:
                if upload_result:
                    _delete_cloudinary_image(upload_result["public_id"])
                if not CustomerReview.objects.filter(**review_lookup).exists():
                    raise
                raise ValidationError(
                    {"detail": "This completed visit was already reviewed."}
                )
            if context["kind"] == "assigned":
                review_request.completed_at = timezone.now()
                review_request.save(update_fields=("completed_at",))
        return Response(
            CustomerReviewSerializer(review).data,
            status=status.HTTP_201_CREATED,
        )
