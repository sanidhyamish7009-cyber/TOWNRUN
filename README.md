# TownRun pilot app

This is a working local prototype for **one evening route**. It has a student portal, a shop portal, and a private operator manifest. The student and shop portals are the two public gates. The operator view is needed to see which shop to visit and which named bag receives each item.

## What it does

- **Groceries:** Students submit one basket before **5 PM IST**. Requests after 5 PM go to the next day's batch. From **5 to 6 PM**, onboarded grocery shops can see unclaimed item lines and enter price and actual weight when claiming one. A student may direct an item to a specific onboarded shop.
- **Claim lock:** One database transaction assigns an item to exactly one shop. It immediately disappears from every other shop's server queue. Open shop screens receive a WebSocket refresh notice (with five-second polling as fallback). Another shop gets `404` if it tries to claim the item directly by ID. The winning shop retains the item in its own locked list.
- **Food:** Students reserve one route slot **before** paying restaurants directly. They can upload multiple restaurant bill photos under the same delivery ID before **6 PM**. Later uploads are scheduled for the next service day. Each restaurant sees only the bills addressed to it and confirms food readiness before 7 PM.
- **Admin / operator:** A private dashboard lists every delivery, shop claim, unconfirmed food bill, named bag, meeting spot and manual payment record. Admin can set the **grocery and food order cutoffs separately for a service date**, and set that date's single-route slot limit. Admin can correct or release a claim, cancel a booking, mark delivery complete and review an activity log. Each correction includes a reason. Changing a cutoff does not silently move already booked deliveries.
- **Route:** Grocery collection begins at **6 PM**, food collection at **7 PM**, with a proposed delivery target of **9 PM**. Grocery shops claim from the admin's grocery cutoff until 6 PM. Food bills follow the admin's food cutoff, which must be before the 7 PM pickup window.
- **Delivery fees shown:** Food ₹30 for first 2 kg combined, +₹10 for each started extra 2 kg, maximum ₹80 per pooled delivery. Groceries ₹30 for first 1 kg total, +₹10 per started extra 1 kg, maximum ₹150 per basket across shops. Student-entered weights remain estimates until shops confirm them.
- **One route:** `TOWNRUN_MAX_DAILY_DELIVERIES` is the default slot ceiling for dates the admin has not customized. The default 20 is for a local demo, **not a validated vehicle capacity**. The admin can change each date's ceiling, and the app refuses additional reservations once full.

The app **does not process payments**, pay shops, send SMS, or prove a 9 PM arrival. The admin can record shop payments and student collections **manually**, with an audit trail, but these records do not transfer money or confirm a bank transaction. TownRun's proposed grocery settlement needs an actual payment and reconciliation workflow before real use.

## Run locally

Requires Python 3.12+.

```bash
cd townrun_app
python -m venv .venv
source .venv/bin/activate             # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

Set environment variables from `.env.example`. The file is an example; this app does not load it automatically. For example on macOS/Linux:

```bash
export TOWNRUN_ADMIN_EMAIL=operator@example.com
export TOWNRUN_ADMIN_PASSWORD='choose-a-long-unique-password'
export TOWNRUN_MAX_DAILY_DELIVERIES=20
uvicorn app:app --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000`. Sign in as the admin/operator, choose a date and set its grocery cutoff, food cutoff and route capacity. The default cutoffs are **5 PM groceries** and **6 PM food** if no date setting is saved. Then create partner shop logins. Student accounts can sign up on the opening screen. Share each shop's credentials privately. Change the admin password **before the first run**; the first operator account is created only when the database is empty. The database and private bill photos are stored in `data/`, which `.gitignore` excludes.

## Test

```bash
python -m pip install httpx
python -m unittest discover -s tests -v
```

The tests check simultaneous claims by competing shops, vendor invisibility after a claim, shop-specific requests, admin-edited IST cutoffs and claim windows, a pooled food delivery containing two restaurants, private bill photos, the one-route slot limit, audited claim corrections, cancellation and manual settlement records.

## GitHub and live hosting

Push this source directory to a **private GitHub repository** if you want GitHub to hold the code. Do not commit `data/`, `.env`, real bills, or passwords. GitHub Pages cannot run this Python API or its database. GitHub also says Pages is not intended or allowed as free hosting for a business site facilitating commercial transactions. A live version needs an application host with HTTPS, a persistent private database and bill-photo storage. Set `TOWNRUN_SECURE_COOKIE=1` on HTTPS.

This pilot has basic role checks, hashed passwords, private bill files, and atomic item claims. Before real student payments or personal data go live, add a production host, backups, monitoring, rate limiting, account recovery, payment reconciliation, and a tested route capacity. SQLite here assumes **one application instance with one persistent database file**; do not run multiple ephemeral instances against different local databases.

## Main files

- `app.py`: API, timing rules, roles, SQLite schema, atomic claim and private manifest.
- `static/`: responsive student, shop and operator screens.
- `tests/test_flow.py`: integration tests against the API.
