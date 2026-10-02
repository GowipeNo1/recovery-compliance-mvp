# Recovery compliance MVP (v0.2)

Routes every recovery call through the lender's 1600-series number, refuses calls RBI's recovery directions forbid, records both sides, and keeps an append-only contact log per account. Built for the 1 January 2027 rules (RBI NBFC Responsible Business Conduct Third Amendment Directions, 6 Aug 2026).

## Run it locally

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt   # Linux/macOS: .venv/bin/python
export DJANGO_DEBUG=1 EXOTEL_DRY_RUN=1                    # dry run: no real call or SMS is ever sent
.venv/Scripts/python manage.py migrate
.venv/Scripts/python manage.py seed_demo                  # demo lender, agency, agent1/ops users, 3 accounts
.venv/Scripts/python manage.py runserver
```

Log in at http://localhost:8000 as `agent1` (agent app) or `ops` (admin at `/admin/`, CSV import at `/ops/import/`). Password: `demo-pass-2026` unless you passed `--password`.

Tests: `.venv/Scripts/python manage.py test recovery` (coverage: `python -m coverage run --source=recovery manage.py test recovery && python -m coverage report`). GitHub Actions runs the same on every push, plus a missing-migration check, and fails below 80% coverage (`.github/workflows/tests.yml`).

## What each rule maps to

| RBI para | Where |
|---|---|
| 100P log and record calls, 6-month retention, recording notice | `ContactEvent` (append-only), `Recording.retain_until`, Exotel `Record=true` + `StartPlayback…` / inbound `start_call_playback` |
| 100Y(1) borrower or guarantor only | agents pick a party, never type a number (`policy.check`, masked numbers in templates) |
| 100Y(4) 08:00–19:00, borrower timing requests | `policy.CALL_WINDOW`, `Account.avoid_windows`, `outside_hours_ok_until` |
| 100Y(6) sensitive occasions | "Sensitive occasion" outcome pauses the account |
| 100Y(8), 100AA approved messages with grievance officer | `NoticeTemplate` (approved_by/on), footer appended by `render()`, `dlt_text()` shows the DLT text to register |
| 100Z(4) excessive calling | per-lender daily/weekly attempt caps and daily connected cap |
| 100I IIBF certificate | `Agent.certificate_ok()` with the grace period to 1 Jan 2028 for existing agents |
| 100L–100N notices on assignment / agency change | CSV import sends `pre_contact` / `agency_change` SMS; calls stay blocked until the notice is sent |

## AI review, evidence and reporting (v0.2)

- `python manage.py review_calls` (cron, every few minutes): sends fetched recordings to Sarvam's batch speech-to-text (diarized, code-mixed), collects finished transcripts, and asks Sarvam's chat model to flag possible breaches of 100Z(1), (5)–(8) and 100Y(1)–(2). A finding is kept only if its quote (10+ characters) appears in one transcript segment, ignoring case, punctuation and Unicode form; dropped findings are logged. AI never acts on its own: flags wait in the review queue.
- Failures: transcription and AI review each get 3 tries, at least an hour apart, so a short Sarvam outage doesn't use them up (a job still running after 24 hours counts as a failure). One bad call never stops the batch. `review_calls` exits non-zero when anything failed and refuses to run without `SARVAM_API_KEY`. The dashboard shows calls waiting and calls that stopped after 3 tries; after fixing the cause, select them under Transcripts in admin and run "Retry".
- `/ops/review/`: reviewers listen to the call, read the transcript, and confirm or dismiss each flag (permission `recovery.change_reviewflag`). Decisions are logged on the account.
- `/ops/accounts/<id>/evidence/` (also linked from the account admin): ZIP with the contact log, notices, agent certificates, recordings, transcripts, review decisions and a SHA-256 manifest. Every export is logged.
- `/ops/dashboard/`: per agency, attempts, blocked calls and top reasons, connected calls, calls missing a recording, pending and confirmed flags, agents needing a certificate within 30 days.
- `/agencies/<lender-code>/`: the public list of engaged agencies required by para 100K, for the lender to link from its website. It updates as soon as an agency changes.

## Environment

| Variable | Purpose |
|---|---|
| `DJANGO_SECRET_KEY` | required unless `DJANGO_DEBUG=1` |
| `DJANGO_ALLOWED_HOSTS` | comma-separated hosts |
| `EXOTEL_WEBHOOK_TOKEN` | long random string; part of the callback URLs Exotel calls |
| `PUBLIC_BASE_URL` | public https base, used to build the status callback URL |
| `EXOTEL_<LENDERCODE>_KEY`, `EXOTEL_<LENDERCODE>_TOKEN` | the lender's Exotel API credentials (the lender owns the 1600 number) |
| `RECORDING_HOSTS` | hosts recordings may be fetched from (default `.exotel.com`); add the exact S3 host Exotel uses for your account |
| `SARVAM_API_KEY` | Sarvam API key for transcription and AI review |
| `SARVAM_STT_MODEL`, `SARVAM_STT_MODE`, `SARVAM_LLM_MODEL` | defaults `saaras:v3`, `codemix`, `sarvam-105b` |
| `EXOTEL_DRY_RUN=1` | fake Exotel responses for demos; ignored unless `DJANGO_DEBUG=1` |

## Exotel set-up per lender

1. Lender record in admin: `code`, 1600 `caller_id`, `exotel_sid`, `exotel_subdomain`, SMS header and DLT entity ID, grievance officer, caps, optional recording-notice audio URL.
2. Register the notice text shown in admin ("Text to register on DLT") on the DLT portal; paste the template ID back.
3. Outbound calls need nothing else: the app calls `Calls/connect` with `StatusCallback=PUBLIC_BASE_URL/hooks/exotel/<token>/status/`.
4. Inbound (borrower calls back the 1600 number): in the Exotel flow, a Connect applet with dynamic URL `…/hooks/exotel/<token>/inbound/`, then a Passthru applet to `…/hooks/exotel/<token>/status/`.
5. Cron, every few minutes, under a lock so runs never overlap (stdout to a log; errors go to cron mail):
   `*/5 * * * * cd /srv/recovery && flock -n /tmp/recovery-jobs.lock sh -c 'python manage.py fetch_recordings && python manage.py review_calls' >> /var/log/recovery-jobs.log`

## Before production

- Postgres instead of SQLite; revoke UPDATE and DELETE on `recovery_contactevent` for the app's DB user (the model blocks the ORM path only).
- Recordings on India-region object storage with Object Lock for the retention period, not local disk. Ask Exotel where it stores recordings and for how long, since its examples show Singapore S3 URLs.
- HTTPS behind a proxy that sets `X-Forwarded-Proto`; set HSTS subdomain/preload once the domain is final.
- A reconciliation job using Exotel's Call Details API, because Exotel says status callbacks can be delayed or lost.
- Allow only Exotel's source IPs on `/hooks/`; add login throttling (e.g. django-axes) before agents log in from the internet.
- On the first sandbox call, confirm the `StatusCallbackEvents[0]` encoding and that agents see the 1600 number (not the borrower's) on inbound calls.
- Production refuses to start without a 32+ character `EXOTEL_WEBHOOK_TOKEN` and an https `PUBLIC_BASE_URL`.
- The review player streams audio through Django, which ignores HTTP Range requests, so some browsers can't seek. Serve recordings from object storage with short-lived signed URLs (or `X-Accel-Redirect`) instead.
- Known limits: recordings over 50 MB aren't fetched; at most 10 findings per call; evidence packs are built in the request (temp file on disk beyond 20 MB), so very large accounts need a background job.

## Not built yet (next)

OTP login for agents and 2FA for admins, browser (WebRTC) calling for desk agents, field-visit notices and receipts (100L, 100X, 100Y(9)), agency-termination notices (100N), retention purge job, per-lender scoping for ops users, risk-based review sampling to cut transcription cost, batching up to 20 recordings per Sarvam job, LMS integrations, the AI caller (phase 2).
