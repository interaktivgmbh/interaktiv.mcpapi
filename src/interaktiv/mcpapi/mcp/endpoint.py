import json
import transaction
from interaktiv.mcpapi import logger
from interaktiv.mcpapi.interfaces import IMCPTool
from interaktiv.mcpapi.oauth import SCOPE, TOKEN_PREFIX
from interaktiv.mcpapi.oauth.config import canonical_url, get_settings
from interaktiv.mcpapi.oauth.store import OAuthStore

from AccessControl import getSecurityManager, Unauthorized
from AccessControl.SecurityManagement import newSecurityManager
from ZODB.POSException import ConflictError
from Products.Five import BrowserView
from plone import api
from plone.protect.interfaces import IDisableCSRFProtection
from urllib.parse import urlsplit
from zope.component import getAdapters, queryMultiAdapter
from zope.interface import alsoProvides
from interaktiv.mcpapi.mcp import MAX_RESPONSE_SIZE_BYTES

# Streamable HTTP with plain JSON responses, newest first: initialize answers
# with the client's version if it is one of these, else with the newest.
SUPPORTED_PROTOCOL_VERSIONS = ('2025-11-25', '2025-06-18', '2025-03-26', '2024-11-05')
UNSUPPORTED_PROTOCOL_VERSION = -32022


class MCPEndpoint(BrowserView):
    # claude mcp add --transport http plone-local http://localhost:8000/site/@mcp

    def __call__(self):
        response = self.request.response
        response.setHeader('Content-Type', 'application/json')

        if self.request.get('REQUEST_METHOD', 'GET').upper() != 'POST':
            response.setHeader('Allow', 'POST')
            return self._http_error(405, -32600, 'Method not allowed: use POST')

        # A browser can send text/plain cross-site without asking first;
        # application/json it cannot, so this keeps other sites out.
        content_type = (self.request.getHeader('Content-Type') or '').split(';')[0].strip().lower()

        if content_type != 'application/json':
            return self._http_error(415, -32600, 'Content-Type must be application/json')

        if not self._origin_allowed():
            return self._http_error(403, -32600, 'Origin not allowed')

        refusal = self._authenticate()

        if refusal is not None:
            return refusal

        # JSON-RPC over POST, guarded above by content type, origin and credentials.
        alsoProvides(self.request, IDisableCSRFProtection)

        version = self.request.getHeader('MCP-Protocol-Version')

        if version and version not in SUPPORTED_PROTOCOL_VERSIONS:
            response.setStatus(400)
            error = self._json_rpc_error(None, UNSUPPORTED_PROTOCOL_VERSION, f'Unsupported protocol version: {version}')
            error['error']['data'] = {'supported': list(SUPPORTED_PROTOCOL_VERSIONS), 'requested': version}
            return json.dumps(error)

        body = self.request.get('BODY') or '{}'

        try:
            data = json.loads(body)
        except json.decoder.JSONDecodeError:
            return json.dumps(self._json_rpc_error(None, -32700, 'Parse error'))

        if not isinstance(data, dict):
            return json.dumps(self._json_rpc_error(None, -32600, 'Invalid request: send one JSON-RPC object'))

        method = data.get('method')
        request_id = data.get('id')

        # Notifications (no id) and responses get no JSON-RPC answer.
        if 'id' not in data or method is None:
            response.setStatus(202)
            response.setHeader('Content-Type', 'text/plain')
            return ''

        if method == 'initialize':
            result = self._handle_initialize(request_id, data.get('params') or {})
        elif method == 'ping':
            result = {'jsonrpc': '2.0', 'id': request_id, 'result': {}}
        elif method == 'tools/list':
            result = self._handle_tools_list(request_id)
        elif method == 'tools/call':
            result = self._handle_tools_call(data, request_id)
        else:
            result = self._json_rpc_error(request_id, -32601, f'Method not found: {method}')

        response = json.dumps(result)

        if len(response) > MAX_RESPONSE_SIZE_BYTES:
            logger.warning(f'Response size {len(response)} exceeds limit {MAX_RESPONSE_SIZE_BYTES}')
            transaction.doom()
            return json.dumps(self._json_rpc_error(
                request_id,
                code=-32603,
                message=f'Response too large (max {MAX_RESPONSE_SIZE_BYTES} bytes)'
            ))

        return response

    def _handle_initialize(self, request_id, params=None):
        requested = (params or {}).get('protocolVersion')
        version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]

        return {
            'jsonrpc': '2.0',
            'id': request_id,
            'result': {
                'protocolVersion': version,
                'serverInfo': {
                    'name': 'plone-mcp',
                    'version': '0.1.0',
                },
                'capabilities': {
                    'tools': {},
                },
            },
        }

    def _handle_tools_list(self, request_id):
        tools = []
        sm = getSecurityManager()

        available_tools = getAdapters((self.context, self.request), IMCPTool)
        for name, tool in available_tools:
            if not sm.checkPermission(tool.permission, self.context):
                continue

            tools.append({
                'name': tool.name,
                'description': tool.description,
                'inputSchema': tool.schema
            })

        return {
            'jsonrpc': '2.0',
            'id': request_id,
            'result': {
                'tools': tools,
            },
        }

    def _handle_tools_call(self, data, request_id):
        params = data.get('params', {})

        if not isinstance(params, dict):
            return self._json_rpc_error(request_id, code=-32602, message='params must be an object')

        tool_name = params.get('name')
        tool_args = params.get('arguments', {})

        if tool_name is not None and not isinstance(tool_name, str):
            return self._json_rpc_error(request_id, code=-32602, message='name must be a string')

        if not isinstance(tool_args, dict):
            return self._json_rpc_error(request_id, code=-32602, message='arguments must be an object')

        if not tool_name:
            return self._json_rpc_error(
                request_id,
                code=-32602,
                message='Missing required parameter: name'
            )

        # Look up the tool by name
        tool = queryMultiAdapter(
            (self.context, self.request),
            IMCPTool,
            name=tool_name
        )

        if tool is None:
            return self._json_rpc_error(
                request_id,
                code=-32602,
                message=f'Unknown tool: {tool_name}'
            )

        # Check permission
        sm = getSecurityManager()
        if not sm.checkPermission(tool.permission, self.context):
            return self._json_rpc_error(
                request_id,
                code=-32600,
                message=f'Permission denied for tool: {tool_name}'
            )

        try:
            result = tool.execute(tool_args)
            return {
                'jsonrpc': '2.0',
                'id': request_id,
                'result': {
                    'content': [
                        {'type': 'text', 'text': json.dumps(result)}
                    ]
                }
            }
        except ConflictError:
            # Zope retries the whole request.
            raise
        except Unauthorized:
            transaction.doom()
            return self._tool_error(request_id, 'Permission denied')
        except Exception as e:
            logger.error(f'Tool {tool_name} execution failed, error: {str(e)}')
            # Whatever the tool wrote before failing must not be committed. A
            # failed tool is a result the model can read, not a protocol error.
            transaction.doom()
            return self._tool_error(request_id, 'Internal error')

    def _tool_error(self, request_id, message):
        return {
            'jsonrpc': '2.0',
            'id': request_id,
            'result': {
                'content': [{'type': 'text', 'text': message}],
                'isError': True,
            },
        }

    def _json_rpc_error(self, request_id, code, message):
        # reference for JSON-RPC error codes: https://www.jsonrpc.org/specification#error_object
        return {
            'jsonrpc': '2.0',
            'id': request_id,
            'error': {
                'code': code,
                'message': message,
            },
        }

    def _http_error(self, status, code, message, challenge=None):
        self.request.response.setStatus(status)

        if challenge:
            self.request.response.setHeader('WWW-Authenticate', challenge)

        return json.dumps(self._json_rpc_error(None, code, message))

    def _origin_allowed(self):
        """Requests from browsers carry an Origin; only our own site may call."""
        origin = self.request.getHeader('Origin')

        if not origin:
            return True

        settings = get_settings(api.portal.get())
        own = {canonical_url(self._origin(url)) for url in (settings.api_url, settings.issuer, *settings.allowed_origins)}
        return canonical_url(origin) in own

    def _origin(self, url):
        parts = urlsplit(url)
        return f'{parts.scheme}://{parts.netloc}'

    def _authenticate(self):
        """None if the request may go on, else the 401 answer.

        With OAuth on, only tokens issued by this site for this endpoint
        count. Without, credentials must come in the Authorization header:
        a login cookie alone could be sent by any page the user visits."""
        portal = api.portal.get()
        settings = get_settings(portal)
        # Zope moves the Authorization header out of the environment into _auth.
        header = self.request._auth or ''

        if not settings.enabled:
            user = getSecurityManager().getUser()
            anonymous = user is None or user.getUserName() == 'Anonymous User'
            if header and anonymous:
                return self._http_error(401, -32001, 'Invalid credentials')
            if not header and not anonymous:
                return self._http_error(401, -32001, 'Send credentials in the Authorization header')
            return None

        challenge = f'Bearer resource_metadata="{settings.resource_metadata_url}", scope="{SCOPE}"'
        token = header[7:].strip() if header[:7].lower() == 'bearer ' else ''

        if not token:
            return self._http_error(401, -32001, 'Authentication required', challenge)

        # The store always lives on the portal, also when @mcp is called on content.
        record = OAuthStore(portal).validate_access(token) if token.startswith(TOKEN_PREFIX) else None

        if record is None or canonical_url(record['resource']) != canonical_url(settings.resource):
            return self._http_error(401, -32001, 'Invalid token', f'{challenge}, error="invalid_token"')

        user_folder = portal.acl_users
        user = user_folder.getUserById(record['user_id']) if record['user_source'] == 'portal' else None

        if user is None:
            return self._http_error(401, -32001, 'Invalid token', f'{challenge}, error="invalid_token"')

        if not hasattr(user, 'aq_parent'):
            user = user.__of__(user_folder)

        newSecurityManager(self.request, user)
        # Zope recorded the anonymous user while publishing; history and undo
        # should name the person.
        self.request['AUTHENTICATED_USER'] = user
        transaction.get().setUser(user.getId(), '/'.join(portal.getPhysicalPath()))
        return None
