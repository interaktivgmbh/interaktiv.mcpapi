"""Persistent state of the OAuth authorization server: registered clients,
authorization codes, access and refresh tokens and the grants they belong to.

Codes and tokens are stored only as SHA-256 hashes; whoever reads the
database cannot use them. A grant is one connection of one user with one
client: revoking it ends its access and refresh tokens.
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


def now():
    return int(time.time())


def new_secret():
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


class OAuthStore:

    def __init__(self, portal):
        annotations = IAnnotations(portal)
        data = annotations.get(ANNOTATION_KEY)

        if data is None:
            data = annotations[ANNOTATION_KEY] = PersistentMapping()

        for name in TREES:
            if name not in data:
                data[name] = OOBTree()

        self._data = data

    # clients

    def add_client(self, metadata):
        client_id = secrets.token_urlsafe(16)
        self._data['clients'][client_id] = dict(metadata, client_id=client_id, created=now())
        return client_id

    def get_client(self, client_id):
        client = self._data['clients'].get(client_id)
        return dict(client) if client is not None else None

    def client_count(self):
        return len(self._data['clients'])

    def remove_oldest_clients(self, keep):
        clients = self._data['clients']
        surplus = len(clients) - keep

        if surplus <= 0:
            return

        oldest = sorted(clients.items(), key=lambda item: item[1]['created'])[:surplus]

        for client_id, _client in oldest:
            del clients[client_id]

    # authorization codes

    def issue_code(self, client_id, redirect_uri, user_id, code_challenge, scope, resource):
        self._purge()
        code = new_secret()
        self._data['codes'][digest(code)] = {
            'client_id': client_id,
            'redirect_uri': redirect_uri,
            'user_id': user_id,
            'code_challenge': code_challenge,
            'scope': scope,
            'resource': resource,
            'expires': now() + CODE_TTL_SECONDS,
        }
        return code

    def redeem_code(self, code):
        record = self._data['codes'].pop(digest(code), None)

        if record is None or record['expires'] < now():
            return None

        return dict(record)

    # tokens

    def issue_tokens(self, client_id, user_id, scope, resource):
        self._purge()
        grant_id = secrets.token_urlsafe(16)
        self._data['grants'][grant_id] = {
            'grant_id': grant_id,
            'client_id': client_id,
            'user_id': user_id,
            'scope': scope,
            'resource': resource,
            'created': now(),
            'refreshed': None,
        }
        return self._tokens_for(self._data['grants'][grant_id])

    def refresh(self, refresh_token, client_id):
        key = digest(refresh_token)
        record = self._data['refresh'].get(key)

        if record is None or record['client_id'] != client_id or record['expires'] < now():
            return None

        grant = self._data['grants'].get(record['grant_id'])

        if grant is None:
            return None

        if record['used']:
            # A rotated refresh token came back: someone else may hold a copy.
            self.revoke_grant(record['grant_id'])
            return None

        self._data['refresh'][key] = dict(record, used=True)
        self._data['grants'][grant['grant_id']] = dict(grant, refreshed=now())
        return self._tokens_for(grant)

    def validate_access(self, access_token):
        record = self._data['access'].get(digest(access_token))

        if record is None or record['expires'] < now():
            return None

        if record['grant_id'] not in self._data['grants']:
            return None

        return dict(record)

    # grants

    def grants(self):
        return sorted((dict(grant) for grant in self._data['grants'].values()), key=lambda grant: grant['created'])

    def revoke_grant(self, grant_id):
        self._data['grants'].pop(grant_id, None)

        for name in ('access', 'refresh'):
            tree = self._data[name]
            for key in [key for key, record in tree.items() if record['grant_id'] == grant_id]:
                del tree[key]

    # internals

    def _tokens_for(self, grant):
        access_token = new_secret()
        refresh_token = new_secret()
        issued = now()

        self._data['access'][digest(access_token)] = {
            'grant_id': grant['grant_id'],
            'client_id': grant['client_id'],
            'user_id': grant['user_id'],
            'scope': grant['scope'],
            'resource': grant['resource'],
            'expires': issued + ACCESS_TTL_SECONDS,
        }
        self._data['refresh'][digest(refresh_token)] = {
            'grant_id': grant['grant_id'],
            'client_id': grant['client_id'],
            'expires': issued + REFRESH_TTL_SECONDS,
            'used': False,
        }

        return {
            'access_token': access_token,
            'refresh_token': refresh_token,
            'expires_in': ACCESS_TTL_SECONDS,
            'scope': grant['scope'],
        }

    def _purge(self):
        current = now()

        for name in ('codes', 'access', 'refresh'):
            tree = self._data[name]
            for key in [key for key, record in tree.items() if record['expires'] < current]:
                del tree[key]

        live_grants = {record['grant_id'] for record in self._data['refresh'].values() if not record['used']}
        live_grants |= {record['grant_id'] for record in self._data['access'].values()}

        for grant_id in [grant_id for grant_id in self._data['grants'].keys() if grant_id not in live_grants]:
            self.revoke_grant(grant_id)
