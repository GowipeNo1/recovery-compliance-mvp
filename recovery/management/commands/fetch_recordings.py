import hashlib

from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand
from django.utils import timezone

from recovery import exotel
from recovery.models import Recording

MAX_ATTEMPTS = 5


class Command(BaseCommand):
    help = "Download pending call recordings, hash and store them. Run every few minutes from cron."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=200)

    def handle(self, *args, limit, **options):
        fetched = failed = 0
        pending = (Recording.objects.filter(file="", attempts__lt=MAX_ATTEMPTS)
                   .select_related("event__account__lender").order_by("attempts", "pk")[:limit])
        for rec in pending:
            rec.attempts += 1
            try:
                data = exotel.download(rec.event.account.lender, rec.source_url)
                rec.file.save(f"{rec.pk}.mp3", ContentFile(data), save=False)  # never name files from callback data
            except (exotel.ExotelError, OSError) as exc:
                rec.fetch_error = str(exc)[:300]
                rec.save(update_fields=["fetch_error", "attempts"])
                failed += 1
                continue
            rec.sha256 = hashlib.sha256(data).hexdigest()
            rec.size_bytes = len(data)
            rec.fetched_at = timezone.now()
            rec.fetch_error = ""
            rec.save()
            fetched += 1
        self.stdout.write(f"Fetched {fetched}, failed {failed}.")
