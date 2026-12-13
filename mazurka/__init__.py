"""Usage example:

.. code:: python

   from mazurka.api import CaptureSession

   with CaptureSession(outdir='book', left_page=1) as session:
       session.run()
"""

# Re-export these symbols
# (This promotes them from mazurka.api to mazurka)
from mazurka.api import CaptureSession as CaptureSession

from mazurka.version import version

__all__ = [
    # Modules that every subpackage should see
    'settings',
]

__version__ = version()
