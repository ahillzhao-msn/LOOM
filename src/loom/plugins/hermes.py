"""Hermes Agent host plugin adapter (native lifecycle hooks and tools over sidecar HTTP)."""
from __future__ import annotations

import os
import py_compile
import shutil
from pathlib import Path

from loom.plugins.base import (
    CAP_AUTO_INJECT,
    CAP_COMPACTION_HOOKS,
    CAP_HOOKS,
    CAP_IDLE_WAKEUP,
    CAP_MCP,
    CAP_MIDTURN_RELAY,
    CAP_NATIVE_PLUGIN,
    CAP_RELAY_AUTO,
    CAP_SIDECAR_HTTP,
    HostPluginAdapter,
    InstallReport,
    McpStdioMixin,
    PluginSpec,
    RuntimeEnv,
    SidecarHookMixin,
    VerifyReport,
)


class HermesPluginAdapter(SidecarHookMixin, McpStdioMixin, HostPluginAdapter):
    """Packages LOOM for Hermes Agent & Hermes Desktop (10 lifecycle hooks + 5 native tools).

    Provides both:
      1. Passive auto-injection, mid-turn ephemeral relay, compaction refresh, & new-tool
         solidification via stdlib hooks (plugins/loom-hooks),
      2. Active tools (loom_query / loom_solidify / loom_health / loom_flywheel / loom_relay)
         registered in-process with ctx.register_tool, sharing ~/.loom/sidecar and 127.0.0.1:7790.

    No MCP server is configured; install() removes the mcp_servers.loom entry that earlier
    versions wrote to config.yaml, which would otherwise expose every tool twice.

    Idle wake-up: one blocking relay listener per session hands peer messages to
    ctx.inject_message, which Hermes gates behind plugins.entries.loom-hooks.
    allow_gateway_injection; install() grants it.
    """

    platform_id = "hermes"
    display_name = "Hermes Agent / Desktop"
    capabilities = frozenset({
        CAP_NATIVE_PLUGIN,
        CAP_HOOKS,
        CAP_SIDECAR_HTTP,
        CAP_AUTO_INJECT,
        CAP_RELAY_AUTO,
        CAP_MIDTURN_RELAY,
        CAP_COMPACTION_HOOKS,
        CAP_IDLE_WAKEUP,
        CAP_MCP,
    })

    def hook_events(self) -> tuple[str, ...]:
        return (
            "on_session_start",
            "pre_llm_call",
            "pre_tool_call",
            "post_tool_call",
            "transform_tool_result",
            "post_llm_call",
            "post_api_request",
            "post_compaction",
            "on_session_end",
            "on_session_finalize",
        )

    def detect_hermes_home(self, runtime: RuntimeEnv) -> Path | None:
        local_app = Path(os.environ.get("LOCALAPPDATA", runtime.home / "AppData" / "Local"))
        win_home = local_app / "hermes"
        if (win_home / "plugins").is_dir() or (win_home / "config.yaml").is_file():
            return win_home
        hermes_home = Path(os.environ.get("HERMES_HOME", runtime.home / ".hermes"))
        if (hermes_home / "plugins").is_dir() or (hermes_home / "config.yaml").is_file():
            return hermes_home
        return None

    def detect_target(self, runtime: RuntimeEnv) -> Path | None:
        home = self.detect_hermes_home(runtime)
        return (home / "plugins" / "loom-hooks") if home is not None else None

    def render_bundle(
        self, spec: PluginSpec, runtime: RuntimeEnv, *, portable: bool = False
    ) -> dict[str, str]:
        files: dict[str, str] = {
            "plugin.yaml": self._render_plugin_yaml(spec),
            "__init__.py": self._render_init_py(spec),
        }
        if portable:
            files["README.md"] = self._render_readme(spec)
        return files

    def install(
        self, spec: PluginSpec, runtime: RuntimeEnv, *, dry_run: bool = False
    ) -> InstallReport:
        hermes_home = self.detect_hermes_home(runtime)
        if hermes_home is None:
            return InstallReport(
                platform=self.platform_id,
                installed=False,
                target="",
                notes=["Hermes home directory not found on this machine."],
            )
        target = hermes_home / "plugins" / "loom-hooks"
        notes: list[str] = []
        existing_init = target / "__init__.py"
        if not dry_run and existing_init.is_file():
            bak = target / "__init__.py.bak-pre-unified"
            if not bak.exists():
                shutil.copy2(existing_init, bak)
                notes.append(f"Backed up previous __init__.py to {bak.name}.")
        files = self.render_bundle(spec, runtime, portable=False)
        written = self.write_bundle(target, files, dry_run=dry_run)

        cfg_yaml = hermes_home / "config.yaml"
        if cfg_yaml.is_file() and self._remove_legacy_mcp_entry(
            cfg_yaml, spec.mcp_server_name, dry_run=dry_run
        ):
            written.append(str(cfg_yaml))
            notes.append(
                f"Removed legacy mcp_servers.{spec.mcp_server_name} from {cfg_yaml.name}; "
                "the plugin registers the LOOM tools itself."
            )
        if cfg_yaml.is_file() and self._grant_injection(cfg_yaml, dry_run=dry_run):
            if str(cfg_yaml) not in written:
                written.append(str(cfg_yaml))
            notes.append(
                f"Set plugins.entries.{self.PLUGIN_ID}.allow_gateway_injection: true so peer relay "
                "messages can start a turn on an idle session."
            )
        notes.append(
            "Updated loom-hooks with zero-side-effect register() and HTTP /solidify "
            "via the shared LOOM sidecar. Restart Hermes Desktop to load changes."
        )
        return InstallReport(
            platform=self.platform_id,
            installed=not dry_run,
            target=str(target),
            files_written=written,
            notes=notes,
        )

    PLUGIN_ID = "loom-hooks"

    @classmethod
    def _injection_granted(cls, data: object) -> bool:
        plugins = data.get("plugins") if isinstance(data, dict) else None
        entries = plugins.get("entries") if isinstance(plugins, dict) else None
        entry = entries.get(cls.PLUGIN_ID) if isinstance(entries, dict) else None
        return isinstance(entry, dict) and entry.get("allow_gateway_injection") is True

    @classmethod
    def _grant_injection(cls, config_path: Path, *, dry_run: bool = False) -> bool:
        """Set plugins.entries.loom-hooks.allow_gateway_injection: true, keeping comments and layout."""
        import copy

        import yaml

        raw = config_path.read_text(encoding="utf-8")
        data = yaml.safe_load(raw) if raw.strip() else {}
        if not isinstance(data, dict) or cls._injection_granted(data):
            return False
        if dry_run:
            return True
        expected = copy.deepcopy(data)
        plugins = expected.get("plugins")
        if not isinstance(plugins, dict):
            plugins = expected["plugins"] = {}
        entries = plugins.get("entries")
        if not isinstance(entries, dict):
            entries = plugins["entries"] = {}
        entry = entries.get(cls.PLUGIN_ID)
        if not isinstance(entry, dict):
            entry = entries[cls.PLUGIN_ID] = {}
        entry["allow_gateway_injection"] = True

        lines = raw.splitlines(keepends=True)
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"

        def find(prefix: str, lo: int, hi: int) -> int | None:
            return next((i for i in range(lo, hi) if lines[i].rstrip("\r\n") == prefix), None)

        def block_end(start: int) -> int:
            indent = len(lines[start]) - len(lines[start].lstrip())
            last = start
            for i in range(start + 1, len(lines)):
                text = lines[i].strip()
                if not text or text.startswith("#"):
                    continue
                width = len(lines[i]) - len(lines[i].lstrip())
                if width < indent or (width == indent and not text.startswith("- ")):
                    break
                last = i
            return last + 1

        top = find("plugins:", 0, len(lines))
        if top is None:
            lines += ["plugins:\n", "  entries:\n", f"    {cls.PLUGIN_ID}:\n", "      allow_gateway_injection: true\n"]
        else:
            ent = find("  entries:", top + 1, block_end(top))
            if ent is None:
                lines[top + 1:top + 1] = ["  entries:\n", f"    {cls.PLUGIN_ID}:\n", "      allow_gateway_injection: true\n"]
            else:
                own = find(f"    {cls.PLUGIN_ID}:", ent + 1, block_end(ent))
                if own is None:
                    lines[ent + 1:ent + 1] = [f"    {cls.PLUGIN_ID}:\n", "      allow_gateway_injection: true\n"]
                else:
                    lines[own + 1:own + 1] = ["      allow_gateway_injection: true\n"]
        updated = "".join(lines)
        try:
            ok = (yaml.safe_load(updated) or {}) == expected
        except yaml.YAMLError:
            ok = False
        if not ok:
            # Unusual layout (flow style, other indents): rewrite rather than risk a bad edit.
            updated = yaml.safe_dump(expected, sort_keys=False, allow_unicode=True, default_flow_style=False)
        bak = config_path.with_suffix(config_path.suffix + ".bak-pre-loom-wake")
        if not bak.exists():
            shutil.copy2(config_path, bak)
        config_path.write_text(updated, encoding="utf-8")
        return True

    @staticmethod
    def _legacy_mcp_entry(data: object, server_name: str) -> bool:
        """Whether config data holds the LOOM stdio bridge entry written by earlier versions."""
        servers = data.get("mcp_servers") if isinstance(data, dict) else None
        entry = servers.get(server_name) if isinstance(servers, dict) else None
        args = entry.get("args") if isinstance(entry, dict) else None
        return any(str(a).replace("\\", "/").endswith("/.loom/sidecar/mcp_server.py") for a in args or [])

    @classmethod
    def _remove_legacy_mcp_entry(cls, config_path: Path, server_name: str, *, dry_run: bool = False) -> bool:
        """Drop mcp_servers.<server_name>, keeping every other line (and comment) as it is."""
        import yaml

        raw = config_path.read_text(encoding="utf-8")
        data = yaml.safe_load(raw) if raw.strip() else {}
        if not cls._legacy_mcp_entry(data, server_name):
            return False
        if dry_run:
            return True
        expected = dict(data)
        siblings = {k: v for k, v in data["mcp_servers"].items() if k != server_name}
        if siblings:
            expected["mcp_servers"] = siblings
        else:
            del expected["mcp_servers"]

        def block_end(lines: list[str], start: int) -> int:
            indent = len(lines[start]) - len(lines[start].lstrip())
            last = start
            for i in range(start + 1, len(lines)):
                text = lines[i].strip()
                if not text or text.startswith("#"):
                    continue
                # A sequence may sit at the same indent as its key.
                width = len(lines[i]) - len(lines[i].lstrip())
                if width < indent or (width == indent and not text.startswith("- ")):
                    break
                last = i
            return last + 1

        lines = raw.splitlines(keepends=True)
        start = next((i for i, ln in enumerate(lines) if ln.startswith("mcp_servers:")), None)
        if start is not None and siblings:
            stop = block_end(lines, start)
            start = next(
                (i for i in range(start + 1, stop) if lines[i].strip().startswith(f"{server_name}:")), None
            )
        if start is not None:
            del lines[start:block_end(lines, start)]
        updated = "".join(lines)
        if (yaml.safe_load(updated) or {}) != expected:
            # Unusual layout (flow style, anchors): rewrite the file rather than risk a bad edit.
            updated = yaml.safe_dump(expected, sort_keys=False, allow_unicode=True, default_flow_style=False)
        bak = config_path.with_suffix(config_path.suffix + ".bak-pre-loom-native")
        if not bak.exists():
            shutil.copy2(config_path, bak)
        config_path.write_text(updated, encoding="utf-8")
        return True

    def verify(self, spec: PluginSpec, runtime: RuntimeEnv) -> VerifyReport:
        hermes_home = self.detect_hermes_home(runtime)
        target = (hermes_home / "plugins" / "loom-hooks") if hermes_home else None
        if target is None or not target.is_dir():
            return VerifyReport(
                platform=self.platform_id,
                ok=False,
                target=str(target or ""),
                errors=["Hermes loom-hooks plugin directory not found."],
            )
        checks: list[str] = []
        errors: list[str] = []
        manifest = target / "plugin.yaml"
        init_py = target / "__init__.py"

        if manifest.is_file():
            text = manifest.read_text(encoding="utf-8")
            if "name: loom-hooks" in text and "pre_llm_call" in text:
                checks.append("OK plugin.yaml")
            else:
                errors.append("plugin.yaml missing required loom-hooks metadata")
        else:
            errors.append("Missing plugin.yaml")

        if init_py.is_file():
            try:
                py_compile.compile(str(init_py), doraise=True)
                src = init_py.read_text(encoding="utf-8")
                if "def register(" in src and ("hook_client" in src or "/pre_llm_call" in src) and "/solidify" in src and "ctx.register_tool(" in src:
                    checks.append("OK __init__.py (py_compile + hook_client + native tools)")
                else:
                    errors.append("__init__.py missing expected register(), native tools or sidecar HTTP routes")
                if "RelayWatcher" in src and "inject_message" in src:
                    checks.append("OK __init__.py relay wake-up listener")
                else:
                    errors.append("__init__.py lacks the relay wake-up listener (reinstall the plugin)")
            except Exception as exc:
                errors.append(f"Invalid Python in __init__.py: {exc}")
        else:
            errors.append("Missing __init__.py")

        cfg_yaml = hermes_home / "config.yaml" if hermes_home else None
        if cfg_yaml and cfg_yaml.is_file():
            try:
                import yaml

                data = yaml.safe_load(cfg_yaml.read_text(encoding="utf-8")) or {}
                if self._legacy_mcp_entry(data, spec.mcp_server_name):
                    errors.append(
                        f"legacy mcp_servers.{spec.mcp_server_name} in config.yaml duplicates the plugin tools"
                    )
                else:
                    checks.append("OK config.yaml (no duplicate MCP entry)")
                if self._injection_granted(data):
                    checks.append(f"OK plugins.entries.{self.PLUGIN_ID}.allow_gateway_injection")
                else:
                    errors.append(
                        f"plugins.entries.{self.PLUGIN_ID}.allow_gateway_injection is not true: "
                        "relay messages cannot wake an idle session"
                    )
            except Exception as exc:
                errors.append(f"Invalid YAML in config.yaml: {exc}")

        return VerifyReport(
            platform=self.platform_id,
            ok=not errors,
            target=str(target),
            checks=checks,
            errors=errors,
        )

    @staticmethod
    def _render_plugin_yaml(spec: PluginSpec) -> str:
        return (
            "name: loom-hooks\n"
            f"version: {spec.version}\n"
            "description: >\n"
            "  LOOM knowledge flywheel as native Hermes lifecycle hooks backed by the\n"
            f"  single-instance LOOM sidecar (127.0.0.1:{spec.sidecar_port}):\n"
            "    on_session_start -> non-blocking sidecar warm-up\n"
            "    pre_llm_call     -> HTTP /pre_llm_call context injection (0.8s budget)\n"
            "    pre_tool_call    -> observe tool path before write\n"
            "    post_tool_call   -> 6-condition new-tool filter -> HTTP /solidify\n"
            "    post_llm_call    -> lightweight YiCeNet flywheel reward signal\n"
            "    post_api_request -> accumulate per-session token usage\n"
            "    relay listener   -> peer messages wake an idle session (ctx.inject_message)\n"
            f"author: {spec.author}\n"
            "provides_tools:\n"
            + "".join(f"  - {tool['name']}\n" for tool in spec.mcp_tools)
            + "hooks:\n"
            "  - on_session_start\n"
            "  - pre_llm_call\n"
            "  - pre_tool_call\n"
            "  - post_tool_call\n"
            "  - transform_tool_result\n"
            "  - post_llm_call\n"
            "  - post_api_request\n"
            "  - post_compaction\n"
            "  - on_session_end\n"
            "  - on_session_finalize\n"
        )

    @staticmethod
    def _render_init_py(spec: PluginSpec) -> str:
        """The plugin source lives in templates/hermes_loom_hooks.py (a real, lintable module)."""
        src = (Path(__file__).resolve().parent / "templates" / "hermes_loom_hooks.py").read_text(encoding="utf-8")
        port = str(spec.sidecar_port)
        return src.replace("127.0.0.1:7790", f"127.0.0.1:{port}").replace(
            "_DEFAULT_PORT = 7790", f"_DEFAULT_PORT = {port}"
        )

    @staticmethod
    def _render_readme(spec: PluginSpec) -> str:
        return (
            f"# {spec.display_name} — Hermes Agent Plugin (`loom-hooks`)\n\n"
            "Generated from `loom.plugins.HermesPluginAdapter`.\n"
            f"Connects Hermes Agent to the shared LOOM sidecar (`127.0.0.1:{spec.sidecar_port}`) with "
            "10 native lifecycle hooks and 5 native tools (`ctx.register_tool`). No MCP server is "
            "configured, and Hermes's runtime needs no third-party packages.\n\n"
            "## Quick Install\n\n"
            "```powershell\n"
            "python -m loom.plugins install --platform hermes\n"
            "python -m loom.plugins verify --platform hermes\n"
            "```\n"
        )
