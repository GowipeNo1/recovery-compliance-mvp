import csv
import datetime as dt
import re
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from . import exotel, policy
from .models import Account, Agent, ContactEvent, Lender, NoticeTemplate, Recording

PARTY_KEYS = ("borrower", "guarantor")
OUTCOMES = {
    "ptp": "Promise to pay", "paid": "Says already paid", "dispute": "Disputes the dues",
    "wrong_number": "Wrong number", "callback": "Asked for a call back", "no_answer": "No answer",
    "sensitive": "Sensitive occasion – pause calls",
}
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
MAX_IMPORT_ROWS = 20000


def normalize_mobile(raw):
    """Return an Indian mobile number as +91XXXXXXXXXX, or raise ValueError."""
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if len(digits) != 10 or digits[0] not in "6789":
        raise ValueError(f"not an Indian mobile number: {raw!r}")
    return "+91" + digits


def log(account, kind, **fields):
    return ContactEvent.objects.create(account=account, kind=kind, **fields)


def place_call(agent, account, party, now):
    """Check the rules, log the attempt, then bridge agent and borrower via Exotel. Returns "" or a reason code."""
    common = {"agency_id": account.agency_id, "agent": agent, "party": party}
    with transaction.atomic():
        account = Account.objects.select_for_update().select_related("lender").get(pk=account.pk)  # one dial at a time
        reason = policy.check(agent, account, party, now)
        if reason:
            log(account, "call_blocked", reason=reason, **common)
            return reason
        number = account.number_for(party)
        attempt = log(account, "call_attempt", number=number, status="requested", **common)
    callback = settings.PUBLIC_BASE_URL.rstrip("/") + reverse("exotel_status", args=[settings.EXOTEL_WEBHOOK_TOKEN])
    try:
        sid = exotel.connect_call(account.lender, agent_number=agent.phone, customer_number=number,
                                  custom_field=str(attempt.pk), status_callback=callback)
    except exotel.ExotelError as exc:
        log(account, "call_failed", origin=attempt, number=number, reason="telephony_error",
            detail={"error": str(exc)[:500]}, **common)
        return "telephony_error"
    log(account, "call_dialled", origin=attempt, number=number, external_id=sid, status="queued", **common)
    return ""


def _origin_for(payload, sid):
    custom = str(payload.get("CustomField") or "")
    if custom.isdigit():
        attempt = ContactEvent.objects.filter(pk=int(custom), kind="call_attempt").first()
        dialled = ContactEvent.objects.filter(kind="call_dialled", origin=attempt).first() if attempt else None
        if attempt and (dialled is None or dialled.external_id == sid):
            return attempt
        return None
    hit = ContactEvent.objects.filter(external_id=sid, kind__in=["call_dialled", "inbound_call"]).first()
    if hit is None:
        return None
    return hit.origin if hit.kind == "call_dialled" else hit


def record_call_result(payload):
    """Append the final status of a call from Exotel's callback. Returns the event, or None for a duplicate."""
    sid = str(payload.get("CallSid") or "").strip()[:100]
    if not sid:
        raise ValueError("CallSid missing")
    origin = _origin_for(payload, sid)
    if origin is None:
        raise LookupError(f"unknown call {sid}")
    try:
        duration = max(int(payload.get("ConversationDuration") or 0), 0)
    except (TypeError, ValueError):
        duration = 0
    url = str(payload.get("RecordingUrl") or "").strip()
    try:
        with transaction.atomic():
            event = log(origin.account, "call_result", origin=origin, agency_id=origin.agency_id, agent=origin.agent,
                        party=origin.party, number=origin.number, external_id=sid,
                        status=str(payload.get("Status") or "")[:20], duration_seconds=duration,
                        detail={"date_updated": str(payload.get("DateUpdated") or "")[:30]})
            if url:
                retain = timezone.localdate() + dt.timedelta(days=origin.account.lender.retention_days)
                Recording.objects.create(event=event, source_url=url[:1000], retain_until=retain)
    except IntegrityError:
        return None
    return event


def _lender_for_line(called):
    line = re.sub(r"\D", "", str(called or ""))[-10:]
    if not line:
        return None
    return next((x for x in Lender.objects.all() if re.sub(r"\D", "", x.caller_id)[-10:] == line), None)


def route_inbound(params):
    """Answer Exotel's Connect applet: send a borrower's call to their assigned agent, recorded (para 100P)."""
    lender = _lender_for_line(params.get("CallTo"))
    if lender is None:
        return None
    try:
        number = normalize_mobile(params.get("CallFrom"))
    except ValueError:
        number = ""
    account = None
    if number:
        account = (Account.objects.filter(Q(borrower_phone=number) | Q(guarantor_phone=number), lender=lender,
                                          status="open", agent__active=True, agency__active=True)
                   .select_related("agent").order_by("-updated_at").first())
    if account:
        party = "borrower" if account.borrower_phone == number else "guarantor"
        log(account, "inbound_call", agency_id=account.agency_id, agent=account.agent, party=party, number=number,
            external_id=str(params.get("CallSid") or "")[:100], status="routed")
        destination = account.agent.phone
    else:
        destination = lender.fallback_number
    if not destination:
        return None
    return {
        "fetch_after_attempt": False,
        "destination": {"numbers": [destination]},
        "record": True,  # the agent's leg is dialled from the incoming ExoPhone by default, never the borrower's CLI
        "recording_channels": "dual",
        "max_ringing_duration": 30,
        "start_call_playback": {"playback_to": "both", "type": "text", "value": "This call is being recorded."},
    }


TERMINATION_BATCH = 50  # accounts per run, so the admin request finishes; run it again for the rest


def notice_sent(account, party, number, kind):
    """Has this number already had this notice about the account's current agency?"""
    live = policy.live_notices(account, party, number)
    if kind == "agency_termination":  # nothing sent since the last termination notice: it still stands
        return not live.exists() and ContactEvent.objects.filter(
            account=account, agency_id=account.agency_id, kind="notice", party=party, number=number, reason=kind).exists()
    return live.filter(reason__in=["field_visit"] if kind == "field_visit" else policy.AGENCY_NOTICES).exists()


def send_notice(account, kind):
    """SMS the notice to each party whose current number hasn't had it for this agency. Logs every outcome.
    Returns how many were sent."""
    templates = {t.kind: t for t in NoticeTemplate.objects.filter(lender=account.lender, active=True)}
    # the pre-contact text names the new agency, so it can stand in for 100M; visit and termination notices can't
    template = templates.get(kind) or (templates.get("pre_contact") if kind == "agency_change" else None)
    sent = 0
    for party in PARTY_KEYS:
        number = account.number_for(party)
        if not number or notice_sent(account, party, number, kind):
            continue
        common = {"agency_id": account.agency_id, "party": party, "number": number, "reason": kind}
        if template is None:
            log(account, "notice_failed", detail={"error": f"no active {kind} template"}, **common)
            continue
        try:
            body = template.render(account, party)
            sid = exotel.send_sms(account.lender, number, body, template.dlt_template_id)
        except (ValueError, exotel.ExotelError) as exc:
            log(account, "notice_failed", detail={"error": str(exc)[:500]}, **common)
            continue
        log(account, "notice", external_id=sid, status="queued", detail={"template": template.pk, "body": body}, **common)
        sent += 1
    return sent


def terminate_agency(agency, by, today):
    """Para 100N: end the agency's engagement, tell its borrowers and guarantors, and unassign each account once
    every number on it has the termination notice. Returns (unassigned, still assigned); run again to retry."""
    ended = min(agency.engaged_to or today, today)
    if agency.active or agency.engaged_to != ended:
        agency.active, agency.engaged_to = False, ended
        agency.save(update_fields=["active", "engaged_to", "updated_at"])  # its agents are blocked from here on
    # ponytail: SMS go out inside the request, a batch at a time; move to a job queue at thousands of accounts.
    accounts = Account.objects.filter(agency=agency, status="open").select_related("lender", "agency").order_by("pk")
    unassigned = 0
    for account in accounts[:TERMINATION_BATCH]:
        send_notice(account, "agency_termination")  # while the account still names the agency
        numbers = [(party, account.number_for(party)) for party in PARTY_KEYS if account.number_for(party)]
        if not all(notice_sent(account, party, number, "agency_termination") for party, number in numbers):
            continue  # stays assigned so a re-run retries; the inactive agency can't contact them meanwhile
        with transaction.atomic():
            previous_agent = account.agent_id
            account.agency = account.agent = None
            account.save(update_fields=["agency", "agent", "updated_at"])
            log(account, "assignment", detail={"from_agency": agency.pk, "from_agent": previous_agent,
                                               "reason": "agency_terminated", "by": by})
        unassigned += 1
    return unassigned, accounts.count()


def log_visit(agent, account, party, note, now):
    """Check the rules, then log a field visit as evidence (para 100L). Returns "" or a reason code."""
    reason = policy.check(agent, account, party, now, channel="visit")
    log(account, "visit_blocked" if reason else "visit", agency_id=account.agency_id, agent=agent, party=party,
        number=account.number_for(party), reason=reason, detail={"note": note[:500]} if note else {})
    return reason


REQUIRED_COLUMNS = {"loan_id", "borrower_name", "borrower_phone", "dues", "agency"}


def _clean_row(row, agencies, agents):
    """Validate one CSV row. Returns (loan_id, fields to set); blank optional values are left out (kept as stored)."""
    def text(key):
        return (row.get(key) or "").strip()

    loan_id = text("loan_id")
    if not loan_id or not text("borrower_name") or len(loan_id) > 60:
        raise ValueError("loan_id (up to 60 characters) and borrower_name are required")
    agency = agencies.get(text("agency").casefold())
    if agency is None:
        raise ValueError(f"unknown or inactive agency {text('agency')!r}")
    try:
        dues = Decimal(text("dues").replace(",", ""))
    except InvalidOperation:
        raise ValueError("dues must be a number") from None
    if not dues.is_finite() or not 0 <= dues < Decimal("1e10"):
        raise ValueError("dues must be between 0 and 9,999,999,999.99")
    fields = {"borrower_name": text("borrower_name")[:200], "borrower_phone": normalize_mobile(text("borrower_phone")),
              "dues": dues.quantize(Decimal("0.01")), "agency": agency}
    if text("dpd"):
        if not text("dpd").isdigit() or int(text("dpd")) > 100000:
            raise ValueError("dpd must be a whole number of days")
        fields["dpd"] = int(text("dpd"))
    if text("guarantor_name"):
        fields["guarantor_name"] = text("guarantor_name")[:200]
    if text("guarantor_phone"):
        fields["guarantor_phone"] = normalize_mobile(text("guarantor_phone"))
    if text("status"):
        if text("status") not in {"open", "paid", "closed"}:
            raise ValueError(f"unknown status {text('status')!r}")
        fields["status"] = text("status")
    if text("agent_username"):
        agent = agents.get((agency.pk, text("agent_username")))
        if agent is None:
            raise ValueError(f"no active agent {text('agent_username')!r} in {agency.name}")
        fields["agent"] = agent
    return loan_id, fields


def import_accounts(lender, stream):
    """Create or update accounts from a CSV. Returns (created, updated, errors). Bad rows are skipped, not fatal."""
    reader = csv.DictReader(stream)
    missing = REQUIRED_COLUMNS - set(reader.fieldnames or [])
    if missing:
        return 0, 0, [f"missing columns: {', '.join(sorted(missing))}"]
    agencies = {a.name.casefold(): a for a in lender.agencies.filter(active=True)}
    agents = {(a.agency_id, a.user.get_username()): a
              for a in Agent.objects.filter(agency__lender=lender, active=True).select_related("user")}
    created = updated = 0
    errors = []
    for row in reader:
        if created + updated + len(errors) >= MAX_IMPORT_ROWS:
            errors.append(f"stopped after {MAX_IMPORT_ROWS} rows; split the file")
            break
        try:
            loan_id, fields = _clean_row(row, agencies, agents)
        except ValueError as exc:
            errors.append(f"line {reader.line_num}: {exc}")
            continue
        account = Account.objects.filter(lender=lender, loan_id=loan_id).first()
        previous_agency, previous_agent = (account.agency_id, account.agent_id) if account else (None, None)
        if account is None:
            account = Account(lender=lender, loan_id=loan_id)
            created += 1
        else:
            updated += 1
        if fields["agency"].pk != previous_agency and "agent" not in fields:
            fields["agent"] = None  # the old agent belongs to the old agency
        for key, value in fields.items():
            setattr(account, key, value)
        account.save()
        if (account.agency_id, account.agent_id) != (previous_agency, previous_agent):
            log(account, "assignment", agency_id=account.agency_id, agent=account.agent,
                detail={"from_agency": previous_agency, "from_agent": previous_agent})
        if account.status == "open":
            agency_changed = previous_agency is not None and previous_agency != account.agency_id
            send_notice(account, "agency_change" if agency_changed else "pre_contact")
    return created, updated, errors


def record_outcome(agent, account, outcome, note, now):
    if outcome not in OUTCOMES:
        raise ValueError("Pick an outcome from the list.")
    with transaction.atomic():
        if outcome == "sensitive":
            account.paused_until = now + dt.timedelta(days=account.lender.sensitive_pause_days)
            account.save(update_fields=["paused_until", "updated_at"])
        log(account, "outcome", agency_id=account.agency_id, agent=agent, reason=outcome, detail={"note": note[:500]})


def set_preference(agent, account, avoid_from, avoid_to, outside_hours_today, now):
    """Record the borrower's timing requests (para 100Y(4)). Raises ValueError on bad input."""
    changed = {}
    if avoid_from or avoid_to:
        if not (TIME_RE.match(avoid_from) and TIME_RE.match(avoid_to)):
            raise ValueError("Times must look like 13:00.")
        if avoid_from >= avoid_to:
            raise ValueError("The start time must be before the end time.")
        if len(account.avoid_windows) >= 5:
            raise ValueError("Up to 5 windows. Clear one first.")
        account.avoid_windows = [*account.avoid_windows, [avoid_from, avoid_to]]
        changed["avoid_windows"] = account.avoid_windows
    if outside_hours_today:
        local = timezone.localtime(now)
        day_start = local.replace(hour=0, minute=0, second=0, microsecond=0)
        spoke_today = ContactEvent.objects.filter(account=account, kind="call_result", status="completed",
                                                  party="borrower", duration_seconds__gt=0,
                                                  created_at__gte=day_start).exists()
        if not spoke_today:
            raise ValueError("Record an out-of-hours request only after a recorded call with the borrower today.")
        account.outside_hours_ok_until = local.replace(hour=23, minute=59, second=0, microsecond=0)
        changed["outside_hours_ok_until"] = account.outside_hours_ok_until.isoformat()
    if not changed:
        raise ValueError("Nothing to save.")
    with transaction.atomic():
        account.save(update_fields=[*changed, "updated_at"])
        log(account, "preference", agency_id=account.agency_id, agent=agent, detail=changed)
