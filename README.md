# mcp-guardrails

An AI agent that is connected to an MCP server can call every tool that server has.
When several agents share the same servers, a triage agent can delete what only a manager should delete.
`mcp-guardrails` sits between one agent and its MCP servers, shows it only the tools its policy permits, holds risky calls until a person approves them, and writes every decision to an audit log.

This is a reference project that shows how to run several agents with different permissions. It has not had an outside security review.

```mermaid
flowchart LR
    A["Agent (MCP client)"] <-->|stdio| G["mcp-guardrails<br>one process per agent"]
    G <-->|"permitted calls, stdio"| U["Upstream MCP servers"]
    G <-->|"requests and decisions"| S[("state.db")]
    P["Person"] -->|"approvals approve / deny"| S
    G -->|"every decision"| L["audit.jsonl"]
```

## Quick start

You need [uv](https://docs.astral.sh/uv/) and macOS or Linux. Windows is not supported.

```sh
git clone https://github.com/alanlekah/mcp-guardrails
cd mcp-guardrails
uv sync
uv run python examples/demo.py
```

The demo needs no LLM and no network. It starts the proxy as a real MCP client would, once per agent, and plays the person who approves. Its output:

```text
What each agent sees
  manager
    tickets__list_tickets
    tickets__get_ticket
    tickets__add_comment
    tickets__close_ticket
    tickets__delete_ticket (needs approval)
  triage
    tickets__list_tickets
    tickets__get_ticket
    tickets__add_comment
  fixer
    tickets__list_tickets
    tickets__get_ticket
    tickets__close_ticket (needs approval)

triage guesses the names of a forbidden tool and of one that does not exist
  tickets__delete_ticket
    error: This tool is not available.
  tickets__no_such_tool
    error: This tool is not available.

fixer closes T-2, and the human approves
mcp_guardrails.proxy: fixer wants to call tickets.close_ticket, approval ID 475749a27f201d7b
  waiting: fixer calls tickets.close_ticket with {"ticket_id": "T-2"}
  human: approved
  tickets__close_ticket
    ok: T-2 is closed
  tickets__get_ticket
    ok: {"id":"T-2","title":"Export button does nothing","status":"closed","comments":[]}

Audit log
{"time": "2026-12-24T16:33:35.964+00:00", "call_id": "89157fd27197b54c", "event": "end", "agent": "triage", "tool": "tickets.delete_ticket", "decision": "denied", "outcome": "not_run", "duration_ms": 0, "detail": "This tool is not available.", "arguments": {"ticket_id": "T-1"}}
{"time": "2026-12-24T16:33:35.966+00:00", "call_id": "756ad1db23cf72ec", "event": "end", "agent": "triage", "tool": "tickets.no_such_tool", "decision": "denied", "outcome": "not_run", "duration_ms": 0, "detail": "This tool is not available.", "arguments": {"ticket_id": "T-1"}}
{"time": "2026-12-24T16:33:36.722+00:00", "call_id": "475749a27f201d7b", "event": "start", "agent": "fixer", "tool": "tickets.close_ticket", "decision": "approved", "outcome": null, "duration_ms": null, "detail": null, "arguments": {"ticket_id": "T-2"}}
{"time": "2026-12-24T16:33:36.726+00:00", "call_id": "475749a27f201d7b", "event": "end", "agent": "fixer", "tool": "tickets.close_ticket", "decision": "approved", "outcome": "ok", "duration_ms": 108, "detail": null, "arguments": {"ticket_id": "T-2"}}
{"time": "2026-12-24T16:33:36.728+00:00", "call_id": "6f51ecb33cacfdc3", "event": "start", "agent": "fixer", "tool": "tickets.get_ticket", "decision": "allowed", "outcome": null, "duration_ms": null, "detail": null, "arguments": {"ticket_id": "T-2"}}
{"time": "2026-12-24T16:33:36.730+00:00", "call_id": "6f51ecb33cacfdc3", "event": "end", "agent": "fixer", "tool": "tickets.get_ticket", "decision": "allowed", "outcome": "ok", "duration_ms": 1, "detail": null, "arguments": {"ticket_id": "T-2"}}
```

The policy behind it is [examples/policy.yaml](examples/policy.yaml). `check` prints what a policy means for each agent, without calling any tool:

```sh
uv run mcp-guardrails check --policy examples/policy.yaml
```

```text
manager
  allow           tickets.list_tickets
  allow           tickets.get_ticket
  allow           tickets.add_comment
  allow           tickets.close_ticket
  needs approval  tickets.delete_ticket
triage
  allow           tickets.list_tickets
  allow           tickets.get_ticket
  allow           tickets.add_comment
  deny            tickets.close_ticket
  deny            tickets.delete_ticket
fixer
  allow           tickets.list_tickets
  allow           tickets.get_ticket
  deny            tickets.add_comment
  needs approval  tickets.close_ticket
  deny            tickets.delete_ticket
```

A pattern that matches no tool gets a `warning:` line under its agent. That is usually a typo, and a typo in a `deny` pattern matters.

## Use it with an MCP client

Add one entry per agent to the client's configuration. Clients start servers from a folder of their own choice, so use absolute paths, also for the `command` and `args` in the policy:

```json
{
  "mcpServers": {
    "tickets-as-fixer": {
      "command": "/path/to/mcp-guardrails/.venv/bin/mcp-guardrails",
      "args": [
        "serve", "--agent", "fixer",
        "--policy", "/path/to/policy.yaml",
        "--state", "/path/to/state.db",
        "--audit", "/path/to/audit.jsonl"
      ]
    }
  }
}
```

Without `--state` and `--audit` the files are `.mcp-guardrails/state.db` and `.mcp-guardrails/audit.jsonl` in the current folder. Agents can share both files.

## Policy reference

```yaml
servers:
  tickets:                          # letters, digits, "-" and "_", without "__" or a final "_"
    command: python
    args: [examples/ticket_server.py]
    env: {LOG_LEVEL: info}          # fixed values
    env_from: [TICKETS_API_KEY]     # copied from the proxy's environment, an error if unset
agents:
  fixer:
    allow: ["tickets.list_*", "tickets.get_ticket"]
    approve: ["tickets.close_ticket"]
    deny: ["tickets.delete_*"]
limits:
  approval_timeout_s: 300           # default
  max_result_chars: 20000           # default
```

- Patterns are shell-style (`*`, `?`, `[abc]`), case-sensitive, and match the full name `server.tool`.
- `deny` wins over `approve`, and `approve` wins over `allow`. A tool that matches nothing is denied.
- Agents see the name `server__tool`, because many clients do not accept dots. Upstream tools whose names still do not fit (letters, digits, `_` and `-`, 128 characters with the server name) are skipped with a message on stderr.
- Unknown keys, duplicate keys and unknown agents are errors.
- An upstream server gets `PATH`, `HOME` and the variables listed for it. Nothing else is passed on. Keep secrets out of the policy file and use `env_from` for them.
- Text in a result is cut after `max_result_chars` characters, and a note says so. An image or structured content that does not fit is left out.
- An upstream server that does not start stops the proxy with an error.

## How approvals work

A call to an `approve` tool does not run. The proxy stores a request with the agent, the tool, the exact arguments and an expiry time, and the call waits. A person decides from another terminal. This is a real session with two waiting calls:

```console
$ uv run mcp-guardrails approvals list
bba715d43bc14481  expires in 296s  fixer calls tickets.close_ticket with {"ticket_id": "T-2"}
fa5dd18147b35095  expires in 297s  fixer calls tickets.close_ticket with {"ticket_id": "T-3"}
$ uv run mcp-guardrails approvals approve bba715d43bc14481
approved once: fixer calls tickets.close_ticket with {"ticket_id": "T-2"}
$ uv run mcp-guardrails approvals deny fa5dd18147b35095
denied: fixer calls tickets.close_ticket with {"ticket_id": "T-3"}
$ uv run mcp-guardrails approvals approve bba715d43bc14481
error: no pending request 'bba715d43bc14481': unknown, expired or already decided
```

Use the same `--state` path as the proxy if you changed it.

- An approval belongs to the one call that is waiting. When the agent makes the same call again, it needs a new approval.
- Right before the tool runs, the call claims the approval. The claim is a single SQL `DELETE` that matches the ID, agent, tool, arguments and expiry, so it can succeed only once, also between processes.
- If the call is denied, times out or is cancelled, or if the state file cannot be used, the tool does not run.
- The proxy prints the ID of each new request on stderr. It has no other notifications.

## Audit log

One JSON object per line. A tool run writes a `start` record before the tool is called and an `end` record after it, with the same `call_id`. A call that does not run writes only an `end` record. For a call that asked for approval, `call_id` is the approval ID.

| `decision` | Meaning |
| --- | --- |
| `allowed` | The policy allows the tool. |
| `approved` | A person approved this call. |
| `rejected` | A person denied this call. |
| `expired` | The call timed out or was cancelled before a person decided. |
| `denied` | The proxy refused: the tool is not permitted, or the approval could not be checked. |

`outcome` is `ok`, `error` or `not_run`, and `null` in a `start` record. `duration_ms` counts from the arrival of the call, so it includes the wait for a person. Values are replaced by `[redacted]` when their key contains password, token, secret, api_key, authorization or cookie, at any depth.

## Design choices

- **Default deny.** A new upstream tool stays invisible until someone adds it to the policy. A forbidden tool and one that does not exist get the same answer, so guessing names tells the agent nothing.
- **Identity from the command line.** Whoever starts the proxy sets the agent with `--agent`. Nothing the client or the model sends can change it. Each agent gets its own process and its own upstream processes.
- **One-use approvals.** The person sees the exact arguments, and the approval covers only those, once. The proxy also sends each approved call only once. The SDK's `Client.call_tool` can repeat a request by itself, so the proxy uses the lower-level session call.
- **Fail closed.** If the state file is broken, the approval is refused. If the `start` record cannot be written, the tool does not run. If only the `end` record fails, the tool has already run, so the agent still gets the result and the error goes to stderr.

## Limits

- It does not inspect what a tool returns. Instructions hidden in a result reach the agent.
- It does not check tool descriptions either. The agent gets the upstream server's own text, whatever it says.
- It does not sandbox upstream servers. They run as your user and can read your files. On Linux they may also be able to read the environment of your other processes. Passing on few variables prevents accidents, it does not stop a hostile server.
- Anyone who can write the state file can approve. That includes an agent that has a shell or a file tool running as the same user.
- The audit log is a plain file. Anyone who can write it can change it.
- Rules look at tool names, not at arguments. "May close only its own tickets" cannot be expressed.
- Redaction goes by key name only. A secret inside a normal value, such as a comment text, is logged as it is. The state file holds arguments in full, because the person has to see them.
- Only tools are passed on. Resources, prompts, sampling and elicitation are not, and a tool that asks for input during a call fails.
- The policy and the upstream tool lists are read once, at startup. Restart the proxy after a change to either. An upstream server that stops is not restarted.
- Many MCP clients give up on a call after a time of their own. If that is shorter than `approval_timeout_s`, the call is cancelled and does not run.
- There is no time limit for a running tool and no rate limit.
- It runs on macOS and Linux only. It relies on `/usr/bin/env` and on Unix file permissions.

## Development

```sh
uv run pytest -q
uvx ruff check .
```

The tests run offline. They cover the policy rules, approvals (including two processes racing for the same one), the audit log, the environment of upstream servers, and the whole path over real stdio.

## License

[MIT](LICENSE)
