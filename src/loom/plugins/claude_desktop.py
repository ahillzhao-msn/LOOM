"""Claude Desktop host plugin adapter (MCP config merge + .mcpb extension manifest)."""
from __future__ import annotations

import json
import os
import zipfile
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
    install() also builds a Desktop Extension, ~/.loom/dist/loom.mcpb, which shows up in Claude Desktop
    with its name and icon. Only the user can install it (Claude Desktop asks for confirmation), so the
    plain MCP entry stays in place until the extension is found.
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

    @staticmethod
    def _installed_extension(config_path: Path, spec: PluginSpec) -> Path | None:
        """Folder of the installed LOOM Desktop Extension, if any."""
        for manifest in sorted(config_path.parent.glob("Claude Extensions/*/manifest.json")):
            try:
                if json.loads(manifest.read_text(encoding="utf-8")).get("name") == spec.name:
                    return manifest.parent
            except (OSError, ValueError, AttributeError):
                continue
        return None

    def build_extension(self, spec: PluginSpec, runtime: RuntimeEnv) -> Path:
        """Build loom.mcpb for this computer (its manifest holds the local Python path)."""
        repo_root = runtime.repo_root or Path(__file__).resolve().parents[3]
        server = repo_root / "integrations" / "sidecar" / "mcp_server.py"
        if not server.is_file():
            server = runtime.mcp_script
        target = runtime.home / ".loom" / "dist" / f"{spec.name}.mcpb"
        target.parent.mkdir(parents=True, exist_ok=True)
        icon = spec.load_icon_png(runtime.repo_root)
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("manifest.json", self.render_bundle(spec, runtime)["manifest.json"])
            archive.writestr("server/mcp_server.py", server.read_bytes())
            if icon:
                archive.writestr("icon.png", icon)
        return target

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
                # Not "python": Claude Desktop then refuses to install unless it finds a
                # Python on PATH, although the command below is an absolute path.
                "type": "binary",
                "entry_point": "server/mcp_server.py",
                "mcp_config": {
                    "command": entry["command"],
                    "args": entry["args"],
                    "env": entry["env"],
                },
            },
            "tools": list(spec.mcp_tools),
        }
        if spec.load_icon_png(runtime.repo_root):
            mcpb_manifest["icon"] = "icon.png"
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
        extension = self._installed_extension(target, spec)
        if extension is not None:
            if not dry_run:
                self._remove_mcp_entry(target, spec.mcp_server_name)
            return InstallReport(
                platform=self.platform_id,
                installed=not dry_run,
                target=str(extension),
                files_written=[str(target)],
                notes=["The LOOM extension is installed; the duplicate mcpServers.loom entry is removed."],
            )
        entry = self.build_mcp_entry(runtime, portable=False)
        written = [str(target)]
        notes: list[str] = []
        if not dry_run:
            self.merge_mcp_into_json_file(target, spec.mcp_server_name, entry, backup=True)
            mcpb = self.build_extension(spec, runtime)
            written.append(str(mcpb))
            notes.append(
                f"To show LOOM as an extension with its icon: open {mcpb} with Claude Desktop, confirm, "
                "then run this install again to remove the plain MCP entry."
            )
        return InstallReport(
            platform=self.platform_id,
            installed=not dry_run,
            target=str(target),
            files_written=written,
            notes=[
                "Merged mcpServers.loom into claude_desktop_config.json (preserved all sibling settings; .bak-pre-loom backup kept).",
                "Restart Claude Desktop to activate loom_query / loom_solidify / loom_health / loom_flywheel / loom_relay.",
                *notes,
            ],
        )

    @staticmethod
    def _remove_mcp_entry(config_path: Path, server_name: str) -> None:
        if not config_path.is_file():
            return
        data = json.loads(config_path.read_text(encoding="utf-8") or "{}")
        servers = data.get("mcpServers")
        if isinstance(servers, dict) and servers.pop(server_name, None) is not None:
            config_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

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
            extension = self._installed_extension(target, spec)
            if extension is not None:
                checks.append(f"OK Desktop Extension installed ({extension.name})")
                if isinstance(srv, dict):
                    errors.append(f"mcpServers.{spec.mcp_server_name} duplicates the extension; run install again")
            elif not isinstance(srv, dict):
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
            "This adds the MCP server and builds the extension `~/.loom/dist/loom.mcpb`. Open that file with "
            "Claude Desktop to install LOOM as an extension with its icon, then run the command again to "
            "remove the duplicate MCP entry.\n\n"
            "Optionally paste `PROFILE_INSTRUCTIONS.md` into Claude Desktop Profile Preferences "
            "or Project Instructions so Claude prioritizes `loom_query` automatically.\n"
        )
