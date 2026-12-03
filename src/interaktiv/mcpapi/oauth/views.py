import base64
import hashlib
import hmac
import json
import re
import threading
import time
from urllib.parse import urlencode, urlsplit

from Products.Five import BrowserView
from Products.Five.browser.pagetemplatefile import ViewPageTemplateFile
from plone.protect.interfaces import IDisableCSRFProtection
from zExceptions import NotFound
from zope.interface import alsoProvides

from interaktiv.mcpapi import logger
from interaktiv.mcpapi.oauth import SCOPE
from interaktiv.mcpapi.oauth.clients import ClientError
from interaktiv.mcpapi.oauth.clients import client_redirect_allowed
from interaktiv.mcpapi.oauth.clients import resolve_client
from interaktiv.mcpapi.oauth.clients import validate_registration
from interaktiv.mcpapi.oauth.config import canonical_url
from interaktiv.mcpapi.oauth.config import get_settings
from interaktiv.mcpapi.oauth.store import OAuthStore

LOGIN_FAILURES = {}
LOGIN_FAILURES_LOCK = threading.Lock()
LOGIN_LOCK_SECONDS = 15 * 60
LOGIN_MAX_FAILURES = 5
LOGIN_MAX_TRACKED = 10000
LOGIN_MAX_LENGTH = 256
MAX_CLIENTS = 5000
PKCE_VERIFIER = re.compile(r'^[A-Za-z0-9\-._~]{43,128}$')
MAX_REGISTRATION_BYTES = 16 * 1024
AUTHORIZE_PARAMS = (
    'response_type',
    'client_id',
    'redirect_uri',
    'code_challenge',
    'code_challenge_method',
    'state',
    'scope',
    'resource',
)


def _no_store(response):
    response.setHeader('Cache-Control', 'no-store')
    response.setHeader('Pragma', 'no-cache')


def json_response(request, status, data):
    response = request.response
    response.setStatus(status)
    response.setHeader('Content-Type', 'application/json')
    _no_store(response)
    return json.dumps(data)


def oauth_error(request, status, error, description=None):
    data = {'error': error}

    if description:
        data['error_description'] = description

    return json_response(request, status, data)


def text(value):
    # Zope turns name:list fields into lists.
    return value if isinstance(value, str) else ''


def _login_key(login, request):
    material = f'{login.strip().lower()[:LOGIN_MAX_LENGTH]}|{request.getClientAddr()}'
    return hashlib.sha256(material.encode('utf-8')).hexdigest()


def _recent(key, cutoff):
    return [moment for moment in LOGIN_FAILURES.get(key, ()) if moment > cutoff]


def _locked(key):
    with LOGIN_FAILURES_LOCK:
        return len(_recent(key, time.time() - LOGIN_LOCK_SECONDS)) >= LOGIN_MAX_FAILURES


def _record_failure(key):
    # Locked logins are only dropped past twice the limit, so flooding can neither
    # free them cheaply nor lock everyone out.
    current = time.time()
    cutoff = current - LOGIN_LOCK_SECONDS

    with LOGIN_FAILURES_LOCK:
        LOGIN_FAILURES[key] = _recent(key, cutoff) + [current]

        if len(LOGIN_FAILURES) <= LOGIN_MAX_TRACKED:
            return

        for stale in [other for other in LOGIN_FAILURES if not _recent(other, cutoff)]:
            del LOGIN_FAILURES[stale]

        def oldest_first(keys):
            return sorted(keys, key=lambda other: LOGIN_FAILURES[other][-1])

        others = [other for other in LOGIN_FAILURES if other != key]
        unlocked = [other for other in others if len(_recent(other, cutoff)) < LOGIN_MAX_FAILURES]

        for other in oldest_first(unlocked)[: max(0, len(LOGIN_FAILURES) - LOGIN_MAX_TRACKED)]:
            del LOGIN_FAILURES[other]

        locked = [other for other in LOGIN_FAILURES if other != key]

        for other in oldest_first(locked)[: max(0, len(LOGIN_FAILURES) - 2 * LOGIN_MAX_TRACKED)]:
            del LOGIN_FAILURES[other]


def _clear_failures(key):
    with LOGIN_FAILURES_LOCK:
        LOGIN_FAILURES.pop(key, None)


def _authenticate(portal, login, password, request):
    # Not Zope root users: their token would be Manager everywhere.
    if not login or not password or len(login) > LOGIN_MAX_LENGTH:
        return None, None

    user = portal.acl_users.authenticate(login, password, request)
    return (user, 'portal') if user is not None else (None, None)


def pkce_matches(verifier, challenge):
    if not challenge or not PKCE_VERIFIER.match(verifier or ''):
        return False

    computed = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode('ascii', 'replace')).digest())
    return hmac.compare_digest(computed.rstrip(b'=').decode('ascii'), challenge)


class OAuthView(BrowserView):

    def __call__(self):
        self.settings = get_settings(self.context)

        if not self.settings.enabled:
            raise NotFound(self.__name__)

        alsoProvides(self.request, IDisableCSRFProtection)
        return self.render()

    def render(self):
        raise NotImplementedError

    def method(self):
        return self.request.get('REQUEST_METHOD', 'GET').upper()


class ProtectedResourceMetadata(OAuthView):

    def render(self):
        return json_response(
            self.request,
            200,
            {
                'resource': self.settings.resource,
                'authorization_servers': [self.settings.issuer],
                'scopes_supported': [SCOPE],
                'bearer_methods_supported': ['header'],
                'resource_name': self.context.Title(),
            },
        )


class AuthorizationServerMetadata(OAuthView):

    def render(self):
        api_url = self.settings.api_url
        metadata = {
            'issuer': self.settings.issuer,
            'authorization_endpoint': f'{api_url}/@oauth-authorize',
            'token_endpoint': f'{api_url}/@oauth-token',
            'revocation_endpoint': f'{api_url}/@oauth-revoke',
        }

        if self.settings.dcr_enabled:
            metadata['registration_endpoint'] = f'{api_url}/@oauth-register'

        return json_response(
            self.request,
            200,
            {
                **metadata,
                'scopes_supported': [SCOPE],
                'response_types_supported': ['code'],
                'response_modes_supported': ['query'],
                'grant_types_supported': ['authorization_code', 'refresh_token'],
                'token_endpoint_auth_methods_supported': ['none'],
                'revocation_endpoint_auth_methods_supported': ['none'],
                'code_challenge_methods_supported': ['S256'],
                'client_id_metadata_document_supported': True,
                'authorization_response_iss_parameter_supported': True,
            },
        )


class Register(OAuthView):

    def render(self):
        if not self.settings.dcr_enabled:
            raise NotFound(self.__name__)

        if self.method() != 'POST':
            self.request.response.setHeader('Allow', 'POST')
            return oauth_error(self.request, 405, 'invalid_request', 'POST only')

        body = self.request.get('BODY') or b''

        if len(body) > MAX_REGISTRATION_BYTES:
            return oauth_error(self.request, 400, 'invalid_client_metadata', 'too large')

        try:
            metadata = validate_registration(json.loads(body or b'{}'), self.settings)
        except ValueError:
            return oauth_error(self.request, 400, 'invalid_client_metadata', 'expected JSON')
        except ClientError as error:
            return oauth_error(self.request, 400, error.error, error.description)

        store = OAuthStore(self.context)

        if store.client_count() >= MAX_CLIENTS:
            store.remove_expired_clients()

        if store.client_count() >= MAX_CLIENTS:
            return oauth_error(self.request, 503, 'temporarily_unavailable', 'too many registered clients')

        client_id = store.add_client(metadata)
        logger.info(f'OAuth client registered: {client_id} ({metadata["client_name"]!r})')

        return json_response(
            self.request,
            201,
            dict(metadata, client_id=client_id, client_id_issued_at=int(time.time())),
        )


class Authorize(OAuthView):
    template = ViewPageTemplateFile('templates/authorize.pt')

    def render(self):
        self.params = {name: text(self.request.form.get(name)) for name in AUTHORIZE_PARAMS}
        self.error = None
        self.error_message = None
        self.client = None
        store = OAuthStore(self.context)

        try:
            self.client = resolve_client(self.params['client_id'], store, self.settings)
        except ClientError as error:
            return self.error_page(400, error.description)

        if not client_redirect_allowed(self.client, self.params['redirect_uri'], self.settings):
            return self.error_page(400, 'redirect_uri not allowed for this client')

        problem = self.request_problem()

        if problem:
            return self.redirect_error(*problem)

        if self.method() != 'POST':
            return self.page()

        if self.request.form.get('action') != 'allow':
            return self.redirect_error('access_denied', 'the user denied access')

        return self.login(store)

    def request_problem(self):
        if self.params['response_type'] != 'code':
            return 'unsupported_response_type', 'response_type must be code'

        if not self.params['code_challenge'] or self.params['code_challenge_method'] != 'S256':
            return 'invalid_request', 'PKCE with S256 is required'

        resource = self.params['resource']

        if resource and canonical_url(resource) != canonical_url(self.settings.resource):
            return 'invalid_target', 'unknown resource'

        return None

    def login(self, store):
        login = text(self.request.form.get('login'))
        key = _login_key(login, self.request)

        if _locked(key):
            self.error = 'locked'
            return self.page(status=429)

        user, source = _authenticate(self.context, login, text(self.request.form.get('password')), self.request)

        if user is None:
            _record_failure(key)
            self.error = 'failed'
            return self.page()

        _clear_failures(key)
        code = store.issue_code(
            client_id=self.params['client_id'],
            redirect_uri=self.params['redirect_uri'],
            user_id=user.getId(),
            user_source=source,
            code_challenge=self.params['code_challenge'],
            scope=SCOPE,
            resource=self.settings.resource,
        )
        logger.info(f'OAuth access granted by {user.getId()!r} ({source}) to {self.client["client_name"]!r}')
        return self.redirect({'code': code})

    def redirect(self, values):
        values = dict(values, iss=self.settings.issuer)

        if self.params['state']:
            values['state'] = self.params['state']

        separator = '&' if '?' in self.params['redirect_uri'] else '?'
        _no_store(self.request.response)
        self.request.response.redirect(f'{self.params["redirect_uri"]}{separator}{urlencode(values)}', lock=True)
        return ''

    def redirect_error(self, error, description):
        return self.redirect({'error': error, 'error_description': description})

    def error_page(self, status, message):
        self.error_message = message
        return self.page(status=status)

    def page(self, status=200):
        response = self.request.response
        response.setStatus(status)
        response.setHeader('Content-Type', 'text/html; charset=utf-8')
        _no_store(response)
        response.setHeader('X-Frame-Options', 'DENY')
        response.setHeader('Referrer-Policy', 'no-referrer')
        response.setHeader('Content-Security-Policy', self.content_security_policy())
        return self.template()

    def content_security_policy(self):
        # Browsers apply form-action to the redirect after the form too.
        targets = ["'self'"]

        if self.client and self.redirect_host():
            targets.append(f'{urlsplit(self.params["redirect_uri"]).scheme}://{self.redirect_host()}')

        return (
            "default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; "
            f"form-action {' '.join(targets)}; frame-ancestors 'none'; base-uri 'none'"
        )

    def action_url(self):
        return f'{self.settings.api_url}/@oauth-authorize'

    def redirect_host(self):
        # Rebuilt from the parsed parts, never the raw text.
        parts = urlsplit(self.params.get('redirect_uri', ''))

        if parts.scheme not in ('http', 'https') or not parts.hostname:
            return ''

        return f'{parts.hostname}:{parts.port}' if parts.port else parts.hostname

    def site_title(self):
        return self.context.Title()

    def hidden_params(self):
        return [(name, value) for name, value in self.params.items() if value]


class Token(OAuthView):

    def render(self):
        if self.method() != 'POST':
            self.request.response.setHeader('Allow', 'POST')
            return oauth_error(self.request, 405, 'invalid_request', 'POST only')

        if self.request.get('QUERY_STRING'):
            return oauth_error(self.request, 400, 'invalid_request', 'parameters belong in the request body')

        form = {name: text(value) for name, value in self.request.form.items()}
        grant_type = form.get('grant_type')
        store = OAuthStore(self.context)

        if grant_type not in ('authorization_code', 'refresh_token'):
            return oauth_error(self.request, 400, 'unsupported_grant_type')

        if not form.get('client_id'):
            return oauth_error(self.request, 400, 'invalid_request', 'client_id missing')

        resource = form.get('resource')

        if resource and canonical_url(resource) != canonical_url(self.settings.resource):
            return oauth_error(self.request, 400, 'invalid_target', 'unknown resource')

        if grant_type == 'authorization_code':
            tokens = self.exchange_code(store, form)
        else:
            tokens = store.refresh(form.get('refresh_token', ''), client_id=form['client_id'])

        if tokens is None:
            return oauth_error(self.request, 400, 'invalid_grant')

        return json_response(self.request, 200, dict(tokens, token_type='Bearer'))

    def exchange_code(self, store, form):
        record = store.redeem_code(form.get('code', ''))

        if record is None:
            return None

        if record['client_id'] != form['client_id']:
            return None

        if form.get('redirect_uri') and form['redirect_uri'] != record['redirect_uri']:
            return None

        if not pkce_matches(form.get('code_verifier', ''), record['code_challenge']):
            return None

        tokens = store.issue_tokens(
            client_id=record['client_id'],
            user_id=record['user_id'],
            user_source=record['user_source'],
            scope=record['scope'],
            resource=record['resource'],
        )
        store.bind_code(form.get('code', ''), store.validate_access(tokens['access_token'])['grant_id'])
        return tokens


class Revoke(OAuthView):
    """RFC 7009: ends the whole connection, whichever of its tokens is sent."""

    def render(self):
        if self.method() != 'POST':
            self.request.response.setHeader('Allow', 'POST')
            return oauth_error(self.request, 405, 'invalid_request', 'POST only')

        if self.request.get('QUERY_STRING'):
            return oauth_error(self.request, 400, 'invalid_request', 'parameters belong in the request body')

        token = text(self.request.form.get('token'))
        client_id = text(self.request.form.get('client_id'))

        if not token:
            return oauth_error(self.request, 400, 'invalid_request', 'token missing')

        store = OAuthStore(self.context)
        grant = store.grant_for_token(token)

        # An unknown, expired or already revoked token is no error (RFC 7009 2.2).
        if grant is None:
            return json_response(self.request, 200, {})

        if client_id and client_id != grant['client_id']:
            return oauth_error(self.request, 401, 'invalid_client', 'token was issued to another client')

        store.revoke_grant(grant['grant_id'])
        logger.info(f'OAuth connection of {grant["user_id"]!r} to {grant["client_id"]!r} revoked by the client')
        return json_response(self.request, 200, {})
