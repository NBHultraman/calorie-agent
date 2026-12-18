# Calorie Agent

Food tracking through any AI agent (Grok Bot, Claude, ChatGPT, ...), with the
same rules everywhere: consistency over precision, round up when unsure, a
calorie margin while cutting, numbers first, no people-pleasing. Design:
[DESIGN.md](DESIGN.md).

There are two ways to use it. Both share the same core, rules and data
format.

| | Self-install (CLI) | MCP server |
|---|---|---|
| Who runs it | The agent, on its own computer | You, on a computer or a host |
| Setup | Tell the agent: "Install `<repo URL>` and follow AGENTS.md" | Run the server and give the agent its URL |
| Dependencies | Python 3.10+ only (plus `tzdata` on Windows) | `mcp` package |
| Data | On the agent's computer | On your machine, shared by every agent you connect |
| Moving data | `export_csv` / `import_csv` | Not needed |

## Self-install by an agent

Tell your agent:

> Install https://github.com/NBHultraman/calorie-agent and follow its AGENTS.md
> to track my food.

[AGENTS.md](AGENTS.md) walks the agent through install, setup, reminders,
logging, activity screenshots, weigh-ins and weekly CSV backups.

Try the CLI yourself. It needs no packages on macOS or Linux:

```bash
git clone https://github.com/NBHultraman/calorie-agent.git
cd calorie-agent
python3 -m calorie_agent rules
python3 -m calorie_agent setup '{"kcal": 2200, "protein_g": 180, "timezone": "America/Chicago"}'
```

On Windows, `py -m pip install tzdata` once, then use `py -m calorie_agent ...`.

## Which agents can use it

Most logging happens on a phone, away from a desk. Phone apps cannot run a
program on your computer, so on a phone it works when the agent has **its
own computer** (self-install) or connects to a **hosted URL** (MCP over
HTTPS).

| Agent | Phone | Desktop | How | Data lives |
|---|---|---|---|---|
| Grok Bot | yes | yes | Self-install (tested) | Grok's computer; same on phone and desktop |
| Meta Muse | yes | web | Self-install, or a custom connector to a hosted URL (not tested yet) | Muse's computer, or your server |
| Claude Desktop | no | yes | Local MCP server | Your computer |
| Claude Code, Muse Code, Codex, Cursor | no | yes | Local MCP server or the CLI | Your computer |
| ChatGPT, Claude mobile | yes | yes | Hosted URL only | Your server |

Data does not sync between these: each place keeps its own log. Move it
with `export_csv` and `import_csv`. One shared log for every device and
agent needs a hosted server (Phase 2).

### Grok Bot

Tell it:

> Install https://github.com/NBHultraman/calorie-agent on your computer and
> follow its AGENTS.md to track my food.

Grok's mobile and desktop apps talk to the same Grok with the same computer,
so the log is the same on both. Updates: ask it to `git pull`.

Grok's computer can occasionally be reset, which wipes the log. AGENTS.md
has it back up weekly to Google Drive or OneDrive when connected, otherwise
to a file sent to you. Grok can also connect to a hosted server through a
public HTTPS URL instead (see [MCP server](#mcp-server)).

### Meta Muse

Muse runs on its own Linux cloud computer, so the same message as for Grok
should work. This is based on third-party guides and is **not tested yet**.
Ask Muse to show the output of `python3 -m calorie_agent get_status` to
confirm it really ran, and whether files on its computer are kept between
conversations; if not, the weekly CSV backup in AGENTS.md matters even more.

Muse can also connect to a hosted server: say in a chat that you want to add
a custom MCP connector and give it the full URL (see
[MCP server](#mcp-server); the secret is in the URL path, so no extra
key is needed). A server on your own computer is not reachable from Muse
without a public tunnel.

### Claude Desktop

Clone the repo and install the MCP package:

```bash
git clone https://github.com/NBHultraman/calorie-agent.git
cd calorie-agent
python3 -m venv .venv
.venv/bin/python -m pip install "mcp>=2.3,<3"      # Windows: .venv\Scripts\python
```

Then add the server to Claude Desktop's config file
(Settings > Developer > Edit Config; macOS:
`~/Library/Application Support/Claude/claude_desktop_config.json`, Windows:
`%APPDATA%\Claude\claude_desktop_config.json`), using your own absolute
paths, and restart Claude Desktop:

```json
{
  "mcpServers": {
    "calorie-agent": {
      "command": "/Users/you/calorie-agent/.venv/bin/python",
      "args": ["-m", "calorie_agent.server"],
      "env": { "PYTHONPATH": "/Users/you/calorie-agent" }
    }
  }
}
```

On Windows use `C:\\Users\\you\\calorie-agent\\.venv\\Scripts\\python.exe`
(double backslashes in JSON).

### Claude Code

In the cloned folder, add a `.mcp.json` like the block above (same
`mcpServers` content) and approve it when Claude Code asks. Or skip MCP and
let it use the CLI as AGENTS.md describes.

### Muse Code

Muse Code reads MCP servers from the `mcpServers` block of
`~/.config/muse/settings.json`, which must include `"schema_version": 1`
(per third-party guides; not tested):

```json
{
  "schema_version": 1,
  "mcpServers": {
    "calorie-agent": {
      "command": "/home/you/calorie-agent/.venv/bin/python",
      "args": ["-m", "calorie_agent.server"],
      "env": { "PYTHONPATH": "/home/you/calorie-agent" }
    }
  }
}
```

### ChatGPT and other phone apps without their own computer

These need the server at a public HTTPS URL; see [MCP server](#mcp-server).
Your computer and the tunnel must stay on. A hosted version is planned for
Phase 2.

## Commands and tools

| Name | What it does |
|---|---|
| `setup` | First-time questions, then suggested targets with reasons and reminder times |
| `update_settings` | View or change targets, margin, reminders, review frequency, profile |
| `log_meal` | Log a meal (items with kcal and macros, or saved foods) and get today's totals |
| `edit_entry` | Fix or delete a logged meal |
| `food_library` | Save, find, delete home recipes and staples |
| `log_note` | Notes about a day (travel, sick, period, alcohol, poor sleep...) shown in reviews; never change the budget |
| `log_body` | Log a weigh-in and/or activity from a watch screenshot (observation only; never changes the calorie budget) |
| `get_status` | Today, one day, or a date-range review |
| `export_csv` | Item-level or daily CSV, any date range |
| `import_csv` | CLI only: import a meal log CSV (this program's or another: needs a date and a calories column such as `kcal`, `calories`, `base_kcal`); note rows and duplicates skipped |

Every response is `{data, guidance, next}`. The rules live in
`calorie_agent/rules.py`; the MCP server sends them as its instructions and
the CLI prints them with `rules`.

The margin (default +10% while cutting) applies to calories only; protein is
never inflated.

## Develop

macOS / Linux:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pytest -q
```

Windows (PowerShell):

```powershell
py -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```

```powershell
.venv\Scripts\python -m pytest -q
```

## MCP server

**Local agent (stdio)**, e.g. Claude Code in this folder (`.mcp.json`, not
committed) or a desktop app that launches MCP servers:

```bash
.venv/bin/python -m calorie_agent.server        # Windows: .venv\Scripts\python
```

**Remote agent (HTTP)**, which connects to a public URL:

```bash
.venv/bin/python -m calorie_agent.server --http --public   # Windows: .venv\Scripts\python
```

It prints `http://127.0.0.1:8765/mcp/<token>`. The token is created once and
saved next to the database. **The path is the password**: anyone with the
full URL can read and write your log. Set `CALORIE_AGENT_TOKEN` to choose
your own.

To reach it from the internet, use a Cloudflare quick tunnel. Install
`cloudflared` (macOS: `brew install cloudflared`; Windows:
`winget install Cloudflare.cloudflared`; Linux: see Cloudflare's docs), then:

```bash
cloudflared tunnel --url http://127.0.0.1:8765
```

Give the agent `https://<random>.trycloudflare.com/mcp/<token>`. The address
changes whenever cloudflared restarts, and your computer must be on for the
agent to log.

## Data

- Default database: `~/.calorie-agent/calorie.db`, outside the code folder.
  Override with `--db` or `CALORIE_AGENT_DB`. (The local `.mcp.json` in this
  folder points at `data\calorie.db`.)
- Back up with `export_csv`, or by copying the database file.
- `data/`, `.mcp.json` and `.claude/` are in `.gitignore`, so personal data
  and local config are never pushed.
