from datetime import date, timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from .models import (
    Category,
    ChatConversation,
    ChatMessage,
    CustomerProfile,
    CustomerReview,
    Lodge,
    LodgeReservation,
    Order,
    OrderItem,
    Payment,
    Product,
    ServiceInquiry,
    StaffRolePageGrant,
    SupportTicket,
)


User = get_user_model()


class CustomerDirectoryApiTests(TestCase):
    def setUp(self):
        self.superuser = User.objects.create_superuser(
            username="directory-owner",
            email="owner@example.com",
            password="password",
        )
        self.superuser_client = self._client_for(self.superuser)

        group = Group.objects.create(name="Customer directory staff")
        StaffRolePageGrant.objects.create(group=group, page_id="customers")
        self.staff = User.objects.create_user(
            username="directory-staff",
            email="staff@example.com",
            password="password",
            is_staff=True,
        )
        self.staff.groups.add(group)
        self.staff_client = self._client_for(self.staff)

        self.category = Category.objects.create(name="Food")
        self.product = Product.objects.create(
            name="Garden lunch",
            category=self.category,
            price_ugx=12000,
        )

    @staticmethod
    def _client_for(user):
        client = APIClient()
        token, _ = Token.objects.get_or_create(user=user)
        client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
        return client

    def _order(self, email, name="Guest"):
        order = Order.objects.create(
            guest_name=name,
            phone="+256700000000",
            email=email,
            order_type=Order.OrderType.DINE_IN,
            location="Garden",
            total_ugx=12000,
        )
        OrderItem.objects.create(
            order=order,
            product=self.product,
            product_name=self.product.name,
            unit_price_ugx=12000,
            quantity=1,
            line_total_ugx=12000,
            preparation_instructions="No onions",
        )
        return order

    def test_guest_list_deduplicates_emails_and_excludes_registered_accounts(self):
        account = User.objects.create_user(
            username="registered-customer",
            email="registered@example.com",
            password="password",
        )
        CustomerProfile.objects.create(
            user=account,
            full_name="Registered Guest",
            phone="+256700000001",
        )
        self._order("registered@example.com")
        self._order("VISITOR@example.com", "Visitor")
        ServiceInquiry.objects.create(
            service_type=ServiceInquiry.ServiceType.FORT_PORTAL_TOURS,
            name="Visitor",
            email="visitor@example.com",
            phone="+256700000002",
            message="Tour details",
        )

        response = self.staff_client.get(
            "/api/v1/staff/customers/?section=guests"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [row["email"] for row in response.data["results"]],
            ["visitor@example.com"],
        )
        self.assertEqual(response.data["results"][0]["counts"]["orders"], 1)
        self.assertEqual(response.data["results"][0]["counts"]["service_inquiries"], 1)

    def test_customer_details_include_order_reservation_review_and_communications(self):
        email = "history@example.com"
        order = self._order(email, "History Guest")
        lodge = Lodge.objects.create(name="History Cottage")
        reservation = LodgeReservation.objects.create(
            lodge=lodge,
            guest_name="History Guest",
            email=email,
            phone="+256700000003",
            check_in=date.today(),
            check_out=date.today() + timedelta(days=1),
            total_due_ugx=100000,
        )
        CustomerReview.objects.create(
            product=self.product,
            order=order,
            reviewer_name="History Guest",
            rating=5,
            comment="Great lunch",
        )
        CustomerReview.objects.create(
            lodge=lodge,
            reservation=reservation,
            reviewer_name="History Guest",
            rating=4,
            comment="Lovely cottage",
        )
        conversation = ChatConversation.objects.create(
            email=email,
            guest_name="History Guest",
        )
        ChatMessage.objects.create(
            conversation=conversation,
            sender=ChatMessage.Sender.CUSTOMER,
            body="Thanks",
        )
        SupportTicket.objects.create(
            name="History Guest",
            email=email,
            phone="+256700000003",
            subject="Question",
            message="Could you help?",
        )
        ServiceInquiry.objects.create(
            service_type=ServiceInquiry.ServiceType.ART_CRAFTS,
            name="History Guest",
            email=email,
            phone="+256700000003",
            message="Craft workshop",
        )

        response = self.staff_client.post(
            "/api/v1/staff/customers/guest-detail/",
            {"email": email},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["orders"]), 1)
        self.assertEqual(response.data["orders"][0]["items"][0]["product_name"], "Garden lunch")
        self.assertEqual(len(response.data["reservations"]), 1)
        self.assertEqual(
            {review["target_type"] for review in response.data["reviews"]},
            {"food", "cottage"},
        )
        communications = response.data["communications"]
        self.assertEqual(communications["chats"][0]["messages"][0]["body"], "Thanks")
        self.assertEqual(len(communications["support_tickets"]), 1)
        self.assertEqual(len(communications["service_inquiries"]), 1)

    def test_only_superusers_can_erase_and_confirmation_is_required(self):
        email = "erase@example.com"
        order = self._order(email, "Erase Guest")
        conversation = ChatConversation.objects.create(
            email=email,
            guest_name="Erase Guest",
        )
        ChatMessage.objects.create(
            conversation=conversation,
            sender=ChatMessage.Sender.CUSTOMER,
            body="Please remove my conversation",
        )
        ticket = SupportTicket.objects.create(
            name="Erase Guest",
            email=email,
            subject="Personal data",
            message="Please remove this request",
        )
        inquiry = ServiceInquiry.objects.create(
            service_type=ServiceInquiry.ServiceType.ART_CRAFTS,
            name="Erase Guest",
            email=email,
            message="Please remove this inquiry",
        )
        review = CustomerReview.objects.create(
            product=self.product,
            order=order,
            reviewer_name="Erase Guest",
            rating=5,
            comment="Please remove this review",
        )
        payment = Payment.objects.create(
            order=order,
            amount_ugx=12000,
            method=Payment.Method.CASH,
            transaction_reference="KEEP-FINANCIAL-RECORD",
        )

        denied = self.staff_client.post(
            "/api/v1/staff/customers/erase/",
            {"email": email, "confirmation": email},
            format="json",
        )
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(Order.objects.get(pk=order.pk).email, email)

        invalid_confirmation = self.superuser_client.post(
            "/api/v1/staff/customers/erase/",
            {"email": email, "confirmation": "wrong@example.com"},
            format="json",
        )
        self.assertEqual(invalid_confirmation.status_code, 400)
        self.assertEqual(Order.objects.get(pk=order.pk).email, email)

        erased = self.superuser_client.post(
            "/api/v1/staff/customers/erase/",
            {"email": email, "confirmation": email},
            format="json",
        )

        self.assertEqual(erased.status_code, 200)
        self.assertTrue(erased.data["financial_records_retained"])
        order.refresh_from_db()
        self.assertEqual(order.email, "")
        self.assertEqual(order.guest_name, "Anonymized customer")
        self.assertEqual(order.items.get().preparation_instructions, "")
        self.assertTrue(Payment.objects.filter(pk=payment.pk).exists())
        self.assertFalse(CustomerReview.objects.filter(pk=review.pk).exists())
        self.assertFalse(ChatConversation.objects.filter(pk=conversation.pk).exists())
        self.assertFalse(SupportTicket.objects.filter(pk=ticket.pk).exists())
        self.assertFalse(ServiceInquiry.objects.filter(pk=inquiry.pk).exists())

    def test_account_details_and_superuser_erasure(self):
        user = User.objects.create_user(
            username="customer-account",
            email="account@example.com",
            password="password",
        )
        profile = CustomerProfile.objects.create(
            user=user,
            full_name="Account Customer",
            phone="+256700000009",
        )
        order = self._order(user.email, "Account Customer")

        details = self.staff_client.get(
            f"/api/v1/staff/customers/accounts/{profile.pk}/"
        )

        self.assertEqual(details.status_code, 200)
        self.assertEqual(details.data["customer"]["account"]["username"], user.username)
        self.assertEqual(details.data["orders"][0]["id"], order.pk)

        erased = self.superuser_client.post(
            "/api/v1/staff/customers/erase/",
            {
                "profile_id": profile.pk,
                "confirmation": user.email,
            },
            format="json",
        )

        self.assertEqual(erased.status_code, 200)
        self.assertTrue(erased.data["account_deleted"])
        self.assertFalse(User.objects.filter(pk=user.pk).exists())
        order.refresh_from_db()
        self.assertEqual(order.email, "")
