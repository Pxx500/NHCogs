"""Allow isolated cog modules to import shared helpers without starting Red."""

import sys
from pathlib import Path
from types import ModuleType

if "NHCogs" not in sys.modules:
    suite = ModuleType("NHCogs")
    suite.__path__ = [str(Path(__file__).resolve().parents[1] / "NHCogs")]
    sys.modules["NHCogs"] = suite
