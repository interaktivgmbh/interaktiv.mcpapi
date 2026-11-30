import logging

from zope.i18nmessageid import MessageFactory

_ = MessageFactory('interaktiv.mcpapi')

logger = logging.getLogger('interaktiv.mcpapi')


def initialize(context):
    """Initializer called when used as a Zope 2 product."""
    pass