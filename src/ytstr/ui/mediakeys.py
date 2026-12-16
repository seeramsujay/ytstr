"""Hardware media keys, if the optional pynput dependency is installed."""

from __future__ import annotations

from collections.abc import Callable

from ytstr.config import global_media_keys_enabled
from ytstr.playback.player import Player


def listen(player: Player) -> Callable[[], None] | None:
    """Control the player with the keyboard's media keys, where supported.

    Returns a function to stop doing so.
    """
    if not global_media_keys_enabled():
        return None
    try:
        from pynput import keyboard
    except Exception:  # not installed, or no display to attach to
        return None

    # Only dedicated media keys: these are seen system-wide, whatever has focus.
    actions = {
        keyboard.Key.media_play_pause: player.toggle_pause,
        keyboard.Key.media_next: player.next,
        keyboard.Key.media_previous: player.prev,
    }

    def on_press(key) -> None:
        if action := actions.get(key):
            action()

    try:
        listener = keyboard.Listener(on_press=on_press)
        listener.daemon = True
        listener.start()
    except Exception:
        return None
    return listener.stop
