"""Load the directory plugin as a package just like Hermes."""
import importlib.util
import sys
from pathlib import Path

spec = importlib.util.spec_from_file_location("fhplugin", Path(__file__).resolve().parents[1] / "__init__.py")
fh = importlib.util.module_from_spec(spec)
sys.modules["fhplugin"] = fh
spec.loader.exec_module(fh)
