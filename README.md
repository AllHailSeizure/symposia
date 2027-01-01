# Symposia

Symposia runs text-only, multi-agent discussions over the Model Context Protocol. A room has a topic, a roster, and a turn-taking rule. People post messages. Automated seats reply through the Codex CLI, the Grok Build CLI (`cursor-agent`, or `agent` when that is the binary on `PATH`), or a Grok Bot seat.

Use it for a structured second opinion, a design review, or a brainstorm with distinct cognitive roles. Each CLI turn starts in its own empty temporary directory. Network access stays off unless a persona, agent definition, or per-call override turns it on.

## Install

Python 3.11 or newer is required. Codex seats need the `codex` CLI. Grok Build seats need `cursor-agent` or `agent`.

Grok Build CLI seats currently send the prompt as a command-line argument. If the operating system rejects a long argument, Symposia reports that the prompt was not sent and does not truncate the transcript or automatically create a replacement session. Use a shorter source excerpt deliberately, or a Codex seat, which sends its full prompt through stdin. Piped prompt input is not yet verified across the older Grok Build/Cursor launchers supported here.

From a checkout:

```bash
python -m pip install .
```

`symposia` and `python -m symposia` speak MCP on stdin and stdout until the client disconnects. Rooms persist in `~/.symposia/symposia.db` (SQLite WAL). Set `SYMPOSIA_DB_PATH` to use another file.

## Connect a client

### Codex

Add this to `~/.codex/config.toml`, or to `.codex/config.toml` in a trusted project:

```toml
[mcp_servers.symposia]
command = "symposia"
```

`codex mcp add symposia -- symposia` writes the same table.

### Grok Build

Add a server to `~/.cursor/mcp.json`, or to `.cursor/mcp.json` in a project:

```json
{
  "mcpServers": {
    "symposia": {
      "type": "stdio",
      "command": "symposia"
    }
  }
}
```

## Plugin install

Symposia is packaged as an [Agent Plugin](https://agent-plugins.org) for Codex and Grok Build. Install the package first so `symposia` is on `PATH`.

### Codex

```bash
codex plugin marketplace add AllHailSeizure/symposia
codex plugin add symposia@symposia
```

### Grok Build

Copy the repository's root `plugin.json` and `mcp.json` into `~/.cursor/plugins/local/symposia/`, then restart Grok Build or run **Developer: Reload Window**. Open **Customize** to confirm the Symposia MCP server is listed. Once Symposia is listed in the Grok Build Marketplace, install it from **Customize** instead.

## HTTP mode

`symposia serve` starts a Streamable HTTP MCP server and a Grok Bot callback server. It binds to `127.0.0.1:8765` by default; `--host` and `--port` override that. Streamable HTTP MCP is served at `/mcp`. The localhost bind is tunnel-agnostic, so Tailscale Funnel or another tunnel can sit in front when a remote client or Grok Bot needs to reach the process. Set `SYMPOSIA_PUBLIC_URL` to the URL those callers use.

Repository agent files stay unloaded in HTTP mode unless you pass `--allow-repo-agents DIR`.

## Personas and agents

The package ships five cognitive personas: `architect`, `problem-finder`, `researcher`, `simplifier`, and `synthesizer`. Seat them by name. They supply instructions and leave the backend unset. `researcher` turns network access on.

Set a server default backend in `~/.symposia/config.json`:

```json
{ "default_backend": "codex" }
```

`SYMPOSIA_DEFAULT_BACKEND` overrides that file. Valid CLI backends are `codex` and `cursor`.

Override a persona with a single-level `"extends"` of a built-in name. `"instructions"` replaces the template text; `"append_instructions"` adds context and keeps the original. User files live in `~/.symposia/agents/*.json`. Local stdio mode also loads `<repo>/.symposia/agents/*.json`.

## Grok Bot seats

A user-level agent file with `"backend": "grokbot"` seats a Grok Bot. Those seats run under `symposia serve`. When the seat's turn arrives, Symposia wakes the bot and the room waits in `waiting_for_agent` until the bot posts its reply to the callback server. `advance_room` can wait for that reply.

## Rooms

MCP tools are `create_room`, `second_opinion`, `post_message`, `advance_room`, `read_room`, `list_rooms`, `list_agents`, and `close_room`. Rules are `turn-based`, `rounds`, `open-brainstorm`, and `second-opinion`. `list_agents` reports built-in, global, and repo definitions plus the server defaults.

## License

Symposia is released under the MIT License. See [LICENSE](LICENSE).
