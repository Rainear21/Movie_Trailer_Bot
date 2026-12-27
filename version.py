"""The bot's version, shown on /ping, in the dashboard footer and in /trailers help.

Raise BASE_VERSION in every change that should be recognizable on the server (see README).
The published image adds its build number (1.1.0 -> 1.1.0.42) through BOT_VERSION.
"""
import os

BASE_VERSION = "1.1.0"
VERSION = os.environ.get("BOT_VERSION") or BASE_VERSION
