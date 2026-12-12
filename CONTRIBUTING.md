# Contributing

Changes come in through pull requests from forks.

1. For anything larger than a small fix, open an issue first and say what you want to change.
2. Fork the repository and create a branch from `main`.
3. Make the change. Keep one topic per pull request.
4. Test it against a real Roblox Studio (see below) and open the pull request against `main`.

## Running from a checkout

```
git clone https://github.com/<you>/roblox-multitest
claude mcp add roblox-multitest-dev -- uv run --directory /path/to/roblox-multitest roblox-multitest
```

An MCP client keeps the server process it started, so restart the client after editing the code.

## What a pull request needs

- What changed and why, in a few sentences.
- How you tested it: operating system, how many clients, which tools you called, what happened.
  There are no automated tests, because everything depends on a running Studio.
- If you touched the window handling, say whether you tested minimized windows.

macOS reports are especially useful: that code has not been run yet.

## Rules

- Python 3.10+, no new dependencies without discussing them in an issue.
- Use only Roblox Studio's documented APIs and its own MCP server. Nothing that targets the Roblox
  player app, live servers, or other people's accounts will be merged.
- Do not commit secrets, cookies, API keys, place files, or personal paths.
- Tool descriptions are read by AI agents: keep them accurate and say what a tool cannot do.
- By contributing you agree that your contribution is licensed under the [MIT License](LICENSE).

## Reporting bugs

Open an issue with your OS, Studio version, MCP client, the tool call that failed, and the error
text. Remove anything private from logs first.
