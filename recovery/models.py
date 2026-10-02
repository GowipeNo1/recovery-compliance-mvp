import datetime as dt
import re
import string

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils import timezone

PARTIES = [("borrower", "Borrower"), ("guarantor", "Guarantor")]

# RBI recovery directions (6 Aug 2026) para 100I: new agents need the IIBF certificate from 1 Jan 2027;
# agents already engaged by then have one year to get it.
RULES_START = dt.date(2027, 1, 1)
CERT_GRACE_END = dt.date(2028, 1, 1)


class Lender(models.Model):
    name = models.CharField(max_length=200)
    code = models.SlugField(unique=True, help_text="Exotel credentials are read from env EXOTEL_<CODE>_KEY / _TOKEN.")
    caller_id = models.CharField("1600-series caller ID (ExoPhone)", max_length=20)
    exotel_sid = models.CharField(max_length=100, blank=True)
    exotel_subdomain = models.CharField(max_length=100, default="api.exotel.com")
    sms_sender_id = models.CharField("DLT SMS header", max_length=20, blank=True)
    dlt_entity_id = models.CharField(max_length=30, blank=True)
    recording_notice_audio_url = models.URLField(
        blank=True, help_text="Audio played to both sides at the start of each call: 'this call is recorded' (100P).")
    fallback_number = models.CharField(max_length=20, blank=True, help_text="Inbound calls go here if no agent is assigned.")
    grievance_name = models.CharField(max_length=200, blank=True)
    grievance_email = models.EmailField(blank=True)
    grievance_phone = models.CharField(max_length=30, blank=True)
    grievance_address = models.CharField(max_length=300, blank=True)
    max_attempts_per_day = models.PositiveSmallIntegerField(default=3)
    max_attempts_per_week = models.PositiveSmallIntegerField(default=12)
    max_connected_per_day = models.PositiveSmallIntegerField(default=2)
    sensitive_pause_days = models.PositiveSmallIntegerField(default=7)
    antecedent_recheck_days = models.PositiveSmallIntegerField(
        default=365, help_text="Para 100H: re-verify each agent's antecedents this often, as your policy sets.")
    login_sms_template_id = models.CharField(
        "DLT template ID for agents' login code SMS", max_length=30, blank=True,
        help_text="Register the login SMS text shown in the README under your DLT entity.")
    # 100P keeps recordings six months from the call; 184 days covers the longest six-month span.
    retention_days = models.PositiveSmallIntegerField(default=184)

    def __str__(self):
        return self.name

    def clean(self):
        if self.retention_days < 184:
            raise ValidationError({"retention_days": "RBI para 100P needs at least six months (184 days)."})
        if not self.exotel_subdomain.endswith(".exotel.com"):
            raise ValidationError({"exotel_subdomain": "Must be an Exotel API host, e.g. api.exotel.com."})

    @property
    def env_prefix(self):
        return "EXOTEL_" + self.code.upper().replace("-", "_")

    def grievance_footer(self):
        parts = [self.grievance_name, self.grievance_email, self.grievance_phone, self.grievance_address]
        if not all(parts):
            raise ValueError("grievance officer name, email, phone and address are all required (para 100AA)")
        return "Grievance officer: " + ", ".join(parts)


class Agency(models.Model):
    lender = models.ForeignKey(Lender, models.PROTECT, related_name="agencies")
    name = models.CharField(max_length=200)
    entity_type = models.CharField(max_length=20, choices=[("corporate", "Corporate"), ("individual", "Individual")])
    address = models.TextField(blank=True)
    purpose = models.CharField(max_length=20, default="recovery",
                               choices=[("recovery", "Recovery"), ("possession", "Possession of security")])
    engaged_from = models.DateField()
    engaged_to = models.DateField(null=True, blank=True)
    active = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = "agencies"
        constraints = [models.UniqueConstraint(fields=["lender", "name"], name="unique_agency_per_lender")]

    def __str__(self):
        return self.name

    def engaged_on(self, today):
        return self.active and self.engaged_from <= today and (self.engaged_to is None or today <= self.engaged_to)


class Agent(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, models.CASCADE)
    agency = models.ForeignKey(Agency, models.PROTECT, related_name="agents")
    phone = models.CharField(max_length=20, help_text="Mobile the call bridge rings first, E.164 (+91…).")
    iibf_certificate_no = models.CharField(max_length=50, blank=True)
    iibf_certificate_expiry = models.DateField(null=True, blank=True)
    engaged_on = models.DateField(default=timezone.localdate)
    antecedents_verified_on = models.DateField(null=True, blank=True, help_text="Para 100H background check.")
    active = models.BooleanField(default=True)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=["phone"], condition=Q(active=True), name="one_active_agent_per_phone",  # the phone is the login
            violation_error_message="Another active agent already uses this mobile number.")]

    def __str__(self):
        return self.user.get_username()

    def clean(self):
        if self.active and not re.fullmatch(r"\+91[6-9][0-9]{9}", self.phone or ""):
            raise ValidationError({"phone": "Use +91 followed by the 10-digit mobile number."})
        if self.antecedents_verified_on and self.antecedents_verified_on > timezone.localdate():
            raise ValidationError({"antecedents_verified_on": "A background check can't be dated in the future."})

    def antecedents_ok(self, today, recheck_days):
        """Para 100H: verified before engagement, and again within the lender's re-check period."""
        verified = self.antecedents_verified_on
        return verified is not None and verified <= today < verified + dt.timedelta(days=recheck_days)

    def certificate_ok(self, today):
        if self.iibf_certificate_no and (self.iibf_certificate_expiry is None or self.iibf_certificate_expiry >= today):
            return True
        return self.engaged_on < RULES_START and today < CERT_GRACE_END


class Account(models.Model):
    lender = models.ForeignKey(Lender, models.PROTECT, related_name="accounts")
    loan_id = models.CharField(max_length=60)
    borrower_name = models.CharField(max_length=200)
    borrower_phone = models.CharField(max_length=20)
    guarantor_name = models.CharField(max_length=200, blank=True)
    guarantor_phone = models.CharField(max_length=20, blank=True)
    dues = models.DecimalField(max_digits=12, decimal_places=2)
    dpd = models.PositiveIntegerField("days past due", default=0)
    agency = models.ForeignKey(Agency, models.PROTECT, null=True, blank=True, related_name="accounts")
    agent = models.ForeignKey(Agent, models.PROTECT, null=True, blank=True, related_name="accounts")
    status = models.CharField(max_length=10, default="open",
                              choices=[("open", "Open"), ("paid", "Paid"), ("closed", "Closed")])
    paused_until = models.DateTimeField(null=True, blank=True)
    avoid_windows = models.JSONField(default=list, blank=True, help_text='Borrower asked not to be called, e.g. [["13:00", "15:00"]].')
    outside_hours_ok_until = models.DateTimeField(null=True, blank=True,
                                                  help_text="Borrower expressly asked for a call outside 08:00–19:00.")
    legal_hold = models.BooleanField(default=False, help_text="Sub judice: keep recordings until disposal.")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["lender", "loan_id"], name="unique_loan_per_lender")]

    def __str__(self):
        return f"{self.loan_id} ({self.borrower_name})"

    def clean(self):
        if self.agency_id and self.agency.lender_id != self.lender_id:
            raise ValidationError({"agency": "The agency must work for this account's lender."})
        if self.agent_id and self.agent.agency_id != self.agency_id:
            raise ValidationError({"agent": "The agent must belong to the account's agency."})

    def number_for(self, party):
        return {"borrower": self.borrower_phone, "guarantor": self.guarantor_phone}.get(party, "")

    def name_for(self, party):
        return {"borrower": self.borrower_name, "guarantor": self.guarantor_name}.get(party, "")


class AppendOnlyQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise RuntimeError(f"{self.model.__name__} rows are append-only")

    def delete(self):
        raise RuntimeError(f"{self.model.__name__} rows are append-only")


class AppendOnly(models.Model):
    """Rows are written once: no updates or deletes."""

    objects = AppendOnlyQuerySet.as_manager()

    class Meta:
        abstract = True

    # ponytail: blocks the ORM paths only; at deploy, revoke UPDATE/DELETE on these tables for the app's DB user.
    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise RuntimeError(f"{type(self).__name__} rows are append-only")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise RuntimeError(f"{type(self).__name__} rows are append-only")


class ContactEvent(AppendOnly):
    """Append-only log of everything done to recover an account (para 100P evidence)."""

    KINDS = [
        ("call_attempt", "Call placed"), ("call_dialled", "Call dialled"), ("call_blocked", "Call blocked"),
        ("call_failed", "Call failed"), ("call_result", "Call result"), ("inbound_call", "Inbound call"),
        ("notice", "Notice sent"), ("notice_failed", "Notice failed"), ("outcome", "Outcome"),
        ("preference", "Preference"), ("assignment", "Assignment"), ("legal_hold", "Legal hold"),
        ("staff_change", "Changed by staff"), ("review", "Review decision"), ("evidence_export", "Evidence exported"),
        ("visit", "Field visit"), ("visit_blocked", "Visit blocked"),
    ]
    account = models.ForeignKey(Account, models.PROTECT, related_name="events")
    agency = models.ForeignKey(Agency, models.PROTECT, null=True, blank=True)
    agent = models.ForeignKey(Agent, models.PROTECT, null=True, blank=True)
    origin = models.ForeignKey("self", models.PROTECT, null=True, blank=True, related_name="+",
                               help_text="The attempt or inbound call this event follows from.")
    kind = models.CharField(max_length=20, choices=KINDS)
    party = models.CharField(max_length=10, blank=True, choices=PARTIES)
    number = models.CharField(max_length=20, blank=True)
    reason = models.CharField(max_length=40, blank=True)
    external_id = models.CharField(max_length=100, blank=True, db_index=True)
    status = models.CharField(max_length=20, blank=True)
    duration_seconds = models.PositiveIntegerField(null=True, blank=True)
    detail = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.UniqueConstraint(fields=["kind", "external_id"], condition=Q(kind="call_result"),
                                    name="one_result_per_call"),
            models.UniqueConstraint(fields=["origin"], condition=Q(kind="call_result"), name="one_result_per_origin"),
        ]

    def __str__(self):
        return f"{self.get_kind_display()} {self.reason}".strip()


class Recording(models.Model):
    event = models.OneToOneField(ContactEvent, models.PROTECT, related_name="recording")
    source_url = models.URLField(max_length=1000)
    file = models.FileField(upload_to="recordings/%Y/%m/", blank=True)
    sha256 = models.CharField(max_length=64, blank=True)
    size_bytes = models.PositiveIntegerField(null=True, blank=True)
    fetched_at = models.DateTimeField(null=True, blank=True)
    fetch_error = models.CharField(max_length=300, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    retain_until = models.DateField()

    def __str__(self):
        return f"Recording {self.event.external_id}"


class NoticeTemplate(models.Model):
    PLACEHOLDERS = {"name", "loan_id", "lender_name", "agency_name", "caller_id"}

    lender = models.ForeignKey(Lender, models.PROTECT, related_name="templates")
    kind = models.CharField(max_length=20, choices=[("pre_contact", "Before first contact"),
                                                    ("agency_change", "Agency changed (100M)"),
                                                    ("field_visit", "Before the first field visit (100L)"),
                                                    ("agency_termination", "Agency terminated (100N)")])
    body = models.TextField(help_text="Placeholders: {name} {loan_id} {lender_name} {agency_name} {caller_id}. "
                                      "Grievance officer details are appended automatically (para 100AA).")
    dlt_template_id = models.CharField(max_length=30)
    approved_by = models.CharField(max_length=200, help_text="Para 100Y(8): the lender approves every message.")
    approved_on = models.DateField()
    active = models.BooleanField(default=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["lender", "kind"], condition=Q(active=True),
                                               name="one_active_template_per_kind")]

    def __str__(self):
        return f"{self.lender} – {self.get_kind_display()}"

    def clean(self):
        try:
            used = {field for _, field, _, _ in string.Formatter().parse(self.body) if field is not None}
        except ValueError as exc:
            raise ValidationError({"body": str(exc)}) from exc
        unknown = used - self.PLACEHOLDERS
        if unknown:
            raise ValidationError({"body": f"Unknown placeholders: {', '.join(sorted(unknown))}"})

    def render(self, account, party):
        body = self.body.format(name=account.name_for(party), loan_id=account.loan_id,
                                lender_name=account.lender.name, agency_name=account.agency.name if account.agency else "",
                                caller_id=account.lender.caller_id)
        return f"{body}\n{account.lender.grievance_footer()}"

    def dlt_text(self):
        """The exact text to register on the DLT portal: variables become {#var#}."""
        marker = {field: "{#var#}" for field in self.PLACEHOLDERS}
        return f"{self.body.format(**marker)}\n{self.lender.grievance_footer()}"


class Transcript(models.Model):
    """Speech-to-text of one recorded call, produced asynchronously by the review_calls job."""

    recording = models.OneToOneField(Recording, models.PROTECT, related_name="transcript")
    job_id = models.CharField(max_length=100, blank=True)
    state = models.CharField(max_length=10, default="submitted",
                             choices=[("submitted", "Submitted"), ("done", "Done"), ("failed", "Failed")])
    language = models.CharField(max_length=10, blank=True)
    text = models.TextField(blank=True)
    segments = models.JSONField(default=list, blank=True)
    error = models.CharField(max_length=300, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0, help_text="Failed transcription attempts.")
    review_errors = models.PositiveSmallIntegerField(default=0, help_text="Failed AI review attempts.")
    submitted_at = models.DateTimeField(null=True, blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_model = models.CharField(max_length=60, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Transcript {self.recording_id} ({self.state})"


class ReviewFlag(models.Model):
    """A possible breach of the recovery rules found by AI review, decided by a person."""

    CLAUSES = {
        "100Z(1)": "Abusive or threatening language",
        "100Z(5)": "Threatening call",
        "100Z(6)": "Intimidation or harassment of the borrower or people close to them",
        "100Z(7)": "Threat of violence or harm",
        "100Z(8)": "False or misleading statement about the dues or the consequences of not paying",
        "100Y(1)": "Dues discussed with someone other than the borrower or guarantor",
        "100Y(2)": "Uncivil conduct",
    }
    transcript = models.ForeignKey(Transcript, models.PROTECT, related_name="flags")
    clause = models.CharField(max_length=10, choices=list(CLAUSES.items()))
    quote = models.TextField()
    explanation = models.CharField(max_length=500, blank=True)
    severity = models.CharField(max_length=10, choices=[("high", "High"), ("medium", "Medium"), ("low", "Low")])
    model = models.CharField(max_length=60)
    status = models.CharField(max_length=10, default="pending",
                              choices=[("pending", "Pending"), ("confirmed", "Confirmed"), ("dismissed", "Dismissed")])
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    note = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.clause} ({self.status})"


class LoginCode(models.Model):
    """A one-time login code sent by SMS to an agent's registered mobile. Only a hash is stored."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, models.CASCADE, related_name="+")
    code_hash = models.CharField(max_length=64)
    attempts = models.PositiveSmallIntegerField(default=0)
    used = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)


class TwoFactor(models.Model):
    """A staff user's authenticator app (TOTP, RFC 6238). Delete it to let the user enrol a new phone."""

    user = models.OneToOneField(settings.AUTH_USER_MODEL, models.CASCADE, related_name="two_factor")
    secret = models.CharField(max_length=64)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    last_step = models.BigIntegerField(default=0, help_text="Last 30-second step used, so a code works only once.")

    def __str__(self):
        return f"Authenticator for {self.user}"


class AuditEvent(AppendOnly):
    """Who logged in, and who looked at or exported borrower data (para 100O). Append-only."""

    ACTIONS = [
        ("login", "Logged in"), ("login_failed", "Login failed"), ("login_code_sent", "Login code sent"),
        ("login_code_failed", "Login code not sent"), ("account_viewed", "Account viewed"),
        ("call_reviewed", "Call review opened"), ("recording_played", "Recording played"),
        ("evidence_exported", "Evidence exported"), ("accounts_imported", "Accounts imported"),
        ("field_visit_notice", "Field-visit notice sent"), ("agency_terminated", "Agency terminated"),
    ]
    at = models.DateTimeField(auto_now_add=True, db_index=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name="+")
    username = models.CharField(max_length=150, blank=True, db_index=True)
    action = models.CharField(max_length=30, choices=ACTIONS)
    account = models.ForeignKey(Account, models.PROTECT, null=True, blank=True, related_name="audit_events")
    ip = models.GenericIPAddressField(null=True, blank=True)
    detail = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-at", "-pk"]

    def __str__(self):
        return f"{self.get_action_display()} by {self.username or 'unknown'}"
