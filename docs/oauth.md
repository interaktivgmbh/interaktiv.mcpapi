# OAuth for `@mcp`

claude.ai, Claude Desktop and the Claude apps connect to remote MCP servers only with OAuth 2.1,
as the [MCP authorization spec](https://modelcontextprotocol.io/specification/latest/basic/authorization)
describes. Plone has no OAuth authorization server of its own. Add-ons such as `pas.plugins.oidc`
work the other way round: they let people log in to Plone through an outside identity provider.
So this add-on brings a small authorization server that only issues tokens for `@mcp`.

It is off unless `MCPAPI_OAUTH=1` is set. The variables are listed in the
[README](../README.md#oauth-claudeai-claude-desktop-claude-apps). This document explains how it
works, why it is built this way, and how it was tested.


## Who does what

| Plone | This add-on |
|---|---|
| Users and passwords (`acl_users`) | Login and consent page |
| Roles and permissions, checked by every tool | Authorization codes, access and refresh tokens |
| History and undo | Lockout after failed logins, limit of connections |
| Deleting users | Connections list with revoke in the control panel |

There is no extra service and no outside identity provider. Whoever connects is a normal Plone
user, and Claude can do exactly what that user may do.


## The flow

```mermaid
sequenceDiagram
    participant C as Claude (servers)
    participant B as Browser of the person
    participant P as Plone with interaktiv.mcpapi

    C->>P: POST @mcp without token
    P-->>C: 401, WWW-Authenticate points to @oauth-protected-resource
    C->>P: GET @oauth-protected-resource, /.well-known/oauth-authorization-server
    C->>B: open @oauth-authorize (client_id, redirect_uri, PKCE challenge, state)
    B->>P: GET @oauth-authorize
    P->>P: fetch and check the client ID metadata document
    P-->>B: login and consent page
    B->>P: POST login, password, allow
    P->>P: acl_users.authenticate
    P-->>B: redirect to Claude with code, state, iss
    B->>C: code
    C->>P: POST @oauth-token (code, PKCE verifier)
    P-->>C: access token (1 hour), refresh token (30 days)
    C->>P: POST @mcp with Bearer token
    P->>P: look up the token, act as its user
```

1. **Discovery.** `@mcp` answers a request without token with 401 and a `WWW-Authenticate`
   header that points to `@oauth-protected-resource` (RFC 9728). That document names the issuer,
   and Claude reads the authorization server metadata (RFC 8414) at
   `<issuer>/.well-known/oauth-authorization-server`. The webserver has to pass that path to
   `@oauth-authorization-server`, see the nginx example in the README.
2. **Client.** Claude identifies itself with a client ID that is a URL: its client ID metadata
   document. The add-on fetches it over https, only if the URL is in `MCPAPI_OAUTH_CLIENT_IDS`,
   and takes the client's name and redirect URIs from it. The redirect URI of the request must be
   in that document and in `MCPAPI_OAUTH_REDIRECT_URIS`. Dynamic client registration (RFC 7591)
   exists, but is off unless `MCPAPI_OAUTH_DCR=1`.
3. **Login and consent.** `@oauth-authorize` shows a page that names the client and the host it
   sends the person back to. The person enters the Plone login and password and clicks
   **Allow**. Plone checks the password with `acl_users.authenticate`, the same check as for a
   normal login. An existing Plone session does not count: without the password, there is no
   code.
4. **Code.** The add-on redirects to Claude with a one-time code, the `state` and the issuer
   (`iss`). The code is valid for 60 seconds and bound to the client, the redirect URI, the user
   and the PKCE challenge (S256 only).
5. **Tokens.** Claude exchanges the code at `@oauth-token` with the PKCE verifier and gets an
   access token and a refresh token. Both are bound to `@mcp` as resource (RFC 8707).
6. **Calls.** For each `@mcp` request the add-on looks up the bearer token and makes its user the
   authenticated user of the request. From then on Plone's own permission checks decide, and
   history and undo name the user.
7. **Refresh.** After an hour Claude gets new tokens with the refresh token. Every refresh
   replaces both tokens.


## Code map

| File | Purpose |
|---|---|
| `oauth/__init__.py` | Scope, token prefix `pmcp_`, lifetimes |
| `oauth/config.py` | Settings from the environment, URL comparison |
| `oauth/clients.py` | Client ID metadata documents, dynamic registration, redirect URI checks |
| `oauth/store.py` | Codes, tokens and connections in the ZODB |
| `oauth/views.py` | The six views: metadata, registration, authorize, token, revoke; login lockout |
| `oauth/templates/authorize.pt` | Login and consent page |
| `oauth/subscribers.py` | Revokes the connections of a deleted user |
| `mcp/endpoint.py` | Checks the bearer token in `_authenticate`, refuses cookies and foreign origins |
| `controlpanels/settings.py` | Lists connections and revokes them |

The views are registered for the site root and are only there with `MCPAPI_OAUTH=1`; otherwise
they answer 404.


## Tokens and connections

- **Format.** Codes and tokens are `pmcp_` followed by 32 random bytes (`secrets.token_urlsafe`).
- **Storage.** Only their SHA-256 hashes are stored, in the annotation `interaktiv.mcpapi.oauth`
  on the portal (BTrees). The annotation is created on the first write, so anonymous requests
  never write to the ZODB. Expired entries are purged at most every five minutes, on a write.
- **Connection.** Each successful login creates a grant: one connection of one user with one
  client. The control panel lists grants, and revoking one ends its tokens at once. A user has at
  most 20 grants per client; a new one ends the oldest.
- **Refresh rotation and theft.** A refresh token works once. If a spent refresh token comes back,
  someone holds a copy, and the whole grant is revoked, also several rotations later. The only
  exception: up to 3 retries within 2 minutes, as long as the new token was not used yet. That
  covers a client that retries after a timeout. A retry replaces the new pair, so a thief who
  retries is noticed as soon as the real client comes back. A grant that has spent 1000 refresh
  tokens ends.
- **Code replay.** A code used a second time revokes the tokens the first use gave.
- **Users.** Deleting a user revokes their grants. A new user with the same name does not inherit
  them. Changing a password does not revoke anything; use the control panel for that.
- **Logging out.** `@oauth-revoke` (RFC 7009) ends the whole connection, whether the client sends
  its access or its refresh token, also an expired access token. The token is the proof; a
  `client_id`, if sent, must be the one the token was issued to. An unknown token answers 200 like
  a known one. claude.ai does not call it yet on disconnect (anthropics/claude-ai-mcp#451).


## Why it is built this way

- **Password on every consent, not the Plone session.** Otherwise a page the person visits while
  logged in could get a code without them noticing.
- **Only allowed client ID URLs, no open registration.** claude.ai uses client ID metadata
  documents. Fetching any URL a request names would let anyone make Plone send requests, and open
  registration would let anyone show a consent page with a name of their choice. The fetch uses
  no redirects, at most 16 KB and 5 seconds; results are cached for an hour, failures for a minute.
- **Strict redirect URIs.** Redirect URIs with a backslash, `%`, `@`, `#` or whitespace are
  refused, because browsers and Python's `urlsplit` read such URLs differently.
- **No Zope root users.** The add-on looks users up in the portal's `acl_users` only. A token of
  the Zope `admin` would be Manager everywhere.
- **The token is not a Plone login.** There is no PAS plugin. A `pmcp_` token is only accepted
  by `@mcp`, not by the REST API or any other view.
- **`@mcp` only takes the `Authorization` header.** With OAuth on, only its own bearer tokens
  count. Basic auth, Plone JWTs and login cookies are refused. With OAuth off, Basic auth and JWT
  in the header still work, but a cookie alone is refused, because any page could make the
  browser send it.
- **Browser requests are refused.** Only `POST` with `Content-Type: application/json` is
  accepted, which browsers cannot send cross-site without a preflight, and a foreign `Origin`
  gets 403.
- **The consent page cannot be framed.** It sends `X-Frame-Options: DENY`, a CSP that allows no
  scripts and only the redirect origin as form target, `Cache-Control: no-store` and
  `Referrer-Policy: no-referrer`.
- **Failed tools write nothing.** A tool that fails dooms the transaction.


## Limits

- The login lockout (5 failures, 15 minutes) is kept in memory per Zope process. With several
  instances, each counts on its own, and a restart clears it.
- Behind a proxy all requests share one address unless Zope trusts the proxy (`trusted-proxy` in
  `zope.conf`). The lockout is then per login, not per login and address.
- Plone's own `@login` is not throttled by this add-on.
- `@mcp` must be reachable anonymously (View on the site root), because Zope checks that before
  the endpoint sees the token. On a private site OAuth does not work.


## How it was tested

### Automated tests

159 tests, all passing (`zope-testrunner`, Plone 6.2.3):

| File | Tests | Covers |
|---|---|---|
| `test_oauth_flow.py` | 51 | The whole flow over HTTP: discovery, consent page, lockout, token endpoint, refresh, revocation, `@mcp` with token, OAuth off |
| `test_view_mcp_endpoint.py` | 37 | `@mcp`: methods, content type, origin, cookies, protocol versions, token user in history, failing tools |
| `test_oauth_store.py` | 33 | Codes, tokens, rotation, theft detection, retries, revocation, purging, hashes only |
| `test_oauth_clients.py` | 21 | Client ID metadata documents (against a local stand-in server), registration, redirect URIs |
| `test_controlpanel_connections.py` | 5 | Connections list, revoke with CSRF token, deleted users |
| others | 12 | Setup, tool base, search tool |

To run them, for example in the Plone image:

```sh
docker run --rm -v "$PWD:/src/interaktiv.mcpapi:ro" --entrypoint sh plone/plone-backend:6.2.3 -c '
  cp -r /src/interaktiv.mcpapi /tmp/m &&
  /app/bin/pip install -q -c /app/constraints.txt zope.testrunner plone.app.testing &&
  /app/bin/pip install -q --no-deps -e /tmp/m &&
  /app/bin/zope-testrunner --test-path=/tmp/m/src -m interaktiv.mcpapi'
```

### Mutation checks

Each security check was removed once by hand to confirm that at least one test fails without
it. So the tests do not only pass, they would also notice if one of the checks went missing.

### Reviews

Four independent security reviews of the branch. Their findings were reproduced with tests and
fixed; the biggest were a refresh retry that a thief could use to take over a connection, and a
way to flood the lockout table so that locked logins were freed. Both are covered by tests in
`TestRefreshTheft` and `TestHardeningSecondPass`.

### Against a running site

The branch ran in a Plone 6.2 site behind nginx, together with that site's own editing tools,
with an account that has local roles on two folders only. It was attacked from outside over HTTP
only. 86 attempts, all refused, among them:

- **Consent page:** 16 manipulated client IDs and redirect URIs (foreign host, extra path or
  query, `#`, `user@host`, backslash, percent encoding, upper case, trailing dot, http, localhost),
  none accepted and none followed. XSS through `state` and the login field is escaped. Missing
  PKCE, PKCE `plain`, implicit flow and a foreign resource give an error, no code.
- **Login:** wrong password and the Zope `admin` give no code. After 5 failures the login is
  locked even with the right password, other logins stay free.
- **Token endpoint:** wrong verifier, other client, other redirect URI or foreign resource fail.
  A failed attempt uses up the code, a second redemption revokes the tokens. Parameters in the
  URL and the grant types `password` and `client_credentials` are refused.
- **Tokens:** a `pmcp_` token gives no access to the REST API. A token in the URL does not count.
  Plone JWT, basic auth and a valid login cookie are refused at `@mcp`.
- **Browser requests:** `text/plain`, form encoding, foreign `Origin`, `Origin: null` and `GET`
  are refused.
- **Permissions:** private content outside the account's folders is neither readable nor found
  by search. Nothing can be changed outside them, also not through `..` or acquisition.
- **Revocation and theft:** a revoke works at once and needs the CSRF token. A thief using the
  retry window is caught, a refresh token only works for its client. A deleted user loses their
  tokens, a new user with the same name does not get them. A spent refresh token after the
  2 minutes (waited for in real time) ends the connection.

With OAuth off, as on sites that do not set `MCPAPI_OAUTH`: a cross-site request with the login
cookie gets 401 (415 with `text/plain`), a foreign `Origin` 403, `GET` 405, the OAuth views 404.
Basic auth and a Plone JWT in the header still work.

### With the real claude.ai

A local site was reached from claude.ai through a tunnel and added as a custom connector. Login,
consent and token exchange worked with the real claude.ai. Two things showed up that matter for
a deployment:

- Claude sends discovery and the token exchange as `python-httpx`, the MCP calls as
  `Claude-User`. A bot protection in front of the site must let `Claude-User` through. A
  Cloudflare quick tunnel answers it with 403: Claude then reports after a successful login that
  it could not finish the connection. Check with
  `curl -A Claude-User -X POST -H 'Content-Type: application/json' -d '{}' https://<site>/++api++/@mcp`,
  which must answer 401, not 403.
- Claude's servers come from `160.79.104.0/21` (IPv4). The login page itself is opened by the
  person's browser.

The MCP calls after the token exchange were replayed as the spec describes them, not yet seen
end to end with the real Claude. That is the first thing to watch on the first deployment.


## Trying it locally

Start a site with the add-on and OAuth on, from the root of this repository:

```sh
docker run --rm -d --name mcpapi-oauth -p 8080:8080 \
  -v "$PWD:/app/src/interaktiv.mcpapi" \
  -e DEVELOP=/app/src/interaktiv.mcpapi \
  -e SITE=Plone -e PROFILES=interaktiv.mcpapi:default \
  -e MCPAPI_OAUTH=1 -e MCPAPI_PUBLIC_URL=http://localhost:8080/Plone \
  plone/plone-backend:6.2.3
```

The Zope `admin` cannot connect, so create a site user:

```sh
API=http://localhost:8080/Plone

curl -s -u admin:admin -H 'Accept: application/json' -H 'Content-Type: application/json' \
  -d '{"username": "editor", "email": "editor@example.org", "password": "a-long-test-password", "roles": ["Editor"]}' \
  $API/@users
```

Discovery:

```sh
curl -si -X POST -H 'Content-Type: application/json' -d '{}' $API/@mcp | grep -i www-authenticate
curl -s $API/@oauth-protected-resource
curl -s $API/@oauth-authorization-server
```

Login and consent, as Claude would start it. To see the page, open the URL of the first
`curl` in a browser.

```sh
CLIENT=https://claude.ai/oauth/mcp-oauth-client-metadata
REDIRECT=https://claude.ai/api/mcp/auth_callback
VERIFIER=$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')
CHALLENGE=$(python3 -c 'import base64, hashlib, sys; print(base64.urlsafe_b64encode(hashlib.sha256(sys.argv[1].encode()).digest()).rstrip(b"=").decode())' "$VERIFIER")

curl -s -G $API/@oauth-authorize -o /dev/null -w '%{url_effective}\n' \
  --data-urlencode response_type=code --data-urlencode client_id=$CLIENT \
  --data-urlencode redirect_uri=$REDIRECT --data-urlencode code_challenge=$CHALLENGE \
  --data-urlencode code_challenge_method=S256 --data-urlencode state=test

CODE=$(curl -s -o /dev/null -w '%{redirect_url}' $API/@oauth-authorize \
  --data-urlencode response_type=code --data-urlencode client_id=$CLIENT \
  --data-urlencode redirect_uri=$REDIRECT --data-urlencode code_challenge=$CHALLENGE \
  --data-urlencode code_challenge_method=S256 --data-urlencode state=test \
  --data-urlencode login=editor --data-urlencode password=a-long-test-password \
  --data-urlencode action=allow | sed -E 's/.*[?&]code=([^&]+).*/\1/')
```

Token and a call:

```sh
TOKENS=$(curl -s $API/@oauth-token \
  --data-urlencode grant_type=authorization_code --data-urlencode code=$CODE \
  --data-urlencode client_id=$CLIENT --data-urlencode redirect_uri=$REDIRECT \
  --data-urlencode code_verifier=$VERIFIER)
ACCESS=$(echo "$TOKENS" | python3 -c 'import json, sys; print(json.load(sys.stdin)["access_token"])')
REFRESH=$(echo "$TOKENS" | python3 -c 'import json, sys; print(json.load(sys.stdin)["refresh_token"])')

curl -s -X POST -H "Authorization: Bearer $ACCESS" -H 'Content-Type: application/json' \
  -d '{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}' $API/@mcp
```

Refresh, then use the old refresh token again after more than 2 minutes: the second request gets
`invalid_grant`, and the new access token stops working too.

```sh
curl -s $API/@oauth-token --data-urlencode grant_type=refresh_token \
  --data-urlencode refresh_token=$REFRESH --data-urlencode client_id=$CLIENT
```

The connection shows up at `http://localhost:8080/Plone/@@mcp-api-settings` (log in as
`admin` / `admin`), where it can be revoked. Stop the site with `docker stop mcpapi-oauth`.
