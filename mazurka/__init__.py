# Re-export these symbols
# (This promotes them from mazurka.api to mazurka)
from mazurka.api import Api as Api

from mazurka.version import version

__all__ = [
    # Modules that every subpackage should see
    'settings',
]

__version__ = version()
