"""Claude Code host plugin adapter."""
from __future__ import annotations

import json
from pathlib import Path

from loom.plugins.base import (
    HostPluginAdapter,
    InstallReport,
    McpStdioMixin,
    PluginSpec,
    RuntimeEnv,
    VerifyReport,
)


class ClaudeCodePluginAdapter(McpStdioMixin, HostPluginAdapter):
    """Packages LOOM as a native Claude Code plugin (.claude-plugin + .mcp.json + skills).

    Supports both:
      1. Direct user-local plugin installation at ~/.claude/skills/loom/ (auto-loaded as loom@skills-dir),
      2. Portable marketplace-ready layout (.claude-plugin/plugin.json + marketplace.json) in the LOOM repo.
    """

    platform_id = "claude-code"
    display_name = "Claude Code"
    capabilities = frozenset({"mcp", "skills", "marketplace", "cli-validate"})

    def detect_target(self, runtime: RuntimeEnv) -> Path | None:
        claude_dir = runtime.home / ".claude"
        if claude_dir.exists():
            return claude_dir / "skills" / "loom"
        return None

    def render_bundle(
        self, spec: PluginSpec, runtime: RuntimeEnv, *, portable: bool = False
    ) -> dict[str, str]:
        plugin_manifest = {
            "name": spec.name,
            "version": spec.version,
            "description": spec.description,
            "author": {"name": spec.author},
            "repository": spec.repository,
            "license": spec.license,
            "keywords": ["loom", "rag", "mcp", "chromadb", "onnx", "knowledge-base"],
        }
        mcp_filename = ".mcp.json.example" if portable else ".mcp.json"
        files: dict[str, str] = {
            ".claude-plugin/plugin.json": json.dumps(plugin_manifest, indent=2, ensure_ascii=False) + "\n",
            mcp_filename: json.dumps(
                self.build_mcp_config(spec, runtime, portable=portable),
                indent=2,
                ensure_ascii=False,
            ) + "\n",
            f"skills/{spec.skill_name}/SKILL.md": spec.render_skill_markdown(),
            "README.md": self._render_readme(spec),
        }
        svg = spec.load_logo_svg(runtime.repo_root)
        if svg:
            files["assets/icon.svg"] = svg
        if portable:
            marketplace = {
                "name": spec.name,
                "owner": {"name": spec.author},
                "metadata": {
                    "description": spec.description,
                    "version": spec.version,
                },
                "plugins": [
                    {
                        "name": spec.name,
                        "description": spec.description,
                        "version": spec.version,
                        "source": "./integrations/claude-code-plugin",
                    }
                ],
            }
            files[".claude-plugin/marketplace.json"] = (
                json.dumps(marketplace, indent=2, ensure_ascii=False) + "\n"
            )
        return files

    def install(
        self, spec: PluginSpec, runtime: RuntimeEnv, *, dry_run: bool = False
    ) -> InstallReport:
        target = self.detect_target(runtime) or (runtime.home / ".claude" / "skills" / spec.name)
        files = self.render_bundle(spec, runtime, portable=False)
        written = self.write_bundle(target, files, dry_run=dry_run)
        return InstallReport(
            platform=self.platform_id,
            installed=not dry_run,
            target=str(target),
            files_written=written,
            notes=[
                "Installed to ~/.claude/skills/loom/ (auto-loads on next Claude Code session as loom@skills-dir).",
                "Verify with: claude plugin validate ~/.claude/skills/loom",
            ],
        )

    def verify(self, spec: PluginSpec, runtime: RuntimeEnv) -> VerifyReport:
        target = self.detect_target(runtime)
        if target is None or not target.is_dir():
            return VerifyReport(
                platform=self.platform_id,
                ok=False,
                target=str(target or ""),
                errors=["Claude Code plugin directory (~/.claude/skills/loom) not found."],
            )
        checks: list[str] = []
        errors: list[str] = []
        for rel in (
            ".claude-plugin/plugin.json",
            ".mcp.json",
            f"skills/{spec.skill_name}/SKILL.md",
        ):
            p = target / rel
            if not p.is_file():
                errors.append(f"Missing {rel}")
                continue
            if rel.endswith(".json"):
                try:
                    data = self.validate_json_file(p)
                    if rel == ".mcp.json" and spec.mcp_server_name not in (data.get("mcpServers") or {}):
                        errors.append(f"mcpServers.{spec.mcp_server_name} missing in {rel}")
                    else:
                        checks.append(f"OK {rel}")
                except Exception as exc:
                    errors.append(f"Invalid JSON in {rel}: {exc}")
            else:
                checks.append(f"OK {rel}")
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
            f"# {spec.display_name} — Claude Code Plugin\n\n"
            f"{spec.display_name} connects Claude Code to the shared single-instance LOOM "
            f"local RAG sidecar on `127.0.0.1:{spec.sidecar_port}`, exposing `loom_query`, "
            "`loom_solidify`, and `loom_health` over stdio MCP alongside the `loom-rag` skill. "
            "It shares one ONNX `multilingual-e5-small` model and one ChromaDB handle across "
            "Hermes, Antigravity, Claude Code, and Claude Desktop with zero HNSW lock conflicts.\n\n"
            "## Install\n\n"
            "From the GitHub marketplace:\n\n"
            "```text\n"
            "/plugin install loom --marketplace ahillzhao-msn/LOOM\n"
            "```\n\n"
            "Or install locally via the unified LOOM plugin manager:\n\n"
            "```powershell\n"
            "python -m loom.plugins install --platform claude-code\n"
            "claude plugin validate ~/.claude/skills/loom\n"
            "```\n"
        )
