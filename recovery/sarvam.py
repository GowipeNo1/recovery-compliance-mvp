"""Minimal Sarvam client (India-hosted): batch speech-to-text jobs and JSON chat completions. Stdlib only."""

import http.client
import json
import math
import urllib.error
import urllib.request

from django.conf import settings

BASE_URL = "https://api.sarvam.ai"
STILL_RUNNING = None
NETWORK_ERRORS = (OSError, http.client.HTTPException, ValueError)


class SarvamError(Exception):
    pass


class JobFailed(SarvamError):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise SarvamError(f"Unexpected redirect to {newurl[:200]}")  # never replay the API key elsewhere


_opener = urllib.request.build_opener(_NoRedirect)


def _open(request, timeout=60):
    try:
        with _opener.open(request, timeout=timeout) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        raise SarvamError(f"HTTP {exc.code}: {exc.read()[:300]!r}") from exc
    except NETWORK_ERRORS as exc:
        raise SarvamError(f"{type(exc).__name__}: {exc}") from exc


def _call(method, path, body=None):
    if not settings.SARVAM_API_KEY:
        raise SarvamError("SARVAM_API_KEY is not set")
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(BASE_URL + path, data=data, method=method)
    request.add_header("api-subscription-key", settings.SARVAM_API_KEY)
    request.add_header("Content-Type", "application/json")
    try:
        result = json.loads(_open(request) or b"{}")
    except ValueError as exc:
        raise SarvamError(f"Bad JSON from Sarvam: {exc}") from exc
    if not isinstance(result, dict):
        raise SarvamError("Expected a JSON object from Sarvam")
    return result


def _put_blob(url, data):
    """Upload to the presigned Azure URL Sarvam returns (no Sarvam credentials sent)."""
    if not url.startswith("https://"):
        raise SarvamError("Upload URL must be https")
    request = urllib.request.Request(url, data=data, method="PUT")
    request.add_header("x-ms-blob-type", "BlockBlob")
    request.add_header("Content-Type", "audio/mpeg")
    _open(request, timeout=120)


def _get_json(url):
    if not url.startswith("https://"):
        raise SarvamError("Download URL must be https")
    try:
        result = json.loads(_open(urllib.request.Request(url)))
    except ValueError as exc:
        raise SarvamError(f"Bad transcript JSON: {exc}") from exc
    if not isinstance(result, dict):
        raise SarvamError("Expected a JSON object for the transcript")
    return result


def submit_transcription(audio, filename):
    """Start a diarized batch job for one recording. Returns the job id."""
    params = {"model": settings.SARVAM_STT_MODEL, "mode": settings.SARVAM_STT_MODE, "language_code": "unknown",
              "with_diarization": True, "num_speakers": 2}
    try:
        job_id = _call("POST", "/speech-to-text/job/v1", {"job_parameters": params})["job_id"]
        links = _call("POST", "/speech-to-text/job/v1/upload-files", {"job_id": job_id, "files": [filename]})
        upload_url = links["upload_urls"][filename]["file_url"]
    except (KeyError, TypeError) as exc:
        raise SarvamError(f"Unexpected Sarvam response: {exc}") from exc
    _put_blob(upload_url, audio)
    _call("POST", f"/speech-to-text/job/v1/{job_id}/start", {})
    return job_id


def transcription_result(job_id):
    """Return {"text", "segments", "language"} when the job is done, None while it runs. Raises on failure."""
    status = _call("GET", f"/speech-to-text/job/v1/{job_id}/status")
    state = status.get("job_state")
    if state in ("Failed", "Cancelled"):
        raise JobFailed(f"job {state}")
    if state not in ("Completed", "PartiallyCompleted"):
        return STILL_RUNNING
    files = [out.get("file_name") for detail in status.get("job_details") or [] for out in detail.get("outputs") or []]
    files = [f for f in files if f]
    if not files:
        raise JobFailed("job finished without an output file")
    try:
        links = _call("POST", "/speech-to-text/job/v1/download-files", {"job_id": job_id, "files": files[:1]})
        output = _get_json(links["download_urls"][files[0]]["file_url"])
    except (KeyError, TypeError) as exc:
        raise SarvamError(f"Unexpected Sarvam response: {exc}") from exc
    try:
        return parse_output(output)
    except (AttributeError, TypeError) as exc:  # a finished job's output won't change, so don't poll it again
        raise JobFailed(f"Unreadable transcript: {exc}") from exc


def _text(value):
    """Text the database will store: lone surrogates replaced, NULs removed."""
    return ("" if value is None else str(value)).encode("utf-8", "replace").decode("utf-8").replace("\x00", "")


def _seconds(value):
    return value if isinstance(value, (int, float)) and math.isfinite(value) else None


def parse_output(output):
    entries = (output.get("diarized_transcript") or {}).get("entries") or []
    segments = [{"speaker": _text(e.get("speaker_id")), "start": _seconds(e.get("start_time_seconds")),
                 "end": _seconds(e.get("end_time_seconds")), "text": _text(e.get("transcript"))} for e in entries]
    text = _text(output.get("transcript")) or " ".join(s["text"] for s in segments)
    return {"text": text, "segments": segments or [{"speaker": "", "start": None, "end": None, "text": text}],
            "language": _text(output.get("language_code"))}


def chat_json(system, user, schema):
    """Ask the chat model for JSON matching `schema` (structured outputs). Returns the parsed object."""
    body = {"model": settings.SARVAM_LLM_MODEL, "temperature": 0,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "response_format": {"type": "json_schema",
                                "json_schema": {"name": "findings", "schema": schema, "strict": True}}}
    response = _call("POST", "/v1/chat/completions", body)
    try:
        result = json.loads(response["choices"][0]["message"]["content"])
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise SarvamError(f"Unexpected chat response: {str(response)[:300]}") from exc
    if not isinstance(result, dict):
        raise SarvamError("Expected a JSON object from the chat model")
    return result
