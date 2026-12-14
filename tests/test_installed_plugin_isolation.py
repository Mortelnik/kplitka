"""Exercise the launcher from a copy of the plugin outside the source checkout."""

import json
import os
import shutil
import subprocess
import sys
import sysconfig
from base64 import urlsafe_b64encode
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

from test_production_wiring import payload  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins/fish-kp"
SKILL = Path("skills/generate-fish-kp")

# Ignore editable-install .pth files while keeping the third-party dependencies.
BOOTSTRAP = """
import importlib.util
import json
import runpy
import sys

sys.path.extend(json.loads(sys.argv[1]))
assert importlib.util.find_spec("kp_plugin") is None
sys.argv = sys.argv[2:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


def build_test_wheel(destination: Path) -> None:
    source = ROOT / "src"
    destination.mkdir()
    metadata = "kp_plugin-1.0.0.dist-info"
    files = {
        path.relative_to(source).as_posix(): path.read_bytes()
        for path in (source / "kp_plugin").rglob("*")
        if path.is_file() and path.suffix in {".py", ".json", ".docx"}
    }
    files[f"{metadata}/METADATA"] = b"Metadata-Version: 2.1\nName: kp-plugin\nVersion: 1.0.0\n"
    files[f"{metadata}/WHEEL"] = b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    record = []
    with ZipFile(destination / "kp_plugin-1.0.0-py3-none-any.whl", "w", ZIP_DEFLATED) as wheel:
        for name, data in files.items():
            wheel.writestr(name, data)
            digest = urlsafe_b64encode(sha256(data).digest()).decode("ascii").rstrip("=")
            record.append(f"{name},sha256={digest},{len(data)}\n")
        wheel.writestr(f"{metadata}/RECORD", "".join(record) + f"{metadata}/RECORD,,\n")


def test_cached_plugin_runs_with_only_its_bundled_wheel(payload, tmp_path):  # noqa: F811
    parent = None if tmp_path.is_relative_to(ROOT) else tmp_path
    with TemporaryDirectory(prefix="fish-kp-client-", dir=parent) as temporary:
        client = Path(temporary).resolve()
        assert not client.is_relative_to(ROOT)
        installed = client / "cache/fish-kp"
        shutil.copytree(PLUGIN, installed, ignore=shutil.ignore_patterns("runtime", "__pycache__"))
        build_test_wheel(installed / SKILL / "runtime")
        profile = client / "profile"
        shutil.copytree(Path(payload.pop("profile_dir")), profile)
        request = client / "request.json"
        request.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        launcher = installed / SKILL / "scripts/run_production.py"

        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        deps = list(dict.fromkeys(sysconfig.get_path(name) for name in ("purelib", "platlib")))
        python = [sys.executable, "-I", "-S", "-c", BOOTSTRAP]
        arguments = [str(launcher), "--profile", str(profile), "--input", str(request),
                     "--output-dir", str(client / "out")]
        result = subprocess.run(
            [*python, json.dumps(deps), *arguments], cwd=client, env=env,
            capture_output=True, encoding="utf-8", timeout=60, check=False,
        )
        assert result.returncode == 0, (result.stdout, result.stderr)
        result_json = json.loads(result.stdout)
        assert result_json["ok"]
        assert result_json["calculation"]["total"] == "275.00"
        assert result_json["gate_status"] == "INTERNAL_DRAFT"
        assert Path(result_json["document_path"]).is_file()
        assert Path(result_json["summary_path"]).is_file()

        missing_deps = subprocess.run(
            [*python, "[]", *arguments], cwd=client, env=env,
            capture_output=True, encoding="utf-8", timeout=60, check=False,
        )
        assert missing_deps.returncode == 2, (missing_deps.stdout, missing_deps.stderr)
        diagnostic = json.loads(missing_deps.stdout)
        assert diagnostic["ok"] is False
        assert diagnostic["error_type"] == "ModuleNotFoundError"
        assert all(name in diagnostic["error"] for name in ("pydantic", "python-docx", "docxtpl", "jsonschema"))
