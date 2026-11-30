"""The OAuth 2.1 authorization server for @mcp: metadata (RFC 8414, RFC
9728), dynamic client registration (RFC 7591), the login and consent page and
the token endpoint. Only active when MCPAPI_OAUTH is set (see config.py).
"""

import base64
import hashlib
import hmac
import json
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
MAX_CLIENTS = 5000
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


def _login_keys(login, request):
    return (f'login:{login.strip().lower()}', f'ip:{request.getClientAddr()}')


def _locked(keys):
    cutoff = time.time() - LOGIN_LOCK_SECONDS

    with LOGIN_FAILURES_LOCK:
        for key in keys:
            recent = [moment for moment in LOGIN_FAILURES.get(key, []) if moment > cutoff]
            LOGIN_FAILURES[key] = recent
            if len(recent) >= LOGIN_MAX_FAILURES:
                return True

    return False


def _record_failure(keys):
    with LOGIN_FAILURES_LOCK:
        for key in keys:
            LOGIN_FAILURES.setdefault(key, []).append(time.time())


def _authenticate(portal, login, password, request):
    if not login or not password:
        return None

    root = portal.getPhysicalRoot()

    for user_folder in (portal.acl_users, root.acl_users):
        user = user_folder.authenticate(login, password, request)
        if user is not None:
            return user

    return None


def pkce_matches(verifier, challenge):
    if not verifier or not challenge or not 43 <= len(verifier) <= 128:
        return False

    computed = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode('ascii', 'replace')).digest())
    return hmac.compare_digest(computed.rstrip(b'=').decode('ascii'), challenge)


class OAuthView(BrowserView):

    def __call__(self):
        self.settings = get_settings(self.context)

        if not self.settings.enabled:
            raise NotFound(self.__name__)

        # Server-to-server endpoints and a page that checks its own input.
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
        return json_response(
            self.request,
            200,
            {
                'issuer': self.settings.issuer,
                'authorization_endpoint': f'{api_url}/@oauth-authorize',
                'token_endpoint': f'{api_url}/@oauth-token',
                'registration_endpoint': f'{api_url}/@oauth-register',
                'scopes_supported': [SCOPE],
                'response_types_supported': ['code'],
                'response_modes_supported': ['query'],
                'grant_types_supported': ['authorization_code', 'refresh_token'],
                'token_endpoint_auth_methods_supported': ['none'],
                'code_challenge_methods_supported': ['S256'],
                'client_id_metadata_document_supported': True,
                'authorization_response_iss_parameter_supported': True,
            },
        )


class Register(OAuthView):

    def render(self):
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
        store.remove_oldest_clients(keep=MAX_CLIENTS - 1)
        client_id = store.add_client(metadata)
        logger.info(f'OAuth client registered: {client_id} ({metadata["client_name"]})')

        return json_response(
            self.request,
            201,
            dict(metadata, client_id=client_id, client_id_issued_at=int(time.time())),
        )


class Authorize(OAuthView):
    template = ViewPageTemplateFile('templates/authorize.pt')

    def render(self):
        self.params = {name: self.request.form.get(name, '') for name in AUTHORIZE_PARAMS}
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
        login = self.request.form.get('login', '')
        keys = _login_keys(login, self.request)

        if _locked(keys):
            self.error = 'locked'
            return self.page(status=429)

        user = _authenticate(self.context, login, self.request.form.get('password', ''), self.request)

        if user is None:
            _record_failure(keys)
            self.error = 'failed'
            return self.page()

        code = store.issue_code(
            client_id=self.params['client_id'],
            redirect_uri=self.params['redirect_uri'],
            user_id=user.getId(),
            code_challenge=self.params['code_challenge'],
            scope=SCOPE,
            resource=self.settings.resource,
        )
        logger.info(f'OAuth access granted by {user.getId()} to {self.client["client_name"]}')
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
        # Browsers apply form-action to the redirect after the form, so the
        # client's redirect origin must be allowed too.
        targets = ["'self'"]
        redirect = urlsplit(self.params.get('redirect_uri', '')) if self.client else None

        if redirect and redirect.scheme in ('http', 'https'):
            targets.append(f'{redirect.scheme}://{redirect.netloc}')

        return (
            "default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; "
            f"form-action {' '.join(targets)}; frame-ancestors 'none'; base-uri 'none'"
        )

    def action_url(self):
        return f'{self.settings.api_url}/@oauth-authorize'

    def redirect_host(self):
        return urlsplit(self.params['redirect_uri']).netloc

    def site_title(self):
        return self.context.Title()

    def hidden_params(self):
        return [(name, value) for name, value in self.params.items() if value]


class Token(OAuthView):

    def render(self):
        if self.method() != 'POST':
            self.request.response.setHeader('Allow', 'POST')
            return oauth_error(self.request, 405, 'invalid_request', 'POST only')

        form = self.request.form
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

        if record['client_id'] != form['client_id'] or record['redirect_uri'] != form.get('redirect_uri'):
            return None

        if not pkce_matches(form.get('code_verifier', ''), record['code_challenge']):
            return None

        return store.issue_tokens(
            client_id=record['client_id'],
            user_id=record['user_id'],
            scope=record['scope'],
            resource=record['resource'],
        )
