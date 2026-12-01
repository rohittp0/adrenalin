from argparse import ArgumentParser, Namespace
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class Tool:
    """A CLI tool. `run` does one run and returns its exit code. `check`, when given, does the checks `run` would
    make on its arguments (calling the parser's `error`) without running, so an input file is checked up front."""
    name: str
    help: str
    add_arguments: Callable[[ArgumentParser], None]
    run: Callable[[Namespace], int]
    check: Callable[[Namespace], object] | None = None
