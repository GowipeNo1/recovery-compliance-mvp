# Recovery compliance MVP (v0.3)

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

Open http://localhost:8000.

- Agent app: log in with the demo agent's mobile, `99000 00001`. In dry run no SMS is sent; the 6-digit code is printed in the `runserver` log.
- Staff (review queue, dashboard, CSV import, admin): use "Staff log in", user `ops`, password `demo-pass-2026` (unless you passed `--password`). The first time, add the setup key shown to an authenticator app (Google or Microsoft Authenticator, or any TOTP app), then enter its code.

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
| 100H antecedent checks before engagement and periodically | `Agent.antecedents_ok()`: calls and visits blocked when the check is missing or older than the lender's `antecedent_recheck_days` |
| 100I IIBF certificate | `Agent.certificate_ok()` with the grace period to 1 Jan 2028 for existing agents |
| 100L notice a day before the first field visit | Account admin action "Send field-visit notice"; agents log each visit, refused until a calendar day after the notice |
| 100M agency change | CSV import sends `pre_contact` / `agency_change` SMS; calls stay blocked until the notice is sent |
| 100N agency termination | Agency admin action "Terminate engagement": notifies each open account's borrower and guarantor, then unassigns it |
| 100O borrower data only as needed, no misuse | Agents see only their accounts, never phone numbers; every account view, recording play and export is in the audit log and in the evidence pack (`access_log.csv`) |

## AI review, evidence and reporting (v0.2)

- `python manage.py review_calls` (cron, every few minutes): sends fetched recordings to Sarvam's batch speech-to-text (diarized, code-mixed), collects finished transcripts, and asks Sarvam's chat model to flag possible breaches of 100Z(1), (5)–(8) and 100Y(1)–(2). A finding is kept only if its quote (10+ characters) appears in one transcript segment, ignoring case, punctuation and Unicode form; dropped findings are logged. AI never acts on its own: flags wait in the review queue.
- Failures: transcription and AI review each get 3 tries, at least an hour apart, so a short Sarvam outage doesn't use them up (a job still running after 24 hours counts as a failure). One bad call never stops the batch. `review_calls` exits non-zero when anything failed and refuses to run without `SARVAM_API_KEY`. The dashboard shows calls waiting and calls that stopped after 3 tries; after fixing the cause, select them under Transcripts in admin and run "Retry".
- `/ops/review/`: reviewers listen to the call, read the transcript, and confirm or dismiss each flag (permission `recovery.change_reviewflag`). Decisions are logged on the account.
- `/ops/accounts/<id>/evidence/` (also linked from the account admin): ZIP with the contact log, notices, agent certificates, recordings, transcripts, review decisions and a SHA-256 manifest. Every export is logged.
- `/ops/dashboard/`: per agency, attempts, blocked calls and top reasons, connected calls, calls missing a recording, pending and confirmed flags, agents needing a certificate within 30 days.
- `/agencies/<lender-code>/`: the public list of engaged agencies required by para 100K, for the lender to link from its website. It updates as soon as an agency changes.

## Pilot access (v0.3)

- Agents log in with their registered mobile and a 6-digit SMS code (5 minutes, single use, 5 wrong tries, at most 5 SMS an hour and 10 a day). Unknown numbers get the same answer and no SMS. Agents of an inactive agency, and anyone with staff rights or permissions, can't use SMS login.
- Field visits: the notice must be sent at least 24 hours before the first visit (the stricter reading of 100L's "one day"). Calls need the pre-contact or agency-change notice; visit and termination notices don't count. A termination notice cancels every earlier notice for that agency, so a reinstated agency must notify again.
- Terminating an agency blocks its agents at once (login, app, inbound calls). Accounts are unassigned only after each number on them has the termination notice; the rest stay assigned, and the admin message says to run the action again, up to 50 accounts per run.
- Staff log in with a password and an authenticator app (TOTP, codes can't be reused). Anyone given staff rights or any permission must use this login: a session that skipped the second step is logged out, and `/admin/login/` sends people to the same login. Five wrong passwords lock that username from that address for 15 minutes; five wrong authenticator codes lock the username. A new authenticator key is shown only in the session that enrols it and is saved once its first code checks out. If someone loses their phone, delete their row under "Two factors" in admin, and they enrol again at their next login.
- Sessions last 12 hours.
- Audit log (admin › Audit events): logins and failures, SMS codes sent, account views, call reviews, recording plays, evidence exports, imports, field-visit notices and agency terminations. Rows can't be changed or deleted.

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
2. Register the notice text shown in admin ("Text to register on DLT") on the DLT portal for each template kind (pre-contact, agency change, field visit, agency termination); paste the template IDs back. Also register the agents' login SMS, `{#var#} is your login code for {#var#} recovery calls. It expires in 5 minutes. Do not share it.`, and put its ID in the lender's "DLT template ID for agents' login code SMS".
3. Outbound calls need nothing else: the app calls `Calls/connect` with `StatusCallback=PUBLIC_BASE_URL/hooks/exotel/<token>/status/`.
4. Inbound (borrower calls back the 1600 number): in the Exotel flow, a Connect applet with dynamic URL `…/hooks/exotel/<token>/inbound/`, then a Passthru applet to `…/hooks/exotel/<token>/status/`.
5. Cron, every few minutes, under a lock so runs never overlap (stdout to a log; errors go to cron mail):
   `*/5 * * * * cd /srv/recovery && flock -n /tmp/recovery-jobs.lock sh -c 'python manage.py fetch_recordings && python manage.py review_calls' >> /var/log/recovery-jobs.log`

## Before production

- Postgres instead of SQLite; revoke UPDATE and DELETE on `recovery_contactevent` and `recovery_auditevent` for the app's DB user (the models block the ORM path only).
- Recordings on India-region object storage with Object Lock for the retention period, not local disk. Ask Exotel where it stores recordings and for how long, since its examples show Singapore S3 URLs.
- HTTPS behind a proxy that sets `X-Forwarded-Proto`; set HSTS subdomain/preload once the domain is final.
- A reconciliation job using Exotel's Call Details API, because Exotel says status callbacks can be delayed or lost.
- Allow only Exotel's source IPs on `/hooks/`. Logins are limited per username and per phone; add per-IP limits at the proxy, and set the proxy so `REMOTE_ADDR` is the client's address (the audit log records it).
- The first staff login shows the authenticator key to whoever has the password, so create staff users only for people who log in and enrol straight away.
- On the first sandbox call, confirm the `StatusCallbackEvents[0]` encoding and that agents see the 1600 number (not the borrower's) on inbound calls.
- Production refuses to start without a 32+ character `EXOTEL_WEBHOOK_TOKEN` and an https `PUBLIC_BASE_URL`.
- The review player streams audio through Django, which ignores HTTP Range requests, so some browsers can't seek. Serve recordings from object storage with short-lived signed URLs (or `X-Accel-Redirect`) instead.
- Known limits: recordings over 50 MB aren't fetched; at most 10 findings per call; evidence packs are built in the request (temp file on disk beyond 20 MB), so very large accounts need a background job.

## Not built yet (next)

Browser (WebRTC) calling for desk agents, field-visit ID cards, authorisation letters and receipts (100X, 100Y(9)), retention purge job, per-lender scoping for ops users, risk-based review sampling to cut transcription cost, batching up to 20 recordings per Sarvam job, LMS integrations, the AI caller (phase 2).
