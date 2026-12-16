# Thunderbird MCP documentation

Documentation for **[simonjamescarroll/thunderbirdmcp](https://github.com/simonjamescarroll/thunderbirdmcp)**:
an MIT-licensed Python email MCP server and terminal client for Thunderbird mail,
Codex, Claude Code, OpenCode and Terminalman.

| Task | Guide |
| --- | --- |
| Understand the project and supported workflows | [Project README](../README.md) |
| Try it with synthetic mail and no credentials | [Demo](demo.md) |
| Install on Linux, macOS or Windows and configure clients | [Installation](installation.md) |
| Draft/edit/send, organize, export, schedule, use providers and calendars | [Workflows and limits](workflows.md) |
| Check privacy, read-only access, ChatGPT scope and common questions | [FAQ](faq.md) |
| Edit or delete events; add tasks, contacts, filters and settings | [Optional native integration](native-integration.md) |
| Search, read and compose through a running Thunderbird's own sessions | [Optional add-on bridge (experimental)](bridge.md) |
| Choose between Thunderbird MCP servers | [Dated comparison](comparison.md) |
| See measured search results against the TKasperczyk add-on, and their limits | [Search benchmark](benchmark.md) |
| Check implemented roadmap work and remaining verification | [Implementation record](implementation-status.md) |
| See changes by version | [Changelog](../CHANGELOG.md) |
| Run checks or contribute | [Contributing](../CONTRIBUTING.md) |
| Preserve GitHub traffic and release download history | [Repository traffic](repository-traffic.md) |

Download published artifacts from
[GitHub Releases](https://github.com/simonjamescarroll/thunderbirdmcp/releases).
The active tool schemas are available through `tbmail tools --json`; every MCP
tool also has a terminal route through `tbmail call`. Documentation describes
capabilities and their boundaries separately from synthetic, provider and
desktop validation.
