"""Unit tests for the unified LOOM multi-host plugin architecture."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from loom.plugins import (
    AntigravityPluginAdapter,
    ClaudeCodePluginAdapter,
    ClaudeDesktopPluginAdapter,
    DeepSeekHarnessPluginAdapter,
    HermesPluginAdapter,
    HostPluginAdapter,
    McpStdioMixin,
    PluginSpec,
    RuntimeEnv,
    SidecarHookMixin,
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
    assert platforms == ["antigravity", "claude-code", "claude-desktop", "deepseek-harness", "hermes"]
    adapters = get_all_adapters()
    for adapter in adapters:
        assert isinstance(adapter, HostPluginAdapter)
        assert isinstance(adapter, McpStdioMixin)
        assert "mcp" in adapter.capabilities
        if adapter.platform_id in ("antigravity", "hermes", "claude-code", "deepseek-harness"):
            assert isinstance(adapter, SidecarHookMixin)
            assert adapter.supports_hooks is True
            assert adapter.supports_auto_relay is True
            assert adapter.supports_midturn_relay is True
            assert {"hooks", "sidecar-http", "auto-inject", "relay-auto", "midturn-relay"}.issubset(
                adapter.capabilities
            )
            assert len(adapter.hook_events()) >= 3
            if adapter.platform_id in ("hermes", "claude-code"):
                assert adapter.supports_compaction_hooks is True
        else:
            assert adapter.supports_hooks is False
            assert adapter.supports_auto_relay is False
            assert adapter.supports_midturn_relay is False
            assert adapter.hook_events() == ()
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
    assert "hooks.json" in ag and "hooks/loom_hook.py" in ag
    assert '"agy-hook"' in ag["hooks/loom_hook.py"]
    ag_hooks = json.loads(ag["hooks.json"])["loom-relay"]
    assert set(ag_hooks.keys()) == {"SessionStart", "PreInvocation", "Stop"}

    assert ".claude-plugin/plugin.json" in cc
    assert "hooks/hooks.json" in cc
    assert "hooks/loom_hook.py" in cc
    assert '"claude-hook"' in cc["hooks/loom_hook.py"]
    cc_hooks = json.loads(cc["hooks/hooks.json"])["hooks"]
    assert set(cc_hooks.keys()) == {
        "SessionStart",
        "UserPromptSubmit",
        "PostToolUse",
        "Stop",
        "PreCompact",
        "SessionEnd",
    }

    cd = ClaudeDesktopPluginAdapter().render_bundle(spec, runtime, portable=True)
    tool_names = [t["name"] for t in json.loads(cd["manifest.json"])["tools"]]
    assert tool_names == ["loom_query", "loom_solidify", "loom_health", "loom_flywheel", "loom_relay"]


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
    hermes_home = tmp_path / "AppData" / "Local" / "hermes"
    hermes_plugins = hermes_home / "plugins" / "loom-hooks"
    hermes_plugins.mkdir(parents=True)
    (hermes_plugins / "__init__.py").write_text("# legacy\n", encoding="utf-8")
    hermes_cfg = hermes_home / "config.yaml"
    hermes_cfg.write_text("# keep comment\nplugins:\n  enabled:\n    - loom-hooks\n", encoding="utf-8")
    dsh_profile = tmp_path / ".dsh" / "profiles" / "web"
    dsh_profile.mkdir(parents=True)
    dsh_patch = dsh_profile / "cordis.patch.yml"
    dsh_patch.write_text("- insert:\n    - id: custom-keep\n      name: '@example/keep'\n", encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "AppData" / "Local"))
    monkeypatch.delenv("DSH_HOME", raising=False)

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
    # Verify Hermes backup, config.yaml MCP merge (comment preserved), and zero-side-effect register()
    assert (hermes_plugins / "__init__.py.bak-pre-unified").exists()
    assert hermes_cfg.with_suffix(".yaml.bak-pre-loom").exists()
    cfg_text = hermes_cfg.read_text(encoding="utf-8")
    assert "# keep comment" in cfg_text
    assert "mcp_servers:" in cfg_text
    assert "loom:" in cfg_text
    # Verify DeepSeek Harness Cordis patch preserved sibling rows, created backup, and is idempotent
    assert dsh_patch.with_suffix(".yml.bak-pre-loom").exists()
    dsh_patch_text = dsh_patch.read_text(encoding="utf-8")
    assert "custom-keep" in dsh_patch_text
    assert "mcp-loom" in dsh_patch_text and "hooks-loom" in dsh_patch_text
    assert DeepSeekHarnessPluginAdapter().install(spec, runtime, dry_run=False).installed is True
    assert DeepSeekHarnessPluginAdapter().verify(spec, runtime).ok is True

    # Idempotent re-install must still verify cleanly
    assert HermesPluginAdapter().install(spec, runtime, dry_run=False).installed is True
    assert HermesPluginAdapter().verify(spec, runtime).ok is True
    spec_mod = importlib.util.spec_from_file_location("hermes_loom_hooks_test", hermes_plugins / "__init__.py")
    assert spec_mod and spec_mod.loader
    hmod = importlib.util.module_from_spec(spec_mod)
    spec_mod.loader.exec_module(hmod)
    registered: list[str] = []
    spawned: list[bool] = []
    monkeypatch.setattr(hmod, "_ensure_sidecar_bg", lambda: spawned.append(True))

    class _Ctx:
        def register_hook(self, name, fn):
            registered.append(name)

    hmod.register(_Ctx())
    assert set(registered) == set(HermesPluginAdapter().hook_events())
    assert len(registered) == 10
    assert spawned == []  # register() must remain side-effect free


def test_export_repo_bundles_are_portable(tmp_path: Path):
    exported = export_repo_bundles(tmp_path)
    assert set(exported.keys()) == {"antigravity", "claude-code", "claude-desktop", "deepseek-harness", "hermes"}
    assert (tmp_path / ".claude-plugin" / "marketplace.json").is_file()
    assert (tmp_path / "integrations" / "hermes-plugin" / "__init__.py").is_file()
    assert (tmp_path / "integrations" / "hermes-plugin" / "plugin.yaml").is_file()
    assert (tmp_path / "integrations" / "hermes-plugin" / "mcp_servers.example.yaml").is_file()
    assert (tmp_path / "integrations" / "deepseek-harness-plugin" / "cordis.patch.example.yml").is_file()
    assert (tmp_path / "integrations" / "deepseek-harness-plugin" / "hooks" / "hooks.json").is_file()

    # Portable exports must use placeholders, never host-specific absolute paths
    for rel in (
        "integrations/antigravity-plugin/mcp_config.json.example",
        "integrations/claude-code-plugin/.mcp.json.example",
        "integrations/claude-desktop/claude_desktop_config.example.json",
        "integrations/deepseek-harness-plugin/cordis.patch.example.yml",
    ):
        text = (tmp_path / rel).read_text(encoding="utf-8")
        assert "<PATH_TO_PYTHON3>" in text
        assert "<HOME>/.loom/sidecar/mcp_server.py" in text
