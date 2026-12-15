"""Unit tests for the unified LOOM multi-host plugin architecture."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from loom.plugins import (
    AntigravityPluginAdapter,
    ClaudeCodePluginAdapter,
    ClaudeDesktopPluginAdapter,
    HostPluginAdapter,
    McpStdioMixin,
    PluginSpec,
    RuntimeEnv,
    export_repo_bundles,
    get_adapter,
    get_all_adapters,
    list_platforms,
)


def test_abstract_base_cannot_be_instantiated():
    with pytest.raises(TypeError):
        HostPluginAdapter()  # type: ignore[abstract]


def test_registry_and_shared_inheritance():
    platforms = list_platforms()
    assert platforms == ["antigravity", "claude-code", "claude-desktop"]
    adapters = get_all_adapters()
    for adapter in adapters:
        assert isinstance(adapter, HostPluginAdapter)
        assert isinstance(adapter, McpStdioMixin)
        assert "mcp" in adapter.capabilities
    with pytest.raises(ValueError):
        get_adapter("unknown-host")


def test_antigravity_and_claude_code_share_canonical_skill(tmp_path: Path):
    spec = PluginSpec()
    runtime = RuntimeEnv(home=tmp_path, python_exe="python3")
    ag = AntigravityPluginAdapter().render_bundle(spec, runtime, portable=False)
    cc = ClaudeCodePluginAdapter().render_bundle(spec, runtime, portable=False)

    assert ag["skills/loom-rag/SKILL.md"] == cc["skills/loom-rag/SKILL.md"]
    assert json.loads(ag["mcp_config.json"]) == json.loads(cc[".mcp.json"])
    assert "rules/AGENTS.md" in ag
    assert ".claude-plugin/plugin.json" in cc


def test_install_and_verify_all_platforms_isolated(tmp_path: Path, monkeypatch):
    # Prepare isolated host roots + fake sidecar mcp_server.py
    (tmp_path / ".gemini" / "config").mkdir(parents=True)
    (tmp_path / ".claude").mkdir(parents=True)
    sidecar = tmp_path / ".loom" / "sidecar"
    sidecar.mkdir(parents=True)
    (sidecar / "mcp_server.py").write_text("# stub\n", encoding="utf-8")

    desktop_dir = tmp_path / "AppData" / "Local" / "Claude-Data" / "claude_test"
    desktop_dir.mkdir(parents=True)
    desktop_cfg = desktop_dir / "claude_desktop_config.json"
    desktop_cfg.write_text(
        json.dumps({"mcpServers": {"existing": {"command": "echo"}}, "preferences": {"theme": "dark"}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "AppData" / "Local"))

    spec = PluginSpec()
    runtime = RuntimeEnv(home=tmp_path, python_exe="python3")

    for adapter in get_all_adapters():
        rep = adapter.install(spec, runtime, dry_run=False)
        assert rep.installed is True
        v = adapter.verify(spec, runtime)
        assert v.ok is True, f"{adapter.platform_id} verify failed: {v.errors}"

    # Verify Claude Desktop sibling settings & existing MCP entries were preserved
    merged = json.loads(desktop_cfg.read_text(encoding="utf-8"))
    assert merged["preferences"]["theme"] == "dark"
    assert "existing" in merged["mcpServers"]
    assert "loom" in merged["mcpServers"]
    assert desktop_cfg.with_suffix(".json.bak-pre-loom").exists()


def test_export_repo_bundles_are_portable(tmp_path: Path):
    exported = export_repo_bundles(tmp_path)
    assert set(exported.keys()) == {"antigravity", "claude-code", "claude-desktop"}
    assert (tmp_path / ".claude-plugin" / "marketplace.json").is_file()

    # Portable exports must use placeholders, never host-specific absolute paths
    for rel in (
        "integrations/antigravity-plugin/mcp_config.json.example",
        "integrations/claude-code-plugin/.mcp.json.example",
        "integrations/claude-desktop/claude_desktop_config.example.json",
    ):
        text = (tmp_path / rel).read_text(encoding="utf-8")
        assert "<PATH_TO_PYTHON3>" in text
        assert "<HOME>/.loom/sidecar/mcp_server.py" in text
