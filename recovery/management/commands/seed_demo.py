import datetime as dt
from decimal import Decimal

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from recovery import services
from recovery.models import Account, Agency, Agent, ContactEvent, Lender, NoticeTemplate, Recording, ReviewFlag, Transcript


class Command(BaseCommand):
    help = "Create a demo lender, agency, agent and accounts for local click-through. Dry-run telephony only."

    def add_arguments(self, parser):
        parser.add_argument("--password", default="demo-pass-2026")

    def handle(self, *args, password, **options):
        if not (settings.DEBUG and settings.EXOTEL_DRY_RUN):
            raise CommandError("Only for local demos: set DJANGO_DEBUG=1 and EXOTEL_DRY_RUN=1 so no real number is dialled.")
        lender, _ = Lender.objects.get_or_create(code="demo", defaults=dict(
            name="Demo Finance", caller_id="1600000000", exotel_sid="demo", sms_sender_id="DEMOFN",
            dlt_entity_id="0000000000000", fallback_number="+918000000000", grievance_name="Grievance Officer",
            grievance_email="grievance@example.com", grievance_phone="1800-000-0000",
            grievance_address="1 Example Road, Bengaluru", login_sms_template_id="0000000000000000002"))
        NoticeTemplate.objects.get_or_create(lender=lender, kind="pre_contact", active=True, defaults=dict(
            body="Dear {name}, your loan {loan_id} with {lender_name} has been assigned to {agency_name}. "
                 "Calls will come only from {caller_id}.",
            dlt_template_id="0000000000000000000", approved_by="Demo compliance", approved_on=dt.date.today()))
        for kind, body in [
                ("field_visit", "Dear {name}, an agent of {agency_name} may visit you about loan {loan_id} with "
                                "{lender_name}. Ask to see their ID card and authorisation letter."),
                ("agency_termination", "Dear {name}, {lender_name} has ended its arrangement with {agency_name}. "
                                       "Please do not deal with them about loan {loan_id}.")]:
            NoticeTemplate.objects.get_or_create(lender=lender, kind=kind, active=True, defaults=dict(
                body=body, dlt_template_id="0000000000000000001", approved_by="Demo compliance",
                approved_on=dt.date.today()))
        agency, _ = Agency.objects.get_or_create(lender=lender, name="Acme Recoveries", defaults=dict(
            entity_type="corporate", engaged_from=dt.date(2026, 1, 1)))
        User = get_user_model()
        ops, created = User.objects.get_or_create(username="ops", defaults={"is_staff": True, "is_superuser": True})
        if created:
            ops.set_password(password)
            ops.save()
        user, created = User.objects.get_or_create(username="agent1")
        if created:
            user.set_password(password)
            user.save()
        agent, _ = Agent.objects.get_or_create(user=user, defaults=dict(
            agency=agency, phone="+919900000001", iibf_certificate_no="DEMO-DRA-1",
            iibf_certificate_expiry=dt.date(2029, 12, 31), engaged_on=dt.date(2026, 6, 1),
            antecedents_verified_on=dt.date.today()))
        if agent.antecedents_verified_on is None:  # demo databases seeded before v0.3
            agent.antecedents_verified_on = dt.date.today()
            agent.save(update_fields=["antecedents_verified_on"])
        if not lender.login_sms_template_id:
            lender.login_sms_template_id = "0000000000000000002"
            lender.save(update_fields=["login_sms_template_id"])
        for loan_id, name, dues, dpd in [("DL-1001", "Ravi Kumar", "5400", 12), ("DL-1002", "Meena Iyer", "12800", 4),
                                          ("DL-1003", "Arjun Rao", "2150", 27)]:
            account, created = Account.objects.get_or_create(lender=lender, loan_id=loan_id, defaults=dict(
                borrower_name=name, borrower_phone=f"+9199000{loan_id[-4:]}0", dues=Decimal(dues), dpd=dpd,
                agency=agency, agent=agent))
            if created:
                services.send_notice(account, "pre_contact")
        if not ReviewFlag.objects.exists():  # one flagged call so the review queue and evidence pack have content
            account = Account.objects.get(lender=lender, loan_id="DL-1003")
            common = {"agency": agency, "agent": agent, "party": "borrower", "number": account.borrower_phone}
            attempt = ContactEvent.objects.create(account=account, kind="call_attempt", status="requested", **common)
            result = ContactEvent.objects.create(account=account, kind="call_result", origin=attempt, status="completed",
                                                 duration_seconds=94, external_id="demo-call-1", **common)
            recording = Recording.objects.create(event=result, source_url="https://demo.exotel.com/demo.mp3",
                                                 retain_until=dt.date.today() + dt.timedelta(days=184))
            recording.file.save("demo.mp3", ContentFile(b"demo audio placeholder"), save=True)
            line = "Aaj paisa nahi diya toh police aapko kal arrest karegi."
            transcript = Transcript.objects.create(recording=recording, job_id="demo", state="done", language="hi-IN",
                                                   text=line, segments=[{"speaker": "SPEAKER_00", "start": 12.0, "end": 16.5, "text": line}],
                                                   review_model="demo", reviewed_at=timezone.now())
            ReviewFlag.objects.create(transcript=transcript, clause="100Z(8)", quote="police aapko kal arrest karegi",
                                      severity="high", explanation="Threatens arrest by police for non-payment.", model="demo")
        self.stdout.write(f"Demo ready. Agents: log in with mobile {agent.phone}; in dry run the SMS code is printed "
                          f"in the server log. Staff: log in as ops with password {password!r}, then set up an "
                          f"authenticator app with the key shown.")
