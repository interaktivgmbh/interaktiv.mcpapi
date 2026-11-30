import unittest
from unittest.mock import patch

from interaktiv.mcpapi.oauth import store as store_module
from interaktiv.mcpapi.oauth.store import OAuthStore
from interaktiv.mcpapi.testing import INTERAKTIV_MCPAPI_INTEGRATION_TESTING

RESOURCE = 'https://example.org/++api++/@mcp'
CALLBACK = 'https://claude.ai/api/mcp/auth_callback'


class Clock:
    def __init__(self, start=1_000_000):
        self.time = start

    def __call__(self):
        return self.time


class TestOAuthStore(unittest.TestCase):
    layer = INTERAKTIV_MCPAPI_INTEGRATION_TESTING

    def setUp(self):
        self.portal = self.layer['portal']
        self.clock = Clock()
        patcher = patch.object(store_module, 'now', self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.store = OAuthStore(self.portal)

    def issue(self, user_id='editor'):
        return self.store.issue_tokens(client_id='client-a', user_id=user_id, scope='mcp', resource=RESOURCE)

    def test_add_client__returns_an_id_the_store_finds_again(self):
        # do it
        client_id = self.store.add_client({'client_name': 'Claude', 'redirect_uris': [CALLBACK]})

        # postcondition
        self.assertEqual(self.store.get_client(client_id)['client_name'], 'Claude')
        self.assertIsNone(self.store.get_client('unknown'))

    def test_redeem_code__works_once(self):
        # setup
        code = self.store.issue_code(
            client_id='client-a',
            redirect_uri=CALLBACK,
            user_id='editor',
            code_challenge='challenge',
            scope='mcp',
            resource=RESOURCE,
        )

        # do it
        first = self.store.redeem_code(code)
        second = self.store.redeem_code(code)

        # postcondition
        self.assertEqual(first['user_id'], 'editor')
        self.assertEqual(first['redirect_uri'], CALLBACK)
        self.assertIsNone(second)

    def test_redeem_code__expires_after_a_minute(self):
        # setup
        code = self.store.issue_code(
            client_id='client-a',
            redirect_uri=CALLBACK,
            user_id='editor',
            code_challenge='challenge',
            scope='mcp',
            resource=RESOURCE,
        )
        self.clock.time += 61

        # do it, postcondition
        self.assertIsNone(self.store.redeem_code(code))

    def test_validate_access__knows_the_user_until_the_token_expires(self):
        # setup
        tokens = self.issue()

        # do it, postcondition
        self.assertEqual(tokens['expires_in'], 3600)
        self.assertEqual(self.store.validate_access(tokens['access_token'])['user_id'], 'editor')
        self.clock.time += 3601
        self.assertIsNone(self.store.validate_access(tokens['access_token']))

    def test_validate_access__refuses_unknown_tokens_and_refresh_tokens(self):
        # setup
        tokens = self.issue()

        # do it, postcondition
        self.assertIsNone(self.store.validate_access('pmcp_unknown'))
        self.assertIsNone(self.store.validate_access(tokens['refresh_token']))

    def test_tokens_are_stored_only_as_hashes(self):
        # setup
        tokens = self.issue()

        # do it
        stored = repr(dict(self.store._data['access'])) + repr(dict(self.store._data['refresh']))

        # postcondition
        self.assertNotIn(tokens['access_token'], stored)
        self.assertNotIn(tokens['refresh_token'], stored)

    def test_refresh__rotates_the_refresh_token(self):
        # setup
        tokens = self.issue()

        # do it
        renewed = self.store.refresh(tokens['refresh_token'], client_id='client-a')

        # postcondition
        self.assertNotEqual(renewed['refresh_token'], tokens['refresh_token'])
        self.assertEqual(self.store.validate_access(renewed['access_token'])['user_id'], 'editor')

    def test_refresh__refuses_another_client(self):
        # setup
        tokens = self.issue()

        # do it, postcondition
        self.assertIsNone(self.store.refresh(tokens['refresh_token'], client_id='client-b'))

    def test_refresh__reuse_of_a_rotated_token_revokes_the_whole_grant(self):
        # setup
        tokens = self.issue()
        renewed = self.store.refresh(tokens['refresh_token'], client_id='client-a')

        # do it
        replayed = self.store.refresh(tokens['refresh_token'], client_id='client-a')

        # postcondition
        self.assertIsNone(replayed)
        self.assertIsNone(self.store.validate_access(renewed['access_token']))
        self.assertIsNone(self.store.refresh(renewed['refresh_token'], client_id='client-a'))

    def test_refresh__expires_after_thirty_days(self):
        # setup
        tokens = self.issue()
        self.clock.time += 30 * 24 * 3600 + 1

        # do it, postcondition
        self.assertIsNone(self.store.refresh(tokens['refresh_token'], client_id='client-a'))

    def test_revoke_grant__ends_access_and_refresh(self):
        # setup
        tokens = self.issue()
        grant_id = self.store.validate_access(tokens['access_token'])['grant_id']

        # do it
        self.store.revoke_grant(grant_id)

        # postcondition
        self.assertIsNone(self.store.validate_access(tokens['access_token']))
        self.assertIsNone(self.store.refresh(tokens['refresh_token'], client_id='client-a'))
        self.assertEqual(self.store.grants(), [])

    def test_grants__lists_one_entry_per_connection(self):
        # setup
        tokens = self.issue(user_id='editor')
        self.issue(user_id='other')
        self.store.refresh(tokens['refresh_token'], client_id='client-a')

        # do it
        grants = self.store.grants()

        # postcondition
        self.assertEqual(sorted(grant['user_id'] for grant in grants), ['editor', 'other'])

    def test_expired_entries_are_cleaned_up_on_the_next_issue(self):
        # setup
        self.issue()
        self.clock.time += 31 * 24 * 3600

        # do it
        self.issue(user_id='later')

        # postcondition
        self.assertEqual(len(self.store._data['access']), 1)
        self.assertEqual(len(self.store._data['refresh']), 1)
        self.assertEqual([grant['user_id'] for grant in self.store.grants()], ['later'])
