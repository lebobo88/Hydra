"""Hydra core — central supervisor / state engine for the Enterprise Agent Mesh."""
__version__ = "0.1.0"

from . import vendor_guard as _vendor_guard

# Hydra#246: a no-op unless HYDRA_TEST_NO_DAEMONS=1 (the test suite and the
# Python processes it starts).
_vendor_guard.install()
