"""Every tool call shown in a SKILL.md must match the server's real input schema."""

import json
import re
from pathlib import Path

import pytest

from webquarry_mcp.server import server

SKILLS = sorted((Path(__file__).parent.parent / "skills").glob("*/SKILL.md"))
TOOLS = {t.name: t for t in server._tool_manager.list_tools()}


def examples(path):
    for block in re.findall(r"```json\n(.*?)\n```", path.read_text(), re.S):
        yield json.loads(block)


def test_four_skills_with_frontmatter():
    assert [p.parent.name for p in SKILLS] == ["web-crawl", "web-extract", "web-scrape", "web-stealth"]
    for p in SKILLS:
        front = p.read_text().split("---")[1]
        assert f"name: {p.parent.name}" in front
        assert "description: " in front


@pytest.mark.parametrize("path", SKILLS, ids=lambda p: p.parent.name)
def test_examples_match_tool_schemas(path):
    found = list(examples(path))
    assert found, "each skill shows at least one call"
    for ex in found:
        tool = TOOLS[ex["tool"]]
        args = ex["arguments"]
        props = tool.parameters["properties"]
        assert set(args) <= set(props), f"unknown params {set(args) - set(props)} for {tool.name}"
        assert set(tool.parameters.get("required", [])) <= set(args)
        tool.fn_metadata.arg_model.model_validate(args)


@pytest.mark.parametrize("path", SKILLS, ids=lambda p: p.parent.name)
def test_documented_parameters_exist(path):
    """`Parameters:` lines must only name real parameters of the tools the skill covers."""
    text = path.read_text()
    covered = {ex["tool"] for ex in examples(path)}
    real = set().union(*(TOOLS[t].parameters["properties"] for t in covered))
    for line in re.findall(r"^Parameters: (.*)$", text, re.M):
        names = set(re.findall(r"`([a-z_]+)`", line))
        names -= {
            "markdown",
            "html",
            "links",
            "metadata",
            "tls",
            "browser",
            "name",
            "css",
            "xpath",
            "attribute",
            "http",  # render value
            "batch_scrape",  # tool name
            "delay_used",  # result fields
            "items",
            "screenshot_path",
            "click",  # action types and their keys
            "fill",
            "press",
            "scroll",
            "wait",
            "selector",
            "text",
            "key",
            "times",
            "ms",
        }
        assert names <= real, f"{path.parent.name}: unknown {names - real}"
