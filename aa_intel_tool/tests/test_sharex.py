"""ShareX uploads use real parsers, public routes and saved result pages."""

# Standard Library
import json
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit

# Third Party
from eve_sde.models import ItemCategory, ItemGroup, ItemType

# Django
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

# Alliance Auth
from allianceauth.eveonline.models import EveCharacter

# AA Intel Tool
from aa_intel_tool.app_settings import AppSettings
from aa_intel_tool.helper.esi_budget import EsiUnavailable
from aa_intel_tool.models import EsiRequestBudget, Scan, ScanData
from aa_intel_tool.providers.esi import ESIHandler
from aa_intel_tool.views import sharex

DSCAN = "587\tMy Rifter\tRifter\t10 km\r\n587\tAnother Rifter\tRifter\t1.0 AU\r\n"


@override_settings(SITE_URL="https://aa.beancursion.org")
class TestShareX(TestCase):
    """Simulate ShareX's exact form-encoded request, without login or CSRF cookies."""

    def setUp(self):
        enabled = patch.object(AppSettings, "INTELTOOL_ENABLE_SHAREX", True)
        enabled.start()
        self.addCleanup(enabled.stop)
        self.client = Client(enforce_csrf_checks=True)
        self.url = reverse("aa_intel_tool:sharex_upload")
        category = ItemCategory.objects.create(id=6, name="Ship")
        group = ItemGroup.objects.create(id=25, name="Frigate", category=category)
        ItemType.objects.create(id=587, name="Rifter", group=group, mass=1000)

    def upload(self, paste=DSCAN, **extra):
        """Send the same body type and field name as the shipped SXCU file."""
        return self.client.post(
            self.url,
            urlencode({"paste": paste}),
            content_type="application/x-www-form-urlencoded",
            **extra,
        )

    def test_real_dscan_is_saved_and_shared_url_renders_without_login(self):
        with patch.object(
            ESIHandler,
            "result",
            side_effect=AssertionError("D-scans must not call ESI"),
        ):
            response = self.upload()
        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual(result["scan_type"], "dscan")
        self.assertFalse(result["partial"])
        scan = Scan.objects.get()
        self.assertEqual(scan.raw_data, DSCAN.strip())
        self.assertEqual(
            result["url"], f"https://aa.beancursion.org/intel/scan/{scan.pk}/"
        )
        self.assertEqual(
            scan.scan_data.get(section=ScanData.Section.SHIPLIST).processed_data[0][
                "count"
            ],
            2,
        )
        self.assertEqual(self.client.get(urlsplit(result["url"]).path).status_code, 200)
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertFalse(EsiRequestBudget.objects.filter(name="scans").exists())

    def test_exact_shipped_sharex_config_can_upload(self):
        path = (
            Path(__file__).resolve().parents[2] / "docs/sharex/aa-beancursion-org.sxcu"
        )
        config = json.loads(path.read_text())
        self.assertEqual(config["Body"], "FormURLEncoded")
        self.assertEqual(config["URL"], "{json:url}")
        self.assertEqual(config["ErrorMessage"], "{json:error}")
        arguments = {
            key: value.replace("{input}", DSCAN)
            for key, value in config["Arguments"].items()
        }
        response = self.client.post(
            urlsplit(config["RequestURL"]).path,
            urlencode(arguments),
            content_type="application/x-www-form-urlencoded",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            response.json()["url"].startswith("https://aa.beancursion.org/intel/scan/")
        )

    def test_config_download_uses_canonical_site_url(self):
        response = self.client.get(
            reverse("aa_intel_tool:sharex_config"), HTTP_HOST="testserver"
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn('.sxcu"', response["Content-Disposition"])
        config = response.json()
        self.assertEqual(
            config["RequestURL"], "https://aa.beancursion.org/intel/sharex/upload/"
        )
        self.assertEqual(config["Arguments"], {"paste": "{input}"})
        self.assertNotIn("Headers", config)

    def test_index_offers_config_download(self):
        response = self.client.get(reverse("aa_intel_tool:intel_tool_index"))
        self.assertContains(response, "Download ShareX configuration")
        self.assertContains(response, reverse("aa_intel_tool:sharex_config"))

    @patch.object(AppSettings, "INTELTOOL_ENABLE_SHAREX", False)
    def test_disabled_upload_and_config_are_unavailable(self):
        self.assertEqual(self.upload().status_code, 404)
        self.assertEqual(
            self.client.get(reverse("aa_intel_tool:sharex_config")).status_code, 404
        )
        self.assertFalse(Scan.objects.exists())
        self.assertFalse(EsiRequestBudget.objects.exists())
        response = self.client.get(reverse("aa_intel_tool:intel_tool_index"))
        self.assertNotContains(response, "Download ShareX configuration")

    def test_upload_only_accepts_post(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 405)
        self.assertEqual(response["Allow"], "POST")
        self.assertIn("error", response.json())

    def test_config_only_accepts_get(self):
        response = self.client.post(reverse("aa_intel_tool:sharex_config"))
        # Only the upload view is CSRF-exempt; unsafe methods on config stay protected.
        self.assertEqual(response.status_code, 403)
        response = Client().post(reverse("aa_intel_tool:sharex_config"))
        self.assertEqual(response.status_code, 405)
        self.assertEqual(response["Allow"], "GET")

    def test_browser_form_still_requires_csrf(self):
        response = self.client.post(
            reverse("aa_intel_tool:intel_tool_index"), {"eve_intel": DSCAN}
        )
        self.assertEqual(response.status_code, 403)

    def test_empty_paste_is_json_error_without_creating_scan(self):
        response = self.upload(" \r\n")
        self.assertEqual(response.status_code, 400)
        self.assertIn("error", response.json())
        self.assertFalse(Scan.objects.exists())

    def test_missing_paste_is_json_error(self):
        response = self.client.post(
            self.url, "other=value", content_type="application/x-www-form-urlencoded"
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("error", response.json())

    def test_malformed_scan_returns_json_error(self):
        response = self.upload("not\ta\tsupported\tinput")
        self.assertEqual(response.status_code, 400)
        self.assertIn("error", response.json())
        self.assertFalse(Scan.objects.exists())

    @patch(
        "aa_intel_tool.parser.module.dscan.AppSettings.INTELTOOL_ENABLE_MODULE_DSCAN",
        False,
    )
    def test_disabled_scan_module_returns_readable_error(self):
        response = self.upload()
        self.assertEqual(response.status_code, 400)
        self.assertIn("disabled", response.json()["error"])

    def test_json_upload_has_readable_unsupported_media_error(self):
        response = self.client.post(
            self.url, json.dumps({"paste": DSCAN}), content_type="application/json"
        )
        self.assertEqual(response.status_code, 415)
        self.assertIn("error", response.json())

    @patch.object(sharex, "MAX_PASTE_BYTES", 10)
    def test_oversized_text_is_rejected_before_parser(self):
        with patch.object(sharex, "parse_intel") as parser:
            response = self.upload("x" * 11)
            self.assertEqual(response.status_code, 413)
            parser.assert_not_called()
        self.assertFalse(EsiRequestBudget.objects.exists())

    def test_oversized_encoded_body_is_rejected_before_reading(self):
        response = self.upload(CONTENT_LENGTH=str(sharex.MAX_BODY_BYTES + 1))
        self.assertEqual(response.status_code, 413)
        self.assertFalse(Scan.objects.exists())

    @override_settings(DATA_UPLOAD_MAX_MEMORY_SIZE=10)
    def test_django_size_limit_is_also_a_json_error(self):
        response = self.upload()
        self.assertEqual(response.status_code, 413)
        self.assertIn("error", response.json())

    @patch.object(AppSettings, "INTELTOOL_SHAREX_UPLOADS_PER_MINUTE", 1)
    def test_upload_quota_is_shared_and_recovers_after_window(self):
        self.assertEqual(self.upload().status_code, 200)
        response = Client(enforce_csrf_checks=True).post(
            self.url,
            urlencode({"paste": DSCAN}),
            content_type="application/x-www-form-urlencoded",
        )
        self.assertEqual(response.status_code, 429)
        self.assertGreater(int(response["Retry-After"]), 0)
        self.assertEqual(Scan.objects.count(), 1)
        EsiRequestBudget.objects.filter(name="sharex_uploads").update(
            window_started=timezone.now() - timedelta(seconds=61)
        )
        self.assertEqual(self.upload().status_code, 200)
        self.assertEqual(Scan.objects.count(), 2)

    @patch.object(AppSettings, "INTELTOOL_SHAREX_UPLOADS_PER_MINUTE", 1)
    def test_invalid_scan_also_consumes_upload_allowance(self):
        self.assertEqual(self.upload("invalid\tinput").status_code, 400)
        self.assertEqual(self.upload().status_code, 429)

    @patch.object(AppSettings, "INTELTOOL_SHAREX_UPLOAD_TOKEN", "test-upload-token")
    def test_optional_upload_token_is_required_and_accepted(self):
        self.assertEqual(self.upload().status_code, 401)
        self.assertEqual(
            self.upload(HTTP_AUTHORIZATION="Bearer wrong").status_code, 401
        )
        self.assertFalse(EsiRequestBudget.objects.exists())
        self.assertEqual(
            self.upload(HTTP_AUTHORIZATION="Bearer test-upload-token").status_code, 200
        )

    @patch.object(AppSettings, "INTELTOOL_SHAREX_UPLOAD_TOKEN", "test-upload-token")
    def test_download_never_discloses_configured_token(self):
        response = self.client.get(reverse("aa_intel_tool:sharex_config"))
        self.assertNotIn("test-upload-token", response.content.decode())
        self.assertEqual(
            response.json()["Headers"]["Authorization"],
            "Bearer REPLACE_WITH_UPLOAD_TOKEN",
        )

    @patch.object(AppSettings, "INTELTOOL_ENABLE_MODULE_CHATSCAN", True)
    def test_partial_chat_returns_a_working_saved_url(self):
        EveCharacter.objects.create(
            character_id=123,
            character_name="Cached Pilot",
            corporation_id=100,
            corporation_name="Corp",
            corporation_ticker="C",
        )
        with patch.object(
            ESIHandler, "post_universe_ids", side_effect=EsiUnavailable("paused")
        ):
            response = self.upload("Cached Pilot\r\nUnknown Pilot")
        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertTrue(result["partial"])
        self.assertEqual(result["resolution"]["resolved"], 1)
        self.assertEqual(result["resolution"]["unresolved"], ["Unknown Pilot"])
        self.assertContains(
            self.client.get(urlsplit(result["url"]).path), "Resolved 1 of 2 pilots"
        )

    @patch.object(AppSettings, "INTELTOOL_ENABLE_MODULE_CHATSCAN", True)
    @patch.object(AppSettings, "INTELTOOL_CHATSCAN_MAX_PILOTS", 1)
    def test_pilot_cap_is_enforced_for_uploads(self):
        with patch.object(ESIHandler, "post_universe_ids") as lookup:
            response = self.upload("Pilot One\nPilot Two")
            self.assertEqual(response.status_code, 400)
            self.assertIn("limit", response.json()["error"])
            lookup.assert_not_called()

    def test_unexpected_error_does_not_disclose_details(self):
        with (
            patch.object(
                sharex, "parse_intel", side_effect=RuntimeError("private detail")
            ),
            patch.object(sharex.logger, "exception"),
        ):
            response = self.upload()
        self.assertEqual(response.status_code, 500)
        self.assertIn("error", response.json())
        self.assertNotIn("private detail", response.content.decode())
