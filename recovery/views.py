import datetime as dt
import hmac
import io
import json
import logging

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.core.exceptions import PermissionDenied
from django.db.models import Case, Count, IntegerField, Q, Value, When
from django.http import FileResponse, Http404, HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from . import access, evidence, policy, review, services
from .models import Account, Agency, Agent, ContactEvent, Lender, Recording, ReviewFlag, Transcript

logger = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 5 * 1024 * 1024


def _ops(perm):
    """Staff pages: anyone not allowed goes to the staff (two-factor) login."""
    return permission_required(perm, login_url="staff_login")


def _agent(request):
    try:
        agent = request.user.agent
    except Agent.DoesNotExist:
        raise PermissionDenied("Only recovery agents can use this page.") from None
    if not agent.active or not agent.agency.engaged_on(timezone.localdate()):
        raise PermissionDenied("Your agent profile or your agency's engagement is inactive.")
    return agent


def _my_account(request, pk):
    agent = _agent(request)
    return agent, get_object_or_404(Account.objects.select_related("lender", "agency"), pk=pk, agent=agent,
                                    status="open")


@login_required
def agent_home(request):
    agent = _agent(request)
    accounts = Account.objects.filter(agent=agent, status="open").order_by("-dpd", "loan_id")
    return render(request, "recovery/accounts.html", {"accounts": accounts})


@login_required
def account_detail(request, pk):
    agent, account = _my_account(request, pk)
    access.audit(request, "account_viewed", account=account)
    now = timezone.now()
    parties = [party for party in services.PARTY_KEYS if account.number_for(party)]
    calls = [(party, account.name_for(party), policy.REASONS.get(policy.check(agent, account, party, now)))
             for party in parties]
    visits = []  # only for accounts the lender sent for field visits (para 100L)
    if account.events.filter(kind="notice", reason="field_visit", agency_id=account.agency_id).exists():
        visits = [(party, account.name_for(party),
                   policy.REASONS.get(policy.check(agent, account, party, now, channel="visit"))) for party in parties]
    events = account.events.select_related("agent__user")[:30]
    return render(request, "recovery/account.html", {
        "account": account, "parties": calls, "visits": visits, "events": events, "outcomes": services.OUTCOMES})


@login_required
@require_POST
def call(request, pk):
    agent, account = _my_account(request, pk)
    party = request.POST.get("party")
    if party not in services.PARTY_KEYS:
        return HttpResponseBadRequest("Unknown party.")
    reason = services.place_call(agent, account, party, timezone.now())
    if reason:
        messages.error(request, policy.REASONS.get(reason, reason))
    else:
        messages.success(request, "Calling: your phone will ring first, then the borrower's.")
    return redirect("account", pk=account.pk)


@login_required
@require_POST
def visit(request, pk):
    agent, account = _my_account(request, pk)
    party = request.POST.get("party")
    if party not in services.PARTY_KEYS:
        return HttpResponseBadRequest("Unknown party.")
    reason = services.log_visit(agent, account, party, request.POST.get("note", ""), timezone.now())
    if reason:
        messages.error(request, policy.REASONS.get(reason, reason))
    else:
        messages.success(request, "Visit logged. Show your ID card, authorisation letter and the visit notice.")
    return redirect("account", pk=account.pk)


@login_required
@require_POST
def outcome(request, pk):
    agent, account = _my_account(request, pk)
    try:
        services.record_outcome(agent, account, request.POST.get("outcome", ""), request.POST.get("note", ""),
                                timezone.now())
        messages.success(request, "Outcome saved.")
    except ValueError as exc:
        messages.error(request, str(exc))
    return redirect("account", pk=account.pk)


@login_required
@require_POST
def preference(request, pk):
    agent, account = _my_account(request, pk)
    try:
        services.set_preference(agent, account, request.POST.get("avoid_from", "").strip(),
                                request.POST.get("avoid_to", "").strip(),
                                request.POST.get("outside_hours_today") == "on", timezone.now())
        messages.success(request, "Borrower preference saved.")
    except ValueError as exc:
        messages.error(request, str(exc))
    return redirect("account", pk=account.pk)


@_ops(["recovery.add_account", "recovery.change_account"])
def import_view(request):
    context = {"lenders": Lender.objects.order_by("name")}
    if request.method == "POST":
        lender_pk = request.POST.get("lender", "")
        lender = get_object_or_404(Lender, pk=lender_pk) if lender_pk.isdigit() else None
        upload = request.FILES.get("file")
        if lender is None or upload is None or upload.size > MAX_UPLOAD_BYTES:
            messages.error(request, "Choose a lender and a CSV file under 5 MB.")
        else:
            try:
                text = io.StringIO(upload.read().decode("utf-8-sig"))  # decode fully first: no half-imported files
            except UnicodeDecodeError:
                messages.error(request, "The file must be UTF-8 encoded CSV.")
            else:
                created, updated, errors = services.import_accounts(lender, text)
                access.audit(request, "accounts_imported", lender=lender.code, created=created, updated=updated,
                             errors=len(errors))
                context.update(created=created, updated=updated, errors=errors, done=True)
    return render(request, "recovery/import.html", context)


def _check_token(token):
    expected = settings.EXOTEL_WEBHOOK_TOKEN
    if not expected or not hmac.compare_digest(token.encode(), expected.encode()):
        raise Http404


@csrf_exempt
@require_http_methods(["GET", "POST"])
def exotel_status(request, token):
    _check_token(token)
    if request.method == "GET":  # Passthru applet in inbound flows
        payload = request.GET.dict()
    elif request.content_type == "application/json":
        try:
            payload = json.loads(request.body or b"{}")
        except ValueError:
            return HttpResponseBadRequest("Invalid JSON")
        if not isinstance(payload, dict):
            return HttpResponseBadRequest("Expected an object")
    else:
        payload = request.POST.dict()
    try:
        services.record_call_result(payload)
    except ValueError:
        return HttpResponseBadRequest("CallSid missing")
    except LookupError:
        raise Http404 from None
    return HttpResponse("ok")


@csrf_exempt
@require_GET
def exotel_inbound(request, token):
    _check_token(token)
    routing = services.route_inbound(request.GET)
    if routing is None:
        return HttpResponse("no destination", status=503)  # Exotel then uses the flow's fallback URL
    return JsonResponse(routing)


@_ops("recovery.change_reviewflag")
def review_queue(request):
    flags = (ReviewFlag.objects.filter(status="pending")
             .select_related("transcript__recording__event__account", "transcript__recording__event__agent__user")
             .order_by(Case(When(severity="high", then=Value(0)), When(severity="medium", then=Value(1)),
                            default=Value(2), output_field=IntegerField()), "created_at")[:100])
    return render(request, "recovery/review_queue.html", {"flags": flags, "clauses": ReviewFlag.CLAUSES})


@_ops("recovery.change_reviewflag")
def review_flag(request, pk):
    flag = get_object_or_404(ReviewFlag.objects.select_related("transcript__recording__event__account"), pk=pk)
    if request.method == "POST":
        try:
            review.decide(flag, request.user, request.POST.get("decision", ""), request.POST.get("note", ""))
            messages.success(request, "Decision saved.")
            return redirect("review_queue")
        except ValueError as exc:
            messages.error(request, str(exc))
    access.audit(request, "call_reviewed", account=flag.transcript.recording.event.account, flag=flag.pk)
    return render(request, "recovery/review_flag.html", {"flag": flag, "clauses": ReviewFlag.CLAUSES})


@_ops("recovery.view_recording")
def recording_audio(request, pk):
    recording = get_object_or_404(Recording.objects.select_related("event__account"), pk=pk)
    access.audit(request, "recording_played", account=recording.event.account, recording=recording.pk)
    if not recording.file:
        raise Http404
    try:
        audio = recording.file.open("rb")
    except OSError:
        logger.error("Recording %s is missing from storage", recording.pk)  # a retention breach: needs a person
        raise Http404 from None
    return FileResponse(audio, content_type="audio/mpeg")


@_ops("recovery.view_contactevent")
def evidence_pack(request, pk):
    account = get_object_or_404(Account, pk=pk)
    pack, filename = evidence.build_pack(account, request.user)
    access.audit(request, "evidence_exported", account=account, file=filename)
    return FileResponse(pack, as_attachment=True, filename=filename, content_type="application/zip")


@_ops("recovery.view_contactevent")
def dashboard(request):
    days = int(request.GET.get("days", "7")) if request.GET.get("days", "7") in ("1", "7", "30") else 7
    since = timezone.now() - dt.timedelta(days=days)
    today = timezone.localdate()
    rows = []
    for agency in Agency.objects.filter(active=True).select_related("lender").order_by("lender__name", "name"):
        events = ContactEvent.objects.filter(agency=agency, created_at__gte=since)
        counts = events.aggregate(
            attempts=Count("pk", filter=Q(kind="call_attempt")), blocked=Count("pk", filter=Q(kind="call_blocked")),
            connected=Count("pk", filter=Q(kind="call_result", status="completed", duration_seconds__gt=0)),
            missing_recordings=Count("pk", filter=Q(kind="call_result", status="completed", duration_seconds__gt=0)
                                     & (Q(recording__isnull=True) | Q(recording__file=""))))
        flags = ReviewFlag.objects.filter(transcript__recording__event__agency=agency)
        agents = list(agency.agents.filter(active=True))
        top = (events.filter(kind="call_blocked").values("reason").annotate(n=Count("pk")).order_by("-n")[:3])
        rows.append({
            "agency": agency, **counts,
            "flags_pending": flags.filter(status="pending").count(),  # all open work, whatever the call date
            "flags_confirmed": flags.filter(status="confirmed", reviewed_at__gte=since).count(),
            "agents": len(agents),
            "uncertified": sum(1 for a in agents if not a.certificate_ok(today + dt.timedelta(days=30))),
            "checks_due": sum(1 for a in agents
                              if not a.antecedents_ok(today + dt.timedelta(days=30), agency.lender.antecedent_recheck_days)),
            "top_blocks": [(policy.REASONS.get(r["reason"], r["reason"]), r["n"]) for r in top],
        })
    stuck = (Q(state="failed", attempts__gte=review.MAX_ATTEMPTS)
             | Q(state="done", reviewed_at__isnull=True, review_errors__gte=review.MAX_ATTEMPTS))
    pipeline = {"stuck": Transcript.objects.filter(stuck).count(),
                "queued": Transcript.objects.filter(reviewed_at__isnull=True).exclude(stuck).count()
                + Recording.objects.exclude(file="").filter(transcript__isnull=True).count()}
    return render(request, "recovery/dashboard.html",
                  {"rows": rows, "days": days, "pipeline": pipeline, "max_attempts": review.MAX_ATTEMPTS})


def agency_list(request, code):
    """Public list of recovery agencies a lender engages (RBI para 100K). Lenders link to it from their website."""
    lender = get_object_or_404(Lender, code=code)
    today = timezone.localdate()
    agencies = [a for a in lender.agencies.order_by("name") if a.engaged_on(today)]
    updated = max((a.updated_at for a in lender.agencies.all()), default=None)
    return render(request, "recovery/agency_list.html", {"lender": lender, "agencies": agencies, "updated": updated})
