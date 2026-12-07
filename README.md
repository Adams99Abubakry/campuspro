# QuadTally

QuadTally is a QR-enabled campus checkout and institutional operations pilot. Guests can buy approved items without an account or stored-value wallet. The vendor and school workspaces manage onboarding, catalogue pricing, verified sales, complaints, Friday withdrawals and reconciliation.

## Local sandbox

```sh
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export CAMPUSPRO_DEMO_PASSWORD='choose-a-private-local-pilot-password'
flask --app app demo-accounts
gunicorn --bind 127.0.0.1:3000 app:app
```

Open http://127.0.0.1:3000. The shared pilot accounts are provisioned without example transactions or catalogue items. Sign in with assigned credentials. In the school workspace, approve a pilot vendor. In the vendor workspace, submit an item and price, then approve it from the school workspace. The vendor QR opens the resulting public catalogue.

Payments and payouts in the default sandbox are simulated. Use fictitious business data and the sandbox beneficiary, as instructed on the form. The app preserves previous account receipts separately from the new guest checkout ledger.

## Merchant integration

Application configuration belongs in server-side secrets. Keep a separate sandbox and institution-owned live database. Review the institution’s merchant, payout, fee and retention policies before live collection.

| Variable | Purpose |
| --- | --- |
| `CAMPUS_PAYMENT_MODE` | `sandbox` for simulated funds, `flutterwave-test` for approved Flutterwave test credentials, or `flutterwave` for live collection. |
| `DATABASE_URL` | Institution-managed PostgreSQL. Required for live mode. Vercel's private Blob snapshot fallback is limited to the sandbox. |
| `CAMPUSPRO_SECRET` | Stable, random session signing secret. |
| `CAMPUSPRO_DEMO` | Enables shared sandbox accounts only. Unset in production live mode. |
| `CAMPUSPRO_DEMO_PASSWORD` | Private pilot access password; a change refreshes the hosted sandbox credentials. |
| `CAMPUS_PUBLIC_ORIGIN` | Institution-controlled HTTPS site origin for payment, return and webhook links. |
| `CAMPUS_BANK_ENCRYPTION_KEY` | Fernet key to protect stored beneficiary accounts and school TOTP enrollment. |
| `FLUTTERWAVE_SECRET_KEY` / `FLUTTERWAVE_WEBHOOK_SECRET` | School-owned provider key and Flutterwave webhook secret. Put both in the host's secret manager. |
| `FLUTTERWAVE_GUEST_EMAIL` | Optional institution receipt address for hosted checkout when a guest supplies no email. |
| `CAMPUS_FEE_POLICY` | Must be `school` to enable the implemented live fee arrangement. The school absorbs separately recorded fees. |
| `CAMPUS_DUAL_APPROVAL_KOBO` | School-approved threshold for two-person payout approval, in kobo. Pilot default is ₦50,000. |
| `FLUTTERWAVE_ENABLE_PAYOUTS` | Set to `1` only after the school approves and tests its transfer arrangement. |

Import the repository into Vercel as a Flask project. Register the provider webhook at `/webhooks/flutterwave`. The application validates the HMAC-signed webhook and calls Flutterwave server-side before crediting a payment. The ledger checks transaction ID, opaque internal reference, status, exact amount and NGN currency. Browser-return status is ignored. A verified transfer can be reconciled from the school workspace. A transfer with an ambiguous response stays reserved for investigation; the app avoids blind retries.

Provision named school accounts with `flask --app app create-account`, then assign `super`, `bursar`, or `approver` access, limits and an authenticator seed with `flask --app app school-access`. For a live deployment, grant school staff scoped database and infrastructure access, configure backups and restore tests, choose monitoring and escalation contacts, and confirm the fee/payout arrangements with Flutterwave. Sweep open payment and payout exceptions against the merchant dashboard and bank statements during the controlled pilot. Provider-side refunds/chargebacks should follow the school’s approved process. The app supports sandbox adjustment records but does not initiate live refunds or apply disciplinary fines.

The guest site includes a PWA manifest and a minimal offline fallback. The service worker caches the offline message only, so cached payment confirmations cannot be shown during an outage.

The landing illustration is a generated campus checkout scene.
