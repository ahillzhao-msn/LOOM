"""Unit tests for the unified LOOM multi-host plugin architecture."""
from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from loom.plugins import (
    CAP_IDLE_WAKEUP,
    CAP_NATIVE_PLUGIN,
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


REPO_ROOT = Path(__file__).resolve().parents[1]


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
            if adapter.platform_id == "deepseek-harness":
                assert CAP_NATIVE_PLUGIN in adapter.capabilities
            # Hosts with a way to start a turn on an idle session get event-driven relay wake-up
            wakes = adapter.platform_id in ("deepseek-harness", "hermes", "claude-code")
            assert adapter.supports_idle_wakeup is wakes
            assert (CAP_IDLE_WAKEUP in adapter.capabilities) is wakes
        else:
            assert adapter.supports_hooks is False
            assert adapter.supports_auto_relay is False
            assert adapter.supports_midturn_relay is False
            assert adapter.supports_idle_wakeup is False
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
    # SessionStart and Stop park a background asyncRewake waiter; nothing else does
    for ev, groups in cc_hooks.items():
        rewake = [h for h in groups[0]["hooks"] if h.get("asyncRewake")]
        if ev in ("SessionStart", "Stop"):
            assert len(rewake) == 1 and rewake[0]["command"].endswith(" RelayWait")
            assert rewake[0]["timeout"] == 3600
        else:
            assert rewake == []

    cd = ClaudeDesktopPluginAdapter().render_bundle(spec, runtime, portable=True)
    tool_names = [t["name"] for t in json.loads(cd["manifest.json"])["tools"]]
    assert tool_names == ["loom_query", "loom_solidify", "loom_health", "loom_flywheel", "loom_relay"]


def test_install_and_verify_all_platforms_isolated(tmp_path: Path, monkeypatch):
    # Prepare isolated host roots + fake sidecar mcp_server.py
    (tmp_path / ".gemini" / "config").mkdir(parents=True)
    (tmp_path / ".claude").mkdir(parents=True)
    sidecar = tmp_path / ".loom" / "sidecar"
    sidecar.mkdir(parents=True)
    (sidecar / "mcp_server.py").write_text(
        (REPO_ROOT / "integrations" / "sidecar" / "mcp_server.py").read_text(encoding="utf-8"), encoding="utf-8"
    )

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
    hermes_cfg.write_text(
        "# keep comment\nplugins:\n  enabled:\n    - loom-hooks\n"
        "mcp_servers:\n  loom:\n    command: python\n    args:\n"
        "    - C:\\Users\\u\\.loom\\sidecar\\mcp_server.py\n    env:\n      PYTHONUTF8: '1'\n"
        "  # keep sibling\n  other:\n    command: echo\n",
        encoding="utf-8",
    )
    dsh_profile = tmp_path / ".dsh" / "profiles" / "web"
    dsh_profile.mkdir(parents=True)
    dsh_legacy_hooks = tmp_path / ".dsh" / "plugins" / "loom" / "hooks"
    dsh_legacy_hooks.mkdir(parents=True)
    (dsh_legacy_hooks / "hooks.json").write_text("{}", encoding="utf-8")
    dsh_patch = dsh_profile / "cordis.patch.yml"
    dsh_patch.write_text(
        "- insert:\n"
        "    - id: custom-keep\n"
        "      name: '@example/keep'\n"
        "    - id: mcp-loom\n"
        "      name: '@deepseek-ai/dsh-mcp-client'\n"
        "    - id: hooks-loom\n"
        "      name: '@deepseek-ai/dsh-hooks-claude-code'\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "AppData" / "Local"))
    monkeypatch.delenv("DSH_HOME", raising=False)
    monkeypatch.setattr(DeepSeekHarnessPluginAdapter, "_find_dsh_cli", staticmethod(lambda: None))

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
    # Verify Hermes backup and removal of the legacy MCP entry (comments and siblings preserved)
    assert (hermes_plugins / "__init__.py.bak-pre-unified").exists()
    assert hermes_cfg.with_suffix(".yaml.bak-pre-loom-native").exists()
    cfg_text = hermes_cfg.read_text(encoding="utf-8")
    assert "# keep comment" in cfg_text
    assert "# keep sibling" in cfg_text
    assert "  other:\n    command: echo\n" in cfg_text
    assert "mcp_server.py" not in cfg_text and "  loom:" not in cfg_text
    # Relay wake-up needs Hermes's injection grant, written in place next to the existing keys
    assert "plugins:\n  entries:\n    loom-hooks:\n      allow_gateway_injection: true\n  enabled:\n" in cfg_text
    assert hermes_cfg.with_suffix(".yaml.bak-pre-loom-wake").exists()
    # Verify DeepSeek Harness Cordis patch preserved sibling rows, migrated legacy bridge rows,
    # removed stale hooks/ dir, created backup, and is idempotent
    assert dsh_patch.with_suffix(".yml.bak-pre-loom").exists()
    dsh_patch_text = dsh_patch.read_text(encoding="utf-8")
    assert "custom-keep" in dsh_patch_text
    assert "id: loom" in dsh_patch_text
    assert "../../plugins/loom/index.mjs" in dsh_patch_text
    assert "mcp-loom" not in dsh_patch_text and "hooks-loom" not in dsh_patch_text
    assert (tmp_path / ".dsh" / "plugins" / "loom" / "index.mjs").is_file()
    assert not dsh_legacy_hooks.exists()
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

    monkeypatch.setattr(hmod, "_SIDECAR_DIR", sidecar)
    tools: dict[str, dict] = {}

    class _Ctx:
        def register_hook(self, name, fn):
            registered.append(name)

        def register_tool(self, **kw):
            tools[kw["name"]] = kw

    hmod.register(_Ctx())
    assert set(registered) == set(HermesPluginAdapter().hook_events())
    assert len(registered) == 10
    assert spawned == []  # register() must remain side-effect free
    assert set(tools) == {t["name"] for t in spec.mcp_tools}
    assert all(t["toolset"] == "loom" and t["schema"]["parameters"]["type"] == "object" for t in tools.values())

    # Tools run in-process; relay calls carry the Hermes session and failures become {"error": ...}
    calls: list[tuple[str, dict]] = []

    def fake_call(name, args):
        calls.append((name, args))
        return ("boom", True) if name == "loom_query" else ("ok", False)

    monkeypatch.setattr(hmod._bridge(), "_call_tool", fake_call)
    assert tools["loom_relay"]["handler"]({"action": "peers"}, session_id="s1") == "ok"
    assert calls[-1] == ("loom_relay", {"action": "peers", "host": "hermes", "session_id": "s1"})
    assert json.loads(tools["loom_query"]["handler"]({"query": "q"})) == {"error": "boom"}


def test_export_repo_bundles_are_portable(tmp_path: Path):
    exported = export_repo_bundles(tmp_path)
    assert set(exported.keys()) == {"antigravity", "claude-code", "claude-desktop", "deepseek-harness", "hermes"}
    assert (tmp_path / ".claude-plugin" / "marketplace.json").is_file()
    assert (tmp_path / "integrations" / "hermes-plugin" / "__init__.py").is_file()
    assert (tmp_path / "integrations" / "hermes-plugin" / "plugin.yaml").is_file()
    assert not (tmp_path / "integrations" / "hermes-plugin" / "mcp_servers.example.yaml").exists()
    assert (tmp_path / "integrations" / "deepseek-harness-plugin" / "cordis.patch.example.yml").is_file()
    assert (tmp_path / "integrations" / "deepseek-harness-plugin" / "index.mjs").is_file()
    dsh_example = (tmp_path / "integrations" / "deepseek-harness-plugin" / "cordis.patch.example.yml").read_text(
        encoding="utf-8"
    )
    assert "../../plugins/loom/index.mjs" in dsh_example
    assert "<PATH_TO_PYTHON3>" not in dsh_example

    # Portable exports for stdio-MCP hosts must use placeholders, never host-specific absolute paths
    for rel in (
        "integrations/antigravity-plugin/mcp_config.json.example",
        "integrations/claude-code-plugin/.mcp.json.example",
        "integrations/claude-desktop/claude_desktop_config.example.json",
    ):
        text = (tmp_path / rel).read_text(encoding="utf-8")
        assert "<PATH_TO_PYTHON3>" in text
        assert "<HOME>/.loom/sidecar/mcp_server.py" in text


@pytest.mark.skipif(shutil.which("node") is None, reason="node executable not available")
def test_deepseek_harness_cordis_plugin_runtime_idle_wakeup(tmp_path: Path):
    """Execute rendered index.mjs under real Node.js against a live HTTP mock sidecar."""
    bundle = DeepSeekHarnessPluginAdapter().render_bundle(PluginSpec(), RuntimeEnv(home=tmp_path))
    plugin_path = tmp_path / "index.mjs"
    plugin_path.write_text(bundle["index.mjs"], encoding="utf-8")

    state: dict[str, object] = {
        "poll_count": 0,
        "pre_llm_calls": [],
        "closed_sessions": [],
        "registered_sessions": [],
        "poll_payloads": [],
        "acks": [],
    }
    lock = threading.Lock()

    class _MockSidecar(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _send_json(self, obj: dict, code: int = 200):
            body = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/health":
                self._send_json({"ready": True, "entries": 42})
            else:
                self._send_json({"error": "not found"}, 404)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            if self.path == "/query":
                self._send_json({
                    "query": payload.get("query", ""),
                    "ms": 12,
                    "results": [
                        {"domain": "SAP_PM", "score": 0.91, "source": "doc.md", "content": "IW31 order guide"}
                    ],
                })
                return
            if self.path == "/pre_llm_call":
                with lock:
                    state["pre_llm_calls"].append(payload)  # type: ignore[union-attr]
                self._send_json({"context": "RAG_CONTEXT_BLOCK"})
                return
            if self.path == "/relay":
                act = payload.get("action")
                sid = payload.get("session_id")
                with lock:
                    if act == "register":
                        state["registered_sessions"].append(sid)  # type: ignore[union-attr]
                        self._send_json({"status": "ok", "session_id": sid})
                        return
                    if act == "close":
                        state["closed_sessions"].append(sid)  # type: ignore[union-attr]
                        self._send_json({"status": "ok", "closed": True})
                        return
                    if act == "ack":
                        state["acks"].append(payload)  # type: ignore[union-attr]
                        self._send_json({"status": "ok", "acked": len(payload.get("msg_ids") or [])})
                        return
                    if act == "poll":
                        state["poll_payloads"].append(payload)  # type: ignore[union-attr]
                        state["poll_count"] = int(state["poll_count"]) + 1  # type: ignore[arg-type]
                        if state["poll_count"] == 1:
                            self._send_json({
                                "status": "ok",
                                "messages": [{
                                    "from_host": "antigravity",
                                    "from_session": "agy-1",
                                    "from_workspace": "LOOM",
                                    "topic": "audit",
                                    "message": "Wake up idle DSH agent!",
                                    "msg_id": "m-dsh-1",
                                    "ts": 1700000000,
                                }],
                            })
                            return
                        self._send_json({"status": "closed", "messages": []})
                        return
            self._send_json({"status": "ok"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockSidecar)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    harness_js = tmp_path / "harness.mjs"
    harness_js.write_text(
        f'''import assert from "node:assert/strict";
import {{ pathToFileURL }} from "node:url";

const mod = await import(pathToFileURL({json.dumps(str(plugin_path))}).href);
assert.equal(mod.name, "loom");
assert.deepEqual(mod.inject, ["tools"]);

const tools = new Map();
const handlers = new Map();
const pluginDisposers = [];
const agentDisposers = [];

const ctx = {{
  tools: {{
    register(def) {{
      tools.set(def.name, def);
      return () => tools.delete(def.name);
    }},
  }},
  on(event, fn) {{
    handlers.set(event, fn);
  }},
  effect(fn) {{
    pluginDisposers.push(fn());
  }},
  logger: {{ warn() {{}} }},
}};

mod.apply(ctx, {{ sidecarUrl: "http://127.0.0.1:{port}", relayWaitSec: 1 }});
assert.deepEqual(
  Array.from(tools.keys()).sort(),
  ["loom_flywheel", "loom_health", "loom_query", "loom_relay", "loom_solidify"],
);

// 1. Native tool execution
const qRes = await tools.get("loom_query").execute({{ query: "IW31" }}, {{}});
assert.match(qRes.text, /IW31 order guide/);

// 2. Idle agent wakeup via agent/created -> /relay poll -> agent.steer
const steered = [];
const agent = {{
  id: "dsh-session-42",
  session: {{ header: {{ cwd: "C:/workspace/LOOM" }} }},
  steer(msg) {{ steered.push(msg); }},
  ctx: {{ effect(fn) {{ agentDisposers.push(fn()); }} }},
}};
handlers.get("agent/created")({{ agent }});
const deadline = Date.now() + 3000;
while (steered.length === 0 && Date.now() < deadline) {{
  await new Promise((r) => setTimeout(r, 30));
}}
assert.equal(steered.length, 1);
assert.equal(steered[0].source.kind, "loom");
assert.equal(steered[0].source.form, "notice");
assert.match(steered[0].content[0].text, /Wake up idle DSH agent!/);
assert.match(steered[0].content[0].text, /reply_to=m-dsh-1/);

// 3. agent/pre-step skips plugin-steered messages, injects RAG on human user messages
const preStep = handlers.get("agent/pre-step");
const skipped = await preStep(
  {{ agent, messages: [steered[0]] }},
  async () => ({{ kind: "enter", messages: [steered[0]] }}),
);
assert.equal(skipped.messages.length, 1);

const userMsg = {{ role: "user", content: [{{ type: "text", text: "Explain IW31" }}], source: {{ kind: "user" }} }};
const injected = await preStep(
  {{ agent, messages: [userMsg] }},
  async () => ({{ kind: "enter", messages: [userMsg] }}),
);
assert.equal(injected.messages.length, 2);
assert.equal(injected.messages[1].content[0].text, "RAG_CONTEXT_BLOCK");
assert.equal(injected.messages[1].source.kind, "loom");
assert.equal(injected.messages[1].source.form, "notice");

// 4. Clean disposal closes relay session and unregisters tools
for (const d of agentDisposers) d();
for (const d of pluginDisposers) d();
assert.equal(tools.size, 0);
await new Promise((r) => setTimeout(r, 150));
''',
        encoding="utf-8",
    )

    try:
        proc = subprocess.run(
            [shutil.which("node") or "node", str(harness_js)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc.returncode == 0, f"Node harness failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
    finally:
        server.shutdown()
        server.server_close()

    assert "dsh-session-42" in state["registered_sessions"]  # type: ignore[operator]
    assert "dsh-session-42" in state["closed_sessions"]  # type: ignore[operator]
    assert len(state["pre_llm_calls"]) == 1  # type: ignore[arg-type]
    # pre-step drains non-wake messages for this agent; leased wake messages are hidden from it
    assert state["pre_llm_calls"][0]["session_id"] == "dsh-session-42"  # type: ignore[index]
    first_poll = state["poll_payloads"][0]  # type: ignore[index]
    assert first_poll["wake_only"] is True and first_poll["lease_s"] == 30 and first_poll["waiter"]
    # The steered message is acked (consumed) only after agent.steer succeeded
    assert state["acks"] == [  # type: ignore[comparison-overlap]
        {"action": "ack", "session_id": "dsh-session-42", "msg_ids": ["m-dsh-1"], "consume": True}
    ]


@pytest.mark.parametrize("has_config", [True, False])
def test_claude_desktop_store_package_is_detected(tmp_path: Path, monkeypatch, has_config):
    """The MSIX build keeps its config in the package's redirected %APPDATA%."""
    local, roaming = tmp_path / "AppData" / "Local", tmp_path / "AppData" / "Roaming"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setenv("APPDATA", str(roaming))
    package = local / "Packages" / "Claude_abc123" / "LocalCache" / "Roaming" / "Claude"
    package.mkdir(parents=True)
    # Claude-Data may exist without any profile, and %APPDATA%\Claude may be a leftover.
    (local / "Claude-Data").mkdir()
    (roaming / "Claude").mkdir(parents=True)
    cfg = package / "claude_desktop_config.json"
    if has_config:
        cfg.write_text(json.dumps({"preferences": {"theme": "dark"}}), encoding="utf-8")

    adapter, spec = ClaudeDesktopPluginAdapter(), PluginSpec()
    runtime = RuntimeEnv(home=tmp_path, python_exe="python3")
    assert adapter.install(spec, runtime, dry_run=False).target == str(cfg)

    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert "loom" in data["mcpServers"]
    assert data.get("preferences") == ({"theme": "dark"} if has_config else None)

    # A Claude-Data profile is where newer builds keep their settings, so it wins.
    profile = local / "Claude-Data" / "claude_1" / "claude_desktop_config.json"
    profile.parent.mkdir()
    profile.write_text("{}", encoding="utf-8")
    assert adapter.detect_target(runtime) == profile


@pytest.mark.parametrize("cli_works", [True, False])
def test_dsh_bundle_replaces_loose_row(tmp_path: Path, monkeypatch, cli_works):
    monkeypatch.delenv("DSH_HOME", raising=False)
    profile = tmp_path / ".dsh" / "profiles" / "desktop"
    profile.mkdir(parents=True)
    patch = profile / "cordis.patch.yml"
    patch.write_text(
        "- id: keep\n  name: x\n- insert:\n  - id: loom\n    name: ../../plugins/loom/index.mjs\n", encoding="utf-8"
    )
    adapter, spec, runtime = DeepSeekHarnessPluginAdapter(), PluginSpec(), RuntimeEnv(home=tmp_path)
    monkeypatch.setattr(adapter, "_find_dsh_cli", lambda: "dsh")

    def fake_run(cmd, **kwargs):
        if cmd[0] != "dsh":
            return subprocess.CompletedProcess(cmd, 0, "", "")
        assert "id: loom" not in patch.read_text(encoding="utf-8")  # never mounted twice
        assert kwargs["env"]["DSH_HOME"] == str(tmp_path / ".dsh")
        if not cli_works:
            return subprocess.CompletedProcess(cmd, 1, "", "pnpm failed")
        name = json.loads((Path(cmd[-1]) / "package.json").read_text(encoding="utf-8"))["name"]
        manifest = {"dependencies": {name: "link:x"}, "dsh": {"profile": {"bundles": [name]}}}
        (profile / "package.json").write_text(json.dumps(manifest), encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("loom.plugins.deepseek_harness.subprocess.run", fake_run)
    for _ in range(2):
        report = adapter.install(spec, runtime)
        text = patch.read_text(encoding="utf-8")
        assert "id: keep" in text
        assert ("id: loom" in text) is not cli_works
        assert any("pnpm failed" in n for n in report.notes) is not cli_works
        assert adapter.verify(spec, runtime).ok is True
    assert (tmp_path / ".dsh" / "plugins" / "loom" / "icon.svg").is_file()


@pytest.mark.parametrize("cli", ["works", "fails", "missing"])
def test_dsh_older_bundle_is_replaced(tmp_path: Path, monkeypatch, cli):
    """A LOOM bundle under another package name must not end up mounted next to the new one."""
    monkeypatch.delenv("DSH_HOME", raising=False)
    old = "@someone/dsh-loom"
    profile = tmp_path / ".dsh" / "profiles" / "desktop"
    for name, row in ((old, "loom"), ("other-bundle", "other")):
        package = profile / "node_modules" / name
        package.mkdir(parents=True)
        manifest = {"name": name, "dsh": {"bundle": {"patch": ["./cordis.patch.yml"]}}}
        (package / "package.json").write_text(json.dumps(manifest), encoding="utf-8")
        (package / "cordis.patch.yml").write_text(f"- insert:\n    - id: {row}\n      name: x\n", encoding="utf-8")
    patch = profile / "cordis.patch.yml"
    patch.write_text("[]\n", encoding="utf-8")

    def bundles():
        return json.loads((profile / "package.json").read_text(encoding="utf-8"))["dsh"]["profile"]["bundles"]

    def select(names):
        manifest = {"dependencies": dict.fromkeys(names, "link:x"), "dsh": {"profile": {"bundles": names}}}
        (profile / "package.json").write_text(json.dumps(manifest), encoding="utf-8")

    # "@deepseek-ai/dsh-base" ships with DSH, so it is not in the profile's node_modules.
    select(["@deepseek-ai/dsh-base", "other-bundle", old])
    adapter, spec, runtime = DeepSeekHarnessPluginAdapter(), PluginSpec(), RuntimeEnv(home=tmp_path)
    monkeypatch.setattr(adapter, "_find_dsh_cli", lambda: None if cli == "missing" else "dsh")

    def fake_run(cmd, **kwargs):
        if cmd[0] != "dsh":
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cli == "fails":
            return subprocess.CompletedProcess(cmd, 1, "", "pnpm failed")
        action, target = cmd[-2:]
        if action == "remove":
            select([n for n in bundles() if n != target])
        else:
            assert old not in bundles()  # never mounted twice
            select([*bundles(), json.loads((Path(target) / "package.json").read_text(encoding="utf-8"))["name"]])
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("loom.plugins.deepseek_harness.subprocess.run", fake_run)
    assert any(old in e for e in adapter.verify(spec, runtime).errors)
    assert any(old in n for n in adapter.install(spec, runtime, dry_run=True).notes)
    assert old in bundles()

    notes = "\n".join(adapter.install(spec, runtime).notes)
    report = adapter.verify(spec, runtime)
    assert old in notes
    assert patch.read_text(encoding="utf-8") == "[]\n"  # no loose row next to a bundle
    if cli == "works":
        assert bundles() == ["@deepseek-ai/dsh-base", "other-bundle", "loom-dsh-plugin"]
        assert report.ok is True
    else:
        assert bundles() == ["@deepseek-ai/dsh-base", "other-bundle", old]
        assert ("pnpm failed" if cli == "fails" else "dsh command was not found") in notes
        assert any(old in e for e in report.errors)


def test_dsh_patch_file_keeps_comments_and_layout(tmp_path: Path):
    merge = DeepSeekHarnessPluginAdapter._merge_cordis_patch
    row = {"id": "loom", "name": "../../plugins/loom/index.mjs"}
    patch = tmp_path / "cordis.patch.yml"
    backup = tmp_path / "cordis.patch.yml.bak-pre-loom"
    head = b"# My layer.\r\n- id: locale\r\n  config: {preference: zh}  # inline\r\n"
    tail = b"\n# Performance: disable telemetry\n- id: otel\n  disabled: true"
    loose = b"- insert:\n    - id: loom\n      name: ../../plugins/loom/index.mjs\n      config:\n        port: 1\n"

    # Nothing to remove: not written, not backed up.
    patch.write_bytes(head + tail)
    merge(patch, [])
    assert patch.read_bytes() == head + tail
    assert not backup.exists()

    # Only the LOOM rows go; siblings in the same insert list stay.
    patch.write_bytes(head + loose + tail)
    merge(patch, [])
    assert patch.read_bytes() == head + tail
    assert backup.read_bytes() == head + loose + tail
    shared = b"- insert:\n    # mine\n    - id: keep\n      name: x\n"
    patch.write_bytes(head + shared + b"    - id: mcp-loom\n      name: y\n" + tail)
    merge(patch, [])
    assert patch.read_bytes() == head + shared + tail

    # Adding a row appends it; repeating that changes nothing; removing it restores the file.
    patch.write_bytes(head + tail)
    merge(patch, [row])
    added = patch.read_bytes()
    assert added.startswith(head + tail + b"\n- insert:\n") and b"id: loom" in added
    merge(patch, [row])
    assert patch.read_bytes() == added
    merge(patch, [])
    assert patch.read_bytes() == head + tail + b"\n"

    # DSH's empty template keeps its comments and stays a valid list.
    template = b"# Your patch layer\n[]\n"
    patch.write_bytes(template)
    merge(patch, [row])
    assert patch.read_bytes().startswith(b"# Your patch layer\n- insert:\n")
    merge(patch, [])
    assert patch.read_bytes() == template

    # Flow style cannot be edited line by line: the file is rewritten, with the same data.
    patch.write_bytes(b"[{id: keep, name: x}, {insert: [{id: loom, name: y}]}]\n")
    merge(patch, [])
    text = patch.read_text(encoding="utf-8")
    assert "id: keep" in text and "id: loom" not in text


def test_claude_desktop_extension_replaces_mcp_entry(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    data_dir = tmp_path / "Local" / "Claude-Data" / "claude_1"
    data_dir.mkdir(parents=True)
    cfg = data_dir / "claude_desktop_config.json"
    cfg.write_text('{"mcpServers": {"other": {"command": "x"}}}', encoding="utf-8")
    adapter, spec, runtime = ClaudeDesktopPluginAdapter(), PluginSpec(), RuntimeEnv(home=tmp_path, python_exe="py3")
    adapter.install(spec, runtime)
    assert "loom" in json.loads(cfg.read_text(encoding="utf-8"))["mcpServers"]

    with zipfile.ZipFile(tmp_path / ".loom" / "dist" / "loom.mcpb") as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert archive.read(manifest["icon"]).startswith(b"\x89PNG")
        assert manifest["server"]["entry_point"] in archive.namelist()
        assert manifest["server"]["type"] == "binary"  # "python" needs a Python on PATH
        assert manifest["server"]["mcp_config"]["command"] == "py3"
        archive.extractall(data_dir / "Claude Extensions" / "local.loom")
    assert adapter.verify(spec, runtime).ok is False  # listed twice
    adapter.install(spec, runtime)
    assert set(json.loads(cfg.read_text(encoding="utf-8"))["mcpServers"]) == {"other"}
    assert adapter.verify(spec, runtime).ok is True
