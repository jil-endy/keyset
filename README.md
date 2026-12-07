# Keyset

Helps self-managing landlords in England get ready for the national landlord register ("Register your rental property", opening 15 December 2026, £65 per property per year).

**What this version does:**

- A public landing page with a founding-member list at £15 a month (`PLAN_MONTHLY_GBP`). Sign-ups are at `/admin/stats` for emails listed in `ADMIN_EMAILS`.
- Landlord accounts: sign up, log in and log out, with passwords hashed using scrypt. Each landlord only sees their own properties.
- Password reset by email (single-use links that expire after 1 hour), and a lockout after 5 failed logins in 15 minutes.
- Add rental properties with the details the register asks for: address, bedrooms, occupants, rent and whether bills are included.
- Upload gas safety, EICR and EPC certificates as PDFs or photos.
- Reads the dates automatically: Claude AI when an API key is set, offline text rules otherwise.
- A human-approve step: the uploaded file is shown next to the details, and nothing counts until you check and approve it.
- Validity checks: gas 1 year, EICR 5 years, EPC 10 years and rating E or better, with alerts 60 days before expiry. An unsatisfactory EICR fails, and an EICR without its result or an EPC without its rating never counts as valid.
- A printable registration pack, also available as JSON at `/api/properties/{id}/pack`.
- A private calendar-subscription link (in Settings) of every renewal, with 30-day alerts, for Google, Outlook or Apple Calendar.
- Email reminders 60, 30 and 7 days before expiry and on the day, which landlords can turn off in Settings. A day the job missed is caught up on the next run, and a failed email is retried.
- An evidence log per property for tenant messages, repairs, visits and notices. Entries can't be edited, each attachment is fingerprinted (SHA-256), and the log exports to CSV.

These checks are record-keeping aids, not legal advice.

## Run it on Windows

```powershell
cd landlord-ops
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
uvicorn app.main:app --reload
```

Open http://127.0.0.1:8000

Create an account on the sign-up page, then add your first property.

### Settings

Copy `.env.example` to `.env` and fill it in. The app reads it automatically.

- `SECRET_KEY`: signs login cookies. Use at least 32 random characters; the app refuses to start with a shorter one. If it's empty, a temporary key is used and everyone is logged out on each restart.
- `ADMIN_EMAILS`: your own email, so you can see the price-test results.
- `ANTHROPIC_API_KEY`: optional, turns on AI reading. Without it, PDFs that contain real text are still read using rules; photos need the key.

> Upgrading from version 2 or later? New columns are added automatically. From the first version (before accounts), rename or delete `landlord_ops.db` once.

### Send reminders

Run this once a day (Windows Task Scheduler locally). On Render, the `keyset-daily` cron job in `render.yaml` does it by calling `POST /internal/cron/daily` with the `CRON_SECRET`, because cron jobs can't open the web service's disk:

```powershell
python -m app.reminders --dry-run   # see what would be sent
python -m app.reminders             # send
```

`EMAIL_BACKEND=console` prints emails to the terminal. Use `smtp` or `ses` to send real ones. For SMTP, set `SMTP_TLS=ssl` if your provider uses port 465. Set `APP_URL` to your public address (for example `https://landlordops.co.uk`) so links in emails point at the live site.

## Run the tests

```powershell
pip install -r requirements-dev.txt
pytest
```

## Deploy on Render

`render.yaml` is a Render Blueprint: in Render choose **New → Blueprint** and pick this repository. It creates the web service (Starter plan, 1 GB disk at `/data` for the database and uploads) and the daily reminders cron job, and generates `SECRET_KEY` and `CRON_SECRET`.

## Run with Docker

```bash
docker build -t keyset .
docker run -p 8000:8000 -v keyset-data:/data -e SECRET_KEY=your-long-random-key -e ANTHROPIC_API_KEY=your-key keyset
```

## Project layout

| Path | What it does |
| --- | --- |
| `app/main.py` | Web routes: accounts, dashboard, upload, review, approve, pack, calendar |
| `app/auth.py` | Password hashing and login checks |
| `app/ratelimit.py` | Blocks repeated failed logins |
| `app/config.py` | Login-cookie key checks |
| `app/files.py` | Identifies uploads by their content |
| `app/mailer.py` | Sends email through console, SMTP or AWS SES |
| `app/reminders.py` | Daily reminder emails (console, SMTP or AWS SES) |
| `app/compliance.py` | Turns approved certificates into checks |
| `app/rules.py` | Certificate validity rules and the register fee |
| `app/extract.py` | AI extraction with an offline text-rules fallback |
| `app/models.py` | Database tables (SQLite locally, Postgres in production) |
| `app/calendar_ics.py` | Calendar export |
| `tests/` | 107 tests covering rules, extraction, accounts, password reset, lockout, data isolation, reminders, the evidence log, the price test and the full upload-to-pack flow |

## Roadmap

1. Put it online: a free host such as Render, or AWS (London region) later
2. Turn on AI reading with an API key and test it on real certificates
3. Card payments for founding members (Stripe)
4. WhatsApp reminders
5. MTD-ready bookkeeping export through a recognised software partner
