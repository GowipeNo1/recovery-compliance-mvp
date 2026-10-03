import datetime as dt
import hashlib
import io
import json
import tempfile
import urllib.error
import urllib.request
import uuid
import zlib
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import access, exotel, policy, services
from .models import Account, Agency, Agent, ContactEvent, Lender, NoticeTemplate, Recording

TOKEN = "test-token"


def at(hour, days=0):
    """Today in IST at `hour`:00, shifted by `days`."""
    return timezone.localtime().replace(hour=hour, minute=0, second=0, microsecond=0) + dt.timedelta(days=days)


def make_agent(username, agency, **extra):
    user = get_user_model().objects.create_user(username, password="a-long-test-password")
    fields = {"phone": f"+9198{zlib.crc32(username.encode()) % 10**8:08d}", "iibf_certificate_no": "DRA9",
              "iibf_certificate_expiry": dt.date(2030, 1, 1), "engaged_on": dt.date(2026, 6, 1),
              "antecedents_verified_on": timezone.localdate()}
    fields.update(extra)
    return Agent.objects.create(user=user, agency=agency, **fields)


def login_staff(client, user):
    """Log a staff user in as if they had passed the two-factor login."""
    client.force_login(user)
    session = client.session
    session[access.TWO_FACTOR_KEY] = True
    session.save()


class Base(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lender = Lender.objects.create(
            name="Demo Finance", code="demo", caller_id="1600123456", exotel_sid="demo-sid",
            sms_sender_id="DEMOFN", dlt_entity_id="1100000000001", fallback_number="+918000000000",
            grievance_name="R. Officer", grievance_email="grievance@demo.in", grievance_phone="1800-000-000",
            grievance_address="1 MG Road, Bengaluru")
        cls.agency = Agency.objects.create(lender=cls.lender, name="Acme Recoveries", entity_type="corporate",
                                           engaged_from=dt.date(2026, 1, 1))
        cls.other_agency = Agency.objects.create(lender=cls.lender, name="Beta Collections", entity_type="corporate",
                                                 engaged_from=dt.date(2026, 1, 1))
        cls.agent = make_agent("asha", cls.agency, phone="+919800000001", iibf_certificate_no="DRA123")
        cls.user = cls.agent.user
        cls.account = Account.objects.create(
            lender=cls.lender, loan_id="L-1", borrower_name="Ravi", borrower_phone="+919811112222",
            guarantor_name="Sita", guarantor_phone="+919833334444", dues=Decimal("5400.00"), dpd=12,
            agency=cls.agency, agent=cls.agent)
        cls.template = NoticeTemplate.objects.create(
            lender=cls.lender, kind="pre_contact",
            body="Dear {name}, loan {loan_id} with {lender_name} is assigned to {agency_name}. "
                 "Calls will come from {caller_id}.",
            dlt_template_id="1107000000000001", approved_by="Compliance", approved_on=dt.date(2026, 10, 1))

    def notify(self, party="borrower"):
        ContactEvent.objects.create(account=self.account, agency=self.agency, kind="notice", reason="pre_contact",
                                    party=party, number=self.account.number_for(party),
                                    external_id=uuid.uuid4().hex, status="queued")

    def attempt(self, sid=None, kind="call_attempt", **extra):
        return ContactEvent.objects.create(account=self.account, agency=self.agency, agent=self.agent, kind=kind,
                                           party="borrower", number="+919811112222",
                                           external_id=sid or uuid.uuid4().hex, **extra)

    def dial(self, sid):
        """An attempt that Exotel accepted with CallSid `sid`."""
        attempt = self.attempt()
        self.attempt(sid, kind="call_dialled", origin=attempt)
        return attempt


class PolicyTests(Base):
    def setUp(self):
        self.notify()

    def check(self, now=None, party="borrower", agent=None):
        return policy.check(agent or self.agent, self.account, party, now or at(11))

    def test_allows_compliant_call(self):
        self.assertEqual(self.check(), "")

    def test_blocks_agents_without_a_current_background_check(self):
        for verified in (None, timezone.localdate() - dt.timedelta(days=self.lender.antecedent_recheck_days)):
            Agent.objects.filter(pk=self.agent.pk).update(antecedents_verified_on=verified)
            self.agent.refresh_from_db()
            self.assertEqual(self.check(), "antecedents_not_verified")

    def test_blocks_outside_calling_hours(self):
        self.assertEqual(self.check(now=at(7)), "outside_calling_hours")
        self.assertEqual(self.check(now=at(19)), "outside_calling_hours")

    def test_borrower_request_allows_outside_hours(self):
        self.account.outside_hours_ok_until = at(23)
        self.assertEqual(self.check(now=at(20)), "")

    def test_blocks_borrower_avoid_window(self):
        self.account.avoid_windows = [["10:30", "12:00"]]
        self.assertEqual(self.check(now=at(11)), "borrower_asked_not_now")
        self.assertEqual(self.check(now=at(13)), "")

    def test_blocks_agent_not_assigned(self):
        other = make_agent("bina", self.agency)
        self.assertEqual(self.check(agent=other), "not_assigned")

    def test_blocks_inactive_agent_and_closed_account(self):
        self.agent.active = False
        self.assertEqual(self.check(), "agent_inactive")
        self.agent.active = True
        self.account.status = "paid"
        self.assertEqual(self.check(), "account_not_open")

    def test_certificate_rules_follow_100I(self):
        new_agent = Agent(iibf_certificate_no="", engaged_on=dt.date(2027, 2, 1))
        self.assertFalse(new_agent.certificate_ok(dt.date(2027, 3, 1)))
        legacy = Agent(iibf_certificate_no="", engaged_on=dt.date(2026, 6, 1))
        self.assertTrue(legacy.certificate_ok(dt.date(2027, 12, 31)))
        self.assertFalse(legacy.certificate_ok(dt.date(2028, 1, 1)))
        expired = Agent(iibf_certificate_no="DRA1", iibf_certificate_expiry=dt.date(2027, 5, 1),
                        engaged_on=dt.date(2027, 2, 1))
        self.assertFalse(expired.certificate_ok(dt.date(2027, 6, 1)))

    def test_blocks_uncertified_agent(self):
        self.agent.iibf_certificate_no = ""
        self.agent.engaged_on = dt.date(2027, 2, 1)
        self.assertEqual(self.check(), "no_iibf_certificate")

    def test_blocks_paused_account(self):
        self.account.paused_until = at(11, days=1)
        self.assertEqual(self.check(), "paused_sensitive_occasion")

    def test_requires_notice_to_the_party_being_called(self):
        self.assertEqual(self.check(party="guarantor"), "no_pre_contact_notice")
        self.notify("guarantor")
        self.assertEqual(self.check(party="guarantor"), "")

    def test_blocks_party_without_number(self):
        self.account.guarantor_phone = ""
        self.assertEqual(self.check(party="guarantor"), "no_number_for_party")

    def test_daily_and_weekly_attempt_limits(self):
        for _ in range(3):
            self.attempt()
        self.assertEqual(self.check(), "daily_attempt_limit")
        self.account.lender.max_attempts_per_week = 3
        self.assertEqual(self.check(now=at(11, days=3)), "weekly_attempt_limit")

    def test_notice_must_match_current_number(self):
        self.account.borrower_phone = "+919811119999"
        self.assertEqual(self.check(), "no_pre_contact_notice")

    def test_outside_hours_consent_is_borrowers_only(self):
        self.notify("guarantor")
        self.account.outside_hours_ok_until = at(23)
        self.assertEqual(self.check(now=at(20), party="guarantor"), "outside_calling_hours")

    def test_agent_must_belong_to_an_engaged_account_agency(self):
        stranger = make_agent("chris", self.other_agency)
        self.account.agent = stranger
        self.assertEqual(self.check(agent=stranger), "agency_not_engaged")
        self.account.agent = self.agent
        self.agent.agency.engaged_to = dt.date(2026, 1, 31)
        self.assertEqual(self.check(), "agency_not_engaged")

    def test_daily_connected_limit(self):
        self.account.lender.max_attempts_per_day = 10
        for _ in range(2):
            self.attempt(kind="call_result", status="completed", duration_seconds=30)
        self.assertEqual(self.check(), "daily_connected_limit")


@override_settings(EXOTEL_WEBHOOK_TOKEN=TOKEN, PUBLIC_BASE_URL="https://app.example.in")
class PlaceCallTests(Base):
    def setUp(self):
        self.notify()

    @mock.patch("recovery.exotel.connect_call", return_value="CA123")
    def test_places_compliant_call(self, connect):
        self.assertEqual(services.place_call(self.agent, self.account, "borrower", at(11)), "")
        kwargs = connect.call_args.kwargs
        self.assertEqual(kwargs["agent_number"], "+919800000001")
        self.assertEqual(kwargs["customer_number"], "+919811112222")
        self.assertEqual(kwargs["status_callback"], f"https://app.example.in/hooks/exotel/{TOKEN}/status/")
        attempt = ContactEvent.objects.get(kind="call_attempt")
        self.assertEqual((attempt.number, attempt.agent, kwargs["custom_field"]),
                         ("+919811112222", self.agent, str(attempt.pk)))
        self.assertEqual(ContactEvent.objects.get(kind="call_dialled").origin, attempt)

    @mock.patch("recovery.exotel.connect_call", side_effect=exotel.ExotelError("timeout"))
    def test_failed_dials_count_toward_attempt_limit(self, connect):
        for _ in range(3):
            self.assertEqual(services.place_call(self.agent, self.account, "borrower", at(11)), "telephony_error")
        self.assertEqual(services.place_call(self.agent, self.account, "borrower", at(11)), "daily_attempt_limit")
        self.assertEqual(connect.call_count, 3)

    @mock.patch("recovery.exotel.connect_call")
    def test_blocked_call_is_logged_not_dialled(self, connect):
        self.assertEqual(services.place_call(self.agent, self.account, "borrower", at(21)), "outside_calling_hours")
        connect.assert_not_called()
        self.assertTrue(ContactEvent.objects.filter(kind="call_blocked", reason="outside_calling_hours").exists())

    @mock.patch("recovery.exotel.connect_call", side_effect=exotel.ExotelError("HTTP 401"))
    def test_telephony_error_is_logged(self, connect):
        self.assertEqual(services.place_call(self.agent, self.account, "borrower", at(11)), "telephony_error")
        self.assertEqual(ContactEvent.objects.get(kind="call_failed").detail["error"], "HTTP 401")


class CallResultTests(Base):
    def setUp(self):
        self.attempt_event = self.dial("CA9")

    def test_custom_field_must_agree_with_dialled_call(self):
        with self.assertRaises(LookupError):
            services.record_call_result({"CallSid": "FORGED", "CustomField": str(self.attempt_event.pk)})
        timed_out = self.attempt()  # Exotel accepted the call but we never got its CallSid
        event = services.record_call_result({"CallSid": "CA10", "CustomField": str(timed_out.pk), "Status": "completed"})
        self.assertEqual(event.origin, timed_out)

    def test_records_result_and_recording(self):
        event = services.record_call_result({"CallSid": "CA9", "Status": "completed", "ConversationDuration": "42",
                                             "RecordingUrl": "https://s3-ap-south-1.amazonaws.com/rec/CA9.mp3"})
        self.assertEqual((event.kind, event.status, event.duration_seconds), ("call_result", "completed", 42))
        self.assertEqual(event.recording.retain_until, timezone.localdate() + dt.timedelta(days=184))

    def test_duplicate_callback_is_ignored(self):
        payload = {"CallSid": "CA9", "Status": "busy"}
        self.assertIsNotNone(services.record_call_result(payload))
        self.assertIsNone(services.record_call_result(payload))
        self.assertEqual(ContactEvent.objects.filter(kind="call_result").count(), 1)

    def test_unknown_call_is_rejected(self):
        with self.assertRaises(LookupError):
            services.record_call_result({"CallSid": "nope", "Status": "completed"})
        with self.assertRaises(ValueError):
            services.record_call_result({"Status": "completed"})


class NoticeTests(Base):
    def test_render_appends_grievance_footer(self):
        text = self.template.render(self.account, "borrower")
        self.assertTrue(text.startswith("Dear Ravi, loan L-1 with Demo Finance is assigned to Acme Recoveries."))
        self.assertIn("Grievance officer: R. Officer, grievance@demo.in, 1800-000-000, 1 MG Road, Bengaluru", text)
        self.assertIn("Dear Sita,", self.template.render(self.account, "guarantor"))

    def test_dlt_text_marks_variables(self):
        self.assertTrue(self.template.dlt_text().startswith("Dear {#var#}, loan {#var#} with {#var#}"))

    def test_rejects_unknown_placeholder(self):
        bad = NoticeTemplate(lender=self.lender, kind="agency_change", body="Hi {pan}", dlt_template_id="1",
                             approved_by="x", approved_on=dt.date(2026, 10, 1))
        with self.assertRaises(ValidationError):
            bad.full_clean()

    @mock.patch("recovery.exotel.send_sms", return_value="SM1")
    def test_send_notice_goes_to_each_party(self, sms):
        services.send_notice(self.account, "pre_contact")
        self.assertEqual(sms.call_count, 2)
        self.assertEqual(set(ContactEvent.objects.filter(kind="notice").values_list("party", flat=True)),
                         {"borrower", "guarantor"})

    @mock.patch("recovery.exotel.send_sms")
    def test_missing_template_logs_failure_and_calls_stay_blocked(self, sms):
        NoticeTemplate.objects.update(active=False)
        services.send_notice(self.account, "agency_change")
        sms.assert_not_called()
        self.assertEqual(ContactEvent.objects.filter(kind="notice_failed").count(), 2)
        self.assertEqual(policy.check(self.agent, self.account, "borrower", at(11)), "no_pre_contact_notice")

    @mock.patch("recovery.exotel.send_sms", side_effect=exotel.ExotelError("FAILED_DLT_TEMPLATE"))
    def test_sms_error_is_logged(self, sms):
        services.send_notice(self.account, "pre_contact")
        self.assertEqual(ContactEvent.objects.filter(kind="notice_failed").count(), 2)


HEADER = "loan_id,borrower_name,borrower_phone,guarantor_name,guarantor_phone,dues,dpd,agency,agent_username\n"


@mock.patch("recovery.exotel.send_sms", return_value="SM1")
class ImportTests(Base):
    def run_import(self, rows, header=HEADER):
        return services.import_accounts(self.lender, io.StringIO(header + rows))

    def test_creates_account_and_sends_pre_contact_notice(self, sms):
        created, updated, errors = self.run_import("L-2,Meena,098111 22233,,,1200.50,5,Acme Recoveries,asha\n")
        self.assertEqual((created, updated, errors), (1, 0, []))
        account = Account.objects.get(loan_id="L-2")
        self.assertEqual((account.borrower_phone, account.agent), ("+919811122233", self.agent))
        self.assertTrue(account.events.filter(kind="notice", reason="pre_contact").exists())
        self.assertTrue(account.events.filter(kind="assignment").exists())

    def test_reports_bad_rows_and_keeps_good_ones(self, sms):
        created, _, errors = self.run_import(
            "L-3,Ajay,12345,,,100,1,Acme Recoveries,\n"
            "L-4,Bina,9822222222,,,100,1,Nobody Agency,\n"
            "L-5,Chetan,9833333333,,,abc,1,Acme Recoveries,\n"
            "L-6,Dev,9844444444,,,100,1,Acme Recoveries,ghost\n"
            "L-7,Esha,9855555555,,,100,1,Acme Recoveries,\n")
        self.assertEqual(created, 1)
        self.assertEqual([e.split(":")[0] for e in errors], ["line 2", "line 3", "line 4", "line 5"])

    def test_reassignment_sends_agency_change_notice(self, sms):
        self.run_import("L-1,Ravi,9811112222,Sita,9833334444,5400,12,Beta Collections,\n")
        self.account.refresh_from_db()
        self.assertEqual((self.account.agency, self.account.agent), (self.other_agency, None))
        self.assertTrue(self.account.events.filter(kind="notice", reason="agency_change").exists())

    def test_unchanged_assignment_sends_nothing(self, sms):
        self.notify("borrower")
        self.notify("guarantor")
        _, updated, errors = self.run_import("L-1,Ravi,9811112222,Sita,9833334444,5400,12,Acme Recoveries,asha\n")
        self.assertEqual((updated, errors), (1, []))
        sms.assert_not_called()

    def test_missing_columns(self, sms):
        _, _, errors = self.run_import("L-9,X\n", header="loan_id,borrower_name\n")
        self.assertTrue(errors[0].startswith("missing columns"))

    def test_absent_or_blank_optional_columns_keep_stored_data(self, sms):
        Account.objects.filter(pk=self.account.pk).update(status="paid")
        self.run_import("L-1,Ravi,9811112222,5400,Acme Recoveries\n", header="loan_id,borrower_name,borrower_phone,dues,agency\n")
        self.run_import("L-1,Ravi,9811112222,,,5400,,Acme Recoveries,\n")
        self.account.refresh_from_db()
        self.assertEqual((self.account.status, self.account.agent, self.account.guarantor_phone, self.account.dpd),
                         ("paid", self.agent, "+919833334444", 12))

    def test_new_number_needs_a_new_notice(self, sms):
        self.notify()
        self.run_import("L-1,Ravi,9811119999,Sita,9833334444,5400,12,Acme Recoveries,asha\n")
        self.account.refresh_from_db()
        sent_to = set(self.account.events.filter(kind="notice").values_list("number", flat=True))
        self.assertIn("+919811119999", sent_to)

    def test_failed_notice_is_retried_on_next_import(self, sms):
        NoticeTemplate.objects.update(active=False)
        self.run_import("L-2,Meena,9811122233,,,1200,5,Acme Recoveries,asha\n")
        NoticeTemplate.objects.update(active=True)
        self.run_import("L-2,Meena,9811122233,,,1200,5,Acme Recoveries,asha\n")
        self.assertTrue(Account.objects.get(loan_id="L-2").events.filter(kind="notice").exists())

    def test_bad_numbers_are_row_errors_not_crashes(self, sms):
        _, _, errors = self.run_import("L-2,A,9811122233,,,NaN,1,Acme Recoveries,\n"
                                       "L-3,B,9811122234,,,1e30,1,Acme Recoveries,\n"
                                       "L-4,C,9811122235,,,10,99999999999999999999,Acme Recoveries,\n")
        self.assertEqual(len(errors), 3)


class LedgerTests(Base):
    def test_events_cannot_be_changed_or_deleted(self):
        event = ContactEvent.objects.create(account=self.account, kind="outcome", reason="ptp")
        event.reason = "paid"
        with self.assertRaises(RuntimeError):
            event.save()
        with self.assertRaises(RuntimeError):
            event.delete()
        with self.assertRaises(RuntimeError):
            ContactEvent.objects.filter(pk=event.pk).update(reason="paid")
        with self.assertRaises(RuntimeError):
            ContactEvent.objects.filter(pk=event.pk).delete()

    def test_lender_rejects_non_exotel_api_host(self):
        self.lender.exotel_subdomain = "attacker.example"
        with self.assertRaises(ValidationError):
            self.lender.clean()

    def test_out_of_hours_request_needs_a_recorded_call_today(self):
        with self.assertRaises(ValueError):
            services.set_preference(self.agent, self.account, "", "", True, at(11))
        self.attempt(kind="call_result", status="completed", duration_seconds=40)
        services.set_preference(self.agent, self.account, "", "", True, at(11))
        self.assertIsNotNone(self.account.outside_hours_ok_until)


class InboundTests(Base):
    def test_routes_known_borrower_to_assigned_agent(self):
        resp = services.route_inbound({"CallSid": "IN1", "CallFrom": "09811112222", "CallTo": "01600123456"})
        self.assertEqual(resp["destination"]["numbers"], ["+919800000001"])
        self.assertTrue(resp["record"])
        self.assertEqual(ContactEvent.objects.get(kind="inbound_call").party, "borrower")

    def test_unknown_caller_goes_to_lender_fallback(self):
        resp = services.route_inbound({"CallSid": "IN2", "CallFrom": "09700000000", "CallTo": "01600123456"})
        self.assertEqual(resp["destination"]["numbers"], ["+918000000000"])

    def test_only_routes_within_the_dialled_lender(self):
        other = Lender.objects.create(name="Other", code="other", caller_id="1600999999", fallback_number="+918111111111")
        resp = services.route_inbound({"CallSid": "IN4", "CallFrom": "09811112222", "CallTo": "01600999999"})
        self.assertEqual(resp["destination"]["numbers"], [other.fallback_number])

    def test_unknown_line_returns_none(self):
        self.assertIsNone(services.route_inbound({"CallSid": "IN3", "CallFrom": "x", "CallTo": "0000"}))


class NormalizeTests(SimpleTestCase):
    def test_accepts_common_indian_formats(self):
        for raw in ["9811112222", "09811112222", "+91 98111 12222", "919811112222"]:
            self.assertEqual(services.normalize_mobile(raw), "+919811112222")

    def test_rejects_non_mobile_numbers(self):
        for bad in ["12345", "5811112222", "", None]:
            with self.assertRaises(ValueError):
                services.normalize_mobile(bad)


@mock.patch.dict("os.environ", {"EXOTEL_DEMO_KEY": "key", "EXOTEL_DEMO_TOKEN": "token"})
@override_settings(EXOTEL_DRY_RUN=False, RECORDING_HOSTS=[".exotel.com", "s3.ap-south-1.amazonaws.com"])
class ExotelClientTests(SimpleTestCase):
    lender = Lender(code="demo", caller_id="1600123456", exotel_sid="sid", exotel_subdomain="api.exotel.com")

    @staticmethod
    def respond(body, content_type="application/json"):
        stream, inner, response = io.BytesIO(body), mock.MagicMock(), mock.MagicMock()
        inner.read.side_effect = stream.read
        inner.headers.get_content_type.return_value = content_type
        response.__enter__.return_value = inner
        return response

    def test_connect_call_sends_recorded_bridge_request(self):
        with mock.patch.object(exotel._api_opener, "open", return_value=self.respond(b'{"Call": {"Sid": "CA1"}}')) as urlopen:
            sid = exotel.connect_call(self.lender, agent_number="+919800000001", customer_number="+919811112222",
                                      custom_field="7", status_callback="https://app.example.in/hook")
        request = urlopen.call_args.args[0]
        form = dict(item.split("=", 1) for item in request.data.decode().split("&"))
        self.assertEqual(sid, "CA1")
        self.assertEqual(request.full_url, "https://api.exotel.com/v1/Accounts/sid/Calls/connect.json")
        self.assertEqual(request.get_header("Authorization"), "Basic a2V5OnRva2Vu")
        self.assertEqual((form["CallerId"], form["Record"], form["RecordingChannels"]), ("1600123456", "true", "dual"))

    def test_send_sms_returns_sid_and_http_errors_raise(self):
        with mock.patch.object(exotel._api_opener, "open", return_value=self.respond(b'{"SMSMessage": {"Sid": "SM1"}}')):
            self.assertEqual(exotel.send_sms(self.lender, "+919811112222", "hello", "1107"), "SM1")
        error = urllib.error.HTTPError("url", 401, "Unauthorized", {}, io.BytesIO(b"bad token"))
        with mock.patch.object(exotel._api_opener, "open", side_effect=error), self.assertRaises(exotel.ExotelError):
            exotel.send_sms(self.lender, "+919811112222", "hello", "1107")

    def test_dropped_connections_raise_exotel_error(self):
        with mock.patch.object(exotel._api_opener, "open", side_effect=ConnectionResetError("reset")), \
                self.assertRaises(exotel.ExotelError):
            exotel.send_sms(self.lender, "+919811112222", "hello", "1107")

    def test_missing_credentials_raise(self):
        other = Lender(code="nocreds", caller_id="1", exotel_sid="sid")
        with self.assertRaises(exotel.ExotelError):
            exotel.connect_call(other, agent_number="a", customer_number="b", custom_field="c", status_callback="d")

    def test_download_never_sends_credentials_to_s3(self):
        url = "https://s3.ap-south-1.amazonaws.com/r/1.mp3"
        with mock.patch.object(exotel._opener, "open", return_value=self.respond(b"audio", "audio/mpeg")) as opened:
            self.assertEqual(exotel.download(self.lender, url), b"audio")
        self.assertIsNone(opened.call_args.args[0].get_header("Authorization"))
        with mock.patch.object(exotel._opener, "open", return_value=self.respond(b"<html>", "text/html")),                 self.assertRaises(exotel.ExotelError):
            exotel.download(self.lender, url)

    def test_redirects_only_to_trusted_hosts_without_credentials(self):
        handler = exotel._SafeRedirect()
        request = urllib.request.Request("https://recordings.exotel.com/1.mp3", headers={"Authorization": "Basic x"})
        with self.assertRaises(exotel.ExotelError):
            handler.redirect_request(request, None, 302, "Found", {}, "https://169.254.169.254/latest")
        moved = handler.redirect_request(request, None, 302, "Found", {}, "https://s3.ap-south-1.amazonaws.com/1.mp3")
        self.assertIsNone(moved.get_header("Authorization"))


class RecordingTests(Base):
    def test_rejects_untrusted_recording_urls(self):
        for url in ["http://s3.amazonaws.com/x.mp3", "https://169.254.169.254/latest", "https://evil.example.com/a.mp3",
                    "https://evilexotel.com/a.mp3", "https://my-bucket.s3.amazonaws.com/a.mp3"]:
            with self.assertRaises(exotel.ExotelError):
                exotel.download(self.lender, url)

    def test_fetch_command_downloads_and_hashes(self):
        result = self.attempt("CA7", kind="call_result", status="completed", duration_seconds=12)
        rec = Recording.objects.create(event=result, source_url="https://s3-ap-south-1.amazonaws.com/r/CA7.mp3",
                                       retain_until=dt.date(2027, 4, 1))
        with tempfile.TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media), \
                mock.patch("recovery.exotel.download", return_value=b"ID3audio"):
            call_command("fetch_recordings", stdout=io.StringIO())
            rec.refresh_from_db()
            self.assertEqual(rec.sha256, hashlib.sha256(b"ID3audio").hexdigest())
            self.assertEqual(rec.size_bytes, 8)
            self.assertTrue(rec.file.name.endswith(f"{rec.pk}.mp3"))


@override_settings(EXOTEL_WEBHOOK_TOKEN=TOKEN, PUBLIC_BASE_URL="https://app.example.in")
class ViewTests(Base):
    def setUp(self):
        self.client.force_login(self.user)
        self.notify()

    def test_agent_sees_only_own_accounts(self):
        other = make_agent("bina", self.agency)
        theirs = Account.objects.create(lender=self.lender, loan_id="L-OTHER", borrower_name="Om",
                                        borrower_phone="+919899999999", dues=1, agency=self.agency, agent=other)
        page = self.client.get(reverse("agent_home"))
        self.assertContains(page, "L-1")
        self.assertNotContains(page, "L-OTHER")
        self.assertEqual(self.client.get(reverse("account", args=[theirs.pk])).status_code, 404)

    def test_inactive_agent_is_refused(self):
        Agent.objects.filter(pk=self.agent.pk).update(active=False)
        self.assertEqual(self.client.get(reverse("agent_home")).status_code, 403)

    def test_account_page_never_shows_phone_numbers(self):
        page = self.client.get(reverse("account", args=[self.account.pk]))
        self.assertContains(page, "Ravi")
        self.assertNotContains(page, "9811112222")
        self.assertNotContains(page, "9833334444")

    @mock.patch("recovery.exotel.connect_call", return_value="CA1")
    def test_call_button_places_call(self, connect):
        with mock.patch("recovery.views.timezone.now", return_value=at(11)):
            resp = self.client.post(reverse("call", args=[self.account.pk]), {"party": "borrower"})
        self.assertEqual(resp.status_code, 302)
        connect.assert_called_once()

    def test_call_outside_hours_shows_reason(self):
        with mock.patch("recovery.views.timezone.now", return_value=at(21)):
            resp = self.client.post(reverse("call", args=[self.account.pk]), {"party": "borrower"}, follow=True)
        self.assertContains(resp, "Outside contact hours")

    def test_rejects_unknown_party(self):
        resp = self.client.post(reverse("call", args=[self.account.pk]), {"party": "neighbour"})
        self.assertEqual(resp.status_code, 400)

    def test_sensitive_outcome_pauses_account(self):
        self.client.post(reverse("outcome", args=[self.account.pk]), {"outcome": "sensitive", "note": "funeral"})
        self.account.refresh_from_db()
        self.assertGreater(self.account.paused_until, timezone.now())
        self.assertTrue(self.account.events.filter(kind="outcome", reason="sensitive").exists())

    def test_preference_adds_avoid_window_and_validates(self):
        url = reverse("preference", args=[self.account.pk])
        self.client.post(url, {"avoid_from": "13:00", "avoid_to": "15:00"})
        self.account.refresh_from_db()
        self.assertEqual(self.account.avoid_windows, [["13:00", "15:00"]])
        resp = self.client.post(url, {"avoid_from": "15:00", "avoid_to": "13:00"}, follow=True)
        self.assertContains(resp, "must be before")

    def test_status_webhook_requires_token(self):
        resp = self.client.post("/hooks/exotel/wrong/status/", {"CallSid": "x"})
        self.assertEqual(resp.status_code, 404)

    def test_status_webhook_accepts_json_and_form(self):
        self.dial("CA1")
        self.dial("CA2")
        url = reverse("exotel_status", args=[TOKEN])
        r1 = self.client.post(url, json.dumps({"CallSid": "CA1", "Status": "completed", "ConversationDuration": 30}),
                              content_type="application/json")
        r2 = self.client.post(url, {"CallSid": "CA2", "Status": "no-answer"})
        self.assertEqual((r1.status_code, r2.status_code), (200, 200))
        self.assertEqual(ContactEvent.objects.filter(kind="call_result").count(), 2)
        self.assertEqual(self.client.post(url, {"CallSid": "nope"}).status_code, 404)

    def test_inbound_webhook_returns_routing_json(self):
        resp = self.client.get(reverse("exotel_inbound", args=[TOKEN]),
                               {"CallSid": "IN9", "CallFrom": "09811112222", "CallTo": "01600123456"})
        self.assertEqual(resp.json()["destination"]["numbers"], ["+919800000001"])

    @mock.patch("recovery.exotel.send_sms", return_value="SM1")
    def test_import_page_is_staff_only(self, sms):
        self.assertEqual(self.client.get(reverse("import")).status_code, 302)
        self.user.is_staff = self.user.is_superuser = True
        self.user.save()
        login_staff(self.client, self.user)
        upload = io.BytesIO((HEADER + "L-8,Kiran,9866666666,,,700,3,Acme Recoveries,\n").encode())
        upload.name = "accounts.csv"
        resp = self.client.post(reverse("import"), {"lender": self.lender.pk, "file": upload})
        self.assertContains(resp, "1 created")
        self.assertTrue(Account.objects.filter(loan_id="L-8").exists())


def template(lender, kind, body):
    return NoticeTemplate.objects.create(lender=lender, kind=kind, body=body, dlt_template_id="1107000000000009",
                                         approved_by="Compliance", approved_on=dt.date(2026, 10, 1))


class VisitTests(Base):
    def visit_notice(self, party="borrower", sent=None):
        with mock.patch("django.utils.timezone.now", return_value=sent or at(10)):
            ContactEvent.objects.create(account=self.account, agency=self.agency, kind="notice", reason="field_visit",
                                        party=party, number=self.account.number_for(party),
                                        external_id=uuid.uuid4().hex, status="queued")

    def visit(self, now, note=""):
        return services.log_visit(self.agent, self.account, "borrower", note, now)

    def test_first_visit_needs_the_notice_24_hours_before(self):
        self.notify()  # the pre-contact notice is not the visit notice
        self.assertEqual(self.visit(at(11)), "no_visit_notice")
        self.visit_notice(sent=at(10))
        self.assertEqual(self.visit(at(18)), "no_visit_notice")  # 8 hours
        self.assertEqual(self.visit(at(9, days=1)), "no_visit_notice")  # 23 hours, though it's the next day
        self.assertEqual(self.visit(at(10, days=1), note="met borrower"), "")  # 24 hours
        self.assertEqual(list(ContactEvent.objects.filter(kind__in=["visit", "visit_blocked"]).order_by("pk")
                              .values_list("kind", flat=True)), ["visit_blocked"] * 3 + ["visit"])

    def test_only_agency_notices_unlock_calls(self):
        self.visit_notice(sent=at(10, days=-2))
        self.assertEqual(policy.check(self.agent, self.account, "borrower", at(11)), "no_pre_contact_notice")

    def test_visits_keep_contact_hours_and_the_agent_rules(self):
        self.visit_notice()
        self.assertEqual(self.visit(at(20, days=1)), "outside_calling_hours")
        Agent.objects.filter(pk=self.agent.pk).update(antecedents_verified_on=None)
        self.agent.refresh_from_db()
        self.assertEqual(self.visit(at(11, days=1)), "antecedents_not_verified")

    @mock.patch("recovery.exotel.send_sms", return_value="SM1")
    def test_visit_notice_goes_once_to_each_number_and_needs_its_own_template(self, sms):
        self.notify()  # an earlier agency notice doesn't stand in for the visit notice
        self.assertEqual(services.send_notice(self.account, "field_visit"), 0)  # no visit template: no fallback text
        template(self.lender, "field_visit", "Dear {name}, {agency_name} may visit you about loan {loan_id}.")
        self.assertEqual(services.send_notice(self.account, "field_visit"), 2)  # borrower and guarantor
        self.assertEqual(services.send_notice(self.account, "field_visit"), 0)
        self.assertIn("Acme Recoveries may visit you", sms.call_args.args[2])

    def test_agent_logs_a_visit_from_the_account_page(self):
        self.visit_notice(sent=at(10, days=-2))
        self.client.force_login(self.user)
        page = self.client.get(reverse("account", args=[self.account.pk]))
        self.assertContains(page, "Log visit")
        with mock.patch("recovery.views.timezone.now", return_value=at(11)):
            self.client.post(reverse("visit", args=[self.account.pk]), {"party": "borrower", "note": "met"})
        self.assertEqual(ContactEvent.objects.get(kind="visit").detail, {"note": "met"})


class TerminationTests(Base):
    def end_template(self):
        template(self.lender, "agency_termination",
                 "Dear {name}, {lender_name} has ended its arrangement with {agency_name} for loan {loan_id}.")

    @mock.patch("recovery.exotel.send_sms", return_value="SM1")
    def test_terminating_an_agency_notifies_and_unassigns_its_borrowers(self, sms):
        self.end_template()
        Account.objects.create(lender=self.lender, loan_id="L-PAID", borrower_name="Uma", borrower_phone="+919822222222",
                               dues=0, status="paid", agency=self.agency)
        self.assertEqual(services.terminate_agency(self.agency, "ops", timezone.localdate()), (1, 0))  # open only
        self.assertEqual(sms.call_count, 2)  # borrower and guarantor
        self.assertIn("ended its arrangement with Acme Recoveries", sms.call_args.args[2])
        self.account.refresh_from_db()
        self.agency.refresh_from_db()
        self.assertEqual((self.account.agency, self.account.agent, self.agency.active), (None, None, False))
        moved = ContactEvent.objects.get(account=self.account, kind="assignment")
        self.assertEqual(moved.detail["reason"], "agency_terminated")

    @mock.patch("recovery.exotel.send_sms", return_value="SM1")
    def test_failed_termination_notices_keep_the_account_until_a_rerun_sends_them(self, sms):
        self.assertEqual(services.terminate_agency(self.agency, "ops", timezone.localdate()), (0, 1))
        sms.assert_not_called()  # never the assignment text instead
        self.assertEqual(ContactEvent.objects.filter(kind="notice_failed", reason="agency_termination").count(), 2)
        self.account.refresh_from_db()
        self.assertEqual(self.account.agency, self.agency)  # still assigned, but the agency can't reach anyone:
        routing = services.route_inbound({"CallSid": "IN1", "CallFrom": "09811112222", "CallTo": "01600123456"})
        self.assertEqual(routing["destination"]["numbers"], ["+918000000000"])  # callbacks go to the lender
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse("agent_home")).status_code, 403)
        self.end_template()
        self.assertEqual(services.terminate_agency(self.agency, "ops", timezone.localdate()), (1, 0))
        self.assertEqual(sms.call_count, 2)

    @mock.patch("recovery.exotel.send_sms", return_value="SM1")
    def test_a_reinstated_agency_must_notify_again(self, sms):
        self.end_template()
        self.notify("borrower")
        self.notify("guarantor")
        services.terminate_agency(self.agency, "ops", timezone.localdate())
        Agency.objects.filter(pk=self.agency.pk).update(active=True, engaged_to=None)
        Account.objects.filter(pk=self.account.pk).update(agency=self.agency, agent=self.agent)
        self.account.refresh_from_db()
        self.agent.refresh_from_db()
        self.assertEqual(policy.check(self.agent, self.account, "borrower", at(11)), "no_pre_contact_notice")
        services.send_notice(self.account, "pre_contact")
        self.assertEqual(policy.check(self.agent, self.account, "borrower", at(11)), "")


class AgentRegistryTests(Base):
    def test_active_agents_need_their_own_valid_mobile_and_a_past_check_date(self):
        agent = Agent(user=get_user_model().objects.create_user("new"), agency=self.agency, phone="9800000002")
        with self.assertRaises(ValidationError):
            agent.full_clean()  # not +91…
        agent.phone = self.agent.phone
        with self.assertRaisesMessage(ValidationError, "already uses this mobile"):
            agent.full_clean()
        agent.phone = "+919800000002"
        agent.antecedents_verified_on = timezone.localdate() + dt.timedelta(days=1)
        with self.assertRaises(ValidationError):
            agent.full_clean()
        agent.antecedents_verified_on = None
        agent.active, agent.phone = False, "old format"
        agent.full_clean()  # an inactive agent can be saved whatever number they had
