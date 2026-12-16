from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Avg, Count, Q
from django.shortcuts import get_object_or_404
from django.utils.dateparse import parse_date
from rest_framework import status
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle, ScopedRateThrottle
from rest_framework.views import APIView

from .models import CustomerReview, Lodge, Order, Product
from .review_serializers import (
    CustomerReviewSerializer,
    PublicReviewSubmitSerializer,
    PublicRecentReviewSerializer,
    ReviewAccessSubmitSerializer,
    StaffCustomerReviewSerializer,
)
from .staff_api_views import StaffApiMixin
from .staff_api_serializers import (
    _delete_cloudinary_image,
    _new_image_public_id,
    _upload_cloudinary_image,
)
from .review_tokens import resolve_review_link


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


class ReviewAccessView(PublicReviewListCreate):
    def get(self, request):
        context = resolve_review_link(request.query_params.get("token", ""))
        if context is None:
            raise NotFound("This review link is invalid or no longer eligible.")
        target = context["target"]
        return Response(
            {
                "kind": context["kind"],
                "name": target.name,
                "slug": target.slug,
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
            else:
                review_fields.update(
                    lodge=context["target"],
                    reservation=context["reservation"],
                )

            review_lookup = {
                key: review_fields[key]
                for key in ("product", "order", "lodge", "reservation")
                if key in review_fields
            }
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
        return Response(
            CustomerReviewSerializer(review).data,
            status=status.HTTP_201_CREATED,
        )
