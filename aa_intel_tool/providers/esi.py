"""
Providers for the AA Intel Tool app.
"""

# Standard Library
from collections.abc import Callable
from datetime import timezone as datetime_timezone
from email.utils import parsedate_to_datetime
from typing import Any

# Third Party
from aiopenapi3 import ContentTypeError, RequestError
from httpx2 import HTTPError, Response

# Django
from django.utils import timezone

# Alliance Auth
from allianceauth.services.hooks import get_extension_logger
from esi.exceptions import (
    ESIBucketLimitException,
    ESIErrorLimitException,
    HTTPClientError,
    HTTPNotModified,
    HTTPServerError,
)
from esi.openapi_clients import ESIClientProvider, EsiOperation

# AA Intel Tool
from aa_intel_tool import (
    __app_name_verbose__,
    __esi_compatibility_date__,
    __github_url__,
    __version__,
)
from aa_intel_tool.helper.esi_budget import (
    EsiUnavailable,
    in_scan,
    pause_requests,
    reserve_request,
)
from aa_intel_tool.providers.applogger import AppLogger

logger = AppLogger(my_logger=get_extension_logger(name=__name__))

# ESI client
esi = ESIClientProvider(
    # ESI compatibility date, see https://esi.evetech.net/meta/compatibility-dates
    compatibility_date=__esi_compatibility_date__,
    # User agent for the ESI client
    ua_appname=__app_name_verbose__,
    ua_version=__version__,
    ua_url=__github_url__,
    operations=[
        "GetAlliancesAllianceId",
        "GetCorporationsCorporationId",
        "GetUniverseFactions",
        "PostCharactersAffiliation",
        "PostUniverseIds",
    ],
)


class ESIHandler:
    """
    Handler for ESI operations, providing a method to retrieve results while handling exceptions.
    """

    @classmethod
    def result(  # pylint: disable=too-many-arguments, too-many-positional-arguments
        cls,
        operation: EsiOperation | Callable[[], EsiOperation],
        use_etag: bool = True,
        return_response: bool = False,
        force_refresh: bool = False,
        use_cache: bool = True,
        **extra,
    ) -> Any | tuple[Any, Response] | None:
        """
        Retrieve the result of an ESI operation, handling HTTPNotModified exceptions.

        :param operation: An ESI operation or a factory that builds it after admission.
        :type operation: EsiOperation | Callable[[], EsiOperation]
        :param use_etag: Whether to use ETag for caching.
        :type use_etag: bool
        :param return_response: Whether to return the full response object.
        :type return_response: bool
        :param force_refresh: Whether to force a refresh of the data.
        :type force_refresh: bool
        :param use_cache: Whether to use cached data.
        :type use_cache: bool
        :param extra: Additional parameters to pass to the operation.
        :type extra: dict
        :return: The result of the ESI operation.
        :rtype: Any | tuple[Any, Response] | None
        """

        response: Response | None = None

        reserve_request()

        try:
            # Accessing esi.client can fetch the OpenAPI schema. Keep that HTTP
            # request inside the same cooldown and error handling as the lookup.
            # EsiOperation is itself callable, so distinguish it by its result API.
            if not hasattr(operation, "result"):
                operation = operation()

            logger.debug(f"Handling ESI operation: {operation.operation.operationId}")
            logger.debug(
                f"Operation parameters: use_etag={use_etag}, return_response={return_response}, force_refresh={force_refresh}, use_cache={use_cache}, extra={extra}"
            )

            # Call operation.result differently depending on whether the caller
            # requested the raw Response object. Some implementations return a
            # single result when return_response is False and a (result, response)
            # tuple when True, so only unpack when return_response is True.
            if return_response:
                esi_result, response = operation.result(
                    use_etag=use_etag,
                    return_response=return_response,
                    force_refresh=force_refresh,
                    use_cache=use_cache,
                    **extra,
                )

                logger.debug(
                    f"ESI Response for operation: {operation.operation.operationId}: {response}"
                )
            else:
                esi_result = operation.result(
                    use_etag=use_etag,
                    return_response=return_response,
                    force_refresh=force_refresh,
                    use_cache=use_cache,
                    **extra,
                )
        except (ESIErrorLimitException, ESIBucketLimitException) as exc:
            if in_scan():
                pause_requests(getattr(exc, "reset", None) or 60)
                raise EsiUnavailable("ESI is rate limited. Please try later.") from exc
            raise
        except HTTPNotModified:
            logger.debug(
                f"ESI returned 304 Not Modified for operation: {operation.operation.operationId} - Skipping update."
            )

            esi_result = None
        except ContentTypeError as exc:
            if in_scan():
                pause_requests()
                raise EsiUnavailable("ESI returned an unreadable response.") from exc
            logger.warning(
                msg="ESI returned gibberish (ContentTypeError) - Skipping update."
            )

            esi_result = None
        except (HTTPClientError, HTTPServerError, RequestError, HTTPError) as exc:
            if in_scan():
                # Respect Retry-After when a raw HTTP response is available.
                headers = getattr(exc, "headers", {}) or getattr(
                    getattr(exc, "response", None), "headers", {}
                )
                retry_after = {
                    key.lower(): value for key, value in headers.items()
                }.get("retry-after", "60")
                try:
                    delay = float(retry_after)
                except (TypeError, ValueError):
                    try:
                        retry_time = parsedate_to_datetime(retry_after)
                        if retry_time.tzinfo is None:
                            retry_time = retry_time.replace(
                                tzinfo=datetime_timezone.utc
                            )
                        delay = (retry_time - timezone.now()).total_seconds()
                    except (TypeError, ValueError, OverflowError):
                        delay = 60
                pause_requests(delay)
                raise EsiUnavailable(
                    "ESI could not complete the lookup. Please try later."
                ) from exc
            logger.error(msg=f"Error while fetching data from ESI: {str(exc)}")

            esi_result = None

        # If caller requested the raw response, return a tuple (result, response)
        if return_response:
            return esi_result, response

        return esi_result

    @classmethod
    def get_alliances_alliance_id(
        cls, alliance_id: int, use_etag: bool = True
    ) -> tuple[Any, Response] | None | Any:
        """
        Get information about an alliance by its ID.

        :param alliance_id: The ID of the alliance to retrieve information for.
        :type alliance_id: int
        :param use_etag: Whether to use ETag for caching.
        :type use_etag: bool
        :return: Alliance information as a dictionary, or None if an error occurs.
        :rtype: tuple[Any, Response] | None | Any
        """

        logger.debug(f"Getting alliance information for alliance ID: {alliance_id}")

        return cls.result(
            operation=lambda: esi.client.Alliance.GetAlliancesAllianceId(
                alliance_id=alliance_id
            ),
            use_etag=use_etag,
        )

    @classmethod
    def get_corporations_corporation_id(
        cls, corporation_id: int, use_etag: bool = True
    ) -> tuple[Any, Response] | None | Any:
        """
        Get information about a corporation by its ID.

        :param corporation_id: The ID of the corporation to retrieve information for.
        :type corporation_id: int
        :param use_etag: Whether to use ETag for caching.
        :type use_etag: bool
        :return: Corporation information as a dictionary, or None if an error occurs.
        :rtype: tuple[Any, Response] | None | Any
        """

        logger.debug(
            f"Getting corporation information for corporation ID: {corporation_id}"
        )

        return cls.result(
            operation=lambda: esi.client.Corporation.GetCorporationsCorporationId(
                corporation_id=corporation_id
            ),
            use_etag=use_etag,
        )

    @classmethod
    def get_universe_factions(
        cls, use_etag: bool = True
    ) -> tuple[Any, Response] | None | Any:
        """
        Get a list of factions.

        :param use_etag: Whether to use ETag for caching.
        :type use_etag: bool
        :return: List of faction data or None if an error occurs.
        :rtype: tuple[Any, Response] | None | Any
        """

        logger.debug("Getting factions")

        return cls.result(
            operation=lambda: esi.client.Universe.GetUniverseFactions(),
            use_etag=use_etag,
        )

    @classmethod
    def post_characters_affiliation(
        cls, ids: list[int]
    ) -> tuple[Any, Response] | None | Any:
        """
        Get affiliations for a list of IDs.

        :param ids: List of character, corporation, or alliance IDs.
        :type ids: list[int]
        :return: List of affiliation data or None if an error occurs.
        :rtype: tuple[Any, Response] | None | Any
        """

        logger.debug(f"Getting affiliations for IDs: {ids}")

        return cls.result(
            operation=lambda: esi.client.Character.PostCharactersAffiliation(body=ids)
        )

    @classmethod
    def post_universe_ids(cls, names: list[str]) -> tuple[Any, Response] | None | Any:
        """
        Get IDs for a list of names.

        :param names: List of character, corporation, alliance, or faction names.
        :type names: list[str]
        :return: List of ID data or None if an error occurs.
        :rtype: tuple[Any, Response] | None | Any
        """

        logger.debug(f"Getting IDs for names: {names}")

        return cls.result(
            operation=lambda: esi.client.Universe.PostUniverseIds(body=names)
        )
