import hashlib
import json
import logging
import os
import re
from html import escape
from html.parser import HTMLParser
from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.exceptions import APIException, ValidationError

from .email_notifications import _send_with_resend_api
from .models import (
    OutgoingEmail,
    OutgoingEmailAttachment,
    OutgoingEmailAttempt,
    OutgoingEmailDraft,
    ResortConfiguration,
)

logger = logging.getLogger(__name__)


class IdempotencyConflict(APIException):
    status_code = 409
    default_detail = "This Idempotency-Key was already used for different content."
    default_code = "idempotency_conflict"

MAX_ATTACHMENT_COUNT = 10
MAX_ATTACHMENT_SIZE = 10 * 1024 * 1024
MAX_TOTAL_ATTACHMENT_SIZE = 25 * 1024 * 1024
MAX_RECIPIENT_COUNT = 50
MAX_BODY_LENGTH = 100_000
SENDER = "Kalitusi Nature Resort <info@kalitusi.com>"
OUTGOING_EMAIL_LOGO_URL = (
    "https://admin.kalitusi.com/Kalitusi_Nature_Resort_Sunset_Logo.png"
)
OUTGOING_EMAIL_WEBSITE = "https://www.kalitusi.com"
ALLOWED_ATTACHMENT_TYPES = {
    ".pdf": ("application/pdf", "application/pdf"),
    ".doc": ("application/msword", "application/msword"),
    ".docx": (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ),
    ".xls": ("application/vnd.ms-excel", "application/vnd.ms-excel"),
    ".xlsx": (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ),
    ".ppt": ("application/vnd.ms-powerpoint", "application/vnd.ms-powerpoint"),
    ".pptx": (
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ),
    ".txt": ("text/plain", "text/plain"),
    ".csv": ("text/csv", "text/csv"),
    ".png": ("image/png", "image/png"),
    ".jpg": ("image/jpeg", "image/jpeg"),
    ".jpeg": ("image/jpeg", "image/jpeg"),
    ".gif": ("image/gif", "image/gif"),
    ".webp": ("image/webp", "image/webp"),
}
ALLOWED_HTML_TAGS = frozenset(
    {
        "a",
        "b",
        "blockquote",
        "br",
        "div",
        "em",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "i",
        "li",
        "ol",
        "p",
        "s",
        "span",
        "strong",
        "u",
        "ul",
    }
)
VOID_HTML_TAGS = frozenset({"br"})
BLOCKED_HTML_TAGS = frozenset(
    {"iframe", "object", "script", "style", "svg", "template"}
)
IDEMPOTENCY_KEY_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")


class _SafeEmailHTMLParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.output = []
        self.blocked = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if self.blocked:
            if tag in BLOCKED_HTML_TAGS:
                self.blocked.append(tag)
            return
        if tag in BLOCKED_HTML_TAGS:
            self.blocked.append(tag)
            return
        if tag not in ALLOWED_HTML_TAGS:
            return
        if tag == "a":
            href = next(
                (value for name, value in attrs if name.lower() == "href"), None
            )
            if href and _safe_email_link(href):
                self.output.append(
                    f'<a href="{escape(href, quote=True)}" '
                    'target="_blank" rel="noopener noreferrer">'
                )
                return
        self.output.append(f"<{tag}>")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag.lower() not in VOID_HTML_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if self.blocked:
            for index in range(len(self.blocked) - 1, -1, -1):
                if self.blocked[index] == tag:
                    del self.blocked[index:]
                    break
            return
        if tag in ALLOWED_HTML_TAGS and tag not in VOID_HTML_TAGS:
            self.output.append(f"</{tag}>")

    def handle_data(self, data):
        if not self.blocked:
            self.output.append(escape(data, quote=False))

    def handle_entityref(self, name):
        if not self.blocked:
            self.output.append(f"&amp;{escape(name)};")

    def handle_charref(self, name):
        if not self.blocked:
            self.output.append(f"&amp;#{escape(name)};")


def _safe_email_link(value):
    value = value.strip()
    if not value or any(ord(char) < 32 for char in value):
        return False
    lowered = value.lower()
    if lowered.startswith("mailto:"):
        try:
            validate_email(value[7:].split("?", 1)[0])
            return True
        except DjangoValidationError:
            return False
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    if parsed.scheme:
        return parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc)
    return not value.startswith(("//", "\\\\")) and not value.lower().startswith(
        ("javascript:", "data:", "vbscript:")
    )


def sanitize_email_html(value):
    if not isinstance(value, str):
        raise ValidationError({"body_html": "Must be a string."})
    if len(value) > MAX_BODY_LENGTH:
        raise ValidationError({"body_html": "Must not exceed 100000 characters."})
    parser = _SafeEmailHTMLParser()
    parser.feed(value)
    parser.close()
    return "".join(parser.output)


def parse_recipients(value, field, required=False):
    if value is None:
        values = []
    elif isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith("["):
            try:
                decoded = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValidationError(
                    {field: "Recipient arrays must be valid JSON."}
                ) from exc
            if not isinstance(decoded, list):
                raise ValidationError({field: "Must be an array of email addresses."})
            values = decoded
        else:
            values = [value]
    elif isinstance(value, (list, tuple)):
        if any(not isinstance(item, str) for item in value):
            raise ValidationError({field: "Recipient values must be email addresses."})
        values = list(value)
    else:
        raise ValidationError({field: "Must be a string or a list of email addresses."})

    recipients = []
    for item in values:
        recipients.extend(part.strip() for part in item.replace(";", ",").split(","))
    recipients = [recipient for recipient in recipients if recipient]
    if required and not recipients:
        raise ValidationError({field: "At least one recipient is required."})
    if len(recipients) > MAX_RECIPIENT_COUNT:
        raise ValidationError(
            {field: f"A maximum of {MAX_RECIPIENT_COUNT} recipients is allowed."}
        )
    for recipient in recipients:
        try:
            validate_email(recipient)
        except DjangoValidationError as exc:
            raise ValidationError({field: f"Invalid email address: {recipient}."}) from exc
    return recipients


def validate_email_fields(data, *, require_complete):
    to = parse_recipients(data.get("to"), "to", required=require_complete)
    cc = parse_recipients(data.get("cc"), "cc")
    bcc = parse_recipients(data.get("bcc"), "bcc")
    seen = set()
    for recipient in to + cc + bcc:
        folded = recipient.casefold()
        if folded in seen:
            raise ValidationError(
                {"to": "Recipient addresses must be unique across to, cc, and bcc."}
            )
        seen.add(folded)
    if len(seen) > MAX_RECIPIENT_COUNT:
        raise ValidationError(
            {
                "to": (
                    f"A maximum of {MAX_RECIPIENT_COUNT} recipients across "
                    "to, cc, and bcc is allowed."
                )
            }
        )
    subject = data.get("subject", "")
    body_text = data.get("body_text", "")
    body_html = data.get("body_html", "")
    if not isinstance(subject, str) or not isinstance(body_text, str):
        raise ValidationError({"detail": "Subject and body fields must be strings."})
    if not isinstance(body_html, str):
        raise ValidationError({"body_html": "Must be a string."})
    subject = subject.strip()
    body_text = body_text.strip()
    if len(subject) > 250:
        raise ValidationError({"subject": "Must not exceed 250 characters."})
    if any(char in subject for char in "\r\n"):
        raise ValidationError({"subject": "Line breaks are not allowed."})
    if len(body_text) > MAX_BODY_LENGTH:
        raise ValidationError({"body_text": "Must not exceed 100000 characters."})
    body_html = sanitize_email_html(body_html)
    if require_complete:
        if not subject:
            raise ValidationError({"subject": "This field is required."})
        if not body_text.strip() and not re.sub(r"<[^>]*>", "", body_html).strip():
            raise ValidationError(
                {"body_text": "Provide a plain-text or rich-text message."}
            )
        if not body_text and body_html:
            body_text = re.sub(r"\s+", " ", re.sub(r"<[^>]*>", " ", body_html)).strip()
    return {
        "to": to,
        "cc": cc,
        "bcc": bcc,
        "subject": subject,
        "body_html": body_html,
        "body_text": body_text,
    }


def _validated_attachments(files):
    if len(files) > MAX_ATTACHMENT_COUNT:
        raise ValidationError(
            {"attachments": f"A maximum of {MAX_ATTACHMENT_COUNT} files is allowed."}
        )
    result = []
    total_size = 0
    for uploaded in files:
        if uploaded.size > MAX_ATTACHMENT_SIZE:
            raise ValidationError(
                {
                    "attachments": (
                        f"Each file must be no larger than "
                        f"{MAX_ATTACHMENT_SIZE // (1024 * 1024)} MiB."
                    )
                }
            )
        name = os.path.basename((uploaded.name or "").replace("\\", "/"))
        name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip()
        extension = os.path.splitext(name)[1].lower()
        allowed = ALLOWED_ATTACHMENT_TYPES.get(extension)
        if not name or not allowed:
            raise ValidationError(
                {
                    "attachments": (
                        "Allowed file types are PDF, Office documents, TXT, CSV, "
                        "and PNG, JPEG, GIF, or WebP images."
                    )
                }
            )
        content = uploaded.read()
        if len(content) != uploaded.size:
            raise ValidationError({"attachments": "A file could not be read fully."})
        content_type, accepted_upload_type = allowed
        if uploaded.content_type not in (accepted_upload_type, "application/octet-stream"):
            raise ValidationError(
                {"attachments": f"Unsupported content type for {name}."}
            )
        if extension == ".pdf" and not content.startswith(b"%PDF-"):
            raise ValidationError({"attachments": f"{name} is not a valid PDF."})
        if extension in {".doc", ".xls", ".ppt"} and not content.startswith(
            b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
        ):
            raise ValidationError(
                {"attachments": f"{name} is not a valid legacy Office document."}
            )
        if extension in {".docx", ".xlsx", ".pptx"} and not content.startswith(
            b"PK\x03\x04"
        ):
            raise ValidationError(
                {"attachments": f"{name} is not a valid Office document."}
            )
        if extension == ".png" and not content.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValidationError({"attachments": f"{name} is not a valid PNG image."})
        if extension in {".jpg", ".jpeg"} and not content.startswith(b"\xff\xd8\xff"):
            raise ValidationError({"attachments": f"{name} is not a valid JPEG image."})
        if extension == ".gif" and not content.startswith((b"GIF87a", b"GIF89a")):
            raise ValidationError({"attachments": f"{name} is not a valid GIF image."})
        if extension == ".webp" and not (
            content.startswith(b"RIFF") and content[8:12] == b"WEBP"
        ):
            raise ValidationError({"attachments": f"{name} is not a valid WebP image."})
        if extension in {".txt", ".csv"}:
            try:
                content.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValidationError(
                    {"attachments": f"{name} must contain UTF-8 text."}
                ) from exc
            if b"\x00" in content:
                raise ValidationError({"attachments": f"{name} contains invalid data."})
        total_size += len(content)
        if total_size > MAX_TOTAL_ATTACHMENT_SIZE:
            raise ValidationError(
                {
                    "attachments": (
                        f"Combined attachment size must not exceed "
                        f"{MAX_TOTAL_ATTACHMENT_SIZE // (1024 * 1024)} MiB."
                    )
                }
            )
        result.append(
            {
                "file_name": name[:120],
                "content_type": content_type,
                "size_bytes": len(content),
                "content": content,
            }
        )
    return result


def _payload_hash(fields, attachments):
    fingerprint = {
        **fields,
        "attachments": [
            {
                "file_name": item["file_name"],
                "content_type": item["content_type"],
                "size_bytes": item["size_bytes"],
                "sha256": hashlib.sha256(item["content"]).hexdigest(),
            }
            for item in attachments
        ],
    }
    return hashlib.sha256(
        json.dumps(fingerprint, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def validate_idempotency_key(value):
    if not value or not IDEMPOTENCY_KEY_PATTERN.fullmatch(value):
        raise ValidationError(
            {
                "Idempotency-Key": (
                    "A key of 8 to 128 letters, digits, periods, underscores, "
                    "colons, or hyphens is required."
                )
            }
        )
    return value


def existing_idempotent_email(actor, key, payload_hash):
    email = OutgoingEmail.objects.filter(
        created_by=actor, idempotency_key=key
    ).first()
    if email is None:
        return None
    if email.payload_hash != payload_hash:
        raise IdempotencyConflict()
    return email


def create_outgoing_email(actor, fields, attachments, key, *, draft=None):
    payload_hash = _payload_hash(fields, attachments)
    existing = existing_idempotent_email(actor, key, payload_hash)
    if existing is not None:
        return existing, None, False
    try:
        with transaction.atomic():
            email = OutgoingEmail.objects.create(
                created_by=actor,
                last_attempt_by=actor,
                to=fields["to"],
                cc=fields["cc"],
                bcc=fields["bcc"],
                recipient_search=" ".join(
                    fields["to"] + fields["cc"] + fields["bcc"]
                ),
                from_email=SENDER,
                subject=fields["subject"],
                body_html=fields["body_html"],
                body_text=fields["body_text"],
                idempotency_key=key,
                payload_hash=payload_hash,
                attempt_count=1,
            )
            for item in attachments:
                if draft is None:
                    OutgoingEmailAttachment.objects.create(email=email, **item)
            attempt = OutgoingEmailAttempt.objects.create(
                email=email,
                initiated_by=actor,
                status=OutgoingEmailAttempt.Status.SENDING,
            )
            if draft is not None:
                OutgoingEmailAttachment.objects.filter(draft=draft).update(
                    draft=None, email=email
                )
                draft.status = OutgoingEmailDraft.Status.SENT
                draft.sent_email = email
                draft.updated_by = actor
                draft.save(
                    update_fields=("status", "sent_email", "updated_by", "updated_at")
                )
        return email, attempt, True
    except IntegrityError:
        existing = existing_idempotent_email(actor, key, payload_hash)
        if existing is not None:
            return existing, None, False
        raise


def _record_send_result(email_id, attempt_id, succeeded, error=""):
    now = timezone.now()
    final_status = (
        OutgoingEmail.Status.SENT if succeeded else OutgoingEmail.Status.FAILED
    )
    attempt_status = (
        OutgoingEmailAttempt.Status.SENT
        if succeeded
        else OutgoingEmailAttempt.Status.FAILED
    )
    with transaction.atomic():
        email = OutgoingEmail.objects.select_for_update().get(pk=email_id)
        attempt = OutgoingEmailAttempt.objects.select_for_update().get(pk=attempt_id)
        attempt.status = attempt_status
        attempt.error = "" if succeeded else error[:300]
        attempt.completed_at = now
        attempt.save(update_fields=("status", "error", "completed_at"))
        email.status = final_status
        email.last_error = "" if succeeded else error[:300]
        email.last_attempt_by = attempt.initiated_by
        if succeeded:
            email.sent_at = now
        email.save(
            update_fields=(
                "status",
                "last_error",
                "last_attempt_by",
                "sent_at",
                "updated_at",
            )
        )


def _outgoing_email_html(subject, body_html, body_text, business_phone=""):
    safe_body = body_html or f"<p>{escape(body_text)}</p>"
    phone_html = (
        f" &middot; {escape(business_phone)}" if business_phone else ""
    )
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8"></head>'
        '<body style="margin:0;padding:0;background:#f4f7f4;'
        'font-family:Arial,Helvetica,sans-serif;color:#314239;">'
        '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" '
        'style="width:100%;border-collapse:collapse;background:#f4f7f4;">'
        '<tr><td align="center" style="padding:24px 12px;">'
        '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" '
        'style="width:100%;max-width:680px;border-collapse:collapse;'
        'background:#ffffff;border:1px solid #e4ebe5;border-radius:12px;">'
        '<tr><td align="center" style="padding:24px 20px 16px;">'
        f'<img src="{OUTGOING_EMAIL_LOGO_URL}" alt="Kalitusi Nature Resort" '
        'width="170" style="display:block;width:170px;max-width:100%;height:auto;'
        'border:0;">'
        '<p style="margin:12px 0 0;color:#315541;font-size:12px;'
        'font-weight:bold;letter-spacing:2px;">KALITUSI NATURE RESORT</p>'
        '</td></tr>'
        '<tr><td style="padding:20px 28px;color:#314239;font-size:15px;'
        'line-height:1.7;border-top:1px solid #edf1ed;">'
        f'<h1 style="margin:0 0 18px;color:#254b38;font-size:22px;'
        f'line-height:1.3;">{escape(subject)}</h1>'
        f'{safe_body}'
        '</td></tr>'
        '<tr><td style="padding:16px 28px 22px;border-top:1px solid #edf1ed;'
        'color:#728077;font-size:12px;line-height:1.7;">'
        '<strong style="color:#315541;">Kalitusi Nature Resort</strong><br>'
        f'<a href="{OUTGOING_EMAIL_WEBSITE}" style="color:#315f45;'
        f'text-decoration:none;">{OUTGOING_EMAIL_WEBSITE}</a> &middot; '
        '<a href="mailto:info@kalitusi.com" style="color:#315f45;'
        f'text-decoration:none;">info@kalitusi.com</a>{phone_html}<br>'
        'With kind regards,<br>Kalitusi Nature Resort'
        '</td></tr></table></td></tr></table></body></html>'
    )


def _outgoing_email_text(subject, body_text, business_phone=""):
    contact = [
        "Kalitusi Nature Resort",
        OUTGOING_EMAIL_WEBSITE,
        "info@kalitusi.com",
    ]
    if business_phone:
        contact.append(business_phone)
    return (
        f"Kalitusi Nature Resort\n\nSubject: {subject}\n\n{body_text}\n\n"
        f"With kind regards,\n{chr(10).join(contact)}"
    )


def send_outgoing_email(email, attempt):
    if not settings.RESEND_API_KEY:
        _record_send_result(
            email.pk, attempt.pk, False, "Resend API is not configured."
        )
        return
    attachments = [
        (item.file_name, bytes(item.content), item.content_type)
        for item in email.attachments.all()
    ]
    try:
        configuration = (
            ResortConfiguration.objects.filter(pk=1).only("business_phone").first()
        )
        business_phone = configuration.business_phone if configuration else ""
        succeeded = _send_with_resend_api(
            subject=email.subject,
            message=_outgoing_email_text(
                email.subject, email.body_text, business_phone
            ),
            recipients=email.to,
            cc_recipients=email.cc,
            bcc_recipients=email.bcc,
            reference=f"outgoing email {email.pk}",
            html_message=_outgoing_email_html(
                email.subject,
                email.body_html,
                email.body_text,
                business_phone,
            ),
            attachments=attachments,
            from_email=email.from_email,
            idempotency_key=f"kalitusi-outgoing-email-{email.pk}",
        )
    except Exception:
        logger.exception("Unexpected error while sending outgoing email %s.", email.pk)
        succeeded = False
    _record_send_result(
        email.pk,
        attempt.pk,
        succeeded,
        "" if succeeded else "Resend did not accept the email.",
    )


def retry_outgoing_email(email, actor):
    with transaction.atomic():
        locked = OutgoingEmail.objects.select_for_update().get(pk=email.pk)
        if locked.status != OutgoingEmail.Status.FAILED:
            return None, False
        locked.status = OutgoingEmail.Status.SENDING
        locked.last_attempt_by = actor
        locked.attempt_count += 1
        locked.last_error = ""
        locked.save(
            update_fields=(
                "status",
                "last_attempt_by",
                "attempt_count",
                "last_error",
                "updated_at",
            )
        )
        attempt = OutgoingEmailAttempt.objects.create(
            email=locked,
            initiated_by=actor,
            status=OutgoingEmailAttempt.Status.SENDING,
        )
    send_outgoing_email(locked, attempt)
    locked.refresh_from_db()
    return locked, True
