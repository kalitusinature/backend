from .models import StaffProfile, StaffRolePageGrant


PAGE_ACCESS_OPTIONS = (
    {"id": "dashboard", "label": "Dashboard"},
    {"id": "traffic", "label": "Customer Traffic"},
    {"id": "customers", "label": "Customer Directory"},
    {"id": "reviews", "label": "Reviews & Ratings"},
    {"id": "orders", "label": "Orders"},
    {"id": "pos", "label": "Point of Sale"},
    {"id": "chats", "label": "Customer chat"},
    {"id": "support-tickets", "label": "Support tickets"},
    {"id": "service-inquiries", "label": "Service inquiries"},
    {"id": "messages-calls", "label": "Messages"},
    {"id": "products", "label": "Products & Inventory"},
    {"id": "purchases", "label": "Purchases & Suppliers"},
    {"id": "expenses", "label": "Expenses"},
    {"id": "staff", "label": "Staff Management"},
    {"id": "staff-requests", "label": "Staff Requests"},
    {"id": "attendance", "label": "Attendance"},
    {"id": "tasks", "label": "Staff Tasks"},
    {"id": "payroll", "label": "Payroll"},
    {"id": "finance", "label": "Finance & Accounting"},
    {"id": "reservations", "label": "Reservations"},
    {"id": "payment-receipts", "label": "Payment receipts"},
    {"id": "invoices", "label": "Invoices"},
    {"id": "send-email", "label": "Send email"},
    {"id": "lodges", "label": "Lodges & cottages"},
    {"id": "settings", "label": "Settings"},
)
SUPERUSER_ONLY_PAGE_IDS = frozenset({"data"})
LEGACY_ROLE_PAGE_IDS = frozenset({"employee-self-service"})
PAGE_ACCESS_IDS = frozenset(
    option["id"] for option in PAGE_ACCESS_OPTIONS
) | SUPERUSER_ONLY_PAGE_IDS

PAGE_ACCESS_ROUTES = (
    ("/api/v1/staff/reviews/", ("reviews",)),
    ("/api/v1/staff/data-management/", ("data",)),
    ("/api/v1/staff/pos/", ("pos",)),
    ("/api/v1/staff/dashboard/", ("dashboard",)),
    ("/api/v1/staff/analytics/traffic/", ("traffic",)),
    ("/api/v1/staff/customers/", ("customers",)),
    ("/api/v1/staff/orders/", ("orders",)),
    ("/api/v1/staff/chats/", ("chats",)),
    ("/api/v1/staff/support-tickets/", ("support-tickets",)),
    ("/api/v1/staff/service-inquiries/", ("service-inquiries",)),
    ("/api/v1/staff/communications/", ("messages-calls",)),
    ("/api/v1/staff/products/", ("products",)),
    ("/api/v1/staff/labels/", ("products", "pos")),
    ("/api/v1/staff/categories/", ("products",)),
    ("/api/v1/staff/lodges/", ("lodges",)),
    ("/api/v1/staff/lodge-blockouts/", ("lodges",)),
    ("/api/v1/staff/reservations/", ("reservations", "pos")),
    ("/api/v1/staff/payments/", ("payment-receipts", "pos")),
    ("/api/v1/staff/payment-receipts/", ("payment-receipts",)),
    ("/api/v1/staff/invoices/", ("invoices",)),
    ("/api/v1/staff/outgoing-emails/", ("send-email",)),
    ("/api/v1/staff/settings/audit/", ("settings",)),
    ("/api/v1/staff/settings/", ("settings",)),
    ("/api/v1/staff/notifications/", ("account",)),
    (
        "/api/v1/staff/purchasing/staff-management/leave-requests/",
        ("staff-requests",),
    ),
    (
        "/api/v1/staff/purchasing/staff-tasks/",
        ("tasks",),
    ),
    (
        "/api/v1/staff/purchasing/employee-self-service/",
        ("employee-self-service",),
    ),
    (
        "/api/v1/staff/purchasing/staff-management/requests/",
        ("staff-requests",),
    ),
    (
        "/api/v1/staff/purchasing/announcements/",
        ("settings",),
    ),
    (
        "/api/v1/staff/purchasing/staff-management/",
        ("staff",),
    ),
    ("/api/v1/staff/purchasing/expenses/", ("expenses",)),
    (
        "/api/v1/staff/purchasing/finance/payroll/attendance/",
        ("attendance",),
    ),
    (
        "/api/v1/staff/purchasing/finance/payroll/",
        ("payroll",),
    ),
    (
        "/api/v1/staff/purchasing/finance/employees/",
        ("attendance", "payroll"),
    ),
    ("/api/v1/staff/purchasing/finance/", ("finance",)),
    ("/api/v1/staff/purchasing/inventory/", ("products",)),
    ("/api/v1/staff/purchasing/recipes/", ("products",)),
    ("/api/v1/staff/purchasing/", ("purchases",)),
)


def page_access_for_request(request):
    path = request.path_info
    if path.startswith("/api/v1/staff/lodges/"):
        if request.method in {"GET", "HEAD", "OPTIONS"}:
            return ("lodges", "pos")
        return ("lodges",)
    if path.startswith("/api/v1/staff/reservations/") and request.method == "DELETE":
        return ("reservations",)
    if (
        path.startswith("/api/v1/staff/payment-receipts/")
        and path.endswith("/download/")
    ):
        return ("payment-receipts", "pos")
    for prefix, pages in PAGE_ACCESS_ROUTES:
        if path.startswith(prefix):
            if prefix == "/api/v1/staff/settings/" and request.method in {
                "GET",
                "HEAD",
                "OPTIONS",
            }:
                return None
            return pages
    return None


def effective_page_access(user):
    if user.is_superuser:
        return (set(PAGE_ACCESS_IDS) - {"employee-self-service"}) | {"account"}

    if StaffProfile.objects.filter(user=user, must_change_password=True).exists():
        return {"account"}

    page_ids = {"account", "employee-self-service"}
    group_ids = user.groups.values_list("id", flat=True)
    page_ids.update(
        StaffRolePageGrant.objects.filter(
            group_id__in=group_ids,
            page_id__in=PAGE_ACCESS_IDS - SUPERUSER_ONLY_PAGE_IDS,
        ).values_list("page_id", flat=True)
    )

    return page_ids


def user_has_page_access(user, pages):
    if not user or not user.is_authenticated or not user.is_staff:
        return False
    return bool(effective_page_access(user).intersection(pages))
