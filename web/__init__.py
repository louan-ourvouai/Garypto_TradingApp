"""
Web module for Garypto.
Contains the Flask dashboard server.
"""

from .dashboard import app, socketio, create_app

__all__ = ["app", "socketio", "create_app"]
