"""Packaging / deploy-drift guard for the messenger service.

The messenger has no bundled DATA files (its yTypes are code in `content.message`), so — unlike
`content`'s package-data guard — the drift risk here is the DEPLOY SEAM: the Dockerfile serves
`--factory messenger.deploy:live_app`, and if that attribute is renamed or moved the image would crash on
boot with an ImportError the unit tests (which call `create_app`/`build_app` directly) never hit. This
asserts the factory the Dockerfile names actually exists and is callable, that pyproject ships the package
+ the deps live_app imports, and that the sibling packages the Dockerfile installs are the ones a Stack
needs. Source-tree-green ≠ installed-image-green (the lesson from content/tests/test_packaging.py).
"""
import os
import re

try:
    import tomllib  # py311+
except ModuleNotFoundError:  # pragma: no cover
    import tomli as tomllib

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # services/messenger


def _pyproject() -> dict:
    with open(os.path.join(_ROOT, "pyproject.toml"), "rb") as f:
        return tomllib.load(f)


def test_dockerfile_factory_target_exists_and_is_callable():
    with open(os.path.join(_ROOT, "Dockerfile"), encoding="utf-8") as f:
        dockerfile = f.read()
    m = re.search(r"--factory\s+([\w.]+):(\w+)", dockerfile)
    assert m, "Dockerfile must serve uvicorn with a `--factory module:attr` ASGI entrypoint"
    module_path, attr = m.group(1), m.group(2)
    assert module_path == "messenger.deploy", f"unexpected factory module {module_path!r}"
    import importlib
    mod = importlib.import_module(module_path)
    assert callable(getattr(mod, attr)), f"{module_path}:{attr} (the Dockerfile factory) must be callable"


def test_pyproject_ships_the_package_and_live_deps():
    cfg = _pyproject()
    assert cfg["tool"]["setuptools"]["packages"] == ["messenger"]
    extras = cfg["project"]["optional-dependencies"]
    # the image installs `[api,live]` — the HTTP server + the substrate/chain client live_app imports
    assert any("fastapi" in d for d in extras["api"]) and any("uvicorn" in d for d in extras["api"])
    assert any("substrate" in d for d in extras["live"])


def test_dockerfile_installs_the_stack_sibling_packages():
    """live_app builds a deployment Stack (bootstrap.stack.build_stack), which needs content + the
    mnembook/index/physical/bootstrap packages. The image must COPY + install all of them, else the
    factory import fails at boot."""
    with open(os.path.join(_ROOT, "Dockerfile"), encoding="utf-8") as f:
        dockerfile = f.read()
    for pkg in ("content", "mnembook", "index", "physical", "bootstrap"):
        assert re.search(rf"COPY {pkg} ", dockerfile), f"Dockerfile must COPY the {pkg} package"
