"""Evidence pack for one account: everything an inspector or ombudsman asks for, with a hash manifest."""

import csv
import hashlib
import io
import json
import re
import tempfile
import zipfile

from django.utils import timezone

from .models import Agent, ReviewFlag, Transcript
from .review import render_transcript
from .services import log

NUMBER = re.compile(r"[+-]?\d+(\.\d+)?")
CHUNK = 1024 * 1024


def _cell(value):
    """Stop spreadsheet apps running cell text as a formula (CSV injection). Plain numbers like +91… stay as they are."""
    text = str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") and not NUMBER.fullmatch(text) else text


def _csv(rows, header):
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(header)
    writer.writerows([_cell(value) for value in row] for row in rows)
    return buffer.getvalue().encode("utf-8-sig")


def _when(value):
    return timezone.localtime(value).isoformat() if value else ""


def _text_files(account, events, results):
    """Every member of the pack except recordings and the manifest, as {name: bytes}."""
    files = {}
    files["account.json"] = json.dumps({
        "lender": account.lender.name, "loan_id": account.loan_id, "borrower": account.borrower_name,
        "borrower_phone": account.borrower_phone, "guarantor": account.guarantor_name,
        "guarantor_phone": account.guarantor_phone, "dues": str(account.dues), "dpd": account.dpd,
        "status": account.status, "agency": account.agency.name if account.agency else "",
        "legal_hold": account.legal_hold, "grievance_officer": {
            "name": account.lender.grievance_name, "email": account.lender.grievance_email,
            "phone": account.lender.grievance_phone, "address": account.lender.grievance_address},
    }, indent=2).encode()
    files["contact_log.csv"] = _csv(
        [[_when(e.created_at), e.get_kind_display(), e.party, e.number, e.agent.user.get_username() if e.agent else "",
          e.agency.name if e.agency else "", e.reason, e.status, e.duration_seconds or "", e.external_id,
          json.dumps(e.detail, ensure_ascii=False, sort_keys=True) if e.detail else ""] for e in events],
        ["time_ist", "event", "party", "number", "agent", "agency", "reason", "status", "duration_s", "external_id",
         "detail"])
    files["notices.csv"] = _csv(
        [[_when(e.created_at), e.party, e.number, e.reason, e.status, e.detail.get("body", e.detail.get("error", ""))]
         for e in events if e.kind in ("notice", "notice_failed")],
        ["time_ist", "party", "number", "kind", "status", "text_or_error"])
    agent_ids = {e.agent_id for e in events if e.agent_id} | ({account.agent_id} if account.agent_id else set())
    files["agents.csv"] = _csv(
        [[a.user.get_username(), a.agency.name, a.iibf_certificate_no, a.iibf_certificate_expiry or "", a.engaged_on,
          a.antecedents_verified_on or "", a.active]
         for a in Agent.objects.filter(pk__in=agent_ids).select_related("user", "agency")],
        ["agent", "agency", "iibf_certificate", "certificate_expiry", "engaged_on", "antecedents_verified_on", "active"])
    files["access_log.csv"] = _csv(
        [[_when(a.at), a.username, a.get_action_display(), a.ip or "",
          json.dumps(a.detail, ensure_ascii=False, sort_keys=True) if a.detail else ""]
         for a in account.audit_events.order_by("at", "pk")],
        ["time_ist", "user", "action", "ip", "detail"])
    for transcript in Transcript.objects.filter(recording__event__in=results, state="done").select_related("recording"):
        files[f"calls/{transcript.recording.event_id}.txt"] = render_transcript(transcript).encode()
    flags = ReviewFlag.objects.filter(transcript__recording__event__account=account).select_related(
        "reviewed_by", "transcript__recording")
    files["review_flags.csv"] = _csv(
        [[f.transcript.recording.event_id, f.clause, f.severity, f.quote, f.explanation, f.status,
          f.reviewed_by.get_username() if f.reviewed_by else "", _when(f.reviewed_at), f.note] for f in flags],
        ["call_event", "clause", "severity", "quote", "explanation", "decision", "reviewer", "decided_at_ist", "note"])
    return files


def _add_recording(archive, name, recording, when):
    """Stream one recording into the pack uncompressed (MP3 doesn't shrink). Returns its SHA-256, or None if gone."""
    try:
        source = recording.file.open("rb")
    except OSError:
        return None
    info = zipfile.ZipInfo(name, date_time=when.timetuple()[:6])
    info.compress_type = zipfile.ZIP_STORED
    digest = hashlib.sha256()
    with source, archive.open(info, "w") as target:
        for chunk in iter(lambda: source.read(CHUNK), b""):
            digest.update(chunk)
            target.write(chunk)
    return digest.hexdigest()


def build_pack(account, user):
    """Return (file, filename) for a ZIP evidence pack. The export itself is logged on the account."""
    events = list(account.events.select_related("agent__user", "agency", "recording").order_by("created_at", "pk"))
    results = [e for e in events if e.kind == "call_result"]
    files = _text_files(account, events, results)
    hashes = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    recordings = {f"calls/{e.pk}.mp3": getattr(e, "recording", None) for e in results}
    downloaded = {name: rec.sha256 for name, rec in recordings.items() if rec is not None and rec.sha256}
    missing, generated = [], timezone.localtime()
    pack = tempfile.SpooledTemporaryFile(max_size=20 * 1024 * 1024)
    with zipfile.ZipFile(pack, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
        for event, (name, recording) in zip(results, recordings.items()):
            digest = _add_recording(archive, name, recording, generated) if recording and recording.file else None
            if digest:
                hashes[name] = digest
            elif event.status == "completed" and (event.duration_seconds or 0) > 0:
                missing.append(name)  # a connected call must have a recording (para 100P)
        archive.writestr("manifest.json", json.dumps({
            "generated_at_ist": generated.isoformat(), "generated_by": user.get_username(),
            "loan_id": account.loan_id, "files": hashes, "missing_recordings": missing,
            "recording_hashes_at_download": downloaded,
            "hash_mismatches": [name for name, digest in downloaded.items() if hashes.get(name, digest) != digest],
        }, indent=2))
    pack.seek(0)
    log(account, "evidence_export", agency_id=account.agency_id,
        detail={"by": user.get_username(), "files": len(hashes) + 1, "missing_recordings": missing})
    safe_id = re.sub(r"[^A-Za-z0-9._-]", "_", account.loan_id)
    return pack, f"evidence-{safe_id}-{generated:%Y%m%d-%H%M}.zip"
