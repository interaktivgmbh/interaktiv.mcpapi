"""Persistent state of the OAuth authorization server: registered clients,
authorization codes, access and refresh tokens and the grants they belong to.

Codes and tokens are stored only as SHA-256 hashes; whoever reads the
database cannot use them. A grant is one connection of one user with one
client: it lists its tokens, and revoking it ends them. The store lives on
the portal and is only created by the first write, so reads by anonymous
requests never write to the database.
"""

import hashlib
import secrets
import time

from BTrees.OOBTree import OOBTree
from persistent.mapping import PersistentMapping
from zope.annotation.interfaces import IAnnotations

from interaktiv.mcpapi.oauth import ACCESS_TTL_SECONDS
from interaktiv.mcpapi.oauth import CODE_TTL_SECONDS
from interaktiv.mcpapi.oauth import REFRESH_TTL_SECONDS
from interaktiv.mcpapi.oauth import TOKEN_PREFIX

ANNOTATION_KEY = 'interaktiv.mcpapi.oauth'
TREES = ('clients', 'codes', 'access', 'refresh', 'grants')
CLIENT_TTL_SECONDS = 90 * 24 * 3600
# A client that retries a refresh (timeout, conflict retry) is no thief.
REFRESH_GRACE_SECONDS = 30
PURGE_INTERVAL_SECONDS = 300
_LAST_PURGE = {'time': 0}


def now():
    return int(time.time())


def new_secret():
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


class OAuthStore:

    def __init__(self, portal):
        self._annotations = IAnnotations(portal)
        self._data = self._annotations.get(ANNOTATION_KEY)

    def _tree(self, name):
        """For reading: an empty dict while nothing was written yet."""
        return self._data[name] if self._data is not None else {}

    def _writable(self):
        if self._data is None:
            self._data = self._annotations[ANNOTATION_KEY] = PersistentMapping()

        for name in TREES:
            if name not in self._data:
                self._data[name] = OOBTree()

        return self._data

    # clients

    def add_client(self, metadata):
        data = self._writable()
        client_id = secrets.token_urlsafe(16)
        data['clients'][client_id] = dict(metadata, client_id=client_id, created=now())
        return client_id

    def get_client(self, client_id):
        client = self._tree('clients').get(client_id)
        return dict(client) if client is not None else None

    def client_count(self):
        return len(self._tree('clients'))

    def remove_expired_clients(self):
        clients = self._writable()['clients']
        cutoff = now() - CLIENT_TTL_SECONDS
        in_use = {grant['client_id'] for grant in self._data['grants'].values()}

        for client_id in [key for key, client in clients.items() if client['created'] < cutoff and key not in in_use]:
            del clients[client_id]

    # authorization codes

    def issue_code(self, client_id, redirect_uri, user_id, code_challenge, scope, resource, user_source='portal'):
        data = self._writable()
        self._purge()
        code = new_secret()
        data['codes'][digest(code)] = {
            'client_id': client_id,
            'redirect_uri': redirect_uri,
            'user_id': user_id,
            'user_source': user_source,
            'code_challenge': code_challenge,
            'scope': scope,
            'resource': resource,
            'expires': now() + CODE_TTL_SECONDS,
            'redeemed': False,
            'grant_id': None,
        }
        return code

    def redeem_code(self, code):
        """The code's record, once. A second use revokes what the first gave
        (RFC 6749 section 4.1.2); the redeemed code stays until it expires."""
        codes = self._tree('codes')
        key = digest(code)
        record = codes.get(key)

        if record is None or record['expires'] < now():
            return None

        if record['redeemed']:
            if record['grant_id']:
                self.revoke_grant(record['grant_id'])
            return None

        self._writable()['codes'][key] = dict(record, redeemed=True)
        return dict(record)

    def bind_code(self, code, grant_id):
        codes = self._writable()['codes']
        key = digest(code)

        if key in codes:
            codes[key] = dict(codes[key], grant_id=grant_id)

    # tokens

    def issue_tokens(self, client_id, user_id, scope, resource, user_source='portal'):
        data = self._writable()
        self._purge()
        grant_id = secrets.token_urlsafe(16)
        data['grants'][grant_id] = {
            'grant_id': grant_id,
            'client_id': client_id,
            'user_id': user_id,
            'user_source': user_source,
            'scope': scope,
            'resource': resource,
            'created': now(),
            'refreshed': None,
            'access': (),
            'refresh': (),
        }
        return self._tokens_for(grant_id)

    def refresh(self, refresh_token, client_id):
        key = digest(refresh_token)
        record = self._tree('refresh').get(key)

        if record is None or record['client_id'] != client_id or record['expires'] < now():
            return None

        grant = self._tree('grants').get(record['grant_id'])

        if grant is None:
            return None

        data = self._writable()

        if record['used_at'] is not None:
            if now() - record['used_at'] <= REFRESH_GRACE_SECONDS:
                return self._tokens_for(grant['grant_id'])

            # A rotated refresh token came back: someone else may hold a copy.
            self.revoke_grant(grant['grant_id'])
            return None

        # Only the token rotated now stays known, for the grace period and to
        # recognise its reuse; older rotated ones and the old access tokens go.
        for old in grant['refresh']:
            if old != key and data['refresh'].get(old, {}).get('used_at') is not None:
                data['refresh'].pop(old, None)
        for old in grant['access']:
            data['access'].pop(old, None)

        data['refresh'][key] = dict(record, used_at=now())
        data['grants'][grant['grant_id']] = dict(
            grant,
            refreshed=now(),
            access=(),
            refresh=tuple(token for token in grant['refresh'] if token in data['refresh']),
        )

        tokens = self._tokens_for(grant['grant_id'])

        if now() - _LAST_PURGE['time'] >= PURGE_INTERVAL_SECONDS:
            self._purge()

        return tokens

    def validate_access(self, access_token):
        record = self._tree('access').get(digest(access_token))

        if record is None or record['expires'] < now():
            return None

        if record['grant_id'] not in self._tree('grants'):
            return None

        return dict(record)

    # grants

    def grants(self):
        return sorted((dict(grant) for grant in self._tree('grants').values()), key=lambda grant: grant['created'])

    def revoke_grant(self, grant_id):
        if self._data is None:
            return

        grant = self._data['grants'].pop(grant_id, None)

        if grant is None:
            return

        for key in grant['access']:
            self._data['access'].pop(key, None)
        for key in grant['refresh']:
            self._data['refresh'].pop(key, None)

    def revoke_user(self, user_id):
        for grant in self.grants():
            if grant['user_id'] == user_id:
                self.revoke_grant(grant['grant_id'])

    # internals

    def _tokens_for(self, grant_id):
        data = self._data
        grant = data['grants'][grant_id]
        access_token = new_secret()
        refresh_token = new_secret()
        access_key = digest(access_token)
        refresh_key = digest(refresh_token)
        issued = now()

        data['access'][access_key] = {
            'grant_id': grant_id,
            'client_id': grant['client_id'],
            'user_id': grant['user_id'],
            'user_source': grant['user_source'],
            'scope': grant['scope'],
            'resource': grant['resource'],
            'expires': issued + ACCESS_TTL_SECONDS,
        }
        data['refresh'][refresh_key] = {
            'grant_id': grant_id,
            'client_id': grant['client_id'],
            'expires': issued + REFRESH_TTL_SECONDS,
            'used_at': None,
        }
        data['grants'][grant_id] = dict(
            grant,
            access=grant['access'] + (access_key,),
            refresh=grant['refresh'] + (refresh_key,),
        )

        return {
            'access_token': access_token,
            'refresh_token': refresh_token,
            'expires_in': ACCESS_TTL_SECONDS,
            'scope': grant['scope'],
        }

    def _purge(self):
        data = self._data
        current = now()
        _LAST_PURGE['time'] = current

        for name in ('codes', 'access', 'refresh'):
            tree = data[name]
            for key in [key for key, record in tree.items() if record['expires'] < current]:
                del tree[key]

        for grant in list(data['grants'].values()):
            live_access = [key for key in grant['access'] if key in data['access']]
            live_refresh = [key for key in grant['refresh'] if key in data['refresh']]
            unused_refresh = [key for key in live_refresh if data['refresh'][key]['used_at'] is None]

            if not live_access and not unused_refresh:
                self.revoke_grant(grant['grant_id'])
            elif (tuple(live_access), tuple(live_refresh)) != (grant['access'], grant['refresh']):
                data['grants'][grant['grant_id']] = dict(
                    grant, access=tuple(live_access), refresh=tuple(live_refresh)
                )
