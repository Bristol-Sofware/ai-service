import os
import sys

# app/ is the package root — add it to sys.path so tests can import
# infrastructure, domain, services, etc. as top-level packages, mirroring
# how uvicorn runs the service (started from inside app/).
APP_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)
