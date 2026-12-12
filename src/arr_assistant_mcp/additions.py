"""Optional deployment-wide previews for the original Arr add tools."""

import json
from hashlib import sha256

from arr_assistant_mcp import library, management, quality
from arr_assistant_mcp.client import ArrError, MediaServerAPI, Record
from arr_assistant_mcp.config import Service
from arr_assistant_mcp.confirmation import PREVIEW_SECONDS
from arr_assistant_mcp.models import AddMediaResponse, AddPlan


async def _catalog(
    api: MediaServerAPI,
    service: Service,
    provider_id: int,
    listing: Record | None,
) -> Record:
    if service == "radarr":
        candidate = await api.get_object("radarr", "movie/lookup/tmdb", tmdbId=provider_id)
        field = "tmdbId"
    else:
        if listing is None:
            rows = await api.search_sonarr_shows(f"tvdb:{provider_id}")
            if len(rows) != 1:
                raise ArrError("No unique Sonarr catalog entry for this TVDB ID.")
            candidate = rows[0]
        else:
            candidate = listing
        field = "tvdbId"
    title = candidate.get("title")
    if (
        type(candidate.get(field)) is not int
        or candidate[field] != provider_id
        or not isinstance(title, str)
        or not title.strip()
    ):
        raise ArrError("The catalog did not confirm the selected provider ID and title.")
    return candidate


async def _plan(
    api: MediaServerAPI,
    service: Service,
    provider_id: int,
    root: str | None,
    profile: int | None,
    listing: Record | None,
) -> AddPlan:
    config = api.config
    roots = await api.get_list(service, "rootfolder")
    default_root = config.radarr_root_folder if service == "radarr" else config.sonarr_root_folder
    folder = root or default_root or api._get_first_valid_root_folder(roots)
    if (
        not folder
        or not folder.strip()
        or not any(r.get("path") == folder and r.get("accessible", True) is True for r in roots)
    ):
        raise ArrError("Select an accessible root folder configured in Arr.")
    selected = await quality.profile(api, service, profile or config.profile_id(service))
    candidate = await _catalog(api, service, provider_id, listing)
    return AddPlan(
        service=service,
        title=candidate["title"],
        year=candidate.get("year"),
        tmdb_id=provider_id if service == "radarr" else None,
        tvdb_id=provider_id if service == "sonarr" else None,
        quality_profile_id=selected.profile_id,
        profile_name=selected.name,
        root_folder=folder,
    )


async def add(
    api: MediaServerAPI,
    service: Service,
    provider_id: int,
    title: str,
    root: str | None,
    profile: int | None,
    token: str | None,
    *,
    query: str | None = None,
    listing: Record | None = None,
) -> AddMediaResponse:
    management.require_writable(api)
    send = api.add_movie_to_radarr if service == "radarr" else api.add_series_to_sonarr
    if not api.config.confirm_adds:
        if token is not None:
            raise ValueError("Add confirmation is disabled. Check test_config before adding.")
        if query is not None:
            return await send(provider_id, title, quality_profile_id=profile)
        return await send(provider_id, title, root, profile)
    gate = api.config.confirmations
    key = (f"add_{service}", provider_id)
    with gate.reserve(key, token):
        if gate.recently_sent(key):
            return AddMediaResponse(
                status="blocked",
                success=False,
                message="Recent add. Check the local library first.",
            )
        if (await library.search(api, service, provider_id, None, 1, 1)).total:
            return AddMediaResponse(
                status="blocked",
                success=False,
                message="This provider ID is already in the library.",
            )
        plan = await _plan(api, service, provider_id, root, profile, listing)
        inputs = json.dumps([title, root, profile, query])
        fingerprint = sha256((plan.model_dump_json() + inputs).encode()).digest()
        if token is None:
            return AddMediaResponse(
                status="preview",
                success=False,
                selection=plan,
                message="Confirmation will add this title, enable monitoring and start a search.",
                confirmation_token=gate.issue(fingerprint),
                expires_in_seconds=PREVIEW_SECONDS,
            )
        # Catalog requests can be slow. Another client may have added it in the meantime.
        if (await library.search(api, service, provider_id, None, 1, 1)).total:
            return AddMediaResponse(
                status="blocked", success=False, message="The title was added during the checks."
            )
        gate.consume(token, fingerprint)
        gate.mark_sent(key)
        receipt = await send(provider_id, plan.title, plan.root_folder, plan.quality_profile_id)
        receipt.selection = plan
        if receipt.success:
            receipt.status = "added"
        elif receipt.status != "unconfirmed":
            receipt.status = "rejected"
            gate.clear_rejected(key)
        return receipt
