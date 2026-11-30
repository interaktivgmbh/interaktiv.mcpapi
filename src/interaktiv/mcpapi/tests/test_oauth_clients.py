import json
import threading
import unittest
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from interaktiv.mcpapi.oauth import clients
from interaktiv.mcpapi.oauth.clients import ClientError
from interaktiv.mcpapi.oauth.clients import fetch_client_metadata
from interaktiv.mcpapi.oauth.clients import redirect_allowed
from interaktiv.mcpapi.oauth.clients import resolve_client
from interaktiv.mcpapi.oauth.clients import validate_registration
from interaktiv.mcpapi.oauth.config import Settings
from interaktiv.mcpapi.oauth.store import OAuthStore
from interaktiv.mcpapi.testing import INTERAKTIV_MCPAPI_INTEGRATION_TESTING

CALLBACK = 'https://claude.ai/api/mcp/auth_callback'


def settings(**changes):
    values = {
        'enabled': True,
        'api_url': 'https://example.org/++api++',
        'issuer': 'https://example.org',
        'redirect_uris': (CALLBACK,),
        'client_ids': (),
        'dcr_enabled': True,
    }
    values.update(changes)
    return Settings(**values)


class FakeClaude(BaseHTTPRequestHandler):
    """Serves client metadata documents over plain http; the tests hand
    fetch_client_metadata an HTTPConnection in place of HTTPS."""

    def do_GET(self):
        port = self.server.server_address[1]
        own_id = f'https://127.0.0.1:{port}{self.path}'
        documents = {
            '/client': {'client_id': own_id, 'client_name': 'Claude', 'redirect_uris': [CALLBACK]},
            '/other-id': {'client_id': 'https://evil.example/client', 'client_name': 'X', 'redirect_uris': [CALLBACK]},
            '/no-redirects': {'client_id': own_id, 'client_name': 'Claude'},
        }

        # A redirect and a 404 carry a valid document: only the status may refuse them.
        if self.path in ('/moved', '/missing'):
            body = json.dumps({'client_id': own_id, 'client_name': 'Claude', 'redirect_uris': [CALLBACK]}).encode()
            self.send_response(302 if self.path == '/moved' else 404)
            self.send_header('Location', '/client')
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if self.path == '/huge':
            body = json.dumps({'client_id': own_id, 'padding': 'x' * 100_000}).encode()
        elif self.path in documents:
            body = json.dumps(documents[self.path]).encode()
        else:
            self.send_response(404)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return

        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class TestRedirectAllowed(unittest.TestCase):
    def test_redirect_allowed(self):
        allowed = (CALLBACK, 'http://localhost/callback', 'http://127.0.0.1/callback', 'http://[::1]/callback')
        cases = {
            CALLBACK: True,
            CALLBACK + '?x=1': False,
            'https://claude.ai/api/mcp/auth_callback/': False,
            'https://evil.example/api/mcp/auth_callback': False,
            'http://claude.ai/api/mcp/auth_callback': False,
            'http://localhost:3118/callback': True,
            'http://127.0.0.1:50000/callback': True,
            'http://localhost:3118/other': False,
            'https://localhost:3118/callback': False,
            'http://localhost.evil.example:3118/callback': False,
            'https://claude.ai:8443/api/mcp/auth_callback': False,
            # authority tricks: browsers end the host at the backslash, Python at the @
            'http://evil.example\\%41@localhost:1234/callback': False,
            'http://evil.example\\%41 *;@localhost:1234/callback': False,
            'http://user@localhost:3118/callback': False,
            'http://localhost:3118/callback#x': False,
            'http://localhost:3118/call%62ack': False,
            'http://localhost:3118/callback ': False,
            'http://localhost:abc/callback': False,
            'http://[::1]:5000/callback': False,
        }
        for uri, expected in cases.items():
            with self.subTest(uri=uri):
                self.assertEqual(redirect_allowed(uri, allowed), expected)


class TestValidateRegistration(unittest.TestCase):
    def test_validate_registration__keeps_name_and_allowed_redirects(self):
        # do it
        metadata = validate_registration(
            {'client_name': 'Claude', 'redirect_uris': [CALLBACK], 'token_endpoint_auth_method': 'none'},
            settings(),
        )

        # postcondition
        self.assertEqual(metadata['client_name'], 'Claude')
        self.assertEqual(metadata['redirect_uris'], [CALLBACK])
        self.assertEqual(metadata['token_endpoint_auth_method'], 'none')

    def test_validate_registration__strips_control_characters_from_the_name(self):
        # do it
        metadata = validate_registration({'client_name': 'A\r\nB', 'redirect_uris': [CALLBACK]}, settings())

        # postcondition
        self.assertEqual(metadata['client_name'], 'A B')

    def test_validate_registration__refuses_a_foreign_redirect(self):
        # do it, postcondition
        with self.assertRaises(ClientError) as raised:
            validate_registration({'redirect_uris': [CALLBACK, 'https://evil.example/cb']}, settings())

        self.assertEqual(raised.exception.error, 'invalid_redirect_uri')

    def test_validate_registration__refuses_missing_redirects(self):
        for body in ({}, {'redirect_uris': []}, {'redirect_uris': 'https://claude.ai'}):
            with self.subTest(body=body):
                with self.assertRaises(ClientError):
                    validate_registration(body, settings())

    def test_validate_registration__refuses_confidential_clients(self):
        # do it, postcondition
        with self.assertRaises(ClientError) as raised:
            validate_registration(
                {'redirect_uris': [CALLBACK], 'token_endpoint_auth_method': 'client_secret_basic'},
                settings(),
            )

        self.assertEqual(raised.exception.error, 'invalid_client_metadata')


class TestFetchClientMetadata(unittest.TestCase):
    # zope.testrunner skips setUpClass, so every test gets its own server
    def setUp(self):
        clients.CIMD_CACHE.clear()
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), FakeClaude)
        self.base = f'https://127.0.0.1:{self.server.server_address[1]}'
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def fetch(self, path, allowed=None):
        client_id = self.base + path
        return fetch_client_metadata(
            client_id, allowed if allowed is not None else (client_id,), connection_class=HTTPConnection
        )

    def test_fetch_client_metadata__returns_the_document(self):
        # do it
        metadata = self.fetch('/client')

        # postcondition
        self.assertEqual(metadata['client_name'], 'Claude')
        self.assertEqual(metadata['redirect_uris'], [CALLBACK])

    def test_fetch_client_metadata__refuses_an_id_not_on_the_list(self):
        # setup: same host, other path or port
        for allowed in (('https://claude.ai/oauth/client',), (self.base + '/other',)):
            with self.subTest(allowed=allowed):
                # do it, postcondition
                with self.assertRaises(ClientError):
                    self.fetch('/client', allowed=allowed)

    def test_fetch_client_metadata__remembers_a_failure_for_a_while(self):
        # setup
        with self.assertRaises(ClientError):
            self.fetch('/missing')

        # do it, postcondition: no second download
        with patch.object(clients, '_download', side_effect=AssertionError('fetched again')):
            with self.assertRaises(ClientError):
                self.fetch('/missing')

    def test_fetch_client_metadata__strips_control_characters_from_the_name(self):
        # setup
        clients.CIMD_CACHE.clear()

        # do it
        with patch.object(clients, '_download', return_value=json.dumps({
            'client_id': self.base + '/client',
            'client_name': 'Claude\nINFO forged log line',
            'redirect_uris': [CALLBACK],
        }).encode()):
            metadata = self.fetch('/client')

        # postcondition
        self.assertEqual(metadata['client_name'], 'Claude INFO forged log line')

    def test_fetch_client_metadata__refuses_plain_http(self):
        # do it, postcondition
        with self.assertRaises(ClientError):
            fetch_client_metadata('http://127.0.0.1/client', ('http://127.0.0.1/client',))

    def test_fetch_client_metadata__refuses_a_document_for_another_id(self):
        # do it, postcondition
        with self.assertRaises(ClientError):
            self.fetch('/other-id')

    def test_fetch_client_metadata__refuses_a_document_without_redirects(self):
        # do it, postcondition
        with self.assertRaises(ClientError):
            self.fetch('/no-redirects')

    def test_fetch_client_metadata__does_not_follow_redirects(self):
        # do it, postcondition
        with self.assertRaises(ClientError):
            self.fetch('/moved')

    def test_fetch_client_metadata__refuses_a_huge_document(self):
        # do it, postcondition
        with self.assertRaises(ClientError):
            self.fetch('/huge')

    def test_fetch_client_metadata__refuses_a_missing_document(self):
        # do it, postcondition
        with self.assertRaises(ClientError):
            self.fetch('/missing')

    def test_fetch_client_metadata__caches_the_document(self):
        # setup
        self.fetch('/client')

        # do it
        with patch.object(clients, '_download', side_effect=AssertionError('fetched again')):
            metadata = self.fetch('/client')

        # postcondition
        self.assertEqual(metadata['client_name'], 'Claude')


class TestResolveClient(unittest.TestCase):
    layer = INTERAKTIV_MCPAPI_INTEGRATION_TESTING

    def test_resolve_client__finds_a_registered_client(self):
        # setup
        store = OAuthStore(self.layer['portal'])
        client_id = store.add_client({'client_name': 'Claude', 'redirect_uris': [CALLBACK]})

        # do it
        client = resolve_client(client_id, store, settings())

        # postcondition
        self.assertEqual(client['client_name'], 'Claude')

    def test_resolve_client__refuses_an_unknown_client(self):
        # setup
        store = OAuthStore(self.layer['portal'])

        # do it, postcondition
        with self.assertRaises(ClientError):
            resolve_client('unknown', store, settings())

    def test_resolve_client__fetches_a_url_client_id(self):
        # setup
        store = OAuthStore(self.layer['portal'])
        document = {'client_id': 'https://claude.ai/client', 'client_name': 'Claude', 'redirect_uris': [CALLBACK]}

        # do it
        with patch.object(clients, 'fetch_client_metadata', return_value=document) as fetch:
            client = resolve_client('https://claude.ai/client', store, settings(client_ids=('https://claude.ai/client',)))

        # postcondition
        fetch.assert_called_once_with('https://claude.ai/client', ('https://claude.ai/client',))
        self.assertEqual(client['client_name'], 'Claude')

    def test_resolve_client__ignores_registered_clients_when_registration_is_off(self):
        # setup
        store = OAuthStore(self.layer['portal'])
        client_id = store.add_client({'client_name': 'Claude', 'redirect_uris': [CALLBACK]})

        # do it, postcondition
        with self.assertRaises(ClientError):
            resolve_client(client_id, store, settings(dcr_enabled=False))
