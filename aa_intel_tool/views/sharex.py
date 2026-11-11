"""Cookie-free text uploads and importable ShareX custom uploader settings."""

# Standard Library
from datetime import timedelta
from math import ceil
from urllib.parse import urlsplit

# Django
from django.conf import settings
from django.core.exceptions import BadRequest, RequestDataTooBig
from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.views.decorators.csrf import csrf_exempt

# Alliance Auth
from allianceauth.services.hooks import get_extension_logger

# AA Intel Tool
from aa_intel_tool.app_settings import AppSettings
from aa_intel_tool.exceptions import ParserError
from aa_intel_tool.helper.urls import reverse_absolute
from aa_intel_tool.models import EsiRequestBudget
from aa_intel_tool.parser.general import parse_intel
from aa_intel_tool.providers.applogger import AppLogger

logger = AppLogger(my_logger=get_extension_logger(name=__name__))
MAX_PASTE_BYTES = 256 * 1024
# Percent encoding can expand each byte to three bytes.
MAX_BODY_BYTES = 3 * MAX_PASTE_BYTES + 1024


def _response(payload, status=200):
    """Keep upload responses and downloaded settings out of shared caches."""
    response = JsonResponse(payload, status=status)
    response["Cache-Control"] = "no-store"
    return response


def _reserve_upload():
    """Share the upload quota across workers, separately from the ESI budget.

    Return zero on admission, otherwise the number of seconds until reset.
    Count parsing attempts as well as successful uploads.
    """
    now = timezone.now()
    with transaction.atomic():
        EsiRequestBudget.objects.get_or_create(
            name="sharex_uploads", defaults={"window_started": now}
        )
        budget = EsiRequestBudget.objects.select_for_update().get(name="sharex_uploads")
        if now >= budget.window_started + timedelta(seconds=60):
            budget.window_started = now
            budget.requests = 0
        if budget.requests >= (AppSettings.INTELTOOL_SHAREX_UPLOADS_PER_MINUTE or 30):
            return max(
                1,
                ceil(
                    (
                        budget.window_started + timedelta(seconds=60) - now
                    ).total_seconds()
                ),
            )
        budget.requests += 1
        budget.save(update_fields=["window_started", "requests"])
    return 0


@csrf_exempt
def upload(request):
    """Accept ShareX's form-encoded paste and return a saved scan URL.

    This opt-in endpoint uses no session privileges. A deployment can require a
    shared bearer token; normal browser form uploads retain CSRF protection.
    Alliance Auth's APPS_WITH_PUBLIC_VIEWS setting still controls anonymous access.
    """
    if not AppSettings.INTELTOOL_ENABLE_SHAREX:
        return _response({"error": "ShareX uploads are disabled."}, status=404)
    if request.method != "POST":
        response = _response({"error": "Use POST to upload a scan."}, status=405)
        response["Allow"] = "POST"
        return response

    token = AppSettings.INTELTOOL_SHAREX_UPLOAD_TOKEN
    if token and not constant_time_compare(
        request.headers.get("Authorization", ""), f"Bearer {token}"
    ):
        response = _response({"error": "A valid upload token is required."}, status=401)
        response["WWW-Authenticate"] = "Bearer"
        return response

    if request.content_type != "application/x-www-form-urlencoded":
        return _response({"error": "Send a form-encoded 'paste' field."}, status=415)
    try:
        if (
            int(request.META.get("CONTENT_LENGTH") or 0) > MAX_BODY_BYTES
            or len(request.body) > MAX_BODY_BYTES
        ):
            return _response(
                {"error": "The scan is too large. Maximum text size is 256 KiB."},
                status=413,
            )
        paste = request.POST.get("paste", "").strip()
    except RequestDataTooBig:
        return _response(
            {"error": "The scan exceeds the server's upload size limit."}, status=413
        )
    except (BadRequest, UnicodeError, ValueError):
        return _response({"error": "The upload could not be read."}, status=400)
    if not paste:
        return _response(
            {"error": "Paste a D-scan, chat list or fleet composition."}, status=400
        )
    if len(paste.encode("utf-8")) > MAX_PASTE_BYTES:
        return _response(
            {"error": "The scan is too large. Maximum text size is 256 KiB."},
            status=413,
        )

    try:
        retry_after = _reserve_upload()
        if retry_after:
            response = _response(
                {"error": "The shared upload allowance was reached. Please try later."},
                status=429,
            )
            response["Retry-After"] = str(retry_after)
            return response
        scan = parse_intel(form_data=paste)
    except ParserError as exc:
        return _response({"error": str(exc.message)}, status=400)
    except Exception:  # pylint: disable=broad-exception-caught
        logger.exception("ShareX scan upload failed.")
        return _response(
            {"error": "The scan could not be processed. Please try later."}, status=500
        )

    return _response(
        {
            "url": reverse_absolute("aa_intel_tool:intel_tool_scan", args=[scan.pk]),
            "scan_type": scan.scan_type,
            "partial": scan.resolution.get("partial", False),
            "resolution": scan.resolution,
        }
    )


def config(request):
    """Download ShareX settings for this Auth installation without disclosing secrets."""
    if not AppSettings.INTELTOOL_ENABLE_SHAREX:
        return _response({"error": "ShareX uploads are disabled."}, status=404)
    if request.method != "GET":
        response = _response(
            {"error": "Use GET to download the ShareX settings."}, status=405
        )
        response["Allow"] = "GET"
        return response
    payload = {
        "Version": "16.1.0",
        "Name": f"{urlsplit(settings.SITE_URL).netloc} Intel",
        "DestinationType": "TextUploader",
        "RequestMethod": "POST",
        "RequestURL": reverse_absolute("aa_intel_tool:sharex_upload"),
        "Body": "FormURLEncoded",
        "Arguments": {"paste": "{input}"},
        "URL": "{json:url}",
        "ErrorMessage": "{json:error}",
    }
    if AppSettings.INTELTOOL_SHAREX_UPLOAD_TOKEN:
        payload["Headers"] = {"Authorization": "Bearer REPLACE_WITH_UPLOAD_TOKEN"}
    response = _response(payload)
    response["Content-Disposition"] = 'attachment; filename="alliance-auth-intel.sxcu"'
    return response
