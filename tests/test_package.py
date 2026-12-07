import webquarry_mcp


def test_version():
    assert webquarry_mcp.__version__ == "0.3.1"


def test_manifest_matches_package():
    import json
    import re
    from pathlib import Path

    root = Path(__file__).parent.parent
    manifest = json.loads((root / "server.json").read_text())
    pyproject = (root / "pyproject.toml").read_text()
    assert re.search(r'^name = "webquarry-mcp"$', pyproject, re.M)
    assert manifest["version"] == manifest["packages"][0]["version"] == webquarry_mcp.__version__
    assert f'version = "{webquarry_mcp.__version__}"' in pyproject
    assert manifest["packages"][0]["identifier"] == "webquarry-mcp"
    assert f"mcp-name: {manifest['name']}" in (root / "README.md").read_text()
