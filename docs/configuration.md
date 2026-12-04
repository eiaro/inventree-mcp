# Configuration and clients

This guide covers configuring the server, connecting MCP clients over stdio and enabling
write mode. Container deployment is in [deployment.md](deployment.md), and remote HTTP
access is in [remote-access.md](remote-access.md).

## Service account

Create a dedicated InvenTree user and API token for the server. InvenTree enforces that
account's permissions on every request, so grant only what the assistant should be able
to do:

- for read-only use, view permissions for the areas you want to expose;
- for write mode, the matching add, change and delete permissions. Parameter templates and
  selection lists need a staff account in InvenTree.

The server uses one account, token and HTTP client for all reads and writes.

## Settings

Settings come from environment variables, or from a dotenv file passed explicitly with
`--env-file`. Environment variables take precedence over the file. No `.env` file is read
implicitly, and no parent directory is searched. [`.env.example`](../.env.example) is a
starting point.

| Variable | Required | Default | Meaning |
|---|---|---|---|
| `INVENTREE_BASE_URL` | yes | — | InvenTree origin, for example `https://inventree.example.com`, without `/api/` or a query string. `http://` is accepted only for loopback hosts. |
| `INVENTREE_API_TOKEN` | one of the two | — | The API token. |
| `INVENTREE_API_TOKEN_FILE` | one of the two | — | Path to a file containing only the token. Preferred. |
| `INVENTREE_CA_BUNDLE` | no | — | PEM bundle for a private certificate authority. |
| `INVENTREE_VERIFY_TLS` | no | `true` | `false` is accepted only for loopback hosts. Use `INVENTREE_CA_BUNDLE` instead. |
| `INVENTREE_REQUEST_TIMEOUT` | no | `30` | Read timeout in seconds, at most 300. |
| `INVENTREE_MCP_LOG_LEVEL` | no | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`. Logs go to stderr. |
| `INVENTREE_MCP_WRITE_ENABLED` | no | `false` | Adds the eight write tools on both transports. |
| `INVENTREE_MCP_TRANSPORT` | no | `stdio` | `stdio` or `http`. HTTP needs the settings in [remote-access.md](remote-access.md#configuration). |

Set exactly one of `INVENTREE_API_TOKEN` and `INVENTREE_API_TOKEN_FILE`. Keep the token
file readable only by the user that runs the server (`chmod 600`), and never commit a
dotenv file. Invalid settings stop the server with exit status 3; the message names the
variable, never its value. The detailed rules are in
[security.md](security.md#1-configuration-and-credentials).

## Running the server

```sh
uv run inventree-mcp --env-file /path/to/.env
```

`python -m inventree_mcp` is equivalent. Options: `--env-file PATH`,
`--transport stdio|http` and `--version`.

In stdio mode the server is started by an MCP client: stdout carries only MCP messages and
diagnostics go to stderr. Started by hand, it waits silently for protocol input.

| Exit status | Meaning |
|---|---|
| 0 | stdin closed; normal shutdown |
| 2 | invalid command line, or `--env-file` is not a readable file |
| 3 | invalid configuration |
| 130 | interrupted |

## Connecting an MCP client

In the examples, replace `<REPO>` with the absolute path of the checkout and `<ENV_FILE>`
with the absolute path of the dotenv file. To run the container image instead of uv, see
[deployment.md](deployment.md#running-it-from-an-mcp-client).

**Claude Code:**

```sh
claude mcp add inventree -- uv run --directory <REPO> inventree-mcp --env-file <ENV_FILE>
```

**Claude Desktop** (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "inventree": {
      "command": "uv",
      "args": ["run", "--directory", "<REPO>", "inventree-mcp", "--env-file", "<ENV_FILE>"]
    }
  }
}
```

**Codex** (`~/.codex/config.toml`):

```toml
[mcp_servers.inventree]
command = "uv"
args = ["run", "--directory", "<REPO>", "inventree-mcp", "--env-file", "<ENV_FILE>"]
```

**MCP Inspector** (command-line mode):

```sh
npx @modelcontextprotocol/inspector@2.17.0 --cli --method tools/list -- uv run --directory <REPO> inventree-mcp --env-file <ENV_FILE>
npx @modelcontextprotocol/inspector@2.17.0 --cli --method tools/call --tool-name get_server_info -- uv run --directory <REPO> inventree-mcp --env-file <ENV_FILE>
```

### Checking the connection

Ask the assistant to call `get_server_info`. It reports the InvenTree and API versions and
whether the API version is verified:

- `compatibility_status: "verified"` and `ordinary_operations_allowed: true`: inventory
  tools are available;
- otherwise, `blocking_reasons` explains why inventory tools refuse to run;
- a tool error such as `[connection] …` means InvenTree could not be reached.

A verified status means the API version matches the verified contract. InvenTree still
authorises each request with the service account's permissions.

## Write mode

Set `INVENTREE_MCP_WRITE_ENABLED=true` and grant the service account the InvenTree
permissions for the changes you want to allow. Local stdio and remote HTTP then expose the
same eight write tools:

| Tool | Purpose |
|---|---|
| `plan_create_part`, `plan_update_parts` | Create parts, or update fields on existing parts |
| `plan_part_parameter_values` | Create missing parameter values |
| `plan_parameter_changes` | Set or remove parameter values on up to four parts |
| `plan_structure_changes` | Categories, templates, assignments, selection lists, companies, sourcing, stock, BOMs, pricing, and purchase, sales and build orders |
| `apply_write_plan`, `apply_structure_plan` | Apply an approved plan |
| `verify_write_outcome` | Re-read the result of a pending or uncertain step without sending anything |

How plans work:

- **Planning changes nothing.** A plan validates the input, reads the current state and
  returns a summary, a plan ID and a digest.
- **One approval covers the whole plan.** Clients that support MCP elicitation ask you to
  confirm when the plan is applied. Other clients rely on their own tool-approval prompt.
- **Deletions** must be covered by the approval and applied with `confirm_deletions=true`.
  Plans that delete objects show InvenTree's reported dependency counts first.
- **Plans are single-use and expire after 10 minutes.** They are held in memory and are
  lost when the server restarts. Over HTTP, each authenticated client sees only its own
  plans.
- **Apply rechecks current state.** An object that changed after planning is reported as a
  `conflict`. Apply stops at the first step that does not succeed. Earlier steps remain
  applied.
- **Outcomes are reported per step.** A change that was sent but could not be read back is
  reported as such, and `unknown` means the outcome could not be determined. Check
  InvenTree before retrying. Mutations are never retried automatically.

Every mutation is recorded in a structured audit log entry on stderr, without secrets. The
per-operation details and limits are in the [tool reference](tools.md).
