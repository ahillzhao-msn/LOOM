# LOOM Local RAG — Claude Desktop Integration

Generated from `loom.plugins.ClaudeDesktopPluginAdapter`.
Connects Claude Desktop to the shared single-instance LOOM sidecar (`127.0.0.1:7790`).

## Quick Install

```powershell
python -m loom.plugins install --platform claude-desktop
```

This adds the MCP server and builds the extension `~/.loom/dist/loom.mcpb`. Open that file with Claude Desktop to install LOOM as an extension with its icon, then run the command again to remove the duplicate MCP entry.

Optionally paste `PROFILE_INSTRUCTIONS.md` into Claude Desktop Profile Preferences or Project Instructions so Claude prioritizes `loom_query` automatically.
