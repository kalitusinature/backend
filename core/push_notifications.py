from pywebpush import webpush

from .models import LodgeReservation, Order, StaffNotification
from .notification_services import notify_page_users, notify_users as persist_notification


def notify_users(
    user_ids,
    title,
    body,
    tag,
    page,
    reservation_reference=None,
    task_id=None,
    **notification_options,
):
    persist_notification(
        user_ids,
        title,
        body,
        tag,
        page,
        reservation_reference=reservation_reference,
        task_id=task_id,
        **notification_options,
    )


def _send_to_staff(
    title,
    body,
    tag,
    page,
    reservation_reference=None,
    *,
    category=None,
    priority=StaffNotification.Priority.NORMAL,
    event_key="",
    related_type="",
    related_id="",
    action_url="",
):
    pages = {
        "orders": ("orders",),
        "reservations": ("reservations", "pos"),
        "products": ("products", "purchases"),
    }.get(page, (page,))
    notify_page_users(
        pages,
        title,
        body,
        tag,
        page,
        category=category,
        priority=priority,
        event_key=event_key,
        related_type=related_type,
        related_id=related_id,
        target_reference=reservation_reference or "",
        action_url=action_url,
    )


def notify_new_order(order):
    _send_to_staff(
        "New food order",
        f"Order {order.number} is waiting for staff review.",
        f"order-{order.pk}",
        "orders",
        category=StaffNotification.Category.ORDERS,
        priority=StaffNotification.Priority.IMPORTANT,
        event_key=f"new-order-{order.pk}",
        related_type="order",
        related_id=order.pk,
        action_url=f"/?page=orders&reference={order.number}",
    )


def notify_order_status(order, previous_status):
    if order.status == previous_status:
        return
    _send_to_staff(
        "Order status changed",
        f"Order {order.number} is now {order.get_status_display()}.",
        f"order-status-{order.pk}-{order.status}",
        "orders",
        category=StaffNotification.Category.ORDERS,
        priority=StaffNotification.Priority.IMPORTANT,
        event_key=f"order-status-{order.pk}-{order.status}-{order.updated_at.isoformat()}",
        related_type="order",
        related_id=order.pk,
        action_url=f"/?page=orders&reference={order.number}",
    )


def notify_new_reservation(reservation):
    if reservation.status != LodgeReservation.Status.PENDING:
        return
    _send_to_staff(
        "New reservation request",
        f"Reservation {reservation.reference} is awaiting review.",
        f"reservation-{reservation.pk}",
        "reservations",
        reservation_reference=reservation.reference,
        category=StaffNotification.Category.RESERVATIONS,
        priority=StaffNotification.Priority.IMPORTANT,
        event_key=f"new-reservation-{reservation.pk}",
        related_type="reservation",
        related_id=reservation.pk,
        action_url=f"/?page=reservations&reservation={reservation.reference}",
    )


def notify_reservation_staff_status(reservation, previous_status):
    if reservation.status == previous_status:
        return
    _send_to_staff(
        "Reservation status changed",
        f"Reservation {reservation.reference} is now {reservation.get_status_display()}.",
        f"reservation-status-{reservation.pk}-{reservation.status}",
        "reservations",
        reservation_reference=reservation.reference,
        category=StaffNotification.Category.RESERVATIONS,
        priority=StaffNotification.Priority.IMPORTANT,
        event_key=(
            f"reservation-status-{reservation.pk}-{reservation.status}-"
            f"{reservation.updated_at.isoformat()}"
        ),
        related_type="reservation",
        related_id=reservation.pk,
        action_url=f"/?page=reservations&reservation={reservation.reference}",
    )


def notify_inventory_threshold(item, location, quantity, alert_type, event_key):
    out_of_stock = alert_type == "out_of_stock"
    title = "Item out of stock" if out_of_stock else "Low stock alert"
    priority = (
        StaffNotification.Priority.URGENT
        if out_of_stock
        else StaffNotification.Priority.IMPORTANT
    )
    _send_to_staff(
        title,
        f"{item.name} at {location.name} has {quantity} {item.unit_of_measure} remaining.",
        event_key,
        "products",
        category=StaffNotification.Category.INVENTORY,
        priority=priority,
        event_key=event_key,
        related_type="inventory_item",
        related_id=item.pk,
        action_url=f"/?page=products&item={item.pk}&location={location.pk}",
    )
