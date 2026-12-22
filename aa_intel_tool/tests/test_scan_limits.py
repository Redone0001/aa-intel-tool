"""Regression tests for bounded ESI work and durable partial scan results."""

# Standard Library
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, PropertyMock, patch

# Third Party
from httpx2 import HTTPStatusError, Request, Response

# Django
from django.template.loader import render_to_string
from django.test import TestCase
from django.utils import timezone

# Alliance Auth
from allianceauth.eveonline.models import EveCharacter
from esi.exceptions import ESIErrorLimitException, HTTPClientError, HTTPServerError

# AA Intel Tool
from aa_intel_tool.app_settings import AppSettings
from aa_intel_tool.exceptions import ParserError
from aa_intel_tool.helper.character_resolver import resolve_characters
from aa_intel_tool.helper.esi_budget import (
    EsiUnavailable,
    in_scan,
    pause_requests,
    reserve_request,
    scan_requests,
)
from aa_intel_tool.models import EsiRequestBudget, Scan, ScanData
from aa_intel_tool.parser.module import chatlist, fleetcomp
from aa_intel_tool.providers.esi import ESIHandler


def character(name="Cached", character_id=123):
    """A usable local pilot, needing no ESI access."""
    return EveCharacter.objects.create(
        character_id=character_id,
        character_name=name,
        corporation_id=100,
        corporation_name="Corp",
        corporation_ticker="C",
    )


class TestEsiBudget(TestCase):
    """All workers and scans consume the same database-backed allowance."""

    @patch.object(AppSettings, "INTELTOOL_ESI_REQUESTS_PER_SCAN", 2)
    def test_per_scan_budget_blocks_before_next_operation(self):
        operation = MagicMock()
        with scan_requests():
            ESIHandler.result(operation)
            ESIHandler.result(operation)
            with self.assertRaises(EsiUnavailable):
                ESIHandler.result(operation)
        self.assertEqual(operation.result.call_count, 2)
        self.assertEqual(EsiRequestBudget.objects.get().requests, 2)
        self.assertFalse(in_scan())

    @patch.object(AppSettings, "INTELTOOL_ESI_REQUESTS_PER_MINUTE", 2)
    def test_global_budget_is_shared_by_separate_scans(self):
        for _ in range(2):
            with scan_requests():
                reserve_request()
        with scan_requests(), self.assertRaises(EsiUnavailable):
            reserve_request()
        self.assertEqual(EsiRequestBudget.objects.get().requests, 2)

    @patch.object(AppSettings, "INTELTOOL_ESI_REQUESTS_PER_MINUTE", 1)
    def test_allowance_resets_after_window(self):
        with scan_requests():
            reserve_request()
        EsiRequestBudget.objects.update(
            window_started=timezone.now() - timedelta(seconds=61)
        )
        with scan_requests():
            reserve_request()
        self.assertEqual(EsiRequestBudget.objects.get().requests, 1)

    def test_pause_is_shared_and_does_not_shorten_existing_pause(self):
        pause_requests(900)
        until = EsiRequestBudget.objects.get().blocked_until
        pause_requests(60)
        self.assertEqual(EsiRequestBudget.objects.get().blocked_until, until)
        with scan_requests(), self.assertRaises(EsiUnavailable):
            reserve_request()
        EsiRequestBudget.objects.update(
            blocked_until=timezone.now() - timedelta(seconds=1)
        )
        with scan_requests():
            reserve_request()

    def test_rate_limit_stops_without_retry_and_respects_reset(self):
        operation = MagicMock()
        operation.result.side_effect = ESIErrorLimitException(reset=900)
        before = timezone.now()
        with scan_requests(), self.assertRaises(EsiUnavailable):
            ESIHandler.result(operation)
        operation.result.assert_called_once()
        self.assertGreaterEqual(
            EsiRequestBudget.objects.get().blocked_until,
            before + timedelta(seconds=900),
        )
        with scan_requests(), self.assertRaises(EsiUnavailable):
            ESIHandler.result(operation)
        operation.result.assert_called_once()

    def test_http_429_respects_retry_after_header(self):
        operation = MagicMock()
        operation.result.side_effect = HTTPClientError(
            status_code=429, headers={"Retry-After": "300"}, data=None
        )
        before = timezone.now()
        with scan_requests(), self.assertRaises(EsiUnavailable):
            ESIHandler.result(operation)
        self.assertGreaterEqual(
            EsiRequestBudget.objects.get().blocked_until,
            before + timedelta(seconds=300),
        )

    def test_server_failure_pauses_other_scans(self):
        operation = MagicMock()
        operation.result.side_effect = HTTPServerError(
            status_code=503, headers={}, data=None
        )
        with scan_requests(), self.assertRaises(EsiUnavailable):
            ESIHandler.result(operation)
        self.assertIsNotNone(EsiRequestBudget.objects.get().blocked_until)


class TestPartialResolution(TestCase):
    """Failed later lookups must preserve earlier complete pilots."""

    @patch("esi.openapi_clients.ESIClientProvider.client", new_callable=PropertyMock)
    def test_schema_outage_keeps_cached_pilots_and_pauses_client_loading(self, client):
        pilot = character()
        request = Request("GET", "https://esi.evetech.net/meta/openapi.json")
        client.side_effect = HTTPStatusError(
            "Maintenance",
            request=request,
            response=Response(503, request=request, headers={"Retry-After": "120"}),
        )
        before = timezone.now()
        for _ in range(2):
            self.assertEqual(list(resolve_characters(["Cached", "Unknown"])), [pilot])
        client.assert_called_once()
        budget = EsiRequestBudget.objects.get(name="scans")
        self.assertEqual(budget.requests, 1)
        self.assertGreaterEqual(budget.blocked_until, before + timedelta(seconds=120))

    def test_cached_scan_requires_no_esi_budget(self):
        pilot = character()
        with patch.object(ESIHandler, "post_universe_ids") as lookup:
            self.assertEqual(list(resolve_characters([pilot.character_name])), [pilot])
            lookup.assert_not_called()
        self.assertFalse(EsiRequestBudget.objects.exists())

    def test_preserves_cached_characters_on_failed_lookup(self):
        pilot = character()
        with patch.object(
            ESIHandler, "post_universe_ids", side_effect=EsiUnavailable("paused")
        ) as lookup:
            self.assertEqual(
                list(resolve_characters([pilot.character_name, "Unknown"])), [pilot]
            )
            lookup.assert_called_once_with(["Unknown"])

    def test_preserves_first_pilot_when_second_corporation_fails(self):
        response = SimpleNamespace(
            model_dump=lambda: {
                "characters": [{"id": 1, "name": "Alice"}, {"id": 2, "name": "Bob"}]
            }
        )
        affiliations = [
            SimpleNamespace(character_id=1, corporation_id=100),
            SimpleNamespace(character_id=2, corporation_id=200),
        ]
        with (
            patch.object(ESIHandler, "post_universe_ids", return_value=response),
            patch.object(
                ESIHandler, "post_characters_affiliation", return_value=affiliations
            ),
            patch.object(
                ESIHandler,
                "get_corporations_corporation_id",
                side_effect=[
                    SimpleNamespace(name="Corp", ticker="C"),
                    EsiUnavailable("limit"),
                ],
            ) as corps,
        ):
            self.assertEqual(
                list(
                    resolve_characters(["Alice", "Bob"]).values_list(
                        "character_name", flat=True
                    )
                ),
                ["Alice"],
            )
            self.assertEqual(corps.call_count, 2)
        self.assertFalse(EveCharacter.objects.filter(character_name="Bob").exists())

    def test_same_corporation_and_alliance_are_fetched_once(self):
        response = SimpleNamespace(
            model_dump=lambda: {
                "characters": [{"id": 1, "name": "Alice"}, {"id": 2, "name": "Bob"}]
            }
        )
        affiliations = [
            SimpleNamespace(character_id=i, corporation_id=100, alliance_id=200)
            for i in (1, 2)
        ]
        with (
            patch.object(ESIHandler, "post_universe_ids", return_value=response),
            patch.object(
                ESIHandler, "post_characters_affiliation", return_value=affiliations
            ),
            patch.object(
                ESIHandler,
                "get_corporations_corporation_id",
                return_value=SimpleNamespace(name="Corp", ticker="C"),
            ) as corps,
            patch.object(
                ESIHandler,
                "get_alliances_alliance_id",
                return_value=SimpleNamespace(name="Alliance", ticker="A"),
            ) as alliances,
        ):
            self.assertEqual(resolve_characters(["Alice", "Bob"]).count(), 2)
            corps.assert_called_once_with(100)
            alliances.assert_called_once_with(200)

    @patch.object(AppSettings, "INTELTOOL_ENABLE_MODULE_CHATSCAN", True)
    @patch("aa_intel_tool.providers.esi.esi")
    def test_fleet_and_participation_keep_external_eve_ids(self, provider):
        """AA 5 has separate database keys. AA 6 uses the EVE IDs as keys."""
        client = provider.client
        names = client.Universe.PostUniverseIds.return_value
        affiliations = client.Character.PostCharactersAffiliation.return_value
        corp = client.Corporation.GetCorporationsCorporationId.return_value
        alliance = client.Alliance.GetAlliancesAllianceId.return_value
        factions = client.Universe.GetUniverseFactions.return_value
        names.result.return_value.model_dump.return_value = {
            "characters": [{"id": 90000123, "name": "Alice"}]
        }
        affiliations.result.return_value = [
            SimpleNamespace(
                character_id=90000123,
                corporation_id=98000123,
                alliance_id=99000123,
                faction_id=500001,
            )
        ]
        corp.result.return_value = SimpleNamespace(name="Corp", ticker="C")
        alliance.result.return_value = SimpleNamespace(name="Alliance", ticker="A")
        factions.result.return_value = [
            SimpleNamespace(faction_id=500001, name="Caldari State")
        ]

        scan = fleetcomp.parse(["Alice\tJita\tRifter\tFrigate\tMember\t0\tSquad"])
        client.Character.PostCharactersAffiliation.assert_called_once_with(
            body=[90000123]
        )
        self.assertEqual(EsiRequestBudget.objects.get(name="scans").requests, 5)
        pilot = EveCharacter.objects.get(character_id=90000123)
        self.assertEqual(pilot.corporation.alliance_id, pilot.alliance.pk)
        self.assertEqual(
            (pilot.faction_id, pilot.faction_name), (500001, "Caldari State")
        )

        fleet = scan.scan_data.get(section=ScanData.Section.FLEETCOMPOSITION)
        participation = scan.scan_data.get(section=ScanData.Section.PILOTLIST)
        self.assertEqual(fleet.processed_data[0]["id"], 90000123)
        row = participation.processed_data[0]
        self.assertEqual(row["id"], 90000123)
        self.assertEqual(row["corporation"]["id"], 98000123)
        self.assertEqual(row["alliance"]["id"], 99000123)

    def test_stops_after_failed_batch_without_splitting_or_processing_later_batches(
        self,
    ):
        names = [f"Pilot {i}" for i in range(250)]
        with patch.object(
            ESIHandler, "post_universe_ids", side_effect=EsiUnavailable("limited")
        ) as lookup:
            self.assertEqual(resolve_characters(names).count(), 0)
            lookup.assert_called_once_with(names[:100])

    def test_doomheim_entries_can_be_resolved_without_duplicate_character(self):
        EveCharacter.objects.create(
            character_id=1, character_name="Alice", corporation_id=1000001
        )
        response = SimpleNamespace(
            model_dump=lambda: {"characters": [{"id": 1, "name": "Alice"}]}
        )
        with (
            patch.object(ESIHandler, "post_universe_ids", return_value=response),
            patch.object(
                ESIHandler,
                "post_characters_affiliation",
                return_value=[SimpleNamespace(character_id=1, corporation_id=100)],
            ),
            patch.object(
                ESIHandler,
                "get_corporations_corporation_id",
                return_value=SimpleNamespace(name="Corp", ticker="C"),
            ),
        ):
            self.assertEqual(resolve_characters(["Alice"]).count(), 1)
        self.assertEqual(EveCharacter.objects.filter(character_id=1).count(), 1)

    @patch.object(AppSettings, "INTELTOOL_ENABLE_MODULE_CHATSCAN", True)
    def test_partial_counts_and_names_survive_reload(self):
        character()
        with patch.object(
            ESIHandler, "post_universe_ids", side_effect=EsiUnavailable("paused")
        ):
            scan = chatlist.parse(["Cached", "Unknown", "Unknown"])
        scan.refresh_from_db()
        self.assertEqual(
            scan.resolution,
            {"total": 2, "resolved": 1, "unresolved": ["Unknown"], "partial": True},
        )
        self.assertEqual(
            len(scan.scan_data.get(section=ScanData.Section.PILOTLIST).processed_data),
            1,
        )
        html = render_to_string(
            "aa_intel_tool/partials/scan/resolution.html", {"scan": scan}
        )
        self.assertIn("Resolved 1 of 2 pilots", html)
        self.assertIn("Unknown", html)

    def test_partial_notice_escapes_unresolved_names(self):
        scan = Scan(
            resolution={
                "total": 1,
                "resolved": 0,
                "unresolved": ["<script>alert(1)</script>"],
                "partial": True,
            }
        )
        html = render_to_string(
            "aa_intel_tool/partials/scan/resolution.html", {"scan": scan}
        )
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)

    @patch.object(AppSettings, "INTELTOOL_ENABLE_MODULE_CHATSCAN", True)
    def test_complete_scan_has_no_partial_notice(self):
        character()
        scan = chatlist.parse(["Cached"])
        self.assertFalse(scan.resolution["partial"])
        html = render_to_string(
            "aa_intel_tool/partials/scan/resolution.html", {"scan": scan}
        )
        self.assertNotIn("Partial pilot results", html)

    @patch.object(AppSettings, "INTELTOOL_ENABLE_MODULE_CHATSCAN", True)
    @patch.object(AppSettings, "INTELTOOL_CHATSCAN_MAX_PILOTS", 1)
    def test_legacy_ignore_limit_cannot_bypass_cap(self):
        with self.assertRaises(ParserError):
            chatlist.parse(["A", "B"], ignore_limit=True)

    @patch.object(AppSettings, "INTELTOOL_CHATSCAN_MAX_PILOTS", 1)
    def test_fleet_lookup_also_enforces_cap(self):
        with patch.object(ESIHandler, "post_universe_ids") as lookup:
            with self.assertRaises(ParserError):
                fleetcomp.get_fleet_composition(
                    {"A": {"ship": "Rifter"}, "B": {"ship": "Rifter"}},
                    {"class": {}, "type": {}},
                )
            lookup.assert_not_called()

    @patch.object(AppSettings, "INTELTOOL_ENABLE_MODULE_CHATSCAN", True)
    def test_fleet_participation_does_not_start_second_lookup(self):
        with (
            patch(
                "aa_intel_tool.parser.module.fleetcomp.get_fleet_composition",
                return_value={"pilots": [], "classes": [], "types": []},
            ),
            patch("aa_intel_tool.parser.module.chatlist._get_character_info") as lookup,
        ):
            fleetcomp.handle_fleet_composition_and_participation(
                {"Unknown": {"ship": "Rifter"}}, {}
            )
            lookup.assert_not_called()


class TestResolverBudgetIntegration(TestCase):
    """A real reservation failure leaves a usable, persistable result."""

    @patch.object(AppSettings, "INTELTOOL_ESI_REQUESTS_PER_SCAN", 3)
    def test_allowance_exhaustion_keeps_completed_pilot(self):
        names_response = SimpleNamespace(
            model_dump=lambda: {
                "characters": [{"id": 1, "name": "Alice"}, {"id": 2, "name": "Bob"}]
            }
        )
        affiliations = [
            SimpleNamespace(character_id=1, corporation_id=100),
            SimpleNamespace(character_id=2, corporation_id=200),
        ]
        operations = []

        def operation_result(response):
            operation = MagicMock()
            operation.result.return_value = response
            operations.append(operation)
            return ESIHandler.result(operation)

        with (
            patch.object(
                ESIHandler,
                "post_universe_ids",
                side_effect=lambda names: operation_result(names_response),
            ),
            patch.object(
                ESIHandler,
                "post_characters_affiliation",
                side_effect=lambda ids: operation_result(affiliations),
            ),
            patch.object(
                ESIHandler,
                "get_corporations_corporation_id",
                side_effect=lambda cid: operation_result(
                    SimpleNamespace(name="Corp", ticker="C")
                ),
            ),
        ):
            result = resolve_characters(["Alice", "Bob"])
        self.assertEqual(
            list(result.values_list("character_name", flat=True)), ["Alice"]
        )
        self.assertEqual(EsiRequestBudget.objects.get().requests, 3)
        self.assertEqual([op.result.call_count for op in operations], [1, 1, 1, 0])

    def test_cooldown_honors_lowercase_http_date_retry_after(self):
        # Standard Library
        from email.utils import format_datetime

        retry_time = timezone.now().replace(microsecond=0) + timedelta(minutes=10)
        operation = MagicMock()
        operation.result.side_effect = HTTPClientError(
            status_code=429,
            headers={"retry-after": format_datetime(retry_time, usegmt=True)},
            data=None,
        )
        with scan_requests(), self.assertRaises(EsiUnavailable):
            ESIHandler.result(operation)
        self.assertAlmostEqual(
            (EsiRequestBudget.objects.get().blocked_until - retry_time).total_seconds(),
            0,
            delta=1,
        )

    @patch.object(AppSettings, "INTELTOOL_ESI_REQUESTS_PER_SCAN", 1)
    def test_nested_lookup_cannot_reset_scan_allowance(self):
        with scan_requests():
            reserve_request()
            with scan_requests(), self.assertRaises(EsiUnavailable):
                reserve_request()


class TestPartialResultPages(TestCase):
    """Saved partial results are visible through the normal page and JSON routes."""

    @patch.object(AppSettings, "INTELTOOL_ENABLE_MODULE_CHATSCAN", True)
    def test_partial_chat_page_and_pilot_data(self):
        # Django
        from django.urls import reverse

        character()
        with patch.object(
            ESIHandler, "post_universe_ids", side_effect=EsiUnavailable("paused")
        ):
            scan = chatlist.parse(["Cached", "Unknown"])
        page = self.client.get(reverse("aa_intel_tool:intel_tool_scan", args=[scan.pk]))
        self.assertContains(page, "Partial pilot results")
        self.assertContains(page, "Resolved 1 of 2 pilots")
        self.assertContains(page, "Unknown")
        data = self.client.get(
            reverse(
                "aa_intel_tool:ajax_get_scan_data",
                args=[scan.pk, ScanData.Section.PILOTLIST],
            )
        )
        self.assertEqual([item["name"] for item in data.json()], ["Cached"])

    @patch.object(AppSettings, "INTELTOOL_ENABLE_MODULE_CHATSCAN", True)
    def test_fleet_preserves_unknown_pilot_and_complete_ship_totals(self):
        # Django
        from django.urls import reverse

        character()
        item = SimpleNamespace(
            pk=587, name="Rifter", group__pk=25, group__name="Frigate", mass=1000
        )
        with (
            patch(
                "aa_intel_tool.parser.module.fleetcomp.ItemType.objects.filter"
            ) as ships,
            patch.object(
                ESIHandler, "post_universe_ids", side_effect=EsiUnavailable("paused")
            ) as lookup,
        ):
            ships.return_value.values_list.return_value = [item]
            scan = fleetcomp.parse(
                [
                    "Cached\tJita\tRifter\tFrigate\tMember\t0\tSquad",
                    "Unknown\tJita\tRifter\tFrigate\tMember\t0\tSquad",
                ]
            )
            lookup.assert_called_once()
        scan.refresh_from_db()
        self.assertEqual(
            scan.resolution,
            {"total": 2, "resolved": 1, "unresolved": ["Unknown"], "partial": True},
        )
        pilots = scan.scan_data.get(
            section=ScanData.Section.FLEETCOMPOSITION
        ).processed_data
        self.assertEqual(len(pilots), 2)
        unknown = next(item for item in pilots if item["name"] == "Unknown")
        self.assertIsNone(unknown["id"])
        self.assertEqual(unknown["ship_id"], 587)
        ship_classes = scan.scan_data.get(
            section=ScanData.Section.SHIPLIST
        ).processed_data
        self.assertEqual(ship_classes[0]["count"], 2)
        page = self.client.get(reverse("aa_intel_tool:intel_tool_scan", args=[scan.pk]))
        self.assertContains(page, "Partial pilot results")
        self.assertContains(
            page, "Fleet pilot and ship totals still cover the submitted fleet."
        )
