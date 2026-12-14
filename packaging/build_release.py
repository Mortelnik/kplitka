"""Build a local fish-kp release from an explicit Git revision."""

import argparse
import io
import json
import os
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = "plugins/fish-kp"
SKILL = f"{PLUGIN}/skills/generate-fish-kp"
SKILL_FILES = (
    "SKILL.md",
    "assets/smoke-input.json",
    "assets/template_kp.docx",
    "references/review-contract.md",
    "references/runtime-check.md",
    "references/workflow.md",
    "scripts/requirements-smoke.txt",
    "scripts/run_production.py",
    "scripts/smoke_docx.py",
)
PLUGIN_FILES = (f"{PLUGIN}/plugin.json", f"{PLUGIN}/assets/kpshka.png",
                *(f"{SKILL}/{name}" for name in SKILL_FILES))
SOURCE_PATHS = (
    ".agents/plugins/marketplace.json", "src/kp_plugin", "pyproject.toml", "uv.lock",
    *PLUGIN_FILES, "packaging/INSTALL.md", "docs/marketplace_card.md",
)


def build_release(ref: str, version: str | None, output: Path) -> Path:
    commit_info = subprocess.check_output(
        ["git", "show", "-s", "--format=%H%n%ct", "--end-of-options", ref],
        cwd=ROOT, encoding="utf-8",
    )
    commit, timestamp = commit_info.splitlines()
    source = subprocess.check_output(
        ["git", "archive", "--format=zip", commit, "--", *SOURCE_PATHS], cwd=ROOT,
    )
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="fish-kp-build-", dir=output) as temp:
        staging = Path(temp)
        with ZipFile(io.BytesIO(source)) as archive:
            archive.extractall(staging)
        manifest_path = staging / "plugins/fish-kp/plugin.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        version = version or manifest["version"]
        if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
            raise ValueError("Plugin version must have the form major.minor.patch")
        manifest["version"] = version
        env = os.environ | {"SOURCE_DATE_EPOCH": timestamp, "PYTHONUTF8": "1"}
        wheel_dir = staging / "runtime"
        subprocess.run(["uv", "build", "--wheel", "--out-dir", str(wheel_dir)],
                       cwd=staging, env=env, check=True)
        wheel, = wheel_dir.glob("*.whl")
        wheel_data = wheel.read_bytes()
        entries = {
            ".agents/plugins/marketplace.json": (staging / ".agents/plugins/marketplace.json").read_bytes(),
            "pyproject.toml": (staging / "pyproject.toml").read_bytes(),
            "uv.lock": (staging / "uv.lock").read_bytes(),
            "MARKETPLACE_CARD.md": (staging / "docs/marketplace_card.md").read_bytes(),
            "INSTALL.md": (staging / "packaging/INSTALL.md").read_bytes(),
            f"runtime/{wheel.name}": wheel_data,
            f"{SKILL}/runtime/{wheel.name}": wheel_data,
            "release.json": (json.dumps({"source_commit": commit, "plugin_version": version,
                                        "runtime_wheel": wheel.name}, indent=2) + "\n").encode("utf-8"),
        }
        template = staging / "src/kp_plugin/templates/seafood_offer.docx"
        if template.is_file():
            entries["templates/seafood_offer.docx"] = template.read_bytes()
        entries.update({name: (staging / name).read_bytes() for name in PLUGIN_FILES})
        entries["plugins/fish-kp/plugin.json"] = (json.dumps(
            manifest, ensure_ascii=False, indent=2,
        ) + "\n").encode("utf-8")

        target = output / f"fish-kp-{version}-{commit[:7]}.zip"
        with ZipFile(target, "x", compression=ZIP_DEFLATED) as archive:
            for name, data in sorted(entries.items()):
                archive.writestr(ZipInfo(name), data, compress_type=ZIP_DEFLATED)
    return target


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ref", required=True, help="Git revision to package")
    parser.add_argument("--version", help="Override the plugin manifest version in the archive")
    parser.add_argument("--out-dir", type=Path, default=ROOT / "out" / "releases")
    args = parser.parse_args()
    print(build_release(args.ref, args.version, args.out_dir.resolve()))


if __name__ == "__main__":
    main()
