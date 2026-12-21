"""Load Core before the 2026.10 plugin imports httpx.

The plugin imports two removed symbols for unrelated logger and Bluetooth
fixtures. Keep these names confined to pytest until a matching release exists.
"""

import habluetooth.util
from homeassistant.components import logger

logger._clear_logger_overwrites = None
habluetooth.util.recover_adapter = None
