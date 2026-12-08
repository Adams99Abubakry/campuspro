import csv
import hmac
import io
import os
import secrets
from hashlib import sha256
from collections import defaultdict
from datetime import datetime, timedelta
from functools import wraps
from urllib.parse import urlsplit

from flask import Blueprint, Response, abort, flash, g, redirect, render_template, request, session, url_for
from reportlab.lib.pagesizes import landscape, A4
from reportlab.platypus import SimpleDocTemplate, Table

from flutterwave import Flutterwave, ProviderError, valid_signature

campus = Blueprint('campus', __name__)
ISSUES = ('Cash or personal transfer requested', 'Overcharging', 'Receipt refused', 'Duplicate charge', 'Other')
RESERVED = ('requested', 'hold', 'second approval', 'approved', 'submitting', 'processing', 'paid')

SANDBOX_BANK = 'QuadTally Test Bank'
SANDBOX_ACCOUNT = '028763790393'
SANDBOX_ACCOUNT_NAME = 'QuadTally Campus Collections'

VENDOR_VIEWS = (
    ('overview', 'Overview'), ('qr', 'Payment QR'),
    ('sales', 'Sales'), ('payouts', 'Withdrawals'), ('cases', 'Compliance'), ('profile', 'Stand details'),
)
SCHOOL_VIEWS = (
    ('overview', 'Overview'), ('collections', 'Collections'), ('vendors', 'Vendors'),
    ('weekly', 'Weekly balances'), ('payouts', 'Withdrawals'), ('compliance', 'Compliance'),
    ('reports', 'Reports'), ('audit', 'Audit trail'),
)
STUDENT_VIEWS = (('overview', 'Overview'), ('vendors', 'Find vendors'), ('receipts', 'Receipts'), ('help', 'Help'))


def workspace_view(views):
    choice = request.args.get('view', 'overview')
    if choice not in dict(views):
        abort(404)
    return choice




def core():
    import app
    return app


def db():
    return core().db()


def now():
    return core().now()


def write():
    return core().write_transaction()


def identifier(prefix):
    return prefix + secrets.token_hex(16)


def message(value, limit, *, required=True):
    value = (value or '').strip()
    if len(value) > limit or (required and not value):
        raise ValueError(f'Enter the required details, up to {limit} characters.')
    return value


def amount(value):
    result = core().amount_in_minor_units(str(value), core().MAX_PAYMENT)
    if not result:
        raise ValueError('Enter a positive amount.')
    return result


def provider_money(value):
    if value is None:
        return None
    try:
        return core().amount_in_minor_units(str(value), 100_000_000_000_00)
    except ValueError:
        return None


def audit(action, subject, detail=''):
    user = getattr(g, 'account', None)
    db().execute('INSERT INTO pilot_audit VALUES (?,?,?,?,?,?)',
                 (identifier('AUD-'), user['id'] if user else None, action, str(subject), detail, now().isoformat()))


def pilot_mode():
    return os.getenv('CAMPUS_PAYMENT_MODE', 'sandbox')


def origin():
    configured = os.getenv('CAMPUS_PUBLIC_ORIGIN', '').rstrip('/')
    if configured:
        return configured
    return f'https://{request.host}' if os.getenv('VERCEL') == '1' else request.url_root.rstrip('/')


def provider():
    secret = os.getenv('FLUTTERWAVE_SECRET_KEY')
    if not secret or not os.getenv('FLUTTERWAVE_WEBHOOK_SECRET'):
        raise ProviderError('School payment credentials are not configured.')
    if pilot_mode() == 'flutterwave-test' and not secret.startswith('FLWSECK_TEST'):
        raise ProviderError('Flutterwave test mode requires a test secret key.')
    if pilot_mode() == 'flutterwave':
        if secret.startswith('FLWSECK_TEST'):
            raise ProviderError('A test secret key cannot be used for live processing.')
        parsed = urlsplit(os.getenv('CAMPUS_PUBLIC_ORIGIN', ''))
        if (not core().app.config['DATABASE_URL'] or os.getenv('CAMPUSPRO_DEMO') == '1'
                or parsed.scheme != 'https' or not parsed.hostname or parsed.path not in ('', '/')
                or parsed.query or parsed.fragment or parsed.username or parsed.password
                or os.getenv('CAMPUS_FEE_POLICY') != 'school' or not os.getenv('CAMPUS_BANK_ENCRYPTION_KEY')):
            raise ProviderError('School-owned production storage, HTTPS, bank encryption and fee policy are required.')
    return Flutterwave(secret)


def encrypted_account(number):
    key = os.getenv('CAMPUS_BANK_ENCRYPTION_KEY')
    if not key:
        # The hosted pilot never collects real bank account details.
        if pilot_mode() != 'sandbox':
            raise ValueError('Bank details cannot be stored until school encryption is configured.')
        return 'sandbox:' + number
    from cryptography.fernet import Fernet
    return Fernet(key.encode()).encrypt(number.encode()).decode()


def account_number(value):
    if value.startswith('sandbox:'):
        if pilot_mode() != 'sandbox':
            raise ValueError('Register and verify a school-approved beneficiary.')
        return value.split(':', 1)[1]
    from cryptography.fernet import Fernet
    key = os.getenv('CAMPUS_BANK_ENCRYPTION_KEY')
    if not key:
        raise ValueError('School bank encryption is not configured.')
    return Fernet(key.encode()).decrypt(value.encode()).decode()


def verified_vendor(vendor):
    return db().execute("""SELECT v.id,v.name,v.category,p.location,p.hours FROM vendors v
                           JOIN pilot_vendors p ON p.vendor=v.id
                           WHERE v.id=? AND p.status='approved'
                             AND (? <> 'flutterwave' OR (p.bank_verified=1 AND SUBSTR(p.bank_account,1,8)<>'sandbox:'))""",
                        (vendor, pilot_mode())).fetchone()


def require_role(role):
    def decorator(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            if not g.account:
                return redirect(url_for('login'))
            if g.account['role'] != role:
                abort(403)
            return fn(*args, **kwargs)
        return wrapped
    return decorator


def staff():
    row = db().execute('SELECT * FROM staff_permissions WHERE account=?', (g.account['id'],)).fetchone()
    if not row and pilot_mode() == 'sandbox':
        return {'role': 'super', 'payout_limit': None}
    if not row:
        abort(403)
    return row


def scope(*roles):
    member = staff()
    if member['role'] not in roles:
        abort(403)
    return member


def wallet_parts(vendor, as_of):
    sales = db().execute("""
        SELECT COALESCE(SUM(CASE WHEN o.item IS NULL THEN a.vendor_share ELSE 0 END),0) AS counter_balance,
               COALESCE(SUM(CASE WHEN o.item IS NOT NULL THEN a.vendor_share ELSE 0 END),0) AS legacy_balance
        FROM payment_allocations a JOIN guest_orders o ON o.ref=a.ref
        WHERE a.vendor=? AND a.earned_at<? AND o.mode=?
        """, (vendor, as_of, pilot_mode())).fetchone()
    refunds = db().execute("""
        SELECT COALESCE(SUM(CASE WHEN o.item IS NULL THEN x.vendor_share ELSE 0 END),0) AS counter_balance,
               COALESCE(SUM(CASE WHEN o.item IS NOT NULL THEN x.vendor_share ELSE 0 END),0) AS legacy_balance
        FROM payment_adjustments x JOIN guest_orders o ON x.ref=o.ref
        WHERE o.vendor=? AND x.created_at<? AND o.mode=?
        """, (vendor, as_of, pilot_mode())).fetchone()
    counter = int(sales['counter_balance'] - refunds['counter_balance'])
    legacy = int(sales['legacy_balance'] - refunds['legacy_balance'])
    requests = db().execute("""SELECT p.amount,p.status,d.gross,d.counter_gross FROM payout_requests p
                            LEFT JOIN payout_deductions d ON d.payout=p.id WHERE p.vendor=?""", (vendor,)).fetchall()
    for row in requests:
        if row['status'] in RESERVED:
            if row['gross'] is None:
                legacy -= row['amount']
            else:
                counter -= row['counter_gross']
                legacy -= row['gross'] - row['counter_gross']
    return counter, legacy


def settled_balance(vendor, as_of):
    return sum(wallet_parts(vendor, as_of))


def week_monday(date):
    return date - timedelta(days=date.weekday())


def withdrawal_rate(vendor, week_start):
    row = db().execute('SELECT rate FROM vendor_weekly_rates WHERE vendor=? AND week_start=?',
                       (vendor, week_start.isoformat())).fetchone()
    return row['rate'] if row else 0


def payout_split(gross, legacy_balance, rate):
    counter = gross - min(gross, max(0, legacy_balance))
    deduction, _ = core().split(counter, rate)
    return counter, deduction, gross - deduction



def public_vendors(query='', sort='name'):
    stands = db().execute("""
        SELECT v.id,v.name,v.category,p.location,p.hours,
               aggregate.average AS rating, COALESCE(aggregate.total,0) AS rating_count
        FROM vendors v JOIN pilot_vendors p ON p.vendor=v.id
        LEFT JOIN (
            SELECT o.vendor,AVG(r.stars) AS average,COUNT(r.stars) AS total
            FROM stand_ratings r JOIN guest_orders o ON o.ref=r.ref
            WHERE o.status='confirmed' AND o.mode=? AND r.stars IS NOT NULL GROUP BY o.vendor
        ) aggregate ON aggregate.vendor=v.id
        WHERE p.status='approved'
          AND (? <> 'flutterwave' OR (p.bank_verified=1 AND SUBSTR(p.bank_account,1,8)<>'sandbox:'))
        ORDER BY LOWER(v.name), v.id
        """, (pilot_mode(), pilot_mode())).fetchall()
    terms = query.casefold().split()
    if terms:
        stands = [stand for stand in stands if all(
            word in ' '.join((stand['name'], stand['category'], stand['location'])).casefold() for word in terms
        )]
    if sort == 'rating':
        stands.sort(key=lambda stand: (-(stand['rating'] or 0), -stand['rating_count'], stand['name'].casefold()))
    return stands


def stand_search():
    return request.args.get('q', '').strip()[:100], 'rating' if request.args.get('sort') == 'rating' else 'name'


@campus.get('/shop')
def directory():
    query, sort = stand_search()
    return render_template('pilot_shop.html', shops=public_vendors(query, sort), query=query, sort=sort,
                           sandbox=pilot_mode() == 'sandbox')


@campus.route('/shop/<int:vendor>', methods=['GET', 'POST'])
def shop(vendor):
    shop = verified_vendor(vendor)
    if not shop:
        abort(404)
    if request.method == 'POST':
        try:
            with write():
                if not verified_vendor(vendor):
                    abort(404)
                price = amount(request.form.get('amount', ''))
                stamp = now()
                nonce = request.form.get('quote_nonce', '')
                if len(nonce) != 32:
                    raise ValueError('Reload the stand payment page before continuing.')
                ref = 'QT-' + hmac.new(core().app.secret_key.encode(),
                    f"{session['csrf']}:{nonce}:{vendor}:{price}".encode(), sha256).hexdigest()[:32]
                db().execute("""INSERT INTO guest_orders
                    (ref,vendor,item,revision,item_name,unit_price,quantity,amount,currency,mode,status,created_at,expires_at)
                    VALUES (?,?,NULL,'counter','Counter payment',?,1,?,'NGN',?,'pending',?,?) ON CONFLICT DO NOTHING""",
                    (ref, vendor, price, price, pilot_mode(), stamp.isoformat(), (stamp + timedelta(minutes=15)).isoformat()))
                db().execute('INSERT INTO stand_ratings(ref,guest_token) VALUES (?,?) ON CONFLICT DO NOTHING',
                             (ref, rating_token(ref)))
                if g.account and g.account['role'] == 'student':
                    db().execute('INSERT INTO student_checkout_links VALUES (?,?) ON CONFLICT DO NOTHING',
                                 (ref, g.account['id']))
            return redirect(url_for('campus.checkout', ref=ref))
        except ValueError as error:
            flash(str(error), 'error')
    summary = db().execute("""
        SELECT AVG(r.stars) AS rating,COUNT(r.stars) AS rating_count
        FROM stand_ratings r JOIN guest_orders o ON o.ref=r.ref
        WHERE o.vendor=? AND o.mode=? AND o.status='confirmed'
        """, (vendor, pilot_mode())).fetchone()
    return render_template('pilot_shop.html', shop=dict(shop) | dict(summary), quote_nonce=secrets.token_hex(16),
                           sandbox=pilot_mode() == 'sandbox')


def order_for(ref):
    order = db().execute("""SELECT o.*, v.name AS vendor_name, p.location FROM guest_orders o
                            JOIN vendors v ON v.id=o.vendor JOIN pilot_vendors p ON p.vendor=o.vendor
                            WHERE o.ref=?""", (ref,)).fetchone()
    if not order:
        abort(404)
    return order


def credit_payment(order, provider_id, method, fees, net):
    if order['status'] == 'confirmed':
        if order['provider_id'] != provider_id:
            raise ProviderError('A different provider payment is already linked to this reference.')
        return
    if order['status'] not in {'pending', 'processing', 'failed'}:
        raise ProviderError('This payment cannot be credited.')
    stamp = now().isoformat()
    school, vendor = (0, order['amount']) if order['item'] is None else core().split(order['amount'], 1500)
    db().execute("UPDATE guest_orders SET status='confirmed',provider_id=?,method=?,confirmed_at=? WHERE ref=?",
                 (provider_id, method, stamp, order['ref']))
    db().execute('INSERT INTO payment_allocations VALUES (?,?,?,?,?,?,?,?)',
                 (order['ref'], order['vendor'], order['amount'], vendor, school, fees, net, stamp))
    audit('payment_confirmed', order['ref'], method)


def rating_token(ref):
    return hmac.digest(core().app.secret_key.encode(), f"stand-rating:{ref}:{session['csrf']}".encode(), 'sha256').hex()


def can_rate(ref, rating):
    if rating and rating['guest_token'] and hmac.compare_digest(rating['guest_token'], rating_token(ref)):
        return True
    return bool(g.account and g.account['role'] == 'student' and db().execute(
        'SELECT 1 FROM student_checkout_links WHERE ref=? AND account=?', (ref, g.account['id'])
    ).fetchone())


@campus.post('/checkout/<ref>/rating')
def rate_stand(ref):
    order = order_for(ref)
    if order['status'] != 'confirmed' or order['mode'] != pilot_mode():
        abort(403)
    stars = request.form.get('stars', type=int)
    if stars not in {1, 2, 3, 4, 5}:
        flash('Select a rating from one to five stars.', 'error')
        return redirect(url_for('campus.checkout', ref=ref, _anchor='stand-rating'))
    with write():
        current = db().execute('SELECT * FROM stand_ratings WHERE ref=?', (ref,)).fetchone()
        if not can_rate(ref, current):
            abort(403)
        db().execute("""INSERT INTO stand_ratings(ref,stars,rated_at) VALUES (?,?,?)
            ON CONFLICT (ref) DO UPDATE SET stars=excluded.stars,rated_at=excluded.rated_at
            WHERE stand_ratings.stars IS NULL""", (ref, stars, now().isoformat()))
    return redirect(url_for('campus.checkout', ref=ref, _anchor='stand-rating'))


def checkout_transfer(ref):
    return db().execute('SELECT * FROM order_transfer_accounts WHERE ref=?', (ref,)).fetchone()


def store_transfer_account(order, response):
    if not isinstance(response, dict):
        raise ProviderError('Flutterwave returned incomplete bank-transfer instructions.')
    number = response.get('account_number')
    if (not isinstance(number, str) or len(number) != 10 or not number.isascii() or not number.isdigit()
            or not response.get('bank_name') or not response.get('order_ref')):
        raise ProviderError('Flutterwave returned incomplete bank-transfer instructions.')
    expires = datetime.fromisoformat(order['expires_at'])
    provider_expiry = response.get('expiry_date')
    if provider_expiry:
        try:
            date = datetime.fromisoformat(provider_expiry)
            expires = min(expires, date) if date.tzinfo else expires
        except (TypeError, ValueError):
            pass
    with write():
        db().execute('INSERT INTO order_transfer_accounts VALUES (?,?,?,?,?,?)',
                     (order['ref'], number, str(response['bank_name'])[:100], str(response.get('account_name') or '')[:120],
                      str(response['order_ref'])[:120], expires.astimezone(core().LAGOS).isoformat()))
        audit('transfer_account_issued', order['ref'])


def quote_expired(order):
    if now() >= datetime.fromisoformat(order['expires_at']) or not verified_vendor(order['vendor']):
        return True
    if order['item'] is None:
        return False
    item = db().execute('SELECT revision FROM approved_items WHERE id=?', (order['item'],)).fetchone()
    return not item or item['revision'] != order['revision']


def confirm_sandbox_transfer(order, payer):
    ref = order['ref']
    db().execute("""INSERT INTO sandbox_transfers VALUES (?,?,?,?,'NGN',?) ON CONFLICT DO NOTHING""",
                 (ref, payer, SANDBOX_ACCOUNT, order['amount'], now().isoformat()))
    transfer = db().execute('SELECT * FROM sandbox_transfers WHERE ref=?', (ref,)).fetchone()
    if (not transfer or transfer['currency'] != order['currency'] or
            transfer['account_number'] != SANDBOX_ACCOUNT or transfer['amount'] != order['amount']):
        raise ValueError('The simulated transfer could not be matched. Check the payment details and try again.')
    credit_payment(order, 'sandbox:' + ref, 'Sandbox bank transfer', 0, order['amount'])


@campus.route('/checkout/<ref>', methods=['GET', 'POST'])
def checkout(ref):
    order = order_for(ref)
    if request.method == 'GET' or order['status'] == 'confirmed':
        expired = order['status'] == 'pending' and quote_expired(order)
        reversals = db().execute('SELECT kind,amount,created_at FROM payment_adjustments WHERE ref=? ORDER BY created_at',
                                 (ref,)).fetchall()
        transfer = checkout_transfer(ref)
        sandbox_transfer = db().execute('SELECT payer_name FROM sandbox_transfers WHERE ref=?', (ref,)).fetchone()
        transfer_expired = bool(transfer and now() >= datetime.fromisoformat(transfer['expires_at']))
        rating = None
        rating_allowed = False
        if order['status'] == 'confirmed' and order['mode'] == pilot_mode():
            rating = db().execute('SELECT * FROM stand_ratings WHERE ref=?', (ref,)).fetchone()
            rating_allowed = can_rate(ref, rating)
        return render_template('pilot_checkout.html', order=order, expired=expired, reversals=reversals,
                               rating_allowed=rating_allowed, rating=rating,
                               transfer=transfer, transfer_expired=transfer_expired, sandbox_transfer=sandbox_transfer,
                               sandbox_bank=SANDBOX_BANK, sandbox_account=SANDBOX_ACCOUNT,
                               sandbox_account_name=SANDBOX_ACCOUNT_NAME)
    try:
        if order['mode'] != pilot_mode():
            raise ValueError('This checkout belongs to a different payment environment.')
        if checkout_transfer(ref):
            return redirect(url_for('campus.checkout', ref=ref))
        if order['checkout_url']:
            return redirect(order['checkout_url'])
        method = request.form.get('method', 'transfer')
        if method not in {'transfer', 'hosted'}:
            abort(400)
        if order['mode'] != 'sandbox':
            email = message(request.form.get('email') or os.getenv('FLUTTERWAVE_GUEST_EMAIL'), 254)
            if '@' not in email:
                raise ValueError('Enter a valid email for the hosted payment.')
            api = provider()
        with write():
            order = order_for(ref)
            if quote_expired(order):
                raise ValueError('This payment request expired. Return to the stand page to start again.')
            if order['mode'] == 'sandbox':
                payer = message(request.form.get('payer_name'), 100)
                confirm_sandbox_transfer(order, payer)
                return redirect(url_for('campus.checkout', ref=ref))
            if order['status'] != 'pending':
                raise ValueError('Checkout is being prepared. Refresh to check its status.')
            db().execute("UPDATE guest_orders SET status='processing' WHERE ref=?", (ref,))
        if method == 'transfer':
            store_transfer_account(order, api.transfer_account(order, email))
            return redirect(url_for('campus.checkout', ref=ref))
        link = api.checkout(order, origin() + url_for('campus.callback', ref=ref), email)
        with write():
            db().execute('UPDATE guest_orders SET checkout_url=? WHERE ref=?', (link, ref))
            audit('hosted_checkout_created', ref)
        return redirect(link)
    except (ProviderError, ValueError) as error:
        flash(str(error), 'error')
        return redirect(url_for('campus.checkout', ref=ref))


@campus.get('/payment-return/<ref>')
def callback(ref):
    # Browser query parameters are not payment evidence.
    return redirect(url_for('campus.checkout', ref=ref))


@campus.post('/webhooks/flutterwave')
def webhook():
    if pilot_mode() not in {'flutterwave', 'flutterwave-test'}:
        abort(404)
    raw = request.get_data()
    if not valid_signature(raw, request.headers.get('flutterwave-signature'), os.getenv('FLUTTERWAVE_WEBHOOK_SECRET')):
        abort(401)
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not isinstance(payload.get('data'), dict):
        abort(400)
    event, data = payload.get('event'), payload['data']
    try:
        if event in {'transfer.completed', 'transfer.failed', 'transfer.reversed'}:
            payout = db().execute('SELECT * FROM payout_requests WHERE id=?', (data.get('reference'),)).fetchone()
            if payout:
                reconcile_payout(payout)
        elif event in {'charge.completed', 'charge.failed'}:
            candidate = db().execute('SELECT * FROM guest_orders WHERE ref=?', (data.get('tx_ref'),)).fetchone()
            if not candidate or (candidate['status'] == 'confirmed' and candidate['provider_id'] == str(data.get('id'))):
                return '', 204
            verified = provider().transaction(data.get('id'))
            if not isinstance(verified, dict):
                raise ProviderError('Payment verification did not return a transaction.')
            with write():
                order = order_for(verified.get('tx_ref'))
                if (order['ref'] != candidate['ref'] or order['mode'] != pilot_mode() or
                        str(verified.get('id')) != str(data.get('id')) or verified.get('currency') != 'NGN' or
                        provider_money(verified.get('amount')) != order['amount']):
                    abort(422)
                if verified.get('status') == 'successful':
                    net = provider_money(verified.get('amount_settled'))
                    fees = order['amount'] - net if net is not None and net <= order['amount'] else None
                    credit_payment(order, str(verified['id']), str(verified.get('payment_type') or 'Flutterwave'), fees, net)
                elif verified.get('status') == 'failed' and order['status'] != 'confirmed':
                    db().execute("UPDATE guest_orders SET status='failed' WHERE ref=?", (order['ref'],))
                    audit('payment_failed', order['ref'])
    except ProviderError:
        return '', 503
    return '', 204


@campus.route('/report-problem/<int:vendor>', methods=['GET', 'POST'])
def complain(vendor):
    shop = verified_vendor(vendor)
    if not shop:
        abort(404)
    ref = request.values.get('ref', '')
    if ref and not db().execute('SELECT ref FROM guest_orders WHERE ref=? AND vendor=?', (ref, vendor)).fetchone():
        abort(404)
    if request.method == 'POST':
        try:
            if request.form.get('kind') not in ISSUES or request.form.get('website'):
                abort(400)
            description = message(request.form.get('description'), 1200)
            case = identifier('CASE-')
            with write():
                db().execute("""INSERT INTO compliance_cases(id,vendor,ref,kind,description,created_at,status)
                                VALUES (?,?,?,?,?,?,'open')""",
                             (case, vendor, ref or None, request.form['kind'], description, now().isoformat()))
                audit('case_opened', case)
            return render_template('pilot_complaint.html', shop=shop, case=case)
        except ValueError as error:
            flash(str(error), 'error')
    return render_template('pilot_complaint.html', shop=shop, ref=ref, kinds=ISSUES)


@campus.route('/vendors/apply', methods=['GET', 'POST'])
def apply():
    if request.method == 'POST':
        from werkzeug.security import generate_password_hash
        from sqlite3 import IntegrityError
        from psycopg import IntegrityError as PgIntegrityError
        try:
            name = message(request.form.get('name'), 100)
            email = message(request.form.get('email'), 254).lower()
            password = request.form.get('password', '')
            local, sep, domain = email.rpartition('@')
            if not sep or not local or not domain or '@' in local or any(char.isspace() for char in email):
                raise ValueError('Enter a valid email address.')
            if not 12 <= len(password) <= 128:
                raise ValueError('Use a password of at least 12 characters.')
            bank, encoded = ('000', 'sandbox:0000000000') if pilot_mode() == 'sandbox' else ('', '')
            password_hash = generate_password_hash(password)
            with write():
                if db().execute('SELECT 1 FROM accounts WHERE email=?', (email,)).fetchone():
                    raise ValueError('That email is already registered. Sign in or use a different address.')
                vendor = db().execute('SELECT COALESCE(MAX(id),0)+1 AS id FROM vendors').fetchone()['id']
                db().execute('INSERT INTO vendors VALUES (?,?,?)', (vendor, name, ''))
                db().execute("""INSERT INTO accounts(email,name,role,vendor,password_hash)
                                VALUES (?,?,'vendor',?,?)""", (email, name, vendor, password_hash))
                db().execute("""INSERT INTO pilot_vendors
                    (vendor,location,contact,representative,hours,bank_code,bank_account,accepted_at,status)
                    VALUES (?,?,?,?,?,?,?,?,'draft')""",
                    (vendor, '', '', name, '', bank, encoded, now().isoformat()))
                account = db().execute('SELECT * FROM accounts WHERE email=?', (email,)).fetchone()
                g.account = account
                audit('vendor_application', vendor, 'Account created; selling request not yet submitted')
            response = core().start_account_session(account)
            flash('Account created. You’re signed in.')
            return response
        except (ValueError, IntegrityError, PgIntegrityError) as error:
            flash(str(error) if isinstance(error, ValueError) else 'The application could not be saved.', 'error')
    return render_template('pilot_apply.html')


def update_stand(vendor, current):
    if not current or current['status'] == 'archived':
        raise ValueError('Create a vendor account to add stand details.')
    name = message(request.form.get('name'), 100, required=False) or g.account['name']
    category = message(request.form.get('category'), 60, required=False)
    location = message(request.form.get('location'), 150, required=False)
    hours = message(request.form.get('hours'), 80, required=False)
    contact = message(request.form.get('contact'), 120, required=False)
    bank = request.form.get('bank_code', '').strip()
    number = request.form.get('bank_account', '').strip()
    if (bank or number) and pilot_mode() != 'sandbox':
        if not (bank.isascii() and bank.isdigit() and len(bank) <= 6 and
                number.isascii() and number.isdigit() and len(number) == 10):
            raise ValueError('Enter both a numeric bank code and a 10-digit account number.')
        state = 'pending' if current['status'] in {'approved', 'rejected'} else current['status']
        db().execute("""UPDATE pilot_vendors SET bank_code=?,bank_account=?,bank_verified=0,status=? WHERE vendor=?""",
                     (bank, encrypted_account(number), state, vendor))
    db().execute('UPDATE vendors SET name=?,category=? WHERE id=?', (name, category, vendor))
    db().execute('UPDATE pilot_vendors SET location=?,hours=?,contact=? WHERE vendor=?',
                 (location, hours, contact, vendor))
    audit('vendor_profile_updated', vendor)


@campus.route('/vendor/workspace', methods=['GET', 'POST'])
@require_role('vendor')
def vendor_portal():
    vendor = g.account['vendor']
    alerts_since = now().isoformat()
    view = workspace_view(VENDOR_VIEWS)
    profile = db().execute("""SELECT p.*,v.name,v.category FROM vendors v LEFT JOIN pilot_vendors p
                              ON p.vendor=v.id WHERE v.id=?""", (vendor,)).fetchone()
    if not profile:
        abort(404)
    if request.method == 'POST':
        operation = request.form.get('operation')
        try:
            with write():
                current = db().execute('SELECT * FROM pilot_vendors WHERE vendor=?', (vendor,)).fetchone()
                if operation == 'profile':
                    update_stand(vendor, current)
                elif operation == 'request_selling':
                    note = message(request.form.get('note'), 250, required=False)
                    requested = db().execute("""UPDATE pilot_vendors SET status='pending',reason=?
                        WHERE vendor=? AND status IN ('draft','rejected')""", (note, vendor))
                    if not requested.rowcount:
                        raise ValueError('A new selling request is unavailable for this stand.')
                    audit('selling_requested', vendor, note)
                elif operation == 'withdraw':
                    when = now()
                    if when.weekday() != 4:
                        raise ValueError('Withdrawal requests open on Fridays, West Africa Time.')
                    if not current or current['status'] != 'approved' or not current['bank_verified']:
                        raise ValueError('The school must approve your vendor profile and beneficiary first.')
                    if vendor_hold(vendor):
                        raise ValueError('An active settlement hold must be resolved before requesting a payout.')
                    requested = amount(request.form.get('amount'))
                    if request.form.get('bank_confirm') != account_number(current['bank_account'])[-4:]:
                        raise ValueError('Confirm the last four digits of the registered account.')
                    counter, legacy = wallet_parts(vendor, when.isoformat())
                    if requested > counter + legacy:
                        raise ValueError('The requested amount exceeds eligible earnings.')
                    rate = withdrawal_rate(vendor, week_monday(when.date()))
                    counter_used, deduction, net = payout_split(requested, legacy, rate)
                    if not net:
                        raise ValueError('The commission leaves no amount to pay. Contact the school.')
                    ref = identifier('PAY-')
                    db().execute("""INSERT INTO payout_requests
                        (id,vendor,amount,bank_code,bank_account,status,requested_at,requested_by)
                        VALUES (?,?,?,?,?,'requested',?,?)""",
                        (ref, vendor, net, current['bank_code'], current['bank_account'], when.isoformat(), g.account['id']))
                    db().execute('INSERT INTO payout_deductions VALUES (?,?,?,?,?)', (ref, requested, counter_used, deduction, rate))
                    audit('payout_requested', ref, f'Gross {requested}; school {deduction}; net {net}; rate {rate} bp')
                elif operation == 'respond':
                    case = request.form.get('id')
                    response = message(request.form.get('response'), 1200)
                    result = db().execute("""UPDATE compliance_cases SET response=?,status='responded'
                        WHERE id=? AND vendor=? AND status='open'""", (response, case, vendor))
                    if not result.rowcount:
                        abort(404)
                    audit('vendor_response', case)
                elif operation == 'appeal':
                    action = request.form.get('id')
                    appeal = message(request.form.get('response'), 1200)
                    updated = db().execute("""UPDATE vendor_actions SET appeal=?,status='appealed'
                        WHERE id=? AND vendor=? AND status='active'""", (appeal, action, vendor))
                    if not updated.rowcount:
                        abort(404)
                    audit('vendor_appeal', action)
                else:
                    abort(400)
            feedback = {'profile': 'Stand details saved.',
                        'request_selling': 'Selling request sent. Your payment QR will unlock after school approval.'}
            flash(feedback.get(operation, 'Submitted to the school.'))
        except (ValueError, ProviderError) as error:
            flash(str(error), 'error')
        destination = {'request_selling': 'overview', 'profile': 'profile', 'withdraw': 'payouts', 'respond': 'cases', 'appeal': 'cases'}
        return redirect(url_for('campus.vendor_portal', view=destination.get(operation, view)))
    offer = session.pop('offer_selling_request', False) if view == 'overview' else False
    return render_template('pilot_vendor.html', profile=profile, sandbox=pilot_mode() == 'sandbox',
        open_selling_request=offer and profile['status'] == 'draft',
        payment_alerts_since=alerts_since,
        workspace='vendor', workspace_endpoint='campus.vendor_portal', views=VENDOR_VIEWS, view=view,
        sales=db().execute("""SELECT o.ref,o.item_name,o.quantity,a.*,s.payer_name
                            FROM payment_allocations a JOIN guest_orders o ON o.ref=a.ref
                            LEFT JOIN sandbox_transfers s ON s.ref=a.ref
                            WHERE a.vendor=? AND o.mode=? ORDER BY earned_at DESC LIMIT 40""", (vendor, pilot_mode())).fetchall(),
        payouts=db().execute('''SELECT p.*,d.gross,d.school_share,d.rate FROM payout_requests p
                            LEFT JOIN payout_deductions d ON d.payout=p.id WHERE p.vendor=? ORDER BY p.requested_at DESC''',
                            (vendor,)).fetchall(),
        rate=withdrawal_rate(vendor, week_monday(now().date())),
        cases=db().execute('SELECT * FROM compliance_cases WHERE vendor=? ORDER BY created_at DESC', (vendor,)).fetchall(),
        actions=db().execute('SELECT * FROM vendor_actions WHERE vendor=? ORDER BY created_at DESC', (vendor,)).fetchall(),
        eligible=max(0, settled_balance(vendor, now().isoformat())),
        last4=account_number(profile['bank_account'])[-4:] if profile['bank_account'] else '',
        friday=now().weekday() == 4)


def vendor_hold(vendor):
    return db().execute("""SELECT 1 FROM vendor_actions WHERE vendor=? AND kind IN ('hold','suspend')
                           AND status IN ('active','appealed','upheld')""", (vendor,)).fetchone()


def confirm_payout_balance(payout):
    if settled_balance(payout['vendor'], now().isoformat()) < 0:
        raise ValueError('Outstanding adjustments exceed the available balance. Review the payout and reconcile first.')


def payout_review(ref, decision, reason):
    member = scope('super', 'bursar', 'approver')
    payout = db().execute('SELECT * FROM payout_requests WHERE id=?', (ref,)).fetchone()
    if not payout or payout['status'] not in {'requested', 'hold', 'second approval'}:
        raise ValueError('This request has already been reviewed or is in progress.')
    if member['payout_limit'] is not None and payout['amount'] > member['payout_limit']:
        raise ValueError('This amount exceeds your assigned approval limit.')
    actor = g.account['id']
    if decision in {'reject', 'hold'}:
        db().execute('UPDATE payout_requests SET status=?,reason=?,reviewer=?,second_reviewer=NULL,reviewed_at=? WHERE id=?',
                     ('rejected' if decision == 'reject' else 'hold', reason, actor, now().isoformat(), ref))
    elif decision == 'approve':
        confirm_payout_balance(payout)
        if vendor_hold(payout['vendor']):
            raise ValueError('Resolve the vendor’s compliance hold before approving payment.')
        if payout['status'] == 'second approval':
            if payout['reviewer'] == actor or member['role'] not in {'super', 'approver'}:
                raise ValueError('A different authorised approver must complete the second approval.')
            db().execute("""UPDATE payout_requests SET status='approved',second_reviewer=?,reason=?,reviewed_at=?
                            WHERE id=?""", (actor, reason, now().isoformat(), ref))
        else:
            limit = int(os.getenv('CAMPUS_DUAL_APPROVAL_KOBO', '5000000'))
            state = 'second approval' if payout['amount'] >= limit else 'approved'
            db().execute('UPDATE payout_requests SET status=?,reviewer=?,reason=?,reviewed_at=? WHERE id=?',
                         (state, actor, reason, now().isoformat(), ref))
    else:
        abort(400)
    audit('payout_' + decision, ref, reason)


def reconcile_payout(payout):
    transfers = provider().transfers(payout['id'])
    if not isinstance(transfers, list):
        raise ProviderError('Transfer query returned an unexpected response.')
    matches = [row for row in transfers if row.get('reference') == payout['id']]
    if len(matches) != 1:
        raise ProviderError('The provider has not returned one matching transfer yet.')
    record = matches[0]
    if (record.get('currency') != 'NGN' or provider_money(record.get('amount')) != payout['amount'] or
            str(record.get('account_number')) != account_number(payout['bank_account']) or
            not str(record.get('id', '')).isdigit()):
        raise ProviderError('Provider transfer amount, bank account or identity does not match.')
    status = str(record.get('status') or '').upper()
    state = ('paid' if status == 'SUCCESSFUL' else
             'failed' if status in {'FAILED', 'REVERSED'} else 'processing')
    with write():
        current = db().execute('SELECT * FROM payout_requests WHERE id=?', (payout['id'],)).fetchone()
        if current['status'] not in {'submitting', 'processing', 'paid'}:
            return
        if current['provider_id'] and current['provider_id'] != str(record['id']):
            raise ProviderError('Provider transfer identity changed.')
        if current['status'] == 'paid' and status != 'REVERSED':
            return
        db().execute("""UPDATE payout_requests SET status=?,provider_id=?,provider_fee=?,completed_at=? WHERE id=?""",
                     (state, str(record['id']), provider_money(record.get('fee')),
                      now().isoformat() if state in {'failed', 'paid'} else None, payout['id']))
        audit('payout_provider_status', payout['id'], state)


def send_payout(ref):
    scope('super', 'bursar')
    if now().weekday() != 4:
        raise ValueError('Withdrawals can only be paid on Friday, West Africa Time.')
    with write():
        payout = db().execute('SELECT * FROM payout_requests WHERE id=?', (ref,)).fetchone()
        if not payout or payout['status'] != 'approved':
            raise ValueError('This payout is already in progress or has no approval.')
        confirm_payout_balance(payout)
        if vendor_hold(payout['vendor']):
            raise ValueError('Resolve the vendor hold before initiating the payout.')
        if pilot_mode() == 'sandbox':
            db().execute("UPDATE payout_requests SET status='paid',provider_id=?,provider_fee=0,completed_at=? WHERE id=?",
                         ('sandbox:' + ref, now().isoformat(), ref))
            audit('payout_sandbox_completed', ref)
            return
        if os.getenv('FLUTTERWAVE_ENABLE_PAYOUTS') != '1':
            raise ValueError('School-controlled transfers are not enabled.')
        api = provider()
        beneficiary = account_number(payout['bank_account'])
        available = api.balance()
        funds = provider_money(available.get('available_balance')) if isinstance(available, dict) else None
        if funds is None or funds < payout['amount']:
            raise ProviderError('Provider funds could not cover this transfer. Reconcile the school balance first.')
        db().execute("UPDATE payout_requests SET status='submitting' WHERE id=?", (ref,))
        audit('payout_initiation_reserved', ref)
    result = api.initiate_payout(payout, beneficiary, origin() + url_for('campus.webhook'))
    if not isinstance(result, dict) or result.get('reference') != ref or not str(result.get('id', '')).isdigit():
        raise ProviderError('The transfer requires provider reconciliation before further action.')
    with write():
        db().execute("""UPDATE payout_requests SET status='processing',provider_id=?
                        WHERE id=? AND status='submitting'""", (str(result['id']), ref))
        audit('payout_sent', ref, str(result['id']))


def vendor_review(vendor, decision, reason):
    scope('super')
    row = db().execute('SELECT * FROM pilot_vendors WHERE vendor=?', (vendor,)).fetchone()
    if not row or row['status'] not in {'pending', 'rejected'}:
        raise ValueError('This vendor application has already been resolved.')
    if decision == 'approve':
        if pilot_mode() != 'sandbox':
            if not row['bank_code'] or not row['bank_account']:
                raise ValueError('The vendor needs to add a beneficiary before live payment approval.')
            result = provider().beneficiary(row['bank_code'], account_number(row['bank_account']))
            if not isinstance(result, dict) or result.get('account_number') != account_number(row['bank_account']) or not result.get('account_name'):
                raise ProviderError('The beneficiary could not be verified.')
        state, verified = 'approved', 1
    elif decision == 'reject':
        state, verified = 'rejected', 0
    else:
        abort(400)
    db().execute('UPDATE pilot_vendors SET status=?,reason=?,bank_verified=? WHERE vendor=?',
                 (state, reason, verified, vendor))
    audit('vendor_' + state, vendor, reason)


def case_review(ref, operation, reason):
    scope('super', 'approver')
    case = db().execute('SELECT * FROM compliance_cases WHERE id=?', (ref,)).fetchone()
    if not case or case['status'] == 'closed':
        raise ValueError('The complaint has already been resolved.')
    if operation == 'case_decide':
        db().execute("UPDATE compliance_cases SET status='closed',decision=?,decided_at=? WHERE id=?",
                     (reason, now().isoformat(), ref))
        audit('case_decided', ref, reason)
        return
    if not case['response']:
        raise ValueError('Record the vendor’s response before imposing an enforcement action.')
    kind = request.form.get('kind')
    if kind not in {'warning', 'hold', 'suspend', 'retraining'}:
        abort(400)
    action = identifier('ACT-')
    db().execute("""INSERT INTO vendor_actions
        (id,vendor,case_id,kind,rule,evidence,reason,actor,created_at,status)
        VALUES (?,?,?,?,?,?,?,?,?,'active')""",
        (action, case['vendor'], ref, kind, message(request.form.get('rule'), 300),
         message(request.form.get('evidence'), 500), reason, g.account['id'], now().isoformat()))
    if kind == 'suspend':
        db().execute("UPDATE pilot_vendors SET status='suspended',reason=? WHERE vendor=?", (reason, case['vendor']))
    db().execute("UPDATE compliance_cases SET status='closed',decision=?,decided_at=? WHERE id=?",
                 (reason, now().isoformat(), ref))
    audit('compliance_action', action, kind + ': ' + reason)


def review_action(ref, decision, reason):
    scope('super', 'approver')
    row = db().execute("SELECT * FROM vendor_actions WHERE id=? AND status IN ('active','appealed','upheld')", (ref,)).fetchone()
    if not row or row['actor'] == g.account['id']:
        raise ValueError('A different school reviewer is required to resolve this action.')
    if decision not in {'lift', 'uphold'}:
        abort(400)
    db().execute('UPDATE vendor_actions SET status=?,review_reason=? WHERE id=?',
                 ('lifted' if decision == 'lift' else 'upheld', reason, ref))
    if decision == 'lift' and row['kind'] == 'suspend' and not db().execute(
        "SELECT 1 FROM vendor_actions WHERE vendor=? AND kind='suspend' AND status IN ('active','appealed','upheld')",
        (row['vendor'],),
    ).fetchone():
        db().execute("UPDATE pilot_vendors SET status='approved',reason=? WHERE vendor=? AND status='suspended'", (reason, row['vendor']))
    audit('compliance_review', ref, reason)


def adjust(ref, reason):
    scope('super', 'bursar')
    if pilot_mode() != 'sandbox':
        raise ValueError('Live refunds and chargebacks require confirmed provider evidence and school reconciliation.')
    sale = db().execute('SELECT * FROM payment_allocations WHERE ref=?', (ref,)).fetchone()
    value = amount(request.form.get('amount'))
    kind = request.form.get('kind')
    evidence = message(request.form.get('evidence'), 300)
    if not sale or kind not in {'refund', 'reversal', 'chargeback'}:
        raise ValueError('A verified payment and adjustment type are required.')
    prior = db().execute("""SELECT COALESCE(SUM(amount),0) AS gross,COALESCE(SUM(school_share),0) AS school
                            FROM payment_adjustments WHERE ref=?""", (ref,)).fetchone()
    if value + prior['gross'] > sale['gross']:
        raise ValueError('The adjustment exceeds the original payment.')
    order = order_for(ref)
    school_total = core().split(value + prior['gross'], 1500)[0] if order['item'] else 0
    school = school_total - prior['school']
    db().execute('INSERT INTO payment_adjustments VALUES (?,?,?,?,?,?,?,?,?,?)',
                 (identifier('ADJ-'), ref, kind, value, value-school, school, reason, evidence, g.account['id'], now().isoformat()))
    audit('payment_' + kind, ref, reason)


def insights():
    start = request.args.get('start', '')
    end = request.args.get('end', '')
    selected = request.args.get('vendor', type=int)
    category = request.args.get('category', '')
    for date in (start, end):
        if date:
            try:
                core().day(date)
            except ValueError:
                abort(400)
    sales = db().execute("""SELECT a.*,o.item_name,o.method,o.quantity,o.unit_price,v.name,v.category FROM payment_allocations a
        JOIN guest_orders o ON a.ref=o.ref JOIN vendors v ON a.vendor=v.id
        WHERE o.mode=? ORDER BY a.earned_at DESC""", (pilot_mode(),)).fetchall()
    sales = [x for x in sales if (not selected or x['vendor'] == selected) and (not category or x['category'] == category)
             and (not start or x['earned_at'][:10] >= start) and (not end or x['earned_at'][:10] <= end)]
    buckets, products, methods = defaultdict(int), defaultdict(int), defaultdict(int)
    grouping = request.args.get('group', 'day')
    for sale in sales:
        date = core().day(sale['earned_at'][:10])
        if grouping == 'week':
            date = (date - timedelta(days=date.weekday())).isoformat()
        else:
            date = date.isoformat()[:7] if grouping == 'month' else date.isoformat()
        buckets[date] += sale['gross']
        products[sale['item_name']] += sale['quantity']
        methods[sale['method']] += 1
    totals = {key: sum(sale[key] or 0 for sale in sales) for key in ('gross','vendor_share','school_share','fees','provider_net')}
    totals['unreconciled'] = sum(sale['provider_net'] is None for sale in sales)
    return sales, sorted(buckets.items(), reverse=True), sorted(products.items(), key=lambda x: -x[1]), sorted(methods.items()), totals


def reconcile_collection(ref):
    order = order_for(ref)
    if order['status'] != 'confirmed' or order['mode'] != pilot_mode() or order['mode'] == 'sandbox':
        raise ValueError('Choose a confirmed Flutterwave payment.')
    verified = provider().transaction(order['provider_id'])
    if not isinstance(verified, dict) or (
        verified.get('tx_ref') != ref or str(verified.get('id')) != order['provider_id']
        or verified.get('status') != 'successful' or verified.get('currency') != 'NGN'
        or provider_money(verified.get('amount')) != order['amount']
    ):
        raise ProviderError('The provider transaction does not match the recorded payment.')
    net = provider_money(verified.get('amount_settled'))
    if net is None or net > order['amount']:
        raise ProviderError('The provider has not confirmed a usable net settlement amount.')
    with write():
        db().execute('UPDATE payment_allocations SET fees=?,provider_net=? WHERE ref=?',
                     (order['amount']-net, net, ref))
        audit('collection_reconciled', ref, f'Provider net {net} kobo')


def activity_indicators(vendors):
    window = now() - timedelta(days=7)
    earlier = window - timedelta(days=7)
    counts = db().execute("""SELECT a.vendor, a.earned_at FROM payment_allocations a
        JOIN guest_orders o ON a.ref=o.ref WHERE o.mode=? AND a.earned_at>=?""",
        (pilot_mode(), earlier.isoformat())).fetchall()
    current, previous = defaultdict(int), defaultdict(int)
    for sale in counts:
        (current if sale['earned_at'] >= window.isoformat() else previous)[sale['vendor']] += 1
    return [(v['name'], current[v['id']], previous[v['id']]) for v in vendors
            if v['status'] == 'approved' and previous[v['id']] and current[v['id']] * 2 < previous[v['id']]]



def proposed_subscription(earnings):
    if earnings <= 0:
        return 0
    if earnings <= 30_000_000:
        return 1_000_000
    if earnings <= 75_000_000:
        return 1_250_000
    return 1_500_000 if earnings <= 150_000_000 else 2_000_000


def weekly_balances(vendors):
    today = now()
    selected = request.args.get('week')
    try:
        date = core().day(selected) if selected else today.date()
    except ValueError:
        abort(400, 'Choose a valid date for the week.')
    monday = week_monday(date)
    end = monday + timedelta(days=7)
    start_key, end_key = monday.isoformat(), end.isoformat()
    sales = db().execute("""
        SELECT a.vendor,COUNT(*) AS count,SUM(a.gross) AS gross FROM payment_allocations a
        JOIN guest_orders o ON o.ref=a.ref
        WHERE a.earned_at>=? AND a.earned_at<? AND o.mode=? GROUP BY a.vendor
        """, (start_key, end_key, pilot_mode())).fetchall()
    refunds = db().execute("""
        SELECT o.vendor,SUM(x.amount) AS refunded FROM payment_adjustments x
        JOIN guest_orders o ON o.ref=x.ref
        WHERE x.created_at>=? AND x.created_at<? AND o.mode=? GROUP BY o.vendor
        """, (start_key, end_key, pilot_mode())).fetchall()
    deductions = db().execute("""
        SELECT p.vendor,SUM(d.school_share) AS commission FROM payout_deductions d
        JOIN payout_requests p ON p.id=d.payout
        WHERE p.completed_at>=? AND p.completed_at<? AND p.status='paid' GROUP BY p.vendor
        """, (start_key, end_key)).fetchall()
    rates = {row['vendor']: row['rate'] for row in db().execute(
        'SELECT vendor,rate FROM vendor_weekly_rates WHERE week_start=?', (start_key,))}
    collected = {row['vendor']: row for row in sales}
    reversed_amount = {row['vendor']: int(row['refunded']) for row in refunds}
    retained = {row['vendor']: int(row['commission']) for row in deductions}
    return {'start': monday, 'end': end-timedelta(days=1), 'previous': monday-timedelta(days=7), 'next': end,
            'rows': [(vendor, int(collected[vendor['id']]['gross']) if vendor['id'] in collected else 0,
                      collected[vendor['id']]['count'] if vendor['id'] in collected else 0,
                      reversed_amount.get(vendor['id'], 0), retained.get(vendor['id'], 0),
                      max(0, settled_balance(vendor['id'], today.isoformat())), rates.get(vendor['id'])) for vendor in vendors]}


@campus.get('/school/weekly.csv')
@require_role('admin')
def weekly_export():
    scope('super', 'bursar', 'approver')
    vendors = db().execute("""SELECT v.id,v.name,p.status FROM vendors v
                            JOIN pilot_vendors p ON p.vendor=v.id WHERE p.status NOT IN ('archived','draft') ORDER BY v.name""").fetchall()
    week = weekly_balances(vendors)
    stream = io.StringIO()
    rows = csv.writer(stream)
    rows.writerow(['Week beginning (WAT)', 'Vendor', 'Status', 'Payments', 'Weekly gross NGN',
                   'Refunds NGN', 'School deductions paid NGN', 'Available wallet now NGN', 'Weekly withdrawal rate'])
    from flutterwave import naira
    for vendor, gross, count, refunds, deductions, wallet, rate in week['rows']:
        rows.writerow([week['start'].isoformat(), spreadsheet_text(vendor['name']), vendor['status'],
                       count, naira(gross), naira(refunds), naira(deductions), naira(wallet), core().percent(rate or 0)])
    return Response(stream.getvalue(), mimetype='text/csv',
                    headers={'Content-Disposition': f"attachment; filename=weekly-balances-{week['start']}.csv"})


@campus.route('/school', methods=['GET', 'POST'])
@require_role('admin')
def school():
    member = scope('super', 'bursar', 'approver')
    view = workspace_view(SCHOOL_VIEWS)
    if request.method == 'POST':
        operation = request.form.get('operation')
        ref, decision = request.form.get('id', ''), request.form.get('decision')
        try:
            if operation == 'send':
                send_payout(ref)
            elif operation == 'reconcile_collection':
                scope('super', 'bursar')
                reconcile_collection(ref)
            elif operation == 'reconcile':
                scope('super', 'bursar')
                row = db().execute('SELECT * FROM payout_requests WHERE id=?', (ref,)).fetchone()
                if not row or row['status'] not in {'submitting','processing','paid'} or pilot_mode() == 'sandbox':
                    raise ValueError('This payout has no provider transfer to reconcile.')
                reconcile_payout(row)
            else:
                reason = message(request.form.get('reason'), 500)
                with write():
                    if operation == 'vendor':
                        vendor_review(request.form.get('id', type=int), decision, reason)
                    elif operation == 'commission':
                        scope('super')
                        vendor_id = request.form.get('id', type=int)
                        if not verified_vendor(vendor_id):
                            raise ValueError('Choose an approved vendor.')
                        date = week_monday(core().day(request.form.get('week', '')))
                        value = core().amount_in_minor_units(request.form.get('rate', ''), 10000)
                        previous = withdrawal_rate(vendor_id, date)
                        db().execute("""INSERT INTO vendor_weekly_rates VALUES (?,?,?)
                            ON CONFLICT (vendor,week_start) DO UPDATE SET rate=excluded.rate""",
                            (vendor_id, date.isoformat(), value))
                        audit('withdrawal_commission_updated', vendor_id,
                              f'Week {date.isoformat()} · {previous} → {value} basis points · {reason}')
                    elif operation == 'payout':
                        payout_review(ref, decision, reason)
                    elif operation in {'case_decide', 'case_action'}:
                        case_review(ref, operation, reason)
                    elif operation == 'appeal':
                        review_action(ref, decision, reason)
                    elif operation == 'adjust':
                        adjust(ref, reason)
                    else:
                        abort(400)
            flash('Decision recorded.')
        except (ValueError, ProviderError) as error:
            flash(str(error), 'error')
        destination = {'vendor': 'vendors', 'commission': 'weekly', 'payout': 'payouts', 'send': 'payouts',
                       'reconcile': 'payouts', 'reconcile_collection': 'collections', 'case_decide': 'compliance',
                       'case_action': 'compliance', 'appeal': 'compliance', 'adjust': 'reports'}
        return redirect(url_for('campus.school', view=destination.get(operation, view),
                                week=request.form.get('week') if operation == 'commission' else None))
    sales, days, products, methods, totals = insights()
    vendors = db().execute("""SELECT v.id,v.name,v.category,p.status,p.location,p.hours,p.contact,p.representative,p.bank_code,p.accepted_at,p.reason
                            FROM pilot_vendors p JOIN vendors v ON p.vendor=v.id WHERE p.status NOT IN ('archived','draft') ORDER BY v.name""").fetchall()
    stats = db().execute('SELECT status,COUNT(*) AS count FROM guest_orders WHERE mode=? GROUP BY status', (pilot_mode(),)).fetchall()
    monthly = db().execute("""SELECT a.vendor,SUM(a.vendor_share) AS earnings FROM payment_allocations a
        JOIN guest_orders o ON o.ref=a.ref WHERE SUBSTR(a.earned_at,1,7)=? AND o.mode=? GROUP BY a.vendor""",
        (now().strftime('%Y-%m'), pilot_mode())).fetchall()
    monthly = {row['vendor']: row['earnings'] for row in monthly}
    return render_template('pilot_school.html', sales=sales[:100], days=days, products=products, methods=methods,
        workspace='school', workspace_endpoint='campus.school', views=SCHOOL_VIEWS, view=view,
        weekly=weekly_balances(vendors) if view == 'weekly' else None,
        friday=now().weekday() == 4,
        totals=totals, vendors=vendors, stats=stats, member=member, indicators=activity_indicators(vendors), sandbox=pilot_mode() == 'sandbox',
        subscriptions=[(v, monthly.get(v['id'], 0), proposed_subscription(monthly.get(v['id'], 0))) for v in vendors],
        payouts=db().execute("""SELECT p.id,p.amount,p.status,p.reason,p.provider_id,p.provider_fee,p.requested_at,
                                p.reviewer,p.second_reviewer,v.name,d.gross,d.school_share,d.rate
                                FROM payout_requests p JOIN vendors v ON v.id=p.vendor
                                LEFT JOIN payout_deductions d ON d.payout=p.id ORDER BY requested_at DESC""").fetchall(),
        cases=db().execute("""SELECT c.*,v.name FROM compliance_cases c JOIN vendors v ON v.id=c.vendor
                              ORDER BY created_at DESC""").fetchall(),
        actions=db().execute("""SELECT a.*,v.name FROM vendor_actions a JOIN vendors v ON v.id=a.vendor
                                ORDER BY created_at DESC""").fetchall(),
        adjustments=db().execute('SELECT * FROM payment_adjustments ORDER BY created_at DESC LIMIT 100').fetchall(),
        events=db().execute('SELECT * FROM pilot_audit ORDER BY happened_at DESC LIMIT 100').fetchall())


def spreadsheet_text(value):
    text = str(value)
    return "'" + text if text.startswith(('=', '+', '-', '@', '\t', '\r')) else text


@campus.get('/school/export/<format>')
@require_role('admin')
def export(format):
    scope('super', 'bursar', 'approver')
    sales, _, _, _, _ = insights()
    rows = [['Reference', 'Vendor', 'Item', 'Gross NGN', 'Vendor NGN', 'School NGN', 'Fee NGN', 'Provider net NGN', 'Confirmed WAT']]
    from flutterwave import naira
    for sale in sales:
        rows.append([sale['ref'], spreadsheet_text(sale['name']), spreadsheet_text(sale['item_name']),
                     naira(sale['gross']), naira(sale['vendor_share']), naira(sale['school_share']),
                     naira(sale['fees']) if sale['fees'] is not None else '',
                     naira(sale['provider_net']) if sale['provider_net'] is not None else '', sale['earned_at'][:16]])
    output = io.BytesIO()
    if format == 'csv':
        stream = io.StringIO()
        csv.writer(stream).writerows(rows)
        payload, content = stream.getvalue(), 'text/csv'
    elif format == 'xlsx':
        from openpyxl import Workbook
        workbook = Workbook()
        workbook.active.title = 'Payment reconciliation'
        for row in rows:
            workbook.active.append(row)
        workbook.save(output)
        payload, content = output.getvalue(), 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    elif format == 'pdf':
        pdf_rows = [[cell[:30] for cell in row] for row in rows]
        SimpleDocTemplate(output, pagesize=landscape(A4)).build([Table(pdf_rows, repeatRows=1,
            style=[('FONTSIZE',(0,0),(-1,-1),7),('BOTTOMPADDING',(0,0),(-1,-1),7)])])
        payload, content = output.getvalue(), 'application/pdf'
    else:
        abort(404)
    return Response(payload, mimetype=content,
                    headers={'Content-Disposition': f'attachment; filename=quadtally-reconciliation.{format}'})


@campus.get('/vendor/sales-status')
@require_role('vendor')
def vendor_status():
    after = request.args.get('after', '')
    ref = request.args.get('ref', '')
    try:
        since = datetime.fromisoformat(after)
        if since.tzinfo is None or len(ref) > 40:
            raise ValueError
        after = since.astimezone(core().LAGOS).isoformat()
    except (ValueError, OverflowError):
        abort(400, 'A valid vendor payment cursor is required.')
    sales = db().execute("""
        SELECT a.ref,a.gross,a.earned_at,s.payer_name FROM payment_allocations a
        JOIN guest_orders o ON o.ref=a.ref LEFT JOIN sandbox_transfers s ON s.ref=a.ref
        WHERE a.vendor=? AND o.mode=? AND (a.earned_at>? OR (a.earned_at=? AND a.ref>?))
        ORDER BY a.earned_at,a.ref LIMIT 20
        """, (g.account['vendor'], pilot_mode(), after, after, ref)).fetchall()
    return {
        'payments': [{'reference': sale['ref'], 'amount': core().money(sale['gross']),
                      'payer': sale['payer_name'], 'confirmed_at': sale['earned_at']} for sale in sales]
    }, 200, {'Cache-Control': 'no-store'}
