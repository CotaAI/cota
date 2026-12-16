"""Load one trusted Bot entry point without changing cwd or sys.path."""
from importlib.machinery import ModuleSpec
from importlib.util import module_from_spec, spec_from_file_location
import inspect
import sys
from uuid import uuid4


def _unload(package):
    for key in tuple(sys.modules):
        if key == package or key.startswith(package + '.'):
            sys.modules.pop(key, None)


async def setup_app(app):
    entry = app.root / 'app' / 'main.py'
    if not entry.is_file():
        raise ValueError(f'{entry} must be a Python file')

    # A private package per Application supports relative (including lazy)
    # imports even when multiple instances use the same Bot directory.
    package = '_cota_app_' + uuid4().hex
    spec = ModuleSpec(package, loader=None, is_package=True)
    spec.submodule_search_locations = [str(entry.parent)]
    sys.modules[package] = module_from_spec(spec)
    app.on_close(lambda: _unload(package))
    try:
        main = spec_from_file_location(package + '.main', entry)
        module = module_from_spec(main)
        sys.modules[main.name] = module
        main.loader.exec_module(module)
        setup = getattr(module, 'setup', None)
        if not inspect.iscoroutinefunction(setup):
            raise ValueError(f'{entry} must define async def setup(app)')
        try:
            inspect.signature(setup).bind(app)
        except TypeError as exc:
            raise ValueError(f'{entry} must accept setup(app)') from exc
        await setup(app)
    except ModuleNotFoundError as exc:
        raise ModuleNotFoundError(
            f'{entry}: missing module {exc.name!r}. Check relative imports and sync the Bot environment.'
        ) from exc
