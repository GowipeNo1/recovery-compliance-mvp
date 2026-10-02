"""Decides whether a recovery call may be placed. Deterministic: no AI, no network."""

import datetime as dt

from django.utils import timezone

from .models import ContactEvent

CALL_WINDOW = (dt.time(8), dt.time(19))  # para 100Y(4)

REASONS = {
    "agent_inactive": "Your agent profile is inactive.",
    "not_assigned": "This account is not assigned to you.",
    "agency_not_engaged": "Your agency isn't currently engaged for this account.",
    "no_iibf_certificate": "A valid IIBF debt recovery agent certificate is required (para 100I).",
    "account_not_open": "This account is closed or paid.",
    "paused_sensitive_occasion": "Calls are paused for a sensitive occasion (para 100Y(6)).",
    "no_number_for_party": "There is no number on record for this person.",
    "no_pre_contact_notice": "This person hasn't been sent the agency notice on this number yet.",
    "outside_calling_hours": "Outside calling hours (08:00–19:00, para 100Y(4)).",
    "borrower_asked_not_now": "The borrower asked not to be called at this time.",
    "daily_attempt_limit": "Daily call-attempt limit reached for this account.",
    "weekly_attempt_limit": "Weekly call-attempt limit reached for this account.",
    "daily_connected_limit": "Daily limit of connected calls reached for this account.",
    "telephony_error": "The call couldn't be placed. Try again shortly.",
}


def check(agent, account, party, now):
    """Return a reason code from REASONS if the call may not be placed, or "" if it may."""
    local = timezone.localtime(now)
    today = local.date()
    if not agent.active:
        return "agent_inactive"
    if account.agent_id != agent.pk:
        return "not_assigned"
    if account.agency_id != agent.agency_id or not agent.agency.engaged_on(today):
        return "agency_not_engaged"
    if not agent.certificate_ok(today):
        return "no_iibf_certificate"
    if account.status != "open":
        return "account_not_open"
    if account.paused_until and now < account.paused_until:
        return "paused_sensitive_occasion"
    number = account.number_for(party)
    if not number:
        return "no_number_for_party"
    notices = ContactEvent.objects.filter(account=account, agency_id=account.agency_id, kind="notice",
                                          party=party, number=number)
    if not notices.exists():
        return "no_pre_contact_notice"
    in_window = CALL_WINDOW[0] <= local.time() < CALL_WINDOW[1]
    consented = party == "borrower" and account.outside_hours_ok_until and now < account.outside_hours_ok_until
    if not in_window and not consented:
        return "outside_calling_hours"
    clock = local.strftime("%H:%M")
    if any(start <= clock < end for start, end in account.avoid_windows):
        return "borrower_asked_not_now"
    day_start = local.replace(hour=0, minute=0, second=0, microsecond=0)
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
