import csv
import hmac
import io
import os
import secrets
import sqlite3
from contextlib import contextmanager

import click
import psycopg
import qrcode
from psycopg.rows import dict_row
from datetime import date, datetime, time, timedelta
from hashlib import sha256
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

from flask import Flask, Response, abort, flash, g, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from blob_database import BlobDatabase, BlobUnavailable, SnapshotConflict

from reportlab.lib.pagesizes import landscape, A4
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle

app = Flask(__name__, instance_relative_config=True)
app.config.update(DATABASE=os.getenv("CAMPUSPRO_DB", str(Path(app.instance_path) / "campuspro.sqlite")),
                  BLOB_TOKEN=os.getenv("BLOB_READ_WRITE_TOKEN") if os.getenv("CAMPUSPRO_DEMO") == "1" else None,
                  DATABASE_URL=os.getenv("DATABASE_URL") or os.getenv("POSTGRES_URL"),
                  SECRET_KEY=os.getenv("CAMPUSPRO_SECRET") or secrets.token_hex(32))
if os.getenv('VERCEL') == '1' and not os.getenv('CAMPUSPRO_SECRET'):
    raise RuntimeError('Set CAMPUSPRO_SECRET for stable serverless sessions.')
if os.getenv('VERCEL') == '1' and not (app.config['DATABASE_URL'] or app.config['BLOB_TOKEN']):
    raise RuntimeError('Configure durable PostgreSQL storage or a private demo store.')
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax',
                  SESSION_COOKIE_SECURE=os.getenv('CAMPUSPRO_SECURE_COOKIE') == '1' or os.getenv('VERCEL') == '1')
LAGOS = ZoneInfo("Africa/Lagos")

DEMO_PASSWORD = 'CampusDemo26!'
DEMO_ACCOUNTS = (
    ('student@demo.campuspro.app', 'Amina Bello', 'student', None),
    ('vendor@demo.campuspro.app', 'Campus Kitchen', 'vendor', 1),
    ('admin@demo.campuspro.app', 'Campus Finance', 'admin', None),
)
MAX_PAYMENT = 100_000_000_00

CATALOG_SCHEMA = """
CREATE TABLE IF NOT EXISTS catalog_items (
    id TEXT PRIMARY KEY, vendor INTEGER NOT NULL REFERENCES vendors(id),
    name TEXT NOT NULL, description TEXT NOT NULL, price BIGINT NOT NULL CHECK(price>0),
    active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1))
)
"""

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS vendors (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL
);
{CATALOG_SCHEMA};
CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('student','vendor','admin')),
    vendor INTEGER REFERENCES vendors(id), password_hash TEXT NOT NULL,
    CHECK ((role = 'vendor' AND vendor IS NOT NULL) OR (role <> 'vendor' AND vendor IS NULL))
);
CREATE TABLE IF NOT EXISTS settings (
    id INTEGER PRIMARY KEY CHECK(id=1), close TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS periods (
    friday TEXT PRIMARY KEY, close TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rates (
    id INTEGER PRIMARY KEY, period TEXT NOT NULL, rate INTEGER NOT NULL,
    actor TEXT NOT NULL, changed TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sales (
    ref TEXT PRIMARY KEY, vendor INTEGER NOT NULL REFERENCES vendors(id),
    student TEXT NOT NULL, amount BIGINT NOT NULL CHECK(amount>0),
    paid TEXT NOT NULL, period TEXT NOT NULL REFERENCES periods(friday)
);
CREATE TABLE IF NOT EXISTS purchases (
    ref TEXT PRIMARY KEY REFERENCES sales(ref), account INTEGER NOT NULL REFERENCES accounts(id),
    description TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reversals (
    ref TEXT PRIMARY KEY REFERENCES sales(ref), created TEXT NOT NULL,
    actor TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settlements (
    id INTEGER PRIMARY KEY, vendor INTEGER NOT NULL REFERENCES vendors(id),
    period TEXT NOT NULL REFERENCES periods(friday), gross BIGINT NOT NULL,
    rate INTEGER NOT NULL, commission BIGINT NOT NULL, net BIGINT NOT NULL,
    status TEXT NOT NULL, created TEXT NOT NULL, reviewed_by TEXT, reviewed_at TEXT,
    UNIQUE(vendor,period)
);
CREATE TABLE IF NOT EXISTS settlement_sales (
    ref TEXT PRIMARY KEY REFERENCES sales(ref), settlement INTEGER NOT NULL REFERENCES settlements(id)
);
CREATE TABLE IF NOT EXISTS withdrawals (
    settlement INTEGER PRIMARY KEY REFERENCES settlements(id),
    amount BIGINT NOT NULL, requested TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS payouts (
    settlement INTEGER PRIMARY KEY REFERENCES withdrawals(settlement),
    amount BIGINT NOT NULL, confirmed TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS allocations (
    settlement INTEGER PRIMARY KEY REFERENCES payouts(settlement),
    amount BIGINT NOT NULL, allocated TEXT NOT NULL
);
INSERT INTO settings VALUES (1, '12:00') ON CONFLICT DO NOTHING;
INSERT INTO rates VALUES (1,'0001-01-01',1500,'System','0001-01-01') ON CONFLICT DO NOTHING;
INSERT INTO vendors VALUES
    (1,'Campus Kitchen','Food & Drinks'),
    (2,'Print Hub','Printing & Supplies'),
    (3,'Book Nook','Books') ON CONFLICT DO NOTHING;
"""


class PostgresConnection:
    def __init__(self, url):
        self.connection = psycopg.connect(
            url, autocommit=True, row_factory=dict_row, prepare_threshold=None, connect_timeout=5
        )

    def execute(self, sql, params=()):
        return self.connection.execute(sql.replace('?', '%s'), params)

    def executemany(self, sql, params):
        with self.connection.cursor() as cursor:
            cursor.executemany(sql.replace('?', '%s'), params)

    def close(self):
        self.connection.close()


def db():
    if 'db' not in g:
        if app.config['DATABASE_URL']:
            g.db = PostgresConnection(app.config['DATABASE_URL'])
        elif app.config['BLOB_TOKEN']:
            g.db = sqlite3.connect(':memory:')
            g.db.row_factory = sqlite3.Row
            g.blob_store = BlobDatabase(app.config['BLOB_TOKEN'])
            g.blob_etag = g.blob_store.load(g.db)
            g.db.execute('PRAGMA foreign_keys=ON')
            if g.blob_etag is None:
                g.db.executescript(SCHEMA)
                try:
                    seed_demo_accounts()
                except SnapshotConflict:
                    g.blob_etag = g.blob_store.load(g.db)
                    if g.blob_etag is None:
                        raise
            # Older snapshots gain the catalog table when a vendor publishes an item.
            g.db.execute(CATALOG_SCHEMA)
        else:
            Path(app.config['DATABASE']).parent.mkdir(parents=True, exist_ok=True)
            g.db = sqlite3.connect(app.config['DATABASE'], timeout=10)
            g.db.row_factory = sqlite3.Row
            g.db.execute('PRAGMA foreign_keys=ON')
    return g.db


@contextmanager
def write_transaction():
    connection = db()
    if isinstance(connection, PostgresConnection):
        with connection.connection.transaction():
            # Match SQLite's single-writer semantics for weekly ledger changes.
            connection.execute('SELECT pg_advisory_xact_lock(71634201)')
            yield connection
    else:
        prior_changes = connection.total_changes
        with connection:
            connection.execute('BEGIN IMMEDIATE')
            yield connection
        if 'blob_store' in g and connection.total_changes != prior_changes:
            g.blob_etag = g.blob_store.save(connection, g.blob_etag)


@app.errorhandler(SnapshotConflict)
def snapshot_conflict(error):
    return 'Another request updated the demo records. Reload the page and retry.', 409


@app.errorhandler(BlobUnavailable)
def storage_unavailable(error):
    app.logger.warning('%s', error)
    return 'The demo database is temporarily unavailable. Please retry shortly.', 503


@app.teardown_appcontext
def close_db(error):
    if 'db' in g:
        g.db.close()


def now():
    return datetime.now(LAGOS)


def day(value):
    return date.fromisoformat(value)


def cutoff(friday, close):
    return datetime.combine(day(friday), time.fromisoformat(close), LAGOS)


def current_period(at):
    friday = at.date() + timedelta(days=(4 - at.weekday()) % 7)
    key = friday.isoformat()
    stored = db().execute('SELECT close FROM periods WHERE friday=?', (key,)).fetchone()
    close = stored['close'] if stored else db().execute('SELECT close FROM settings').fetchone()['close']
    return key if at < cutoff(key, close) else (friday + timedelta(days=7)).isoformat()


def ensure_period(period):
    db().execute('INSERT INTO periods SELECT ?, close FROM settings WHERE id=1 ON CONFLICT DO NOTHING', (period,))


def rate_for(period):
    return db().execute('SELECT rate FROM rates WHERE period<=? ORDER BY period DESC,id DESC LIMIT 1',
                        (period,)).fetchone()['rate']


def split(gross, rate):
    commission = (gross * rate + 5000) // 10000
    return commission, gross - commission


def values_for(period):
    data = db().execute("""
        SELECT s.*, r.created AS reversed FROM sales s
        LEFT JOIN reversals r USING(ref)
        WHERE s.period=? AND SUBSTR(s.ref, 1, 10) <> 'CP-SAMPLE-' ORDER BY paid, ref
        """, (period,)).fetchall()
    settlements = {row['vendor']: row for row in db().execute(
        'SELECT * FROM settlements WHERE period=?', (period,))}
    vendors = db().execute('SELECT * FROM vendors ORDER BY id').fetchall()
    result = []
    for vendor in vendors:
        items = [sale for sale in data if sale['vendor'] == vendor['id']]
        settlement = settlements.get(vendor['id'])
        rate = settlement['rate'] if settlement else rate_for(period)
        daily = [0] * 6
        for sale in items:
            if not sale['reversed']:
                timestamp = datetime.fromisoformat(sale['paid'])
                index = timestamp.weekday()
                if timestamp.date() < day(period) - timedelta(days=4):
                    index = 5
                daily[index] += sale['amount']
        gross = settlement['gross'] if settlement else sum(daily)
        commission, net = split(gross, rate)
        result.append(dict(vendor=dict(vendor), items=items, daily=daily, gross=gross, rate=rate,
                           commission=commission, net=net, settlement=settlement,
                           status=settlement['status'] if settlement else 'Accumulating'))
    return result


def selected_period(at, requested):
    default = at.date().isoformat() if at.weekday() == 4 else current_period(at)
    try:
        if requested and day(requested).weekday() == 4:
            return requested
    except ValueError:
        abort(400, 'Select a valid Friday.')
    return default


def amount_in_minor_units(value, maximum):
    try:
        amount = Decimal(value) * 100
        if not amount.is_finite() or amount != amount.to_integral_value() or not 0 <= amount <= maximum:
            raise ValueError
        return int(amount)
    except (InvalidOperation, ValueError):
        raise ValueError('Enter a valid amount with up to two decimal places.') from None


@app.template_filter('money')
def money(value):
    whole, minor = divmod(value, 100)
    return f'₦{whole:,}.{minor:02d}'


@app.template_filter('percent')
def percent(value):
    return f'{Decimal(value) / 100:g}%'


@app.before_request
def protect_forms():
    if 'csrf' not in session:
        session['csrf'] = secrets.token_hex(24)
    if request.method == 'POST' and not hmac.compare_digest(request.form.get('csrf', ''), session['csrf']):
        abort(403)
    account_id = session.get('account')
    g.account = db().execute('SELECT * FROM accounts WHERE id=?', (account_id,)).fetchone() if account_id else None


def actor():
    return g.account['name']


def vendor_id():
    return g.account['vendor']


@app.get('/')
def landing():
    return render_template('landing.html')


@app.route('/login', methods=['GET', 'POST'])
def login():
    demo_accounts = [row for row in DEMO_ACCOUNTS if db().execute(
        'SELECT 1 FROM accounts WHERE email=?', (row[0],)).fetchone()]
    selected_demo = next((row for row in demo_accounts if row[2] == request.args.get('demo')), None)
    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower()[:254]
        password = request.form.get('password', '')
        account = db().execute('SELECT * FROM accounts WHERE email=?', (email,)).fetchone()
        if account and len(password) <= 256 and check_password_hash(account['password_hash'], password):
            checkout_vendor = session.get('checkout_vendor')
            session.clear()
            session['account'] = account['id']
            if checkout_vendor and account['role'] == 'student':
                return redirect(url_for('scan_checkout', vendor=checkout_vendor))
            return redirect(url_for('dashboard'))
        flash('The email or password is incorrect.', 'error')
    return render_template('login.html', demo_accounts=demo_accounts,
                           selected_demo=selected_demo, demo_password=DEMO_PASSWORD)


def payment_link(vendor):
    scheme = 'https' if os.getenv('VERCEL') == '1' else request.scheme
    return url_for('scan_checkout', vendor=vendor, _external=True, _scheme=scheme)


@app.get('/vendor/payment-qr.png')
def vendor_payment_qr():
    if not g.account or g.account['role'] != 'vendor':
        abort(403)
    image = qrcode.make(payment_link(vendor_id()), box_size=8, border=4)
    buffer = io.BytesIO()
    image.save(buffer, format='PNG')
    return Response(buffer.getvalue(), mimetype='image/png', headers={'Cache-Control': 'private, no-store'})


@app.get('/pay/<int:vendor>')
def scan_checkout(vendor):
    recipient = db().execute('SELECT id,name,category FROM vendors WHERE id=?', (vendor,)).fetchone()
    if not recipient:
        abort(404)
    if not g.account or g.account['role'] != 'student':
        session['checkout_vendor'] = vendor
        return redirect(url_for('login', demo='student'))
    session.pop('checkout_vendor', None)
    return render_template('checkout.html', vendor=recipient, payment_key=secrets.token_hex(16))


@app.post('/logout')
def logout():
    session.clear()
    return redirect(url_for('landing'))


@app.cli.command('create-account')
@click.option('--email', prompt=True)
@click.option('--name', prompt=True)
@click.option('--role', type=click.Choice(['student', 'vendor', 'admin']), prompt=True)
@click.option('--vendor', type=int)
@click.password_option()
def create_account(email, name, role, vendor, password):
    """Provision an individual account without shared demo credentials."""
    if '@' not in email or len(email) > 254 or not name.strip() or len(name) > 120:
        raise click.ClickException('Enter a valid email and display name.')
    if not 12 <= len(password) <= 256:
        raise click.ClickException('Use a password between 12 and 256 characters.')
    if (role == 'vendor') != (vendor is not None):
        raise click.ClickException('Specify --vendor only for vendor accounts.')
    try:
        with write_transaction() as connection:
            connection.execute('INSERT INTO accounts(email,name,role,vendor,password_hash) VALUES (?,?,?,?,?)',
                               (email.strip().lower(), name.strip(), role, vendor, generate_password_hash(password)))
    except (sqlite3.IntegrityError, psycopg.IntegrityError):
        raise click.ClickException('This email already exists or the selected vendor does not exist.') from None
    click.echo('Account created.')


@app.cli.command('demo-accounts')
def demo_accounts_command():
    """Create the three sign-in accounts without preloaded transactions."""
    seed_demo_accounts()
    click.echo('Demo accounts ready.')


def seed_demo_accounts():
    with write_transaction() as connection:
        for email, name, role, vendor in DEMO_ACCOUNTS:
            if connection.execute('SELECT 1 FROM accounts WHERE email=?', (email,)).fetchone():
                continue
            connection.execute('INSERT INTO accounts(email,name,role,vendor,password_hash) VALUES (?,?,?,?,?) ON CONFLICT DO NOTHING',
                               (email, name, role, vendor, generate_password_hash(DEMO_PASSWORD)))


def eligible_to_generate(period, at):
    stored = db().execute('SELECT close FROM periods WHERE friday=?', (period,)).fetchone()
    return bool(stored and at.weekday() == 4 and at >= cutoff(period, stored['close']))


def generate(period, at):
    if not eligible_to_generate(period, at):
        raise ValueError('Statements can be generated on Friday after the selected period closes.')
    for row in values_for(period):
        if row['settlement'] or not row['gross']:
            continue
        result = db().execute("""
            INSERT INTO settlements (vendor,period,gross,rate,commission,net,status,created)
            VALUES (?,?,?,?,?,?,'Pending review',?) RETURNING id
            """, (row['vendor']['id'], period, row['gross'], row['rate'], row['commission'],
                  row['net'], at.isoformat()))
        settlement_id = result.fetchone()['id']
        db().executemany('INSERT INTO settlement_sales VALUES (?,?)',
                         [(sale['ref'], settlement_id) for sale in row['items'] if not sale['reversed']])


def review(settlement, decision, at):
    if at.weekday() != 4 or settlement['status'] not in (
        {'Pending review', 'Rejected'} if decision == 'approve' else {'Pending review'}
    ):
        raise ValueError('Only eligible statements may be reviewed on Friday.')
    db().execute('UPDATE settlements SET status=?,reviewed_by=?,reviewed_at=? WHERE id=?',
                 ('Approved' if decision == 'approve' else 'Rejected', actor(),
                  at.isoformat(), settlement['id']))


def withdraw(settlement, at):
    if at.weekday() != 4 or settlement['status'] != 'Approved':
        raise ValueError('Withdrawals require an approved settlement and can only be requested on Friday.')
    db().execute('INSERT INTO withdrawals VALUES (?,?,?)',
                 (settlement['id'], settlement['net'], at.isoformat()))
    db().execute("UPDATE settlements SET status='Withdrawal requested' WHERE id=?", (settlement['id'],))


def complete(settlement, at):
    if at.weekday() != 4 or settlement['status'] != 'Withdrawal requested':
        raise ValueError('Payout confirmation requires a withdrawal request and must take place on Friday.')
    db().execute('INSERT INTO payouts VALUES (?,?,?)', (settlement['id'], settlement['net'], at.isoformat()))
    db().execute('INSERT INTO allocations VALUES (?,?,?)',
                 (settlement['id'], settlement['commission'], at.isoformat()))
    db().execute("UPDATE settlements SET status='Completed' WHERE id=?", (settlement['id'],))


@app.post('/action')
@app.post('/pay/<int:checkout_vendor>', endpoint='submit_scan_payment')
def action(checkout_vendor=None):
    if not g.account:
        abort(403)
    role = g.account['role']
    operation = 'pay' if checkout_vendor is not None else request.form.get('operation')
    period = selected_period(now(), request.form.get('period'))
    try:
        with write_transaction() as connection:
            at = now()
            if operation == 'pay' and role == 'student':
                product_id = None if checkout_vendor is not None else request.form.get('product')
                if product_id is None:
                    amount = amount_in_minor_units(request.form.get('amount', ''), MAX_PAYMENT)
                    vendor = checkout_vendor if checkout_vendor is not None else request.form.get('vendor', type=int)
                    description = 'QR payment' if checkout_vendor is not None else 'Vendor payment'
                else:
                    product = connection.execute(
                        'SELECT vendor,name,price FROM catalog_items WHERE id=? AND active=1', (product_id,)
                    ).fetchone()
                    if not product:
                        raise ValueError('This item is no longer available.')
                    vendor, description, amount = product['vendor'], product['name'], product['price']
                if not amount or not connection.execute('SELECT id FROM vendors WHERE id=?', (vendor,)).fetchone():
                    raise ValueError('Select a vendor and enter a positive amount.')
                period = current_period(at)
                ensure_period(period)
                payment_key = request.form.get('payment_key', '')
                if len(payment_key) not in (32, 34, 48):
                    raise ValueError('Reload the payment form and try again.')
                ref = 'CP-' + sha256(f"{session['csrf']}:{payment_key}".encode()).hexdigest()[:24].upper()
                connection.execute('INSERT INTO sales VALUES (?,?,?,?,?,?)',
                                   (ref, vendor, actor(), amount, at.isoformat(), period))
                connection.execute('INSERT INTO purchases VALUES (?,?,?)',
                                   (ref, g.account['id'], description))
                flash(f'Payment recorded. Reference {ref}.')
            elif operation == 'publish_item' and role == 'vendor':
                name = request.form.get('name', '').strip()
                description = request.form.get('description', '').strip()
                price = amount_in_minor_units(request.form.get('price', ''), MAX_PAYMENT)
                if not name or len(name) > 80 or len(description) > 200 or not price:
                    raise ValueError('Enter an item name, a positive price, and a description of up to 200 characters.')
                connection.execute(
                    'INSERT INTO catalog_items(id,vendor,name,description,price) VALUES (?,?,?,?,?)',
                    (secrets.token_hex(8), vendor_id(), name, description, price),
                )
                flash('Item published in the student marketplace.')
            elif operation == 'unlist_item' and role == 'vendor':
                result = connection.execute(
                    'UPDATE catalog_items SET active=0 WHERE id=? AND vendor=? AND active=1',
                    (request.form.get('product'), vendor_id()),
                )
                if not result.rowcount:
                    abort(404)
                flash('Item removed from the student marketplace.')
            elif operation == 'settings' and role == 'admin':
                open_period = current_period(at)
                rate = amount_in_minor_units(request.form.get('rate', ''), 10000)
                close = time.fromisoformat(request.form.get('close', '')).strftime('%H:%M')
                if at >= cutoff(open_period, close):
                    raise ValueError('Choose a close time that is still in the future for the open period.')
                # A cutoff that has already passed must remain in effect for its period.
                next_friday = at.date() + timedelta(days=(4 - at.weekday()) % 7)
                ensure_period(next_friday.isoformat())
                ensure_period(open_period)
                connection.execute('UPDATE settings SET close=?', (close,))
                connection.execute('UPDATE periods SET close=? WHERE friday=?', (close, open_period))
                if rate != rate_for(open_period):
                    connection.execute('INSERT INTO rates(period,rate,actor,changed) VALUES (?,?,?,?)',
                                       (open_period, rate, actor(), at.isoformat()))
                flash('Commission and settlement settings saved.')
            elif operation == 'reverse' and role == 'admin':
                sale = connection.execute("""
                    SELECT s.* FROM sales s LEFT JOIN settlements t
                    ON s.vendor=t.vendor AND s.period=t.period
                    WHERE s.ref=? AND SUBSTR(s.ref, 1, 10) <> 'CP-SAMPLE-' AND t.id IS NULL
                    """, (request.form.get('ref'),)).fetchone()
                if not sale:
                    raise ValueError('This payment cannot be reversed after its statement is generated.')
                connection.execute('INSERT INTO reversals VALUES (?,?,?)', (sale['ref'], at.isoformat(), actor()))
                flash('Reversal recorded.')
            elif operation == 'generate' and role == 'admin':
                generate(period, at)
                flash('Eligible statements generated.')
            elif operation in {'approve', 'reject', 'complete', 'withdraw', 'bulk_approve', 'bulk_complete'}:
                if role != ('vendor' if operation == 'withdraw' else 'admin'):
                    abort(403)
                if operation.startswith('bulk_'):
                    status = 'Pending review' if operation == 'bulk_approve' else 'Withdrawal requested'
                    settlements = connection.execute('SELECT * FROM settlements WHERE period=? AND status=?',
                                                     (period, status)).fetchall()
                    if not settlements:
                        raise ValueError('There are no eligible settlements for this action.')
                else:
                    settlement = connection.execute('SELECT * FROM settlements WHERE id=?',
                                                    (request.form.get('id', type=int),)).fetchone()
                    if not settlement or (role == 'vendor' and settlement['vendor'] != vendor_id()):
                        abort(404)
                    settlements = [settlement]
                for settlement in settlements:
                    if operation in {'approve', 'reject', 'bulk_approve'}:
                        review(settlement, 'approve' if operation == 'bulk_approve' else operation, at)
                    elif operation == 'withdraw':
                        withdraw(settlement, at)
                    else:
                        complete(settlement, at)
                flash(f'Updated {len(settlements)} statement(s).')
            else:
                abort(403)
    except (sqlite3.IntegrityError, psycopg.IntegrityError):
        flash('This ledger entry already exists.', 'error')
    except ValueError as error:
        flash(str(error), 'error')
        if checkout_vendor is not None:
            return redirect(url_for('scan_checkout', vendor=checkout_vendor))
    if checkout_vendor is not None:
        return redirect(url_for('dashboard', _anchor='receipts'))
    if operation in {'publish_item', 'unlist_item'}:
        return redirect(url_for('dashboard', _anchor='catalog'))
    return redirect(url_for('dashboard', period=period))


@app.get('/dashboard')
def dashboard():
    if not g.account:
        return redirect(url_for('login'))
    at = now()
    role = g.account['role']
    open_period = current_period(at)
    period = selected_period(at, request.args.get('period'))
    if role == 'vendor':
        period = selected_period(at, request.args.get('period', open_period if at.weekday() != 4 else None))
    # Materialize closed statements on the first Friday dashboard visit.
    # The explicit generation action remains available to catch up older periods.
    if at.weekday() == 4 and role in {'admin', 'vendor'}:
        today = at.date().isoformat()
        if eligible_to_generate(today, at):
            with write_transaction():
                if eligible_to_generate(today, at):
                    generate(today, at)
    rows = values_for(period)
    all_vendors = [row['vendor'] for row in rows]
    totals = {
        'gross': sum(row['gross'] for row in rows),
        'commission': sum(row['commission'] for row in rows),
        'net': sum(row['net'] for row in rows),
        'completed': sum(row['status'] == 'Completed' for row in rows),
        'approved': sum(row['status'] in {'Approved', 'Withdrawal requested', 'Completed'} for row in rows),
        'pending': sum(row['status'] == 'Withdrawal requested' for row in rows),
        'liability': sum(row['net'] for row in rows if row['status'] != 'Completed'),
    }
    statuses = ['Accumulating', 'Pending review', 'Rejected', 'Approved', 'Withdrawal requested', 'Completed']
    requested_vendor = request.args.get('vendor', type=int)
    status = request.args.get('status')
    start = request.args.get('start', '')
    end = request.args.get('end', '')
    for row in rows:
        row['visible_items'] = [item for item in row['items']
                                if (not start or item['paid'][:10] >= start)
                                and (not end or item['paid'][:10] <= end)]
    history = {}
    for statement in db().execute('SELECT * FROM settlements ORDER BY period DESC'):
        history.setdefault(statement['vendor'], []).append(statement)
    payments = []
    if role == 'vendor':
        rows = [row for row in rows if row['vendor']['id'] == vendor_id()]
    elif role == 'admin':
        rows = [row for row in rows if (not requested_vendor or row['vendor']['id'] == requested_vendor)
                and (not status or row['status'] == status)
                and (not (start or end) or row['visible_items'])]
    else:
        payments = db().execute("""
            SELECT s.*,v.name,p.description,r.created AS reversed FROM purchases p
            JOIN sales s USING(ref) JOIN vendors v ON s.vendor=v.id
            LEFT JOIN reversals r USING(ref)
            WHERE p.account=? AND SUBSTR(s.ref, 1, 10) <> 'CP-SAMPLE-' ORDER BY paid DESC
            """, (g.account['id'],)).fetchall()
        rows = []
    close = db().execute('SELECT close FROM periods WHERE friday=?', (open_period,)).fetchone()
    if close is None:
        close = db().execute('SELECT close FROM settings').fetchone()
    comparison = []
    if role == 'admin':
        recorded = db().execute(
            "SELECT DISTINCT period FROM sales WHERE SUBSTR(ref, 1, 10) <> 'CP-SAMPLE-' ORDER BY period DESC"
        ).fetchall()
        for item in recorded:
            comparison_period = item['period']
            period_rows = values_for(comparison_period)
            comparison.append((comparison_period, *(sum(row[key] for row in period_rows)
                                                       for key in ('gross', 'commission', 'net'))))
    catalog = []
    if role == 'vendor':
        catalog = db().execute(
            'SELECT * FROM catalog_items WHERE vendor=? AND active=1 ORDER BY name,id', (vendor_id(),)
        ).fetchall()
    elif role == 'student':
        catalog = db().execute("""
            SELECT item.*, v.name AS vendor_name FROM catalog_items item
            JOIN vendors v ON item.vendor=v.id WHERE item.active=1 ORDER BY v.name,item.name,item.id
            """).fetchall()
    return render_template('dashboard.html', role=role, actor=actor(), rows=rows, totals=totals,
                           period=period, open_period=open_period, close=close['close'],
                           rates=db().execute('SELECT * FROM rates ORDER BY id DESC').fetchall(),
                           active_rate=rate_for(open_period), statuses=statuses, vendors=all_vendors,
                           history=history, payments=payments, friday=at.weekday() == 4,
                           can_generate=eligible_to_generate(period, at), vendor_id=vendor_id(),
                           comparison=comparison, payment_key=secrets.token_hex(16), catalog=catalog,
                           vendor_payment_link=payment_link(vendor_id()) if role == 'vendor' else None,
                           current_wallet=next(row for row in values_for(open_period)
                                               if row['vendor']['id'] == vendor_id())
                           if role == 'vendor' else None)


@app.get('/report/<kind>')
def report(kind):
    if not g.account or g.account['role'] != 'admin':
        abort(403)
    period = selected_period(now(), request.args.get('period'))
    table = [['Vendor', 'ID', 'Gross (NGN)', 'Rate', 'Commission (NGN)', 'Net (NGN)', 'Status']]
    for row in values_for(period):
        table.append([row['vendor']['name'], row['vendor']['id'], money(row['gross'])[1:], percent(row['rate']),
                      money(row['commission'])[1:], money(row['net'])[1:], row['status']])
    if kind == 'csv':
        buffer = io.StringIO()
        csv.writer(buffer).writerows(table)
        content, mimetype = buffer.getvalue(), 'text/csv'
    elif kind == 'pdf':
        buffer = io.BytesIO()
        document = SimpleDocTemplate(buffer, pagesize=landscape(A4), title=f'QuadTally settlements {period}')
        title = Table([[f'QuadTally weekly settlements | Friday {period}']])
        report_table = Table(table, repeatRows=1)
        report_table.setStyle(TableStyle([('BACKGROUND', (0, 0), (-1, 0), '#e6edff'),
                                          ('BOTTOMPADDING', (0, 0), (-1, -1), 8)]))
        document.build([title, report_table])
        content, mimetype = buffer.getvalue(), 'application/pdf'
    else:
        abort(404)
    return Response(content, mimetype=mimetype,
                    headers={'Content-Disposition': f'attachment; filename=settlements-{period}.{kind}'})


def initialize_database():
    with app.app_context():
        if not app.config['DATABASE_URL']:
            db().executescript(SCHEMA)
        else:
            schema = SCHEMA
            for table, start in [('accounts', 1), ('rates', 2), ('settlements', 1)]:
                schema = schema.replace(
                    f'CREATE TABLE IF NOT EXISTS {table} (\n    id INTEGER PRIMARY KEY',
                    f'CREATE TABLE IF NOT EXISTS {table} (\n    id INTEGER GENERATED BY DEFAULT AS IDENTITY (START WITH {start}) PRIMARY KEY'
                )
            with write_transaction() as connection:
                for statement in schema.split(';'):
                    if statement.strip():
                        connection.execute(statement)
        if os.getenv('CAMPUSPRO_DEMO') == '1':
            seed_demo_accounts()


if not app.config['BLOB_TOKEN'] or app.config['DATABASE_URL']:
    initialize_database()
