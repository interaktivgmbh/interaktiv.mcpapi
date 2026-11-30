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
TREES = ('clients', 'codes', 'access', 'refresh', 'rotated', 'grants')
CLIENT_TTL_SECONDS = 90 * 24 * 3600
# A client that retries a refresh (timeout, conflict retry) is no thief.
REFRESH_GRACE_SECONDS = 120
MAX_REFRESH_RETRIES = 3
MAX_GRANTS_PER_USER_CLIENT = 5
# Hourly refreshes for the 30 days spent tokens are kept stay well below this.
MAX_SPENT_PER_GRANT = 1000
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
        return self._data.get(name, {}) if self._data is not None else {}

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
        if not 0 <= now() - _LAST_PURGE['time'] < PURGE_INTERVAL_SECONDS:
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
        if not 0 <= now() - _LAST_PURGE['time'] < PURGE_INTERVAL_SECONDS:
            self._purge()
        self._cap_grants(client_id, user_id)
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
        return self._tokens_for(grant_id)[0]

    def refresh(self, refresh_token, client_id):
        """New tokens for a live refresh token, which is then spent.

        A spent token stays known for as long as it would have lived. Shown
        again it means someone else holds a copy, and the connection ends.
        Only a few times, within two minutes and before its successor was
        used, does it count as a retry; then it replaces that successor, which
        is spent from then on, so whoever holds it gives themselves away."""
        key = digest(refresh_token)
        live = self._tree('refresh').get(key)

        if live is not None:
            return self._rotate(key, live, client_id)

        spent = self._tree('rotated').get(key)

        if spent is None or spent['client_id'] != client_id or spent['grant_id'] not in self._tree('grants'):
            return None

        successor = self._tree('refresh').get(spent['successor_refresh'])
        retry = (
            0 <= now() - spent['used_at'] <= REFRESH_GRACE_SECONDS
            and spent['retries'] < MAX_REFRESH_RETRIES
            and successor is not None
        )

        if not retry:
            self.revoke_grant(spent['grant_id'])
            return None

        grant_id = spent['grant_id']
        self._drop_tokens(grant_id, spent['successor_access'], spent['successor_refresh'])
        self._mark_spent(spent['successor_refresh'], successor, retries=MAX_REFRESH_RETRIES)
        tokens, access_key, refresh_key = self._tokens_for(grant_id)
        self._data['rotated'][key] = dict(
            spent, retries=spent['retries'] + 1, successor_access=access_key, successor_refresh=refresh_key
        )
        return tokens

    def _rotate(self, key, live, client_id):
        if live['client_id'] != client_id or live['expires'] < now():
            return None

        grant = self._tree('grants').get(live['grant_id'])

        if grant is None:
            return None

        data = self._writable()
        live_spent = [spent for spent in grant.get('spent', ()) if spent in data['rotated']]

        if len(live_spent) >= MAX_SPENT_PER_GRANT:
            # Far more refreshes than any client needs: a loop or an abuse.
            self.revoke_grant(grant['grant_id'])
            return None

        self._drop_tokens(grant['grant_id'], *grant['access'], key)
        tokens, access_key, refresh_key = self._tokens_for(grant['grant_id'])
        self._mark_spent(key, live, successor_access=access_key, successor_refresh=refresh_key)
        grant = data['grants'][grant['grant_id']]
        data['grants'][grant['grant_id']] = dict(grant, refreshed=now())

        if not 0 <= now() - _LAST_PURGE['time'] < PURGE_INTERVAL_SECONDS:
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
        for key in grant.get('spent', ()):
            self._data.get('rotated', {}).pop(key, None)

    def revoke_user(self, user_id):
        for grant in self.grants():
            if grant['user_id'] == user_id:
                self.revoke_grant(grant['grant_id'])

    # internals

    def _cap_grants(self, client_id, user_id):
        """Reconnecting adds a grant; the oldest go beyond a handful."""
        same = [grant for grant in self.grants() if (grant['client_id'], grant['user_id']) == (client_id, user_id)]

        for grant in same[: max(0, len(same) - MAX_GRANTS_PER_USER_CLIENT + 1)]:
            self.revoke_grant(grant['grant_id'])

    def _mark_spent(self, key, record, retries=0, successor_access=None, successor_refresh=None):
        data = self._data
        data['rotated'][key] = {
            'grant_id': record['grant_id'],
            'client_id': record['client_id'],
            'used_at': now(),
            'expires': record['expires'],
            'successor_access': successor_access,
            'successor_refresh': successor_refresh,
            'retries': retries,
        }
        grant = data['grants'][record['grant_id']]
        spent = tuple(other for other in grant.get('spent', ()) if other in data['rotated'])
        data['grants'][record['grant_id']] = dict(grant, spent=spent + (key,))

    def _drop_tokens(self, grant_id, *keys):
        data = self._data

        for key in keys:
            data['access'].pop(key, None)
            data['refresh'].pop(key, None)

        grant = data['grants'][grant_id]
        data['grants'][grant_id] = dict(
            grant,
            access=tuple(key for key in grant['access'] if key not in keys),
            refresh=tuple(key for key in grant['refresh'] if key not in keys),
        )

    def _tokens_for(self, grant_id):
        """The new token pair and the keys it is stored under."""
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
        }
        data['grants'][grant_id] = dict(
            grant,
            access=grant['access'] + (access_key,),
            refresh=grant['refresh'] + (refresh_key,),
        )

        tokens = {
            'access_token': access_token,
            'refresh_token': refresh_token,
            'expires_in': ACCESS_TTL_SECONDS,
            'scope': grant['scope'],
        }
        return tokens, access_key, refresh_key

    def _purge(self):
        data = self._data
        current = now()
        _LAST_PURGE['time'] = current

        for name in ('codes', 'access', 'refresh', 'rotated'):
            tree = data[name]
            for key in [key for key, record in tree.items() if record['expires'] < current]:
                del tree[key]

        for grant in list(data['grants'].values()):
            live_access = tuple(key for key in grant['access'] if key in data['access'])
            live_refresh = tuple(key for key in grant['refresh'] if key in data['refresh'])

            if not live_access and not live_refresh:
                self.revoke_grant(grant['grant_id'])
            elif (live_access, live_refresh) != (grant['access'], grant['refresh']):
                data['grants'][grant['grant_id']] = dict(grant, access=live_access, refresh=live_refresh)

        rotated = data['rotated']
        for key in [key for key, record in rotated.items() if record['grant_id'] not in data['grants']]:
            del rotated[key]
