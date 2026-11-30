"""Settings of the OAuth authorization server, from the environment, because
they differ per installation (local, staging, live):

MCPAPI_OAUTH                 "1" turns OAuth on: @mcp then requires a token
                             it issued itself and answers others with 401.
MCPAPI_PUBLIC_URL            Public URL under which @mcp and the OAuth views
                             are reached, e.g. https://example.org/++api++
                             (default: the portal URL).
MCPAPI_OAUTH_ISSUER          Issuer, e.g. https://example.org (default: the
                             origin of MCPAPI_PUBLIC_URL). Its metadata must be
                             served at <issuer>/.well-known/oauth-authorization-server.
MCPAPI_OAUTH_REDIRECT_URIS   Allowed redirect URIs, separated by spaces or
                             commas (default: Claude's callback). An http
                             loopback URI without port allows any port.
MCPAPI_OAUTH_CLIENT_IDS      Client ID metadata documents that are accepted,
                             exact URLs (default: the one of claude.ai, Claude
                             Desktop and the Claude apps).
MCPAPI_ALLOWED_ORIGINS       Origin headers @mcp accepts besides its own
                             (default: https://claude.ai).
MCPAPI_OAUTH_DCR             "1" also allows dynamic client registration
                             (default off: Claude uses its published identity).
"""

import os
import re
from typing import NamedTuple, Tuple
from urllib.parse import urlsplit

CLAUDE_CALLBACK = 'https://claude.ai/api/mcp/auth_callback'
CLAUDE_CLIENT_IDS = ('https://claude.ai/oauth/mcp-oauth-client-metadata',)


class Settings(NamedTuple):
    enabled: bool
    api_url: str
    issuer: str
    redirect_uris: Tuple[str, ...]
    client_ids: Tuple[str, ...]
    dcr_enabled: bool
    allowed_origins: Tuple[str, ...] = ()

    @property
    def resource(self):
        return f'{self.api_url}/@mcp'

    @property
    def resource_metadata_url(self):
        return f'{self.api_url}/@oauth-protected-resource'


def _list(value, default):
    items = tuple(item for item in re.split(r'[\s,]+', value or '') if item)
    return items or default


def _origin(url):
    parts = urlsplit(url)
    return f'{parts.scheme}://{parts.netloc}'


def _flag(name):
    return os.environ.get(name, '').lower() in ('1', 'true', 'yes', 'on')


def get_settings(portal):
    api_url = (os.environ.get('MCPAPI_PUBLIC_URL') or portal.absolute_url()).rstrip('/')

    return Settings(
        enabled=_flag('MCPAPI_OAUTH'),
        api_url=api_url,
        issuer=(os.environ.get('MCPAPI_OAUTH_ISSUER') or _origin(api_url)).rstrip('/'),
        redirect_uris=_list(os.environ.get('MCPAPI_OAUTH_REDIRECT_URIS'), (CLAUDE_CALLBACK,)),
        client_ids=_list(os.environ.get('MCPAPI_OAUTH_CLIENT_IDS'), CLAUDE_CLIENT_IDS),
        dcr_enabled=_flag('MCPAPI_OAUTH_DCR'),
        allowed_origins=_list(os.environ.get('MCPAPI_ALLOWED_ORIGINS'), ('https://claude.ai',)),
    )


def canonical_url(url):
    """Lowercase scheme and host, no default port, no trailing slash or
    fragment: the form RFC 8707 resource values are compared in."""
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    host = (parts.hostname or '').lower()
    default_port = {'http': 80, 'https': 443}.get(scheme)

    try:
        port = f':{parts.port}' if parts.port and parts.port != default_port else ''
    except ValueError:
        return ''
    query = f'?{parts.query}' if parts.query else ''
    return f'{scheme}://{host}{port}{parts.path.rstrip("/")}{query}'
