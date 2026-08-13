"""
Pytest configuration for the Ai-service test suite.

The app/ directory is added to sys.path so that modules under app/ can be
imported as top-level packages (e.g. `from config import settings`), matching
the way uvicorn starts the application from inside app/.
"""
import os
import sys

APP_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)
