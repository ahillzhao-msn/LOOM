"""DeepSeek Harness (dsh) host plugin adapter (Cordis MCP + Claude-Code hook bridge + skill)."""
from __future__ import annotations

import json
import os
import py_compile
import shutil
from pathlib import Path
from typing import Any

from loom.plugins.base import (
    CAP_AUTO_INJECT,
    CAP_HOOKS,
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


class DeepSeekHarnessPluginAdapter(SidecarHookMixin, McpStdioMixin, HostPluginAdapter):
    """Packages LOOM for DeepSeek Harness (dsh) via Cordis profile patch + live skill + hooks.

    Uses DSH's first-party Cordis plugins already bundled in ~/.dsh/profiles:
      1. @deepseek-ai/dsh-mcp-client        -> mounts mcp__loom__* tools over stdio
      2. @deepseek-ai/dsh-hooks-claude-code -> runs LOOM hooks (SessionStart, UserPromptSubmit, PostToolUse, Stop)
      3. @deepseek-ai/dsh-skill-filesystem  -> auto-discovers ~/.dsh/skills/loom-rag/SKILL.md (live watched)
    """

    platform_id = "deepseek-harness"
    display_name = "DeepSeek Harness (dsh)"
    capabilities = frozenset({
        CAP_MCP,
        CAP_SKILLS,
        CAP_HOOKS,
        CAP_SIDECAR_HTTP,
        CAP_AUTO_INJECT,
        CAP_RELAY_AUTO,
        CAP_MIDTURN_RELAY,
    })

    def hook_events(self) -> tuple[str, ...]:
        return ("SessionStart", "UserPromptSubmit", "PostToolUse", "Stop")

    def detect_dsh_home(self, runtime: RuntimeEnv) -> Path | None:
        env_home = os.environ.get("DSH_HOME", "").strip()
        if env_home:
            p = Path(env_home)
            if p.is_dir():
                return p
        default_home = runtime.home / ".dsh"
        if default_home.is_dir():
            return default_home
        return None

    def _profile_patch_files(self, dsh_home: Path) -> list[Path]:
        profiles_dir = dsh_home / "profiles"
        if not profiles_dir.is_dir():
            return []
        found: list[Path] = []
        for child in sorted(profiles_dir.iterdir()):
            if not child.is_dir() or child.name == "node_modules":
                continue
            patch_file = child / "cordis.patch.yml"
            if patch_file.is_file() or (child / "cordis.yml").is_file():
                found.append(patch_file)
        return found

    def detect_target(self, runtime: RuntimeEnv) -> Path | None:
        dsh_home = self.detect_dsh_home(runtime)
        if dsh_home is None:
            return None
        patches = self._profile_patch_files(dsh_home)
        if patches:
            return patches[0]
        return dsh_home / "plugins" / "loom"

    def _build_hooks_manifest(self, runtime: RuntimeEnv, *, portable: bool = False) -> dict[str, Any]:
        py_cmd = self.hook_python_cmd(runtime, portable=portable)
        hooks_map = {
            ev: [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": f'"{py_cmd}" "${{CLAUDE_PLUGIN_ROOT}}/hooks/loom_hook.py" {ev}',
                            "timeout": 5,
                        }
                    ]
                }
            ]
            for ev in self.hook_events()
        }
        return {
            "description": "LOOM sidecar auto-register, passive RAG/relay injection, and mid-turn steering for DeepSeek Harness.",
            "hooks": hooks_map,
        }

    def _build_patch_rows(
        self,
        spec: PluginSpec,
        runtime: RuntimeEnv,
        plugin_root: str,
        *,
        portable: bool = False,
    ) -> list[dict[str, Any]]:
        mcp_entry = self.build_mcp_entry(runtime, portable=portable)
        env = dict(mcp_entry["env"])
        env["LOOM_HOST"] = self.platform_id
        hooks_path = f"{plugin_root}/hooks/hooks.json"
        return [
            {
                "id": f"mcp-{spec.mcp_server_name}",
                "name": "@deepseek-ai/dsh-mcp-client",
                "config": {
                    "serverName": spec.mcp_server_name,
                    "transport": "stdio",
                    "command": mcp_entry["command"],
                    "args": mcp_entry["args"],
                    "env": env,
                },
            },
            {
                "id": f"hooks-{spec.name}",
                "name": "@deepseek-ai/dsh-hooks-claude-code",
                "config": {
                    "configPath": hooks_path,
                    "pluginRoot": plugin_root,
                    "defaultTimeoutMs": 5000,
                },
            },
        ]

    @staticmethod
    def _merge_cordis_patch(
        patch_path: Path,
        rows: list[dict[str, Any]],
        *,
        backup: bool = True,
    ) -> None:
        """Idempotently merge LOOM insert rows into a Cordis patch YAML list without dropping siblings."""
        import yaml

        patch_path.parent.mkdir(parents=True, exist_ok=True)
        raw = patch_path.read_text(encoding="utf-8") if patch_path.exists() else ""
        if backup and patch_path.exists():
            bak = patch_path.with_suffix(patch_path.suffix + ".bak-pre-loom")
            if not bak.exists():
                shutil.copy2(patch_path, bak)

        data = yaml.safe_load(raw) if raw.strip() else []
        if not isinstance(data, list):
            data = []

        target_ids = {r["id"] for r in rows}
        # Strip any prior LOOM rows across existing insert blocks while preserving all other entries
        cleaned_entries: list[Any] = []
        for entry in data:
            if isinstance(entry, dict) and isinstance(entry.get("insert"), list):
                kept = [
                    item
                    for item in entry["insert"]
                    if not (isinstance(item, dict) and item.get("id") in target_ids)
                ]
                if kept:
                    new_entry = dict(entry)
                    new_entry["insert"] = kept
                    cleaned_entries.append(new_entry)
            else:
                cleaned_entries.append(entry)

        cleaned_entries.append({"insert": rows})
        header = (
            "# Cordis profile patch layer (managed LOOM rows: mcp-loom, hooks-loom).\n"
            "# Preserves all non-LOOM entries; live-reloaded when patchReload: live.\n"
        )
        rendered = header + yaml.safe_dump(
            cleaned_entries,
            sort_keys=False,
            allow_unicode=True,
            default_flow_style=False,
        )
        parsed = yaml.safe_load(rendered)
        assert isinstance(parsed, list)
        patch_path.write_text(rendered, encoding="utf-8")

    def render_bundle(
        self, spec: PluginSpec, runtime: RuntimeEnv, *, portable: bool = False
    ) -> dict[str, str]:
        import yaml

        plugin_root = "<HOME>/.dsh/plugins/loom" if portable else (
            (self.detect_dsh_home(runtime) or (runtime.home / ".dsh")) / "plugins" / spec.name
        ).as_posix()
        patch_rows = self._build_patch_rows(spec, runtime, plugin_root, portable=portable)
        patch_yaml = (
            "# Merge into ~/.dsh/profiles/<profile>/cordis.patch.yml\n"
            + yaml.safe_dump(
                [{"insert": patch_rows}],
                sort_keys=False,
                allow_unicode=True,
                default_flow_style=False,
            )
        )
        return {
            "hooks/hooks.json": json.dumps(
                self._build_hooks_manifest(runtime, portable=portable),
                indent=2,
                ensure_ascii=False,
            ) + "\n",
            "hooks/loom_hook.py": self.render_hook_dispatcher_py(spec, hook_mode="dsh-hook"),
            f"skills/{spec.skill_name}/SKILL.md": spec.render_skill_markdown(),
            "cordis.patch.example.yml": patch_yaml,
            "README.md": self._render_readme(spec),
        }

    def install(
        self, spec: PluginSpec, runtime: RuntimeEnv, *, dry_run: bool = False
    ) -> InstallReport:
        dsh_home = self.detect_dsh_home(runtime)
        if dsh_home is None:
            return InstallReport(
                platform=self.platform_id,
                installed=False,
                target="",
                notes=["DeepSeek Harness home (~/.dsh) not found on this machine."],
            )

        plugin_dir = dsh_home / "plugins" / spec.name
        skill_dir = dsh_home / "skills" / spec.skill_name
        bundle = self.render_bundle(spec, runtime, portable=False)

        plugin_files = {
            "hooks/hooks.json": bundle["hooks/hooks.json"],
            "hooks/loom_hook.py": bundle["hooks/loom_hook.py"],
        }
        written = self.write_bundle(plugin_dir, plugin_files, dry_run=dry_run)

        skill_path = skill_dir / "SKILL.md"
        written.append(str(skill_path))
        if not dry_run:
            skill_path.parent.mkdir(parents=True, exist_ok=True)
            skill_path.write_text(bundle[f"skills/{spec.skill_name}/SKILL.md"], encoding="utf-8")

        patch_files = self._profile_patch_files(dsh_home)
        patch_rows = self._build_patch_rows(spec, runtime, plugin_dir.as_posix(), portable=False)
        notes: list[str] = []
        for pf in patch_files:
            written.append(str(pf))
            if not dry_run:
                self._merge_cordis_patch(pf, patch_rows, backup=True)
            notes.append(f"Merged mcp-{spec.mcp_server_name} & hooks-{spec.name} into {pf.parent.name}/cordis.patch.yml.")

        if not patch_files:
            notes.append("No ~/.dsh/profiles/*/cordis.patch.yml found; hooks and skill staged only.")
        notes.append("Verify composed profile config with: dsh --profile web --dump-config")

        return InstallReport(
            platform=self.platform_id,
            installed=not dry_run,
            target=str(patch_files[0] if patch_files else plugin_dir),
            files_written=written,
            notes=notes,
        )

    def verify(self, spec: PluginSpec, runtime: RuntimeEnv) -> VerifyReport:
        import yaml

        dsh_home = self.detect_dsh_home(runtime)
        if dsh_home is None:
            return VerifyReport(
                platform=self.platform_id,
                ok=False,
                target="",
                errors=["DeepSeek Harness home (~/.dsh) not found."],
            )

        plugin_dir = dsh_home / "plugins" / spec.name
        skill_path = dsh_home / "skills" / spec.skill_name / "SKILL.md"
        checks: list[str] = []
        errors: list[str] = []

        hooks_json = plugin_dir / "hooks" / "hooks.json"
        if hooks_json.is_file():
            try:
                data = self.validate_json_file(hooks_json)
                hooks_map = data.get("hooks") or {}
                missing = [ev for ev in self.hook_events() if ev not in hooks_map]
                if missing:
                    errors.append(f"hooks.json missing events: {', '.join(missing)}")
                else:
                    checks.append("OK plugins/loom/hooks/hooks.json")
            except Exception as exc:
                errors.append(f"Invalid hooks.json: {exc}")
        else:
            errors.append("Missing plugins/loom/hooks/hooks.json")

        hook_py = plugin_dir / "hooks" / "loom_hook.py"
        if hook_py.is_file():
            try:
                py_compile.compile(str(hook_py), doraise=True)
                checks.append("OK plugins/loom/hooks/loom_hook.py (py_compile)")
            except Exception as exc:
                errors.append(f"Invalid Python in loom_hook.py: {exc}")
        else:
            errors.append("Missing plugins/loom/hooks/loom_hook.py")

        if skill_path.is_file():
            checks.append(f"OK skills/{spec.skill_name}/SKILL.md")
        else:
            errors.append(f"Missing skills/{spec.skill_name}/SKILL.md")

        patch_files = self._profile_patch_files(dsh_home)
        for pf in patch_files:
            try:
                parsed = yaml.safe_load(pf.read_text(encoding="utf-8")) or []
                ids = {
                    item.get("id")
                    for entry in parsed
                    if isinstance(entry, dict) and isinstance(entry.get("insert"), list)
                    for item in entry["insert"]
                    if isinstance(item, dict)
                }
                need = {f"mcp-{spec.mcp_server_name}", f"hooks-{spec.name}"}
                if need.issubset(ids):
                    checks.append(f"OK {pf.parent.name}/cordis.patch.yml ({', '.join(sorted(need))})")
                else:
                    errors.append(f"{pf} missing rows: {', '.join(sorted(need - ids))}")
            except Exception as exc:
                errors.append(f"Invalid YAML in {pf}: {exc}")

        return VerifyReport(
            platform=self.platform_id,
            ok=not errors,
            target=str(patch_files[0] if patch_files else plugin_dir),
            checks=checks,
            errors=errors,
        )

    @staticmethod
    def _render_readme(spec: PluginSpec) -> str:
        return (
            f"# {spec.display_name} — DeepSeek Harness (`dsh`) Integration\n\n"
            "Generated from `loom.plugins.DeepSeekHarnessPluginAdapter`.\n"
            f"Connects DeepSeek Harness to the shared single-instance LOOM sidecar (`127.0.0.1:{spec.sidecar_port}`) "
            "using first-party Cordis bridges:\n\n"
            "- `@deepseek-ai/dsh-mcp-client` (`mcp__loom__loom_query`, `loom_solidify`, `loom_health`, `loom_flywheel`, `loom_relay`)\n"
            "- `@deepseek-ai/dsh-hooks-claude-code` (`SessionStart`, `UserPromptSubmit`, `PostToolUse`, `Stop`)\n"
            "- `@deepseek-ai/dsh-skill-filesystem` (`~/.dsh/skills/loom-rag/SKILL.md`)\n\n"
            "## Quick Install\n\n"
            "```powershell\n"
            "python -m loom.plugins install --platform deepseek-harness\n"
            "python -m loom.plugins verify --platform deepseek-harness\n"
            "dsh --profile web --dump-config\n"
            "```\n"
        )
