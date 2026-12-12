# roblox-multitest

An MCP server for **multiplayer playtests in Roblox Studio**. It lets an AI coding agent (Claude
Code, Cursor, Codex, any MCP client) start a local server with several test clients, add or remove
players while the test runs, and control every test window by name: run Luau in it, take a
screenshot, send mouse and keyboard input, read its output.

Roblox Studio's built-in MCP server starts one solo Play session. This server sits on top of it and
adds the multi-client part.

> Not affiliated with, endorsed by, or sponsored by Roblox Corporation. "Roblox" and "Roblox
> Studio" are trademarks of Roblox Corporation.

## Tools

| Tool | What it does |
|---|---|
| `start_test(clients)` | Starts one local server and 1-8 test clients, each in its own Studio window, and waits until all have joined. |
| `add_clients(count)` | Adds players to the running test. |
| `remove_client(window)` | Makes one player leave, as if they quit. |
| `stop_test(result)` | Ends the test, closes its windows, and sets Studio's test mode dropdown back to **Test**. |
| `set_test_mode(mode)` | Sets that dropdown to `test`, `test_here` or `run`. |
| `list_windows()` | Lists the windows by name (`edit`, `server`, `Player1`, `Player2`, ...) and the test's state. |
| `run_luau(window, code)` | Runs Luau in that window (the server, or one player's client) and returns the result. |
| `screenshot(window)` | Captures what that player sees, optionally from a camera position. Makes the window full-screen first, so a minimized window is not captured empty. |
| `mouse(window, actions)`, `keyboard(window, actions)` | Sends input to that window. It does not need to be in front. |
| `console(window)` | Reads that window's Output log. |
| `studio_tool(window, tool, arguments)` | Calls any tool of Studio's own MCP server in that window. |
| `arrange_windows(layout)` | `fullscreen`, `tile`, `minimize` or `restore` the test windows. |

## Requirements

- Roblox Studio with the place open in Edit mode, and **Assistant > ... > Manage MCP Servers >
  Enable Studio as MCP server** turned on.
- [uv](https://docs.astral.sh/uv/).
- Windows. macOS support is written but untested (see [Platforms](#platforms)).

## Install

Claude Code:

```
claude mcp add --scope user roblox-multitest -- uvx --from git+https://github.com/ChillGuysStudio/roblox-multitest roblox-multitest
```

Other MCP clients (Cursor, Claude Desktop, VS Code, ...), in their `mcpServers` config:

```json
{
  "mcpServers": {
    "roblox-multitest": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/ChillGuysStudio/roblox-multitest", "roblox-multitest"]
    }
  }
}
```

Restart the client after adding it. You do not need to register Studio's own MCP server
separately; this server starts its own copy.

## Example

Ask the agent: *"Start a test with two players, have Player1 shoot Player2, and check that
Player2's health went down on both clients."* It will call roughly:

```
start_test(clients=2)
run_luau("Player1", "...fire at Player2...")
run_luau("Player2", "return humanoid.Health")
run_luau("server",  "return workspace.Player2.Humanoid.Health")
screenshot("Player2")
stop_test()
```

## How it works

Every Studio process in a multiplayer test (the editor, the test server, each client) connects to
Studio's built-in MCP server as its own instance. `roblox-multitest` runs that server as a child
process, talks to it as an MCP client, and works out which instance is which: the server by
`RunService`, a client by its `LocalPlayer.Name`.

The test itself is Studio's documented
[`StudioTestService`](https://create.roblox.com/docs/reference/engine/classes/StudioTestService):
`ExecuteMultiplayerTestAsync` from the editor, `AddPlayers` and `EndTest` on the server,
`LeaveTest` on a client. No Studio plugin is installed.

## The test mode dropdown

A multiplayer test leaves the dropdown next to Studio's Play button on **Server & Clients**, so
your next F5 would start a server and clients again. `stop_test` puts it back on **Test** (or what
`then_mode` / `ROBLOX_MULTITEST_AFTER` says). `start_test` needs nothing: Studio switches to Server
& Clients by itself.

Studio has no API for this dropdown. The server clicks it the way you would, with input sent
through Studio's MCP into the toolbar; your mouse and keyboard focus are not touched. It cannot
read the dropdown back, and the click positions are those of Studio's toolbar as of December 2026:
if the layout changes, the server notices the menu did not open and leaves the dropdown alone.

## Platforms

- **Windows:** built and tested here (Windows 10, Claude Code, Studio of December 2026).
- **macOS:** the code exists but has never been run on a Mac. It uses the StudioMCP path from
  Roblox's docs and moves windows through System Events, which needs the Accessibility permission
  for the app that runs the server. Reports and fixes are welcome.

Environment variables:

| Variable | Use |
|---|---|
| `ROBLOX_STUDIO_MCP` | Command that starts Studio's MCP server, if it is not in the default place. |
| `ROBLOX_MULTITEST_AFTER` | What `stop_test` sets the test mode dropdown to: `test` (default), `test_here`, `run`, or `keep`. |
| `ROBLOX_MULTITEST_FRONT` | macOS only: `1` brings a window to the front before its screenshot. |

## Limits

- Studio allows 8 clients per call and one test per Studio.
- Each test window is a full Studio process, about 2 GB of memory. Two to four clients cover most
  checks; twelve used 27 GB.
- Studio captures client views only, so `screenshot("server")` fails. Use a client with a camera
  position for an overview.
- Windows are matched to players through Studio's process arguments, which Roblox does not
  document and may change.
- Test players are named `Player1`, `Player2`, ... with user ids -1, -2, ...

## Safety

What the server does on your computer:

- Starts Studio's own MCP server and talks to it over stdio.
- Runs the Luau that the agent passes to `run_luau`, with the same rights as Studio's own
  `execute_luau` tool. An agent can therefore change your open place. Connect only agents you
  trust and keep the place under version control.
- Lists Roblox Studio processes and moves, resizes, minimizes or restores their windows.

What it does not do: it makes no network requests of its own, collects no telemetry, and handles
no accounts, cookies or API keys. It only works inside Studio's local test mode. It does not touch
the Roblox player app or live game servers, and it is not a cheat or exploit tool.

## Related projects

- [Roblox Studio MCP server](https://create.roblox.com/docs/studio/mcp): the official server this
  one builds on.
- [Chrrxs/robloxstudio-mcp](https://github.com/Chrrxs/robloxstudio-mcp): a larger community server
  with its own Studio plugin, which also has multi-client playtests.

## Contributing

Fork the repository, make your change on a branch, and open a pull request. See
[CONTRIBUTING.md](CONTRIBUTING.md).

## License

[MIT](LICENSE)
