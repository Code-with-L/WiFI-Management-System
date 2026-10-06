"""Minimal, dependency-light client for Safaricom's Daraja M-Pesa API
(STK Push / "Lipa na M-Pesa Online").

Design notes:
- OAuth access tokens are cached slightly under their real TTL (capped at 50
  minutes) through Django's cache framework so we do not hammer the auth
  endpoint. This requires a *shared* cache such as Redis; with a per-process
  LocMemCache every gunicorn worker fetches its own token.
- Network errors (timeouts/connection errors) and 5xx responses are retried
  with exponential backoff. 4xx application errors are NOT retried, because
  retrying a bad request cannot fix it.
- Secrets (consumer secret, passkey, password, access token) are never logged,
  not even partially.
"""

import base64
import logging
import time
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

import requests
from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger("payments.daraja")

NAIROBI_TZ = ZoneInfo("Africa/Nairobi")

# Rejected outright: an unsigned callback endpoint guarded by a placeholder
# secret is an open door, so fail loudly instead.
PLACEHOLDER_CALLBACK_SECRET = "change-me-to-a-long-random-token"

# The public callback path. Deliberately says nothing about the payment rail:
# no "mpesa", no "safaricom", no "daraja", no "stk".
#
# The endpoint is unauthenticated apart from the secret in the path, so its URL is
# handed to Daraja, pasted into the merchant portal, read over the phone by
# support staff and quoted in tickets. Naming the provider buys an attacker
# nothing they could not learn from the Daraja docs, and it does advertise a
# Kenyan mobile-money integration to anyone who scans the site. The provider
# names live where they belong: in the code, the config and this module.
#
# One definition, imported by the URL conf, the redaction middleware and the
# docs, so the path cannot drift between the three. Keep the trailing slash off:
# it is joined with the secret, which is then followed by the closing slash.
CALLBACK_PATH_PREFIX = "/api/pay/cb/"


class DarajaError(Exception):
    """Base exception for all Daraja client errors."""


class DarajaConfigError(DarajaError):
    """Raised when the environment is not configured for M-Pesa."""


class DarajaAuthError(DarajaError):
    """Raised when we fail to obtain an OAuth access token."""


class DarajaNetworkError(DarajaError):
    """Raised on connection/timeout errors after retries are exhausted."""


class DarajaAPIError(DarajaError):
    """Raised when Daraja returns a non-success response to an API call."""

    def __init__(self, message, *, status_code=None, response_body=None):
        super().__init__(message)
        self.status_code = status_code
        self.response_body = response_body or {}


class DarajaClient:
    """Thin client around the Daraja STK Push API."""

    def __init__(self):
        self.env = getattr(settings, "MPESA_ENV", "sandbox")
        self.base_url = (
            "https://api.safaricom.co.ke"
            if self.env == "production"
            else "https://sandbox.safaricom.co.ke"
        )
        self.consumer_key = settings.MPESA_CONSUMER_KEY
        self.consumer_secret = settings.MPESA_CONSUMER_SECRET
        self.shortcode = settings.MPESA_SHORTCODE
        self.passkey = settings.MPESA_PASSKEY
        self.transaction_type = getattr(
            settings, "MPESA_TRANSACTION_TYPE", "CustomerPayBillOnline"
        )
        self.timeout = getattr(settings, "MPESA_TIMEOUT_SECONDS", 15)
        self.max_retries = getattr(settings, "MPESA_MAX_RETRIES", 3)
        self.backoff_factor = getattr(settings, "MPESA_BACKOFF_FACTOR", 1.5)

        self._validate_config()

    def _validate_config(self):
        missing = [
            name
            for name in (
                "MPESA_CONSUMER_KEY",
                "MPESA_CONSUMER_SECRET",
                "MPESA_SHORTCODE",
                "MPESA_PASSKEY",
            )
            if not getattr(settings, name, "")
        ]
        if missing:
            raise DarajaConfigError(
                "M-Pesa is not configured; set " + ", ".join(missing) + " in the environment."
            )

    # ---------------------------------------------------------------- utils

    def _timestamp(self):
        return datetime.now(NAIROBI_TZ).strftime("%Y%m%d%H%M%S")

    def _password(self, timestamp):
        """Build the base64(shortcode + passkey + timestamp) Daraja expects."""
        raw = f"{self.shortcode}{self.passkey}{timestamp}".encode("utf-8")
        return base64.b64encode(raw).decode("utf-8")

    def _sleep_before_retry(self, attempt):
        time.sleep(self.backoff_factor * (2 ** (attempt - 1)))

    def _request(self, method, url, *, headers=None, json=None, auth=None):
        """Perform an HTTP request, retrying transport errors and 5xx replies."""
        last_exc = None

        for attempt in range(1, self.max_retries + 1):
            try:
                response = requests.request(
                    method,
                    url,
                    headers=headers,
                    json=json,
                    auth=auth,
                    timeout=self.timeout,
                )
            except (requests.ConnectionError, requests.Timeout) as exc:
                last_exc = exc
                logger.warning(
                    "Daraja network error on attempt %s/%s (%s): %s",
                    attempt,
                    self.max_retries,
                    url,
                    exc.__class__.__name__,
                )
                if attempt < self.max_retries:
                    self._sleep_before_retry(attempt)
                    continue
                raise DarajaNetworkError(
                    f"Network error contacting Daraja after {self.max_retries} attempts"
                ) from exc

            if response.status_code >= 500 and attempt < self.max_retries:
                logger.warning(
                    "Daraja server error %s on attempt %s/%s (%s)",
                    response.status_code,
                    attempt,
                    self.max_retries,
                    url,
                )
                self._sleep_before_retry(attempt)
                continue

            return response

        raise DarajaNetworkError("Network error contacting Daraja") from last_exc

    # --------------------------------------------------------------- token

    def _get_access_token(self):
        cache_key = f"daraja:access_token:{self.env}:{self.shortcode}"
        token = cache.get(cache_key)
        if token:
            return token

        url = f"{self.base_url}/oauth/v1/generate?grant_type=client_credentials"
        response = self._request(
            "GET", url, auth=(self.consumer_key, self.consumer_secret)
        )

        if response.status_code != 200:
            logger.error("Daraja OAuth failed with HTTP %s", response.status_code)
            raise DarajaAuthError(
                f"Failed to obtain Daraja access token (HTTP {response.status_code})"
            )

        try:
            data = response.json()
            token = data["access_token"]
            expires_in = int(data.get("expires_in", 3600))
        except (ValueError, KeyError, TypeError) as exc:
            raise DarajaAuthError("Unexpected OAuth response from Daraja") from exc

        # Cache a little under the real expiry so a token cannot expire mid-flight.
        cache_timeout = max(min(expires_in - 600, 3000), 60)
        cache.set(cache_key, token, timeout=cache_timeout)
        return token

    # ------------------------------------------------------------ STK push

    def stk_push(self, *, phone, amount, account_reference, transaction_desc, callback_url):
        """Initiate an STK push prompt on the customer's phone.

        `phone` must already be normalized to 254XXXXXXXX. `amount` is a Decimal;
        M-Pesa only accepts whole shillings, so it is rounded at this boundary
        and nowhere else.

        Returns the parsed JSON response (CheckoutRequestID, MerchantRequestID,
        ResponseCode, ...). Raises DarajaAPIError if Daraja rejects the request.
        """
        token = self._get_access_token()
        timestamp = self._timestamp()
        password = self._password(timestamp)
        amount_int = int(Decimal(amount).to_integral_value(rounding=ROUND_HALF_UP))

        payload = {
            "BusinessShortCode": self.shortcode,
            "Password": password,
            "Timestamp": timestamp,
            "TransactionType": self.transaction_type,
            "Amount": amount_int,
            "PartyA": phone,
            "PartyB": self.shortcode,
            "PhoneNumber": phone,
            "CallBackURL": callback_url,
            "AccountReference": str(account_reference)[:12],
            "TransactionDesc": str(transaction_desc)[:13],
        }
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        url = f"{self.base_url}/mpesa/stkpush/v1/processrequest"

        response = self._request("POST", url, headers=headers, json=payload)
        try:
            data = response.json()
        except ValueError:
            data = {}

        if response.status_code != 200 or str(data.get("ResponseCode")) != "0":
            message = (
                data.get("errorMessage")
                or data.get("ResponseDescription")
                or f"HTTP {response.status_code}"
            )
            logger.error("Daraja STK push rejected: %s", message)
            raise DarajaAPIError(message, status_code=response.status_code, response_body=data)

        return data

    # ----------------------------------------------------------- STK query

    def stk_query(self, checkout_request_id):
        """Ask Daraja for the final status of a previously initiated STK push.

        Useful for reconciling payments whose callback never arrived. The
        response carries only ResultCode/ResultDesc: it does NOT include the
        amount paid or the receipt number, so a success from here cannot be
        fully verified and must be flagged for manual review.

        Raises DarajaAPIError if the transaction is still processing or Daraja
        returns an error.
        """
        token = self._get_access_token()
        timestamp = self._timestamp()
        password = self._password(timestamp)

        payload = {
            "BusinessShortCode": self.shortcode,
            "Password": password,
            "Timestamp": timestamp,
            "CheckoutRequestID": checkout_request_id,
        }
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        url = f"{self.base_url}/mpesa/stkpushquery/v1/query"

        response = self._request("POST", url, headers=headers, json=payload)
        try:
            data = response.json()
        except ValueError:
            data = {}

        if response.status_code != 200 or "errorCode" in data:
            message = data.get("errorMessage") or f"HTTP {response.status_code}"
            raise DarajaAPIError(message, status_code=response.status_code, response_body=data)

        return data


def callback_url(secret):
    """Build the public callback URL handed to Daraja."""
    base = getattr(settings, "MPESA_CALLBACK_BASE_URL", "").rstrip("/")
    if not base:
        raise DarajaConfigError(
            "MPESA_CALLBACK_BASE_URL is not set; Daraja has nowhere to send the callback."
        )
    if not secret or secret == PLACEHOLDER_CALLBACK_SECRET:
        raise DarajaConfigError(
            "MPESA_CALLBACK_SECRET is missing or still the placeholder from "
            ".env.example. Generate one with: "
            'python -c "import secrets; print(secrets.token_urlsafe(32))"'
        )
    return f"{base}{CALLBACK_PATH_PREFIX}{secret}/"