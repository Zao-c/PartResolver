"""Forward historical import paths and script entry points to the product code."""
from pathlib import Path
from runpy import run_path

BACKEND = Path(__file__).resolve().parent


def forward_package(namespace, relative):
    target = BACKEND / relative
    namespace["__path__"].insert(0, str(target))
    init = target / "__init__.py"
    if init.is_file():
        namespace["__file__"] = str(init)
        exec(compile(init.read_bytes(), str(init), "exec"), namespace)


def forward_script(namespace, relative):
    target = BACKEND / relative
    if namespace["__name__"] == "__main__":
        run_path(str(target), run_name="__main__")
    else:
        namespace["__file__"] = str(target)
        exec(compile(target.read_bytes(), str(target), "exec"), namespace)
