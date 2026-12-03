# interaktiv.mcpapi

MCP (Model Context Protocol) integration for Plone 6.

This addon provides an MCP endpoint for Plone, allowing Large Language Models (LLMs) like Claude and ChatGPT to interact with your Plone site using standardized tools.

## What is MCP?

The [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) is an open standard for connecting AI models to external tools and data sources. Originally developed by Anthropic, MCP is now governed by the [Agentic AI Foundation (AAIF)](https://aaif.io/) under the Linux Foundation, with backing from major industry players including OpenAI, Google, Microsoft, Amazon, and others.

## Features

- JSON-RPC 2.0 compliant MCP endpoint at `/@mcp` (Streamable HTTP with JSON responses,
  protocol versions 2024-11-05 to 2025-11-25)
- Extensible tool system via Zope adapters
- Permission-aware tool filtering
- Anonymous and authenticated access support
- Optional OAuth 2.1 authorization server, so claude.ai, Claude Desktop and the Claude apps
  can connect with the user's Plone account (see [OAuth](#oauth-claudeai-claude-desktop-claude-apps))
- Built-in security measures (response size limits, input validation, origin check)
- Includes a `search` tool out of the box

## Compatibility

- Plone 6.x
- Python 3.11+

## Installation

Add `interaktiv.mcpapi` to your buildout:

```ini
[buildout]
...
eggs =
    interaktiv.mcpapi
```

Run buildout:

```bash
bin/buildout
```

Install the addon via the Plone control panel or portal_setup.
The endpoint `@mcp` and its tools only answer after the installation, they use the browser layer of the add-on.

## MCP Client Compatibility

| Client | Support | Notes |
|--------|---------|-------|
| Claude Code CLI | Yes | `claude mcp add` with a header; with OAuth add `https://claude.ai/oauth/claude-code-client-metadata` to `MCPAPI_OAUTH_CLIENT_IDS` and `http://localhost/callback http://127.0.0.1/callback` to `MCPAPI_OAUTH_REDIRECT_URIS` |
| claude.ai, Claude Desktop, Claude apps | Yes, with OAuth | Settings > Connectors > Add custom connector |
| ChatGPT (browser) | Yes | Pro/Plus users, Developer mode |
| ChatGPT Desktop | Yes | Developer mode |
| OpenAI Agents SDK | Yes | Full support |

## Usage

### Connecting from Claude Code CLI

```bash
# Anonymous access
claude mcp add --transport http plone-mcp https://your-plone-site.com/@mcp

# With authentication
claude mcp add --transport http plone-mcp https://your-plone-site.com/@mcp \
  --header "Authorization: Basic <base64-credentials>"
```

### Connecting from claude.ai, Claude Desktop and the Claude apps

These clients sign in only with OAuth. Turn it on (see [OAuth](#oauth-claudeai-claude-desktop-claude-apps)),
then each user adds the endpoint once: **Settings > Connectors > Add custom connector**, URL
`https://your-plone-site.com/++api++/@mcp`. Claude opens the site's login page; after logging in with
the Plone account and allowing access, Claude acts with that user's permissions.

### Connecting from ChatGPT

1. Go to **Settings > Connectors > Advanced > Developer mode**
2. Add your MCP endpoint URL: `https://your-plone-site.com/@mcp`
3. Configure authentication if required

### Testing the Endpoint

```bash
# Initialize
curl -X POST https://your-plone-site.com/@mcp \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","method":"initialize","id":1}'

# List available tools
curl -X POST https://your-plone-site.com/@mcp \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","method":"tools/list","id":1}'

# Call the search tool
curl -X POST https://your-plone-site.com/@mcp \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","method":"tools/call","id":1,"params":{"name":"search","arguments":{"query":"my search term"}}}'
```

## OAuth (claude.ai, Claude Desktop, Claude apps)

With the environment variable `MCPAPI_OAUTH=1`, the site is its own OAuth 2.1 authorization
server for `@mcp`, as the [MCP authorization spec](https://modelcontextprotocol.io/specification/latest/basic/authorization)
describes, and `@mcp` accepts only the tokens it issued. Without the variable nothing changes
for existing installations, except that credentials must come in the `Authorization` header.

| Variable | Meaning | Default |
|----------|---------|---------|
| `MCPAPI_OAUTH` | `1` turns OAuth on | off |
| `MCPAPI_PUBLIC_URL` | public URL under which `@mcp` and the OAuth views are reached, e.g. `https://example.org/++api++` | portal URL |
| `MCPAPI_OAUTH_ISSUER` | issuer, e.g. `https://example.org` | origin of `MCPAPI_PUBLIC_URL` |
| `MCPAPI_OAUTH_REDIRECT_URIS` | allowed redirect URIs, space or comma separated; an http loopback URI without port allows any port | `https://claude.ai/api/mcp/auth_callback` |
| `MCPAPI_OAUTH_CLIENT_IDS` | client ID metadata documents that are accepted, exact URLs | `https://claude.ai/oauth/mcp-oauth-client-metadata` (claude.ai, Claude Desktop, Claude apps) |
| `MCPAPI_ALLOWED_ORIGINS` | `Origin` headers `@mcp` accepts besides the site's own | `https://claude.ai` |
| `MCPAPI_OAUTH_DCR` | `1` also allows dynamic client registration | off |

Views on the site root (reached through `MCPAPI_PUBLIC_URL`):

| View | Purpose |
|------|---------|
| `@oauth-protected-resource` | protected resource metadata (RFC 9728); `@mcp` points to it in its 401 answer |
| `@oauth-authorization-server` | authorization server metadata (RFC 8414) |
| `@oauth-register` | dynamic client registration (RFC 7591), public clients only; only with `MCPAPI_OAUTH_DCR=1` |
| `@oauth-authorize` | login and consent page, PKCE with S256 required |
| `@oauth-token` | authorization code and refresh token grants |
| `@oauth-revoke` | token revocation (RFC 7009); either token of a connection ends the whole connection |

The webserver must serve the authorization server metadata at
`<issuer>/.well-known/oauth-authorization-server`, e.g. with nginx and a Volto setup:

```nginx
location = /.well-known/oauth-authorization-server {
    rewrite ^ /VirtualHostBase/https/$host/Plone/++api++/VirtualHostRoot/@oauth-authorization-server break;
    proxy_pass http://plone;
}
```

How it is secured:

- Clients identify themselves with a client ID metadata document (only those in
  `MCPAPI_OAUTH_CLIENT_IDS`, over https, no redirects, at most 16 KB, failures remembered for a
  minute) or, if turned on, register dynamically; either way they may only redirect to
  `MCPAPI_OAUTH_REDIRECT_URIS`. Redirect URIs with a backslash, `%`, `@`, `#` or whitespace are
  refused, because browsers and Python parse such URLs differently.
- The login page names the client and where it sends the user back and cannot be framed. After
  5 failed attempts it locks that login from that address for 15 minutes. Behind a proxy all
  requests share one address unless Zope trusts the proxy (`trusted-proxy` in `zope.conf`), so
  the lock is then per login. The table of failures is bounded and never locks everybody out;
  pushing a locked login out of it takes thousands of failed logins. Plone's own `@login` is not
  throttled by this add-on.
- Codes live 60 seconds and work once; a second use revokes what the first one gave. Access
  tokens live one hour and are bound to `@mcp` (RFC 8707 `resource`); refresh tokens live 30 days
  and rotate. A spent refresh token stays known as long as it would have lived: shown again, it
  revokes the whole connection, however many rotations later. The only exception are up to 3
  retries within 2 minutes before its successor was used (a client retrying after a timeout); a
  retry replaces that successor, which is spent from then on. A connection that refreshes far
  more often than any client needs (1000 spent tokens) ends.
- A user has at most 20 connections per client (one account may be shared by a team); connecting again ends the oldest.
- Codes and tokens are stored only as SHA-256 hashes (annotation `interaktiv.mcpapi.oauth` on the
  portal, created on the first write). Only users of the site can connect, not Zope root users
  such as the initial `admin`: their token would be Manager everywhere. The control panel lists
  the connections and revokes them; deleting a user revokes theirs. Changing a password does not.
- A client can end its connection itself at `@oauth-revoke` with either of its tokens. claude.ai
  does not call it yet when a connector is disconnected (anthropics/claude-ai-mcp#451); until it
  does, the connection ends when its refresh token runs out after 30 days, or in the control panel.
- The token user becomes the authenticated user of the request, so history and undo name them.
- A tool that fails dooms the transaction, so nothing it wrote is committed.
- `@mcp` must be reachable anonymously (View on the site root): Zope checks that before the
  endpoint can look at the token. On a private site OAuth does not work.

## Built-in Tools

### search

Search for content in the Plone site using full-text search.

**Parameters:**
- `query` (string, required): Search text
- `portal_type` (array, optional): Filter by content type(s)
- `limit` (integer, optional): Maximum results (default: 10, max: 100)

**Example:**
```json
{
  "name": "search",
  "arguments": {
    "query": "news",
    "portal_type": ["Document", "News Item"],
    "limit": 20
  }
}
```

## Creating Custom Tools

### 1. Create a Tool Class

```python
# your.addon/tools/mytool.py
from interaktiv.mcpapi.tools.base import MCPToolBase


class MyCustomTool(MCPToolBase):
    """Description of what your tool does."""

    name = 'my_tool'
    description = 'A helpful description for the LLM to understand when to use this tool'
    schema = {
        'type': 'object',
        'properties': {
            'param1': {
                'type': 'string',
                'description': 'Description of parameter 1'
            },
            'param2': {
                'type': 'integer',
                'description': 'Description of parameter 2',
                'default': 10
            }
        },
        'required': ['param1']
    }
    permission = 'View'  # Zope permission title, the id from ZCML ('zope2.View') works too

    def execute(self, params):
        # Your tool logic here
        # self.context and self.request are available
        result = do_something(params['param1'], params.get('param2', 10))
        return {'result': result}
```

### 2. Register the Tool

```xml
<!-- your.addon/tools/configure.zcml -->
<configure xmlns="http://namespaces.zope.org/zope">

  <adapter
      factory=".mytool.MyCustomTool"
      provides="interaktiv.mcpapi.interfaces.IMCPTool"
      for="* zope.publisher.interfaces.browser.IDefaultBrowserLayer"
      name="my_tool"
  />

</configure>
```

### Permission Values

Use the Zope permission **title** or its **id** from ZCML for the `permission` attribute.
The endpoint looks up the title of an id. The default is `View`.

| Permission Title | Permission ID | Description |
|-----------------|---------------|-------------|
| `View` | `zope2.View` | View content |
| `Modify portal content` | `cmf.ModifyPortalContent` | Edit content |
| `Add portal content` | `cmf.AddPortalContent` | Create content |
| `Manage portal` | `cmf.ManagePortal` | Full admin access |

The endpoint checks the permission on the object `@mcp` is called on, usually the site root.
A tool whose users get their rights further down (e.g. local roles on `/de`) overrides
`available()` to decide itself; it is then listed and callable when that returns true, and has
to check the permission on its target object when it runs.

## Security Considerations

### Built-in Protections

- **Cross-site requests**: the endpoint takes only `POST` with `Content-Type: application/json`,
  refuses a foreign `Origin` header (403), and does not accept a login cookie alone; Plone's CSRF
  check is therefore not needed and is disabled for the endpoint
- **Response Size Limit**: Responses exceeding 100KB return an error
- **Search Result Limits**: Maximum 100 results, descriptions truncated to 500 characters
- **Permission Checking**: Each tool can define required permissions
- **Error Handling**: Internal errors are logged but not exposed to clients

### CORS

MCP clients such as Claude and ChatGPT call the endpoint from their servers, not from the
browser, so no CORS headers are needed. Do not add `Access-Control-Allow-Origin: *`: it would
let any web page call the endpoint with a user's credentials.

### Recommendations

- Use HTTPS in production
- Consider rate limiting at the webserver level
- Review tool permissions carefully
- Monitor usage logs for abuse

## Changes

### 2.0.0

- Optional OAuth 2.1 authorization server (`MCPAPI_OAUTH=1`) for claude.ai, Claude Desktop and
  the Claude apps, with a control panel listing and revoking connections.
- `@mcp` behaves differently also without OAuth:
  - only `POST` with `Content-Type: application/json` (`GET` gets 405, other types 415),
  - a foreign `Origin` header gets 403,
  - a login cookie alone is refused; credentials must come in the `Authorization` header,
  - wrong credentials get 401 instead of falling back to anonymous,
  - protocol versions 2024-11-05 to 2025-11-25 are negotiated, notifications get 202, `ping` works,
  - a failing tool returns a result with `isError` and its writes are not committed.
- Tools can override `available()` to be offered where the permission is granted below the
  site root.

## Documentation

See the `docs/` folder for additional documentation:

- [vision.md](docs/vision.md) - Future vision for MCP on websites
- [current-state.md](docs/current-state.md) - Current MCP ecosystem status
- [oauth.md](docs/oauth.md) - How the OAuth server works, why it is built this way, how it was tested

## Links

- [Model Context Protocol Specification](https://modelcontextprotocol.io/)
- [MCP GitHub Repository](https://github.com/modelcontextprotocol)
- [Agentic AI Foundation (AAIF)](https://aaif.io/)

## License

GPL version 2

## Author

[Interaktiv GmbH](https://www.interaktiv.de/)
