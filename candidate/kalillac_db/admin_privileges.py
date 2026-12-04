"""Commercial administration grants used by migration 0032 and startup verification."""

HOLD_NAME = "commercial_change_spending_hold"
HOLD_FUNCTION = f"kalillac.{HOLD_NAME}(boolean,bigint,timestamptz)"
HOLD_SOURCE_SHA256 = "223a293d3422d2b750c92ab05bad127d9a1770f13d922ddb40d4036d0767b3ee"

ADMIN_TABLE_GRANTS = {
    "users": (
        "SELECT (id, email, created_at, is_active, email_verified_at, quarantined_at, deletion_requested_at), "
        "UPDATE (row_lock_anchor)"
    ),
    "account_sessions": "SELECT (user_id, revoked_at, expires_at)",
    "account_usage_daily": "SELECT (usage_date, successful_chats)",
    "anonymous_usage_days": "SELECT (usage_date)",
    "account_registration_activation": "SELECT (singleton_id, database_instance_id)",
    "account_billing": (
        "SELECT, UPDATE (stripe_customer_id, stripe_subscription_id, stripe_price_id, subscription_status, "
        "cancel_at_period_end, current_period_end, checkout_attempt_id, checkout_reference, checkout_customer_id, "
        "checkout_attempt_created_at, checkout_price_id, checkout_success_url, checkout_cancel_url, "
        "stripe_checkout_session_id, checkout_session_expires_at, closure_operation_id, closure_backend_pid, closure_proof_id, updated_at)"
    ),
    "account_entitlements": "SELECT, INSERT, UPDATE",
    "stripe_webhook_events": "SELECT (processed_at)",
    "billing_cases": "SELECT, INSERT, UPDATE (review_status, updated_at, charge_id, customer_id, provider_status, reason, user_id, last_event_id)",
    "finance_ledger_buckets": "SELECT",
    "finance_provider_buckets": "SELECT",
    "finance_account_buckets": "SELECT",
    "finance_reservations": "SELECT",
    "finance_unsafe_latches": "SELECT",
    "finance_spending_holds": "SELECT",
    "support_requests": "SELECT, UPDATE (status, updated_at)",
    "support_request_notes": "SELECT, INSERT",
    "admin_audit_events": "SELECT, INSERT",
}


# Migration 0032 grants ADMIN_TABLE_GRANTS exactly as defined above, at its own revision; later revisions
# never edit that set (a fresh 0032 upgrade would otherwise grant on columns that do not exist yet). Each
# later revision's additions are listed separately, and the administration server expects all of them.
ADMIN_COLUMN_GRANTS_0034 = {
    "account_billing": "UPDATE (checkout_session_deadline, checkout_escalation)",
}


def admin_grants_at_head():
    """Every (table, privileges) the administration role holds at the release head."""
    return (*ADMIN_TABLE_GRANTS.items(), *ADMIN_COLUMN_GRANTS_0034.items())


def hold_function_verified(session):
    """Verify the exact migration routine and its restricted ACL."""
    import hashlib

    from sqlalchemy import text

    rows = session.execute(text("""
        SELECT p.prosrc, p.oid = to_regprocedure(:signature), p.prosecdef, p.provolatile = 'v',
               p.proparallel = 'u', p.proconfig, p.prorettype = 'text'::regtype,
               p.proowner = (SELECT relowner FROM pg_class WHERE oid = 'kalillac.users'::regclass),
               p.proacl IS NOT NULL AND NOT EXISTS (
                   SELECT 1 FROM aclexplode(p.proacl) acl LEFT JOIN pg_roles r ON r.oid = acl.grantee
                   WHERE acl.grantor <> p.proowner OR acl.privilege_type <> 'EXECUTE'
                      OR (acl.grantee <> p.proowner AND
                         (acl.is_grantable OR r.oid IS NULL OR r.rolcanlogin OR r.rolsuper
                          OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls
                          OR EXISTS (SELECT 1 FROM pg_auth_members m WHERE m.member = r.oid)))
               ) AND (SELECT count(*) FROM aclexplode(p.proacl) acl WHERE acl.grantee <> p.proowner) <= 1
        FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'kalillac' AND p.proname = :name
    """), {"signature": HOLD_FUNCTION, "name": HOLD_NAME}).all()
    if len(rows) != 1:
        return False
    source, identity, definer, volatile, parallel_unsafe, config, returns_text, owned, private = rows[0]
    return (all(flag is True for flag in (identity, definer, volatile, parallel_unsafe, returns_text, owned, private))
            and config == ["search_path=pg_catalog, pg_temp"]
            and hashlib.sha256(source.encode()).hexdigest() == HOLD_SOURCE_SHA256)
