"""Offline package integrity checks; not a host compatibility certification."""

import json
import re
from pathlib import Path

import yaml


def validate_links(document: Path, text: str, plugin: Path) -> None:
    for link in re.findall(r"\[[^\]\n]+\]\(([^)\s]+)\)", text):
        if link.startswith(("#", "https://", "http://")):
            continue
        target = (document.parent / link.split("#", 1)[0]).resolve()
        assert target.is_relative_to(plugin.resolve()) and target.is_file(), f"{document}: {link}"


def validate(root: Path) -> None:
    plugin = root / "plugins/fish-kp"
    manifest = json.loads((plugin / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "fish-kp"
    assert re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", manifest["version"])
    assert manifest["$schema"] == "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
    assert "skills" not in manifest, "Portable layout discovers skills/ by path"
    interface = manifest["extensions"]["com.openai"]["interface"]
    for field in ("composerIcon", "logo"):
        asset = (plugin / interface[field]).resolve()
        assert asset.is_relative_to(plugin.resolve()) and asset.is_file(), interface[field]
    market = json.loads((root / ".agents/plugins/marketplace.json").read_text(encoding="utf-8"))
    entry, = (entry for entry in market["plugins"] if entry["name"] == manifest["name"])
    assert entry["source"]["source"] == "local"
    assert (root / entry["source"]["path"]).resolve() == plugin.resolve()
    skill = plugin / "skills/generate-fish-kp"
    document = skill / "SKILL.md"
    text = document.read_text(encoding="utf-8")
    start, frontmatter, _ = text.split("---\n", 2)
    assert start == "", "SKILL.md must start with YAML frontmatter"
    metadata = yaml.safe_load(frontmatter)
    assert metadata["name"] == skill.name
    assert isinstance(metadata["description"], str) and metadata["description"]
    assert "scripts/smoke_docx.py" in text
    assert "scripts/run_production.py" in text
    validate_links(document, text, plugin)
    workflow = skill / "references/workflow.md"
    workflow_text = workflow.read_text(encoding="utf-8")
    validate_links(workflow, workflow_text, plugin)
    for instructions in (text, workflow_text):
        assert "--profile" in instructions
        assert "--auto-xlsx" not in instructions and "--seafood-order" not in instructions
    for relative in [
        "scripts/smoke_docx.py", "scripts/run_production.py", "scripts/requirements-smoke.txt",
        "references/runtime-check.md", "references/workflow.md", "references/review-contract.md",
        "assets/template_kp.docx", "assets/smoke-input.json",
    ]:
        assert (skill / relative).is_file(), relative
    print("Package manifest, skill frontmatter and local links OK.")


if __name__ == "__main__":
    validate(Path(__file__).resolve().parents[1])
