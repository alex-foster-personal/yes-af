# Notes for coding agents

- `yes_af.py`: hub, CLI and MCP server. Standard library only, Python 3.9 compatible (no `match`).
- `ui/popup.html`: the card. It is served by the hub and owns all rendering.
- `Sources/YesAf/`: the macOS panel around that page. Pure decisions go in `Rules.swift` with a check in `--selftest`.
- Test: `python3 tests/test_yes_af.py`, then `./build.sh && build/Yes-af.app/Contents/MacOS/YesAf --selftest`.
- Tests use a spare port and a temporary `YES_AF_STATE`. Do not point them at a user's running hub.
- Do not launch the popup or a browser from a test or CI.
- Keep these guarantees: loopback only, the `Host` check, the POST header, no framing of the card, escape-first markdown, sandboxed wings, native messages from the main frame only, and file paths revealed but never launched.
- Never give an agent an MCP tool that answers asks.
