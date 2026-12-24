"""CLI for managing LOOM host plugins across Antigravity, Claude Code, and Claude Desktop.

Usage:
    python -m loom.plugins status
    python -m loom.plugins install [--platform all|antigravity|claude-code|claude-desktop] [--dry-run]
    python -m loom.plugins verify  [--platform all|antigravity|claude-code|claude-desktop]
    python -m loom.plugins export  [--repo-root PATH]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from loom.plugins import (
    HostPluginAdapter,
    PluginSpec,
    RuntimeEnv,
    export_repo_bundles,
    get_adapter,
    get_all_adapters,
    list_platforms,
)


def _select_adapters(platform: str) -> list[HostPluginAdapter]:
    if platform == "all":
        return get_all_adapters()
    return [get_adapter(platform)]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="loom.plugins", description="LOOM multi-host plugin manager")
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Show detected host environments and plugin targets")
    p_status.add_argument("--platform", default="all", choices=["all", *list_platforms()])

    p_install = sub.add_parser("install", help="Install or update LOOM plugins for target host(s)")
    p_install.add_argument("--platform", default="all", choices=["all", *list_platforms()])
    p_install.add_argument("--python", default=sys.executable, help="Python executable for stdio MCP bridge")
    p_install.add_argument("--dry-run", action="store_true")

    p_verify = sub.add_parser("verify", help="Verify installed host plugins")
    p_verify.add_argument("--platform", default="all", choices=["all", *list_platforms()])

    p_export = sub.add_parser("export", help="Regenerate portable repo bundles under integrations/")
    p_export.add_argument("--repo-root", default=str(Path(__file__).resolve().parents[3]))

    args = parser.parse_args(argv)
    spec = PluginSpec()

    if args.command == "status":
        runtime = RuntimeEnv()
        out = []
        for adapter in _select_adapters(args.platform):
            target = adapter.detect_target(runtime)
            rep = adapter.verify(spec, runtime)
            out.append({
                "platform": adapter.platform_id,
                "display_name": adapter.display_name,
                "capabilities": sorted(adapter.capabilities),
                "supports_hooks": adapter.supports_hooks,
                "supports_auto_relay": adapter.supports_auto_relay,
                "supports_midturn_relay": adapter.supports_midturn_relay,
                "supports_idle_wakeup": adapter.supports_idle_wakeup,
                "supports_compaction_hooks": adapter.supports_compaction_hooks,
                "hook_events": list(adapter.hook_events()),
                "target": str(target) if target else None,
                "verified": rep.ok,
            })
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0

    if args.command == "install":
        runtime = RuntimeEnv(python_exe=args.python)
        synced = HostPluginAdapter.sync_sidecar_scripts(runtime, dry_run=args.dry_run)
        reports = []
        for adapter in _select_adapters(args.platform):
            rep = adapter.install(spec, runtime, dry_run=args.dry_run)
            reports.append({
                "platform": rep.platform,
                "installed": rep.installed,
                "target": rep.target,
                "files_written": rep.files_written,
                "notes": rep.notes,
            })
        print(json.dumps({"sidecar_synced": synced, "reports": reports}, indent=2, ensure_ascii=False))
        return 0

    if args.command == "verify":
        runtime = RuntimeEnv()
        reports = []
        all_ok = True
        for adapter in _select_adapters(args.platform):
            rep = adapter.verify(spec, runtime)
            all_ok = all_ok and rep.ok
            reports.append({
                "platform": rep.platform,
                "ok": rep.ok,
                "target": rep.target,
                "checks": rep.checks,
                "errors": rep.errors,
            })
        print(json.dumps(reports, indent=2, ensure_ascii=False))
        return 0 if all_ok else 1

    if args.command == "export":
        repo_root = Path(args.repo_root).resolve()
        exported = export_repo_bundles(repo_root, spec=spec)
        print(json.dumps(exported, indent=2, ensure_ascii=False))
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
