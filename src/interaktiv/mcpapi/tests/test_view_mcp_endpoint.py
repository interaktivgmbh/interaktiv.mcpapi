import json
import os
import unittest

import transaction
from contextlib import contextmanager
from urllib.parse import urlsplit

from AccessControl import SpecialUsers
from AccessControl.SecurityManagement import getSecurityManager, newSecurityManager, setSecurityManager
from interaktiv.mcpapi.interfaces import IInteraktivMcpapiLayer
from interaktiv.mcpapi.mcp.endpoint import MCPEndpoint
from interaktiv.mcpapi.testing import INTERAKTIV_MCPAPI_FUNCTIONAL_TESTING

from plone import api
from plone.app.testing import TEST_USER_ID, setRoles
from plone.base.utils import get_installer
from plone.testing.zope import Browser
from unittest.mock import patch
from interaktiv.mcpapi.oauth.store import OAuthStore
from interaktiv.mcpapi.tools.search import SearchTool
from zope.component import queryMultiAdapter
from zope.interface import alsoProvides
from zope.publisher.browser import TestRequest


class TestMCPEndpointView(unittest.TestCase):
    layer = INTERAKTIV_MCPAPI_FUNCTIONAL_TESTING

    def setUp(self):
        self.app = self.layer['app']
        self.portal = self.layer['portal']
        self.request = self.layer['request']
        setRoles(self.portal, TEST_USER_ID, ['Manager', 'Site Administrator'])
        self.request['REQUEST_METHOD'] = 'POST'
        self.request.environ['REQUEST_METHOD'] = 'POST'
        self.request.environ['CONTENT_TYPE'] = 'application/json'
        self.request._auth = 'Basic dGVzdC11c2VyOnNlY3JldA=='
        # the browser layer is set during traversal, which these tests skip
        alsoProvides(self.request, IInteraktivMcpapiLayer)

        self.view = api.content.get_view(
            name='@mcp',
            context=self.portal,
            request=self.request,
        )

    def test_view_needs_browserlayer(self):
        # do it
        view = queryMultiAdapter((self.portal, TestRequest()), name='@mcp')

        # postcondition
        self.assertIsNone(view)

    def test__handle_initialize(self):
        # do it
        result = self.view._handle_initialize(request_id='some_request_id')

        # postcondition
        expected_result = {
            'jsonrpc': '2.0',
            'id': 'some_request_id',
            'result': {
                'protocolVersion': '2025-11-25',
                'serverInfo': {
                    'name': 'plone-mcp',
                    'version': '0.1.0',
                },
                'capabilities': {
                    'tools': {},
                },
            },
        }
        self.assertDictEqual(result, expected_result)

    def test__handle_tools_list__no_permission(self):
        # do it
        with patch.object(SearchTool, 'permission', 'cmf.ManagePortal'):
            with api.env.adopt_roles(['Member']):
                result = self.view._handle_tools_list(request_id='some_request_id')

        # postcondition
        self.assertIn('result', result)
        self.assertIn('tools', result['result'])
        tools = result['result']['tools']

        self.assertEqual(len(tools), 0)

    def test__handle_tools_list(self):
        # do it
        result = self.view._handle_tools_list(request_id='some_request_id')

        # postcondition
        self.assertIn('result', result)
        self.assertIn('tools', result['result'])
        tools = result['result']['tools']

        self.assertEqual(len(tools), 1)
        self.assertEqual(tools[0]['name'], 'search')

    def test__handle_tools_list__permission_id(self):
        # do it
        # the site is private in the test fixture, Reader has the permission View
        with patch.object(SearchTool, 'permission', 'zope2.View'):
            with api.env.adopt_roles(['Reader']):
                result = self.view._handle_tools_list(request_id='some_request_id')

        # postcondition
        tools = result['result']['tools']
        self.assertEqual(len(tools), 1)
        self.assertEqual(tools[0]['name'], 'search')

    def test__handle_tools_list__permission_title(self):
        # do it
        with patch.object(SearchTool, 'permission', 'Manage portal'):
            with api.env.adopt_roles(['Reader']):
                result = self.view._handle_tools_list(request_id='some_request_id')

        # postcondition
        self.assertEqual(result['result']['tools'], [])

    def test__handle_tools_call__no_tool_name(self):
        # setup
        data = {}

        # do it
        result = self.view._handle_tools_call(data=data, request_id='some_request_id')

        # postocondition
        expected_result = {
            'jsonrpc': '2.0',
            'id': 'some_request_id',
            'error': {
                'code': -32602,
                'message': 'Missing required parameter: name',
            },
        }
        self.assertDictEqual(result, expected_result)

    def test__handle_tools_call__unkown_tool(self):
        # setup
        data = {
            'params': {
                'name': 'unkown_tool_name',
            },
        }

        # do it
        result = self.view._handle_tools_call(data=data, request_id='some_request_id')

        # postocondition
        expected_result = {
            'jsonrpc': '2.0',
            'id': 'some_request_id',
            'error': {
                'code': -32602,
                'message': 'Unknown tool: unkown_tool_name',
            },
        }
        self.assertDictEqual(result, expected_result)

    def test__handle_tools_call__no_permission(self):
        # setup
        data = {
            'params': {
                'name': 'search',
                'arguments': {
                    'query': 'mow'
                }
            }
        }

        # do it
        with patch.object(SearchTool, 'permission', 'cmf.ManagePortal'):
            with api.env.adopt_roles(['Member']):
                result = self.view._handle_tools_call(data=data, request_id='some_request_id')

        # postcondition
        expected_result = {
            'jsonrpc': '2.0',
            'id': 'some_request_id',
            'error': {
                'code': -32600,
                'message': 'Permission denied for tool: search',
            },
        }
        self.assertDictEqual(result, expected_result)

    def test__handle_tools_call__tool_execution_error(self):
        # setup
        data = {
            'params': {
                'name': 'search',
                'arguments': {
                    'query': 'mow'
                }
            }
        }

        # do it
        with patch.object(SearchTool, 'execute', side_effect=Exception('Something went wrong')):
            result = self.view._handle_tools_call(data=data, request_id='some_request_id')

        # postcondition
        expected_result = {
            'jsonrpc': '2.0',
            'id': 'some_request_id',
            'result': {
                'content': [{'type': 'text', 'text': 'Internal error'}],
                'isError': True,
            },
        }
        self.assertDictEqual(result, expected_result)

    def test__handle_tools_call__valid_data(self):
        # setup
        data = {
            'params': {
                'name': 'search',
                'arguments': {
                    'query': 'mow'
                }
            }
        }
        api.content.create(
            container=self.portal,
            type='Document',
            id='document_a',
            title='Mow makes the cow',
        )

        # do it
        result = self.view._handle_tools_call(data=data, request_id='some_request_id')

        # postcondition
        self.assertIn('result', result)
        self.assertIn('content', result['result'])
        content = result['result']['content']

        self.assertEqual(len(content), 1)
        self.assertEqual(content[0]['type'], 'text')
        content_data = json.loads(content[0]['text'])
        self.assertEqual(len(content_data), 1)
        expected_content_data = {
            'title': 'Mow makes the cow',
            'description': '',
            'path': '/plone/document_a',
            'type': 'Document',
            'url': f'{self.portal.absolute_url()}/document_a'
        }
        self.assertDictEqual(content_data[0], expected_content_data)

    def test__json_rpc_error(self):
        # do it
        result = self.view._json_rpc_error(
            request_id='some_request_id',
            code=12345,
            message='Something went wrong'
        )

        # postcondition
        expected_result = {
            'jsonrpc': '2.0',
            'id': 'some_request_id',
            'error': {
                'code': 12345,
                'message': 'Something went wrong',
            },
        }
        self.assertDictEqual(result, expected_result)

    def test__call__invalid_json(self):
        # setup
        self.request['BODY'] = '":\''

        # do it
        result = self.view()

        # postcondition
        self.assertIsInstance(result, str)
        data = json.loads(result)
        expected_data = {
            'jsonrpc': '2.0',
            'id': None,
            'error': {
                'code': -32700,
                'message': 'Parse error',
            },
        }
        self.assertDictEqual(data, expected_data)

    def test__call__unknown_method(self):
        # setup
        self.request['BODY'] = json.dumps({
            'jsonrpc': '2.0',
            'method': 'unknown_method',
            'id': 'some_request_id'
        })

        # do it
        result = self.view()

        # postcondition
        self.assertIsInstance(result, str)
        data = json.loads(result)
        expected_data = {
            'jsonrpc': '2.0',
            'id': 'some_request_id',
            'error': {
                'code': -32601,
                'message': 'Method not found: unknown_method',
            },
        }
        self.assertDictEqual(data, expected_data)

    def test__call__initialize(self):
        # setup
        self.request['BODY'] = json.dumps({
            'jsonrpc': '2.0',
            'method': 'initialize',
            'id': 'some_request_id'
        })

        # do it
        result = self.view()

        # postcondition
        self.assertIsInstance(result, str)
        data = json.loads(result)
        expected_data = {
            'jsonrpc': '2.0',
            'id': 'some_request_id',
            'result': {
                'protocolVersion': '2025-11-25',
                'serverInfo': {
                    'name': 'plone-mcp',
                    'version': '0.1.0',
                },
                'capabilities': {
                    'tools': {},
                },
            },
        }
        self.assertDictEqual(data, expected_data)

    def test__call__tools_list(self):
        # setup
        self.request['BODY'] = json.dumps({
            'jsonrpc': '2.0',
            'method': 'tools/list',
            'id': 'some_request_id'
        })

        # do it
        result = self.view()

        # postcondition
        self.assertIsInstance(result, str)
        data = json.loads(result)

        self.assertIn('result', data)
        self.assertIn('tools', data['result'])
        tools = data['result']['tools']

        self.assertEqual(len(tools), 1)
        self.assertEqual(tools[0]['name'], 'search')

    def test__call__tools_call(self):
        # setup
        self.request['BODY'] = json.dumps({
            'jsonrpc': '2.0',
            'method': 'tools/call',
            'id': 'some_request_id',
            'params': {
                'name': 'search',
                'arguments': {
                    'query': 'mow'
                }
            }
        })
        api.content.create(
            container=self.portal,
            type='Document',
            id='document_a',
            title='Mow makes the cow',
        )

        # do it
        result = self.view()

        # postcondition
        self.assertIsInstance(result, str)
        data = json.loads(result)

        self.assertIn('result', data)
        self.assertIn('content', data['result'])
        content = data['result']['content']

        self.assertEqual(len(content), 1)
        self.assertEqual(content[0]['type'], 'text')
        content_data = json.loads(content[0]['text'])
        self.assertEqual(len(content_data), 1)
        expected_content_data = {
            'title': 'Mow makes the cow',
            'description': '',
            'path': '/plone/document_a',
            'type': 'Document',
            'url': f'{self.portal.absolute_url()}/document_a'
        }
        self.assertDictEqual(content_data[0], expected_content_data)


@contextmanager
def _anonymous():
    manager = getSecurityManager()
    newSecurityManager(None, SpecialUsers.nobody)
    try:
        yield
    finally:
        setSecurityManager(manager)


class TestMCPEndpointHttp(unittest.TestCase):

    layer = INTERAKTIV_MCPAPI_FUNCTIONAL_TESTING

    def setUp(self):
        self.portal = self.layer['portal']
        self.request = self.layer['request']
        self.request['REQUEST_METHOD'] = 'POST'
        self.request.environ['REQUEST_METHOD'] = 'POST'
        self.request.environ['CONTENT_TYPE'] = 'application/json'
        self.request._auth = 'Basic dGVzdC11c2VyOnNlY3JldA=='
        self.request['BODY'] = json.dumps({'jsonrpc': '2.0', 'method': 'ping', 'id': 7})
        self.view = api.content.get_view(name='@mcp', context=self.portal, request=self.request)

    def call(self):
        body = self.view()
        return self.request.response.getStatus(), json.loads(body) if body else None

    def test_get__is_not_allowed(self):
        # setup
        self.request['REQUEST_METHOD'] = 'GET'
        self.request.environ['REQUEST_METHOD'] = 'GET'

        # do it
        status, _data = self.call()

        # postcondition
        self.assertEqual(status, 405)
        self.assertEqual(self.request.response.getHeader('Allow'), 'POST')

    def test_text_plain__is_refused(self):
        # setup
        self.request.environ['CONTENT_TYPE'] = 'text/plain'

        # do it
        status, _data = self.call()

        # postcondition
        self.assertEqual(status, 415)

    def test_foreign_origin__is_refused(self):
        # setup
        self.request.environ['HTTP_ORIGIN'] = 'https://evil.example'

        # do it
        status, _data = self.call()

        # postcondition
        self.assertEqual(status, 403)

    def test_own_origin__is_allowed(self):
        # setup
        own = urlsplit(self.portal.absolute_url())
        self.request.environ['HTTP_ORIGIN'] = f'{own.scheme}://{own.netloc}'

        # do it
        status, data = self.call()

        # postcondition
        self.assertEqual(status, 200)
        self.assertEqual(data, {'jsonrpc': '2.0', 'id': 7, 'result': {}})

    def test_login_cookie_without_header__is_refused(self):
        # setup
        self.request._auth = None

        # do it
        status, _data = self.call()

        # postcondition
        self.assertEqual(status, 401)

    def test_header_with_wrong_credentials__is_refused_not_anonymous(self):
        # setup
        with _anonymous():
            # do it
            status, _data = self.call()

        # postcondition
        self.assertEqual(status, 401)

    def test_notification__is_accepted_without_body(self):
        # setup
        self.request['BODY'] = json.dumps({'jsonrpc': '2.0', 'method': 'notifications/initialized'})

        # do it
        status, data = self.call()

        # postcondition
        self.assertEqual(status, 202)
        self.assertIsNone(data)

    def test_initialize__answers_with_the_requested_version_if_supported(self):
        # setup
        self.request['BODY'] = json.dumps(
            {'jsonrpc': '2.0', 'method': 'initialize', 'id': 1, 'params': {'protocolVersion': '2025-06-18'}}
        )

        # do it
        _status, data = self.call()

        # postcondition
        self.assertEqual(data['result']['protocolVersion'], '2025-06-18')

    def test_initialize__answers_with_the_newest_for_an_unknown_version(self):
        # setup
        self.request['BODY'] = json.dumps(
            {'jsonrpc': '2.0', 'method': 'initialize', 'id': 1, 'params': {'protocolVersion': '2099-01-01'}}
        )

        # do it
        _status, data = self.call()

        # postcondition
        self.assertEqual(data['result']['protocolVersion'], '2025-11-25')

    def test_unsupported_protocol_version_header__is_400_with_the_supported_list(self):
        # setup
        self.request.environ['HTTP_MCP_PROTOCOL_VERSION'] = '2026-07-28'

        # do it
        status, data = self.call()

        # postcondition
        self.assertEqual(status, 400)
        self.assertEqual(data['error']['code'], -32022)
        self.assertIn('2025-11-25', data['error']['data']['supported'])

    def test_batch__is_refused(self):
        # setup
        self.request['BODY'] = json.dumps([{'jsonrpc': '2.0', 'method': 'ping', 'id': 1}])

        # do it
        _status, data = self.call()

        # postcondition
        self.assertEqual(data['error']['code'], -32600)


class TestMCPEndpointOAuthUser(unittest.TestCase):

    layer = INTERAKTIV_MCPAPI_FUNCTIONAL_TESTING

    def setUp(self):
        self.portal = self.layer['portal']
        self.request = self.layer['request']
        self.request['REQUEST_METHOD'] = 'POST'
        self.request.environ['REQUEST_METHOD'] = 'POST'
        self.request.environ['CONTENT_TYPE'] = 'application/json'
        self.request['BODY'] = json.dumps({'jsonrpc': '2.0', 'method': 'ping', 'id': 1})
        patcher = patch.dict(os.environ, {'MCPAPI_OAUTH': '1', 'MCPAPI_PUBLIC_URL': self.portal.absolute_url()})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.store = OAuthStore(self.portal)

    def call_with(self, user_id, user_source):
        tokens = self.store.issue_tokens(
            client_id='client', user_id=user_id, user_source=user_source, scope='mcp',
            resource=f'{self.portal.absolute_url()}/@mcp',
        )
        self.request._auth = f"Bearer {tokens['access_token']}"
        view = api.content.get_view(name='@mcp', context=self.portal, request=self.request)
        with _anonymous():
            view()
        return self.request.response.getStatus()

    def test_token_user_becomes_the_authenticated_user_for_history(self):
        # do it
        with _anonymous():
            status = self.call_with(TEST_USER_ID, 'portal')

        # postcondition
        self.assertEqual(status, 200)
        self.assertEqual(self.request['AUTHENTICATED_USER'].getId(), TEST_USER_ID)
        self.assertIn(TEST_USER_ID, transaction.get().user)

    def test_token_user_is_looked_up_only_where_it_came_from(self):
        # do it
        status = self.call_with(TEST_USER_ID, 'root')

        # postcondition
        self.assertEqual(status, 401)


class TestMCPEndpointRobustness(unittest.TestCase):
    layer = INTERAKTIV_MCPAPI_FUNCTIONAL_TESTING

    def setUp(self):
        self.portal = self.layer['portal']
        self.request = self.layer['request']
        setRoles(self.portal, TEST_USER_ID, ['Manager'])
        self.request['REQUEST_METHOD'] = 'POST'
        self.request.environ['REQUEST_METHOD'] = 'POST'
        self.request.environ['CONTENT_TYPE'] = 'application/json'
        self.request._auth = 'Basic dGVzdC11c2VyOnNlY3JldA=='

    def call(self, payload):
        self.request['BODY'] = json.dumps(payload)
        view = api.content.get_view(name='@mcp', context=self.portal, request=self.request)
        return json.loads(view())

    def test_params_that_are_not_an_object_are_invalid_params(self):
        for payload in (
            {'jsonrpc': '2.0', 'method': 'tools/call', 'id': 1, 'params': ['search']},
            {'jsonrpc': '2.0', 'method': 'tools/call', 'id': 1, 'params': {'name': ['search']}},
            {'jsonrpc': '2.0', 'method': 'tools/call', 'id': 1, 'params': {'name': 'search', 'arguments': []}},
        ):
            with self.subTest(payload=payload):
                self.assertEqual(self.call(payload)['error']['code'], -32602)

    def test_a_failing_tool_leaves_nothing_half_written(self):
        # setup
        def write_then_fail(tool, params):
            self.portal.title = 'changed by a failing tool'
            raise RuntimeError('boom')

        # do it
        with patch.object(SearchTool, 'execute', write_then_fail):
            result = self.call({'jsonrpc': '2.0', 'method': 'tools/call', 'id': 1,
                                'params': {'name': 'search', 'arguments': {'query': 'x'}}})

        # postcondition
        self.assertTrue(result['result']['isError'])
        self.assertTrue(transaction.get().isDoomed())
        transaction.abort()

    def test_a_conflict_in_a_tool_is_retried_by_zope(self):
        # setup
        from ZODB.POSException import ConflictError

        # do it, postcondition
        with patch.object(SearchTool, 'execute', side_effect=ConflictError()):
            with self.assertRaises(ConflictError):
                self.call({'jsonrpc': '2.0', 'method': 'tools/call', 'id': 1,
                           'params': {'name': 'search', 'arguments': {'query': 'x'}}})


class TestToolAvailability(unittest.TestCase):
    layer = INTERAKTIV_MCPAPI_FUNCTIONAL_TESTING

    def setUp(self):
        self.portal = self.layer['portal']
        self.request = self.layer['request']
        self.view = api.content.get_view(name='@mcp', context=self.portal, request=self.request)

    def test_a_tool_decides_itself_where_it_is_available(self):
        # setup: no permission on the site root, but rights further down
        data = {'params': {'name': 'search', 'arguments': {'query': 'x'}}}

        # do it
        with patch.object(SearchTool, 'permission', 'cmf.ManagePortal'):
            with patch.object(SearchTool, 'available', lambda tool: True, create=True):
                with api.env.adopt_roles(['Member']):
                    listed = self.view._handle_tools_list(request_id=1)['result']['tools']
                    called = self.view._handle_tools_call(data=data, request_id=2)

        # postcondition
        self.assertEqual([tool['name'] for tool in listed], ['search'])
        self.assertIn('result', called)

    def test_available_defaults_to_the_permission_on_the_context(self):
        # setup
        tool = SearchTool(self.portal, self.request)

        # do it, postcondition
        with patch.object(SearchTool, 'permission', 'cmf.ManagePortal'):
            with api.env.adopt_roles(['Member']):
                self.assertFalse(tool.available())
            with api.env.adopt_roles(['Manager']):
                self.assertTrue(tool.available())


class TestMCPEndpointOverHttp(unittest.TestCase):
    layer = INTERAKTIV_MCPAPI_FUNCTIONAL_TESTING

    def setUp(self):
        self.app = self.layer['app']
        self.portal = self.layer['portal']
        self.request = self.layer['request']

        self.browser = Browser(self.app)
        self.browser.raiseHttpErrors = False

    def _post_initialize(self):
        body = json.dumps({
            'jsonrpc': '2.0',
            'method': 'initialize',
            'id': 'some_request_id'
        })
        self.browser.post(f'{self.portal.absolute_url()}/@mcp', body, 'application/json')

    def test_installed(self):
        # do it
        self._post_initialize()

        # postcondition
        self.assertEqual(self.browser.headers['status'], '200 OK')
        data = json.loads(self.browser.contents)
        self.assertEqual(data['result']['serverInfo']['name'], 'plone-mcp')

    def test_uninstalled(self):
        # setup
        get_installer(self.portal, self.request).uninstall_product('interaktiv.mcpapi')
        transaction.commit()

        # do it
        self._post_initialize()

        # postcondition
        self.assertEqual(self.browser.headers['status'], '404 Not Found')
