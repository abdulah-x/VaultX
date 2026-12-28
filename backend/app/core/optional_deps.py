"""Heavy third-party libraries that are loaded on first use, not at import.

The advisor's LangChain / Google GenAI stack and the pandas / scipy stack of
the portfolio analytics are used by a handful of routes, but importing them
made up almost half of the API's start-up time and stayed in the memory of
every worker process. The modules that need them now import them inside the
functions that do.

That must not hide a missing or broken library until somebody uses the
feature: /health and /api/info report such a feature as unavailable. Two
checks replace what the import at start-up used to prove:

* `require_installed`, at the top of the module that uses the libraries,
  raises the ModuleNotFoundError the import would have raised. It looks the
  package up without running it, which takes milliseconds.
* `find_broken`, run once in the background after start-up (main.py), really
  imports the libraries, in a child process that exits again: a package that
  is installed but does not load (a mismatched numpy ABI, a missing
  dependency of a dependency) is found too, and its memory is not kept.
"""
import json
import logging
import subprocess
import sys
from importlib.util import find_spec
from typing import Dict, Iterable, Mapping

logger = logging.getLogger(__name__)

# What services/ai/client.py and services/analytics/mpt.py import on first use.
ADVISOR_MODULES = ("langchain_core.prompts", "langchain_google_genai", "google.api_core.exceptions")
ANALYTICS_MODULES = ("pandas", "scipy.optimize")

PROBE_TIMEOUT_SECONDS = 120

# Prints one JSON line per module as it goes, so what was learned before a
# crash still counts. The real stdout is kept for those lines; anything a
# library prints goes to stderr. Low priority: this runs while the API takes
# its first requests. sys.path[0] is the working directory, which is not
# where installed packages come from.
_PROBE = """
import sys
del sys.path[0]
import importlib, json, os
if hasattr(os, "nice"):
    os.nice(10)
out = os.fdopen(os.dup(1), "w")
os.dup2(2, 1)
for name in json.loads(sys.argv[1]):
    try:
        importlib.import_module(name)
        error = None
    except BaseException as e:
        error = f"{type(e).__name__}: {e}"
    print(json.dumps([name, error]), file=out, flush=True)
os._exit(0)
"""


def require_installed(*packages: str) -> None:
    """Raise ModuleNotFoundError, as importing would, if a package is not installed.

    Name packages, not their submodules: looking up `a.b` imports `a`.
    """
    for package in packages:
        if find_spec(package) is None:
            raise ModuleNotFoundError(f"No module named {package!r}", name=package)


def find_broken(stacks: Mapping[str, Iterable[str]]) -> Dict[str, str]:
    """{feature: error} for every feature with a module that does not import.

    `stacks` maps a feature to the modules it needs. Blocks for a few seconds;
    never raises. When the child process cannot be started, is killed or does
    not finish, that says nothing about the libraries and is only logged.
    """
    names = list(dict.fromkeys(name for modules in stacks.values() for name in modules))
    try:
        child = subprocess.run(
            [sys.executable, "-c", _PROBE, json.dumps(names)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, timeout=PROBE_TIMEOUT_SECONDS,
        )
        errors: Dict[str, str] = dict(json.loads(line) for line in child.stdout.splitlines())
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        logger.warning("The optional libraries could not be checked: %s", type(e).__name__)
        return {}

    unchecked = [name for name in names if name not in errors]
    if unchecked:
        if child.returncode in (-9, -15):  # SIGKILL, SIGTERM: stopped from outside
            logger.warning("The check of the optional libraries was killed at %s", unchecked[0])
        else:
            errors[unchecked[0]] = f"ImportError: the interpreter crashed (exit code {child.returncode})"

    broken: Dict[str, str] = {}
    for feature, modules in stacks.items():
        failed = [name for name in modules if errors.get(name)]
        if failed:
            broken[feature] = f"{failed[0]}: {errors[failed[0]]}"
    return broken
