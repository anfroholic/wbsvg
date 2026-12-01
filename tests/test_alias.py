"""wirebond is another name for wbsvg: the same objects, not copies, by every route in."""
import os, subprocess, sys
import wbsvg
from wbsvg import drc

EX = os.path.join(os.path.dirname(__file__), "data", "example.wb.svg")


def test_import_wirebond_is_wbsvg():
    import wirebond
    assert wirebond.load is wbsvg.load and wirebond.Assembly is wbsvg.Assembly
    assert wirebond.WirebondError is wbsvg.WirebondError
    assert wirebond.__version__ == wbsvg.__version__ and wirebond.__all__ == wbsvg.__all__
    assert wirebond._n is wbsvg._n                    # private names too
    assert isinstance(wirebond.load(EX), wbsvg.Assembly)


def test_one_drc_by_either_name():
    from wirebond import drc as w1
    import wirebond.drc as w2
    assert w1 is drc and w2 is drc
    assert sys.modules["wirebond.drc"] is sys.modules["wbsvg.drc"]


def test_star_import():
    ns = {}
    exec("from wirebond import *", ns)
    assert ns["load"] is wbsvg.load and "main" in ns


def test_both_run_as_modules():
    for name in ("wbsvg", "wirebond"):
        r = subprocess.run([sys.executable, "-m", name, "--version"], capture_output=True, text=True)
        assert r.returncode == 0 and r.stdout.startswith(f"wbsvg {wbsvg.__version__}"), (name, r.stdout, r.stderr)
        r = subprocess.run([sys.executable, "-m", name, "info", "missing.wb.svg"], capture_output=True, text=True)
        assert r.returncode == 2 and r.stderr.startswith(f"{name}: "), (name, r.stderr)   # it answers to the name it was run by
