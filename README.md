# QuadTally

QuadTally is a QR-enabled campus checkout and institutional operations pilot. Guests pay an approved stand without an account or stored-value wallet. The vendor tells the student the amount at the counter. The vendor and school workspaces manage stand onboarding, payments, complaints, Friday withdrawals and reconciliation.

## Local sandbox

```sh
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export CAMPUSPRO_DEMO_PASSWORD='choose-a-private-local-pilot-password'
flask --app app demo-accounts
gunicorn --bind 127.0.0.1:3000 app:app
```

Open http://127.0.0.1:3000. Use **Create vendor account** with a name, email and password to sign in immediately. Vendors can add optional information under **Stand details**. Vendors send a selling request from their workspace. A school administrator approves the submitted request before the payment QR becomes active. The vendor can then open **Payment QR**, display or download the platform-generated code, and share their payment page. Students enter the price quoted at the stand, review the amount, confirm the simulation, and receive a printable receipt.

Counter payments credit the gross amount to the vendor's wallet. The school sets a different rate for each vendor and week in **Weekly balances** and can export each week's vendor totals. Friday withdrawal requests reserve the gross amount and record the rate, school deduction and net payout. Earlier catalogue-era earnings that already had a school allocation are not charged again. Approval does not release the payout; payout initiation is also restricted to Fridays in West Africa Time.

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
| `CAMPUS_BANK_ENCRYPTION_KEY` | Fernet key to protect stored beneficiary accounts. |
| `FLUTTERWAVE_SECRET_KEY` / `FLUTTERWAVE_WEBHOOK_SECRET` | School-owned provider key and Flutterwave webhook secret. Put both in the host's secret manager. |
| `FLUTTERWAVE_GUEST_EMAIL` | Optional institution receipt address for hosted checkout when a guest supplies no email. |
| `CAMPUS_FEE_POLICY` | Must be `school` to enable the implemented live fee arrangement. The school absorbs separately recorded fees. |
| `CAMPUS_DUAL_APPROVAL_KOBO` | School-approved threshold for two-person payout approval, in kobo. Pilot default is ₦50,000. |
| `FLUTTERWAVE_ENABLE_PAYOUTS` | Set to `1` only after the school approves and tests its transfer arrangement. |

Import the repository into Vercel as a Flask project. Register the provider webhook at `/webhooks/flutterwave`. The application validates the HMAC-signed webhook and calls Flutterwave server-side before crediting a payment. The ledger checks transaction ID, opaque internal reference, status, exact amount and NGN currency. Browser-return status is ignored. For bank transfer, enable Flutterwave temporary virtual accounts on the institution’s merchant account. QuadTally requests an amount-bound account and waits for the same signed webhook and verification. The default sandbox displays a clearly marked non-payable example number. A verified transfer can be reconciled from the school workspace. A transfer with an ambiguous response stays reserved for investigation; the app avoids blind retries.

Provision named school accounts with `flask --app app create-account`, then assign `super`, `bursar`, or `approver` access and limits with `flask --app app school-access`. For a live deployment, grant school staff scoped database and infrastructure access, configure backups and restore tests, choose monitoring and escalation contacts, and confirm the fee/payout arrangements with Flutterwave. Sweep open payment and payout exceptions against the merchant dashboard and bank statements during the controlled pilot. Provider-side refunds/chargebacks should follow the school’s approved process. The app supports sandbox adjustment records but does not initiate live refunds or apply disciplinary fines.

The guest site includes a PWA manifest and a minimal offline fallback. The service worker caches the offline message only, so cached payment confirmations cannot be shown during an outage.

The landing illustration is a generated campus checkout scene.
