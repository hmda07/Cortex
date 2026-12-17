"""cPanel/Passenger entry point for Cortex.

Set CORTEX_VENV_PATH to the selected Python virtual environment in cPanel.
"""

import os
import sys


venv = os.environ.get("CORTEX_VENV_PATH")
if venv:
    version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    sys.path[:0] = [
        f"{venv}/lib/{version}/site-packages",
        f"{venv}/lib64/{version}/site-packages",
    ]

from app import application
