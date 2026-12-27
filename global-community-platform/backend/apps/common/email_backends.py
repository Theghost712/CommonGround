"""Django email backend that sends mail through the Gmail API (HTTPS)."""
import base64
import logging
import os

from django.core.exceptions import ImproperlyConfigured
from django.core.mail.backends.base import BaseEmailBackend
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

logger = logging.getLogger(__name__)
GMAIL_SEND_SCOPE = "https://www.googleapis.com/auth/gmail.send"


class GmailAPIEmailBackend(BaseEmailBackend):
    """Send Django EmailMessage objects using users.messages.send."""

    def __init__(self, fail_silently=False, **kwargs):
        super().__init__(fail_silently=fail_silently)
        self._service = None

    def _get_service(self):
        if self._service is not None:
            return self._service

        client_id = os.getenv("GMAIL_CLIENT_ID", "").strip()
        client_secret = os.getenv("GMAIL_CLIENT_SECRET", "").strip()
        refresh_token = os.getenv("GMAIL_REFRESH_TOKEN", "").strip()
        if not all((client_id, client_secret, refresh_token)):
            raise ImproperlyConfigured(
                "Gmail API email requires GMAIL_CLIENT_ID, "
                "GMAIL_CLIENT_SECRET and GMAIL_REFRESH_TOKEN."
            )

        credentials = Credentials(
            token=None,
            refresh_token=refresh_token,
            token_uri="https://oauth2.googleapis.com/token",
            client_id=client_id,
            client_secret=client_secret,
            scopes=[GMAIL_SEND_SCOPE],
        )
        self._service = build(
            "gmail", "v1", credentials=credentials, cache_discovery=False
        )
        return self._service

    def send_messages(self, email_messages):
        if not email_messages:
            return 0

        sent = 0
        for email_message in email_messages:
            try:
                message = email_message.message()
                raw = base64.urlsafe_b64encode(message.as_bytes()).decode("ascii")
                self._get_service().users().messages().send(
                    userId="me", body={"raw": raw}
                ).execute()
                sent += 1
            except Exception:
                if not self.fail_silently:
                    raise
                logger.exception("Gmail API failed to send an email.")
        return sent
