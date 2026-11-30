from datetime import datetime
from urllib.parse import urlsplit

from Products.Five.browser import BrowserView
from Products.Five.browser.pagetemplatefile import ViewPageTemplateFile
from plone import api
from plone.protect import CheckAuthenticator
from zope.component import getAdapters

from interaktiv.mcpapi import _
from interaktiv.mcpapi.interfaces import IMCPTool
from interaktiv.mcpapi.oauth.config import get_settings
from interaktiv.mcpapi.oauth.store import OAuthStore
from interaktiv.mcpapi.oauth.views import text


class MCPAPISettingsView(BrowserView):
    template = ViewPageTemplateFile('templates/settings.pt')

    def __call__(self):
        if self.request.get('REQUEST_METHOD') == 'POST' and self.request.form.get('form.revoke'):
            CheckAuthenticator(self.request)
            OAuthStore(self.context).revoke_grant(text(self.request.form.get('grant_id')))
            api.portal.show_message(
                _('trans_label_controlpanel_mcp_api_revoked', default='Connection revoked.'), request=self.request
            )

        return self.template(self)

    def get_tools(self):
        tools = []
        for name, tool in getAdapters((self.context, self.request), IMCPTool):
            module = tool.__class__.__module__
            package = '.'.join(module.split('.')[:2])
            tools.append({
                'name': tool.name,
                'description': tool.description,
                'permission': tool.permission,
                'schema': tool.schema,
                'package': package,
            })
        return sorted(tools, key=lambda t: t['name'])

    def oauth_enabled(self):
        return get_settings(self.context).enabled

    def get_connections(self):
        store = OAuthStore(self.context)
        connections = []

        for grant in store.grants():
            member = api.user.get(userid=grant['user_id'])
            connections.append({
                'grant_id': grant['grant_id'],
                'user': grant['user_id'],
                'user_name': member.getProperty('fullname', '') if member else '',
                'client': self._client_name(store, grant['client_id']),
                'created': self._format(grant['created']),
                'refreshed': self._format(grant['refreshed']),
            })

        return connections

    def _client_name(self, store, client_id):
        if client_id.startswith('https://'):
            return urlsplit(client_id).hostname

        client = store.get_client(client_id)
        return client['client_name'] if client else client_id

    def _format(self, timestamp):
        return datetime.fromtimestamp(timestamp).astimezone().strftime('%Y-%m-%d %H:%M %Z') if timestamp else ''
