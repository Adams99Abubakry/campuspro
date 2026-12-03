# QuadTally

QuadTally is a campus marketplace with a student checkout, vendor wallet, and institution settlement dashboard. It records payments and payouts in SQLite locally, PostgreSQL on Vercel, or a private SQLite snapshot for the Vercel demo. The checkout and payout integrations are simulated.

## Start a demo

```sh
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
flask --app app demo-accounts
gunicorn --bind 127.0.0.1:3000 app:app
```

Open http://127.0.0.1:3000 and choose a demo account on the sign-in page. The password for each demo account is `CampusDemo26!`.

| Role | Email |
| --- | --- |
| Student | student@demo.campuspro.app |
| Vendor | vendor@demo.campuspro.app |
| Institution administrator | admin@demo.campuspro.app |

For a separate installation, start with a fresh database and provision individual accounts using `flask --app app create-account`. Set `CAMPUSPRO_SECRET` to a persistent random secret and `CAMPUSPRO_SECURE_COOKIE=1` when serving over HTTPS. Set `CAMPUSPRO_DB` to choose the SQLite file. Shared demo credentials grant access to the shared demo database. Use simulated data in that instance.

## Deploy to Vercel

Import this repository into a Vercel project. Select the Flask framework preset and leave the build and output settings at their defaults. The entry point is `app.py`.

For an installation with private data, connect a persistent PostgreSQL database before deploying. Configure these server-side environment variables for each Vercel environment that will run the app:

| Variable | Value |
| --- | --- |
| `DATABASE_URL` | PostgreSQL connection string from the database provider. `POSTGRES_URL` is also supported. |
| `CAMPUSPRO_SECRET` | A stable random secret for signing session cookies. Generate one with `python -c 'import secrets; print(secrets.token_hex(32))'`. |
| `CAMPUSPRO_DEMO` | Set to `1` for a demo deployment with shared sign-in accounts without preloaded transactions. Leave unset for private accounts. |

For a small demo, connect a dedicated **private** Vercel Blob store, set `CAMPUSPRO_DEMO=1`, and leave the PostgreSQL URL unset. Vercel supplies `BLOB_READ_WRITE_TOKEN`. The demo stores up to 4 MiB of SQLite data and rejects concurrent writes based on superseded snapshots.

QuadTally initializes the schema when the app starts and reuses the same database across deployments. Use a separate database for a shared demo and for any environment with private data. Existing local SQLite records are not automatically copied into PostgreSQL. To provision individual accounts, run the `create-account` command with the deployment database connection configured on an authorized machine.

## Settlement rules

- Settlement dates and times use Africa/Lagos. The default close is Friday at 12:00 WAT and the initial commission is 15%. Payments at or after the cutoff go into the following period, including weekend payments.
- The administrator can change the commission and cutoff for the open period. Statements capture the eligible gross, rate, commission and net in integer kobo. Commission rounds to the nearest kobo.
- The first Friday dashboard visit after the cutoff generates that day's statements. An administrator can also generate closed statements on a Friday, including older periods that were missed.
- Institution review, vendor withdrawal requests, and simulated payout confirmations take place on Fridays. An unpaid approved statement remains available for a later Friday.
- Reversals before statement generation retain the original payment and create a linked ledger record. Payout and commission allocation are recorded together when a requested payout is confirmed.
- Institution exports are available by settlement period in CSV and PDF. The transaction-date filter limits the displayed transactions and matching vendors while preserving full-period financial totals.

Campus photograph sourced from [Unsplash](https://images.unsplash.com/photo-1541339907198-e08756dedf3f).
