"""Antigravity / Gemini host plugin adapter."""
from __future__ import annotations

import json
import py_compile
from pathlib import Path

from loom.plugins.base import (
    CAP_AUTO_INJECT,
    CAP_HOOKS,
    CAP_LOGO,
    CAP_MCP,
    CAP_MIDTURN_RELAY,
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


class AntigravityPluginAdapter(SidecarHookMixin, McpStdioMixin, HostPluginAdapter):
    """Packages LOOM as a native Antigravity plugin (manifest + MCP + hooks + rules + skill + SVG logo)."""

    platform_id = "antigravity"
    display_name = "Antigravity (Gemini)"
    capabilities = frozenset({
        CAP_MCP,
        CAP_SKILLS,
        CAP_RULES,
        CAP_LOGO,
        CAP_HOOKS,
        CAP_SIDECAR_HTTP,
        CAP_AUTO_INJECT,
        CAP_RELAY_AUTO,
        CAP_MIDTURN_RELAY,
    })

    def hook_events(self) -> tuple[str, ...]:
        return ("SessionStart", "PreInvocation", "Stop")

    def detect_target(self, runtime: RuntimeEnv) -> Path | None:
        cfg_root = runtime.home / ".gemini" / "config"
        if cfg_root.exists():
            return cfg_root / "plugins" / "loom"
        return None

    def render_bundle(
        self, spec: PluginSpec, runtime: RuntimeEnv, *, portable: bool = False
    ) -> dict[str, str]:
        manifest = {
            "name": spec.name,
            "displayName": spec.display_name,
            "version": spec.version,
            "description": spec.description,
            "logo": "assets/logo.svg",
            "repository": spec.repository,
            "suggestedPrompts": list(spec.suggested_prompts[:3]),
        }
        mcp_filename = "mcp_config.json.example" if portable else "mcp_config.json"
        files: dict[str, str] = {
            "plugin.json": json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
            mcp_filename: json.dumps(
                self.build_mcp_config(spec, runtime, portable=portable),
                indent=2,
                ensure_ascii=False,
            ) + "\n",
            "rules/AGENTS.md": spec.render_rules_markdown(),
            f"skills/{spec.skill_name}/SKILL.md": spec.render_skill_markdown(),
            "hooks.json": json.dumps(
                self._build_hooks_manifest(runtime, portable=portable),
                indent=2,
                ensure_ascii=False,
            ) + "\n",
            "hooks/loom_hook.py": self.render_hook_dispatcher_py(spec, hook_mode="agy-hook"),
        }
        svg = spec.load_logo_svg(runtime.repo_root)
        if svg:
            files["assets/logo.svg"] = svg
        if portable:
            files["README.md"] = self._render_readme(spec)
        return files

    def install(
        self, spec: PluginSpec, runtime: RuntimeEnv, *, dry_run: bool = False
    ) -> InstallReport:
        target = self.detect_target(runtime) or (runtime.home / ".gemini" / "config" / "plugins" / spec.name)
        files = self.render_bundle(spec, runtime, portable=False)
        written = self.write_bundle(target, files, dry_run=dry_run)
        return InstallReport(
            platform=self.platform_id,
            installed=not dry_run,
            target=str(target),
            files_written=written,
            notes=["Auto-discovered by Antigravity Language Server under ~/.gemini/config/plugins/loom."],
        )

    def verify(self, spec: PluginSpec, runtime: RuntimeEnv) -> VerifyReport:
        target = self.detect_target(runtime)
        if target is None or not target.is_dir():
            return VerifyReport(
                platform=self.platform_id,
                ok=False,
                target=str(target or ""),
                errors=["Antigravity plugin directory not found."],
            )
        checks: list[str] = []
        errors: list[str] = []
        for rel in (
            "plugin.json",
            "mcp_config.json",
            "hooks.json",
            "hooks/loom_hook.py",
            "rules/AGENTS.md",
            f"skills/{spec.skill_name}/SKILL.md",
        ):
            p = target / rel
            if not p.is_file():
                errors.append(f"Missing {rel}")
                continue
            if rel.endswith(".json"):
                try:
                    data = self.validate_json_file(p)
                    if rel == "mcp_config.json" and spec.mcp_server_name not in (data.get("mcpServers") or {}):
                        errors.append(f"mcpServers.{spec.mcp_server_name} missing in {rel}")
                    elif rel == "hooks.json":
                        hooks_map = data.get("loom-relay") or {}
                        missing = [ev for ev in self.hook_events() if ev not in hooks_map]
                        if missing:
                            errors.append(f"hooks.json missing events: {', '.join(missing)}")
                        else:
                            checks.append("OK hooks.json")
                    else:
                        checks.append(f"OK {rel}")
                except Exception as exc:
                    errors.append(f"Invalid JSON in {rel}: {exc}")
            elif rel.endswith(".py"):
                try:
                    py_compile.compile(str(p), doraise=True)
                    checks.append(f"OK {rel} (py_compile)")
                except Exception as exc:
                    errors.append(f"Invalid Python in {rel}: {exc}")
            else:
                checks.append(f"OK {rel}")
        svg = target / "assets" / "logo.svg"
        if svg.is_file():
            try:
                vb = self.validate_svg_file(svg)
                checks.append(f"OK assets/logo.svg (viewBox={vb})")
            except Exception as exc:
                errors.append(f"Invalid SVG assets/logo.svg: {exc}")
        return VerifyReport(
            platform=self.platform_id,
            ok=not errors,
            target=str(target),
            checks=checks,
            errors=errors,
        )

    def _build_hooks_manifest(self, runtime: RuntimeEnv, *, portable: bool = False) -> dict:
        py_cmd = self.hook_python_cmd(runtime, portable=portable)
        hook_cfg = {
            ev: [
                {
                    "type": "command",
                    "command": f'"{py_cmd}" hooks/loom_hook.py {ev}',
                    "timeout": 5,
                }
            ]
            for ev in self.hook_events()
        }
        return {"loom-relay": hook_cfg}

    @staticmethod
    def _render_readme(spec: PluginSpec) -> str:
        return (
            f"# {spec.display_name} — Antigravity Plugin\n\n"
            "Generated from `loom.plugins.AntigravityPluginAdapter`.\n"
            f"Shares the single-instance LOOM sidecar (`127.0.0.1:{spec.sidecar_port}`) "
            "with Hermes, Claude Code, and Claude Desktop.\n\n"
            "## Quick Install\n\n"
            "```powershell\n"
            "python -m loom.plugins install --platform antigravity\n"
            "```\n"
        )
