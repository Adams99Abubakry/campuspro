# CampusPro

CampusPro is a simulated campus marketplace and weekly settlement application. It includes student payment receipts, a vendor wallet, and an institution finance dashboard backed by SQLite.

## Run locally

```sh
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
flask --app app run
```

Open http://127.0.0.1:5000. Use **Demo role** to act as the institution administrator, a student, or one of the three vendor accounts. Payments and payouts are simulated. Demo role switching is available to every visitor, so use simulated data only. Set `CAMPUSPRO_SECRET` to a stable random secret to preserve sessions across restarts and `CAMPUSPRO_DB` to override the default SQLite file at `instance/campuspro.sqlite`.

## Settlement rules

- Settlement dates and times use Africa/Lagos. The default close is Friday at 12:00 WAT and the initial commission is 15%. Payments at or after the cutoff go into the following period, including weekend payments.
- The administrator can change the commission and cutoff for the open period. Statements capture the eligible gross, rate, commission and net in integer kobo. Commission rounds to the nearest kobo.
- The first Friday dashboard visit after the cutoff generates that day's statements. An administrator can also generate closed statements on a Friday, including older periods that were missed.
- Institution review, vendor withdrawal requests, and simulated payout confirmations take place on Fridays. An unpaid approved statement remains available for a later Friday.
- Reversals before statement generation retain the original payment and create a linked ledger record. The payout and commission allocation are recorded together when a requested payout is confirmed.
- Institution exports are available by settlement period in CSV and PDF. The transaction-date filter limits the displayed transactions and matching vendors while preserving full-period financial totals.
