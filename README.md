# Symposia

Symposia runs text-only, multi-agent discussions. A room has a topic, a roster, and a turn-taking rule. People post messages. Automated seats reply through the Codex CLI or the Grok Build CLI (`cursor-agent`, or `agent` when that is the binary on `PATH`).

Rooms do not mount a repository, open a worktree, or read project files. Each CLI turn starts in its own empty temporary directory. Network access stays off unless an agent definition or a per-call seat override turns it on.

The room engine is independent of the wire protocol. Version 1 exposes it as a local MCP server over stdio. A later transport can call the same `SymposiaEngine` without rewriting room rules.

## Requirements

- Python 3.11 or newer
- The `codex` CLI for Codex seats, and `cursor-agent` (or `agent`) for Grok Build seats, when you want those seats to speak

## Install

```bash
python -m pip install .
```

From a checkout, install the test extras too:

```bash
python -m pip install -e ".[dev]"
```

Start the server:

```bash
symposia
```

```bash
python -m symposia
```

Both commands speak MCP on stdin and stdout and keep running until the client disconnects.

The database defaults to `~/.symposia/symposia.db`. Set `SYMPOSIA_DB_PATH` to use another file.

## MCP setup

### Codex

Add this table to `~/.codex/config.toml`, or to `.codex/config.toml` in a trusted project:

```toml
[mcp_servers.symposia]
command = "symposia"
```

If the `symposia` command is not on `PATH`:

```toml
[mcp_servers.symposia]
command = "python"
args = ["-m", "symposia"]
```

`codex mcp add symposia -- symposia` writes the same table. `codex mcp list` shows the server after Codex starts it.

### Grok Build

Grok Build reads the same MCP config as the editor. Add a server to `~/.cursor/mcp.json`, or to `.cursor/mcp.json` in a project:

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

Module form:

```json
{
  "mcpServers": {
    "symposia": {
      "type": "stdio",
      "command": "python",
      "args": ["-m", "symposia"]
    }
  }
}
```

## Plugin install

Symposia is also packaged as an [Agent Plugin](https://agent-plugins.org), which both Codex and Grok Build load. The plugin starts the `symposia` command, so install the package first and make sure `symposia` is on `PATH`:

```bash
python -m pip install symposia
```

### Codex

Add this repository as a plugin marketplace, then install the plugin:

```bash
codex plugin marketplace add AllHailSeizure/symposia
codex plugin add symposia@symposia
```

### Grok Build

For a local install, copy the repository's root `plugin.json` and `mcp.json` into `~/.cursor/plugins/local/symposia/`, then restart Grok Build or run **Developer: Reload Window**. Open **Customize** to confirm the Symposia MCP server is listed.

Once Symposia is listed in the Grok Build Marketplace, install it from **Customize** instead.

## Tools

| Tool | What it does |
| --- | --- |
| `create_room` | Open a room and return its id, status, roster, and next speaker. |
| `second_opinion` | Open a temporary room, record a prompt, and collect one parallel pass. |
| `post_message` | Append a message. Set `advance` to true to run the next automated step. |
| `advance_room` | Run the next automated step and return the new messages, status, and next speaker. |
| `read_room` | Return room metadata, the roster, and the transcript. |
| `list_rooms` | List room summaries, including last activity. |
| `list_agents` | List reusable agent definitions and the server defaults. |
| `close_room` | Close a room. Temporary rooms are deleted. |

### `create_room`

| Argument | Meaning |
| --- | --- |
| `topic` | What the room is about. |
| `rule` | `turn-based`, `rounds`, `open-brainstorm`, or `second-opinion`. |
| `seats` | Roster, in speaking order. See [Seats](#seats). |
| `max_rounds` | Optional cap for `rounds` and `open-brainstorm`. |
| `temporary` | When true, `close_room` deletes the room. Default false. |
| `rounds_mode` | `sequential` (default) or `parallel`. Used by the `rounds` rule. |

The response includes `room_id`, `status`, `roster`, `next_speaker`, and `pending_speakers` (the automated seats the next advance will run).

### `second_opinion`

| Argument | Meaning |
| --- | --- |
| `prompt` | The question. It is also stored as the room topic and as a transcript message. |
| `seats` | Automated seats to ask. Same shapes as `create_room`. |
| `context` | Optional extra transcript message recorded before the prompt. |

Returns `room_id`, `responses`, and `status`. The temporary room stays open, so you can `post_message` and `advance_room` to follow up. `close_room` then deletes the room, its seats, and its messages, and reports the message count.

### `post_message`

| Argument | Meaning |
| --- | --- |
| `room_id` | Room to write to. |
| `sender` | Seat name when the speaker has a seat. Any other name is recorded as a person. |
| `content` | Message text. |
| `advance` | When true, run the next automated step after the message is stored. Default false. |

Returns `message_id`, `status`, `next_speaker`, and, when `advance` is true, the new automated `messages`.

### `advance_room`

| Argument | Meaning |
| --- | --- |
| `room_id` | Room to move forward. |
| `rounds` | For the `rounds` rule, how many passes to run. Default 1. Ignored by the other rules. `max_rounds` still caps the room. |

Returns `messages`, `status`, `next_speaker`, `pending_speakers`, and `rounds_completed`.

`status` is one of:

- `active` — an automated seat can speak on the next advance.
- `waiting_for_human` — the room paused so a person can post.
- `closed` — the room is finished, or it was temporary and has been deleted.

### `read_room`

| Argument | Meaning |
| --- | --- |
| `room_id` | Room to read. |
| `since_message_id` | When set, only messages with a greater id are returned. |

Returns `room`, `roster`, `messages`, `next_speaker`, and `pending_speakers`.

### `list_rooms`

| Argument | Meaning |
| --- | --- |
| `status` | Optional filter: `active`, `waiting_for_human`, or `closed`. |
| `include_temporary` | Include temporary rooms. Default false. |

Each summary has the topic, rule, status, round progress, message count, and `last_activity`.

### `list_agents`

Returns every loaded agent definition, with `source` set to `builtin`, `global`, or `repo`, plus server defaults (`network` false and a 300 second timeout). When a default backend is configured, `defaults.backend` is included. Built-in personas also report `origin` and, when a user or repo file inherits from one, `extends`.

### `close_room`

Returns `status` (`closed`), `message_count`, and `pruned`. `pruned` is true only for temporary rooms, which are removed from the database along with their seats and messages. Other rooms stay readable.

## Room rules

### Turn-based

Seats speak in roster order. `advance_room` runs each automated seat until the next seat is a person (a `human` seat, or a `host` with no backend). It then sets `waiting_for_human` and leaves `next_speaker` on that person.

Post as that seat to take the turn. `post_message` with `advance` true does both: it records the post and runs the following automated seats. Calling `advance_room` while a person is next does not skip them.

A roster with only automated seats runs one full lap per advance and stays `active`.

### Rounds

Each round is one pass over the automated seats.

- `rounds_mode` `sequential`: seats speak in roster order, and each seat sees messages already posted in that round. If a seat fails, the next advance continues that round at the failed seat and does not repeat seats that already spoke.
- `rounds_mode` `parallel`: every automated seat answers the same snapshot. They do not see each other's messages from that pass.

`advance_room` runs one round, or the `rounds` argument when you pass it. The room then waits so a person can post. Another advance starts the next round even if nobody posted. `max_rounds` closes the room when that many rounds have finished. A request for more rounds than remain runs only the remainder.

People, and hosts with no backend, do not speak inside a round. They post between rounds.

### Open brainstorm

Every automated seat answers in parallel. One advance is one burst. The room then waits. `max_rounds` closes it after that many bursts.

### Second opinion

`second_opinion` creates a temporary room, stores the optional context and the prompt, and runs one parallel burst. The room stays open for follow-up posts and advances. Closing it deletes the room.

You can also `create_room` with rule `second-opinion` yourself. That does not run the first burst until you advance.

## Seats

A seat is a string or an object.

- `"human"` — a person. The engine never calls a CLI for this seat.
- `"host"` — a person facilitating the room, unless the object also sets a backend.
- `"skeptic"` — any other string loads the reusable agent or built-in persona of that name.

An object can set `name`, `kind` (`human`, `host`, or `agent`), `agent` (a preset to extend), and overrides: `backend`, `model`, `effort`, `network`, `instructions`, `timeout_seconds`.

```json
{"name": "reviewer", "agent": "skeptic", "effort": "high", "network": false}
```

`backend` is `codex` or `cursor`. Setting order is per-call override, then a repository agent, then a user agent, then a built-in persona, then the server defaults. The defaults are network off and a 300 second timeout. An explicit `false` override wins over a definition that enables network. A built-in persona has no backend of its own; it uses a personal override, a per-call backend, or the server default backend.

Seat names are unique inside a room. `"human"` and `"host"` are reserved strings; use an object when you need a different name.

## Built-in personas

Symposia ships five model- and backend-agnostic persona templates:

| Name | Network | Role |
| --- | --- | --- |
| `architect` | off | Map concrete approaches, boundaries, and trade-offs. Propose at least two meaningfully different options when the design isn't obvious, and call out reversible vs. hard-to-undo choices. |
| `problem-finder` | off | Hunt for real failure modes, hidden assumptions, and edge cases. Explain the exact mechanism of each failure, and do not invent disagreement when something holds up. |
| `researcher` | on | Surface prior art, algorithms, and external constraints, and verify APIs, math, or standards the plan relies on. Separate verified facts from open unknowns. |
| `simplifier` | off | Cut over-engineering and scope creep. Identify what can be removed, deferred, or handled by existing tools, and state plainly what is being given up. |
| `synthesizer` | off | Distill the room into a crisp, executable plan. Separate settled decisions, open questions, and unresolved dissent. |

Seat a persona by name, for example `"architect"`. The template does not choose a CLI or a model.

## Server defaults

The server default backend comes from `SYMPOSIA_DEFAULT_BACKEND`, then from `~/.symposia/config.json`:

```json
{
  "default_backend": "codex",
  "network": false,
  "timeout_seconds": 300
}
```

The environment variable wins over the config file. When neither sets a backend, Symposia keeps the existing rule that an agent seat needs a backend from its definition or from a per-call override.

## Reusable agents

Agent files are JSON, one definition per file:

```json
{
  "name": "skeptic",
  "backend": "codex",
  "model": "gpt-5.3-codex",
  "effort": "high",
  "network": false,
  "instructions": "Challenge assumptions, surface edge cases, and keep responses under 200 words."
}
```

`timeout_seconds` is optional.

A file can inherit a built-in persona with `"extends"`. `"instructions"` replaces the template text. `"append_instructions"` keeps the template text and adds project or personal context after it.

```json
{
  "name": "architect",
  "extends": "architect",
  "backend": "cursor",
  "append_instructions": "Prefer the repository's existing module boundaries."
}
```

`"extends"` is single-level and must name a built-in persona. An unknown parent or a cycle is rejected.

Symposia resolves a named agent in this order:

1. Per-call seat override.
2. `<repo>/.symposia/agents/*.json` — per-repo definitions. The repo root is the nearest parent directory that contains `.git`. Local stdio mode loads this directory. A caller that restricts repository agents loads it only when the directory is explicitly allowlisted.
3. `~/.symposia/agents/*.json` — user definitions.
4. Built-in persona templates.
5. Server defaults.

A later source replaces an earlier definition of the same name unless the file uses `"extends"`. Fields a replacement file omits are not copied from the replaced file; they fall through to the server defaults.

A user-level file may set `"backend": "grokbot"`. In that case Symposia ignores CLI-only fields (`model`, `effort`, and `network`) instead of failing validation. Repository agent files and per-call overrides cannot supply Grok Bot webhook configuration.

`list_agents` shows the winner, its `source`, and whether it originated as a built-in persona.

## How a seat speaks

The first turn for a seat starts a new CLI session. The prompt contains the seat's standing instructions, the room topic, and the full transcript.

The seat stores that session id and the latest message id included in the prompt. The next turn resumes the session and sends only messages posted after that id, with sender names. The seat's own earlier lines are left out of that delta.

If resume fails (the process exits non-zero, or the session is missing), Symposia starts a fresh session, seeds it with the instructions, topic, and full transcript, and stores the new session id.

Codex seats use `codex exec`. With network left off, the turn is read-only and web search is disabled. With network on, the sandbox can use the network and web search is live. Grok Build seats use `cursor-agent` (or `agent`). A new seat mints a chat id first. When both `model` and `effort` are set, the model is passed as `model[effort=high]` unless the model string already contains `[`. Network stays off unless the seat enables it.

## Development

```bash
python -m pip install -e ".[dev]"
pytest
```

Runtime dependency is the official MCP Python SDK (`mcp`). `pytest` and `pytest-asyncio` are the development extras.

## License

Symposia is released under the MIT License. See [LICENSE](LICENSE).
