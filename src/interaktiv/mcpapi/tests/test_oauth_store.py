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
        purge = patch.dict(store_module._LAST_PURGE, {'time': 0})
        purge.start()
        self.addCleanup(purge.stop)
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
        self.clock.time += store_module.REFRESH_GRACE_SECONDS + 1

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

    def test_grant_for_token__finds_the_connection_by_either_token(self):
        # setup
        tokens = self.issue()
        grant_id = self.store.validate_access(tokens['access_token'])['grant_id']

        # do it, postcondition
        self.assertEqual(self.store.grant_for_token(tokens['access_token'])['grant_id'], grant_id)
        self.assertEqual(self.store.grant_for_token(tokens['refresh_token'])['grant_id'], grant_id)

    def test_grant_for_token__finds_it_after_the_access_token_expired(self):
        # A client logging out may hold only an expired access token.
        tokens = self.issue()
        self.clock.time += 2 * 3600

        # do it, postcondition
        self.assertIsNotNone(self.store.grant_for_token(tokens['access_token']))

    def test_grant_for_token__unknown_or_revoked_is_none(self):
        # setup
        tokens = self.issue()
        self.store.revoke_grant(self.store.validate_access(tokens['access_token'])['grant_id'])

        # do it, postcondition
        self.assertIsNone(self.store.grant_for_token('pmcp_unknown'))
        self.assertIsNone(self.store.grant_for_token(tokens['refresh_token']))
        self.assertIsNone(OAuthStore(self.layer['portal']).grant_for_token(''))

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

    def test_reading_does_not_create_the_store(self):
        # setup
        from zope.annotation.interfaces import IAnnotations
        annotations = IAnnotations(self.portal)
        annotations.pop(store_module.ANNOTATION_KEY, None)

        # do it
        OAuthStore(self.portal).validate_access('pmcp_unknown')
        OAuthStore(self.portal).grants()

        # postcondition
        self.assertNotIn(store_module.ANNOTATION_KEY, annotations)

    def test_grant_keeps_where_the_user_comes_from(self):
        # setup
        tokens = self.store.issue_tokens(
            client_id='client-a', user_id='admin', user_source='root', scope='mcp', resource=RESOURCE
        )

        # do it
        record = self.store.validate_access(tokens['access_token'])

        # postcondition
        self.assertEqual((record['user_id'], record['user_source']), ('admin', 'root'))

    def test_refresh__ends_the_previous_access_token(self):
        # setup
        tokens = self.issue()

        # do it
        self.store.refresh(tokens['refresh_token'], client_id='client-a')

        # postcondition
        self.assertIsNone(self.store.validate_access(tokens['access_token']))

    def test_refresh__a_retry_within_seconds_is_not_taken_for_theft(self):
        # setup
        tokens = self.issue()
        self.store.refresh(tokens['refresh_token'], client_id='client-a')
        self.clock.time += 5

        # do it
        retry = self.store.refresh(tokens['refresh_token'], client_id='client-a')

        # postcondition
        self.assertIsNotNone(retry)
        self.assertEqual(self.store.validate_access(retry['access_token'])['user_id'], 'editor')
        self.assertIsNotNone(self.store.refresh(retry['refresh_token'], client_id='client-a'))

    def test_refresh__reuse_after_the_grace_period_still_revokes(self):
        # setup
        tokens = self.issue()
        renewed = self.store.refresh(tokens['refresh_token'], client_id='client-a')
        self.clock.time += store_module.REFRESH_GRACE_SECONDS + 1

        # do it
        replayed = self.store.refresh(tokens['refresh_token'], client_id='client-a')

        # postcondition
        self.assertIsNone(replayed)
        self.assertIsNone(self.store.validate_access(renewed['access_token']))

    def test_redeem_code__replay_revokes_the_tokens_it_gave(self):
        # setup
        code = self.store.issue_code(
            client_id='client-a', redirect_uri=CALLBACK, user_id='editor', user_source='portal',
            code_challenge='challenge', scope='mcp', resource=RESOURCE,
        )
        record = self.store.redeem_code(code)
        tokens = self.store.issue_tokens(
            client_id='client-a', user_id='editor', user_source='portal', scope='mcp', resource=RESOURCE
        )
        self.store.bind_code(code, self.store.validate_access(tokens['access_token'])['grant_id'])

        # do it
        replay = self.store.redeem_code(code)

        # postcondition
        self.assertEqual(record['user_source'], 'portal')
        self.assertIsNone(replay)
        self.assertIsNone(self.store.validate_access(tokens['access_token']))

    def test_refresh__cleans_up_expired_entries_too(self):
        # setup
        tokens = self.issue()
        for _hour in range(3):
            self.clock.time += 3600
            tokens = self.store.refresh(tokens['refresh_token'], client_id='client-a')
        self.clock.time += store_module.REFRESH_GRACE_SECONDS + 1

        # do it
        self.store.refresh(tokens['refresh_token'], client_id='client-a')

        # postcondition
        self.assertEqual(len(self.store._data['access']), 1)
        self.assertLessEqual(len(self.store._data['refresh']), 2)

    def test_revoke_user__ends_all_connections_of_that_user(self):
        # setup
        tokens = self.issue(user_id='editor')
        other = self.issue(user_id='other')

        # do it
        self.store.revoke_user('editor')

        # postcondition
        self.assertIsNone(self.store.validate_access(tokens['access_token']))
        self.assertIsNotNone(self.store.validate_access(other['access_token']))


class TestRefreshTheft(unittest.TestCase):

    layer = INTERAKTIV_MCPAPI_INTEGRATION_TESTING

    def setUp(self):
        self.clock = Clock()
        patcher = patch.object(store_module, 'now', self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.store = OAuthStore(self.layer['portal'])
        self.tokens = self.store.issue_tokens(client_id='client-a', user_id='editor', scope='mcp', resource=RESOURCE)

    def refresh(self, token):
        return self.store.refresh(token, client_id='client-a')

    def test_theft_is_noticed_even_after_several_rotations(self):
        # setup
        stolen = self.refresh(self.tokens['refresh_token'])
        self.clock.time += 60
        stolen = self.refresh(stolen['refresh_token'])
        self.clock.time += 3600

        # do it
        result = self.refresh(self.tokens['refresh_token'])

        # postcondition
        self.assertIsNone(result)
        self.assertIsNone(self.store.validate_access(stolen['access_token']))
        self.assertEqual(self.store.grants(), [])

    def test_a_retry_in_the_grace_period_replaces_the_pair_it_replaces(self):
        # setup
        first = self.refresh(self.tokens['refresh_token'])
        self.clock.time += 5

        # do it
        retry = self.refresh(self.tokens['refresh_token'])

        # postcondition
        self.assertIsNone(self.store.validate_access(first['access_token']))
        self.assertIsNotNone(self.store.validate_access(retry['access_token']))
        self.assertIsNotNone(self.refresh(retry['refresh_token']))

    def test_retries_are_limited(self):
        # setup
        for _retry in range(store_module.MAX_REFRESH_RETRIES + 1):
            self.refresh(self.tokens['refresh_token'])

        # do it
        third = self.refresh(self.tokens['refresh_token'])

        # postcondition
        self.assertIsNone(third)
        self.assertEqual(self.store.grants(), [])

    def test_no_retry_once_the_new_token_was_used(self):
        # setup
        first = self.refresh(self.tokens['refresh_token'])
        self.refresh(first['refresh_token'])

        # do it
        replay = self.refresh(self.tokens['refresh_token'])

        # postcondition
        self.assertIsNone(replay)
        self.assertEqual(self.store.grants(), [])

    def test_connections_per_user_and_client_are_capped(self):
        # do it
        for _connection in range(store_module.MAX_GRANTS_PER_USER_CLIENT + 3):
            self.clock.time += 1
            latest = self.store.issue_tokens(client_id='client-a', user_id='editor', scope='mcp', resource=RESOURCE)

        # postcondition
        self.assertEqual(len(self.store.grants()), store_module.MAX_GRANTS_PER_USER_CLIENT)
        self.assertIsNotNone(self.store.validate_access(latest['access_token']))
        self.assertIsNone(self.store.validate_access(self.tokens['access_token']))

    def test_a_retry_by_a_thief_is_noticed_when_the_client_comes_back(self):
        # setup
        client = self.refresh(self.tokens['refresh_token'])
        thief = self.refresh(self.tokens['refresh_token'])
        self.clock.time += 3600

        # do it
        result = self.refresh(client['refresh_token'])

        # postcondition
        self.assertIsNone(result)
        self.assertIsNone(self.refresh(thief['refresh_token']))
        self.assertEqual(self.store.grants(), [])

    def test_a_slow_retry_within_two_minutes_still_counts_as_retry(self):
        # setup
        self.refresh(self.tokens['refresh_token'])
        self.clock.time += 100

        # do it
        retry = self.refresh(self.tokens['refresh_token'])

        # postcondition
        self.assertIsNotNone(retry)

    def test_endless_refreshing_ends_the_connection(self):
        # setup
        tokens = self.tokens

        # do it
        with patch.object(store_module, 'MAX_SPENT_PER_GRANT', 5):
            for _round in range(6):
                self.clock.time += 200
                tokens = self.refresh(tokens['refresh_token']) or tokens

        # postcondition
        self.assertEqual(self.store.grants(), [])

    def test_data_without_the_spent_tree_does_not_crash(self):
        # setup
        del self.store._data['rotated']
        store = OAuthStore(self.layer['portal'])

        # do it, postcondition
        self.assertIsNone(store.refresh('pmcp_unknown', client_id='client-a'))
