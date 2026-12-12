"""Run read-only tools without letting one unavailable service mask the other."""

import asyncio
from collections.abc import Awaitable, Callable

from pydantic import ValidationError

from arr_assistant_mcp.client import ArrError, MediaServerAPI, api_session
from arr_assistant_mcp.config import Scope, ServerConfig, Service
from arr_assistant_mcp.models import ServiceResults


async def read_services[Result: ServiceResults](
    config: ServerConfig | None,
    scope: Scope,
    result_type: type[Result],
    read: Callable[[MediaServerAPI, Service], Awaitable[object]],
    **metadata: object,
) -> Result:
    """Validate each service against its own output schema before returning to MCP."""
    if scope not in ("all", "radarr", "sonarr"):
        raise ValueError("service must be radarr, sonarr, or all.")
    services: tuple[Service, ...] = ("radarr", "sonarr") if scope == "all" else (scope,)
    errors = {}
    async with api_session(config) as api:

        async def fetch(service: Service) -> object:
            try:
                return await read(api, service)
            except ArrError as exc:
                errors[service] = str(exc)
            except ValidationError:
                errors[service] = f"Invalid media data from {service.capitalize()}."
            return None

        values = await asyncio.gather(*(fetch(service) for service in services))
        return result_type.model_validate(
            {**metadata, **dict(zip(services, values, strict=True)), "errors": errors}
        )
