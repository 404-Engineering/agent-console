# FX0: the kill tripwire (tests/_tripwire.py) is installed for every test run. Every test module
# imports this package (`import tests`) so single-module runs and `discover` both get it.
from tests import _tripwire as _tw

if not _tw.install():
    raise RuntimeError("FX0 tripwire failed to install: refusing to run tests")
