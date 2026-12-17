"""Tests may not use the network: any real connection attempt fails here.

Run the tests with `python -m unittest` from the project root.
"""

import socket


class NetworkBlocked(BaseException):
    """Not an Exception on purpose: `except Exception` must not swallow it."""


def _blocked(*_args, **_kwargs):
    raise NetworkBlocked("A test tried to use the network.")


socket.socket.connect = _blocked
socket.socket.connect_ex = _blocked
socket.create_connection = _blocked
socket.getaddrinfo = _blocked
