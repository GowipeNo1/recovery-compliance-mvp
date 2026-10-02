"""Who gets in, and what they looked at. Agents log in with a code sent by SMS to their registered mobile; staff log
in with a password plus an authenticator app (TOTP). Logins and access to borrower data go to an append-only audit
log (para 100O)."""

import base64
import datetime as dt
import hashlib
import hmac
import logging
import secrets
import struct
import time
import urllib.parse

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, get_user_model, login, logout
from django.contrib.auth.views import redirect_to_login
from django.db import IntegrityError, transaction
from django.db.models import F
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_http_methods

from . import exotel
from .models import Agent, AuditEvent, LoginCode, TwoFactor
from .services import normalize_mobile

CODE_TTL = dt.timedelta(minutes=5)
MAX_CODE_TRIES = 5  # wrong entries before a code stops working
MAX_CODES_PER_HOUR = 5  # SMS per agent, which also caps the SMS bill
MAX_CODES_PER_DAY = 10
MAX_FAILURES = 5  # failed staff logins before a lockout: per address for passwords, per user for authenticator codes
LOCKOUT = dt.timedelta(minutes=15)
PENDING_SECONDS = 300  # time allowed between the password and the authenticator code
TWO_FACTOR_KEY = "two_factor"
NEW_SECRET_KEY = "staff_new_secret"
BACKEND = "django.contrib.auth.backends.ModelBackend"
ISSUER = "Recovery calls"
# Register on DLT with both placeholders as {#var#}.
LOGIN_SMS = "{code} is your login code for {lender} recovery calls. It expires in 5 minutes. Do not share it."
logger = logging.getLogger(__name__)


def privileged(user):
    """Staff rights or any permission: such users must log in with two factors."""
    return user.is_staff or user.is_superuser or bool(user.get_all_permissions())


def _ip(request):
    return request.META.get("REMOTE_ADDR") or None


def audit(request, action, *, user=None, account=None, username="", **detail):
    """Append one audit row. `user` defaults to whoever is logged in; `username` keeps what a failed login typed."""
    if user is None and request.user.is_authenticated:
        user = request.user
    AuditEvent.objects.create(user=user, username=(user.get_username() if user else username)[:150], action=action,
                              account=account, ip=_ip(request), detail=detail)


def _failures(username, step, ip=None):
    """Recent failed staff logins at this step. Password failures count per address, so a stranger who knows a
    username can't lock its owner out; authenticator failures need the password, so they count per user."""
    recent = AuditEvent.objects.filter(action="login_failed", username=username[:150], detail__step=step,
                                       at__gte=timezone.now() - LOCKOUT)
    return (recent.filter(ip=ip) if step == "password" else recent).count()


def totp(secret, at):
    """The 6-digit RFC 6238 code (SHA-1, 30-second steps) for Unix time `at`."""
    digest = hmac.new(base64.b32decode(secret), struct.pack(">Q", int(at // 30)), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    return f"{(struct.unpack('>I', digest[offset:offset + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


def new_secret():
    return base64.b32encode(secrets.token_bytes(20)).decode()


def _matching_step(secret, code, now=None):
    """The 30-second step the code belongs to (this one or a neighbour, for clock drift), or None."""
    now = time.time() if now is None else now
    code = str(code).strip().encode()
    for step in (int(now // 30) - 1, int(now // 30), int(now // 30) + 1):
        if hmac.compare_digest(totp(secret, step * 30).encode(), code):
            return step
    return None


def verify_totp(two_factor, code, now=None):
    """True for a valid code whose step hasn't been used: each code works once, even from parallel requests."""
    step = _matching_step(two_factor.secret, code, now)
    if step is None or not TwoFactor.objects.filter(pk=two_factor.pk, last_step__lt=step).update(last_step=step):
        return False
    two_factor.last_step = step
    return True


def _enrol(user, secret, step):
    """Save the authenticator only now that a code proves the app holds the key."""
    try:
        with transaction.atomic():
            TwoFactor.objects.filter(user=user, confirmed_at__isnull=True).delete()  # left by older versions
            TwoFactor.objects.create(user=user, secret=secret, confirmed_at=timezone.now(), last_step=step)
    except IntegrityError:  # another session enrolled first
        return False
    return True


def _code_hash(user, code):
    return hmac.new(settings.SECRET_KEY.encode(), f"{user.pk}:{code}".encode(), hashlib.sha256).hexdigest()


def _sms_login_allowed(user):
    return user.is_active and not privileged(user)


def _send_code(request, agent):
    user, lender = agent.user, agent.agency.lender
    code = f"{secrets.randbelow(1_000_000):06d}"
    LoginCode.objects.filter(user=user, used=False).update(used=True)  # only the newest code works
    LoginCode.objects.create(user=user, code_hash=_code_hash(user, code))
    try:
        exotel.send_sms(lender, agent.phone, LOGIN_SMS.format(code=code, lender=lender.name),
                        lender.login_sms_template_id)
    except exotel.ExotelError as exc:
        audit(request, "login_code_failed", user=user, error=str(exc)[:300])
        return
    if settings.EXOTEL_DRY_RUN:
        logger.warning("Dry run, no SMS sent: login code for %s is %s", user.get_username(), code)
    audit(request, "login_code_sent", user=user)


@require_http_methods(["GET", "POST"])
def agent_login(request):
    if request.method == "POST":
        try:
            phone = normalize_mobile(request.POST.get("phone", ""))
        except ValueError:
            messages.error(request, "Enter your 10-digit mobile number.")
            return render(request, "registration/login.html")
        agent = (Agent.objects.filter(phone=phone, active=True, agency__active=True)
                 .select_related("user", "agency__lender").first())
        request.session["login_user"] = None
        if agent is not None and _sms_login_allowed(agent.user):
            request.session["login_user"] = agent.user.pk
            now = timezone.now()
            today = LoginCode.objects.filter(user=agent.user, created_at__gte=now - dt.timedelta(days=1))
            if (today.count() < MAX_CODES_PER_DAY
                    and today.filter(created_at__gte=now - dt.timedelta(hours=1)).count() < MAX_CODES_PER_HOUR):
                _send_code(request, agent)
        return redirect("login_code")  # the same answer whether or not the number is registered
    return render(request, "registration/login.html")


@require_http_methods(["GET", "POST"])
def agent_login_code(request):
    if request.method == "POST":
        user = get_user_model().objects.filter(pk=request.session.get("login_user") or 0).first()
        entry = user and (LoginCode.objects.filter(user=user, used=False, created_at__gte=timezone.now() - CODE_TTL)
                          .order_by("-pk").first())
        # claim a try before comparing, so parallel guesses can't exceed MAX_CODE_TRIES
        claimed = bool(entry) and _sms_login_allowed(user) and LoginCode.objects.filter(
            pk=entry.pk, attempts__lt=MAX_CODE_TRIES).update(attempts=F("attempts") + 1)
        if (claimed and hmac.compare_digest(entry.code_hash, _code_hash(user, request.POST.get("code", "").strip()))
                and LoginCode.objects.filter(pk=entry.pk, used=False).update(used=True)):
            request.session.pop("login_user", None)
            login(request, user, backend=BACKEND)
            audit(request, "login", method="sms")
            return redirect("agent_home")
        audit(request, "login_failed", user=user or None, step="sms_code")
        messages.error(request, "That code is wrong or has expired.")
    return render(request, "registration/login_code.html")


def _next_url(request):
    url = request.POST.get("next") or request.GET.get("next") or ""
    allowed = url.startswith("/") and url_has_allowed_host_and_scheme(
        url, allowed_hosts={request.get_host()}, require_https=request.is_secure())
    return url if allowed else ""


@require_http_methods(["GET", "POST"])
def staff_login(request):
    if request.method == "POST":
        username = request.POST.get("username", "")[:150]
        if _failures(username, "password", _ip(request)) >= MAX_FAILURES:
            messages.error(request, "Too many attempts. Try again in 15 minutes.")
        else:
            user = authenticate(request, username=username, password=request.POST.get("password", ""))
            if user is not None and privileged(user):
                request.session["staff_pending"] = [user.pk, time.time()]
                request.session["staff_next"] = _next_url(request)
                return redirect("staff_code")
            audit(request, "login_failed", username=username, step="password")
            messages.error(request, "Wrong username or password. Agents log in with their mobile number.")
    return render(request, "registration/staff_login.html", {"next": _next_url(request)})


def _pending_staff(request):
    user_pk, started = request.session.get("staff_pending") or (None, 0)
    if time.time() - started > PENDING_SECONDS:
        return None
    user = get_user_model().objects.filter(pk=user_pk, is_active=True).first()
    return user if user is not None and privileged(user) else None


@require_http_methods(["GET", "POST"])
def staff_code(request):
    user = _pending_staff(request)
    if user is None:
        request.session.pop("staff_pending", None)
        return redirect("staff_login")
    two_factor = TwoFactor.objects.filter(user=user, confirmed_at__isnull=False).first()
    # until the first code proves it, the new key lives only in this session, so nobody else ever sees it
    secret = two_factor.secret if two_factor else request.session.setdefault(NEW_SECRET_KEY, new_secret())
    if request.method == "POST":
        if _failures(user.get_username(), "authenticator") >= MAX_FAILURES:
            request.session.pop("staff_pending", None)
            messages.error(request, "Too many attempts. Try again in 15 minutes.")
            return redirect("staff_login")
        code = request.POST.get("code", "")
        if two_factor:
            ok = verify_totp(two_factor, code)
        else:
            step = _matching_step(secret, code)
            ok = step is not None and _enrol(user, secret, step)
        if ok:
            next_url = request.session.get("staff_next", "")
            login(request, user, backend=BACKEND)
            for key in ("staff_pending", "staff_next", NEW_SECRET_KEY):
                request.session.pop(key, None)
            request.session[TWO_FACTOR_KEY] = True
            audit(request, "login", method="password+authenticator", enrolled=two_factor is None)
            return redirect(next_url or "dashboard")
        audit(request, "login_failed", user=user, step="authenticator")
        messages.error(request, "That code didn't match. Check that your phone sets its clock automatically.")
    context = {"enrolling": two_factor is None}
    if two_factor is None:
        label = urllib.parse.quote(f"{ISSUER}:{user.get_username()}")
        context.update(secret=secret, uri=f"otpauth://totp/{label}?secret={secret}&issuer={urllib.parse.quote(ISSUER)}")
    return render(request, "registration/staff_code.html", context)


def two_factor_middleware(get_response):
    """Anyone with staff rights or permissions must have come through the two-factor login; others are logged out."""
    def middleware(request):
        if request.user.is_authenticated and privileged(request.user) and not request.session.get(TWO_FACTOR_KEY):
            logout(request)
            return redirect_to_login(request.get_full_path(), reverse("staff_login"))
        return get_response(request)
    return middleware
