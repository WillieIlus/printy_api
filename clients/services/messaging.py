"""Provider-agnostic client messaging (law 10.5 / 10.6).

No vendor is hard-wired. A provider implements :class:`MessagingProvider`; the
default :class:`StubMessagingProvider` sends nothing. Every attempt — sent,
queued, failed or skipped for opt-out — is written to
:class:`~clients.models.MessageDelivery` with its status.

Audit #7:

* The stub used to log the full message body (including plaintext OTP codes)
  and record the delivery as ``SENT``. It now logs only the channel, a masked
  recipient and the body length, and records the delivery as ``QUEUED`` (not
  sent) in dev/test. Outside dev/test there is no stub fallback: the delivery
  is recorded as ``FAILED`` and an error is logged, so callers (the OTP
  request view) can tell the client the code was not sent.
* Callers pass ``redact=`` for secrets in the body (the OTP code). The real
  body goes to the provider; the stored ``MessageDelivery.body`` has them
  masked.
"""
from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from django.conf import settings
from django.utils import timezone

from clients.models import ClientContactPreference, MessageDelivery
from clients.services.phone import normalize_client_phone

logger = logging.getLogger(__name__)


@dataclass
class DeliveryResult:
    ok: bool
    provider: str
    message_id: str = ""
    error: str = ""
    raw: dict = field(default_factory=dict)
    # True when the provider accepted the message without delivering it (the
    # dev/test stub). The delivery is recorded as QUEUED, never SENT.
    queued: bool = False


STUB_NOT_ALLOWED_ERROR = "No SMS/WhatsApp provider is configured; the message was not sent."


def stub_messaging_allowed() -> bool:
    """The logging stub may stand in for a provider only in dev and tests."""
    explicit = getattr(settings, "MESSAGE_STUB_ALLOWED", None)
    if explicit is not None:
        return bool(explicit)
    app_env = str(getattr(settings, "APP_ENV", "") or "").strip().lower()
    return bool(getattr(settings, "DEBUG", False)) or app_env in {"local", "dev", "development", "test"}


def mask_recipient(recipient: str) -> str:
    value = str(recipient or "")
    if len(value) <= 4:
        return "*" * len(value)
    return "*" * (len(value) - 4) + value[-4:]


def redact_text(text: str, secrets_to_hide=()) -> str:
    result = str(text or "")
    for secret in secrets_to_hide or ():
        secret = str(secret or "")
        if secret:
            result = result.replace(secret, "*" * len(secret))
    return result


class MessagingProvider(ABC):
    """Interface every messaging provider must implement."""

    name = "base"

    @abstractmethod
    def send(self, *, recipient: str, body: str, channel: str) -> DeliveryResult:  # pragma: no cover - interface
        raise NotImplementedError


class StubMessagingProvider(MessagingProvider):
    """Stands in when no real provider is configured. It never sends.

    In dev/test the message is reported as queued (not sent). Anywhere else it
    fails, so an unsent OTP or link is never recorded as delivered. The body is
    never logged: it can hold a one-time code.
    """

    name = "stub"

    def send(self, *, recipient: str, body: str, channel: str) -> DeliveryResult:
        if not stub_messaging_allowed():
            logger.error(
                "stub_message_refused channel=%s recipient=%s: %s",
                channel,
                mask_recipient(recipient),
                STUB_NOT_ALLOWED_ERROR,
            )
            return DeliveryResult(ok=False, provider=self.name, error=STUB_NOT_ALLOWED_ERROR)
        logger.info(
            "stub_message_not_sent channel=%s recipient=%s body_length=%s",
            channel,
            mask_recipient(recipient),
            len(body or ""),
        )
        return DeliveryResult(ok=True, provider=self.name, queued=True)


class ConsoleMessagingProvider(MessagingProvider):
    """Local fake for development: prints the full message to the server log.

    The stub deliberately never logs bodies (they can hold OTP codes), which
    makes phone verification impossible to complete locally. This provider is
    the explicit local-development escape hatch: select it with
    ``MESSAGE_PROVIDER=console`` and codes appear in the dev server log so the
    onboarding journey can be walked end to end. Outside dev/test it refuses
    exactly like the stub — a production server can never silently "send"
    codes into its own log.
    """

    name = "console"

    def send(self, *, recipient: str, body: str, channel: str) -> DeliveryResult:
        if not stub_messaging_allowed():
            logger.error(
                "console_message_refused channel=%s recipient=%s: %s",
                channel,
                mask_recipient(recipient),
                STUB_NOT_ALLOWED_ERROR,
            )
            return DeliveryResult(ok=False, provider=self.name, error=STUB_NOT_ALLOWED_ERROR)
        # WARNING on purpose: the dev LOGGING config drops INFO for this
        # logger, and a fake provider printing secrets must stay visible.
        logger.warning(
            "LOCAL SMS (fake provider) channel=%s to=%s body=%s",
            channel,
            recipient,
            body,
        )
        return DeliveryResult(ok=True, provider=self.name, queued=True)


class AfricaTalkingMessagingProvider(MessagingProvider):
    """Africa's Talking SMS (law 43) - the Kenya provider behind the abstraction.

    Bulk endpoint: POST {host}/version1/messaging/bulk with an ``apiKey``
    header and JSON ``{username, senderId, message, phoneNumbers[]}``; a
    recipient is accepted when its ``statusCode`` is 101. The sender ID must
    be a registered alphanumeric/short code for Kenya. Sandbox uses
    ``username="sandbox"`` credentials against the sandbox host in tests.
    The HTTP callable is injectable for tests; the default uses urllib.
    """

    name = "africastalking"

    def __init__(self, *, username=None, api_key=None, sender_id=None, environment=None, http_post=None):
        self.username = str(
            username if username is not None else getattr(settings, "AFRICAS_TALKING_USERNAME", "")
        ).strip()
        self.api_key = str(
            api_key if api_key is not None else getattr(settings, "AFRICAS_TALKING_API_KEY", "")
        ).strip()
        self.sender_id = str(
            sender_id if sender_id is not None else getattr(settings, "AFRICAS_TALKING_SENDER_ID", "")
        ).strip()
        env = str(
            environment if environment is not None else getattr(settings, "AFRICAS_TALKING_ENV", "live")
        ).strip().lower()
        host = (
            "https://api.sandbox.africastalking.com"
            if env == "sandbox"
            else "https://api.africastalking.com"
        )
        self.url = f"{host}/version1/messaging/bulk"
        self._http_post = http_post or self._urllib_post

    @staticmethod
    def _urllib_post(url, *, json_payload, headers, timeout=10):
        import json as _json
        import urllib.error
        import urllib.request

        request = urllib.request.Request(
            url,
            data=_json.dumps(json_payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.status, _json.loads(response.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as exc:
            try:
                body = _json.loads(exc.read().decode("utf-8") or "{}")
            except Exception:
                body = {}
            return exc.code, body

    def send(self, *, recipient: str, body: str, channel: str) -> DeliveryResult:
        if channel != MessageDelivery.Channel.SMS:
            return DeliveryResult(
                ok=False, provider=self.name, error=f"Africa's Talking provider does not support channel {channel!r}."
            )
        if not self.username or not self.api_key or not self.sender_id:
            return DeliveryResult(
                ok=False,
                provider=self.name,
                error=(
                    "Africa's Talking is not configured (username, API key and "
                    "registered sender ID are required); the message was not sent."
                ),
            )
        payload = {
            "username": self.username,
            "senderId": self.sender_id,
            "message": body,
            "phoneNumbers": [recipient],
        }
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "apiKey": self.api_key,
        }
        try:
            _status, data = self._http_post(self.url, json_payload=payload, headers=headers)
        except Exception as exc:  # provider failure is recorded, never raised
            return DeliveryResult(ok=False, provider=self.name, error=str(exc)[:255])
        recipients = (((data or {}).get("SMSMessageData") or {}).get("Recipients") or [])
        first = recipients[0] if recipients else {}
        if str(first.get("statusCode")) == "101":
            return DeliveryResult(
                ok=True,
                provider=self.name,
                message_id=str(first.get("messageId") or ""),
            )
        detail = first.get("status") or (data or {}).get("SMSMessageData", {}).get("Message") or "rejected"
        return DeliveryResult(
            ok=False,
            provider=self.name,
            error=f"Africa's Talking rejected the SMS ({first.get('statusCode') or 'no-status'}): {detail}"[:255],
        )


class TextbeeMessagingProvider(MessagingProvider):
    """TextBee SMS (textbee.dev) behind the same abstraction.

    TextBee is a device-based gateway: the message goes out through a
    paired Android phone's SIM (the account's default device unless
    ``TEXTBEE_DEVICE_ID`` pins one), not a telco aggregator. The official
    SDK's ``send_sms`` answers in one of two shapes: queued
    (``smsBatchId`` present — accepted, dispatched to the device later) or
    immediate (``successCount`` — handed to the device now). Queued is
    recorded as QUEUED, never SENT, so a phone that is off or out of airtime
    cannot look delivered. Recipients are sent in international format
    (``+2547…``). The SDK client is injectable for tests; the real client
    is built lazily so importing this module never requires the package.
    """

    name = "textbee"

    def __init__(self, *, api_key=None, base_url=None, device_id=None, client=None):
        self.api_key = str(
            api_key if api_key is not None else getattr(settings, "TEXTBEE_API_KEY", "")
        ).strip()
        self.base_url = str(
            base_url if base_url is not None else getattr(settings, "TEXTBEE_BASE_URL", "") or ""
        ).strip()
        self.device_id = str(
            device_id if device_id is not None else getattr(settings, "TEXTBEE_DEVICE_ID", "") or ""
        ).strip()
        self._client = client

    def _get_client(self):
        if self._client is None:
            from textbee import Textbee

            kwargs = {"base_url": self.base_url} if self.base_url else {}
            self._client = Textbee(api_key=self.api_key, **kwargs)
        return self._client

    @staticmethod
    def _international(recipient: str) -> str:
        """Printy's normalised ``2547…`` becomes TextBee's ``+2547…``."""
        value = str(recipient or "").strip().replace(" ", "")
        if value and not value.startswith("+") and value.isdigit():
            return "+" + value
        return value

    def send(self, *, recipient: str, body: str, channel: str) -> DeliveryResult:
        if channel != MessageDelivery.Channel.SMS:
            return DeliveryResult(
                ok=False, provider=self.name, error=f"TextBee provider does not support channel {channel!r}."
            )
        if not self.api_key:
            return DeliveryResult(
                ok=False,
                provider=self.name,
                error=(
                    "TextBee is not configured (TEXTBEE_API_KEY is required); "
                    "the message was not sent."
                ),
            )
        result = {}
        try:
            result = self._get_client().send_sms(
                recipients=[self._international(recipient)],
                message=body,
                device_id=self.device_id or None,
            ) or {}
        except Exception as exc:  # provider failure is recorded, never raised
            status = getattr(exc, "status", None)
            detail = getattr(exc, "message", None) or str(exc)
            if status:
                detail = f"TextBee rejected the SMS ({status}): {detail}"
            return DeliveryResult(ok=False, provider=self.name, error=str(detail)[:255])
        if "smsBatchId" in result:
            return DeliveryResult(
                ok=True,
                provider=self.name,
                queued=True,
                message_id=str(result.get("smsBatchId") or ""),
                raw=result,
            )
        if result.get("successCount"):
            if result.get("warning"):
                logger.warning(
                    "TextBee SMS dispatched with warning recipient=%s warning=%s",
                    mask_recipient(recipient),
                    result["warning"],
                )
            return DeliveryResult(ok=True, provider=self.name, raw=result)
        return DeliveryResult(
            ok=False,
            provider=self.name,
            error=(
                f"TextBee did not accept the SMS "
                f"(successCount={result.get('successCount')}, "
                f"failures={result.get('failureCount')})."
            )[:255],
            raw=result,
        )


def get_provider() -> MessagingProvider:
    """Return the configured provider (law 43): Africa's Talking, TextBee or the stub."""
    configured = str(getattr(settings, "MESSAGE_PROVIDER", "stub") or "stub").strip().lower()
    if configured == "console":
        return ConsoleMessagingProvider()
    if configured == "africastalking":
        provider = AfricaTalkingMessagingProvider()
        if not (provider.username and provider.api_key and provider.sender_id):
            if stub_messaging_allowed():
                # Local onboarding must stay testable before real credentials
                # exist: fall back to the console fake, loudly, so the state
                # is visible in the dev server log instead of silent.
                logger.warning(
                    "MESSAGE_PROVIDER=africastalking but username/API key/sender ID "
                    "are not configured; using the LOCAL console SMS fake for now. "
                    "Set AFRICAS_TALKING_USERNAME, AFRICAS_TALKING_API_KEY and "
                    "AFRICAS_TALKING_SENDER_ID (see .env.example) to send real SMS."
                )
                return ConsoleMessagingProvider()
            logger.error(
                "MESSAGE_PROVIDER=africastalking but username/API key/sender ID are "
                "not configured; SMS sends will fail until they are set."
            )
        return provider
    if configured == "textbee":
        provider = TextbeeMessagingProvider()
        if not provider.api_key:
            if stub_messaging_allowed():
                # Same local-dev escape hatch as africastalking above: keep
                # phone onboarding walkable before real credentials exist.
                logger.warning(
                    "MESSAGE_PROVIDER=textbee but TEXTBEE_API_KEY is not "
                    "configured; using the LOCAL console SMS fake for now. "
                    "Set TEXTBEE_API_KEY (see .env.example) to send real SMS."
                )
                return ConsoleMessagingProvider()
            logger.error(
                "MESSAGE_PROVIDER=textbee but TEXTBEE_API_KEY is not "
                "configured; SMS sends will fail until it is set."
            )
        return provider
    if configured == "stub":
        return StubMessagingProvider()
    # Any other name resolves to the stub so the absence of a real provider
    # is explicit at call time (FAILED in production), never silent.
    logger.warning("Unknown MESSAGE_PROVIDER %r; falling back to the logging stub.", configured)
    return StubMessagingProvider()


def client_has_opted_out(phone_normalized: str) -> bool:
    phone = str(phone_normalized or "").strip()
    if not phone:
        return False
    preference = ClientContactPreference.objects.filter(phone_normalized=phone).first()
    return bool(preference and preference.opted_out)


def set_client_opt_out(phone_normalized: str, opted_out: bool = True) -> ClientContactPreference:
    phone = normalize_client_phone(phone_normalized)
    preference, _ = ClientContactPreference.objects.get_or_create(phone_normalized=phone)
    preference.opted_out = bool(opted_out)
    preference.opted_out_at = timezone.now() if opted_out else None
    preference.save(update_fields=["opted_out", "opted_out_at", "updated_at"])
    return preference


def build_client_message_body(message: str, *, manager_name: str = "") -> str:
    """Wrap a message so it is clear it comes from Printy on behalf of a manager."""
    manager_name = str(manager_name or "").strip()
    attribution = (
        f"This message is from Printy on behalf of {manager_name}."
        if manager_name
        else "This message is from Printy on behalf of your print manager."
    )
    return f"{attribution} {str(message or '').strip()}".strip()


def send_client_message(
    *,
    recipient: str,
    message: str,
    channel: str = MessageDelivery.Channel.SMS,
    manager_name: str = "",
    quote_request=None,
    client=None,
    redact=(),
    respect_opt_out: bool = True,
) -> MessageDelivery:
    """Deliver (or skip) one client message and log the attempt.

    Opt-out is honoured before any provider call. Strings in ``redact`` (an
    OTP code) are masked in the stored body and in any error text.

    ``respect_opt_out=False`` is for messages the account holder asks for
    themselves (verifying their own phone number). A manager opt-out must never
    stop a person from verifying the number they own.
    """
    try:
        normalized = normalize_client_phone(recipient)
    except Exception:
        normalized = str(recipient or "").strip()

    delivery = MessageDelivery(
        quote_request=quote_request,
        client=client,
        recipient=normalized or str(recipient or "").strip(),
        channel=channel,
        body=redact_text(build_client_message_body(message, manager_name=manager_name), redact),
        attempted_at=timezone.now(),
    )
    provider_body = build_client_message_body(message, manager_name=manager_name)

    if respect_opt_out and normalized and ClientContactPreference.objects.filter(
        phone_normalized=normalized, opted_out=True
    ).exists():
        delivery.status = MessageDelivery.Status.SKIPPED_OPT_OUT
        delivery.provider = ""
        delivery.save()
        return delivery

    provider = get_provider()
    delivery.provider = provider.name
    try:
        result = provider.send(recipient=delivery.recipient, body=provider_body, channel=channel)
    except Exception as exc:  # a provider failure is recorded, never raised to the caller
        delivery.status = MessageDelivery.Status.FAILED
        delivery.error = redact_text(str(exc), redact)[:255]
        delivery.save()
        _enqueue_sms_retry(delivery)
        return delivery

    if result.ok and result.queued:
        # Accepted but not delivered (dev/test stub): never claim SENT.
        delivery.status = MessageDelivery.Status.QUEUED
        delivery.provider_message_id = result.message_id
    elif result.ok:
        delivery.status = MessageDelivery.Status.SENT
        delivery.provider_message_id = result.message_id
        delivery.sent_at = timezone.now()
    else:
        delivery.status = MessageDelivery.Status.FAILED
        delivery.error = redact_text(str(result.error or ""), redact)[:255]
    delivery.save()
    _enqueue_sms_retry(delivery)
    return delivery


def _enqueue_sms_retry(delivery: MessageDelivery) -> None:
    """Queue a delayed retry for a failed delivery when the worker is on.

    Deliveries whose stored body was redacted (OTP codes are masked with
    ``*``) are skipped: resending masked text would text the customer a
    wrong code. The queue handler double-checks the same rule.
    """
    if delivery.status != MessageDelivery.Status.FAILED:
        return
    if "***" in (delivery.body or ""):
        return
    try:
        from realtime import queue as task_queue

        if task_queue.enabled():
            task_queue.enqueue("retry_sms", {"delivery_id": delivery.pk}, delay_seconds=60)
    except Exception:  # noqa: BLE001 - retries are best-effort, never break sending
        pass


__all__ = [
    "AfricaTalkingMessagingProvider",
    "TextbeeMessagingProvider",
    "DeliveryResult",
    "MessagingProvider",
    "StubMessagingProvider",
    "get_provider",
    "mask_recipient",
    "redact_text",
    "stub_messaging_allowed",
    "client_has_opted_out",
    "set_client_opt_out",
    "build_client_message_body",
    "send_client_message",
]
