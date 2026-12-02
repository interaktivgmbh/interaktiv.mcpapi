from AccessControl import getSecurityManager
from AccessControl.security import checkPermission
from zope.component import queryUtility
from zope.interface import implementer
from zope.security.interfaces import IPermission
from interaktiv.mcpapi.interfaces import IMCPTool


def has_permission(permission, context):
    # A tool names its permission by title ('View') or by its id from ZCML ('zope2.View').
    if queryUtility(IPermission, name=permission) is not None:
        return bool(checkPermission(permission, context))
    return bool(getSecurityManager().checkPermission(permission, context))


@implementer(IMCPTool)
class MCPToolBase:
    """Base class for MCP tools."""

    name = ""
    description = ""
    schema = {"type": "object", "properties": {}}
    permission = "View"

    def __init__(self, context, request):
        self.context = context
        self.request = request

    def available(self):
        # Override when the permission is granted further down than the context.
        return has_permission(self.permission, self.context)

    def execute(self, params):
        raise NotImplementedError("Subclasses must implement execute()")
