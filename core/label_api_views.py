from decimal import Decimal
from io import BytesIO

from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView
from reportlab.graphics.barcode import code128, qr
from reportlab.graphics.shapes import Drawing
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from .models import LabelAuditEvent, LabelBatch, LabelIdentifier, Product
from .page_access import user_has_page_access
from .staff_api_views import StaffApiMixin


def next_label_reference():
    latest = (
        LabelBatch.objects.filter(reference__startswith="KB-")
        .order_by("-id")
        .values_list("reference", flat=True)
        .first()
    )
    try:
        number = int(latest.split("-", 1)[1]) + 1
    except (AttributeError, IndexError, ValueError):
        number = 1
    return f"KB-{number:05d}"


def batch_row(batch):
    return {
        "id": batch.pk,
        "reference": batch.reference,
        "product": {
            "id": batch.product_id,
            "name": batch.product.name,
            "sku": batch.product.sku,
            "barcode": batch.product.barcode,
            "image_url": batch.product.image_url,
        },
        "code_type": batch.code_type,
        "template": batch.template,
        "quantity_generated": batch.quantity_generated,
        "quantity_printed": batch.quantity_printed,
        "quantity_attached": batch.quantity_attached,
        "quantity_unused": batch.quantity_unused,
        "quantity_damaged": batch.quantity_damaged,
        "quantity_lost": batch.quantity_lost,
        "quantity_returned": batch.quantity_returned,
        "quantity_voided": batch.quantity_voided,
        "label_width_mm": str(batch.label_width_mm),
        "label_height_mm": str(batch.label_height_mm),
        "displayed_price_ugx": batch.displayed_price_ugx,
        "batch_number": batch.batch_number,
        "expiry_date": batch.expiry_date.isoformat() if batch.expiry_date else None,
        "status": batch.status,
        "printed_at": batch.printed_at,
        "created_at": batch.created_at,
        "identifiers": [
            {
                "identifier": item.identifier,
                "status": item.status,
                "qr_payload": item.qr_payload,
                "barcode_payload": item.barcode_payload,
            }
            for item in batch.identifiers.all()[:500]
        ],
    }


class LabelBatchCreateSerializer(serializers.Serializer):
    product = serializers.PrimaryKeyRelatedField(queryset=Product.objects.all())
    code_type = serializers.ChoiceField(choices=LabelBatch.CodeType.choices)
    template = serializers.CharField(max_length=40, required=False, default="standard")
    quantity = serializers.IntegerField(min_value=1, max_value=10000)
    label_width_mm = serializers.DecimalField(
        max_digits=7, decimal_places=2, min_value=Decimal("10"), required=False
    )
    label_height_mm = serializers.DecimalField(
        max_digits=7, decimal_places=2, min_value=Decimal("10"), required=False
    )
    displayed_price_ugx = serializers.IntegerField(min_value=0, required=False)
    batch_number = serializers.CharField(max_length=80, required=False, allow_blank=True)
    expiry_date = serializers.DateField(required=False, allow_null=True)


class StaffLabelBatches(StaffApiMixin, APIView):
    def get(self, request):
        batches = LabelBatch.objects.select_related("product").prefetch_related(
            "identifiers"
        ).all()
        search = request.query_params.get("q", "").strip()
        if search:
            batches = batches.filter(
                Q(reference__icontains=search)
                | Q(product__name__icontains=search)
                | Q(product__sku__icontains=search)
            )
        return Response({"batches": [batch_row(batch) for batch in batches[:200]]})

    @transaction.atomic
    def post(self, request):
        if not user_has_page_access(request.user, ("products",)):
            raise PermissionDenied("You do not have permission to manage labels.")
        serializer = LabelBatchCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        product = Product.objects.select_for_update().get(pk=data["product"].pk)
        quantity = data["quantity"]
        batch = LabelBatch.objects.create(
            reference=next_label_reference(),
            product=product,
            code_type=data["code_type"],
            template=data["template"],
            quantity_generated=quantity,
            quantity_unused=quantity if data["code_type"] == LabelBatch.CodeType.PRODUCT_QR else 0,
            label_width_mm=data.get("label_width_mm", Decimal("50")),
            label_height_mm=data.get("label_height_mm", Decimal("30")),
            displayed_price_ugx=data.get(
                "displayed_price_ugx", product.price_ugx
            ),
            batch_number=data.get("batch_number", ""),
            expiry_date=data.get("expiry_date"),
            created_by=request.user,
        )

        product_payload = f"KALITUSI:PRODUCT:{product.slug}"
        individual_codes = (
            LabelBatch.CodeType.INDIVIDUAL_QR,
            LabelBatch.CodeType.BOTH,
        )
        individual_labels = data["code_type"] in individual_codes
        prefix = (product.sku or "ITEM").upper().replace(" ", "-")
        next_sequence = 1
        if individual_labels:
            latest_identifier = (
                LabelIdentifier.objects.filter(
                    product=product,
                    batch__code_type__in=individual_codes,
                    identifier__startswith=f"KAL-{prefix}-{product.pk}-",
                )
                .order_by("-id")
                .values_list("identifier", flat=True)
                .first()
            )
            if latest_identifier:
                try:
                    next_sequence = int(latest_identifier.rsplit("-", 1)[1]) + 1
                except ValueError:
                    raise ValidationError(
                        {"product": "Could not determine the next item identifier."}
                    )
        identifiers = []
        for sequence in range(1, quantity + 1):
            if individual_labels:
                identifier = (
                    f"KAL-{prefix}-{product.pk}-{next_sequence + sequence - 1:06d}"
                )
                qr_payload = f"KALITUSI:ITEM:{identifier}"
            else:
                identifier = f"{batch.reference}-{sequence:05d}"
                qr_payload = product_payload
            barcode_payload = (
                identifier
                if individual_labels
                else product.barcode or f"KAL-{prefix}-{product.pk}"
            )
            identifiers.append(
                LabelIdentifier(
                    batch=batch,
                    product=product,
                    identifier=identifier,
                    qr_payload=qr_payload,
                    barcode_payload=barcode_payload,
                    batch_number=batch.batch_number,
                    expiry_date=batch.expiry_date,
                )
            )
        LabelIdentifier.objects.bulk_create(identifiers)
        LabelAuditEvent.objects.create(
            batch=batch,
            actor=request.user,
            action="generated",
            new_status=LabelBatch.Status.GENERATED,
            quantity=quantity,
        )
        batch = LabelBatch.objects.select_related("product").prefetch_related(
            "identifiers"
        ).get(pk=batch.pk)
        return Response(batch_row(batch), status=status.HTTP_201_CREATED)


class StaffLabelReconcile(StaffApiMixin, APIView):
    @transaction.atomic
    def post(self, request, pk):
        if not user_has_page_access(request.user, ("products",)):
            raise PermissionDenied("You do not have permission to reconcile labels.")
        batch = LabelBatch.objects.select_for_update().get(pk=pk)
        action = request.data.get("action")
        quantity = int(request.data.get("quantity", 0))
        reason = str(request.data.get("reason", "")).strip()[:240]
        if action not in (
            "printed",
            "attached",
            "unused",
            "damaged",
            "lost",
            "returned",
            "voided",
        ):
            raise ValidationError({"action": "Invalid reconciliation action."})
        if quantity < 0 or quantity > batch.quantity_generated:
            raise ValidationError({"quantity": "Enter a valid quantity."})

        field = f"quantity_{action}"
        if action == "attached":
            field = "quantity_attached"
        setattr(batch, field, quantity)
        if action == "printed":
            batch.quantity_printed = quantity
            batch.status = LabelBatch.Status.PRINTED
            batch.printed_at = timezone.now()

        accounted = sum(
            getattr(batch, name)
            for name in (
                "quantity_attached",
                "quantity_unused",
                "quantity_damaged",
                "quantity_lost",
                "quantity_returned",
                "quantity_voided",
            )
        )
        batch.save()
        LabelAuditEvent.objects.create(
            batch=batch,
            actor=request.user,
            action=action,
            previous_status=batch.status,
            new_status=batch.status,
            quantity=quantity,
            reason=reason,
        )
        return Response({**batch_row(batch), "accounted_quantity": accounted})


class StaffLabelReprint(StaffApiMixin, APIView):
    @transaction.atomic
    def post(self, request, pk):
        if not user_has_page_access(request.user, ("products",)):
            raise PermissionDenied("You do not have permission to reprint labels.")
        batch = LabelBatch.objects.select_for_update().get(pk=pk)
        quantity = int(request.data.get("quantity", batch.quantity_generated))
        reason = str(request.data.get("reason", "")).strip()[:240]
        if not reason:
            raise ValidationError({"reason": "A reprint reason is required."})
        if quantity < 1 or quantity > batch.quantity_generated:
            raise ValidationError({"quantity": "Enter a valid reprint quantity."})
        batch.quantity_printed += quantity
        batch.status = LabelBatch.Status.PRINTED
        batch.printed_at = timezone.now()
        batch.save(update_fields=("quantity_printed", "status", "printed_at"))
        LabelAuditEvent.objects.create(
            batch=batch,
            actor=request.user,
            action="reprint",
            previous_status=batch.status,
            new_status=batch.status,
            quantity=quantity,
            reason=reason,
        )
        return Response(batch_row(batch))


class StaffLabelItemAction(StaffApiMixin, APIView):
    @transaction.atomic
    def post(self, request):
        if not user_has_page_access(request.user, ("products",)):
            raise PermissionDenied("You do not have permission to manage item labels.")
        identifier = str(request.data.get("identifier", "")).strip()
        action = str(request.data.get("action", "")).strip()
        reason = str(request.data.get("reason", "")).strip()[:240]
        item = (
            LabelIdentifier.objects.select_for_update()
            .select_related("batch", "product")
            .filter(identifier=identifier)
            .first()
        )
        if not item:
            raise ValidationError({"identifier": "Unknown label identifier."})
        allowed = ("activate", "unused", "damaged", "lost", "returned", "voided")
        if action not in allowed:
            raise ValidationError({"action": "Invalid item action."})
        if action == "activate" and item.status not in (
            LabelIdentifier.Status.GENERATED,
            LabelIdentifier.Status.PRINTED,
            LabelIdentifier.Status.ISSUED,
            LabelIdentifier.Status.UNUSED,
        ):
            raise ValidationError(
                {"identifier": f"This item cannot be activated from status {item.status}."}
            )
        if action != "activate" and item.status in (
            LabelIdentifier.Status.SOLD,
            LabelIdentifier.Status.ACTIVATED,
        ):
            raise ValidationError({"identifier": "Sold or activated items cannot be changed."})

        previous_status = item.status
        batch = LabelBatch.objects.select_for_update().get(pk=item.batch_id)
        new_status = {
            "activate": LabelIdentifier.Status.ACTIVATED,
            "unused": LabelIdentifier.Status.UNUSED,
            "damaged": LabelIdentifier.Status.DAMAGED,
            "lost": LabelIdentifier.Status.LOST,
            "returned": LabelIdentifier.Status.RETURNED,
            "voided": LabelIdentifier.Status.VOIDED,
        }[action]
        item.status = new_status
        if action == "activate":
            item.activated_at = timezone.now()
            item.activated_by = request.user
            batch.quantity_attached += 1
            update_fields = ["quantity_attached"]
            if previous_status == LabelIdentifier.Status.UNUSED:
                batch.quantity_unused = max(0, batch.quantity_unused - 1)
                update_fields.append("quantity_unused")
            batch.save(update_fields=update_fields)
        item.save(update_fields=("status", "activated_at", "activated_by"))
        LabelAuditEvent.objects.create(
            batch=item.batch,
            identifier=item,
            actor=request.user,
            action=action,
            previous_status=previous_status,
            new_status=new_status,
            quantity=1,
            reason=reason,
        )
        return Response({
            "identifier": item.identifier,
            "status": item.status,
            "product": {
                "id": item.product_id,
                "name": item.product.name,
            },
        })


class StaffLabelResolve(StaffApiMixin, APIView):
    def post(self, request):
        code = str(request.data.get("code", "")).strip()
        if not code:
            raise ValidationError({"code": "Enter or scan a barcode or QR code."})
        individual_code_types = (
            LabelBatch.CodeType.INDIVIDUAL_QR,
            LabelBatch.CodeType.BOTH,
        )
        item = (
            LabelIdentifier.objects.select_related("batch", "product")
            .filter(
                Q(identifier=code) | Q(qr_payload=code),
                batch__code_type__in=individual_code_types,
            )
            .first()
        )
        if item:
            return Response({
                "type": "individual",
                "identifier": item.identifier,
                "status": item.status,
                "batch": item.batch.reference,
                "batch_number": item.batch_number,
                "expiry_date": item.expiry_date,
                "product": label_product_row(item.product),
            })
        product = (
            Product.objects.filter(
                Q(barcode=code) | Q(sku=code) | Q(slug=code)
            ).distinct().first()
        )
        if product:
            return Response({
                "type": "product",
                "identifier": f"KALITUSI:PRODUCT:{product.slug}",
                "status": "registered",
                "product": label_product_row(product),
            })
        item = (
            LabelIdentifier.objects.select_related("batch", "product")
            .filter(
                barcode_payload=code,
                batch__code_type__in=individual_code_types,
            )
            .first()
        )
        if item:
            return Response({
                "type": "individual",
                "identifier": item.identifier,
                "status": item.status,
                "batch": item.batch.reference,
                "batch_number": item.batch_number,
                "expiry_date": item.expiry_date,
                "product": label_product_row(item.product),
            })
        product_label = (
            LabelIdentifier.objects.select_related("product")
            .filter(
                Q(qr_payload=code) | Q(barcode_payload=code),
                batch__code_type__in=(
                    LabelBatch.CodeType.BARCODE,
                    LabelBatch.CodeType.PRODUCT_QR,
                ),
            )
            .first()
        )
        if product_label:
            product = product_label.product
            return Response({
                "type": "product",
                "identifier": f"KALITUSI:PRODUCT:{product.slug}",
                "status": "registered",
                "product": label_product_row(product),
            })
        raise ValidationError({"code": "No registered product or label identifier matches this code."})


def label_product_row(product):
    return {
        "id": product.pk,
        "name": product.name,
        "slug": product.slug,
        "sku": product.sku,
        "barcode": product.barcode,
        "category_name": getattr(product.category, "name", ""),
        "price_ugx": product.price_ugx,
        "image_url": product.image_url,
        "unit_of_measure": product.unit_of_measure,
        "description": product.description,
    }


class StaffLabelPdf(StaffApiMixin, APIView):
    def get(self, request, pk):
        batch = (
            LabelBatch.objects.select_related("product")
            .prefetch_related("identifiers")
            .filter(pk=pk)
            .first()
        )
        if not batch:
            return Response({"detail": "Label batch not found."}, status=status.HTTP_404_NOT_FOUND)

        output = BytesIO()
        pdf = canvas.Canvas(output, pagesize=A4)
        page_width, page_height = A4
        width = float(batch.label_width_mm) * 72 / 25.4
        height = float(batch.label_height_mm) * 72 / 25.4
        margin_x = 18
        margin_y = 18
        columns = max(1, int((page_width - 2 * margin_x) // width))
        rows = max(1, int((page_height - 2 * margin_y) // height))
        per_page = columns * rows
        col = 0
        row = 0
        for index, item in enumerate(batch.identifiers.all()):
            if index and index % per_page == 0:
                pdf.showPage()
                col = 0
                row = 0
            x = margin_x + col * width
            y = page_height - margin_y - (row + 1) * height

            pdf.setLineWidth(0.25)
            pdf.rect(x, y, width, height)
            pdf.setFont("Helvetica-Bold", max(6, min(9, height * 0.11)))
            pdf.drawString(x + 4, y + height - 11, batch.product.name[:40])
            pdf.setFont("Helvetica", max(5, min(8, height * 0.09)))
            pdf.drawRightString(x + width - 4, y + height - 11, f"UGX {batch.displayed_price_ugx:,}")
            if batch.product.sku:
                pdf.drawString(x + 4, y + height - 21, f"SKU: {batch.product.sku}")

            code_y = y + 5
            code_h = max(12, height - 28)
            if batch.code_type in (
                LabelBatch.CodeType.PRODUCT_QR,
                LabelBatch.CodeType.INDIVIDUAL_QR,
                LabelBatch.CodeType.BOTH,
            ):
                qr_widget = qr.QrCodeWidget(item.qr_payload)
                bounds = qr_widget.getBounds()
                qr_width = bounds[2] - bounds[0]
                qr_height = bounds[3] - bounds[1]
                drawing = Drawing(code_h, code_h)
                drawing.scale(code_h / qr_width, code_h / qr_height)
                drawing.add(qr_widget)
                drawing.drawOn(pdf, x + width - code_h - 4, code_y)
            if batch.code_type in (
                LabelBatch.CodeType.BARCODE,
                LabelBatch.CodeType.BOTH,
            ):
                barcode = code128.Code128(
                    item.barcode_payload,
                    barHeight=max(10, height * 0.20),
                    barWidth=0.25,
                )
                barcode_width = min(width - code_h - 12, barcode.width)
                barcode.drawOn(pdf, x + 4, code_y)

            col += 1
            if col >= columns:
                col = 0
                row += 1
        pdf.save()
        output.seek(0)
        response = HttpResponse(output.getvalue(), content_type="application/pdf")
        response["Content-Disposition"] = (
            f'attachment; filename="{batch.reference}-labels.pdf"'
        )
        return response
