# yes-af

yes-af puts a coding agent's yes/no/maybe question on your screen as a small decision card, and hands your answer back to the agent that is waiting for it. It is for people who run agents or scripts on a Mac and want to answer their questions in a click, without switching to the terminal that asked.

Started Wed 25 Nov 2026 as a private tool. This public copy was cleaned up and published, with a fresh history, on Wed 23 Dec 2026.

![An agent asks two made-up questions with yes-af in a terminal; each appears as a card on the browser page, the second with a before and after side panel, and pressing Yes returns the answer and a typed note to the command.](docs/demo.gif)

It has two parts:

- **The hub**, `yes_af.py`: one Python file that is the local server, the command line tool and an MCP server.
- **The popup**, `Yes-af.app`: a floating panel that shows the hub's card and does not take your keyboard. A browser tab works too.

## Requirements

- Python 3.9 or newer. The hub uses the standard library only.
- For the popup: macOS 14 or newer and the Swift toolchain (`xcode-select --install`).
- For two of the tests: `node`. They are skipped without it.

The hub and CLI are written to be portable, but have only been tested on macOS.

## Install

Nothing is installed system-wide. Clone the repo, then in its folder:

```sh
python3 yes_af.py serve            # the hub, on 127.0.0.1:9475; leave it running
./build.sh && open build/Yes-af.app   # the popup, in another terminal
```

Without the popup, open <http://127.0.0.1:9475/popup> in a browser. The page is blank until something is asked. <http://127.0.0.1:9475/popup?mock=1> shows two made-up cards without recording anything.

The examples below assume this alias, run from the repo folder:

```sh
alias yes-af="python3 '$PWD/yes_af.py'"
```

## Use

Ask and wait for the answer:

```sh
yes-af ask --requester "build bot" --title "Publish the preview now?" --wait
```

```json
{"id": "0000000001", "status": "answered", "title": "Publish the preview now?", "round": 1, "choice": "yes", "note": "", "via": "popup", "seconds": 6.2}
```

Add detail in side panels, called wings. The body links to them as `[text](wing:<id>)`:

```sh
printf '| room | seats |\n|---|---|\n| Small | 4 |\n| Large | 10 |\n' > rooms.md
yes-af ask --requester "planner" --title "Book the large room for Thursday?" \
  --body "Six people are coming. See [room sizes](wing:rooms)." \
  --wing rooms:right:md:rooms.md:320 --urgency now --wait --timeout 300
```

A wing is `id:left|right:md|html|url:<file or url>[:width]`; the width applies to `md` and `html` wings only (set it for a `url` wing with `--wings-json`). You can also pass `--compare before.png after.png` for a before and after panel, or `--wings-json file.json` for a list of wing objects. `--wing-open id=<url or absolute path>` adds an "open" link to a wing. A web page opens in your browser. A path is shown in Finder by the popup, never launched; a browser tab only prints it.

Other commands:

```sh
yes-af wait <id>                  # wait again for an ask
yes-af list --status all
yes-af get <id>
yes-af answer <id> no --note "after the release"
yes-af snooze <id> --minutes 10
yes-af cancel <id>
yes-af ask --kind score --requester "planner" --title "How important is this, 0 to 10?"
```

Other options for `ask`: `--quiet` (no sound), `--ttl-hours` (default 24), `--ref` (your own id for the thing being decided), `--body-file`.

Exit codes for `ask --wait` and `wait`:

| code | meaning |
|--:|:--|
| 0 | answered |
| 1 | the hub refused the request (for example, no such ask) |
| 2 | invalid input |
| 3 | the hub cannot be reached |
| 4 | still pending when the timeout ended |
| 5 | closed without an answer (cancelled, expired or replaced) |

### Answers

A card offers **Yes**, **No**, **Maybe**, **Not easy yes/no** (`not_easy`) and **More context** (`more_context`), with an optional note. A note can be sent on its own with Cmd+Enter; if it starts with an answer word such as "yes" or "no", that is the answer.

After `more_context`, the agent asks again with `--supersedes <id>` and at least one wing. The new card is marked "round 2".

New cards count down 3, 2, 1 before they accept input, so a key already on its way cannot answer them.

### Popup controls

| action | how |
|:--|:--|
| answer | click a button |
| give the popup the keyboard | Ctrl+Option+Space, or `build/Yes-af.app/Contents/MacOS/YesAf --focus` |
| then | Y, N, M, E, C to answer; Tab for the note; 1-9 to open wings; arrows to change card; Esc to let go |
| score cards | 0-9, or T for 10 |
| move it | drag the card's header |
| quit it | `pkill -x YesAf` |

The dot in the corner of a card is green while an agent is waiting for the answer. If it is grey, your answer is still kept, and the agent has to call `wait` to get it.

### From an agent (MCP)

```sh
claude mcp add yes-af -- python3 /absolute/path/to/yes_af.py mcp
```

Or, in any MCP client configuration, run `python3` with the arguments `/absolute/path/to/yes_af.py mcp`. The tools are `approve_ask`, `approve_wait`, `approve_get`, `approve_list` and `approve_cancel`. There is no tool for answering. The hub must already be running. Some clients limit how long one tool call may take; use a short `wait_seconds` and then `approve_wait`.

### Settings

| setting | default | what it does |
|:--|:--|:--|
| `YES_AF_PORT` | 9475 | port for the hub and CLI; the popup ignores it, so set its hub URL too |
| `YES_AF_HUB` | `http://127.0.0.1:<port>` | hub the CLI and popup talk to |
| `YES_AF_STATE` | `~/.local/state/yes-af` | where the hub keeps asks |
| `defaults write io.github.alex-foster-personal.yes-af hub <url>` | unset | hub for a popup started with `open`, which does not see your shell's variables |
| `defaults write io.github.alex-foster-personal.yes-af mute -bool true` | off | popup makes no sound |

Restart the popup after changing its settings.

To ask from another machine, keep the hub on the one with the screen and forward the port from the other: `ssh -N -L 9475:127.0.0.1:9475 you@desk.example.com`.

## How it works

The hub listens on 127.0.0.1 only. An agent posts an ask; the popup's page long-polls the hub and draws the card; your click posts the answer; the agent's `wait` returns it. Asks are stored in `asks.json`, and `events.jsonl` logs each one being created, answered, snoozed or closed.

The popup is a non-activating panel that cannot become the key window until you press the hotkey or click into the note box, so a click on a button does not take your typing away from another app.

No other web page can put the card in a frame. Wing HTML runs in a sandboxed frame with no access to the card or the hub's data, and the popup ignores messages from it to the native app. Scripts in a wing do run, and can load things from the network.

## What an answer does and does not prove

Any program running on your Mac can reach the hub, including the agent that asked. It can post asks, read them and answer them. `via` in the result says how an answer arrived (`popup`, `browser`, `cli` or `api`), but the sender chooses that value. Treat an answer as a convenient signal, not as proof that a person approved something.

## Test

```sh
python3 tests/test_yes_af.py
./build.sh && build/Yes-af.app/Contents/MacOS/YesAf --selftest
```

The first runs a real hub on a spare port with a temporary state folder. The second checks the popup's placement, drag, focus and sound rules without opening a window. Neither one clicks in a real popup.

## Uninstall

Quit the popup and the hub, then delete the repo folder and `~/.local/state/yes-af`. To remove what the popup saved: `defaults delete io.github.alex-foster-personal.yes-af`, and delete the folders named after that id in `~/Library/WebKit` and `~/Library/Caches`.

## Known gaps

- Nothing starts at login. You start the hub and the popup yourself.
- The popup has no menu bar item or quit button.
- The app is signed ad hoc and not notarised. Build it yourself.
- The window behaviour (focus, dragging, hover, hotkey) has no automated test.
- Ctrl+Option+Space is fixed. macOS may already use it for input source switching; change that shortcut, or use `--focus`.
- One hub serves one person. There are no accounts and no remote access other than your own port forwarding.
- Closed asks are dropped after 30 days, but `events.jsonl` is never trimmed and keeps the start of each title.
- A draft note stays in the page's local storage if its ask closes without being answered from that page.

## Licence

Apache-2.0, see [LICENSE](LICENSE). Copyright 2026 Alex Foster.
