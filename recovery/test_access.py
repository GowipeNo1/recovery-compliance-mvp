import base64
import datetime as dt
import io
import re
import time
import zipfile
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client, SimpleTestCase
from django.urls import reverse
from django.utils import timezone

from . import access, evidence
from .models import Agency, Agent, AuditEvent, LoginCode, TwoFactor
from .tests import Base, login_staff, template

PASSWORD = "a-long-test-password"


def sent_code(sms):
    """The 6-digit code in the last mocked SMS."""
    return re.search(r"\b(\d{6})\b", sms.call_args.args[2]).group(1)


class TotpTests(SimpleTestCase):
    def test_matches_rfc_6238_vectors(self):
        secret = base64.b32encode(b"12345678901234567890").decode()
        self.assertEqual([access.totp(secret, t) for t in (59, 1111111109, 1234567890, 2000000000)],
                         ["287082", "081804", "005924", "279037"])


@mock.patch("recovery.exotel.send_sms", return_value="SM1")
class AgentLoginTests(Base):
    def request_code(self, phone="98000 00001"):
        return self.client.post(reverse("login"), {"phone": phone})

    def enter(self, code):
        return self.client.post(reverse("login_code"), {"code": code})

    def logged_in(self):
        return self.client.session.get("_auth_user_id") == str(self.user.pk)

    def test_agent_logs_in_with_an_sms_code(self, sms):
        self.assertRedirects(self.request_code(), reverse("login_code"))
        self.assertEqual(sms.call_args.args[1], "+919800000001")
        self.assertRedirects(self.enter(sent_code(sms)), reverse("agent_home"))
        self.assertTrue(self.logged_in())
        self.assertEqual(list(AuditEvent.objects.values_list("action", flat=True).order_by("pk")),
                         ["login_code_sent", "login"])

    def test_unknown_numbers_get_the_same_answer_and_no_sms(self, sms):
        self.assertRedirects(self.request_code("9123456789"), reverse("login_code"))
        sms.assert_not_called()
        self.enter("123456")
        self.assertFalse(self.logged_in())

    def test_codes_are_single_use_and_expire(self, sms):
        self.request_code()
        code = sent_code(sms)
        LoginCode.objects.update(created_at=timezone.now() - access.CODE_TTL - dt.timedelta(seconds=1))
        self.enter(code)
        self.assertFalse(self.logged_in())
        self.request_code()
        code = sent_code(sms)
        self.enter(code)
        self.assertTrue(self.logged_in())
        self.client.logout()
        session = self.client.session
        session["login_user"] = self.user.pk  # back on the code page with the same code
        session.save()
        self.enter(code)
        self.assertFalse(self.logged_in())

    def test_a_code_locks_after_too_many_wrong_tries(self, sms):
        self.request_code()
        code = sent_code(sms)
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(access.MAX_CODE_TRIES):
            self.enter(wrong)
        self.enter(code)
        self.assertFalse(self.logged_in())
        self.assertEqual(AuditEvent.objects.filter(action="login_failed").count(), access.MAX_CODE_TRIES + 1)

    def test_sms_codes_are_rate_limited(self, sms):
        for _ in range(access.MAX_CODES_PER_HOUR + 2):
            self.request_code()
        self.assertEqual(sms.call_count, access.MAX_CODES_PER_HOUR)

    def test_sms_codes_are_capped_per_day(self, sms):
        LoginCode.objects.bulk_create(LoginCode(user=self.user, code_hash="x", used=True)
                                      for _ in range(access.MAX_CODES_PER_DAY))
        LoginCode.objects.update(created_at=timezone.now() - dt.timedelta(hours=2))
        self.request_code()
        sms.assert_not_called()

    def test_users_with_staff_rights_cannot_use_sms_login(self, sms):
        self.user.is_staff = True
        self.user.save()
        self.request_code()
        sms.assert_not_called()

    def test_agents_of_an_ended_agency_get_no_code(self, sms):
        Agency.objects.filter(pk=self.agency.pk).update(active=False)
        self.request_code()
        sms.assert_not_called()

    def test_an_agent_given_permissions_must_use_the_staff_login(self, sms):
        self.client.force_login(self.user)  # an SMS-only session
        self.user.user_permissions.add(Permission.objects.get(codename="view_contactevent"))
        page = self.client.get(reverse("dashboard"))
        self.assertRedirects(page, f"{reverse('staff_login')}?next={reverse('dashboard')}", fetch_redirect_response=False)


class StaffLoginTests(Base):
    def setUp(self):
        self.staff = get_user_model().objects.create_user("ops", password=PASSWORD, is_staff=True, is_superuser=True)

    def password_step(self, password=PASSWORD, username="ops"):
        return self.client.post(reverse("staff_login"), {"username": username, "password": password})

    def logged_in(self):
        return self.client.session.get("_auth_user_id") == str(self.staff.pk)

    def test_first_login_enrols_an_authenticator(self):
        self.assertRedirects(self.password_step(), reverse("staff_code"))
        self.assertFalse(self.logged_in())  # a password alone is not a login
        secret = self.client.get(reverse("staff_code")).context["secret"]
        page = self.client.post(reverse("staff_code"), {"code": access.totp(secret, time.time())})
        self.assertRedirects(page, reverse("dashboard"), fetch_redirect_response=False)
        self.assertTrue(self.logged_in())
        self.assertIsNotNone(TwoFactor.objects.get(user=self.staff).confirmed_at)
        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 200)

    def test_codes_cannot_be_replayed(self):
        two_factor = TwoFactor.objects.create(user=self.staff, secret=access.new_secret(), confirmed_at=timezone.now())
        now = 1_800_000_000
        code = access.totp(two_factor.secret, now)
        self.assertTrue(access.verify_totp(two_factor, code, now))
        self.assertFalse(access.verify_totp(two_factor, code, now))
        self.assertTrue(access.verify_totp(two_factor, access.totp(two_factor.secret, now + 30), now + 30))
        self.assertFalse(access.verify_totp(two_factor, "12345", now + 60))

    def test_wrong_authenticator_codes_lock_the_username(self):
        two_factor = TwoFactor.objects.create(user=self.staff, secret=access.new_secret(), confirmed_at=timezone.now())
        self.password_step()
        for _ in range(access.MAX_FAILURES):
            self.client.post(reverse("staff_code"), {"code": "000000"})
        self.password_step()
        page = self.client.post(reverse("staff_code"), {"code": access.totp(two_factor.secret, time.time())}, follow=True)
        self.assertContains(page, "Too many attempts")
        self.assertFalse(self.logged_in())

    def test_wrong_passwords_lock_only_that_address(self):
        for _ in range(access.MAX_FAILURES):
            self.password_step("wrong-password")
        self.assertContains(self.password_step(), "Too many attempts")
        page = self.client.post(reverse("staff_login"), {"username": "ops", "password": PASSWORD}, REMOTE_ADDR="10.0.0.9")
        self.assertRedirects(page, reverse("staff_code"))

    def test_a_new_key_is_seen_only_by_the_session_that_enrols_it(self):
        self.password_step()
        mine = self.client.get(reverse("staff_code")).context["secret"]
        other = Client()
        other.post(reverse("staff_login"), {"username": "ops", "password": PASSWORD})
        self.assertNotEqual(other.get(reverse("staff_code")).context["secret"], mine)
        self.assertFalse(TwoFactor.objects.exists())  # nothing stored until a code proves the app has the key

    def test_a_next_value_that_is_not_a_path_falls_back_to_the_dashboard(self):
        two_factor = TwoFactor.objects.create(user=self.staff, secret=access.new_secret(), confirmed_at=timezone.now())
        self.client.post(reverse("staff_login"), {"username": "ops", "password": PASSWORD, "next": "foo"})
        page = self.client.post(reverse("staff_code"), {"code": access.totp(two_factor.secret, time.time())})
        self.assertRedirects(page, reverse("dashboard"), fetch_redirect_response=False)

    def test_agents_cannot_use_the_staff_login(self):
        self.assertContains(self.password_step(username="asha"), "mobile number")

    def test_staff_sessions_without_two_factor_are_logged_out(self):
        self.client.force_login(self.staff)
        page = self.client.get(reverse("dashboard"))
        self.assertRedirects(page, f"{reverse('staff_login')}?next={reverse('dashboard')}", fetch_redirect_response=False)
        self.assertFalse(self.logged_in())
        login_staff(self.client, self.staff)
        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 200)

    def test_admin_login_goes_through_two_factor(self):
        self.assertRedirects(self.client.get("/admin/login/?next=/admin/"), f"{reverse('staff_login')}?next=/admin/",
                             fetch_redirect_response=False)


class AuditTests(Base):
    def test_account_views_are_logged_append_only_and_exported(self):
        self.client.force_login(self.user)
        self.client.get(reverse("account", args=[self.account.pk]))
        event = AuditEvent.objects.get(action="account_viewed")
        self.assertEqual((event.user, event.account, event.ip), (self.user, self.account, "127.0.0.1"))
        with self.assertRaises(RuntimeError):
            event.save()
        with self.assertRaises(RuntimeError):
            AuditEvent.objects.all().delete()
        staff = get_user_model().objects.create_user("ops", password=PASSWORD, is_staff=True, is_superuser=True)
        pack, _ = evidence.build_pack(self.account, staff)
        log = zipfile.ZipFile(io.BytesIO(pack.read())).read("access_log.csv").decode("utf-8-sig")
        self.assertIn("Account viewed", log)
        self.assertIn("asha", log)

    def test_admin_account_pages_and_visit_notices_are_audited(self):
        staff = get_user_model().objects.create_user("ops", password=PASSWORD, is_staff=True, is_superuser=True)
        login_staff(self.client, staff)
        self.client.get(reverse("admin:recovery_account_change", args=[self.account.pk]))
        self.assertTrue(AuditEvent.objects.filter(action="account_viewed", user=staff, detail__via="admin").exists())
        url, action = reverse("admin:recovery_account_changelist"), "send_field_visit_notice"
        with mock.patch("recovery.exotel.send_sms", return_value="SM1"):
            self.client.post(url, {"action": action, "_selected_action": [self.account.pk]})  # no visit template yet
            self.assertFalse(AuditEvent.objects.filter(action="field_visit_notice").exists())
            template(self.lender, "field_visit", "Dear {name}, {agency_name} may visit you about loan {loan_id}.")
            self.client.post(url, {"action": action, "_selected_action": [self.account.pk]})
        self.assertEqual(AuditEvent.objects.get(action="field_visit_notice").detail, {"sent": 2})

    def test_terminating_an_agency_from_admin_is_audited(self):
        staff = get_user_model().objects.create_user("ops", password=PASSWORD, is_staff=True, is_superuser=True)
        login_staff(self.client, staff)
        with mock.patch("recovery.exotel.send_sms", return_value="SM1"):
            self.client.post(reverse("admin:recovery_agency_changelist"),
                             {"action": "terminate", "_selected_action": [self.agency.pk]})
        self.assertFalse(Agent.objects.get(pk=self.agent.pk).agency.active)
        self.assertTrue(AuditEvent.objects.filter(action="agency_terminated", user=staff).exists())
