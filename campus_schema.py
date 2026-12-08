GUEST_ORDER_SCHEMA = """
CREATE TABLE IF NOT EXISTS guest_orders (
    ref TEXT PRIMARY KEY, vendor INTEGER NOT NULL REFERENCES vendors(id), item TEXT REFERENCES approved_items(id),
    revision TEXT NOT NULL, item_name TEXT NOT NULL, unit_price BIGINT NOT NULL, quantity INTEGER NOT NULL,
    amount BIGINT NOT NULL, currency TEXT NOT NULL, mode TEXT NOT NULL, status TEXT NOT NULL,
    created_at TEXT NOT NULL, expires_at TEXT NOT NULL, checkout_url TEXT,
    provider_id TEXT UNIQUE, method TEXT, confirmed_at TEXT
)
"""

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS pilot_vendors (
    vendor INTEGER PRIMARY KEY REFERENCES vendors(id), location TEXT NOT NULL,
    contact TEXT NOT NULL, representative TEXT NOT NULL, hours TEXT NOT NULL,
    bank_code TEXT NOT NULL, bank_account TEXT NOT NULL, bank_verified INTEGER NOT NULL DEFAULT 0,
    accepted_at TEXT NOT NULL, status TEXT NOT NULL, reason TEXT NOT NULL DEFAULT ''
);
UPDATE pilot_vendors SET status='archived'
WHERE vendor IN (1,2,3) AND contact='Pilot profile'
  AND representative='Pilot vendor' AND status<>'archived';
CREATE TABLE IF NOT EXISTS price_requests (
    id TEXT PRIMARY KEY, vendor INTEGER NOT NULL REFERENCES vendors(id),
    item TEXT, name TEXT NOT NULL, description TEXT NOT NULL, price BIGINT NOT NULL,
    previous_price BIGINT, reason TEXT NOT NULL, requested_by INTEGER NOT NULL REFERENCES accounts(id),
    requested_at TEXT NOT NULL, status TEXT NOT NULL, reviewed_by INTEGER REFERENCES accounts(id),
    reviewed_at TEXT, decision_reason TEXT
);
CREATE TABLE IF NOT EXISTS approved_items (
    id TEXT PRIMARY KEY, vendor INTEGER NOT NULL REFERENCES vendors(id), name TEXT NOT NULL,
    description TEXT NOT NULL, price BIGINT NOT NULL, revision TEXT NOT NULL REFERENCES price_requests(id),
    effective_at TEXT NOT NULL
);
{GUEST_ORDER_SCHEMA};
CREATE TABLE IF NOT EXISTS order_transfer_accounts (
    ref TEXT PRIMARY KEY REFERENCES guest_orders(ref), account_number TEXT NOT NULL,
    bank_name TEXT NOT NULL, account_name TEXT NOT NULL, provider_reference TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS student_checkout_links (
    ref TEXT PRIMARY KEY REFERENCES guest_orders(ref), account INTEGER NOT NULL REFERENCES accounts(id)
);
CREATE TABLE IF NOT EXISTS stand_ratings (
    ref TEXT PRIMARY KEY REFERENCES guest_orders(ref),
    guest_token TEXT, stars INTEGER CHECK(stars BETWEEN 1 AND 5), rated_at TEXT
);
CREATE TABLE IF NOT EXISTS sandbox_transfers (
    ref TEXT PRIMARY KEY REFERENCES guest_orders(ref), payer_name TEXT NOT NULL,
    account_number TEXT NOT NULL, amount BIGINT NOT NULL, currency TEXT NOT NULL,
    received_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS payment_allocations (
    ref TEXT PRIMARY KEY REFERENCES guest_orders(ref), vendor INTEGER NOT NULL REFERENCES vendors(id),
    gross BIGINT NOT NULL, vendor_share BIGINT NOT NULL, school_share BIGINT NOT NULL,
    fees BIGINT, provider_net BIGINT, earned_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS vendor_payment_feed ON payment_allocations(vendor, earned_at, ref);
CREATE TABLE IF NOT EXISTS payment_adjustments (
    id TEXT PRIMARY KEY, ref TEXT NOT NULL REFERENCES guest_orders(ref), kind TEXT NOT NULL,
    amount BIGINT NOT NULL, vendor_share BIGINT NOT NULL, school_share BIGINT NOT NULL,
    reason TEXT NOT NULL, evidence TEXT NOT NULL, actor INTEGER NOT NULL REFERENCES accounts(id), created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS payout_requests (
    id TEXT PRIMARY KEY, vendor INTEGER NOT NULL REFERENCES vendors(id), amount BIGINT NOT NULL,
    bank_code TEXT NOT NULL, bank_account TEXT NOT NULL, status TEXT NOT NULL,
    requested_at TEXT NOT NULL, requested_by INTEGER NOT NULL REFERENCES accounts(id),
    reviewer INTEGER REFERENCES accounts(id), second_reviewer INTEGER REFERENCES accounts(id),
    reviewed_at TEXT, reason TEXT NOT NULL DEFAULT '', provider_id TEXT UNIQUE, provider_fee BIGINT,
    completed_at TEXT
);
CREATE TABLE IF NOT EXISTS vendor_weekly_rates (
    vendor INTEGER NOT NULL REFERENCES vendors(id), week_start TEXT NOT NULL,
    rate INTEGER NOT NULL CHECK(rate BETWEEN 0 AND 10000), PRIMARY KEY(vendor,week_start)
);
CREATE TABLE IF NOT EXISTS payout_deductions (
    payout TEXT PRIMARY KEY REFERENCES payout_requests(id),
    gross BIGINT NOT NULL, counter_gross BIGINT NOT NULL, school_share BIGINT NOT NULL,
    rate INTEGER NOT NULL CHECK(rate BETWEEN 0 AND 10000)
);
CREATE TABLE IF NOT EXISTS compliance_cases (
    id TEXT PRIMARY KEY, vendor INTEGER NOT NULL REFERENCES vendors(id), ref TEXT REFERENCES guest_orders(ref),
    kind TEXT NOT NULL, description TEXT NOT NULL, created_at TEXT NOT NULL,
    status TEXT NOT NULL, response TEXT, decision TEXT, decided_at TEXT
);
CREATE TABLE IF NOT EXISTS vendor_actions (
    id TEXT PRIMARY KEY, vendor INTEGER NOT NULL REFERENCES vendors(id), case_id TEXT NOT NULL REFERENCES compliance_cases(id),
    kind TEXT NOT NULL, rule TEXT NOT NULL, evidence TEXT NOT NULL, reason TEXT NOT NULL,
    actor INTEGER NOT NULL REFERENCES accounts(id), created_at TEXT NOT NULL,
    status TEXT NOT NULL, appeal TEXT, review_reason TEXT
);
CREATE TABLE IF NOT EXISTS staff_permissions (
    account INTEGER PRIMARY KEY REFERENCES accounts(id), role TEXT NOT NULL, payout_limit BIGINT
);
CREATE TABLE IF NOT EXISTS demo_config (
    key TEXT PRIMARY KEY, value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS security_events (
    id TEXT PRIMARY KEY, login_key TEXT NOT NULL, created_at TEXT NOT NULL, success INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS pilot_audit (
    id TEXT PRIMARY KEY, actor INTEGER REFERENCES accounts(id),
    action TEXT NOT NULL, subject TEXT NOT NULL, detail TEXT NOT NULL, happened_at TEXT NOT NULL
);
"""
