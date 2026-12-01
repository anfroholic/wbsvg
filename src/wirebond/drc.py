"""wirebond.drc: another name for wbsvg.drc. This module stands aside so that both names give the one module."""
import sys

from wbsvg import drc as _drc

sys.modules[__name__] = _drc
