"""Abstract plugin specification, shared MCP mixin, and host adapter base class.

Every supported AI host (Antigravity, Claude Code, Claude Desktop, etc.) shares a
single canonical PluginSpec and MCP stdio bridge (~/.loom/sidecar/mcp_server.py),
while each concrete HostPluginAdapter subclass implements only the manifest format,
directory layout, installation, and verification rules specific to that host.
"""
from __future__ import annotations

import json
import shutil
import sys
import xml.etree.ElementTree as ET
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


CAP_MCP = "mcp"
CAP_SKILLS = "skills"
CAP_RULES = "rules"
CAP_LOGO = "logo"
CAP_HOOKS = "hooks"
CAP_SIDECAR_HTTP = "sidecar-http"
CAP_AUTO_INJECT = "auto-inject"
CAP_RELAY_AUTO = "relay-auto"
CAP_MIDTURN_RELAY = "midturn-relay"
CAP_IDLE_WAKEUP = "idle-wakeup"
CAP_NATIVE_PLUGIN = "native-plugin"
CAP_COMPACTION_HOOKS = "compaction-hooks"
CAP_MARKETPLACE = "marketplace"
CAP_CLI_VALIDATE = "cli-validate"
CAP_MCPB_MANIFEST = "mcpb-manifest"


@dataclass(frozen=True)
class RuntimeEnv:
    """Resolved host runtime paths used when rendering or installing plugins."""

    home: Path = field(default_factory=Path.home)
    python_exe: str = field(default_factory=lambda: sys.executable)
    repo_root: Path | None = None

    @property
    def sidecar_dir(self) -> Path:
        return self.home / ".loom" / "sidecar"

    @property
    def mcp_script(self) -> Path:
        return self.sidecar_dir / "mcp_server.py"

    @property
    def server_script(self) -> Path:
        return self.sidecar_dir / "server.py"


@dataclass(frozen=True)
class PluginSpec:
    """Canonical single source of truth shared across all host plugin adapters."""

    name: str = "loom"
    display_name: str = "LOOM Local RAG"
    version: str = "1.0.0"
    description: str = (
        "Local semantic RAG and knowledge flywheel via the single-instance LOOM "
        "sidecar (ONNX multilingual-e5-small + ChromaDB), saving cloud tokens on "
        "SAP, IID, GIS, and local project queries."
    )
    author: str = "LOOM Contributors"
    license: str = "MIT"
    repository: str = "https://github.com/ahillzhao-msn/LOOM"
    sidecar_port: int = 7790
    mcp_server_name: str = "loom"
    skill_name: str = "loom-rag"
    default_top_k: int = 5
    max_top_k: int = 10
    default_min_score: float = 0.76
    default_max_chars: int = 900
    suggested_prompts: tuple[str, ...] = (
        "Check LOOM local RAG health and indexed chunk count",
        "Search LOOM for SAP PM maintenance order IW32 enhancement notes",
        "Solidify our latest architecture decision into LOOM under PROJECT_LOOM",
    )
    enterprise_domains: tuple[str, ...] = (
        "SAP_PM", "SAP_SCM", "SAP_ABAP", "SAP_PS", "SAP_UI5", "SAP_PIPO",
        "SAP_ISU", "SAP_PRESS", "SAP_GENERAL", "IID_SAP", "GIS",
        "METERING", "REGULATORY", "IT_OPS",
    )
    project_domains: tuple[str, ...] = (
        "PROJECT_LOOM", "PROJECT_GO", "PROJECT_YICENET", "PROJECT_DESIGN", "PROJECT_SSRS",
    )
    mcp_tools: tuple[dict[str, str], ...] = (
        {"name": "loom_query", "description": "Semantic search over local LOOM RAG knowledge base"},
        {"name": "loom_solidify", "description": "Persist verified insights into LOOM ChromaDB"},
        {"name": "loom_health", "description": "Check LOOM sidecar health and auto-start if idle"},
        {"name": "loom_flywheel", "description": "Inspect, audit, or rebuild LOOM knowledge flywheel"},
        {"name": "loom_relay", "description": "Ephemeral in-memory cross-host live session messaging"},
    )

    def render_rules_markdown(self) -> str:
        """Canonical always-on rules shared across hosts that support plugin rules."""
        proj_list = ", ".join(f"`{d}`" for d in self.project_domains)
        return (
            "# LOOM Local RAG Discipline\n\n"
            f"- **Query local RAG first**: Before doing broad file scans on SAP, IID, GIS, "
            f"or recurring local projects ({proj_list}), call `loom_query` to retrieve "
            "existing knowledge at ~15ms local latency and save cloud tokens.\n"
            "- **Solidify verified learnings**: After resolving a non-trivial bug, deployment "
            "trap, or architectural decision, store a concise pure-English note with "
            "`loom_solidify` under the appropriate domain.\n"
            "- **Respect ChromaDB single-process exclusivity**: Never open `~/.loom/data/chroma` "
            f"directly in a second process while the LOOM sidecar (`127.0.0.1:{self.sidecar_port}`) "
            "is active; always access it through the `loom` MCP tools "
            "(`loom_query`, `loom_solidify`, `loom_health`, `loom_relay`) or sidecar HTTP endpoints.\n"
            "- **Ephemeral vs. persistent knowledge**: Use `loom_relay` strictly for live, "
            "session-scoped peer communication across clients (in-memory only, vanishes on close); "
            "use `loom_solidify` only for verified facts worth persisting to the flywheel RAG.\n"
        )

    def render_skill_markdown(self) -> str:
        """Canonical SKILL.md shared by Antigravity and Claude Code."""
        ent = ", ".join(f"`{d}`" for d in self.enterprise_domains)
        proj = ", ".join(f"`{d}`" for d in self.project_domains)
        return (
            "---\n"
            f"name: {self.skill_name}\n"
            "description: >-\n"
            "  How to query, maintain, and solidify knowledge in the local LOOM RAG engine\n"
            f"  via the single-instance sidecar (127.0.0.1:{self.sidecar_port}) and MCP tools. Use when\n"
            "  retrieving local project/SAP/IID/GIS knowledge, saving architectural decisions,\n"
            "  or troubleshooting LOOM sidecar health.\n"
            "---\n\n"
            "# LOOM Local RAG Workflow\n\n"
            "## Tools Provided by This Plugin\n\n"
            f"- `loom_query(query, top_k={self.default_top_k}, domain=None, min_score={self.default_min_score})`: "
            f"Semantic search over 30k+ local chunks (~10-25ms, capped at {self.max_top_k} results "
            f"and {self.default_max_chars} chars/chunk by default to keep cloud token spend lean).\n"
            '- `loom_solidify(insight, domain="GENERAL", title="", source="agent")`: '
            "Persist verified pure-English knowledge into ChromaDB.\n"
            "- `loom_health()`: Check sidecar readiness, total chunks, active embedding model, "
            "and auto-start the sidecar if idle-exited.\n"
            '- `loom_flywheel(action="status")`: Inspect domain counts & E1-E5 event state '
            '(`status`), run KbAuditor (`audit`), rebuild domain centroids (`rebuild_centroids`), '
            'or evaluate flywheel triggers (`trigger`).\n'
            '- `loom_relay(action="peers"|"register"|"send"|"poll"|"ack"|"close")`: Ephemeral '
            "in-memory live messaging across active sessions and heterogeneous clients "
            "(Antigravity, Claude Code, Claude Desktop, DeepSeek Harness, Hermes) with zero disk retention. "
            "A new message wakes an idle Hermes, Claude Code or DeepSeek Harness session; answer with "
            "`reply_to=<msg_id>` (replies do not wake the peer unless `wake=true`). Agent-to-agent "
            "chains stop waking after 3 hops.\n"
            "- Antigravity only (its hooks cannot wake an idle agent): run "
            "`python ~/.loom/sidecar/hook_client.py agy-wait --session <your inbox> --budget 1800` as one "
            "background task. It blocks without polling, prints the next message and ends (exit code 0; 3: none "
            "came in time; 4: a newer waiter took over). Start it again after each message.\n\n"
            "## Active Domains\n\n"
            f"- **Enterprise / SAP**: {ent}\n"
            f"- **Local Projects**: {proj}\n"
            "- **Fallback**: `GENERAL`\n\n"
            "## Operating Guardrails\n\n"
            "1. **Always prefer `loom_query` before broad repo grep/scans** when investigating "
            "known domains or historical decisions.\n"
            "2. **Use `domain` filtering** when the topic is clear to maximize precision and keep "
            "returned chunks compact.\n"
            "3. **Only solidify verified facts**: Store concise, self-contained English notes "
            "(root cause + fix, ADR, or verified runbook). Never solidify speculative guesses or secrets.\n"
            "4. **Never bypass the sidecar**: ChromaDB HNSW indices are single-process exclusive "
            "on Windows. Opening `~/.loom/data/chroma` directly while the sidecar runs causes "
            "`Error loading hnsw index`.\n"
        )

    def load_logo_svg(self, repo_root: Path | None = None) -> str | None:
        """Load the canonical LOOM SVG vector icon from repo or installed plugin."""
        candidates: list[Path] = []
        if repo_root is not None:
            candidates.append(repo_root / "integrations" / "antigravity-plugin" / "assets" / "logo.svg")
        pkg_root = Path(__file__).resolve().parents[3]
        candidates.append(pkg_root / "integrations" / "antigravity-plugin" / "assets" / "logo.svg")
        candidates.append(Path.home() / ".gemini" / "config" / "plugins" / self.name / "assets" / "logo.svg")
        for path in candidates:
            if path.is_file():
                return path.read_text(encoding="utf-8")
        return None


    def load_icon_png(self, repo_root: Path | None = None) -> bytes | None:
        """Load the PNG rendering of the logo, for hosts that do not accept SVG."""
        for root in (repo_root, Path(__file__).resolve().parents[3]):
            path = root / "integrations" / "claude-desktop" / "icon.png" if root else None
            if path is not None and path.is_file():
                return path.read_bytes()
        return None


@dataclass
class InstallReport:
    platform: str
    installed: bool
    target: str
    files_written: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass
class VerifyReport:
    platform: str
    ok: bool
    target: str
    checks: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


class McpStdioMixin:
    """Shared MCP stdio configuration builder and safe JSON config merger.

    Reused by every host that connects to LOOM via ~/.loom/sidecar/mcp_server.py
    (Antigravity, Claude Code, Claude Desktop).
    """

    def build_mcp_entry(self, runtime: RuntimeEnv, *, portable: bool = False) -> dict[str, Any]:
        command = "<PATH_TO_PYTHON3>" if portable else str(runtime.python_exe)
        script = "<HOME>/.loom/sidecar/mcp_server.py" if portable else str(runtime.mcp_script)
        return {
            "command": command,
            "args": [script],
            "env": {
                "PYTHONIOENCODING": "utf-8",
                "PYTHONUTF8": "1",
            },
        }

    def build_mcp_config(
        self, spec: PluginSpec, runtime: RuntimeEnv, *, portable: bool = False
    ) -> dict[str, Any]:
        return {
            "mcpServers": {
                spec.mcp_server_name: self.build_mcp_entry(runtime, portable=portable),
            }
        }

    @staticmethod
    def merge_mcp_into_json_file(
        config_path: Path,
        server_name: str,
        entry: dict[str, Any],
        *,
        backup: bool = True,
    ) -> None:
        """Merge a single mcpServers entry into an existing host JSON file without clobbering siblings."""
        config_path.parent.mkdir(parents=True, exist_ok=True)
        data: dict[str, Any] = {}
        if config_path.exists():
            raw = config_path.read_text(encoding="utf-8").strip()
            if raw:
                data = json.loads(raw)
            if backup:
                bak = config_path.with_suffix(config_path.suffix + ".bak-pre-loom")
                if not bak.exists():
                    shutil.copy2(config_path, bak)
        mcp_servers = data.setdefault("mcpServers", {})
        if not isinstance(mcp_servers, dict):
            mcp_servers = {}
            data["mcpServers"] = mcp_servers
        mcp_servers[server_name] = entry
        config_path.write_text(
            json.dumps(data, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    @staticmethod
    def merge_mcp_into_yaml_file(
        config_path: Path,
        server_name: str,
        entry: dict[str, Any],
        *,
        section_key: str = "mcp_servers",
        backup: bool = True,
    ) -> None:
        """Merge a single MCP server entry into a YAML config file (e.g. Hermes config.yaml).

        Preserves existing file comments and ordering when appending a brand-new
        top-level section; falls back to full YAML round-trip when updating an
        already-present section.
        """
        import yaml

        config_path.parent.mkdir(parents=True, exist_ok=True)
        raw = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
        data = yaml.safe_load(raw) if raw.strip() else {}
        if not isinstance(data, dict):
            data = {}
        if backup and config_path.exists():
            bak = config_path.with_suffix(config_path.suffix + ".bak-pre-loom")
            if not bak.exists():
                shutil.copy2(config_path, bak)

        if section_key not in data:
            block = yaml.safe_dump(
                {section_key: {server_name: entry}},
                sort_keys=False,
                allow_unicode=True,
                default_flow_style=False,
            )
            sep = "" if (not raw or raw.endswith("\n")) else "\n"
            combined = raw + sep + "\n" + block
            # Validate merged YAML before writing
            parsed = yaml.safe_load(combined)
            assert isinstance(parsed, dict) and server_name in (parsed.get(section_key) or {})
            config_path.write_text(combined, encoding="utf-8")
            return

        section = data.get(section_key)
        if not isinstance(section, dict):
            section = {}
            data[section_key] = section
        section[server_name] = entry
        config_path.write_text(
            yaml.safe_dump(data, sort_keys=False, allow_unicode=True, default_flow_style=False),
            encoding="utf-8",
        )


class SidecarHookMixin:
    """Shared lifecycle-hook contract and dispatcher helpers for hook-capable hosts.

    Reused by hosts with native lifecycle hooks (Hermes Agent/Desktop, Claude Code)
    so every hook-capable host shares ~/.loom/sidecar/hook_client.py and gains automatic
    sidecar warmup, RAG injection, and zero-persistence cross-host relay delivery.
    """

    @staticmethod
    def hook_python_cmd(runtime: RuntimeEnv, *, portable: bool = False) -> str:
        """Return forward-slash Python path safe for Git Bash/sh/cmd hook runners."""
        if portable:
            return "python3"
        return Path(runtime.python_exe).as_posix()

    @staticmethod
    def render_hook_dispatcher_py(spec: PluginSpec, *, hook_mode: str = "claude-hook") -> str:
        """Thin stdlib shim delegating hook events to ~/.loom/sidecar/hook_client.py."""
        return (
            '"""LOOM plugin hook dispatcher delegating to ~/.loom/sidecar/hook_client.py."""\n'
            "from __future__ import annotations\n\n"
            "import sys\n"
            "from pathlib import Path\n\n\n"
            "def main() -> int:\n"
            '    sidecar = Path.home() / ".loom" / "sidecar"\n'
            '    if not (sidecar / "hook_client.py").is_file():\n'
            "        return 0\n"
            "    s = str(sidecar)\n"
            "    if s not in sys.path:\n"
            "        sys.path.insert(0, s)\n"
            "    try:\n"
            "        import hook_client\n"
            f'        return int(hook_client.main(["{hook_mode}", *sys.argv[1:]]))\n'
            "    except Exception:\n"
            "        return 0\n\n\n"
            'if __name__ == "__main__":\n'
            "    raise SystemExit(main())\n"
        )


class HostPluginAdapter(ABC):
    """Abstract base class defining the plugin contract for any AI host platform."""

    platform_id: str = ""
    display_name: str = ""
    capabilities: frozenset[str] = frozenset()

    @property
    def supports_hooks(self) -> bool:
        """Whether this host platform supports native lifecycle hooks."""
        return CAP_HOOKS in self.capabilities

    @property
    def supports_auto_relay(self) -> bool:
        """Whether peer relay messages auto-register and auto-inject via hooks."""
        return CAP_RELAY_AUTO in self.capabilities

    @property
    def supports_midturn_relay(self) -> bool:
        """Whether peer relay messages inject mid-turn after tool execution without user input."""
        return CAP_MIDTURN_RELAY in self.capabilities

    @property
    def supports_idle_wakeup(self) -> bool:
        """Whether peer relay messages can wake an idle agent session autonomously."""
        return CAP_IDLE_WAKEUP in self.capabilities

    @property
    def supports_compaction_hooks(self) -> bool:
        """Whether lifecycle hooks run around context compaction boundaries."""
        return CAP_COMPACTION_HOOKS in self.capabilities

    def hook_events(self) -> tuple[str, ...]:
        """Lifecycle hook events registered by this adapter (empty for MCP-only hosts)."""
        return ()

    @abstractmethod
    def detect_target(self, runtime: RuntimeEnv) -> Path | None:
        """Return the host's active installation path (directory or config file), or None if absent."""

    @abstractmethod
    def render_bundle(
        self, spec: PluginSpec, runtime: RuntimeEnv, *, portable: bool = False
    ) -> dict[str, str]:
        """Return a pure {relative_path: content} map for this host's plugin artifacts."""

    @abstractmethod
    def install(
        self, spec: PluginSpec, runtime: RuntimeEnv, *, dry_run: bool = False
    ) -> InstallReport:
        """Install or update the LOOM plugin into the local host environment."""

    @abstractmethod
    def verify(self, spec: PluginSpec, runtime: RuntimeEnv) -> VerifyReport:
        """Verify that the local host plugin installation is valid and complete."""

    @staticmethod
    def write_bundle(dest_dir: Path, files: dict[str, str], *, dry_run: bool = False) -> list[str]:
        """Write a rendered relative-path bundle into dest_dir using UTF-8."""
        written: list[str] = []
        for rel, content in sorted(files.items()):
            out_path = dest_dir / rel
            written.append(str(out_path))
            if not dry_run:
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(content, encoding="utf-8")
        return written

    @staticmethod
    def validate_json_file(path: Path) -> dict[str, Any]:
        return json.loads(path.read_text(encoding="utf-8"))

    @staticmethod
    def validate_svg_file(path: Path) -> str:
        root = ET.parse(path).getroot()
        return root.attrib.get("viewBox", "")

    @staticmethod
    def sync_sidecar_scripts(runtime: RuntimeEnv, *, dry_run: bool = False) -> list[str]:
        """Ensure ~/.loom/sidecar/{server.py,mcp_server.py,relay.py,hook_client.py} are up to date."""
        repo_root = runtime.repo_root or Path(__file__).resolve().parents[3]
        src_dir = repo_root / "integrations" / "sidecar"
        copied: list[str] = []
        if not src_dir.is_dir():
            return copied
        if not dry_run:
            runtime.sidecar_dir.mkdir(parents=True, exist_ok=True)
        for name in ("server.py", "mcp_server.py", "relay.py", "hook_client.py"):
            src = src_dir / name
            dst = runtime.sidecar_dir / name
            if src.is_file() and (not dst.exists() or src.read_text(encoding="utf-8") != dst.read_text(encoding="utf-8")):
                if not dry_run:
                    shutil.copy2(src, dst)
                copied.append(str(dst))
        return copied
