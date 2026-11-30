"""OAuth clients: registered by Dynamic Client Registration (RFC 7591) or
identified by a Client ID Metadata Document, whose URL is the client ID.

Both are public clients (no secret) and may only send users back to an
allowed redirect URI; a client ID document is only fetched when its URL is
on the allowlist, over https, without redirects and within a size limit.
"""

import json
import re
import time
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlsplit

CIMD_CACHE = {}
CIMD_CACHE_SECONDS = 3600
CIMD_FAILURE_CACHE_SECONDS = 60
CIMD_MAX_BYTES = 16 * 1024
CIMD_TIMEOUT_SECONDS = 5
LOOPBACK_HOSTS = ('localhost', '127.0.0.1', '[::1]', '::1')
MAX_CLIENT_NAME = 200
MAX_REDIRECT_URIS = 10
# Browsers and urllib disagree about URLs with these (e.g. a backslash ends the
# host for a browser, but not for urlsplit), so such redirect URIs are refused.
UNSAFE_URI_CHARACTERS = re.compile(r'[\\%@#\s\x00-\x1f\x7f]')
CONTROL_CHARACTERS = re.compile(r'[\x00-\x1f\x7f]+')


class ClientError(Exception):
    def __init__(self, error, description):
        super().__init__(description)
        self.error = error
        self.description = description


def clean_name(value, fallback):
    if not isinstance(value, str) or not value.strip():
        return fallback

    return CONTROL_CHARACTERS.sub(' ', value).strip()[:MAX_CLIENT_NAME]


def _loopback_port(uri):
    """The port of a plain http://<loopback>:<port>/... URI, else None."""
    parts = urlsplit(uri)

    try:
        port = parts.port
    except ValueError:
        return None

    if parts.scheme != 'http' or parts.hostname not in LOOPBACK_HOSTS or port is None:
        return None

    host = parts.netloc[: -len(f':{port}')]
    return port if host == parts.hostname and parts.netloc == f'{host}:{port}' else None


def redirect_allowed(uri, allowed):
    """Exact match; an http loopback entry without port matches any port
    (RFC 8252: native apps listen on a port of their choice)."""
    if not isinstance(uri, str) or UNSAFE_URI_CHARACTERS.search(uri):
        return False

    if uri in allowed:
        return True

    port = _loopback_port(uri)

    if port is None:
        return False

    for entry in allowed:
        expected = urlsplit(entry)
        if expected.scheme == 'http' and expected.hostname in LOOPBACK_HOSTS and expected.port is None:
            if uri == f'http://{expected.netloc}:{port}{expected.path}' + (f'?{expected.query}' if expected.query else ''):
                return True

    return False


def _redirect_uris(value, settings, error):
    if not isinstance(value, list) or not value or len(value) > MAX_REDIRECT_URIS:
        raise ClientError(error, 'redirect_uris must be a non-empty list')

    for uri in value:
        if not isinstance(uri, str) or not redirect_allowed(uri, settings.redirect_uris):
            raise ClientError(error, f'redirect URI not allowed: {uri}')

    return list(value)


def validate_registration(body, settings):
    if not isinstance(body, dict):
        raise ClientError('invalid_client_metadata', 'expected a JSON object')

    auth_method = body.get('token_endpoint_auth_method', 'none')

    if auth_method != 'none':
        raise ClientError('invalid_client_metadata', 'only public clients (token_endpoint_auth_method "none")')

    client_name = body.get('client_name')

    if client_name is not None and not isinstance(client_name, str):
        raise ClientError('invalid_client_metadata', 'client_name must be a string')

    return {
        'client_name': clean_name(client_name, 'MCP client'),
        'redirect_uris': _redirect_uris(body.get('redirect_uris'), settings, 'invalid_redirect_uri'),
        'token_endpoint_auth_method': 'none',
        'grant_types': ['authorization_code', 'refresh_token'],
        'response_types': ['code'],
    }


def _download(url, connection_class):
    parts = urlsplit(url)
    path = parts.path + (f'?{parts.query}' if parts.query else '')
    connection = connection_class(parts.hostname, parts.port or 443, timeout=CIMD_TIMEOUT_SECONDS)

    try:
        connection.request('GET', path, headers={'Accept': 'application/json', 'User-Agent': 'interaktiv.mcpapi'})
        response = connection.getresponse()
        body = response.read(CIMD_MAX_BYTES + 1)
    except (OSError, HTTPException) as error:
        raise ClientError('invalid_client', f'client metadata not reachable ({error.__class__.__name__})') from error
    finally:
        connection.close()

    if response.status != 200:
        raise ClientError('invalid_client', f'client metadata answered {response.status}')

    if len(body) > CIMD_MAX_BYTES:
        raise ClientError('invalid_client', 'client metadata too large')

    return body


def fetch_client_metadata(client_id, allowed, connection_class=HTTPSConnection):
    if client_id not in allowed:
        raise ClientError('invalid_client', 'client ID not allowed')

    cached = CIMD_CACHE.get(client_id)

    if cached and cached[0] > time.time():
        if isinstance(cached[1], ClientError):
            raise cached[1]
        return dict(cached[1])

    try:
        metadata = _load_client_metadata(client_id, connection_class)
    except ClientError as error:
        # Fetching blocks a Plone thread; a failing document is not asked again at once.
        CIMD_CACHE[client_id] = (time.time() + CIMD_FAILURE_CACHE_SECONDS, error)
        raise

    CIMD_CACHE[client_id] = (time.time() + CIMD_CACHE_SECONDS, metadata)
    return dict(metadata)


def _load_client_metadata(client_id, connection_class):
    parts = urlsplit(client_id)

    if parts.scheme != 'https' or not parts.path:
        raise ClientError('invalid_client', 'client ID must be an https URL with a path')

    try:
        document = json.loads(_download(client_id, connection_class))
    except ValueError as error:
        raise ClientError('invalid_client', 'client metadata is not JSON') from error

    if not isinstance(document, dict) or document.get('client_id') != client_id:
        raise ClientError('invalid_client', 'client metadata names another client_id')

    redirect_uris = document.get('redirect_uris')

    if not isinstance(redirect_uris, list) or not redirect_uris:
        raise ClientError('invalid_client', 'client metadata has no redirect_uris')

    return {
        'client_id': client_id,
        'client_name': clean_name(document.get('client_name'), parts.hostname),
        'redirect_uris': [uri for uri in redirect_uris if isinstance(uri, str)],
    }


def resolve_client(client_id, store, settings):
    """The client's name and redirect URIs, or ClientError."""
    if not isinstance(client_id, str) or not client_id:
        raise ClientError('invalid_client', 'client_id missing')

    if client_id.startswith('https://'):
        return fetch_client_metadata(client_id, settings.client_ids)

    client = store.get_client(client_id) if settings.dcr_enabled else None

    if client is None:
        raise ClientError('invalid_client', 'unknown client_id')

    return client


def client_redirect_allowed(client, redirect_uri, settings):
    """The redirect URI must be one the client declared and one we allow."""
    return redirect_allowed(redirect_uri, tuple(client['redirect_uris'])) and redirect_allowed(
        redirect_uri, settings.redirect_uris
    )
