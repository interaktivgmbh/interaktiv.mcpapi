import plone.api as api

from interaktiv.mcpapi.oauth.store import OAuthStore


def principal_deleted(event):
    """A deleted user's connections end; a new user with the same id doesn't inherit them."""
    try:
        portal = api.portal.get()
    except api.exc.CannotGetPortalError:
        return

    OAuthStore(portal).revoke_user(event.principal)
