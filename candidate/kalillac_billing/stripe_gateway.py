"""Stripe implementation of BillingGateway (stripe==16.0.0).

The only module that imports stripe. It verifies webhook signatures with
Stripe's library, and reduces every Stripe object to a Kalillac snapshot
before returning. Stripe errors are converted to BillingProviderError
without their messages, so nothing Stripe-internal reaches callers or logs.

API note: on the API version pinned by this SDK, current_period_end and the
price live on the subscription items, not the Subscription itself.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import stripe

from .config import BillingConfig
from .deadlines import (
    PROVIDER_CALL_BUDGET_SECONDS,
    STRIPE_CONNECT_TIMEOUT_SECONDS,
    STRIPE_MAX_NETWORK_RETRIES,
    STRIPE_READ_TIMEOUT_SECONDS,
    ProviderCallAbandoned,
    call_within,
)
from .gateway import (
    BillingOutcomeUnknown,
    BillingProviderError,
    BillingRequestRefused,
    ChargeState,
    CheckoutSessionPage,
    CheckoutSessionState,
    DisputeState,
    InvoicePage,
    InvoiceState,
    PaymentIntentPage,
    PaymentIntentState,
    SubscriptionPage,
    InvalidWebhookSignature,
    SubscriptionState,
    WebhookEvent,
)


KALILLAC_USER_METADATA_KEY = "kalillac_user_id"


def _field(obj: Any, key: str) -> Any:
    if obj is None:
        return None

    if isinstance(obj, dict):
        return obj.get(key)

    return getattr(obj, key, None)


def _id_of(value: Any) -> str | None:
    """A Stripe reference may be an id string or an expanded object."""

    if value is None or isinstance(value, str):
        return value

    return _field(value, "id")


def _metadata_user_id(obj: Any) -> str | None:
    value = _field(_field(obj, "metadata"), KALILLAC_USER_METADATA_KEY)
    return value if isinstance(value, str) else None


def _timestamp(value: Any) -> datetime | None:
    if value is None:
        return None

    return datetime.fromtimestamp(int(value), tz=timezone.utc)


def _cancels_at_period_end(
    subscription: Any,
    current_period_end: datetime | None,
) -> bool:
    """Whether the subscription is set to end at its current period end.

    A literal cancel_at_period_end=true is always honored. Newer API shapes
    can instead report cancel_at_period_end=false with cancel_at set to the
    period end (as after a Customer Portal "cancel at period end"); that is
    the same intent, so it counts only when cancel_at exactly equals the
    first item's current_period_end. canceled_at (when cancellation was
    requested) is deliberately not consulted, and a cancel_at at any other
    time is a different schedule, not a period-end cancellation.
    """

    if _field(subscription, "cancel_at_period_end"):
        return True

    cancel_at = _timestamp(_field(subscription, "cancel_at"))

    return (
        cancel_at is not None
        and current_period_end is not None
        and cancel_at == current_period_end
    )


def subscription_state_from_stripe(subscription: Any) -> SubscriptionState:
    items = _field(_field(subscription, "items"), "data") or []
    first_item = items[0] if items else None
    current_period_end = _timestamp(_field(first_item, "current_period_end"))

    return SubscriptionState(
        subscription_id=_field(subscription, "id"),
        customer_id=_id_of(_field(subscription, "customer")),
        status=_field(subscription, "status"),
        price_id=_id_of(_field(first_item, "price")),
        cancel_at_period_end=_cancels_at_period_end(subscription, current_period_end),
        current_period_end=current_period_end,
        kalillac_user_id=_metadata_user_id(subscription),
    )


def checkout_session_state_from_stripe(session: Any) -> CheckoutSessionState:
    reference = _field(_field(session, "metadata"), "kalillac_checkout_attempt")
    user_id = _field(session, "client_reference_id")
    return CheckoutSessionState(
        session_id=_field(session, "id"),
        status=_field(session, "status"),
        url=_field(session, "url"),
        expires_at=_timestamp(_field(session, "expires_at")),
        subscription_id=_id_of(_field(session, "subscription")),
        attempt_reference=reference if isinstance(reference, str) else None,
        kalillac_user_id=user_id if isinstance(user_id, str) else _metadata_user_id(session),
        created_at=_timestamp(_field(session, "created")),
        customer_id=_id_of(_field(session, "customer")),
    )


def _provider_error(exc: Exception) -> BillingProviderError:
    """An opaque provider error.

    No Stripe error class or status is treated as proof that an earlier
    request under the same idempotency key produced no Checkout Session.
    One request's 400 says nothing certain about a previous request under
    that key whose response was lost; an IdempotencyError (409 concurrent
    same-key request, or a parameter mismatch) means another request under
    the key exists. So every failure keeps the attempt and its key, and
    avoiding a double charge outranks automatic recovery.
    """

    return BillingProviderError()


# Stripe answered and refused: the request changed nothing. Everything else (a lost connection, a
# server error, IdempotencyError for a concurrent same-key request) may have taken effect.
_REFUSALS = (
    stripe.InvalidRequestError,
    stripe.CardError,
    stripe.AuthenticationError,
    stripe.PermissionError,
    stripe.RateLimitError,
)


def _change_error(exc: Exception) -> BillingProviderError:
    """An opaque error for a call that changes a subscription, classified only as refused (nothing
    changed) or unknown (maybe changed). Never a Stripe message."""

    if isinstance(exc, _REFUSALS):
        return BillingRequestRefused()

    return BillingOutcomeUnknown()


def invoice_subscription(invoice: Any) -> tuple[str | None, str | None]:
    """(subscription id, Kalillac user id from the subscription's metadata snapshot) of an invoice.

    Newer API versions put both under invoice.parent.subscription_details; older ones carry
    invoice.subscription and invoice.subscription_details.metadata. Either shape is read; an invoice not
    generated by a subscription has neither."""

    details = _field(_field(invoice, "parent"), "subscription_details")
    subscription_id = _id_of(_field(details, "subscription"))
    user_id = _metadata_user_id(details)

    if subscription_id is None:
        subscription_id = _id_of(_field(invoice, "subscription"))
    if user_id is None:
        user_id = _metadata_user_id(_field(invoice, "subscription_details"))

    return (subscription_id if isinstance(subscription_id, str) else None), user_id


def webhook_event_from_stripe(event: Any) -> WebhookEvent:
    event_type = _field(event, "type")
    obj = _field(_field(event, "data"), "object")

    if event_type in ("checkout.session.completed", "checkout.session.expired"):
        subscription_id = _id_of(_field(obj, "subscription"))
        kalillac_user_id = (
            _field(obj, "client_reference_id") or _metadata_user_id(obj)
        )
    elif isinstance(event_type, str) and event_type.startswith(
        "customer.subscription."
    ):
        subscription_id = _field(obj, "id")
        kalillac_user_id = _metadata_user_id(obj)
    elif isinstance(event_type, str) and event_type.startswith("invoice."):
        subscription_id, kalillac_user_id = invoice_subscription(obj)
    else:
        subscription_id = None
        kalillac_user_id = None

    # Refunds and disputes: the charge or dispute the event is about. Its facts are
    # fetched from Stripe when the event is processed, never taken from the payload.
    object_id = None
    if event_type in ("charge.refunded", "checkout.session.completed", "checkout.session.expired") or (
        isinstance(event_type, str) and event_type.startswith("charge.dispute.")
    ):
        object_id = _field(obj, "id")

    livemode = _field(event, "livemode")

    return WebhookEvent(
        event_id=_field(event, "id"),
        event_type=event_type,
        subscription_id=subscription_id,
        customer_id=_id_of(_field(obj, "customer")),
        kalillac_user_id=kalillac_user_id,
        # Only a real boolean counts; anything else fails the mode check.
        livemode=livemode if isinstance(livemode, bool) else None,
        object_id=object_id if isinstance(object_id, str) else None,
        checkout_reference=_field(_field(obj, "metadata"), "kalillac_checkout_attempt"),
    )


def _minor_units(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else -1


def charge_state_from_stripe(charge: Any) -> ChargeState:
    return ChargeState(
        charge_id=_field(charge, "id"),
        customer_id=_id_of(_field(charge, "customer")),
        amount=_minor_units(_field(charge, "amount")),
        amount_refunded=_minor_units(_field(charge, "amount_refunded")),
        currency=str(_field(charge, "currency") or ""),
        refunded=_field(charge, "refunded") is True,
    )


def dispute_state_from_stripe(dispute: Any) -> DisputeState:
    charge = _field(dispute, "charge")
    return DisputeState(
        dispute_id=_field(dispute, "id"),
        charge_id=_id_of(charge),
        customer_id=_id_of(_field(charge, "customer")) if not isinstance(charge, str) else None,
        amount=_minor_units(_field(dispute, "amount")),
        currency=str(_field(dispute, "currency") or ""),
        status=str(_field(dispute, "status") or ""),
        reason=_field(dispute, "reason") if isinstance(_field(dispute, "reason"), str) else None,
    )


# Client methods that never reach Stripe (signature verification is local).
_LOCAL_CLIENT_METHODS = frozenset({"construct_event"})


class _WallClockClient:
    """The Stripe client with every request capped in elapsed time (kalillac_billing.deadlines.call_within).

    The HTTP client's connect and read timeouts bound each socket wait, not a whole request: a response that
    keeps trickling in can outlast them. Here the caller stops waiting after PROVIDER_CALL_BUDGET_SECONDS
    whatever the request is doing, and the request is then treated exactly like a lost connection
    (stripe.APIConnectionError, so every caller's existing mapping applies: outcome unknown for a change,
    provider error for a read). A request that never started because PROVIDER_CALL_SLOTS were in flight raises
    deadlines.ProviderCallsSaturated, a BillingRequestRefused: nothing was sent."""

    def __init__(self, target: Any, seconds: float = PROVIDER_CALL_BUDGET_SECONDS) -> None:
        object.__setattr__(self, "_target", target)
        object.__setattr__(self, "_seconds", seconds)

    def __setattr__(self, name: str, value: Any) -> None:
        # Assignments reach the wrapped client (tests replace a client method this way).
        setattr(self._target, name, value)

    def __delattr__(self, name: str) -> None:
        delattr(self._target, name)

    def __getattr__(self, name: str) -> Any:
        attribute = getattr(self._target, name)
        if name.startswith("_") or name in _LOCAL_CLIENT_METHODS:
            return attribute
        if not callable(attribute):
            return _WallClockClient(attribute, self._seconds)

        def capped(*args: Any, **kwargs: Any) -> Any:
            try:
                return call_within(lambda: attribute(*args, **kwargs), self._seconds)
            except ProviderCallAbandoned:
                raise stripe.APIConnectionError("request abandoned at its elapsed-time cap") from None

        return capped

    def __repr__(self) -> str:
        return "_WallClockClient()"


class StripeGateway:
    def __init__(self, config: BillingConfig) -> None:
        self._config = config
        # Bounded calls (kalillac_billing.deadlines): a connect and a read timeout, and no automatic
        # network retry, so no call can sleep on a provider Retry-After while the caller holds the
        # account's billing gate. Callers retry under the same idempotency key.
        # Each request is also capped in elapsed time (_WallClockClient), which the socket timeouts are not.
        self._client = _WallClockClient(stripe.StripeClient(
            config.secret_key,
            max_network_retries=STRIPE_MAX_NETWORK_RETRIES,
            http_client=stripe.RequestsClient(
                timeout=(STRIPE_CONNECT_TIMEOUT_SECONDS, STRIPE_READ_TIMEOUT_SECONDS),
            ),
        ))

    def create_checkout_session(
        self,
        *,
        price_id: str,
        customer_id: str | None,
        kalillac_user_id: str,
        success_url: str,
        cancel_url: str,
        idempotency_key: str,
        attempt_reference: str | None = None,
        expires_at: datetime | None = None,
    ) -> CheckoutSessionState:
        params: dict[str, Any] = {
            "mode": "subscription",
            "line_items": [{"price": price_id, "quantity": 1}],
            "success_url": success_url,
            "cancel_url": cancel_url,
            "client_reference_id": kalillac_user_id,
            "metadata": {KALILLAC_USER_METADATA_KEY: kalillac_user_id},
            "subscription_data": {
                "metadata": {KALILLAC_USER_METADATA_KEY: kalillac_user_id},
            },
        }

        if attempt_reference is not None:
            params["metadata"]["kalillac_checkout_attempt"] = attempt_reference

        if customer_id:
            params["customer"] = customer_id

        if expires_at is not None:
            # The attempt's dispatch fence (kalillac_billing.service, I2): identical on every retry of the key.
            params["expires_at"] = int(expires_at.timestamp())

        try:
            # Stripe returns the original session for a repeated key, so
            # concurrent requests and crash retries cannot create a second.
            session = self._client.v1.checkout.sessions.create(
                params=params,
                options={"idempotency_key": idempotency_key},
            )
        except stripe.StripeError as exc:
            raise _provider_error(exc) from exc

        state = checkout_session_state_from_stripe(session)

        if not state.url:
            raise BillingProviderError()

        return state

    def expire_checkout_session(self, session_id: str) -> CheckoutSessionState:
        try:
            session = self._client.v1.checkout.sessions.expire(session_id)
        except stripe.StripeError as exc:
            raise _provider_error(exc) from exc

        state = checkout_session_state_from_stripe(session)
        if state.session_id != session_id or state.status != "expired":
            raise BillingProviderError()
        return state

    def retrieve_checkout_session(self, session_id: str) -> CheckoutSessionState:
        try:
            session = self._client.v1.checkout.sessions.retrieve(session_id)
        except stripe.StripeError as exc:
            raise _provider_error(exc) from exc

        return checkout_session_state_from_stripe(session)

    def list_checkout_sessions_page(
        self,
        *,
        created_from: datetime,
        created_to: datetime,
        customer_id: str | None,
        starting_after: str | None,
    ) -> CheckoutSessionPage:
        """One page (at most 100) of the Checkout Sessions Stripe created in the window, newest first.
        Stripe lists every status (open, complete, expired); it has no metadata filter, so the caller
        matches the attempt reference itself."""
        params: dict[str, Any] = {
            "limit": 100,
            "created": {"gte": int(created_from.timestamp()), "lte": int(created_to.timestamp())},
        }
        if customer_id:
            params["customer"] = customer_id
        if starting_after:
            params["starting_after"] = starting_after
        try:
            page = self._client.v1.checkout.sessions.list(params=params)
        except stripe.StripeError as exc:
            raise _provider_error(exc) from exc

        data = _field(page, "data")
        if not isinstance(data, list):
            raise BillingProviderError()
        sessions = tuple(checkout_session_state_from_stripe(item) for item in data)
        if any(not isinstance(state.session_id, str) for state in sessions):
            raise BillingProviderError()
        has_more = _field(page, "has_more")
        if not isinstance(has_more, bool):
            raise BillingProviderError()
        return CheckoutSessionPage(
            sessions=sessions,
            has_more=has_more,
            last_id=sessions[-1].session_id if sessions else None,
        )

    def list_customer_subscriptions_page(self, *, customer_id: str,
                                         starting_after: str | None) -> SubscriptionPage:
        """One page (at most 100) of the customer's subscriptions Stripe has not canceled (no status
        filter: Stripe's default listing)."""
        params: dict[str, Any] = {"customer": customer_id, "limit": 100}
        if starting_after:
            params["starting_after"] = starting_after
        try:
            page = self._client.v1.subscriptions.list(params=params)
        except stripe.StripeError as exc:
            raise _provider_error(exc) from exc

        data = _field(page, "data")
        if not isinstance(data, list):
            raise BillingProviderError()
        subscriptions = tuple(subscription_state_from_stripe(item) for item in data)
        if any(not isinstance(state.subscription_id, str) or not state.status for state in subscriptions):
            raise BillingProviderError()
        has_more = _field(page, "has_more")
        if not isinstance(has_more, bool):
            raise BillingProviderError()
        return SubscriptionPage(
            subscriptions=subscriptions,
            has_more=has_more,
            last_id=subscriptions[-1].subscription_id if subscriptions else None,
        )

    def _customer_listing(self, resource: Any, customer_id: str, starting_after: str | None,
                          **filters: Any) -> tuple[list, bool]:
        """One page (at most 100) of a customer listing (every status unless filtered): (items, has_more). A
        malformed page is a provider error: the caller never takes a partial answer as complete."""
        params: dict[str, Any] = {"customer": customer_id, "limit": 100, **filters}
        if starting_after:
            params["starting_after"] = starting_after
        try:
            page = resource.list(params=params)
        except stripe.StripeError as exc:
            raise _provider_error(exc) from exc
        data = _field(page, "data")
        has_more = _field(page, "has_more")
        if not isinstance(data, list) or not isinstance(has_more, bool):
            raise BillingProviderError()
        if any(not isinstance(_field(item, "id"), str) or not _field(item, "status") for item in data):
            raise BillingProviderError()
        return data, has_more

    def list_customer_open_checkout_sessions_page(self, *, customer_id: str,
                                                  starting_after: str | None) -> CheckoutSessionPage:
        data, has_more = self._customer_listing(self._client.v1.checkout.sessions, customer_id, starting_after,
                                                status="open")
        sessions = tuple(checkout_session_state_from_stripe(item) for item in data)
        return CheckoutSessionPage(sessions=sessions, has_more=has_more,
                                   last_id=sessions[-1].session_id if sessions else None)

    def list_customer_invoices_page(self, *, customer_id: str, starting_after: str | None) -> InvoicePage:
        data, has_more = self._customer_listing(self._client.v1.invoices, customer_id, starting_after)
        invoices = []
        for item in data:
            remaining = _field(item, "amount_remaining")
            if isinstance(remaining, bool) or not isinstance(remaining, int):
                raise BillingProviderError()
            invoices.append(InvoiceState(invoice_id=_field(item, "id"), customer_id=_id_of(_field(item, "customer")),
                                         status=_field(item, "status"), amount_remaining=remaining))
        return InvoicePage(invoices=tuple(invoices), has_more=has_more,
                           last_id=invoices[-1].invoice_id if invoices else None)

    def list_customer_payment_intents_page(self, *, customer_id: str,
                                           starting_after: str | None) -> PaymentIntentPage:
        data, has_more = self._customer_listing(self._client.v1.payment_intents, customer_id, starting_after)
        intents = tuple(PaymentIntentState(payment_intent_id=_field(item, "id"),
                                           customer_id=_id_of(_field(item, "customer")),
                                           status=_field(item, "status")) for item in data)
        return PaymentIntentPage(payment_intents=intents, has_more=has_more,
                                 last_id=intents[-1].payment_intent_id if intents else None)

    def create_portal_session(self, *, customer_id: str, return_url: str) -> str:
        try:
            session = self._client.v1.billing_portal.sessions.create(
                params={"customer": customer_id, "return_url": return_url}
            )
        except stripe.StripeError as exc:
            raise _provider_error(exc) from exc

        url = _field(session, "url")

        if not url:
            raise BillingProviderError()

        return url

    def retrieve_charge(self, charge_id: str) -> ChargeState:
        try:
            charge = self._client.v1.charges.retrieve(charge_id)
        except stripe.StripeError as exc:
            raise _provider_error(exc) from exc
        return charge_state_from_stripe(charge)

    def retrieve_dispute(self, dispute_id: str) -> DisputeState:
        try:
            # The charge is expanded so the dispute names its customer.
            dispute = self._client.v1.disputes.retrieve(dispute_id, params={"expand": ["charge"]})
        except stripe.StripeError as exc:
            raise _provider_error(exc) from exc
        return dispute_state_from_stripe(dispute)

    def retrieve_subscription(self, subscription_id: str) -> SubscriptionState:
        try:
            subscription = self._client.v1.subscriptions.retrieve(
                subscription_id
            )
        except stripe.StripeError as exc:
            raise _provider_error(exc) from exc

        return subscription_state_from_stripe(subscription)

    def cancel_subscription(
        self,
        subscription_id: str,
        *,
        at_period_end: bool,
        idempotency_key: str,
    ) -> SubscriptionState:
        options = {"idempotency_key": idempotency_key}
        try:
            if at_period_end:
                subscription = self._client.v1.subscriptions.update(
                    subscription_id,
                    params={"cancel_at_period_end": True},
                    options=options,
                )
            else:
                subscription = self._client.v1.subscriptions.cancel(
                    subscription_id, options=options
                )
        except stripe.StripeError as exc:
            raise _change_error(exc) from exc

        return subscription_state_from_stripe(subscription)

    def resume_subscription(self, subscription_id: str, *, idempotency_key: str) -> SubscriptionState:
        try:
            # Both forms of a scheduled end: the period-end flag, and a cancel_at the Portal may set.
            subscription = self._client.v1.subscriptions.update(
                subscription_id,
                params={"cancel_at_period_end": False, "cancel_at": ""},
                options={"idempotency_key": idempotency_key},
            )
        except stripe.StripeError as exc:
            raise _change_error(exc) from exc

        return subscription_state_from_stripe(subscription)

    def parse_webhook(self, payload: bytes, signature: str) -> WebhookEvent:
        try:
            event = self._client.construct_event(
                payload,
                signature,
                self._config.webhook_secret,
            )
        except (stripe.SignatureVerificationError, ValueError) as exc:
            raise InvalidWebhookSignature() from exc

        return webhook_event_from_stripe(event)
