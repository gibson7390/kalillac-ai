"""Billing provider contract and the minimal data Kalillac takes from it.

The service and routes depend only on this interface, so tests inject a
fake and make no network calls. Stripe objects are reduced to these small
snapshots at the boundary; the full objects (payment methods, invoices,
customer details) never travel further into Kalillac.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


class BillingProviderError(Exception):
    """A provider API call failed. Carries no provider details.

    No failure is treated as proof that an earlier request under the same
    idempotency key did not succeed, so callers never discard a Checkout
    attempt because of one: the next request retries the same key.
    """


class BillingRequestRefused(BillingProviderError):
    """Stripe answered and refused the request (invalid, unauthorized, rate limited): the request itself
    changed nothing. Raised only by calls that change a subscription."""


class BillingOutcomeUnknown(BillingProviderError):
    """The request may have reached Stripe (connection lost, timeout, server error, a concurrent request
    under the same idempotency key): whether it took effect is unknown until Stripe is read again."""


class InvalidWebhookSignature(Exception):
    """A webhook payload failed signature verification."""


@dataclass(frozen=True)
class SubscriptionState:
    """Current subscription state as reported by the provider."""

    subscription_id: str
    customer_id: str | None
    status: str
    price_id: str | None
    cancel_at_period_end: bool
    current_period_end: datetime | None
    kalillac_user_id: str | None


@dataclass(frozen=True)
class CheckoutSessionState:
    """A hosted Checkout Session: open, complete, or expired."""

    session_id: str
    status: str | None
    url: str | None
    expires_at: datetime | None
    subscription_id: str | None
    attempt_reference: str | None = None
    # The account Kalillac created the session for (client_reference_id, else metadata), and when Stripe
    # created it: used only to match a session to an unrecorded Checkout attempt.
    kalillac_user_id: str | None = None
    created_at: datetime | None = None
    # The session's customer as Stripe reports it (None until Stripe has one): checked against the customer
    # an attempt pinned.
    customer_id: str | None = None


@dataclass(frozen=True)
class CheckoutSessionPage:
    """One page of Checkout Sessions, newest first, as Stripe lists them for a creation-time window.
    has_more: Stripe reports further sessions after this page; last_id: the cursor for the next page."""

    sessions: tuple[CheckoutSessionState, ...]
    has_more: bool
    last_id: str | None


@dataclass(frozen=True)
class SubscriptionPage:
    """One page of a customer's subscriptions as Stripe lists them. has_more: Stripe reports further
    subscriptions after this page; last_id: the cursor for the next page."""

    subscriptions: tuple[SubscriptionState, ...]
    has_more: bool
    last_id: str | None


@dataclass(frozen=True)
class InvoiceState:
    """What a closure needs of one invoice: whose it is, its status (draft, open, paid, uncollectible,
    void) and what is still owed on it, in the currency's minor unit."""

    invoice_id: str
    customer_id: str | None
    status: str | None
    amount_remaining: int | None


@dataclass(frozen=True)
class InvoicePage:
    """One page of a customer's invoices, every status included."""

    invoices: tuple[InvoiceState, ...]
    has_more: bool
    last_id: str | None


@dataclass(frozen=True)
class PaymentIntentState:
    """What a closure needs of one PaymentIntent: whose it is and its status (succeeded and canceled are
    final; processing and every requires_* status can still move money)."""

    payment_intent_id: str
    customer_id: str | None
    status: str | None


@dataclass(frozen=True)
class PaymentIntentPage:
    """One page of a customer's PaymentIntents, every status included."""

    payment_intents: tuple[PaymentIntentState, ...]
    has_more: bool
    last_id: str | None


@dataclass(frozen=True)
class ChargeState:
    """A charge's refund facts as the provider reports them now. Amounts are in
    the currency's minor unit (cents)."""

    charge_id: str
    customer_id: str | None
    amount: int
    amount_refunded: int
    currency: str
    refunded: bool


@dataclass(frozen=True)
class DisputeState:
    """A dispute (chargeback) as the provider reports it now."""

    dispute_id: str
    charge_id: str | None
    customer_id: str | None
    amount: int
    currency: str
    status: str
    reason: str | None


@dataclass(frozen=True)
class WebhookEvent:
    """Only the fields needed to check the event's mode and to locate the
    subscription and the account. livemode is None when the event did not
    carry a boolean, which never matches either mode. object_id is the
    charge or dispute an event is about (None for other events)."""

    event_id: str
    event_type: str
    subscription_id: str | None
    customer_id: str | None
    kalillac_user_id: str | None
    livemode: bool | None
    object_id: str | None = None
    checkout_reference: str | None = None


class BillingGateway(Protocol):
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
        """Create a hosted subscription Checkout Session. The same
        idempotency key always yields the same session. expires_at is the
        attempt's pinned dispatch fence: Stripe refuses the request (creating
        nothing) once it is less than 30 minutes away."""

    def expire_checkout_session(self, session_id: str) -> CheckoutSessionState:
        """Expire an open Checkout Session so it can never be completed. Raises BillingProviderError when
        Stripe refuses (for example, the session is already complete or expired) or fails."""

    def retrieve_checkout_session(self, session_id: str) -> CheckoutSessionState:
        """Fetch a server-stored Checkout Session's current state."""

    def list_checkout_sessions_page(
        self,
        *,
        created_from: datetime,
        created_to: datetime,
        customer_id: str | None,
        starting_after: str | None,
    ) -> CheckoutSessionPage:
        """One page of the Checkout Sessions Stripe created in [created_from, created_to] (for customer_id
        when given), every status included. Optional: a gateway without it cannot resolve an unrecorded
        Checkout attempt automatically (the attempt stays unresolved for an operator)."""

    def list_customer_subscriptions_page(self, *, customer_id: str,
                                         starting_after: str | None) -> SubscriptionPage:
        """One page of every subscription of customer_id that Stripe has not canceled (Stripe's default
        listing), used before an account closure. A gateway without it cannot confirm the closure of any
        account with a Stripe customer (customer_listing_unsupported)."""

    def list_customer_open_checkout_sessions_page(self, *, customer_id: str,
                                                  starting_after: str | None) -> CheckoutSessionPage:
        """One page of the Checkout Sessions of customer_id that are still open (can still be completed). Used
        before an account closure; a gateway without it cannot confirm the closure of an account with a
        Stripe customer."""

    def list_customer_invoices_page(self, *, customer_id: str, starting_after: str | None) -> InvoicePage:
        """One page of every invoice of customer_id, every status. Used before an account closure; a gateway
        without it cannot confirm the closure of an account with a Stripe customer."""

    def list_customer_payment_intents_page(self, *, customer_id: str,
                                           starting_after: str | None) -> PaymentIntentPage:
        """One page of every PaymentIntent of customer_id, every status. Used before an account closure; a
        gateway without it cannot confirm the closure of an account with a Stripe customer."""

    def create_portal_session(self, *, customer_id: str, return_url: str) -> str:
        """Create a Customer Portal session; return its URL."""

    def retrieve_subscription(self, subscription_id: str) -> SubscriptionState:
        """Fetch the subscription's current state from the provider."""

    def retrieve_charge(self, charge_id: str) -> ChargeState:
        """Fetch a charge's current refund state from the provider."""

    def retrieve_dispute(self, dispute_id: str) -> DisputeState:
        """Fetch a dispute's current state from the provider."""

    def cancel_subscription(
        self,
        subscription_id: str,
        *,
        at_period_end: bool,
        idempotency_key: str,
    ) -> SubscriptionState:
        """End the subscription: at_period_end schedules it (no further renewal; access until the period
        ends), otherwise cancel it now. Returns the subscription as Stripe reports it after the request.
        Raises BillingRequestRefused (nothing changed) or BillingOutcomeUnknown (maybe changed)."""

    def resume_subscription(self, subscription_id: str, *, idempotency_key: str) -> SubscriptionState:
        """Undo a scheduled cancellation. Same contract as cancel_subscription."""

    def parse_webhook(self, payload: bytes, signature: str) -> WebhookEvent:
        """Verify the signature, then return the event's minimal fields.
        Raises InvalidWebhookSignature on any verification failure."""
