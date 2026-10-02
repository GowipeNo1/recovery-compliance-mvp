from django.contrib import admin, messages
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html

from .access import audit
from .models import (Account, Agency, Agent, AuditEvent, ContactEvent, Lender, NoticeTemplate, Recording, ReviewFlag,
                     Transcript, TwoFactor)
from .services import log, send_notice, terminate_agency


@admin.register(Lender)
class LenderAdmin(admin.ModelAdmin):
    list_display = ["name", "code", "caller_id"]


@admin.register(Agency)
class AgencyAdmin(admin.ModelAdmin):
    list_display = ["name", "lender", "entity_type", "purpose", "engaged_from", "engaged_to", "active"]
    list_filter = ["lender", "active", "entity_type"]
    actions = ["terminate"]

    @admin.action(description="Terminate engagement and notify its borrowers (para 100N)", permissions=["change"])
    def terminate(self, request, queryset):
        for agency in queryset.select_related("lender"):
            audit(request, "agency_terminated", agency=agency.pk, name=agency.name)  # before the work, in case it stops
            moved, left = terminate_agency(agency, request.user.get_username(), timezone.localdate())
            if left:
                self.message_user(request, f"{agency}: {moved} account(s) notified and unassigned; {left} still assigned "
                                  "because a notice failed or the batch ran out. Fix any template or number problem "
                                  "in their history, then run this again.", messages.WARNING)
            else:
                self.message_user(request, f"{agency}: {moved} account(s) notified and unassigned. Reassign them.")


@admin.register(Agent)
class AgentAdmin(admin.ModelAdmin):
    list_display = ["user", "agency", "phone", "iibf_certificate_no", "iibf_certificate_expiry", "antecedents_verified_on",
                    "active"]
    list_filter = ["agency__lender", "agency", "active"]


@admin.register(Account)
class AccountAdmin(admin.ModelAdmin):
    list_display = ["loan_id", "borrower_name", "lender", "agency", "agent", "dpd", "status", "legal_hold", "evidence"]
    list_filter = ["lender", "agency", "status", "legal_hold"]
    search_fields = ["loan_id", "borrower_name"]
    readonly_fields = ["legal_hold"]
    list_select_related = ["lender", "agency", "agent__user"]
    actions = ["place_legal_hold", "release_legal_hold", "send_field_visit_notice"]

    @admin.display(description="Evidence")
    def evidence(self, obj):
        return format_html('<a href="{}">Download pack</a>', reverse("evidence_pack", args=[obj.pk]))

    def change_view(self, request, object_id, form_url="", extra_context=None):
        account = self.get_object(request, object_id)
        if account is not None and request.method == "GET":
            audit(request, "account_viewed", account=account, via="admin")
        return super().change_view(request, object_id, form_url, extra_context)

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if change and form.changed_data:
            log(obj, "staff_change", agency_id=obj.agency_id,
                detail={"fields": form.changed_data, "by": request.user.get_username()})

    def _set_hold(self, request, queryset, value):
        for account in queryset:
            account.legal_hold = value
            account.save(update_fields=["legal_hold", "updated_at"])
            log(account, "legal_hold", reason="placed" if value else "released",
                detail={"by": request.user.get_username()})

    @admin.action(description="Place legal hold (sub judice)", permissions=["change"])
    def place_legal_hold(self, request, queryset):
        self._set_hold(request, queryset, True)

    @admin.action(description="Release legal hold", permissions=["change"])
    def release_legal_hold(self, request, queryset):
        self._set_hold(request, queryset, False)

    @admin.action(description="Send field-visit notice (para 100L)", permissions=["change"])
    def send_field_visit_notice(self, request, queryset):
        sent = missed = 0
        for account in queryset.filter(status="open", agency__isnull=False).select_related("lender", "agency"):
            count = send_notice(account, "field_visit")
            if count:
                audit(request, "field_visit_notice", account=account, sent=count)
            sent, missed = sent + count, missed + (not count)
        self.message_user(request, f"{sent} field-visit notice(s) sent; visits can start 24 hours later."
                          + (f" {missed} account(s) got none: already notified, no visit template, or the SMS failed "
                             "(see each account's history)." if missed else ""), messages.WARNING if missed else messages.SUCCESS)


class ReadOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ContactEvent)
class ContactEventAdmin(ReadOnlyAdmin):
    list_display = ["created_at", "account", "kind", "party", "reason", "status", "duration_seconds", "agent"]
    list_filter = ["kind", "account__lender", "agency"]
    list_select_related = ["account", "agent__user"]
    search_fields = ["account__loan_id", "external_id"]


@admin.register(Recording)
class RecordingAdmin(ReadOnlyAdmin):
    list_display = ["event", "fetched_at", "size_bytes", "retain_until", "fetch_error"]


@admin.register(NoticeTemplate)
class NoticeTemplateAdmin(admin.ModelAdmin):
    list_display = ["lender", "kind", "dlt_template_id", "approved_by", "approved_on", "active"]
    readonly_fields = ["text_to_register_on_dlt"]

    @admin.display(description="Text to register on DLT")
    def text_to_register_on_dlt(self, obj):
        try:
            return obj.dlt_text() if obj.pk else "Save first."
        except ValueError as exc:
            return f"Can't build: {exc}"


@admin.register(Transcript)
class TranscriptAdmin(ReadOnlyAdmin):
    list_display = ["recording", "state", "attempts", "review_errors", "language", "reviewed_at", "error"]
    list_filter = ["state"]
    actions = ["retry"]

    def has_retry_permission(self, request):
        return request.user.has_perm("recovery.change_transcript")

    @admin.action(description="Retry transcription and AI review on the next run", permissions=["retry"])
    def retry(self, request, queryset):
        count = queryset.filter(reviewed_at__isnull=True).update(attempts=0, review_errors=0)
        self.message_user(request, f"{count} transcript(s) will be retried on the next run.")


@admin.register(ReviewFlag)
class ReviewFlagAdmin(ReadOnlyAdmin):
    list_display = ["clause", "severity", "status", "quote", "reviewed_by", "reviewed_at"]
    list_filter = ["status", "clause", "severity"]


@admin.register(AuditEvent)
class AuditEventAdmin(ReadOnlyAdmin):
    list_display = ["at", "username", "action", "account", "ip"]
    list_filter = ["action"]
    search_fields = ["username", "account__loan_id"]
    list_select_related = ["account"]


@admin.register(TwoFactor)
class TwoFactorAdmin(admin.ModelAdmin):
    """Delete a row when someone loses their phone: they enrol a new authenticator at their next login."""

    list_display = ["user", "confirmed_at"]
    fields = readonly_fields = ["user", "confirmed_at"]

    def has_add_permission(self, request):
        return False
