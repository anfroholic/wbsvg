"""wirebond: another name for wbsvg.

    import wirebond            # the same as import wbsvg
    from wirebond import drc   # the same as from wbsvg import drc

Everything here is wbsvg's own object, not a copy: wirebond.Assembly is wbsvg.Assembly, and wirebond.drc is wbsvg.drc.
The code and its docs are in wbsvg. Use either name; the docs use wbsvg.

Part of wirebond.svg: https://github.com/anfroholic/wirebond.svg. (c) Andrew Wingate, MIT licence.
"""
import wbsvg as _wbsvg
from wbsvg import *  # noqa: F401,F403
from wbsvg import __all__, __url__, __version__  # noqa: F401


def __getattr__(name):   # anything else wbsvg has, its private names too
    return getattr(_wbsvg, name)


def __dir__():
    return sorted(set(globals()) | set(dir(_wbsvg)))
