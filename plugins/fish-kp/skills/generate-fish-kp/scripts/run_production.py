"""Delegate JSON execution to the available project runtime."""

import argparse
import json
import sys
from contextlib import ExitStack
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile


def unpack_runtime(wheel: Path, destination: Path) -> None:
    with ZipFile(wheel) as archive:
        for name in archive.namelist():
            parts = name.removesuffix("/").split("/")
            if "\\" in name or ":" in name or any(not part or part.endswith((".", " ")) for part in parts):
                raise ValueError(f"Недопустимый путь внутри wheel: {name}")
        archive.extractall(destination)
    if not (destination / "kp_plugin/production.py").is_file():
        raise ValueError(f"В wheel {wheel.name} отсутствует kp_plugin/production.py.")


def configure_runtime(runtime_root: Path | None, resources: ExitStack) -> None:
    if runtime_root is not None:
        source = runtime_root.resolve() / "src"
        if not (source / "kp_plugin/production.py").is_file():
            raise ValueError("runtime-root must contain src/kp_plugin/production.py")
        sys.path.insert(0, str(source))
        return
    if find_spec("kp_plugin") is not None:
        return

    skill = Path(__file__).resolve().parents[1]
    wheels = list((skill / "runtime").glob("kp_plugin-*.whl"))
    if len(wheels) > 1:
        raise ValueError("В папке runtime найдено несколько wheel kp_plugin. Переустановите релиз.")
    if wheels:
        # The runtime hashes one of its source files via Path, so it needs real files.
        source = Path(resources.enter_context(TemporaryDirectory(prefix="fish-kp-runtime-")))
        unpack_runtime(wheels[0], source)
        sys.path.insert(0, str(source))
        resources.callback(sys.path.remove, str(source))
        return

    for parent in skill.parents:
        source = parent / "src"
        if (parent / "plugins/fish-kp/skills/generate-fish-kp" == skill
                and (source / "kp_plugin/production.py").is_file()):
            sys.path.insert(0, str(source))
            return
    raise ModuleNotFoundError(
        "Ядро kp_plugin недоступно. Установите плагин из релизного архива с wheel.", name="kp_plugin",
    )


def main() -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--runtime-root", type=Path)
    args, remaining = parser.parse_known_args()
    try:
        with ExitStack() as resources:
            configure_runtime(args.runtime_root, resources)
            from kp_plugin.production import main as run

            return run(remaining)
    except (ImportError, ValueError, OSError, BadZipFile) as error:
        message = str(error)
        if isinstance(error, ImportError) and (error.name or "").split(".")[0] != "kp_plugin":
            message += (
                " Проверьте зависимости в выбранной среде Python: pydantic, python-docx, docxtpl, jsonschema."
                " Подготовьте среду по INSTALL.md."
            )
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")
        print(json.dumps({"ok": False, "error_type": type(error).__name__, "error": message},
                         ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
