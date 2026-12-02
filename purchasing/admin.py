from django.contrib import admin

from .models import (
    FinanceAccount,
    GoodsReceipt,
    GoodsReceiptLine,
    JournalEntry,
    JournalLine,
    PurchaseApproval,
    PurchaseAuditLog,
    PurchaseOrder,
    PurchaseOrderLine,
    PurchaseReturn,
    PurchaseReturnLine,
    PurchasingItem,
    PurchasingSettings,
    StockMovement,
    Supplier,
    SupplierCategory,
    SupplierCreditNote,
    SupplierInvoice,
    SupplierInvoiceLine,
    SupplierPayment,
    PaymentAllocation,
)


class ProtectedReferenceAdmin(admin.ModelAdmin):
    def has_delete_permission(self, request, obj=None):
        return False


class PurchasingItemAdmin(ProtectedReferenceAdmin):
    readonly_fields = ("quantity_on_hand", "average_unit_cost_ugx")


class TransactionReadOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_readonly_fields(self, request, obj=None):
        return tuple(field.name for field in self.model._meta.fields)


admin.site.register([Supplier, SupplierCategory, FinanceAccount, PurchasingSettings], ProtectedReferenceAdmin)
admin.site.register(PurchasingItem, PurchasingItemAdmin)
admin.site.register(
    [
        GoodsReceipt,
        GoodsReceiptLine,
        JournalEntry,
        JournalLine,
        PurchaseApproval,
        PurchaseAuditLog,
        PurchaseOrder,
        PurchaseOrderLine,
        PurchaseReturn,
        PurchaseReturnLine,
        StockMovement,
        SupplierCreditNote,
        SupplierInvoice,
        SupplierInvoiceLine,
        SupplierPayment,
        PaymentAllocation,
    ],
    TransactionReadOnlyAdmin,
)
