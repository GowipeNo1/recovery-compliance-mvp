"""Minimal Exotel client: bridged calls, SMS, recording download. Stdlib only."""

import base64
import http.client
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from django.conf import settings

MAX_RECORDING_BYTES = 50 * 1024 * 1024
DOWNLOAD_DEADLINE_SECONDS = 120
NETWORK_ERRORS = (OSError, http.client.HTTPException, ValueError)  # URLError, timeouts and resets are OSErrors


class ExotelError(Exception):
    pass


def _auth_header(lender):
    key = os.environ.get(f"{lender.env_prefix}_KEY")
    token = os.environ.get(f"{lender.env_prefix}_TOKEN")
    if not (key and token and lender.exotel_sid):
        raise ExotelError(f"Exotel credentials missing for lender {lender.code}")
    return "Basic " + base64.b64encode(f"{key}:{token}".encode()).decode()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ExotelError(f"Unexpected redirect from Exotel API to {newurl[:200]}")


_api_opener = urllib.request.build_opener(_NoRedirect)


def _post(lender, path, data):
    if settings.EXOTEL_DRY_RUN:
        return {"Call": {"Sid": f"dry-{uuid.uuid4().hex}"}, "SMSMessage": {"Sid": f"dry-{uuid.uuid4().hex}"}}
    if not lender.exotel_subdomain.endswith(".exotel.com"):
        raise ExotelError("Exotel subdomain must be an exotel.com host")
    url = f"https://{lender.exotel_subdomain}/v1/Accounts/{lender.exotel_sid}/{path}"
    request = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode(), method="POST")
    request.add_header("Authorization", _auth_header(lender))
    try:
        with _api_opener.open(request, timeout=15) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        raise ExotelError(f"HTTP {exc.code}: {exc.read()[:300]!r}") from exc
    except NETWORK_ERRORS as exc:
        raise ExotelError(f"{type(exc).__name__}: {exc}") from exc


def connect_call(lender, *, agent_number, customer_number, custom_field, status_callback):
    """Ring the agent first, then the customer, from the lender's caller ID. Returns Exotel's CallSid."""
    data = {
        "From": agent_number, "To": customer_number, "CallerId": lender.caller_id, "CallType": "trans",
        "Record": "true", "RecordingChannels": "dual", "TimeLimit": 1800, "TimeOut": 30,
        "CustomField": custom_field[:128], "StatusCallback": status_callback,
        # ponytail: array param encoding taken from Exotel's docs; confirm on the first sandbox call.
        "StatusCallbackEvents[0]": "terminal", "StatusCallbackContentType": "application/json",
    }
    if lender.recording_notice_audio_url:
        data |= {"StartPlaybackToNew": "Both", "StartPlaybackValueNew": lender.recording_notice_audio_url}
    response = _post(lender, "Calls/connect.json", data)
    try:
        return response["Call"]["Sid"]
    except (KeyError, TypeError) as exc:
        raise ExotelError(f"Unexpected Exotel response: {str(response)[:300]}") from exc


def send_sms(lender, to, body, dlt_template_id):
    """Send a DLT-registered transactional SMS from the lender's header. Returns Exotel's SMS Sid."""
    data = {"From": lender.sms_sender_id, "To": to, "Body": body, "DltEntityId": lender.dlt_entity_id,
            "DltTemplateId": dlt_template_id, "SmsType": "transactional"}
    response = _post(lender, "Sms/send.json", data)
    try:
        return response["SMSMessage"]["Sid"]
    except (KeyError, TypeError) as exc:
        raise ExotelError(f"Unexpected Exotel response: {str(response)[:300]}") from exc


def _trusted(url):
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or parts.port not in (None, 443):
        return False
    return any(host == h.lstrip(".") or host.endswith("." + h.lstrip(".")) for h in settings.RECORDING_HOSTS)


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    """Follow redirects only to trusted hosts, and drop credentials when the host changes."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _trusted(newurl):
            raise ExotelError(f"Untrusted redirect: {newurl[:200]}")
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urllib.parse.urlsplit(newurl).hostname != urllib.parse.urlsplit(req.full_url).hostname:
            new.remove_header("Authorization")
        return new


_opener = urllib.request.build_opener(_SafeRedirect)


def download(lender, url):
    """Fetch a call recording from a trusted HTTPS host (blocks SSRF via forged callbacks). Returns bytes."""
    if not _trusted(url):
        raise ExotelError(f"Untrusted recording URL: {url[:200]}")
    request = urllib.request.Request(url)
    if (urllib.parse.urlsplit(url).hostname or "").endswith(".exotel.com"):
        request.add_header("Authorization", _auth_header(lender))  # never send Exotel credentials to S3
    deadline = time.monotonic() + DOWNLOAD_DEADLINE_SECONDS
    chunks, size = [], 0
    try:
        with _opener.open(request, timeout=30) as response:
            content_type = response.headers.get_content_type()
            if not (content_type.startswith("audio/") or content_type == "application/octet-stream"):
                raise ExotelError(f"Not an audio file: {content_type}")
            while chunk := response.read(256 * 1024):
                size += len(chunk)
                if size > MAX_RECORDING_BYTES or time.monotonic() > deadline:
                    raise ExotelError("Recording too large or too slow to download")
                chunks.append(chunk)
    except NETWORK_ERRORS as exc:
        raise ExotelError(f"{type(exc).__name__}: {exc}") from exc
    return b"".join(chunks)
