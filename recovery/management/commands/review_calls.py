from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from recovery import review


class Command(BaseCommand):
    help = "Transcribe fetched recordings (Sarvam batch jobs), collect finished jobs, and AI-review new transcripts."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=50)

    def handle(self, *args, limit, **options):
        if not settings.SARVAM_API_KEY:
            raise CommandError("SARVAM_API_KEY is not set; nothing was sent.")
        submitted, submit_failed = review.submit_pending(limit)
        collected, collect_failed = review.collect_results(limit)
        reviewed, review_failed = review.review_pending(limit)
        self.stdout.write(f"Submitted {submitted}, transcribed {collected}, reviewed {reviewed}; "
                          f"failures: submit {submit_failed}, transcription {collect_failed}, review {review_failed}.")
        if submit_failed or collect_failed or review_failed:
            raise CommandError("Some calls failed; see Transcript errors in admin.")
