"""Decides whether a recovery call may be placed. Deterministic: no AI, no network."""

import datetime as dt

from django.db.models import Max
from django.utils import timezone

from .models import ContactEvent

CALL_WINDOW = (dt.time(8), dt.time(19))  # para 100Y(4)
AGENCY_NOTICES = ("pre_contact", "agency_change")  # the notices that let an agency call (100L, 100M)
VISIT_NOTICE_LEAD = dt.timedelta(days=1)  # para 100L: "at least one day prior to the first visit", read as 24 hours

REASONS = {
    "agent_inactive": "Your agent profile is inactive.",
    "not_assigned": "This account is not assigned to you.",
    "agency_not_engaged": "Your agency isn't currently engaged for this account.",
    "no_iibf_certificate": "A valid IIBF debt recovery agent certificate is required (para 100I).",
    "antecedents_not_verified": "Your background verification is missing or overdue (para 100H).",
    "account_not_open": "This account is closed or paid.",
    "paused_sensitive_occasion": "Calls are paused for a sensitive occasion (para 100Y(6)).",
    "no_number_for_party": "There is no number on record for this person.",
    "no_pre_contact_notice": "This person hasn't been sent the agency notice on this number yet.",
    "no_visit_notice": "This person must get the field-visit notice at least 24 hours before the first visit (para 100L).",
    "outside_calling_hours": "Outside contact hours (08:00–19:00, para 100Y(4)).",
    "borrower_asked_not_now": "The borrower asked not to be called at this time.",
    "daily_attempt_limit": "Daily call-attempt limit reached for this account.",
    "weekly_attempt_limit": "Weekly call-attempt limit reached for this account.",
    "daily_connected_limit": "Daily limit of connected calls reached for this account.",
    "telephony_error": "The call couldn't be placed. Try again shortly.",
}


def live_notices(account, party, number):
    """Notices to this number about the account's agency that still stand. A termination notice cancels everything
    sent before it, so an agency that comes back has to notify again."""
    sent = ContactEvent.objects.filter(account=account, agency_id=account.agency_id, kind="notice", party=party,
                                       number=number)
    ended = sent.filter(reason="agency_termination").aggregate(at=Max("created_at"))["at"]
    return sent.filter(created_at__gt=ended) if ended else sent


def check(agent, account, party, now, channel="call"):
    """Return a reason code from REASONS if the call (or, with channel="visit", the field visit) may not go ahead,
    or "" if it may."""
    local = timezone.localtime(now)
    today = local.date()
    day_start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    if not agent.active:
        return "agent_inactive"
    if account.agent_id != agent.pk:
        return "not_assigned"
    if account.agency_id != agent.agency_id or not agent.agency.engaged_on(today):
        return "agency_not_engaged"
    if not agent.certificate_ok(today):
        return "no_iibf_certificate"
    if not agent.antecedents_ok(today, account.lender.antecedent_recheck_days):
        return "antecedents_not_verified"
    if account.status != "open":
        return "account_not_open"
    if account.paused_until and now < account.paused_until:
        return "paused_sensitive_occasion"
    number = account.number_for(party)
    if not number:
        return "no_number_for_party"
    notices = live_notices(account, party, number)
    if channel == "visit":
        if not notices.filter(reason="field_visit", created_at__lte=now - VISIT_NOTICE_LEAD).exists():
            return "no_visit_notice"
    elif not notices.filter(reason__in=AGENCY_NOTICES).exists():
        return "no_pre_contact_notice"
    in_window = CALL_WINDOW[0] <= local.time() < CALL_WINDOW[1]
    consented = (channel == "call" and party == "borrower" and account.outside_hours_ok_until
                 and now < account.outside_hours_ok_until)
    if not in_window and not consented:
        return "outside_calling_hours"
    clock = local.strftime("%H:%M")
    if any(start <= clock < end for start, end in account.avoid_windows):
        return "borrower_asked_not_now"
    if channel == "visit":
        return ""
    lender = account.lender
    # Attempts are logged before dialling, so failed and timed-out dials count too.
    attempts = ContactEvent.objects.filter(account=account, kind="call_attempt")
    if attempts.filter(created_at__gte=day_start).count() >= lender.max_attempts_per_day:
        return "daily_attempt_limit"
    if attempts.filter(created_at__gte=now - dt.timedelta(days=7)).count() >= lender.max_attempts_per_week:
        return "weekly_attempt_limit"
    connected = (ContactEvent.objects.filter(account=account, kind="call_result", status="completed",
                                             duration_seconds__gt=0, created_at__gte=day_start)
                 .exclude(origin__kind="inbound_call"))
    if connected.count() >= lender.max_connected_per_day:
        return "daily_connected_limit"
    return ""
