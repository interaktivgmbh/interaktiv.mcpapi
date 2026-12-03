import base64
import hashlib
import json
import os
import secrets
import time
import unittest
from http.client import HTTPConnection
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

import transaction
from plone.app.testing import TEST_USER_NAME, TEST_USER_PASSWORD

from interaktiv.mcpapi.oauth import store as store_module
from interaktiv.mcpapi.oauth import views
from interaktiv.mcpapi.testing import INTERAKTIV_MCPAPI_FUNCTIONAL_TESTING

CALLBACK = 'https://claude.ai/api/mcp/auth_callback'


def pkce_pair():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
    return verifier, challenge


class OAuthFlowBase(unittest.TestCase):
    layer = INTERAKTIV_MCPAPI_FUNCTIONAL_TESTING
    enabled = '1'
    dcr = '1'

    def setUp(self):
        self.base = f'http://{self.layer["host"]}:{self.layer["port"]}/plone'
        environment = {
            'MCPAPI_OAUTH': self.enabled,
            'MCPAPI_PUBLIC_URL': self.base,
            'MCPAPI_OAUTH_REDIRECT_URIS': CALLBACK,
            'MCPAPI_OAUTH_DCR': self.dcr,
        }
        patcher = patch.dict(os.environ, environment)
        patcher.start()
        self.addCleanup(patcher.stop)
        views.LOGIN_FAILURES.clear()
        transaction.commit()

    def http(self, method, path, body=None, headers=None):
        connection = HTTPConnection(self.layer['host'], self.layer['port'], timeout=20)
        connection.request(method, '/plone' + path, body=body, headers=headers or {})
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response.status, response.headers, data

    def form(self, path, data, query=''):
        return self.json(
            'POST', path + query, urlencode(data), {'Content-Type': 'application/x-www-form-urlencoded'}
        )

    def json(self, method, path, body=None, headers=None):
        status, response_headers, data = self.http(method, path, body, headers)
        return status, response_headers, json.loads(data) if data else None

    def mcp(self, payload, token=None, headers=None):
        request_headers = {'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream'}
        if token:
            request_headers['Authorization'] = f'Bearer {token}'
        request_headers.update(headers or {})
        return self.json('POST', '/@mcp', json.dumps(payload), request_headers)

    def register(self, redirect_uris=(CALLBACK,)):
        status, _headers, data = self.json(
            'POST',
            '/@oauth-register',
            json.dumps({'client_name': 'Claude', 'redirect_uris': list(redirect_uris)}),
            {'Content-Type': 'application/json'},
        )
        self.assertEqual(status, 201, data)
        return data['client_id']

    def authorize_params(self, client_id, challenge, **changes):
        params = {
            'response_type': 'code',
            'client_id': client_id,
            'redirect_uri': CALLBACK,
            'code_challenge': challenge,
            'code_challenge_method': 'S256',
            'state': 'state-123',
            'scope': 'mcp',
            'resource': f'{self.base}/@mcp',
        }
        params.update(changes)
        return {key: value for key, value in params.items() if value is not None}

    def approve(self, params, login=TEST_USER_NAME, password=TEST_USER_PASSWORD, action='allow'):
        body = urlencode(dict(params, login=login, password=password, action=action))
        return self.http(
            'POST', '/@oauth-authorize', body, {'Content-Type': 'application/x-www-form-urlencoded'}
        )

    def token(self, **form):
        return self.json(
            'POST', '/@oauth-token', urlencode(form), {'Content-Type': 'application/x-www-form-urlencoded'}
        )

    def connect(self):
        """Runs the flow and returns the token response."""
        client_id = self.register()
        verifier, challenge = pkce_pair()
        params = self.authorize_params(client_id, challenge)
        status, headers, _body = self.approve(params)
        self.assertEqual(status, 302)
        code = parse_qs(urlsplit(headers['Location']).query)['code'][0]
        status, _headers, data = self.token(
            grant_type='authorization_code',
            code=code,
            redirect_uri=CALLBACK,
            client_id=client_id,
            code_verifier=verifier,
            resource=f'{self.base}/@mcp',
        )
        self.assertEqual(status, 200, data)
        return dict(data, client_id=client_id)


class TestDiscovery(OAuthFlowBase):
    def test_mcp_without_token__answers_401_with_resource_metadata(self):
        # do it
        status, headers, _data = self.mcp({'jsonrpc': '2.0', 'method': 'initialize', 'id': 1})

        # postcondition
        self.assertEqual(status, 401)
        self.assertIn(f'resource_metadata="{self.base}/@oauth-protected-resource"', headers['WWW-Authenticate'])

    def test_mcp_with_basic_auth__answers_401_too(self):
        # setup
        basic = base64.b64encode(f'{TEST_USER_NAME}:{TEST_USER_PASSWORD}'.encode()).decode()

        # do it
        status, _headers, _data = self.mcp(
            {'jsonrpc': '2.0', 'method': 'tools/list', 'id': 1}, headers={'Authorization': f'Basic {basic}'}
        )

        # postcondition
        self.assertEqual(status, 401)

    def test_protected_resource_metadata(self):
        # do it
        status, _headers, data = self.json('GET', '/@oauth-protected-resource')

        # postcondition
        self.assertEqual(status, 200)
        self.assertEqual(data['resource'], f'{self.base}/@mcp')
        self.assertEqual(data['authorization_servers'], [f'http://{self.layer["host"]}:{self.layer["port"]}'])

    def test_authorization_server_metadata(self):
        # do it
        status, _headers, data = self.json('GET', '/@oauth-authorization-server')

        # postcondition
        self.assertEqual(status, 200)
        self.assertEqual(data['issuer'], f'http://{self.layer["host"]}:{self.layer["port"]}')
        self.assertEqual(data['authorization_endpoint'], f'{self.base}/@oauth-authorize')
        self.assertEqual(data['token_endpoint'], f'{self.base}/@oauth-token')
        self.assertEqual(data['registration_endpoint'], f'{self.base}/@oauth-register')
        self.assertEqual(data['revocation_endpoint'], f'{self.base}/@oauth-revoke')
        self.assertEqual(data['revocation_endpoint_auth_methods_supported'], ['none'])
        self.assertEqual(data['code_challenge_methods_supported'], ['S256'])
        self.assertEqual(data['token_endpoint_auth_methods_supported'], ['none'])
        self.assertTrue(data['client_id_metadata_document_supported'])


class TestRegistration(OAuthFlowBase):
    def test_register__refuses_a_foreign_redirect(self):
        # do it
        status, _headers, data = self.json(
            'POST',
            '/@oauth-register',
            json.dumps({'redirect_uris': ['https://evil.example/cb']}),
            {'Content-Type': 'application/json'},
        )

        # postcondition
        self.assertEqual(status, 400)
        self.assertEqual(data['error'], 'invalid_redirect_uri')


class TestAuthorize(OAuthFlowBase):
    def test_authorize_page__names_client_and_redirect_host(self):
        # setup
        client_id = self.register()
        params = self.authorize_params(client_id, pkce_pair()[1])

        # do it
        status, headers, body = self.http('GET', '/@oauth-authorize?' + urlencode(params))

        # postcondition
        self.assertEqual(status, 200)
        page = body.decode()
        self.assertIn('Claude', page)
        self.assertIn('claude.ai', page)
        self.assertIn('name="password"', page)
        self.assertIn("frame-ancestors 'none'", headers['Content-Security-Policy'])

    def test_authorize__unknown_redirect_is_never_followed(self):
        # setup
        client_id = self.register()
        params = self.authorize_params(client_id, pkce_pair()[1], redirect_uri='https://evil.example/cb')

        # do it
        status, headers, _body = self.http('GET', '/@oauth-authorize?' + urlencode(params))

        # postcondition
        self.assertEqual(status, 400)
        self.assertIsNone(headers['Location'])

    def test_authorize__unknown_client_is_an_error_page(self):
        # setup
        params = self.authorize_params('unknown-client', pkce_pair()[1])

        # do it
        status, headers, _body = self.http('GET', '/@oauth-authorize?' + urlencode(params))

        # postcondition
        self.assertEqual(status, 400)
        self.assertIsNone(headers['Location'])

    def test_authorize__without_pkce_redirects_with_an_error(self):
        # setup
        client_id = self.register()
        params = self.authorize_params(client_id, None)

        # do it
        status, headers, _body = self.http('GET', '/@oauth-authorize?' + urlencode(params))

        # postcondition
        self.assertEqual(status, 302)
        query = parse_qs(urlsplit(headers['Location']).query)
        self.assertEqual(query['error'], ['invalid_request'])
        self.assertEqual(query['state'], ['state-123'])

    def test_authorize__for_another_resource_redirects_with_invalid_target(self):
        # setup
        client_id = self.register()
        params = self.authorize_params(client_id, pkce_pair()[1], resource='https://evil.example/mcp')

        # do it
        status, headers, _body = self.http('GET', '/@oauth-authorize?' + urlencode(params))

        # postcondition
        self.assertEqual(status, 302)
        self.assertEqual(parse_qs(urlsplit(headers['Location']).query)['error'], ['invalid_target'])

    def test_authorize__wrong_password_shows_the_form_again(self):
        # setup
        client_id = self.register()
        params = self.authorize_params(client_id, pkce_pair()[1])

        # do it
        status, headers, body = self.approve(params, password='wrong')

        # postcondition
        self.assertEqual(status, 200)
        self.assertIsNone(headers['Location'])
        self.assertIn('role="alert"', body.decode())

    def test_authorize__locks_a_login_after_five_failures(self):
        # setup
        client_id = self.register()
        params = self.authorize_params(client_id, pkce_pair()[1])
        for _attempt in range(5):
            self.approve(params, password='wrong')

        # do it
        status, headers, _body = self.approve(params)

        # postcondition
        self.assertEqual(status, 429)
        self.assertIsNone(headers['Location'])

    def test_authorize__deny_redirects_with_access_denied(self):
        # setup
        client_id = self.register()
        params = self.authorize_params(client_id, pkce_pair()[1])

        # do it
        status, headers, _body = self.approve(params, action='deny')

        # postcondition
        self.assertEqual(status, 302)
        query = parse_qs(urlsplit(headers['Location']).query)
        self.assertEqual(query['error'], ['access_denied'])
        self.assertNotIn('code', query)

    def test_authorize__allow_redirects_with_code_state_and_issuer(self):
        # setup
        client_id = self.register()
        params = self.authorize_params(client_id, pkce_pair()[1])

        # do it
        status, headers, _body = self.approve(params)

        # postcondition
        self.assertEqual(status, 302)
        location = urlsplit(headers['Location'])
        self.assertEqual(f'{location.scheme}://{location.netloc}{location.path}', CALLBACK)
        query = parse_qs(location.query)
        self.assertTrue(query['code'][0])
        self.assertEqual(query['state'], ['state-123'])
        self.assertEqual(query['iss'], [f'http://{self.layer["host"]}:{self.layer["port"]}'])


class TestToken(OAuthFlowBase):
    def code_for(self, client_id, challenge):
        _status, headers, _body = self.approve(self.authorize_params(client_id, challenge))
        return parse_qs(urlsplit(headers['Location']).query)['code'][0]

    def test_token__wrong_verifier_is_invalid_grant(self):
        # setup
        client_id = self.register()
        code = self.code_for(client_id, pkce_pair()[1])

        # do it
        status, _headers, data = self.token(
            grant_type='authorization_code',
            code=code,
            redirect_uri=CALLBACK,
            client_id=client_id,
            code_verifier=pkce_pair()[0],
        )

        # postcondition
        self.assertEqual(status, 400)
        self.assertEqual(data['error'], 'invalid_grant')

    def test_token__code_works_only_once(self):
        # setup
        client_id = self.register()
        verifier, challenge = pkce_pair()
        code = self.code_for(client_id, challenge)
        form = dict(
            grant_type='authorization_code',
            code=code,
            redirect_uri=CALLBACK,
            client_id=client_id,
            code_verifier=verifier,
        )
        self.token(**form)

        # do it
        status, _headers, data = self.token(**form)

        # postcondition
        self.assertEqual(status, 400)
        self.assertEqual(data['error'], 'invalid_grant')

    def test_token__code_replay_ends_the_connection_it_opened(self):
        # setup
        client_id = self.register()
        verifier, challenge = pkce_pair()
        code = self.code_for(client_id, challenge)
        form = dict(grant_type='authorization_code', code=code, client_id=client_id, code_verifier=verifier)
        _status, _headers, tokens = self.token(**form)

        # do it
        self.token(**form)

        # postcondition
        status, _headers, _data = self.mcp({'jsonrpc': '2.0', 'method': 'ping', 'id': 1}, tokens['access_token'])
        self.assertEqual(status, 401)

    def test_token__another_client_cannot_redeem_the_code(self):
        # setup
        client_id = self.register()
        other_client = self.register()
        verifier, challenge = pkce_pair()
        code = self.code_for(client_id, challenge)

        # do it
        status, _headers, data = self.token(
            grant_type='authorization_code',
            code=code,
            redirect_uri=CALLBACK,
            client_id=other_client,
            code_verifier=verifier,
        )

        # postcondition
        self.assertEqual(status, 400)
        self.assertEqual(data['error'], 'invalid_grant')

    def test_token__issues_bearer_tokens_without_caching(self):
        # do it
        tokens = self.connect()

        # postcondition
        self.assertEqual(tokens['token_type'], 'Bearer')
        self.assertEqual(tokens['expires_in'], 3600)
        self.assertTrue(tokens['refresh_token'])

    def test_token__unknown_grant_type(self):
        # do it
        status, _headers, data = self.token(grant_type='password', username='x', password='y')

        # postcondition
        self.assertEqual(status, 400)
        self.assertEqual(data['error'], 'unsupported_grant_type')

    def test_refresh__rotates_and_old_token_then_fails(self):
        # setup
        tokens = self.connect()

        # do it
        status, _headers, renewed = self.token(
            grant_type='refresh_token', refresh_token=tokens['refresh_token'], client_id=tokens['client_id']
        )
        later = int(time.time()) + store_module.REFRESH_GRACE_SECONDS + 60
        with patch.object(store_module, 'now', lambda: later):
            replay_status, _headers, replay = self.token(
                grant_type='refresh_token', refresh_token=tokens['refresh_token'], client_id=tokens['client_id']
            )

        # postcondition
        self.assertEqual(status, 200)
        self.assertNotEqual(renewed['refresh_token'], tokens['refresh_token'])
        self.assertEqual(replay_status, 400)
        self.assertEqual(replay['error'], 'invalid_grant')


class TestRevoke(OAuthFlowBase):
    def revoke(self, query='', **form):
        return self.form('/@oauth-revoke', form, query)

    def tools_list(self, tokens):
        return self.mcp({'jsonrpc': '2.0', 'method': 'tools/list', 'id': 1}, tokens['access_token'])[0]

    def refresh(self, tokens):
        return self.token(
            grant_type='refresh_token', refresh_token=tokens['refresh_token'], client_id=tokens['client_id']
        )[0]

    def test_revoke__refresh_token_ends_the_connection(self):
        # setup
        tokens = self.connect()

        # do it
        status, headers, _data = self.revoke(
            token=tokens['refresh_token'], token_type_hint='refresh_token', client_id=tokens['client_id']
        )

        # postcondition
        self.assertEqual(status, 200)
        self.assertEqual(headers['Cache-Control'], 'no-store')
        self.assertEqual(self.tools_list(tokens), 401)
        self.assertEqual(self.refresh(tokens), 400)

    def test_revoke__access_token_ends_the_connection_too(self):
        # setup
        tokens = self.connect()

        # do it
        status, _headers, _data = self.revoke(token=tokens['access_token'], client_id=tokens['client_id'])

        # postcondition
        self.assertEqual(status, 200)
        self.assertEqual(self.tools_list(tokens), 401)
        self.assertEqual(self.refresh(tokens), 400)

    def test_revoke__works_without_client_id(self):
        # The token itself is the secret; a public client has nothing else to show.
        tokens = self.connect()

        # do it
        status, _headers, _data = self.revoke(token=tokens['refresh_token'])

        # postcondition
        self.assertEqual(status, 200)
        self.assertEqual(self.tools_list(tokens), 401)

    def test_revoke__other_connections_stay(self):
        # setup
        first = self.connect()
        second = self.connect()

        # do it
        self.revoke(token=first['refresh_token'], client_id=first['client_id'])

        # postcondition
        self.assertEqual(self.tools_list(first), 401)
        self.assertEqual(self.tools_list(second), 200)

    def test_revoke__unknown_token_answers_200(self):
        # RFC 7009 2.2: an invalid token is no error.
        status, _headers, _data = self.revoke(token='pmcp_unknown', client_id='whoever')

        # postcondition
        self.assertEqual(status, 200)

    def test_revoke__another_client_cannot_end_the_connection(self):
        # setup
        tokens = self.connect()
        other = self.register()

        # do it
        status, _headers, data = self.revoke(token=tokens['refresh_token'], client_id=other)

        # postcondition
        self.assertEqual(status, 401)
        self.assertEqual(data['error'], 'invalid_client')
        self.assertEqual(self.tools_list(tokens), 200)

    def test_revoke__without_token_is_invalid_request(self):
        # do it
        status, _headers, data = self.revoke(client_id='whoever')

        # postcondition
        self.assertEqual(status, 400)
        self.assertEqual(data['error'], 'invalid_request')

    def test_revoke__get_is_refused(self):
        # do it
        status, headers, _data = self.json('GET', '/@oauth-revoke')

        # postcondition
        self.assertEqual(status, 405)
        self.assertEqual(headers['Allow'], 'POST')

    def test_revoke__token_in_the_query_string_is_refused(self):
        # A token in the URL ends up in logs.
        tokens = self.connect()

        # do it
        status, _headers, _data = self.revoke(query=f'?token={tokens["refresh_token"]}')

        # postcondition
        self.assertEqual(status, 400)
        self.assertEqual(self.tools_list(tokens), 200)


class TestMcpWithToken(OAuthFlowBase):
    def test_mcp_with_token__acts_as_the_user(self):
        # setup
        tokens = self.connect()

        # do it
        status, _headers, data = self.mcp({'jsonrpc': '2.0', 'method': 'tools/list', 'id': 1}, tokens['access_token'])

        # postcondition
        self.assertEqual(status, 200)
        self.assertEqual([tool['name'] for tool in data['result']['tools']], ['search'])

    def test_mcp_with_token_for_another_resource__answers_401(self):
        # setup
        tokens = self.connect()

        # do it
        with patch.dict(os.environ, {'MCPAPI_PUBLIC_URL': f'{self.base}/elsewhere'}):
            status, _headers, _data = self.mcp(
                {'jsonrpc': '2.0', 'method': 'tools/list', 'id': 1}, tokens['access_token']
            )

        # postcondition
        self.assertEqual(status, 401)

    def test_mcp_with_unknown_token__answers_401_invalid_token(self):
        # do it
        status, headers, _data = self.mcp({'jsonrpc': '2.0', 'method': 'tools/list', 'id': 1}, 'pmcp_unknown')

        # postcondition
        self.assertEqual(status, 401)
        self.assertIn('error="invalid_token"', headers['WWW-Authenticate'])


class TestDisabled(OAuthFlowBase):
    enabled = ''

    def test_oauth_views_are_not_there_when_disabled(self):
        for path in ('/@oauth-authorization-server', '/@oauth-protected-resource', '/@oauth-authorize', '/@oauth-revoke'):
            with self.subTest(path=path):
                status, _headers, _body = self.http('GET', path)
                self.assertEqual(status, 404)

    def test_mcp_stays_open_for_anonymous_when_disabled(self):
        # do it
        status, _headers, data = self.mcp({'jsonrpc': '2.0', 'method': 'tools/list', 'id': 1})

        # postcondition
        self.assertEqual(status, 200)
        self.assertEqual([tool['name'] for tool in data['result']['tools']], ['search'])


class TestWithoutRegistration(OAuthFlowBase):
    dcr = ''

    def test_registration_is_off_by_default(self):
        # do it
        status, _headers, _data = self.json(
            'POST', '/@oauth-register', json.dumps({'redirect_uris': [CALLBACK]}), {'Content-Type': 'application/json'}
        )
        _status, _headers, metadata = self.json('GET', '/@oauth-authorization-server')

        # postcondition
        self.assertEqual(status, 404)
        self.assertNotIn('registration_endpoint', metadata)


class TestHardening(OAuthFlowBase):
    def test_lockout_of_one_login_does_not_lock_another(self):
        # setup
        client_id = self.register()
        params = self.authorize_params(client_id, pkce_pair()[1])
        for _attempt in range(5):
            self.approve(params, login='someone-else', password='wrong')

        # do it
        status, _headers, _body = self.approve(params)

        # postcondition
        self.assertEqual(status, 302)

    def test_successful_login_clears_its_failures(self):
        # setup
        client_id = self.register()
        params = self.authorize_params(client_id, pkce_pair()[1])
        for _attempt in range(4):
            self.approve(params, password='wrong')
        self.approve(params)

        # do it
        for _attempt in range(4):
            self.approve(params, password='wrong')
        status, _headers, _body = self.approve(params)

        # postcondition
        self.assertEqual(status, 302)

    def test_failed_logins_are_kept_bounded(self):
        # setup
        client_id = self.register()
        params = self.authorize_params(client_id, pkce_pair()[1])

        # do it
        with patch.object(views, 'LOGIN_MAX_TRACKED', 10):
            for number in range(30):
                self.approve(params, login=f'guess-{number}-' + 'x' * 5000, password='wrong')

        # postcondition
        self.assertLessEqual(len(views.LOGIN_FAILURES), 10)
        self.assertTrue(all(len(key) < 200 for key in views.LOGIN_FAILURES))

    def test_list_fields_are_refused_not_a_server_error(self):
        # setup
        client_id = self.register()
        params = self.authorize_params(client_id, pkce_pair()[1])
        params['redirect_uri:list'] = params.pop('redirect_uri')

        # do it
        status, _headers, _body = self.http('GET', '/@oauth-authorize?' + urlencode(params))

        # postcondition
        self.assertEqual(status, 400)

    def test_consent_page_allows_only_the_redirect_origin_as_form_target(self):
        # setup
        client_id = self.register()
        params = self.authorize_params(client_id, pkce_pair()[1])

        # do it
        _status, headers, _body = self.http('GET', '/@oauth-authorize?' + urlencode(params))

        # postcondition
        self.assertIn("form-action 'self' https://claude.ai;", headers['Content-Security-Policy'])

    def test_token_parameters_in_the_query_string_are_refused(self):
        # do it
        status, _headers, data = self.form(
            '/@oauth-token', {'client_id': 'x'}, query='?grant_type=refresh_token&refresh_token=pmcp_x'
        )

        # postcondition
        self.assertEqual(status, 400)
        self.assertEqual(data['error'], 'invalid_request')

    def test_token_request_works_without_redirect_uri(self):
        # setup
        client_id = self.register()
        verifier, challenge = pkce_pair()
        _status, headers, _body = self.approve(self.authorize_params(client_id, challenge))
        code = parse_qs(urlsplit(headers['Location']).query)['code'][0]

        # do it
        status, _headers, data = self.token(
            grant_type='authorization_code', code=code, client_id=client_id, code_verifier=verifier
        )

        # postcondition
        self.assertEqual(status, 200, data)

    def test_pkce_verifier_must_use_the_rfc_characters(self):
        # setup
        verifier = 'a' * 42 + '!'
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()

        # do it, postcondition
        self.assertFalse(views.pkce_matches(verifier, challenge))
        self.assertTrue(views.pkce_matches('a' * 43, base64.urlsafe_b64encode(
            hashlib.sha256(b'a' * 43).digest()).rstrip(b'=').decode()))


class TestMcpOnContent(OAuthFlowBase):
    def setUp(self):
        super().setUp()
        from plone import api
        from plone.app.testing import SITE_OWNER_NAME, login, logout
        login(self.layer['app'], SITE_OWNER_NAME)
        if 'page' not in self.layer['portal']:
            api.content.create(container=self.layer['portal'], type='Document', id='page', title='Page')
        logout()
        transaction.commit()

    def test_anonymous_request_on_content_writes_nothing(self):
        # do it
        status, _headers, _data = self.json(
            'POST', '/page/@mcp', json.dumps({'jsonrpc': '2.0', 'method': 'ping', 'id': 1}),
            {'Content-Type': 'application/json', 'Authorization': 'Bearer pmcp_unknown'},
        )

        # postcondition
        from zope.annotation.interfaces import IAnnotations
        transaction.begin()
        self.assertEqual(status, 401)
        self.assertNotIn('interaktiv.mcpapi.oauth', IAnnotations(self.layer['portal']['page']))

    def test_token_works_on_content_too(self):
        # setup
        tokens = self.connect()

        # do it
        status, _headers, data = self.json(
            'POST', '/page/@mcp', json.dumps({'jsonrpc': '2.0', 'method': 'ping', 'id': 1}),
            {'Content-Type': 'application/json', 'Authorization': f"Bearer {tokens['access_token']}"},
        )

        # postcondition
        self.assertEqual(status, 200, data)


class TestHardeningSecondPass(OAuthFlowBase):
    def test_zope_root_users_cannot_connect(self):
        # setup
        from plone.app.testing import SITE_OWNER_NAME, SITE_OWNER_PASSWORD
        client_id = self.register()
        params = self.authorize_params(client_id, pkce_pair()[1])

        # do it
        status, headers, body = self.approve(params, login=SITE_OWNER_NAME, password=SITE_OWNER_PASSWORD)

        # postcondition
        self.assertEqual(status, 200)
        self.assertIsNone(headers['Location'])
        self.assertIn('role="alert"', body.decode())

    def test_a_locked_login_stays_locked_when_the_table_fills(self):
        # setup
        client_id = self.register()
        params = self.authorize_params(client_id, pkce_pair()[1])
        with patch.object(views, 'LOGIN_MAX_TRACKED', 10):
            for _attempt in range(5):
                self.approve(params, password='wrong')
            for number in range(30):
                self.approve(params, login=f'junk-{number}', password='wrong')

            # do it
            status, _headers, _body = self.approve(params)

        # postcondition
        self.assertEqual(status, 429)

    def test_malformed_resource_is_invalid_target_not_a_server_error(self):
        # do it
        status, _headers, data = self.token(
            grant_type='refresh_token', refresh_token='pmcp_x', client_id='x', resource='https://example.org:abc/x'
        )

        # postcondition
        self.assertEqual(status, 400)
        self.assertEqual(data['error'], 'invalid_target')

    def test_claude_origin_is_accepted(self):
        # setup
        tokens = self.connect()

        # do it
        status, _headers, _data = self.mcp(
            {'jsonrpc': '2.0', 'method': 'ping', 'id': 1}, tokens['access_token'], headers={'Origin': 'https://claude.ai'}
        )

        # postcondition
        self.assertEqual(status, 200)

    def test_flooding_the_lockout_does_not_lock_out_everyone(self):
        # setup
        client_id = self.register()
        params = self.authorize_params(client_id, pkce_pair()[1])
        with patch.object(views, 'LOGIN_MAX_TRACKED', 10):
            for number in range(25):
                for _attempt in range(5):
                    self.approve(params, login=f'junk-{number}', password='wrong')

            # do it
            status, _headers, _body = self.approve(params)

            # postcondition
            self.assertEqual(status, 302)
            self.assertLessEqual(len(views.LOGIN_FAILURES), 20)
