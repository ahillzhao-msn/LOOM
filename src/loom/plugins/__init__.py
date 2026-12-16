"""Unified multi-host plugin system for LOOM.

Abstract base contract:
  - PluginSpec: canonical single source of truth for metadata, rules, skill, and icon.
  - McpStdioMixin: shared stdio MCP configuration builder & safe JSON merger.
  - HostPluginAdapter (ABC): abstract specification implemented by each host subclass.

Concrete host subclasses:
  - AntigravityPluginAdapter  ("antigravity")
  - ClaudeCodePluginAdapter   ("claude-code")
  - ClaudeDesktopPluginAdapter("claude-desktop")
  - HermesPluginAdapter       ("hermes")
"""
from __future__ import annotations

from pathlib import Path

from loom.plugins.antigravity import AntigravityPluginAdapter
from loom.plugins.base import (
    CAP_AUTO_INJECT,
    CAP_CLI_VALIDATE,
    CAP_COMPACTION_HOOKS,
    CAP_HOOKS,
    CAP_IDLE_WAKEUP,
    CAP_LOGO,
    CAP_MARKETPLACE,
    CAP_MCP,
    CAP_MCPB_MANIFEST,
    CAP_MIDTURN_RELAY,
    CAP_NATIVE_PLUGIN,
    CAP_RELAY_AUTO,
    CAP_RULES,
    CAP_SIDECAR_HTTP,
    CAP_SKILLS,
    HostPluginAdapter,
    InstallReport,
    McpStdioMixin,
    PluginSpec,
    RuntimeEnv,
    SidecarHookMixin,
    VerifyReport,
)
from loom.plugins.claude_code import ClaudeCodePluginAdapter
from loom.plugins.claude_desktop import ClaudeDesktopPluginAdapter
from loom.plugins.deepseek_harness import DeepSeekHarnessPluginAdapter
from loom.plugins.hermes import HermesPluginAdapter

_ADAPTER_CLASSES: dict[str, type[HostPluginAdapter]] = {
    "antigravity": AntigravityPluginAdapter,
    "claude-code": ClaudeCodePluginAdapter,
    "claude-desktop": ClaudeDesktopPluginAdapter,
    "deepseek-harness": DeepSeekHarnessPluginAdapter,
    "hermes": HermesPluginAdapter,
}

REPO_EXPORT_DIRS: dict[str, str] = {
    "antigravity": "integrations/antigravity-plugin",
    "claude-code": "integrations/claude-code-plugin",
    "claude-desktop": "integrations/claude-desktop",
    "deepseek-harness": "integrations/deepseek-harness-plugin",
    "hermes": "integrations/hermes-plugin",
}


def list_platforms() -> list[str]:
    return list(_ADAPTER_CLASSES.keys())


def get_adapter(platform: str) -> HostPluginAdapter:
    cls = _ADAPTER_CLASSES.get(platform)
    if cls is None:
        raise ValueError(f"Unknown plugin platform: {platform!r} (valid: {', '.join(_ADAPTER_CLASSES)})")
    return cls()


def get_all_adapters() -> list[HostPluginAdapter]:
    return [cls() for cls in _ADAPTER_CLASSES.values()]


def export_repo_bundles(
    repo_root: Path,
    spec: PluginSpec | None = None,
    runtime: RuntimeEnv | None = None,
) -> dict[str, list[str]]:
    """Regenerate all portable host bundles under integrations/ from the single PluginSpec."""
    spec = spec or PluginSpec()
    runtime = runtime or RuntimeEnv(repo_root=repo_root)
    exported: dict[str, list[str]] = {}
    for platform, rel_dir in REPO_EXPORT_DIRS.items():
        adapter = get_adapter(platform)
        files = adapter.render_bundle(spec, runtime, portable=True)
        # Keep root-level .claude-plugin/marketplace.json in sync with the CC plugin bundle
        if platform == "claude-code" and ".claude-plugin/marketplace.json" in files:
            mp_content = files.pop(".claude-plugin/marketplace.json")
            mp_path = repo_root / ".claude-plugin" / "marketplace.json"
            mp_path.parent.mkdir(parents=True, exist_ok=True)
            mp_path.write_text(mp_content, encoding="utf-8")
        dest = repo_root / rel_dir
        exported[platform] = adapter.write_bundle(dest, files, dry_run=False)
    return exported


__all__ = [
    "CAP_AUTO_INJECT",
    "CAP_CLI_VALIDATE",
    "CAP_COMPACTION_HOOKS",
    "CAP_HOOKS",
    "CAP_IDLE_WAKEUP",
    "CAP_LOGO",
    "CAP_MARKETPLACE",
    "CAP_MCP",
    "CAP_MCPB_MANIFEST",
    "CAP_MIDTURN_RELAY",
    "CAP_NATIVE_PLUGIN",
    "CAP_RELAY_AUTO",
    "CAP_RULES",
    "CAP_SIDECAR_HTTP",
    "CAP_SKILLS",
    "PluginSpec",
    "RuntimeEnv",
    "InstallReport",
    "VerifyReport",
    "McpStdioMixin",
    "SidecarHookMixin",
    "HostPluginAdapter",
    "AntigravityPluginAdapter",
    "ClaudeCodePluginAdapter",
    "ClaudeDesktopPluginAdapter",
    "DeepSeekHarnessPluginAdapter",
    "HermesPluginAdapter",
    "REPO_EXPORT_DIRS",
    "list_platforms",
    "get_adapter",
    "get_all_adapters",
    "export_repo_bundles",
]
