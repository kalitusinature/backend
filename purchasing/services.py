from decimal import Decimal, ROUND_HALF_UP
from uuid import uuid4

from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from .models import (
    CashFinanceAccount,
    CashFinanceTransaction,
    FinanceAccount,
    GoodsReceipt,
    GoodsReceiptLine,
    JournalEntry,
    JournalLine,
    PaymentAllocation,
    PurchaseApproval,
    PurchaseAuditLog,
    PurchaseOrder,
    PurchaseOrderLine,
    PurchaseReturn,
    PurchasingItem,
    PurchasingSettings,
    StockMovement,
    SupplierCreditNote,
    SupplierInvoice,
    SupplierPayment,
    InventoryStockBalance,
    InventoryStockBatch,
    InventoryStockMovement,
    InventoryLocation,
    Recipe,
    RecipeCostHistory,
    UnitConversion,
)

CENT = Decimal("0.01")
ZERO = Decimal("0.00")


def generate_purchasing_item_sku(name, item_type=PurchasingItem.ItemType.STOCK):
    item_prefix = "SRV" if item_type == PurchasingItem.ItemType.SERVICE else "INV"
    for _ in range(5):
        sku = f"{item_prefix}-{uuid4().hex[:6].upper()}"
        if not PurchasingItem.objects.filter(sku__iexact=sku).exists():
            return sku
    raise ValidationError({"sku": "Could not generate a unique item code. Please try again."})


def purchasing_settings():
    try:
        return PurchasingSettings.objects.select_related(
            "inventory_account",
            "grni_account",
            "payable_account",
            "cash_account",
            "bank_account",
            "expense_account",
            "tax_asset_account",
            "sales_revenue_account",
            "accounts_receivable_account",
            "sales_tax_liability_account",
            "cogs_account",
        ).get(pk=1)
    except PurchasingSettings.DoesNotExist as error:
        raise ValidationError(
            {"detail": "Purchasing finance accounts have not been configured."}
        ) from error


def cash_finance_account_for_payment_method(method, finance_account_id=None):
    kind_by_method = {
        "cash": CashFinanceAccount.AccountKind.CASH,
        "card_at_counter": CashFinanceAccount.AccountKind.BANK,
        "bank_transfer": CashFinanceAccount.AccountKind.BANK,
        "mobile_money": CashFinanceAccount.AccountKind.MOBILE_MONEY,
        "mtn_mobile_money": CashFinanceAccount.AccountKind.MOBILE_MONEY,
        "airtel_money": CashFinanceAccount.AccountKind.MOBILE_MONEY,
        "card": CashFinanceAccount.AccountKind.BANK,
        "other": CashFinanceAccount.AccountKind.OTHER,
    }
    kind = kind_by_method.get(method)
    if not kind:
        raise ValidationError(
            {"method": "This payment method has no financial account mapping."}
        )
    if method == "other" and finance_account_id is not None:
        kind = None

    if finance_account_id is None and kind in (
        CashFinanceAccount.AccountKind.CASH,
        CashFinanceAccount.AccountKind.BANK,
    ):
        settings = purchasing_settings()
        finance_account_id = (
            settings.cash_account_id
            if kind == CashFinanceAccount.AccountKind.CASH
            else settings.bank_account_id
        )

    accounts = CashFinanceAccount.objects.filter(
        is_active=True,
        finance_account__is_active=True,
    ).select_related("finance_account")
    if kind is not None:
        accounts = accounts.filter(kind=kind)
    if finance_account_id is not None:
        accounts = accounts.filter(finance_account_id=finance_account_id)

    matching_accounts = list(accounts)
    if not matching_accounts:
        account_kind = (
            CashFinanceAccount.AccountKind(kind).label.lower()
            if kind is not None
            else "selected financial"
        )
        raise ValidationError(
            {
                "cash_account": (
                    "Configure an active "
                    f"{account_kind} account "
                    "before recording this payment."
                )
            }
        )
    if len(matching_accounts) > 1:
        raise ValidationError(
            {
                "cash_account": (
                    "More than one active account matches this payment method. "
                    "Configure a single matching account to avoid misrouting payments."
                )
            }
        )
    return matching_accounts[0]


def record_cash_finance_transaction(
    *,
    account,
    transaction_type,
    idempotency_key,
    transaction_date,
    description,
    amount,
    actor,
    related_party="",
    department=None,
    journal_entry=None,
):
    existing = CashFinanceTransaction.objects.filter(
        idempotency_key=idempotency_key
    ).first()
    if existing:
        return existing
    if amount <= 0:
        raise ValidationError(
            {"amount_ugx": "The transaction amount must be greater than zero."}
        )

    incoming_types = {
        CashFinanceTransaction.TransactionType.RECEIPT,
        CashFinanceTransaction.TransactionType.DEPOSIT,
        CashFinanceTransaction.TransactionType.TRANSFER_IN,
    }
    net = amount if transaction_type in incoming_types else -amount
    return CashFinanceTransaction.objects.create(
        account=account,
        transaction_type=transaction_type,
        idempotency_key=idempotency_key,
        transaction_date=transaction_date,
        description=description[:240],
        amount_ugx=amount,
        net_ugx=net,
        department=department,
        related_party=related_party[:160],
        created_by=actor,
        journal_entry=journal_entry,
    )


def get_main_inventory_location():
    location = InventoryLocation.objects.filter(code="MAIN").first()
    if location:
        return location

    location = InventoryLocation.objects.filter(name="Main Store").first()
    if location:
        location.code = "MAIN"
        location.save(update_fields=("code",))
        return location

    try:
        with transaction.atomic():
            return InventoryLocation.objects.create(
                name="Main Store",
                code="MAIN",
                location_type="store",
            )
    except IntegrityError:
        location = InventoryLocation.objects.filter(code="MAIN").first()
        if location:
            return location
        location = InventoryLocation.objects.filter(name="Main Store").first()
        if location:
            location.code = "MAIN"
            location.save(update_fields=("code",))
            return location
        raise


def audit(actor, object_type, object_id, action, details=None):
    PurchaseAuditLog.objects.create(
        actor=actor,
        object_type=object_type,
        object_id=object_id,
        action=action,
        details=details or {},
    )


def recipe_cost_components(recipe):
    rows = []
    batch_ingredient_total = ZERO
    for ingredient in recipe.ingredients.select_related("item").order_by("item_id"):
        quantity = recipe_quantity_in_item_units(
            ingredient.quantity,
            ingredient.unit_of_measure,
            ingredient.item.unit_of_measure,
        )
        combined_wastage = (
            (Decimal("1") + recipe.wastage_percent / Decimal("100"))
            * (Decimal("1") + ingredient.wastage_percent / Decimal("100"))
            - Decimal("1")
        )
        quantity *= Decimal("1") + combined_wastage
        line_cost = (quantity * ingredient.item.average_unit_cost_ugx).quantize(
            CENT, rounding=ROUND_HALF_UP
        )
        batch_ingredient_total += line_cost
        rows.append(
            {
                "item_id": ingredient.item_id,
                "item": ingredient.item.name,
                "quantity": str(ingredient.quantity),
                "unit": ingredient.unit_of_measure,
                "wastage_percent": str(ingredient.wastage_percent),
                "unit_cost_ugx": str(ingredient.item.average_unit_cost_ugx),
                "total_cost_ugx": str(line_cost),
            }
        )
    ingredient_total = (
        batch_ingredient_total / recipe.serving_size
    ).quantize(CENT, rounding=ROUND_HALF_UP)
    other_cost = recipe.other_cost_ugx.quantize(CENT, rounding=ROUND_HALF_UP)
    return rows, ingredient_total, other_cost, (ingredient_total + other_cost).quantize(
        CENT, rounding=ROUND_HALF_UP
    )


def recipe_quantity_in_item_units(quantity, source_unit, target_unit):
    if source_unit.strip().casefold() == target_unit.strip().casefold():
        return Decimal(quantity)
    conversion = UnitConversion.objects.filter(
        from_unit__code__iexact=source_unit.strip(),
        to_unit__code__iexact=target_unit.strip(),
    ).first()
    if conversion:
        return Decimal(quantity) * conversion.factor
    reverse = UnitConversion.objects.filter(
        from_unit__code__iexact=target_unit.strip(),
        to_unit__code__iexact=source_unit.strip(),
    ).first()
    if reverse:
        return Decimal(quantity) / reverse.factor
    raise ValidationError(
        {
            "unit": (
                f"No inventory conversion exists from {source_unit} to {target_unit}."
            )
        }
    )


def record_recipe_cost_changes(
    item, actor=None, reason="ingredient_cost_changed", recipe_id=None
):
    recipes = Recipe.objects.filter(ingredients__item=item).distinct().prefetch_related(
        "ingredients__item"
    )
    if recipe_id:
        recipes = recipes.filter(pk=recipe_id)
    for recipe in recipes:
        snapshot, ingredient_cost, other_cost, total_cost = recipe_cost_components(
            recipe
        )
        previous = recipe.cost_history.order_by("-created_at", "-id").first()
        if previous and (
            previous.cost_snapshot == snapshot
            and previous.other_cost_ugx == other_cost
        ):
            continue
        RecipeCostHistory.objects.create(
            recipe=recipe,
            ingredient_cost_ugx=ingredient_cost,
            other_cost_ugx=other_cost,
            total_cost_ugx=total_cost,
            cost_snapshot=snapshot,
            reason=reason,
            recorded_by=actor,
        )


def sync_recipe_availability_for_item(item):
    recipes = Recipe.objects.filter(
        is_active=True,
        product__recipe_enabled=True,
        auto_unavailable_when_insufficient=True,
        ingredients__item=item,
    ).distinct().prefetch_related("ingredients__item")
    product_model = Recipe._meta.get_field("product").remote_field.model
    for recipe in recipes:
        insufficient = False
        ingredients = list(recipe.ingredients.select_related("item"))
        for ingredient in ingredients:
            required = recipe_quantity_in_item_units(
                ingredient.quantity,
                ingredient.unit_of_measure,
                ingredient.item.unit_of_measure,
            ) / recipe.serving_size * (
                Decimal("1")
                + recipe.wastage_percent / Decimal("100")
            ) * (
                Decimal("1")
                + ingredient.wastage_percent / Decimal("100")
            )
            balance = InventoryStockBalance.objects.filter(
                item_id=ingredient.item_id, location__code="MAIN"
            ).first()
            available = (
                balance.quantity_on_hand
                if balance
                else ingredient.item.quantity_on_hand
            )
            if available < required:
                insufficient = True
                break
        if not ingredients:
            insufficient = True
        if insufficient:
            product_model.objects.filter(
                pk=recipe.product_id, is_available=True
            ).update(is_available=False)


@transaction.atomic
def post_inventory_movement(
    *,
    item,
    location,
    movement_type,
    quantity_in=Decimal("0"),
    quantity_out=Decimal("0"),
    unit_cost_ugx=Decimal("0"),
    reason="",
    actor,
    approved_by=None,
    source_type="",
    source_id="",
    idempotency_key="",
    batch=None,
    consumed_product=None,
    supplier=None,
    department="",
    reversal_of=None,
):
    item = PurchasingItem.objects.select_for_update().get(pk=item.pk)
    if idempotency_key:
        existing = InventoryStockMovement.objects.filter(
            idempotency_key=idempotency_key
        ).first()
        if existing:
            if (
                existing.item_id != item.pk
                or existing.location_id != location.pk
                or existing.movement_type != movement_type
                or existing.quantity_in != Decimal(quantity_in)
                or existing.quantity_out != Decimal(quantity_out)
                or existing.reason != reason
                or existing.department != str(department)[:120]
                or existing.reversal_of_id != getattr(reversal_of, "pk", None)
            ):
                raise ValidationError(
                    {"idempotency_key": "This request key was already used for a different movement."}
                )
            return existing
    balance, _ = InventoryStockBalance.objects.select_for_update().get_or_create(
        item=item,
        location=location,
        defaults={"quantity_on_hand": Decimal("0"), "average_unit_cost_ugx": Decimal("0")},
    )
    quantity_in = Decimal(quantity_in)
    quantity_out = Decimal(quantity_out)
    if quantity_in and quantity_out:
        raise ValidationError({"detail": "A movement cannot contain both quantity in and quantity out."})
    fefo_allocated = False
    if quantity_out and batch is None:
        fefo_batches = list(
            InventoryStockBatch.objects.select_for_update()
            .filter(
                item=item,
                location=location,
                quantity_remaining__gt=0,
            )
            .exclude(expiry_date=None)
            .order_by("expiry_date", "received_at", "id")
        )
        if fefo_batches:
            available = sum(
                (row.quantity_remaining for row in fefo_batches),
                Decimal("0"),
            )
            if available >= quantity_out:
                remaining = quantity_out
                batch = fefo_batches[0]
                for fefo_batch in fefo_batches:
                    if remaining <= 0:
                        break
                    deducted = min(fefo_batch.quantity_remaining, remaining)
                    fefo_batch.quantity_remaining -= deducted
                    fefo_batch.save(update_fields=("quantity_remaining",))
                    remaining -= deducted
                fefo_allocated = True
    if batch and not fefo_allocated:
        batch = InventoryStockBatch.objects.select_for_update().get(pk=batch.pk)
        if batch.item_id != item.pk or batch.location_id != location.pk:
            raise ValidationError(
                {"batch": "The selected batch does not belong to this item and location."}
            )
        if quantity_out > batch.quantity_remaining:
            raise ValidationError({"batch": "The issue exceeds the batch quantity remaining."})
        batch.quantity_remaining += quantity_in - quantity_out
        batch.save(update_fields=("quantity_remaining",))
    previous = balance.quantity_on_hand
    if previous == 0 and item.quantity_on_hand > 0:
        existing_location_balances = InventoryStockBalance.objects.filter(item=item).count()
        if existing_location_balances == 1:
            previous = item.quantity_on_hand
    next_quantity = previous + quantity_in - quantity_out
    if next_quantity < 0:
        raise ValidationError({"detail": f"Insufficient stock for {item.name}."})

    low_stock_alert = False
    out_of_stock_alert = False
    if item.reorder_level > 0:
        if next_quantity > item.reorder_level:
            balance.low_stock_alert_active = False
        elif not balance.low_stock_alert_active:
            balance.low_stock_alert_active = True
            low_stock_alert = next_quantity > 0
    if next_quantity > 0:
        balance.out_of_stock_alert_active = False
    elif not balance.out_of_stock_alert_active:
        balance.out_of_stock_alert_active = True
        out_of_stock_alert = True

    previous_item_cost = item.average_unit_cost_ugx
    if quantity_in:
        previous_value = previous * balance.average_unit_cost_ugx
        incoming_value = quantity_in * Decimal(unit_cost_ugx)
        balance.average_unit_cost_ugx = (
            (previous_value + incoming_value) / next_quantity
            if next_quantity
            else Decimal(unit_cost_ugx)
        ).quantize(CENT, rounding=ROUND_HALF_UP)
    balance.quantity_on_hand = next_quantity
    balance.save(
        update_fields=(
            "quantity_on_hand",
            "average_unit_cost_ugx",
            "low_stock_alert_active",
            "out_of_stock_alert_active",
            "updated_at",
        )
    )
    item_balances = list(InventoryStockBalance.objects.filter(item=item))
    item.quantity_on_hand = sum(
        (row.quantity_on_hand for row in item_balances), Decimal("0")
    )
    if item.quantity_on_hand:
        inventory_value = sum(
            (
                row.quantity_on_hand * row.average_unit_cost_ugx
                for row in item_balances
            ),
            Decimal("0"),
        )
        item.average_unit_cost_ugx = (
            inventory_value / item.quantity_on_hand
        ).quantize(CENT, rounding=ROUND_HALF_UP)
    else:
        item.average_unit_cost_ugx = balance.average_unit_cost_ugx
    item.save(update_fields=("quantity_on_hand", "average_unit_cost_ugx", "updated_at"))

    total_value = (quantity_in or quantity_out) * Decimal(unit_cost_ugx)
    movement = InventoryStockMovement.objects.create(
        item=item,
        consumed_product=consumed_product,
        location=location,
        movement_type=movement_type,
        quantity_in=quantity_in,
        quantity_out=quantity_out,
        previous_balance=previous,
        new_balance=next_quantity,
        unit_cost_ugx=Decimal(unit_cost_ugx),
        total_value_ugx=total_value.quantize(CENT, rounding=ROUND_HALF_UP),
        source_type=source_type,
        source_id=str(source_id or idempotency_key),
        idempotency_key=idempotency_key,
        department=str(department)[:120],
        supplier=supplier,
        batch=batch,
        reversal_of=reversal_of,
        reason=reason,
        created_by=actor,
        approved_by=approved_by,
    )
    if not movement.source_type:
        movement.source_type = "manual"
    if not movement.source_id:
        movement.source_id = movement.reference
    movement.save(update_fields=("source_type", "source_id"))
    if low_stock_alert or out_of_stock_alert:
        from core.push_notifications import notify_inventory_threshold

        alert_type = "out_of_stock" if out_of_stock_alert else "low_stock"
        transaction.on_commit(
            lambda: notify_inventory_threshold(
                item,
                location,
                next_quantity,
                alert_type,
                f"inventory-{alert_type}-{balance.pk}-{movement.pk}",
            ),
            robust=True,
        )
    if quantity_in and item.average_unit_cost_ugx != previous_item_cost:
        record_recipe_cost_changes(item, actor=actor)
    sync_recipe_availability_for_item(item)

    financially_accounted_elsewhere = source_type in (
        "goods_receipt",
        "purchase_return",
        "transfer",
        "external_order",
    )
    if (
        not financially_accounted_elsewhere
        and movement.total_value_ugx > 0
        and (
            quantity_out
            or movement_type
            in (
                InventoryStockMovement.MovementType.ADJUSTMENT,
                InventoryStockMovement.MovementType.POSITIVE_ADJUSTMENT,
                InventoryStockMovement.MovementType.NEGATIVE_ADJUSTMENT,
                InventoryStockMovement.MovementType.PHYSICAL_CORRECTION,
                InventoryStockMovement.MovementType.CUSTOMER_RETURN,
                InventoryStockMovement.MovementType.REVERSAL,
            )
        )
    ):
        settings = purchasing_settings()
        expense_account = item.expense_account or settings.expense_account
        inventory_account = settings.inventory_account
        if quantity_out:
            create_journal_entry(
                source_type=JournalEntry.SourceType.INVENTORY_MOVEMENT,
                source_id=movement.pk,
                entry_date=timezone.localdate(),
                memo=f"Inventory movement {movement.reference}",
                actor=actor,
                entries=[
                    (expense_account, movement.total_value_ugx, ZERO, reason or "Inventory issue"),
                    (inventory_account, ZERO, movement.total_value_ugx, "Inventory issued"),
                ],
            )
        elif quantity_in and movement_type in (
            InventoryStockMovement.MovementType.ADJUSTMENT,
            InventoryStockMovement.MovementType.POSITIVE_ADJUSTMENT,
            InventoryStockMovement.MovementType.NEGATIVE_ADJUSTMENT,
            InventoryStockMovement.MovementType.PHYSICAL_CORRECTION,
        ):
            create_journal_entry(
                source_type=JournalEntry.SourceType.INVENTORY_MOVEMENT,
                source_id=movement.pk,
                entry_date=timezone.localdate(),
                memo=f"Inventory adjustment {movement.reference}",
                actor=actor,
                entries=[
                    (inventory_account, movement.total_value_ugx, ZERO, "Inventory adjustment increase"),
                    (expense_account, ZERO, movement.total_value_ugx, reason or "Adjustment gain"),
                ],
            )
        elif quantity_in and movement_type == InventoryStockMovement.MovementType.CUSTOMER_RETURN:
            create_journal_entry(
                source_type=JournalEntry.SourceType.INVENTORY_MOVEMENT,
                source_id=movement.pk,
                entry_date=timezone.localdate(),
                memo=f"Customer return {movement.reference}",
                actor=actor,
                entries=[
                    (inventory_account, movement.total_value_ugx, ZERO, "Customer return to inventory"),
                    (expense_account, ZERO, movement.total_value_ugx, "Reverse returned goods cost"),
                ],
            )
        elif quantity_in and movement_type == InventoryStockMovement.MovementType.REVERSAL:
            settings = purchasing_settings()
            expense_account = item.expense_account or settings.expense_account
            create_journal_entry(
                source_type=JournalEntry.SourceType.INVENTORY_MOVEMENT,
                source_id=movement.pk,
                entry_date=timezone.localdate(),
                memo=f"Inventory movement reversal {movement.reference}",
                actor=actor,
                entries=[
                    (settings.inventory_account, movement.total_value_ugx, ZERO, "Restore reversed inventory"),
                    (expense_account, ZERO, movement.total_value_ugx, "Reverse inventory issue expense"),
                ],
            )
    return movement


def create_journal_entry(
    *,
    source_type,
    source_id,
    entry_date,
    memo,
    actor,
    entries,
    reversal_of=None,
):
    normalized = [
        (account, Decimal(debit), Decimal(credit), description)
        for account, debit, credit, description in entries
        if Decimal(debit) or Decimal(credit)
    ]
    debit_total = sum((entry[1] for entry in normalized), ZERO).quantize(CENT)
    credit_total = sum((entry[2] for entry in normalized), ZERO).quantize(CENT)
    if not normalized or debit_total <= 0 or debit_total != credit_total:
        raise ValidationError({"detail": "Accounting entry is not balanced."})
    if JournalEntry.objects.filter(source_type=source_type, source_id=source_id).exists():
        raise ValidationError({"detail": "This transaction has already been posted."})

    entry = JournalEntry.objects.create(
        source_type=source_type,
        source_id=source_id,
        entry_date=entry_date,
        memo=memo[:240],
        created_by=actor,
        reversal_of=reversal_of,
    )
    JournalLine.objects.bulk_create(
        [
            JournalLine(
                entry=entry,
                account=account,
                debit_ugx=debit.quantize(CENT),
                credit_ugx=credit.quantize(CENT),
                description=description[:200],
            )
            for account, debit, credit, description in normalized
        ]
    )
    return entry


@transaction.atomic
def submit_purchase_order(purchase_order_id, actor):
    order = PurchaseOrder.objects.select_for_update().get(pk=purchase_order_id)
    if order.status not in (PurchaseOrder.Status.DRAFT, PurchaseOrder.Status.REJECTED):
        raise ValidationError({"detail": "Only draft or rejected orders can be submitted."})
    if not order.items.exists():
        raise ValidationError({"detail": "Add at least one item before submitting."})

    settings = purchasing_settings()
    order.status = (
        PurchaseOrder.Status.PENDING_APPROVAL
        if order.total_amount_ugx > settings.approval_threshold_ugx
        else PurchaseOrder.Status.APPROVED
    )
    order.save(update_fields=("status", "updated_at"))
    if order.status == PurchaseOrder.Status.APPROVED:
        PurchaseApproval.objects.create(
            purchase_order=order,
            decision=PurchaseApproval.Decision.APPROVED,
            notes="Automatically approved under the configured threshold.",
            decided_by=actor,
        )
    audit(actor, "purchase_order", order.pk, "submitted", {"status": order.status})
    return order


@transaction.atomic
def decide_purchase_order(purchase_order_id, actor, decision, notes=""):
    order = PurchaseOrder.objects.select_for_update().get(pk=purchase_order_id)
    if order.status != PurchaseOrder.Status.PENDING_APPROVAL:
        raise ValidationError({"detail": "This order is not awaiting approval."})
    if decision not in (PurchaseApproval.Decision.APPROVED, PurchaseApproval.Decision.REJECTED):
        raise ValidationError({"decision": "Choose approve or reject."})

    PurchaseApproval.objects.create(
        purchase_order=order,
        decision=decision,
        notes=notes,
        decided_by=actor,
    )
    order.status = (
        PurchaseOrder.Status.APPROVED
        if decision == PurchaseApproval.Decision.APPROVED
        else PurchaseOrder.Status.REJECTED
    )
    order.save(update_fields=("status", "updated_at"))
    audit(actor, "purchase_order", order.pk, decision, {"notes": notes})
    return order


@transaction.atomic
def mark_purchase_order_ordered(purchase_order_id, actor):
    order = PurchaseOrder.objects.select_for_update().get(pk=purchase_order_id)
    if order.status != PurchaseOrder.Status.APPROVED:
        raise ValidationError({"detail": "Only approved purchase orders can be marked ordered."})
    order.status = PurchaseOrder.Status.ORDERED
    order.save(update_fields=("status", "updated_at"))
    audit(actor, "purchase_order", order.pk, "ordered")
    return order


@transaction.atomic
def confirm_goods_receipt(receipt_id, actor):
    receipt = GoodsReceipt.objects.select_for_update().select_related(
        "purchase_order__supplier"
    ).get(pk=receipt_id)
    if receipt.status != GoodsReceipt.Status.DRAFT:
        raise ValidationError({"detail": "Only draft goods receipts can be confirmed."})
    order = PurchaseOrder.objects.select_for_update().get(pk=receipt.purchase_order_id)
    settings = purchasing_settings()
    journal_amounts = {}
    receipt_lines = list(
        receipt.items.select_related("purchase_order_line__item").order_by("id")
    )
    if not receipt_lines:
        raise ValidationError({"detail": "Add received items before confirming."})

    for receipt_line in receipt_lines:
        order_line = PurchaseOrderLine.objects.select_for_update().get(
            pk=receipt_line.purchase_order_line_id
        )
        if order_line.purchase_order_id != order.id:
            raise ValidationError({"detail": "Receipt line belongs to a different order."})
        accepted = receipt_line.accepted_quantity
        remaining = order_line.quantity - order_line.received_quantity
        if receipt_line.quantity_received > remaining:
            raise ValidationError(
                {
                    "detail": (
                        f"Received quantity exceeds the remaining order quantity for "
                        f"{order_line.item.name}."
                    )
                }
            )
        order_line.received_quantity += accepted
        order_line.save(update_fields=("received_quantity",))
        if accepted <= 0:
            continue

        item = PurchasingItem.objects.select_for_update().get(
            pk=order_line.item_id
        )
        value = (accepted * receipt_line.unit_cost_ugx).quantize(
            CENT, rounding=ROUND_HALF_UP
        )
        if item.item_type == PurchasingItem.ItemType.STOCK:
            StockMovement.objects.create(
                item=item,
                movement_type=StockMovement.MovementType.RECEIPT,
                quantity=accepted,
                unit_cost_ugx=receipt_line.unit_cost_ugx,
                receipt_line=receipt_line,
            )
            location = get_main_inventory_location()
            batch = None
            if receipt_line.batch_number or receipt_line.expiry_date:
                batch = InventoryStockBatch.objects.create(
                    item=item,
                    location=location,
                    batch_number=(
                        receipt_line.batch_number
                        or f"{receipt.number}-{receipt_line.pk}"
                    ),
                    expiry_date=receipt_line.expiry_date,
                    quantity_remaining=ZERO,
                    unit_cost_ugx=receipt_line.unit_cost_ugx,
                    supplier=order.supplier,
                )
            post_inventory_movement(
                item=item,
                location=location,
                movement_type=InventoryStockMovement.MovementType.RECEIPT,
                quantity_in=accepted,
                unit_cost_ugx=receipt_line.unit_cost_ugx,
                reason=f"Goods receipt {receipt.number}",
                actor=actor,
                approved_by=actor,
                source_type="goods_receipt",
                source_id=str(receipt.id),
                idempotency_key=f"receipt:{receipt.id}:{receipt_line.id}",
                supplier=order.supplier,
                batch=batch,
            )
            debit_account = settings.inventory_account
        else:
            debit_account = item.expense_account or settings.expense_account

        journal_amounts[debit_account] = (
            journal_amounts.get(debit_account, ZERO) + value
        )

    receipt.status = GoodsReceipt.Status.CONFIRMED
    receipt.confirmed_at = timezone.now()
    receipt.save(update_fields=("status", "confirmed_at"))

    lines = [
        (account, amount, ZERO, f"Goods received for {receipt.number}")
        for account, amount in journal_amounts.items()
    ]
    total_value = sum(journal_amounts.values(), ZERO)
    if total_value:
        lines.append(
            (
                settings.grni_account,
                ZERO,
                total_value,
                f"Goods received for {receipt.number}",
            )
        )
        create_journal_entry(
            source_type=JournalEntry.SourceType.GOODS_RECEIPT,
            source_id=receipt.pk,
            entry_date=receipt.received_date,
            memo=f"Goods received: {receipt.number}",
            actor=actor,
            entries=lines,
        )

    order_lines = list(order.items.all())
    if order_lines and all(line.received_quantity >= line.quantity for line in order_lines):
        order.status = PurchaseOrder.Status.FULLY_RECEIVED
    elif any(line.received_quantity > 0 for line in order_lines):
        order.status = PurchaseOrder.Status.PARTIALLY_RECEIVED
    order.save(update_fields=("status", "updated_at"))
    audit(
        actor,
        "goods_receipt",
        receipt.pk,
        "confirmed",
        {"purchase_order": order.number, "accepted_value_ugx": str(total_value)},
    )
    audit(actor, "purchase_order", order.pk, "goods_received", {"receipt": receipt.number})
    return receipt


@transaction.atomic
def post_supplier_invoice(invoice_id, actor):
    invoice = SupplierInvoice.objects.select_for_update().get(pk=invoice_id)
    if invoice.status != SupplierInvoice.Status.DRAFT:
        raise ValidationError({"detail": "Only draft supplier invoices can be posted."})
    if not invoice.items.exists() or invoice.total_ugx <= 0:
        raise ValidationError({"detail": "Add invoice items and a positive total before posting."})
    linked_receipts = list(invoice.goods_receipts.all())
    if any(receipt.status != GoodsReceipt.Status.CONFIRMED for receipt in linked_receipts):
        raise ValidationError(
            {"goods_receipts": "Only confirmed goods receipts may be invoiced."}
        )
    already_invoiced_receipts = invoice.goods_receipts.filter(
        supplier_invoices__posted_at__isnull=False
    ).exclude(supplier_invoices=invoice)
    if already_invoiced_receipts.exists():
        raise ValidationError(
            {
                "goods_receipts": (
                    "A linked goods receipt has already been invoiced. "
                    "Remove duplicate receipt links before posting."
                )
            }
        )
    settings = purchasing_settings()
    entries = []
    debit_amounts = {}
    for line in invoice.items.select_related("item"):
        if (
            not linked_receipts
            and line.item
            and line.item.item_type == PurchasingItem.ItemType.STOCK
        ):
            raise ValidationError(
                {
                    "goods_receipts": (
                        "Stock invoices must be linked to a confirmed goods receipt."
                    )
                }
            )
        debit_account = (
            settings.grni_account
            if linked_receipts
            else (
                line.item.expense_account
                if line.item and line.item.expense_account
                else settings.expense_account
            )
        )
        line_net = line.subtotal_ugx - line.discount_ugx
        debit_amounts[debit_account] = (
            debit_amounts.get(debit_account, ZERO) + line_net
        )
    entries.extend(
        (account, amount, ZERO, "Supplier invoice accrual")
        for account, amount in debit_amounts.items()
        if amount
    )
    if invoice.tax_ugx:
        entries.append(
            (settings.tax_asset_account, invoice.tax_ugx, ZERO, "Recoverable purchase tax")
        )
    entries.append(
        (settings.payable_account, ZERO, invoice.total_ugx, "Supplier payable")
    )
    create_journal_entry(
        source_type=JournalEntry.SourceType.SUPPLIER_INVOICE,
        source_id=invoice.pk,
        entry_date=invoice.invoice_date,
        memo=f"Supplier invoice {invoice.supplier_invoice_number}",
        actor=actor,
        entries=entries,
    )
    invoice.status = SupplierInvoice.Status.UNPAID
    invoice.posted_at = timezone.now()
    invoice.save(update_fields=("status", "posted_at"))
    audit(actor, "supplier_invoice", invoice.pk, "posted")
    return invoice


@transaction.atomic
def post_supplier_payment(payment_id, actor):
    payment = SupplierPayment.objects.select_for_update().get(pk=payment_id)
    if payment.reversed_at:
        raise ValidationError({"detail": "A reversed payment cannot be posted."})
    allocations = list(
        payment.allocations.select_related("invoice").select_for_update()
    )
    if not allocations:
        raise ValidationError({"detail": "Allocate this payment to at least one invoice."})
    allocation_total = sum((row.amount_ugx for row in allocations), ZERO)
    if allocation_total != payment.amount_ugx:
        raise ValidationError({"detail": "Payment allocations must equal the payment amount."})

    payable = purchasing_settings().payable_account
    for allocation in allocations:
        invoice = SupplierInvoice.objects.select_for_update().get(
            pk=allocation.invoice_id
        )
        if invoice.supplier_id != payment.supplier_id or invoice.status in (
            SupplierInvoice.Status.DRAFT,
            SupplierInvoice.Status.CANCELLED,
        ):
            raise ValidationError({"detail": "Payment allocation has an invalid invoice."})
        paid = invoice.payment_allocations.filter(
            payment__reversed_at__isnull=True
        ).exclude(payment=payment).aggregate(total=Sum("amount_ugx"))["total"] or ZERO
        credited = invoice.credit_notes.aggregate(total=Sum("amount_ugx"))["total"] or ZERO
        if allocation.amount_ugx > invoice.total_ugx - paid - credited:
            raise ValidationError(
                {"detail": f"Payment exceeds the balance on invoice {invoice.supplier_invoice_number}."}
            )

    entry = create_journal_entry(
        source_type=JournalEntry.SourceType.SUPPLIER_PAYMENT,
        source_id=payment.pk,
        entry_date=payment.payment_date,
        memo=f"Supplier payment {payment.number}",
        actor=actor,
        entries=[
            (payable, payment.amount_ugx, ZERO, "Reduce accounts payable"),
            (payment.payment_account, ZERO, payment.amount_ugx, "Cash or bank payment"),
        ],
    )
    cash_account = cash_finance_account_for_payment_method(
        payment.method,
        finance_account_id=payment.payment_account_id,
    )
    record_cash_finance_transaction(
        account=cash_account,
        transaction_type=CashFinanceTransaction.TransactionType.PAYMENT,
        idempotency_key=f"supplier-payment:{payment.pk}",
        transaction_date=payment.payment_date,
        description=f"Supplier payment {payment.number}",
        amount=payment.amount_ugx,
        actor=actor,
        related_party=payment.supplier.name,
        journal_entry=entry,
    )
    audit(actor, "supplier_payment", payment.pk, "recorded")
    return payment


@transaction.atomic
def reverse_supplier_payment(payment_id, actor, reason):
    payment = SupplierPayment.objects.select_for_update().get(pk=payment_id)
    if payment.reversed_at:
        raise ValidationError({"detail": "This supplier payment has already been reversed."})
    try:
        original = JournalEntry.objects.get(
            source_type=JournalEntry.SourceType.SUPPLIER_PAYMENT,
            source_id=payment.pk,
        )
    except JournalEntry.DoesNotExist as error:
        raise ValidationError({"detail": "No posted accounting entry exists for this payment."}) from error

    settings = purchasing_settings()
    reversal_entry = create_journal_entry(
        source_type=JournalEntry.SourceType.PAYMENT_REVERSAL,
        source_id=payment.pk,
        entry_date=timezone.localdate(),
        memo=f"Reversal of supplier payment {payment.number}",
        actor=actor,
        reversal_of=original,
        entries=[
            (payment.payment_account, payment.amount_ugx, ZERO, "Reverse cash or bank payment"),
            (settings.payable_account, ZERO, payment.amount_ugx, "Restore accounts payable"),
        ],
    )
    original_cash_transaction = CashFinanceTransaction.objects.filter(
        idempotency_key=f"supplier-payment:{payment.pk}"
    ).first()
    if original_cash_transaction:
        record_cash_finance_transaction(
            account=original_cash_transaction.account,
            transaction_type=CashFinanceTransaction.TransactionType.RECEIPT,
            idempotency_key=f"supplier-payment-reversal:{payment.pk}",
            transaction_date=timezone.localdate(),
            description=f"Reversal of supplier payment {payment.number}",
            amount=payment.amount_ugx,
            actor=actor,
            related_party=payment.supplier.name,
            journal_entry=reversal_entry,
        )
    payment.reversed_at = timezone.now()
    payment.reversed_by = actor
    payment.reversal_reason = reason
    payment.save(update_fields=("reversed_at", "reversed_by", "reversal_reason"))
    audit(actor, "supplier_payment", payment.pk, "reversed", {"reason": reason})
    return payment


@transaction.atomic
def post_purchase_return(return_id, actor):
    purchase_return = (
        PurchaseReturn.objects.select_for_update(of=("self",))
        .select_related("supplier", "purchase_order", "invoice")
        .get(pk=return_id)
    )
    if purchase_return.status != PurchaseReturn.Status.DRAFT:
        raise ValidationError({"detail": "Only draft purchase returns can be posted."})
    lines = list(
        purchase_return.items.select_related(
            "goods_receipt_line__purchase_order_line__item",
            "goods_receipt_line__receipt",
        )
    )
    if not lines:
        raise ValidationError({"detail": "Add return items before posting."})
    if purchase_return.invoice and (
        purchase_return.invoice.supplier_id != purchase_return.supplier_id
        or purchase_return.invoice.purchase_order_id != purchase_return.purchase_order_id
        or purchase_return.invoice.status == SupplierInvoice.Status.CANCELLED
    ):
        raise ValidationError(
            {"invoice": "The selected supplier invoice is not valid for this return."}
        )
    settings = purchasing_settings()
    total = ZERO

    for return_line in lines:
        receipt_line = GoodsReceiptLine.objects.select_for_update().select_related(
            "receipt", "purchase_order_line__item"
        ).get(pk=return_line.goods_receipt_line_id)
        if (
            receipt_line.receipt.status != GoodsReceipt.Status.CONFIRMED
            or receipt_line.purchase_order_line.purchase_order_id
            != purchase_return.purchase_order_id
        ):
            raise ValidationError({"detail": "Return items must come from a confirmed receipt on this order."})
        item = PurchasingItem.objects.select_for_update().get(
            pk=receipt_line.purchase_order_line.item_id
        )
        if item.item_type != PurchasingItem.ItemType.STOCK:
            raise ValidationError({"detail": "Only received inventory items can be returned."})
        previously_returned = (
            PurchaseReturn.objects.filter(
                items__goods_receipt_line=receipt_line,
                status=PurchaseReturn.Status.POSTED,
            )
            .exclude(pk=purchase_return.pk)
            .aggregate(total=Sum("items__quantity"))["total"]
            or Decimal("0")
        )
        if return_line.quantity > receipt_line.accepted_quantity - previously_returned:
            raise ValidationError({"detail": "Return quantity exceeds the unreturned accepted quantity."})
        location = get_main_inventory_location()
        location_balance = InventoryStockBalance.objects.filter(
            item=item, location=location
        ).first()
        available_quantity = (
            location_balance.quantity_on_hand
            if location_balance
            else item.quantity_on_hand
        )
        if return_line.quantity > available_quantity:
            raise ValidationError(
                {"detail": f"Insufficient stock to return {item.name} to the supplier."}
            )

        return_unit_cost = (
            location_balance.average_unit_cost_ugx
            if location_balance
            else item.average_unit_cost_ugx
        )
        return_batch = None
        if receipt_line.batch_number or receipt_line.expiry_date:
            return_batch = InventoryStockBatch.objects.select_for_update().filter(
                item=item,
                location=location,
                batch_number=(
                    receipt_line.batch_number
                    or f"{receipt_line.receipt.number}-{receipt_line.pk}"
                ),
            ).first()
        value = (return_line.quantity * return_unit_cost).quantize(
            CENT, rounding=ROUND_HALF_UP
        )
        post_inventory_movement(
            item=item,
            location=location,
            movement_type=InventoryStockMovement.MovementType.PURCHASE_RETURN,
            quantity_out=return_line.quantity,
            unit_cost_ugx=return_unit_cost,
            reason=f"Supplier return {purchase_return.number}",
            actor=actor,
            approved_by=actor,
            source_type="purchase_return",
            source_id=str(purchase_return.id),
            idempotency_key=(
                f"purchase-return:{purchase_return.id}:{return_line.id}"
            ),
            supplier=purchase_return.supplier,
            batch=return_batch,
        )
        StockMovement.objects.create(
            item=item,
            movement_type=StockMovement.MovementType.RETURN,
            quantity=return_line.quantity,
            unit_cost_ugx=return_unit_cost,
            return_line=return_line,
        )
        return_line.amount_ugx = value
        return_line.save(update_fields=("amount_ugx",))
        total += value

    if total <= 0:
        raise ValidationError({"detail": "Return value must be positive."})
    payable = purchase_return.invoice and purchase_return.invoice.status != SupplierInvoice.Status.DRAFT
    debit_account = settings.payable_account if payable else settings.grni_account
    create_journal_entry(
        source_type=JournalEntry.SourceType.PURCHASE_RETURN,
        source_id=purchase_return.pk,
        entry_date=purchase_return.return_date,
        memo=f"Supplier return {purchase_return.number}",
        actor=actor,
        entries=[
            (debit_account, total, ZERO, "Supplier return credit"),
            (settings.inventory_account, ZERO, total, "Inventory returned to supplier"),
        ],
    )
    SupplierCreditNote.objects.create(
        number=f"CN-{purchase_return.number}",
        supplier=purchase_return.supplier,
        purchase_return=purchase_return,
        invoice=purchase_return.invoice,
        amount_ugx=total,
    )
    purchase_return.status = PurchaseReturn.Status.POSTED
    purchase_return.save(update_fields=("status",))
    audit(actor, "purchase_return", purchase_return.pk, "posted", {"amount_ugx": str(total)})
    return purchase_return
