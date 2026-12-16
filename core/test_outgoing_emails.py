import json
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.authtoken.models import Token
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from .email_notifications import _send_with_resend_api
from .models import (
    OutgoingEmail,
    OutgoingEmailAttachment,
    OutgoingEmailDraft,
    StaffRolePageGrant,
)
from .outgoing_email_service import (
    MAX_ATTACHMENT_COUNT,
    MAX_ATTACHMENT_SIZE,
    _validated_attachments,
)


@override_settings(RESEND_API_KEY="test-resend-key")
class OutgoingEmailAPITests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(
            username="email-staff", password="test-password", is_staff=True
        )
        self.role = Group.objects.create(name="Email operators")
        self.user.groups.add(self.role)
        StaffRolePageGrant.objects.create(group=self.role, page_id="send-email")
        self.token = Token.objects.create(user=self.user)
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.token.key}")
        self.collection_url = reverse("staff_api_outgoing_emails")
        self.drafts_url = reverse("staff_api_outgoing_email_drafts")

    def message_data(self, **overrides):
        data = {
            "to": "guest@example.com",
            "cc": "manager@example.com",
            "bcc": "archive@example.com",
            "subject": "Resort update",
            "body_html": (
                '<p onclick="run()">Hello <strong>guest</strong></p>'
                '<script>alert("bad")</script>'
                '<a href="javascript:run()">unsafe link</a>'
            ),
            "body_text": "Hello guest",
        }
        data.update(overrides)
        return data

    def test_send_preflight_allows_idempotency_key_header(self):
        response = self.client.options(
            self.drafts_url,
            HTTP_ORIGIN="https://admin.kalitusi.com",
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
            HTTP_ACCESS_CONTROL_REQUEST_HEADERS=(
                "authorization,content-type,idempotency-key"
            ),
        )

        self.assertEqual(response.status_code, 200)
        allowed_headers = [
            header.strip()
            for header in response["Access-Control-Allow-Headers"].lower().split(",")
        ]
        self.assertIn("idempotency-key", allowed_headers)

    def post_email(self, key="manual-send-key-001", **overrides):
        return self.client.post(
            self.collection_url,
            self.message_data(**overrides),
            format="multipart",
            HTTP_IDEMPOTENCY_KEY=key,
        )

    def test_staff_without_send_email_page_grant_is_denied(self):
        StaffRolePageGrant.objects.filter(
            group=self.role, page_id="send-email"
        ).delete()

        response = self.client.get(self.collection_url)

        self.assertEqual(response.status_code, 403)

    @patch("core.outgoing_email_service._send_with_resend_api", return_value=True)
    def test_send_persists_sanitized_message_recipients_and_audit(self, send):
        response = self.post_email()

        self.assertEqual(response.status_code, 201)
        record = response.data
        self.assertEqual(record["status"], "sent")
        self.assertEqual(record["to"], ["guest@example.com"])
        self.assertEqual(record["cc"], ["manager@example.com"])
        self.assertEqual(record["bcc"], ["archive@example.com"])
        self.assertEqual(
            record["from_email"], "Kalitusi Nature Resort <info@kalitusi.com>"
        )
        self.assertEqual(record["created_by"]["id"], self.user.pk)
        self.assertEqual(record["attempt_count"], 1)
        self.assertNotIn("<script", record["body_html"])
        self.assertNotIn("onclick", record["body_html"])
        self.assertNotIn("javascript:", record["body_html"])
        send.assert_called_once()
        self.assertEqual(
            send.call_args.kwargs["from_email"],
            "Kalitusi Nature Resort <info@kalitusi.com>",
        )
        self.assertEqual(send.call_args.kwargs["bcc_recipients"], ["archive@example.com"])
        html_message = send.call_args.kwargs["html_message"]
        text_message = send.call_args.kwargs["message"]
        self.assertIn(
            "https://admin.kalitusi.com/Kalitusi_Nature_Resort_Sunset_Logo.png",
            html_message,
        )
        self.assertIn("<h1", html_message)
        self.assertIn("Resort update", html_message)
        self.assertIn("<strong>guest</strong>", html_message)
        self.assertIn("https://www.kalitusi.com", html_message)
        self.assertIn("mailto:info@kalitusi.com", html_message)
        self.assertIn("Subject: Resort update", text_message)
        self.assertIn("Kalitusi Nature Resort", text_message)

    @patch("core.outgoing_email_service._send_with_resend_api", return_value=True)
    def test_idempotency_replays_existing_email_and_rejects_key_reuse(self, send):
        first = self.post_email()
        duplicate = self.post_email()
        conflict = self.post_email(subject="Different content")

        self.assertEqual(first.status_code, 201)
        self.assertEqual(duplicate.status_code, 200)
        self.assertEqual(first.data["id"], duplicate.data["id"])
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(OutgoingEmail.objects.count(), 1)
        send.assert_called_once()

    @patch(
        "core.outgoing_email_service._send_with_resend_api",
        side_effect=[False, True],
    )
    def test_only_failed_email_can_be_retried_and_retry_is_audited(self, send):
        created = self.post_email()
        self.assertEqual(created.data["status"], "failed")

        retried = self.client.post(
            reverse(
                "staff_api_outgoing_email_retry", kwargs={"pk": created.data["id"]}
            )
        )
        sent_retry = self.client.post(
            reverse(
                "staff_api_outgoing_email_retry", kwargs={"pk": created.data["id"]}
            )
        )

        self.assertEqual(retried.status_code, 200)
        self.assertEqual(retried.data["status"], "sent")
        self.assertEqual(retried.data["attempt_count"], 2)
        self.assertEqual(len(retried.data["attempts"]), 2)
        self.assertEqual(sent_retry.status_code, 409)
        self.assertEqual(send.call_count, 2)

    @patch("core.outgoing_email_service._send_with_resend_api", return_value=True)
    def test_list_search_filter_detail_and_attachment_download(self, send):
        pdf = SimpleUploadedFile(
            "guest-info.pdf", b"%PDF-1.7\nsafe attachment", content_type="application/pdf"
        )
        response = self.client.post(
            self.collection_url,
            self.message_data(attachments=pdf),
            format="multipart",
            HTTP_IDEMPOTENCY_KEY="email-attachment-key-001",
        )
        self.assertEqual(response.status_code, 201)
        email_id = response.data["id"]
        attachment = response.data["attachments"][0]

        listed = self.client.get(self.collection_url, {"q": "guest", "status": "sent"})
        detail = self.client.get(
            reverse("staff_api_outgoing_email_detail", kwargs={"pk": email_id})
        )
        downloaded = self.client.get(attachment["download_url"])

        self.assertEqual(listed.data["count"], 1)
        self.assertEqual(listed.data["results"][0]["id"], email_id)
        self.assertEqual(detail.data["attachments"][0]["file_name"], "guest-info.pdf")
        self.assertEqual(downloaded.status_code, 200)
        self.assertEqual(b"".join(downloaded.streaming_content), b"%PDF-1.7\nsafe attachment")
        self.assertEqual(downloaded["X-Content-Type-Options"], "nosniff")
        send.assert_called_once()

    @patch("core.outgoing_email_service._send_with_resend_api", return_value=True)
    def test_draft_persists_updates_and_attachments_without_sending_until_explicit_action(
        self, send
    ):
        pdf = SimpleUploadedFile(
            "itinerary.pdf", b"%PDF-1.7\nprivate", content_type="application/pdf"
        )
        created = self.client.post(
            self.drafts_url,
            {"subject": "Work in progress", "attachments": pdf},
            format="multipart",
        )
        draft_id = created.data["id"]
        attachment_id = created.data["attachments"][0]["id"]
        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.data["status"], "draft")
        self.assertEqual(send.call_count, 0)
        self.assertEqual(OutgoingEmail.objects.count(), 0)

        updated = self.client.patch(
            reverse("staff_api_outgoing_email_draft_detail", kwargs={"pk": draft_id}),
            {
                "to": "guest@example.com",
                "subject": "Final itinerary",
                "body_text": "Your stay begins tomorrow.",
            },
            format="multipart",
        )
        listed = self.client.get(self.drafts_url)
        draft_download = self.client.get(
            reverse(
                "staff_api_outgoing_email_draft_attachment",
                kwargs={"pk": draft_id, "attachment_id": attachment_id},
            )
        )
        sent = self.client.post(
            reverse("staff_api_outgoing_email_draft_send", kwargs={"pk": draft_id}),
            HTTP_IDEMPOTENCY_KEY="draft-send-key-0001",
        )

        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.data["subject"], "Final itinerary")
        self.assertEqual(listed.data["count"], 1)
        self.assertEqual(draft_download.status_code, 200)
        self.assertEqual(b"".join(draft_download.streaming_content), b"%PDF-1.7\nprivate")
        self.assertEqual(sent.status_code, 201)
        self.assertEqual(sent.data["status"], "sent")
        self.assertEqual(send.call_count, 1)
        self.assertEqual(OutgoingEmailDraft.objects.get(pk=draft_id).status, "sent")
        attachment = OutgoingEmailAttachment.objects.get(email_id=sent.data["id"])
        self.assertEqual(attachment.file_name, "itinerary.pdf")

    def test_draft_access_is_owner_scoped_and_delete_removes_the_draft(self):
        created = self.client.post(
            self.drafts_url,
            {"subject": "Private draft"},
            format="multipart",
        )
        draft_id = created.data["id"]
        other_user = get_user_model().objects.create_user(
            username="other-email-staff", password="test-password", is_staff=True
        )
        other_user.groups.add(self.role)
        other_token = Token.objects.create(user=other_user)
        other_client = APIClient()
        other_client.credentials(HTTP_AUTHORIZATION=f"Token {other_token.key}")

        hidden = other_client.get(
            reverse("staff_api_outgoing_email_draft_detail", kwargs={"pk": draft_id})
        )
        deleted = self.client.delete(
            reverse("staff_api_outgoing_email_draft_detail", kwargs={"pk": draft_id})
        )
        listed = self.client.get(self.drafts_url)

        self.assertEqual(hidden.status_code, 404)
        self.assertEqual(deleted.status_code, 204)
        self.assertEqual(listed.data["count"], 0)
        self.assertFalse(OutgoingEmailDraft.objects.filter(pk=draft_id).exists())

    @patch("core.outgoing_email_service._send_with_resend_api", return_value=True)
    def test_frontend_send_route_accepts_json_recipient_arrays_and_draft_removals(
        self, send
    ):
        pdf = SimpleUploadedFile(
            "remove-me.pdf", b"%PDF-1.7\nprivate", content_type="application/pdf"
        )
        draft = self.client.post(
            self.drafts_url,
            {
                "to": '["guest@example.com"]',
                "subject": "Draft update",
                "body_text": "The attachment will be removed.",
                "attachments": pdf,
            },
            format="multipart",
        )
        attachment_id = draft.data["attachments"][0]["id"]

        response = self.client.post(
            reverse("staff_api_outgoing_email_send"),
            {
                "draft_id": str(draft.data["id"]),
                "to": '["guest@example.com", "second@example.com"]',
                "cc": '["manager@example.com"]',
                "bcc": "[]",
                "remove_attachment_ids": f"[{attachment_id}]",
            },
            format="multipart",
            HTTP_IDEMPOTENCY_KEY="front-end-send-key-001",
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["to"], ["guest@example.com", "second@example.com"])
        self.assertEqual(response.data["cc"], ["manager@example.com"])
        self.assertEqual(response.data["bcc"], [])
        self.assertEqual(response.data["attachments"], [])
        send.assert_called_once()

    @patch("core.outgoing_email_service._send_with_resend_api", return_value=True)
    def test_invalid_recipients_and_attachment_types_are_rejected(self, send):
        invalid_recipient = self.post_email(to="not-an-email")
        invalid_file = SimpleUploadedFile(
            "payload.html", b"<script>bad</script>", content_type="text/html"
        )
        invalid_attachment = self.client.post(
            self.collection_url,
            self.message_data(attachments=invalid_file),
            format="multipart",
            HTTP_IDEMPOTENCY_KEY="invalid-file-key-001",
        )

        self.assertEqual(invalid_recipient.status_code, 400)
        self.assertEqual(invalid_attachment.status_code, 400)
        self.assertEqual(OutgoingEmail.objects.count(), 0)
        send.assert_not_called()

    def test_word_documents_are_allowed_as_attachments(self):
        uploaded = SimpleUploadedFile(
            "reservation.docx",
            b"PK\x03\x04office-document-content",
            content_type=(
                "application/vnd.openxmlformats-officedocument."
                "wordprocessingml.document"
            ),
        )

        attachments = _validated_attachments([uploaded])

        self.assertEqual(len(attachments), 1)
        self.assertEqual(attachments[0]["file_name"], "reservation.docx")
        self.assertEqual(attachments[0]["content_type"], uploaded.content_type)

    def test_attachment_count_and_individual_size_limits_are_enforced(self):
        with self.assertRaises(ValidationError):
            _validated_attachments([None] * (MAX_ATTACHMENT_COUNT + 1))

        with self.assertRaises(ValidationError):
            _validated_attachments(
                [SimpleNamespace(size=MAX_ATTACHMENT_SIZE + 1)]
            )


@override_settings(RESEND_API_KEY="test-resend-key")
class ResendOutgoingEmailPayloadTests(TestCase):
    @patch("core.email_notifications.urlopen")
    def test_resend_payload_includes_cc_bcc_and_idempotency_key(self, urlopen):
        response = urlopen.return_value.__enter__.return_value
        response.status = 200

        succeeded = _send_with_resend_api(
            subject="Contract test",
            message="Text",
            recipients=["to@example.com"],
            cc_recipients=["cc@example.com"],
            bcc_recipients=["bcc@example.com"],
            reference="test",
            from_email="Kalitusi Nature Resort <info@kalitusi.com>",
            idempotency_key="resend-payload-key-01",
        )

        request = urlopen.call_args.args[0]
        payload = json.loads(request.data.decode("utf-8"))
        self.assertTrue(succeeded)
        self.assertEqual(payload["from"], "Kalitusi Nature Resort <info@kalitusi.com>")
        self.assertEqual(payload["reply_to"], "info@kalitusi.com")
        self.assertEqual(payload["cc"], ["cc@example.com"])
        self.assertEqual(payload["bcc"], ["bcc@example.com"])
        self.assertEqual(request.get_header("Idempotency-key"), "resend-payload-key-01")
