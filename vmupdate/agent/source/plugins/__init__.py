import importlib
import os.path
import glob
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from logging import Logger

modules_str = sorted(glob.glob(os.path.join(os.path.dirname(__file__), "*.py")))
__all__ = [
    os.path.basename(f)[:-3]
    for f in modules_str
    if os.path.isfile(f) and not f.endswith("__init__.py")
]
modules = {
    name: importlib.import_module("source.plugins." + name) for name in __all__
}


@dataclass
class Update:
    requirements: dict = field(default_factory=dict)
    success: bool = False


@contextmanager
def run(os_data: dict, log: Logger, *, enabled: bool) -> Iterator[Update]:
    """Run optional <name> and <name>_post hooks around an upgrade.

    Each pair shares a private state dict. Post hooks unwind in reverse
    order, including on exceptions. Success describes the package upgrade
    alone and defaults to False if setup or the upgrade raises.
    """
    update = Update()

    def run_post(post: Callable, state: dict) -> None:
        post(
            os_data,
            log,
            success=update.success,
            state=state,
            requirements=update.requirements,
        )

    with ExitStack() as stack:
        if enabled:
            for name, module in modules.items():
                pre = getattr(module, name, None)
                post = getattr(module, name + "_post", None)
                state: dict = {}
                if callable(post):
                    stack.callback(run_post, post, state)
                if callable(pre):
                    pre(
                        os_data,
                        log,
                        requirements=update.requirements,
                        state=state,
                    )
        yield update
