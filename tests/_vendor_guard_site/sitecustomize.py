"""Arm the vendor CLI guard in the suite's Python children (Hydra#246).

``tests/_vendor_guard_plugin.py`` puts this directory first on ``PYTHONPATH``,
so it also runs in a child that never imports ``hydra_core``. It loads
``hydra_core/vendor_guard.py`` by path, without the rest of the package, and
registers it under its normal name so a later ``import hydra_core`` reuses the
same instance. It then runs whatever ``sitecustomize`` it shadows.
"""
import importlib.machinery
import importlib.util
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))


def _install_guard():
    if os.environ.get("HYDRA_TEST_NO_DAEMONS") != "1":
        return
    # A child whose environment lost the log's name still finds it: the plugin
    # puts a directory holding it on PYTHONPATH.
    for entry in sys.path:
        try:
            with open(os.path.join(entry, "vendor-guard-log"), encoding="utf-8") as fh:
                os.environ.setdefault("HYDRA_TEST_VENDOR_LOG", fh.read())
            break
        except OSError:
            pass
    name = "hydra_core.vendor_guard"
    try:
        path = os.path.join(_HERE, os.pardir, os.pardir, "hydra_core", "vendor_guard.py")
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.install()
        sys.modules[name] = module
    except Exception as exc:  # never break the child
        message = f"vendor guard: NOT installed in this process: {exc!r}"
        sys.stderr.write(message + "\n")
        # The session log too, so that the run fails.
        try:
            with open(os.environ["HYDRA_TEST_VENDOR_LOG"], "a", encoding="utf-8") as fh:
                fh.write(f"{os.getpid()}\t{message}\n")
        except (KeyError, OSError):
            pass


def _chain():
    others = [p for p in sys.path if os.path.abspath(p or os.curdir) != _HERE]
    spec = importlib.machinery.PathFinder.find_spec("sitecustomize", others)
    if spec and spec.loader:
        spec.loader.exec_module(importlib.util.module_from_spec(spec))


_install_guard()
_chain()
