"""Schema-driven mock server: realistic, deterministic fake responses from an OpenAPI 3 spec."""

from .engine import MockEngine, DEFAULT_OPTIONS
from .spec import compile_spec, load_spec, parse_spec_text

__all__ = ["MockEngine", "DEFAULT_OPTIONS", "compile_spec", "load_spec", "parse_spec_text"]
__version__ = "0.1.0"
