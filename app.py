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

from campus import campus, audit as campus_audit, pilot_mode
from campus_schema import SCHEMA as CAMPUS_SCHEMA
from blob_database import BlobDatabase, BlobUnavailable, SnapshotConflict

from reportlab.lib.pagesizes import landscape, A4
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle

app = Flask(__name__, instance_relative_config=True)
app.register_blueprint(campus)
app.config.update(PERMANENT_SESSION_LIFETIME=timedelta(hours=8), MAX_CONTENT_LENGTH=262144)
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
if pilot_mode() == 'flutterwave' and (not app.config['DATABASE_URL'] or os.getenv('CAMPUSPRO_DEMO') == '1'):
    raise RuntimeError('Live operation requires the institution’s PostgreSQL database and private accounts.')
LAGOS = ZoneInfo("Africa/Lagos")

DEMO_PASSWORD = os.getenv('CAMPUSPRO_DEMO_PASSWORD') or 'LocalPilotOnly26!'
DEMO_PASSWORD_VERSION = sha256(DEMO_PASSWORD.encode()).hexdigest()
DEMO_SESSION_VERSION = hmac.digest(app.secret_key.encode(), DEMO_PASSWORD_VERSION.encode(), 'sha256').hex()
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
            g.db.executescript(CAMPUS_SCHEMA)
            marker = g.db.execute("SELECT value FROM demo_config WHERE key='password_version'").fetchone()
            if not marker or marker['value'] != DEMO_PASSWORD_VERSION:
                seed_demo_accounts()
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
    whole, minor = divmod(abs(int(value)), 100)
    sign = '−' if value < 0 else ''
    return f'{sign}₦{whole:,}.{minor:02d}'


@app.template_filter('percent')
def percent(value):
    return f'{Decimal(value) / 100:g}%'


@app.before_request
def protect_forms():
    if request.endpoint == 'campus.webhook':
        g.account = None
        return
    if 'csrf' not in session:
        session['csrf'] = secrets.token_hex(24)
    if request.method == 'POST' and not hmac.compare_digest(request.form.get('csrf', ''), session['csrf']):
        abort(403)
    if request.endpoint == 'service_worker':
        return
    account_id = session.get('account')
    g.account = db().execute('SELECT * FROM accounts WHERE id=?', (account_id,)).fetchone() if account_id else None
    if (g.account and any(g.account['email'] == row[0] for row in DEMO_ACCOUNTS)
            and session.get('demo_session_version') != DEMO_SESSION_VERSION):
        session.clear()
        session['csrf'] = secrets.token_hex(24)
        g.account = None


def actor():
    return g.account['name']


def vendor_id():
    return g.account['vendor']


@app.after_request
def response_headers(response):
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('X-Frame-Options', 'DENY')
    response.headers.setdefault('Referrer-Policy', 'same-origin')
    response.headers.setdefault('Permissions-Policy', 'camera=(), microphone=(), geolocation=()')
    if request.endpoint and request.endpoint != 'static':
        response.headers.setdefault('Cache-Control', 'no-store')
    return response


@app.get('/')
def landing():
    return render_template('landing.html', sandbox=pilot_mode() == 'sandbox')


@app.get('/service-worker.js')
def service_worker():
    return app.send_static_file('pilot-sw.js')


def login_key(email):
    return hmac.digest(app.secret_key.encode(), email.encode(), 'sha256').hex()


def check_login_limit(key, stamp):
    limit = (stamp - timedelta(minutes=15)).isoformat()
    count = db().execute(
        'SELECT COUNT(*) AS total FROM security_events WHERE login_key=? AND created_at>? AND success=0',
        (key, limit),
    ).fetchone()['total']
    if count >= 8:
        abort(429, 'Too many sign-in attempts. Try again in 15 minutes.')


def record_login(key, stamp, account=None):
    with write_transaction() as connection:
        connection.execute('DELETE FROM security_events WHERE created_at<?', ((stamp - timedelta(days=2)).isoformat(),))
        connection.execute('INSERT INTO security_events VALUES (?,?,?,?)',
                           (secrets.token_hex(16), key, stamp.isoformat(), int(account is not None)))
        if account:
            g.account = account
            campus_audit('signed_in', account['id'])
        else:
            campus_audit('sign_in_failed', key[:16])


def finish_login(account, key, stamp, *, mfa=False):
    record_login(key, stamp, account)
    session.clear()
    session.permanent = True
    session['account'] = account['id']
    session['staff_mfa'] = mfa
    if any(account['email'] == row[0] for row in DEMO_ACCOUNTS):
        session['demo_session_version'] = DEMO_SESSION_VERSION
    destination = {'student': 'dashboard', 'vendor': 'campus.vendor_portal', 'admin': 'campus.school'}
    return redirect(url_for(destination[account['role']]))


def authenticator_for(account):
    row = db().execute('SELECT mfa_secret FROM staff_permissions WHERE account=?', (account['id'],)).fetchone()
    return row['mfa_secret'] if row else None


def mfa_fingerprint(account, encrypted_secret):
    data = f"{account['password_hash']}:{encrypted_secret}".encode()
    return hmac.digest(app.secret_key.encode(), data, 'sha256').hex()


@app.route('/login', methods=['GET', 'POST'])
def login():
    session.pop('pending_mfa', None)
    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower()[:254]
        password = request.form.get('password', '')
        key, stamp = login_key(email), now()
        check_login_limit(key, stamp)
        account = db().execute('SELECT * FROM accounts WHERE email=?', (email,)).fetchone()
        if account and len(password) <= 256 and check_password_hash(account['password_hash'], password):
            if account['role'] == 'admin':
                encrypted = authenticator_for(account)
                if encrypted:
                    session.clear()
                    session['pending_mfa'] = {
                        'account': account['id'],
                        'expires': int((stamp + timedelta(minutes=5)).timestamp()),
                        'fingerprint': mfa_fingerprint(account, encrypted),
                    }
                    return redirect(url_for('verify_login'))
                if pilot_mode() == 'flutterwave':
                    record_login(key, stamp)
                    flash('This school account needs authenticator setup. Contact your administrator.', 'error')
                    return render_template('login.html')
            return finish_login(account, key, stamp)
        record_login(key, stamp)
        flash('Check your email and password.', 'error')
    return render_template('login.html')


@app.route('/login/verify', methods=['GET', 'POST'])
def verify_login():
    pending, stamp = session.get('pending_mfa'), now()
    if not pending or int(stamp.timestamp()) >= pending['expires']:
        return redirect(url_for('login'))
    account = db().execute("SELECT * FROM accounts WHERE id=? AND role='admin'", (pending['account'],)).fetchone()
    encrypted = authenticator_for(account) if account else None
    if not encrypted or not hmac.compare_digest(pending['fingerprint'], mfa_fingerprint(account, encrypted)):
        return redirect(url_for('login'))
    if request.method == 'POST':
        import pyotp
        from cryptography.fernet import Fernet, InvalidToken
        key = login_key(account['email'])
        check_login_limit(key, stamp)
        try:
            secret = Fernet(os.environ['CAMPUS_BANK_ENCRYPTION_KEY'].encode()).decrypt(encrypted.encode()).decode()
        except (KeyError, ValueError, InvalidToken):
            abort(503, 'Authenticator verification is unavailable.')
        code = request.form.get('code', '').strip()
        if len(code) == 6 and code.isascii() and code.isdecimal() and pyotp.TOTP(secret).verify(code, valid_window=1):
            return finish_login(account, key, stamp, mfa=True)
        record_login(key, stamp)
        flash('That code was incorrect. Try a current code.', 'error')
    return render_template('login_verify.html')



def payment_link(vendor):
    from campus import origin
    return origin() + url_for('campus.shop', vendor=vendor)


@app.get('/vendor/payment-qr.png')
def vendor_payment_qr():
    if not g.account or g.account['role'] != 'vendor':
        abort(403)
    from campus import verified_vendor
    if not verified_vendor(vendor_id()):
        abort(403)
    image = qrcode.make(payment_link(vendor_id()), box_size=8, border=4)
    buffer = io.BytesIO()
    image.save(buffer, format='PNG')
    return Response(buffer.getvalue(), mimetype='image/png', headers={'Cache-Control': 'private, no-store'})


@app.get('/pay/<int:vendor>')
def scan_checkout(vendor):
    return redirect(url_for('campus.shop', vendor=vendor), code=308)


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


@app.cli.command('school-access')
@click.option('--email', prompt=True)
@click.option('--role', type=click.Choice(['super', 'bursar', 'approver']), prompt=True)
@click.option('--payout-limit-kobo', type=click.IntRange(min=1))
@click.option('--mfa-seed', prompt=True, hide_input=True)
def school_access(email, role, payout_limit_kobo, mfa_seed):
    """Assign a named school account a role and encrypted TOTP seed."""
    import pyotp
    from cryptography.fernet import Fernet
    key = os.getenv('CAMPUS_BANK_ENCRYPTION_KEY')
    if not key:
        raise click.ClickException('Configure CAMPUS_BANK_ENCRYPTION_KEY first.')
    try:
        pyotp.TOTP(mfa_seed).now()
    except (ValueError, TypeError):
        raise click.ClickException('Enter a valid Base32 authenticator seed.') from None
    with write_transaction() as connection:
        row = connection.execute("SELECT id FROM accounts WHERE email=? AND role='admin'", (email.lower(),)).fetchone()
        if not row:
            raise click.ClickException('Create the named school account first.')
        if email.lower() == DEMO_ACCOUNTS[2][0]:
            raise click.ClickException('Shared pilot accounts cannot receive live school access.')
        encrypted = Fernet(key.encode()).encrypt(mfa_seed.encode()).decode()
        connection.execute("""INSERT INTO staff_permissions VALUES (?,?,?,?)
                            ON CONFLICT (account) DO UPDATE SET role=excluded.role,payout_limit=excluded.payout_limit,mfa_secret=excluded.mfa_secret""",
                           (row['id'], role, payout_limit_kobo, encrypted))
        campus_audit('school_access_assigned', row['id'], role)
    click.echo('School access assigned.')


@app.cli.command('demo-accounts')
def demo_accounts_command():
    """Create the three sign-in accounts without preloaded transactions."""
    seed_demo_accounts()
    click.echo('Demo accounts ready.')


def seed_demo_accounts():
    with write_transaction() as connection:
        marker = connection.execute("SELECT value FROM demo_config WHERE key='password_version'").fetchone()
        rotate = not marker or marker['value'] != DEMO_PASSWORD_VERSION
        for email, name, role, vendor in DEMO_ACCOUNTS:
            existing = connection.execute('SELECT id FROM accounts WHERE email=?', (email,)).fetchone()
            if existing:
                if rotate:
                    connection.execute('UPDATE accounts SET password_hash=? WHERE id=?',
                                       (generate_password_hash(DEMO_PASSWORD), existing['id']))
            else:
                connection.execute('INSERT INTO accounts(email,name,role,vendor,password_hash) VALUES (?,?,?,?,?)',
                                   (email, name, role, vendor, generate_password_hash(DEMO_PASSWORD)))
        if rotate:
            connection.execute("""INSERT INTO demo_config VALUES ('password_version',?)
                                ON CONFLICT (key) DO UPDATE SET value=excluded.value""", (DEMO_PASSWORD_VERSION,))
        for vendor, location in ((1, 'Student Centre · Counter 1'), (2, 'Library · Ground Floor'), (3, 'Student Centre · Kiosk 3')):
            connection.execute("""INSERT INTO pilot_vendors
                (vendor,location,contact,representative,hours,bank_code,bank_account,accepted_at,status)
                VALUES (?,?,'Pilot profile','Pilot vendor','','000','sandbox:0000000000',?,'pending')
                ON CONFLICT DO NOTHING""", (vendor, location, now().isoformat()))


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
    abort(410, 'This legacy workspace is read-only. Use the current vendor or school portal.')


@app.get('/dashboard')
def dashboard():
    if not g.account:
        return redirect(url_for('login'))
    role = g.account['role']
    if role != 'student':
        return redirect(url_for('campus.school' if role == 'admin' else 'campus.vendor_portal'))
    payments = db().execute("""
        SELECT s.*,v.name,p.description,r.created AS reversed FROM purchases p
        JOIN sales s USING(ref) JOIN vendors v ON s.vendor=v.id LEFT JOIN reversals r USING(ref)
        WHERE p.account=? AND SUBSTR(s.ref,1,10) <> 'CP-SAMPLE-' ORDER BY paid DESC
        """, (g.account['id'],)).fetchall()
    return render_template('pilot_student.html', payments=payments)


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
            db().executescript(SCHEMA + CAMPUS_SCHEMA)
        else:
            schema = SCHEMA + CAMPUS_SCHEMA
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
