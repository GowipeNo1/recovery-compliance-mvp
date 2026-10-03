import datetime as dt
import hashlib
import io
import json
import tempfile
import zipfile
from unittest import mock

from django.core.files.base import ContentFile
from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import review, sarvam
from .models import Agency, Agent, ContactEvent, Recording, ReviewFlag, Transcript
from .tests import Base, login_staff

THREAT = "Pay today or the police will arrest you tomorrow."


class ReviewBase(Base):
    def setUp(self):
        media = tempfile.TemporaryDirectory()
        self.addCleanup(media.cleanup)
        override = override_settings(MEDIA_ROOT=media.name)
        override.enable()
        self.addCleanup(override.disable)
        attempt = self.dial("CA50")
        self.result = self.attempt("CA50", kind="call_result", origin=attempt, status="completed", duration_seconds=95)
        self.recording = Recording.objects.create(event=self.result, source_url="https://x.exotel.com/r.mp3",
                                                  retain_until=dt.date(2027, 5, 1), sha256="ab" * 32, size_bytes=5)
        self.recording.file.save("1.mp3", ContentFile(b"audio"), save=True)

    def another_recording(self, sid="CA51"):
        result = self.attempt(sid, kind="call_result", origin=self.dial(sid), status="completed", duration_seconds=30)
        recording = Recording.objects.create(event=result, source_url="https://x.exotel.com/2.mp3",
                                             retain_until=dt.date(2027, 5, 1))
        recording.file.save("2.mp3", ContentFile(b"audio 2"), save=True)
        return recording

    def transcript(self, text=THREAT, recording=None, **extra):
        return Transcript.objects.create(recording=recording or self.recording, job_id="job-1", state="done", text=text,
                                         segments=[{"speaker": "SPEAKER_00", "start": 0.0, "end": 4.0, "text": text}],
                                         **extra)

    def flag(self, transcript=None, severity="high", quote="the police will arrest you"):
        return ReviewFlag.objects.create(transcript=transcript or self.transcript(), clause="100Z(8)", quote=quote,
                                         severity=severity, explanation="Arrest threat", model="sarvam-105b")

    def become_superuser(self):
        self.user.is_staff = self.user.is_superuser = True
        self.user.save()
        login_staff(self.client, self.user)


class PipelineTests(ReviewBase):
    @mock.patch("recovery.sarvam.submit_transcription", return_value="job-9")
    def test_submits_each_fetched_recording_once(self, submit):
        self.assertEqual(review.submit_pending(10), (1, 0))
        self.assertEqual(review.submit_pending(10), (0, 0))
        transcript = Transcript.objects.get()
        self.assertEqual(transcript.state, "submitted")
        self.assertIsNotNone(transcript.submitted_at)

    def test_one_bad_recording_does_not_stop_the_batch(self):
        self.another_recording()
        with mock.patch("recovery.sarvam.submit_transcription", side_effect=[TypeError("odd reply"), "job-2"]):
            self.assertEqual(review.submit_pending(10), (1, 1))
        self.assertEqual(sorted(Transcript.objects.values_list("state", flat=True)), ["failed", "submitted"])

    def test_failed_submissions_retry_an_hour_apart_then_stop(self):
        with mock.patch("recovery.sarvam.submit_transcription", side_effect=sarvam.SarvamError("HTTP 500")) as submit:
            review.submit_pending(10)
            review.submit_pending(10)  # too soon to retry
            self.assertEqual(submit.call_count, 1)
            for _ in range(review.MAX_ATTEMPTS + 1):
                Transcript.objects.update(updated_at=timezone.now() - review.RETRY_WAIT)
                review.submit_pending(10)
        self.assertEqual(submit.call_count, review.MAX_ATTEMPTS)
        transcript = Transcript.objects.get()
        self.assertEqual((transcript.state, transcript.attempts, transcript.error), ("failed", 3, "HTTP 500"))

    def test_admin_retry_rearms_stopped_transcripts(self):
        stopped = Transcript.objects.create(recording=self.recording, state="failed", attempts=review.MAX_ATTEMPTS)
        self.become_superuser()
        self.client.post(reverse("admin:recovery_transcript_changelist"),
                         {"action": "retry", "_selected_action": [stopped.pk]})
        with mock.patch("recovery.sarvam.submit_transcription", return_value="job-11"):
            self.assertEqual(review.submit_pending(10), (1, 0))

    def test_unstorable_result_fails_without_blocking_the_queue(self):
        first = Transcript.objects.create(recording=self.recording, job_id="a", state="submitted")
        Transcript.objects.create(recording=self.another_recording(), job_id="b", state="submitted")
        bad = {"text": "\ud83d", "segments": [], "language": ""}  # a lone surrogate: the database refuses it
        good = {"text": "hi", "segments": [], "language": "hi-IN"}
        with mock.patch("recovery.sarvam.transcription_result", side_effect=[bad, good]), \
                self.assertLogs("recovery.review", "ERROR"):
            self.assertEqual(review.collect_results(10), (1, 1))
        first.refresh_from_db()
        self.assertEqual((first.state, first.attempts), ("failed", 1))

    def test_collects_finished_jobs(self):
        transcript = Transcript.objects.create(recording=self.recording, job_id="job-9", state="submitted")
        done = {"text": "hello", "segments": [{"speaker": "SPEAKER_00", "start": 0, "end": 1, "text": "hello"}],
                "language": "hi-IN"}
        with mock.patch("recovery.sarvam.transcription_result", side_effect=[None, done]):
            review.collect_results(10)
            transcript.refresh_from_db()
            self.assertEqual(transcript.state, "submitted")
            review.collect_results(10)
        transcript.refresh_from_db()
        self.assertEqual((transcript.state, transcript.text, transcript.language), ("done", "hello", "hi-IN"))

    def test_failed_job_is_resubmitted(self):
        transcript = Transcript.objects.create(recording=self.recording, job_id="job-9", state="submitted")
        with mock.patch("recovery.sarvam.transcription_result", side_effect=sarvam.JobFailed("job Failed")):
            self.assertEqual(review.collect_results(10), (0, 1))
        transcript.refresh_from_db()
        self.assertEqual((transcript.state, transcript.error, transcript.attempts), ("failed", "job Failed", 1))
        Transcript.objects.update(updated_at=timezone.now() - review.RETRY_WAIT)
        with mock.patch("recovery.sarvam.submit_transcription", return_value="job-10"):
            self.assertEqual(review.submit_pending(10), (1, 0))
        transcript.refresh_from_db()
        self.assertEqual((transcript.state, transcript.job_id), ("submitted", "job-10"))

    def test_poll_errors_are_retried_and_do_not_stop_the_batch(self):
        first = Transcript.objects.create(recording=self.recording, job_id="a", state="submitted")
        Transcript.objects.create(recording=self.another_recording(), job_id="b", state="submitted")
        done = {"text": "hi", "segments": [], "language": "hi-IN"}
        with mock.patch("recovery.sarvam.transcription_result", side_effect=[OSError("reset"), done]):
            self.assertEqual(review.collect_results(10), (1, 0))
        first.refresh_from_db()
        self.assertEqual((first.state, first.error, first.attempts), ("submitted", "reset", 0))

    def test_polling_rotates_through_jobs(self):
        Transcript.objects.create(recording=self.recording, job_id="a", state="submitted")
        Transcript.objects.create(recording=self.another_recording(), job_id="b", state="submitted")
        with mock.patch("recovery.sarvam.transcription_result", return_value=None) as poll:
            review.collect_results(1)
            review.collect_results(1)
        self.assertEqual([c.args[0] for c in poll.call_args_list], ["a", "b"])

    def test_stalled_job_fails_after_24_hours(self):
        transcript = Transcript.objects.create(recording=self.recording, job_id="a", state="submitted",
                                               submitted_at=timezone.now() - dt.timedelta(hours=25))
        with mock.patch("recovery.sarvam.transcription_result", return_value=None):
            self.assertEqual(review.collect_results(10), (0, 1))
        transcript.refresh_from_db()
        self.assertEqual(transcript.state, "failed")

    def test_command_needs_a_key_and_reports_failures(self):
        with override_settings(SARVAM_API_KEY=""), self.assertRaises(CommandError):
            call_command("review_calls")
        self.assertFalse(Transcript.objects.exists())  # no attempt was burnt
        with override_settings(SARVAM_API_KEY="key"), self.assertRaises(CommandError), \
                mock.patch("recovery.sarvam.submit_transcription", side_effect=sarvam.SarvamError("down")):
            call_command("review_calls", stdout=io.StringIO())


class ReviewTests(ReviewBase):
    def test_keeps_only_findings_quoted_from_the_transcript(self):
        transcript = self.transcript()
        reply = {"findings": [
            {"clause": "100Z(8)", "quote": "The police will  arrest you, tomorrow!", "severity": "high",
             "explanation": "Arrest threat"},
            {"clause": "100Z(8)", "quote": "[0s] SPEAKER_00: Pay today or the police", "severity": "medium",
             "explanation": "Copied the line label too"},
            {"clause": "100Z(8)", "quote": "words that were never said", "severity": "high", "explanation": "Invented"},
            {"clause": "100Z(8)", "quote": "you", "severity": "high", "explanation": "Too short to prove anything"},
            {"clause": "100Z(8)", "quote": "olice will arres", "severity": "high", "explanation": "Not whole words"},
            {"clause": "999", "quote": "Pay today or the police", "severity": "low", "explanation": "Not a clause"},
        ]}
        with mock.patch("recovery.sarvam.chat_json", return_value=reply), self.assertLogs("recovery.review") as logs:
            flags = review.review_transcript(transcript)
        self.assertEqual([(f.clause, f.quote) for f in flags],
                         [("100Z(8)", "The police will  arrest you, tomorrow!"), ("100Z(8)", "Pay today or the police")])
        self.assertIn("dropped 4 of 6", logs.output[0])
        transcript.refresh_from_db()
        self.assertIsNotNone(transcript.reviewed_at)

    def test_hindi_quotes_match_across_unicode_forms(self):
        transcript = self.transcript("पैसा दो वरना पुलिस आपको कल गिर\u095e्\u200dतार करेगी।")  # precomposed nukta, ZWJ
        quote = "पुलिस आपको कल गिर\u092b\u093c्तार करेगी"  # same words, nukta as a combining mark
        reply = {"findings": [{"clause": "100Z(8)", "quote": quote, "severity": "high", "explanation": "Arrest"},
                              # differs only in a vowel sign, so it was never said (a \w regex ignores vowel signs)
                              {"clause": "100Z(8)", "quote": "पिसा दो वरना पुलिस", "severity": "high", "explanation": "x"}]}
        with mock.patch("recovery.sarvam.chat_json", return_value=reply), self.assertLogs("recovery.review"):
            self.assertEqual([f.quote for f in review.review_transcript(transcript)], [quote])

    def test_review_pending_skips_reviewed_transcripts(self):
        self.transcript(reviewed_at=timezone.now())
        with mock.patch("recovery.sarvam.chat_json") as chat:
            self.assertEqual(review.review_pending(10), (0, 0))
        chat.assert_not_called()

    def test_bad_model_replies_are_retried_then_dropped(self):
        broken = self.transcript()
        self.transcript(recording=self.another_recording())
        with mock.patch("recovery.sarvam.chat_json", side_effect=[{"findings": "none"}, {"findings": []}]):
            self.assertEqual(review.review_pending(10), (1, 1))
        broken.refresh_from_db()
        self.assertEqual((broken.review_errors, broken.reviewed_at), (1, None))
        with mock.patch("recovery.sarvam.chat_json", side_effect=KeyError("choices")) as chat:
            review.review_pending(10)  # too soon after the first failure
            self.assertEqual(chat.call_count, 0)
            for _ in range(review.MAX_ATTEMPTS):
                Transcript.objects.update(updated_at=timezone.now() - review.RETRY_WAIT)
                review.review_pending(10)
        self.assertEqual(chat.call_count, review.MAX_ATTEMPTS - 1)

    def test_decision_is_recorded_and_logged(self):
        flag = self.flag()
        review.decide(flag, self.user, "confirmed", "clear threat")
        flag.refresh_from_db()
        self.assertEqual((flag.status, flag.reviewed_by), ("confirmed", self.user))
        self.assertTrue(ContactEvent.objects.filter(kind="review", reason="confirmed").exists())
        with self.assertRaises(ValueError):
            review.decide(flag, self.user, "maybe", "")
        with self.assertRaises(ValueError):  # a decision is final; it can't be overwritten
            review.decide(flag, self.user, "dismissed", "changed my mind")
        flag.refresh_from_db()
        self.assertEqual(flag.status, "confirmed")

    def test_two_reviewers_cannot_both_decide(self):
        flag = self.flag()
        mine, theirs = ReviewFlag.objects.get(pk=flag.pk), ReviewFlag.objects.get(pk=flag.pk)
        review.decide(mine, self.user, "confirmed", "")
        with self.assertRaises(ValueError):
            review.decide(theirs, self.user, "dismissed", "")
        self.assertEqual(ReviewFlag.objects.get(pk=flag.pk).status, "confirmed")
        self.assertEqual(ContactEvent.objects.filter(kind="review").count(), 1)


@override_settings(SARVAM_API_KEY="key")
class SarvamClientTests(SimpleTestCase):
    def test_submit_runs_the_batch_job_steps_in_order(self):
        replies = [{"job_id": "j1"}, {"upload_urls": {"call.mp3": {"file_url": "https://blob.example/u"}}}, {}]
        with mock.patch("recovery.sarvam._call", side_effect=replies) as call, \
                mock.patch("recovery.sarvam._put_blob") as put:
            self.assertEqual(sarvam.submit_transcription(b"audio", "call.mp3"), "j1")
        self.assertEqual([c.args[1] for c in call.call_args_list],
                         ["/speech-to-text/job/v1", "/speech-to-text/job/v1/upload-files", "/speech-to-text/job/v1/j1/start"])
        put.assert_called_once_with("https://blob.example/u", b"audio")

    def test_result_waits_then_parses_diarized_output(self):
        with mock.patch("recovery.sarvam._call", return_value={"job_state": "Running"}):
            self.assertIsNone(sarvam.transcription_result("j1"))
        status = {"job_state": "Completed", "job_details": [{"outputs": [{"file_name": "0.json"}]}]}
        links = {"download_urls": {"0.json": {"file_url": "https://blob.example/d"}}}
        output = {"transcript": "hi there", "language_code": "hi-IN", "diarized_transcript": {"entries": [
            {"speaker_id": "SPEAKER_01", "start_time_seconds": 0.5, "end_time_seconds": 1.5, "transcript": "hi there"}]}}
        with mock.patch("recovery.sarvam._call", side_effect=[status, links]), \
                mock.patch("recovery.sarvam._get_json", return_value=output):
            result = sarvam.transcription_result("j1")
        self.assertEqual(result["segments"][0], {"speaker": "SPEAKER_01", "start": 0.5, "end": 1.5, "text": "hi there"})
        with mock.patch("recovery.sarvam._call", return_value={"job_state": "Failed"}), \
                self.assertRaises(sarvam.SarvamError):
            sarvam.transcription_result("j1")

    def test_odd_or_unreadable_output(self):
        parsed = sarvam.parse_output({"transcript": "a\x00b", "diarized_transcript": {"entries": [
            {"speaker_id": "SPEAKER_00", "start_time_seconds": float("nan"), "end_time_seconds": 2,
             "transcript": "x\ud83dy"}]}})
        self.assertEqual(parsed["text"], "ab")
        self.assertEqual(parsed["segments"][0], {"speaker": "SPEAKER_00", "start": None, "end": 2, "text": "x?y"})
        status = {"job_state": "Completed", "job_details": [{"outputs": [{"file_name": "0.json"}]}]}
        links = {"download_urls": {"0.json": {"file_url": "https://blob.example/d"}}}
        with mock.patch("recovery.sarvam._call", side_effect=[status, links]), \
                mock.patch("recovery.sarvam._get_json", return_value={"diarized_transcript": ["not", "a", "dict"]}), \
                self.assertRaises(sarvam.JobFailed):
            sarvam.transcription_result("j1")
        with mock.patch("recovery.sarvam._call", return_value={"job_state": "Completed", "job_details": []}), \
                self.assertRaises(sarvam.JobFailed):
            sarvam.transcription_result("j1")

    def test_chat_json_parses_model_content(self):
        reply = {"choices": [{"message": {"content": '{"findings": []}'}}]}
        with mock.patch("recovery.sarvam._call", return_value=reply):
            self.assertEqual(sarvam.chat_json("sys", "user", {"type": "object"}), {"findings": []})
        with mock.patch("recovery.sarvam._call", return_value={"choices": []}), self.assertRaises(sarvam.SarvamError):
            sarvam.chat_json("sys", "user", {"type": "object"})


class OpsViewTests(ReviewBase):
    def test_review_queue_and_decision(self):
        flag = self.flag()
        self.assertEqual(self.client.get(reverse("review_queue")).status_code, 302)  # agents can't review
        self.become_superuser()
        self.assertContains(self.client.get(reverse("review_queue")), "the police will arrest you")
        self.client.post(reverse("review_flag", args=[flag.pk]), {"decision": "dismissed", "note": "joke"})
        flag.refresh_from_db()
        self.assertEqual(flag.status, "dismissed")
        page = self.client.post(reverse("review_flag", args=[flag.pk]), {"decision": "confirmed"}, follow=True)
        self.assertContains(page, "already been decided")
        flag.refresh_from_db()
        self.assertEqual(flag.status, "dismissed")

    def test_review_queue_puts_high_severity_first(self):
        transcript = self.transcript()
        low = self.flag(transcript, severity="low")
        high = self.flag(transcript, severity="high")
        self.become_superuser()
        self.assertEqual([f.pk for f in self.client.get(reverse("review_queue")).context["flags"]], [high.pk, low.pk])

    def test_recording_audio_needs_permission(self):
        url = reverse("recording_audio", args=[self.recording.pk])
        self.assertEqual(self.client.get(url).status_code, 302)
        self.become_superuser()
        self.assertEqual(b"".join(self.client.get(url).streaming_content), b"audio")
        self.recording.file.storage.delete(self.recording.file.name)
        with self.assertLogs("recovery.views", "ERROR"):
            self.assertEqual(self.client.get(url).status_code, 404)

    def test_evidence_pack_contents_and_manifest(self):
        self.notify()
        self.flag()
        url = reverse("evidence_pack", args=[self.account.pk])
        self.assertEqual(self.client.get(url).status_code, 302)
        self.become_superuser()
        pack = zipfile.ZipFile(io.BytesIO(b"".join(self.client.get(url).streaming_content)))
        names = set(pack.namelist())
        expected = {"account.json", "contact_log.csv", "notices.csv", "agents.csv", "review_flags.csv", "manifest.json",
                    f"calls/{self.result.pk}.mp3", f"calls/{self.result.pk}.txt"}
        self.assertTrue(expected <= names, names)
        manifest = json.loads(pack.read("manifest.json"))
        self.assertEqual(manifest["files"]["contact_log.csv"], hashlib.sha256(pack.read("contact_log.csv")).hexdigest())
        self.assertEqual(manifest["files"][f"calls/{self.result.pk}.mp3"], hashlib.sha256(b"audio").hexdigest())
        self.assertEqual(pack.getinfo(f"calls/{self.result.pk}.mp3").compress_type, zipfile.ZIP_STORED)
        self.assertEqual(manifest["hash_mismatches"], [f"calls/{self.result.pk}.mp3"])  # setUp stores a fake hash
        self.assertIn("100Z(8)", pack.read("review_flags.csv").decode())
        self.assertIn("[0s] SPEAKER_00: " + THREAT, pack.read(f"calls/{self.result.pk}.txt").decode())
        self.assertTrue(ContactEvent.objects.filter(kind="evidence_export").exists())

    def test_evidence_pack_is_safe_to_open_and_survives_missing_audio(self):
        self.flag(quote='=HYPERLINK("http://evil.example","x")')
        self.recording.file.storage.delete(self.recording.file.name)
        unrecorded = self.attempt("CA52", kind="call_result", origin=self.dial("CA52"), status="completed",
                                  duration_seconds=40)
        self.attempt("CA53", kind="call_result", origin=self.dial("CA53"), status="busy")  # nothing to record
        self.become_superuser()
        url = reverse("evidence_pack", args=[self.account.pk])
        pack = zipfile.ZipFile(io.BytesIO(b"".join(self.client.get(url).streaming_content)))
        self.assertIn("'=HYPERLINK", pack.read("review_flags.csv").decode("utf-8-sig"))
        log = pack.read("contact_log.csv").decode("utf-8-sig")
        self.assertIn(",+919811112222,", log)  # plain numbers are left alone
        self.assertIn("detail", log.splitlines()[0])
        self.assertNotIn(f"calls/{self.result.pk}.mp3", pack.namelist())
        self.assertEqual(json.loads(pack.read("manifest.json"))["missing_recordings"],
                         [f"calls/{self.result.pk}.mp3", f"calls/{unrecorded.pk}.mp3"])

    def test_dashboard_counts_by_agency(self):
        self.attempt(kind="call_blocked", reason="outside_calling_hours")
        self.flag()
        self.become_superuser()
        page = self.client.get(reverse("dashboard"))
        self.assertContains(page, "Acme Recoveries")
        self.assertEqual(page.context["rows"][0]["blocked"], 1)
        self.assertEqual(page.context["rows"][0]["flags_pending"], 1)
        self.assertEqual(page.context["pipeline"], {"stuck": 0, "queued": 1})  # done, not yet AI-reviewed
        self.assertEqual(page.context["rows"][0]["checks_due"], 0)
        Agent.objects.filter(pk=self.agent.pk).update(antecedents_verified_on=None)
        self.assertEqual(self.client.get(reverse("dashboard")).context["rows"][0]["checks_due"], 1)

    def test_dashboard_counts_empty_recordings_and_stuck_transcripts(self):
        self.recording.file = ""
        self.recording.save()
        Transcript.objects.create(recording=self.another_recording(), state="failed", attempts=review.MAX_ATTEMPTS)
        self.become_superuser()
        page = self.client.get(reverse("dashboard"))
        self.assertEqual(page.context["rows"][0]["missing_recordings"], 1)
        self.assertEqual(page.context["pipeline"], {"stuck": 1, "queued": 0})
        self.assertContains(page, "stopped after 3 failed tries")

    def test_public_agency_list_follows_100K(self):
        Agency.objects.create(lender=self.lender, name="Gone Agency", entity_type="individual",
                              engaged_from=dt.date(2025, 1, 1), active=False)
        self.client.logout()
        page = self.client.get(reverse("agency_list", args=["demo"]))
        self.assertContains(page, "Acme Recoveries")
        self.assertContains(page, "Corporate")
        self.assertNotContains(page, "Gone Agency")
        self.assertEqual(self.client.get(reverse("agency_list", args=["nobody"])).status_code, 404)


@override_settings(SARVAM_API_KEY="key")
class SarvamHttpTests(SimpleTestCase):
    def test_call_sends_key_and_json(self):
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = b'{"job_id": "j1"}'
        with mock.patch("recovery.sarvam._opener.open", return_value=response) as urlopen:
            self.assertEqual(sarvam._call("POST", "/speech-to-text/job/v1", {"a": 1}), {"job_id": "j1"})
        request = urlopen.call_args.args[0]
        self.assertEqual((request.full_url, request.get_header("Api-subscription-key"), request.data),
                         ("https://api.sarvam.ai/speech-to-text/job/v1", "key", b'{"a": 1}'))
        with mock.patch("recovery.sarvam._opener.open", return_value=response) as urlopen:
            sarvam._put_blob("https://blob.example/u", b"audio")
        self.assertEqual(urlopen.call_args.args[0].get_header("X-ms-blob-type"), "BlockBlob")

    def test_errors_become_sarvam_errors(self):
        with mock.patch("recovery.sarvam._opener.open", side_effect=ConnectionResetError("reset")), \
                self.assertRaises(sarvam.SarvamError):
            sarvam._call("GET", "/x")
        with override_settings(SARVAM_API_KEY=""), self.assertRaises(sarvam.SarvamError):
            sarvam._call("GET", "/x")
        with self.assertRaises(sarvam.SarvamError):
            sarvam._put_blob("http://insecure.example/u", b"audio")

    def test_rejects_non_object_json_and_redirects(self):
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = b"[1, 2]"
        with mock.patch("recovery.sarvam._opener.open", return_value=response), self.assertRaises(sarvam.SarvamError):
            sarvam._call("GET", "/x")
        with mock.patch("recovery.sarvam._call", return_value={"choices": [{"message": {"content": "[]"}}]}), \
                self.assertRaises(sarvam.SarvamError):
            sarvam.chat_json("sys", "user", {"type": "object"})
        with self.assertRaises(sarvam.SarvamError):  # never replay the API key to another host
            sarvam._NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://elsewhere.example/")
