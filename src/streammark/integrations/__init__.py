"""Adapters for external StreamMark integrations."""

from streammark.integrations.hotkeys import GlobalHotkeyListener
from streammark.integrations.obs import ObsConnectionManager, ObsStreamEventListener
from streammark.integrations.twitch import TwitchCoverCache, TwitchHelixClient
from streammark.integrations.twitch_oauth import TwitchAuthManager, TwitchOAuthClient

__all__ = [
    "GlobalHotkeyListener",
    "ObsConnectionManager",
    "ObsStreamEventListener",
    "TwitchAuthManager",
    "TwitchCoverCache",
    "TwitchHelixClient",
    "TwitchOAuthClient",
]
