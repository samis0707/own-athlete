"""Application entry point: MCP over streamable HTTP with OAuth, plus setup pages."""

from __future__ import annotations

import logging
import os
import sys

import uvicorn
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette

from . import __version__
from .config import Settings, load_settings
from .garmin_client import GarminManager
from .oauth import SingleUserOAuthProvider
from .tools import register_tools
from .web import register_routes

INSTRUCTIONS = """\
Access to the user's own Garmin Connect account (watch/wearable data).
- Dates accept YYYY-MM-DD, 'today', 'yesterday' or '-N' (N days ago) and are interpreted in the
  user's Garmin timezone.
- Start with get_daily_overview for "how am I today" questions, get_wellness_trends for
  multi-day recovery trends, list_activities + get_activity for workouts, get_training_status /
  get_training_readiness / get_performance_metrics for training advice.
- Distances are metres and durations seconds unless a field name says otherwise
  (e.g. distance_km). Speeds in raw Garmin data are m/s.
- If no dedicated tool fits, use list_garmin_methods and call_garmin_method.
"""


def build_app(settings: Settings) -> Starlette:
    provider = SingleUserOAuthProvider(settings)
    garmin = GarminManager(settings)

    mcp = MCPServer(
        name="own-athlete",
        title="Garmin Connect (own-athlete)",
        description="Self-hosted MCP server for your Garmin Connect data",
        instructions=INSTRUCTIONS,
        version=__version__,
        auth_server_provider=provider,
        auth=AuthSettings(
            issuer_url=settings.public_url,
            resource_server_url=settings.mcp_url,
            validate_token_resource=False,
            client_registration_options=ClientRegistrationOptions(enabled=True),
            revocation_options=RevocationOptions(enabled=True),
        ),
    )
    register_tools(mcp, garmin, settings)
    register_routes(mcp, settings, provider, garmin)

    return mcp.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        # Railway terminates TLS in front of us and forwards the public Host header.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        host="0.0.0.0",
    )


def main() -> None:
    # Log to stdout: Railway marks everything on stderr as an error.
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    settings = load_settings()
    logging.getLogger(__name__).info("Public URL: %s  MCP endpoint: %s", settings.public_url, settings.mcp_url)
    app = build_app(settings)
    uvicorn.run(
        app, host="0.0.0.0", port=settings.port, proxy_headers=True, forwarded_allow_ips="*", log_config=None
    )


if __name__ == "__main__":
    main()
