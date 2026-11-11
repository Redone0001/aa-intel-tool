"""Resolve pilots incrementally, saving only complete character records."""

# Alliance Auth
from allianceauth.eveonline.models import (
    EveAllianceInfo,
    EveCharacter,
    EveCorporationInfo,
)
from allianceauth.services.hooks import get_extension_logger

# AA Intel Tool
from aa_intel_tool.helper.esi_budget import EsiUnavailable, scan_requests
from aa_intel_tool.providers.applogger import AppLogger
from aa_intel_tool.providers.esi import ESIHandler

logger = AppLogger(my_logger=get_extension_logger(name=__name__))


def resolve_characters(names):
    """Return stored and newly resolved characters, even when ESI stops early.

    Each complete character is persisted immediately, so a later failed lookup
    cannot discard earlier results. Unknown affiliations are never stored as
    empty corporation/alliance information.
    """
    names = list(dict.fromkeys(names))
    existing = EveCharacter.objects.filter(character_name__in=names).exclude(
        corporation_id=1000001
    )
    existing_names = set(existing.values_list("character_name", flat=True))
    missing = [name for name in names if name not in existing_names]
    corporations, alliances = {}, {}
    factions = None
    with scan_requests():
        try:
            # Smaller chunks allow completed batches to survive a later failure.
            for start in range(0, len(missing), 100):
                response = ESIHandler.post_universe_ids(missing[start : start + 100])
                if response is None:
                    raise EsiUnavailable("No name lookup response.")
                characters = response.model_dump().get("characters", [])
                if not characters:
                    continue
                id_to_name = {item["id"]: item["name"] for item in characters}
                affiliations = ESIHandler.post_characters_affiliation(list(id_to_name))
                if affiliations is None:
                    raise EsiUnavailable("No affiliation response.")
                for affiliation in affiliations:
                    if affiliation.corporation_id == 1000001:
                        continue
                    defaults, factions = _affiliation_details(
                        affiliation, corporations, alliances, factions
                    )
                    # Update Doomheim entries and tolerate simultaneous scans of a pilot.
                    EveCharacter.objects.update_or_create(
                        character_id=affiliation.character_id,
                        defaults={
                            "character_name": id_to_name[affiliation.character_id],
                            **defaults,
                        },
                    )
        except EsiUnavailable as exc:
            logger.info(f"Pilot resolution stopped with partial results: {exc}")
    return EveCharacter.objects.filter(character_name__in=names).exclude(
        corporation_id=1000001
    )


def _affiliation_details(affiliation, corporations, alliances, factions):
    """Fetch each affiliation once and avoid extra API calls from AA managers."""
    cid = affiliation.corporation_id
    aid = getattr(affiliation, "alliance_id", None)
    fid = getattr(affiliation, "faction_id", None)
    if cid not in corporations:
        corporations[cid] = ESIHandler.get_corporations_corporation_id(cid)
    corp = corporations[cid]
    if aid and aid not in alliances:
        alliances[aid] = ESIHandler.get_alliances_alliance_id(aid)
    alliance = alliances.get(aid)
    if corp is None or (aid and alliance is None):
        raise EsiUnavailable("Incomplete corporation or alliance response.")
    if fid and factions is None:
        response = ESIHandler.get_universe_factions()
        if response is None:
            raise EsiUnavailable("No faction response.")
        factions = {item.faction_id: item.name for item in response}
    # Preserve AA's soft foreign-key records using the data already fetched.
    # Do not call create_alliance/create_corporation: those make additional ESI calls.
    alliance_record = None
    if aid:
        alliance_record, _ = EveAllianceInfo.objects.get_or_create(
            alliance_id=aid,
            defaults={
                "alliance_name": alliance.name,
                "alliance_ticker": alliance.ticker,
            },
        )
    EveCorporationInfo.objects.get_or_create(
        corporation_id=cid,
        defaults={
            "corporation_name": corp.name,
            "corporation_ticker": corp.ticker,
            "alliance": alliance_record,
        },
    )
    return {
        "corporation_id": cid,
        "corporation_name": corp.name,
        "corporation_ticker": corp.ticker,
        "alliance_id": aid,
        "alliance_name": alliance.name if alliance else "",
        "alliance_ticker": alliance.ticker if alliance else "",
        "faction_id": fid,
        "faction_name": (factions or {}).get(fid, ""),
    }, factions
