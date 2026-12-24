"""Claude Desktop host plugin adapter (MCP config merge + .mcpb extension manifest)."""
from __future__ import annotations

import json
import os
from pathlib import Path

from loom.plugins.base import (
    CAP_MCP,
    CAP_MCPB_MANIFEST,
    HostPluginAdapter,
    InstallReport,
    McpStdioMixin,
    PluginSpec,
    RuntimeEnv,
    VerifyReport,
)


class ClaudeDesktopPluginAdapter(McpStdioMixin, HostPluginAdapter):
    """Connects Claude Desktop to the shared LOOM sidecar via claude_desktop_config.json.

    Auto-detects Windows MSIX (LocalAppData/Claude-Data/claude_*/claude_desktop_config.json),
    the Store package's redirected AppData (LocalAppData/Packages/Claude_*/LocalCache/Roaming/Claude),
    Windows classic (AppData/Claude/claude_desktop_config.json), and macOS standard paths.
    Also renders a portable Desktop Extension (.mcpb) manifest.json template.
    """

    platform_id = "claude-desktop"
    display_name = "Claude Desktop"
    capabilities = frozenset({CAP_MCP, CAP_MCPB_MANIFEST})

    def detect_target(self, runtime: RuntimeEnv) -> Path | None:
        # 1. Windows MSIX data folder (e.g. %LOCALAPPDATA%\Claude-Data\claude_*\claude_desktop_config.json)
        local_app = Path(os.environ.get("LOCALAPPDATA", runtime.home / "AppData" / "Local"))
        claude_data = local_app / "Claude-Data"
        if claude_data.is_dir():
            for child in sorted(claude_data.glob("claude_*")):
                cfg = child / "claude_desktop_config.json"
                if cfg.is_file():
                    return cfg
        # 2. Windows MSIX redirected %APPDATA%; before the classic folder, which may be a leftover
        packages = sorted(local_app.glob("Packages/Claude_*/LocalCache/Roaming/Claude"))
        if packages:
            return packages[0] / "claude_desktop_config.json"
        # 3. Classic Windows %APPDATA%\Claude\claude_desktop_config.json
        roaming = Path(os.environ.get("APPDATA", runtime.home / "AppData" / "Roaming"))
        classic = roaming / "Claude" / "claude_desktop_config.json"
        if classic.is_file() or classic.parent.is_dir():
            return classic
        # 4. macOS ~/Library/Application Support/Claude/claude_desktop_config.json
        macos = runtime.home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
        if macos.is_file() or macos.parent.is_dir():
            return macos
        return None

    def render_bundle(
        self, spec: PluginSpec, runtime: RuntimeEnv, *, portable: bool = False
    ) -> dict[str, str]:
        entry = self.build_mcp_entry(runtime, portable=portable)
        mcp_cfg = self.build_mcp_config(spec, runtime, portable=portable)
        mcpb_manifest = {
            "manifest_version": "0.3",
            "name": spec.name,
            "display_name": spec.display_name,
            "version": spec.version,
            "description": spec.description,
            "author": {"name": spec.author, "url": spec.repository},
            "license": spec.license,
            "server": {
                "type": "python",
                "entry_point": "server/mcp_server.py",
                "mcp_config": {
                    "command": entry["command"],
                    "args": entry["args"],
                    "env": entry["env"],
                },
            },
            "tools": list(spec.mcp_tools),
        }
        return {
            "claude_desktop_config.example.json": json.dumps(mcp_cfg, indent=2, ensure_ascii=False) + "\n",
            "manifest.json": json.dumps(mcpb_manifest, indent=2, ensure_ascii=False) + "\n",
            "PROFILE_INSTRUCTIONS.md": spec.render_rules_markdown(),
            "README.md": self._render_readme(spec),
        }

    def install(
        self, spec: PluginSpec, runtime: RuntimeEnv, *, dry_run: bool = False
    ) -> InstallReport:
        target = self.detect_target(runtime)
        if target is None:
            return InstallReport(
                platform=self.platform_id,
                installed=False,
                target="",
                notes=["Claude Desktop config directory not found on this machine."],
            )
        entry = self.build_mcp_entry(runtime, portable=False)
        if not dry_run:
            self.merge_mcp_into_json_file(target, spec.mcp_server_name, entry, backup=True)
        return InstallReport(
            platform=self.platform_id,
            installed=not dry_run,
            target=str(target),
            files_written=[str(target)],
            notes=[
                "Merged mcpServers.loom into claude_desktop_config.json (preserved all sibling settings; .bak-pre-loom backup kept).",
                "Restart Claude Desktop to activate loom_query / loom_solidify / loom_health / loom_flywheel / loom_relay.",
            ],
        )

    def verify(self, spec: PluginSpec, runtime: RuntimeEnv) -> VerifyReport:
        target = self.detect_target(runtime)
        if target is None or not target.is_file():
            return VerifyReport(
                platform=self.platform_id,
                ok=False,
                target=str(target or ""),
                errors=["claude_desktop_config.json not found."],
            )
        checks: list[str] = []
        errors: list[str] = []
        try:
            data = self.validate_json_file(target)
            srv = (data.get("mcpServers") or {}).get(spec.mcp_server_name)
            if not isinstance(srv, dict):
                errors.append(f"mcpServers.{spec.mcp_server_name} not configured in {target.name}")
            else:
                checks.append(f"OK mcpServers.{spec.mcp_server_name} command={srv.get('command')}")
                args = srv.get("args") or []
                if args and Path(args[0]).is_file():
                    checks.append(f"OK mcp_server.py exists ({args[0]})")
                else:
                    errors.append(f"MCP script missing: {args}")
        except Exception as exc:
            errors.append(f"Invalid JSON in {target}: {exc}")
        return VerifyReport(
            platform=self.platform_id,
            ok=not errors,
            target=str(target),
            checks=checks,
            errors=errors,
        )

    @staticmethod
    def _render_readme(spec: PluginSpec) -> str:
        return (
            f"# {spec.display_name} — Claude Desktop Integration\n\n"
            "Generated from `loom.plugins.ClaudeDesktopPluginAdapter`.\n"
            f"Connects Claude Desktop to the shared single-instance LOOM sidecar (`127.0.0.1:{spec.sidecar_port}`).\n\n"
            "## Quick Install\n\n"
            "```powershell\n"
            "python -m loom.plugins install --platform claude-desktop\n"
            "```\n\n"
            "Optionally paste `PROFILE_INSTRUCTIONS.md` into Claude Desktop Profile Preferences "
            "or Project Instructions so Claude prioritizes `loom_query` automatically.\n"
        )
