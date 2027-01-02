"""Claude Code host plugin adapter."""
from __future__ import annotations

import json
import py_compile
from pathlib import Path

from loom.plugins.base import (
    CAP_AUTO_INJECT,
    CAP_CLI_VALIDATE,
    CAP_COMPACTION_HOOKS,
    CAP_HOOKS,
    CAP_IDLE_WAKEUP,
    CAP_MARKETPLACE,
    CAP_MCP,
    CAP_MIDTURN_RELAY,
    CAP_RELAY_AUTO,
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


class ClaudeCodePluginAdapter(SidecarHookMixin, McpStdioMixin, HostPluginAdapter):
    """Packages LOOM as a native Claude Code plugin (.claude-plugin + .mcp.json + hooks + skills).

    Supports both:
      1. Direct user-local plugin installation at ~/.claude/skills/loom/ (auto-loaded as loom@skills-dir),
      2. Portable marketplace-ready layout (.claude-plugin/plugin.json + marketplace.json) in the LOOM repo.

    Idle wake-up: SessionStart and Stop also start an ``asyncRewake`` background hook
    (``loom_hook.py RelayWait``) that blocks on the relay hub and exits 2 with the peer
    message on stderr, which Claude Code turns into a turn on the idle session.
    """

    REWAKE_EVENTS = ("SessionStart", "Stop")
    REWAKE_TIMEOUT_S = 3600

    platform_id = "claude-code"
    display_name = "Claude Code"
    capabilities = frozenset({
        CAP_MCP,
        CAP_SKILLS,
        CAP_HOOKS,
        CAP_SIDECAR_HTTP,
        CAP_AUTO_INJECT,
        CAP_RELAY_AUTO,
        CAP_MIDTURN_RELAY,
        CAP_COMPACTION_HOOKS,
        CAP_IDLE_WAKEUP,
        CAP_MARKETPLACE,
        CAP_CLI_VALIDATE,
    })

    def hook_events(self) -> tuple[str, ...]:
        return ("SessionStart", "UserPromptSubmit", "PostToolUse", "Stop", "PreCompact", "SessionEnd")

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
            "hooks/hooks.json": json.dumps(
                self._build_hooks_manifest(runtime, portable=portable),
                indent=2,
                ensure_ascii=False,
            ) + "\n",
            "hooks/loom_hook.py": self.render_hook_dispatcher_py(spec),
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
            "hooks/hooks.json",
            "hooks/loom_hook.py",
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
                    elif rel == "hooks/hooks.json":
                        hooks_map = data.get("hooks") or {}
                        missing = [ev for ev in self.hook_events() if ev not in hooks_map]
                        no_wake = [
                            ev for ev in self.REWAKE_EVENTS
                            if not any(
                                h.get("asyncRewake") and "RelayWait" in str(h.get("command", ""))
                                for group in hooks_map.get(ev) or []
                                for h in group.get("hooks") or []
                            )
                        ]
                        if missing:
                            errors.append(f"hooks/hooks.json missing events: {', '.join(missing)}")
                        elif no_wake:
                            errors.append(f"hooks/hooks.json lacks the asyncRewake relay hook on: {', '.join(no_wake)}")
                        else:
                            checks.append("OK hooks/hooks.json (incl. asyncRewake relay wake-up)")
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
        return VerifyReport(
            platform=self.platform_id,
            ok=not errors,
            target=str(target),
            checks=checks,
            errors=errors,
        )

    def _build_hooks_manifest(self, runtime: RuntimeEnv, *, portable: bool = False) -> dict:
        py_cmd = self.hook_python_cmd(runtime, portable=portable)
        script = f'"{py_cmd}" "${{CLAUDE_PLUGIN_ROOT}}/hooks/loom_hook.py"'
        hooks_map: dict[str, list] = {}
        for ev in self.hook_events():
            hooks = [{"type": "command", "command": f"{script} {ev}", "timeout": 5}]
            if ev in self.REWAKE_EVENTS:
                hooks.append({
                    "type": "command",
                    "command": f"{script} RelayWait",
                    "asyncRewake": True,
                    "timeout": self.REWAKE_TIMEOUT_S,
                })
            hooks_map[ev] = [{"hooks": hooks}]
        return {
            "description": (
                "LOOM sidecar auto-register, passive RAG/relay injection, idle wake-up on peer "
                "relay messages (asyncRewake), and ephemeral cleanup."
            ),
            "hooks": hooks_map,
        }

    @staticmethod
    def _render_readme(spec: PluginSpec) -> str:
        return (
            f"# {spec.display_name} — Claude Code Plugin\n\n"
            f"{spec.display_name} connects Claude Code to the shared single-instance LOOM "
            f"local RAG & ephemeral relay sidecar on `127.0.0.1:{spec.sidecar_port}`, exposing "
            "`loom_query`, `loom_solidify`, `loom_health`, `loom_flywheel`, and `loom_relay` "
            "over stdio MCP alongside native lifecycle hooks (`SessionStart`, `UserPromptSubmit`, "
            "`PostToolUse`, `Stop`, `PreCompact`, `SessionEnd`) and the `loom-rag` skill. A background "
            "`asyncRewake` hook after `SessionStart` and `Stop` wakes an idle session the moment a peer "
            "relay message arrives (no polling schedule, no `--channels` flag). It shares one ONNX `multilingual-e5-small` model "
            "and one ChromaDB handle across Hermes, Antigravity, Claude Code, and Claude Desktop with "
            "zero HNSW lock conflicts.\n\n"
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
