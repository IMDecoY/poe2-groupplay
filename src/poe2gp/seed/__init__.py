"""Seed data package.

The loader lives in the sibling ``poe2gp/seed.py`` module, which this package
shadows on import (a package directory wins over a same-named module), so it is
loaded by path and re-exported here.
"""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

_spec = spec_from_file_location("poe2gp._seed_loader", Path(__file__).parent.parent / "seed.py")
assert _spec is not None and _spec.loader is not None
_loader = module_from_spec(_spec)
_spec.loader.exec_module(_loader)

load_seed = _loader.load_seed
DEFAULT_SEED_PATH = _loader.DEFAULT_SEED_PATH

__all__ = ["load_seed", "DEFAULT_SEED_PATH"]
