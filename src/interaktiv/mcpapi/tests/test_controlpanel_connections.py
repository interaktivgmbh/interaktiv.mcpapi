import os
import unittest
from unittest.mock import patch

from plone import api
from plone.app.testing import TEST_USER_ID, setRoles
from plone.protect.authenticator import createToken
from zExceptions import Forbidden

from interaktiv.mcpapi.oauth.store import OAuthStore
from interaktiv.mcpapi.testing import INTERAKTIV_MCPAPI_INTEGRATION_TESTING

RESOURCE = 'https://example.org/++api++/@mcp'


class TestConnections(unittest.TestCase):
    layer = INTERAKTIV_MCPAPI_INTEGRATION_TESTING

    def setUp(self):
        self.portal = self.layer['portal']
        self.request = self.layer['request']
        setRoles(self.portal, TEST_USER_ID, ['Manager'])
        self.store = OAuthStore(self.portal)
        client_id = self.store.add_client({'client_name': 'Claude', 'redirect_uris': []})
        self.tokens = self.store.issue_tokens(client_id=client_id, user_id=TEST_USER_ID, scope='mcp', resource=RESOURCE)
        self.store.issue_tokens(
            client_id='https://claude.ai/oauth/client', user_id='someone', scope='mcp', resource=RESOURCE
        )
        self.view = api.content.get_view(name='mcp-api-settings', context=self.portal, request=self.request)

    def revoke_request(self, grant_id, token=True):
        self.request['REQUEST_METHOD'] = 'POST'
        self.request.form.update({'form.revoke': '1', 'grant_id': grant_id})
        if token:
            self.request.form['_authenticator'] = createToken()

    def test_get_connections__names_user_and_client(self):
        # do it
        connections = self.view.get_connections()

        # postcondition
        self.assertEqual(
            sorted((connection['user'], connection['client']) for connection in connections),
            [('someone', 'claude.ai'), (TEST_USER_ID, 'Claude')],
        )

    def test_revoke__ends_the_connection(self):
        # setup
        grant_id = self.store.validate_access(self.tokens['access_token'])['grant_id']
        self.revoke_request(grant_id)

        # do it
        self.view()

        # postcondition
        self.assertIsNone(self.store.validate_access(self.tokens['access_token']))
        self.assertEqual(len(self.view.get_connections()), 1)

    def test_revoke__needs_the_authenticator(self):
        # setup
        grant_id = self.store.validate_access(self.tokens['access_token'])['grant_id']
        self.revoke_request(grant_id, token=False)

        # do it, postcondition
        with self.assertRaises(Forbidden):
            self.view()

        self.assertIsNotNone(self.store.validate_access(self.tokens['access_token']))

    def test_page__lists_connections_when_oauth_is_on(self):
        # do it
        with patch.dict(os.environ, {'MCPAPI_OAUTH': '1'}):
            page = self.view()

        # postcondition
        self.assertIn('Claude', page)
        self.assertIn('claude.ai', page)
        self.assertEqual(page.count('name="grant_id"'), 2)


class TestUserDeletion(unittest.TestCase):
    layer = INTERAKTIV_MCPAPI_INTEGRATION_TESTING

    def test_deleting_a_user_ends_their_connections(self):
        # setup
        portal = self.layer['portal']
        setRoles(portal, TEST_USER_ID, ['Manager'])
        user = api.user.create(email='leaving@example.org', username='leaving', password='a-Long-password-1')
        store = OAuthStore(portal)
        tokens = store.issue_tokens(client_id='client', user_id=user.getId(), scope='mcp', resource=RESOURCE)

        # do it
        api.user.delete(user=user)

        # postcondition
        self.assertIsNone(OAuthStore(portal).validate_access(tokens['access_token']))
