"""HL2DM server control panel for the Steam Deck.

Pure Python standard library: SteamOS has no pip, and its rootfs is read-only and wiped
by OS updates, so anything with dependencies would be a liability. Everything here runs
on the stock python3 in $HOME.
"""

__version__ = "1.0.0"
