# Client setup

irsmith is a stdio MCP server. Every client below starts it with `uvx irsmith` and passes your LLVM build in `IRSMITH_LLVM_BUILD`. Replace `/path/to/llvm-project/build` with your build directory, the one that contains `bin/opt`. For CIRCT, add `IRSMITH_CIRCT_BUILD` the same way.

You need [uv](https://docs.astral.sh/uv/getting-started/installation/). The first `uvx irsmith` downloads irsmith and its dependencies. To do that before a client starts it, and to check what irsmith finds, run this once:

```sh
IRSMITH_LLVM_BUILD=/path/to/llvm-project/build uvx irsmith doctor
```

It prints the toolchains and tools irsmith found and what is missing, and exits with status 1 when it found no tools. irsmith runs on macOS and Linux. After setup, the agent can call the `doctor` tool for the same report.

## Claude Code

```sh
claude mcp add irsmith -e IRSMITH_LLVM_BUILD=/path/to/llvm-project/build -- uvx irsmith
```

This adds irsmith for the current project, for you only. Add `--scope project` to write it to `.mcp.json` and share it with the repo, or `--scope user` to use it in every project. See the [Claude Code MCP docs](https://code.claude.com/docs/en/mcp).

## Claude Desktop

Open Settings, then Developer, then Edit Config. On macOS this opens `~/Library/Application Support/Claude/claude_desktop_config.json`. Add:

```json
{
  "mcpServers": {
    "irsmith": {
      "command": "uvx",
      "args": ["irsmith"],
      "env": {
        "IRSMITH_LLVM_BUILD": "/path/to/llvm-project/build"
      }
    }
  }
}
```

Restart Claude Desktop. See [Connect to local MCP servers](https://modelcontextprotocol.io/docs/develop/connect-local-servers).

## Cursor

Put this in `.cursor/mcp.json` in your project, or in `~/.cursor/mcp.json` for every project:

```json
{
  "mcpServers": {
    "irsmith": {
      "type": "stdio",
      "command": "uvx",
      "args": ["irsmith"],
      "env": {
        "IRSMITH_LLVM_BUILD": "/path/to/llvm-project/build"
      }
    }
  }
}
```

See the [Cursor MCP docs](https://cursor.com/docs/context/mcp).

## VS Code

For Copilot, put this in `.mcp.json` at the workspace root, or in `~/.copilot/mcp-config.json` for every workspace:

```json
{
  "mcpServers": {
    "irsmith": {
      "type": "stdio",
      "command": "uvx",
      "args": ["irsmith"],
      "env": {
        "IRSMITH_LLVM_BUILD": "/path/to/llvm-project/build"
      }
    }
  }
}
```

The older `.vscode/mcp.json` file takes the same entry under `"servers"` instead of `"mcpServers"`. VS Code calls that format deprecated. See the [VS Code MCP configuration reference](https://code.visualstudio.com/docs/agents/reference/mcp-configuration).

## Codex CLI

```sh
codex mcp add irsmith --env IRSMITH_LLVM_BUILD=/path/to/llvm-project/build -- uvx irsmith
```

Or add this to `~/.codex/config.toml`:

```toml
[mcp_servers.irsmith]
command = "uvx"
args = ["irsmith"]

[mcp_servers.irsmith.env]
IRSMITH_LLVM_BUILD = "/path/to/llvm-project/build"
```

See the [Codex MCP docs](https://developers.openai.com/codex/mcp).

## Windsurf

In Cascade, open the MCP settings and choose Open MCP config file. On macOS and Linux this is `~/.config/devin/mcp_config.json` by default. Add:

```json
{
  "mcpServers": {
    "irsmith": {
      "command": "uvx",
      "args": ["irsmith"],
      "env": {
        "IRSMITH_LLVM_BUILD": "/path/to/llvm-project/build"
      }
    }
  }
}
```

See the [Windsurf MCP docs](https://docs.devin.ai/windsurf/plugins/cascade/mcp).

## If the server does not start

- Apps started from the Dock or Finder do not read your shell profile, so they may not find `uvx`. Put the full path that `which uvx` prints in `command`.
- irsmith depends on `mcp`, which pulls in `cryptography`. Recent `cryptography` releases have no Intel macOS wheels, so uv has to build it from source, which needs Rust. On an Apple silicon Mac this also happens if your uv is an x86_64 build running under Rosetta, because it then picks an x86_64 Python. `file "$(which uv)"` should say arm64.

## No LLVM build?

irsmith finds Homebrew LLVM (`brew install llvm`) without any setting. It looks in `/opt/homebrew/opt/llvm/bin` and `/usr/local/opt/llvm/bin`. On Linux it also finds `/usr/lib/llvm-*`, newest first, and LLVM tools on `PATH`.

These are release builds with assertions off, and `doctor` warns about that. What still works:

- `run` catches segfaults and other signals and gives them a signature.
- `diff_passes` works, because `-print-changed` is part of release builds.
- `reduce` works on crashes the release build shows, if `llvm-reduce` is in the same bin dir. `doctor` lists the tools it found.

What does not:

- Assertion failures. A bug that trips an assertion may run to the end in a release build, or crash later somewhere else.
- `bisect`, because it rebuilds a source checkout with Ninja.

For assertion crashes, build LLVM with assertions on, for example:

```sh
cmake -G Ninja -S llvm -B build -DCMAKE_BUILD_TYPE=Release -DLLVM_ENABLE_ASSERTIONS=ON -DLLVM_TARGETS_TO_BUILD=host
ninja -C build opt llvm-reduce llvm-symbolizer
```
