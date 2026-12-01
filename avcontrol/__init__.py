"""Remote control for an LG webOS TV and an Onkyo AV receiver.

The package is deliberately dependency-light: the only third-party module is
``websockets`` (for the LG TV).  The Onkyo side speaks the eISCP protocol over
a plain TCP socket.
"""

__version__ = "0.1.0"
