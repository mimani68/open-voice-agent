"""Gunicorn configuration that binds to the configured host and port."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from single_app import resolve_host, resolve_port

# The development server binds to localhost, while the production server
# listens on every interface so the port stays reachable from outside the host.
bind = f"{resolve_host(default='0.0.0.0')}:{resolve_port()}"
