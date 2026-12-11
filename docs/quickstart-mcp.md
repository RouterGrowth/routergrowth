# Quickstart: MCP server

RouterGrowth speaks the Model Context Protocol (MCP): connect once and your agent gets the discover, inspect, run loop as native tools, with the spending rules delivered in the handshake. Nothing to install. This page is the full reference for setting up a client: one recipe per client, then the server's details, the OAuth flow, the tools and troubleshooting. An agent doing the setup can start with the short [connection guide](/connect.md).

```text
https://api.routergrowth.com/mcp
```

- **Transport:** Streamable HTTP, stateless. Every request is one POST answered with one JSON response: no session to keep alive, no stream to hold open.
- **Sign-in:** OAuth (sign in once in the browser and approve a workspace) or an API key sent as `Authorization: Bearer rg_live_...`. Both reach the same workspace, wallet and [error codes](/docs/api/errors).
- **Tools:** listed under [The tools](#the-tools); `tools/list` returns those available to your workspace.

## Pick your setup

- **claude.ai, Claude Desktop, Claude mobile:** [custom connector](#claudeai-claude-desktop-and-claude-mobile), OAuth.
- **ChatGPT:** [custom MCP plugin](#chatgpt), OAuth.
- **Grok Bot:** [custom connector](#grok-bot), OAuth.
- **Mistral Vibe (Le Chat), Perplexity, Manus:** [other chat apps](#other-chat-apps), OAuth or key.
- **Claude Code:** [`claude mcp add`](#claude-code), OAuth or key.
- **Codex:** [`codex mcp add`](#codex), OAuth or key.
- **Hermes Agent:** [`mcp_servers` in `config.yaml`](#hermes-agent), OAuth or key.
- **Cursor, VS Code, Gemini CLI, Cline, Zed, Devin Desktop (Windsurf), Goose, Kiro, JetBrains, Warp:** [IDE and CLI clients](#ide-and-cli-clients), OAuth or key.
- **Your own agent on the Claude API, Claude Managed Agents or the Claude Agent SDK:** [Claude platform](#claude-api), key.
- **Your own agent on the OpenAI API or the OpenAI Agents SDK:** [OpenAI platform](#openai-responses-api-and-agents-sdk), key.
- **LangChain, LangGraph, Vercel AI SDK, Google ADK, LlamaIndex, CrewAI, Mastra:** [agent frameworks](#agent-frameworks), key.
- **n8n, Make, Zapier, Microsoft Copilot Studio, Dify and other no-code builders:** [no-code builders](#no-code-agent-builders), key or OAuth.
- **A client that only starts local (stdio) servers:** [mcp-remote bridge](#clients-that-only-start-local-servers), key or OAuth.
- **Anything else:** [any MCP client](#any-other-mcp-client), key.

Not sure where the agent will run? Use a key: every MCP client that can send a header works with it. Then [test the connection](#test-the-connection) from the machine or platform the agent runs on.

## Before you connect

1. Sign in on the [dashboard](/dashboard) with Google, GitHub, a password or an emailed code. 
2. For a key-based setup, create a key under **Settings > API keys**. Every key minted on the hosted API is a live key (`rg_live_...`) and runs live providers.
3. Keep the key in your platform's secret store or an environment variable, never in a committed file.

OAuth setups need none of this ahead of time: the sign-in page creates the workspace on the first connection.

## Chat apps

### claude.ai, Claude Desktop and Claude mobile

1. Open **Customize → Connectors** and select **Add custom connector**.
2. Name it `RouterGrowth` and enter `https://api.routergrowth.com/mcp` as the URL. If the dialog asks how people connect, choose **Sign in now**, and for **OAuth client** choose **Register automatically**: RouterGrowth does not read Claude's published identity. Select **Add**.
3. Sign in on the RouterGrowth page (password, Google, GitHub or an emailed code; select **Connect** if it does not open) and approve the workspace.
4. In a chat, select **+**, then **Connectors**, turn RouterGrowth on and ask Claude to check your RouterGrowth balance. That call is free.

On Team and Enterprise plans, an Owner adds the connector first under **Organization settings → Connectors → Add → Custom → Web**; members then select **Connect** under **Customize → Connectors** and sign in with their own RouterGrowth account. The Free plan allows one custom connector. A connector added on claude.ai also appears in Claude Desktop and the mobile apps.

Organizations with the request headers beta can choose **No sign-in** and add the header `authorization` with the value `Bearer rg_live_...` under **Request headers** instead; everyone who uses that connector then shares the key's workspace. For one tool per operation instead of the discover, inspect, run loop, use the [Claude connector](/docs/claude-connector).

### ChatGPT

ChatGPT cannot send an API key, so it connects over OAuth.

1. Open [Plugins](https://chatgpt.com/plugins), select **+**, then **Add custom MCP server**.
2. Name it **RouterGrowth**, enter `https://api.routergrowth.com/mcp` as the **Server URL** under **Connection**, and choose **OAuth** for authentication.
3. Select **I understand and want to continue**, then **Create as a plugin**.
4. Install the plugin. When ChatGPT opens the RouterGrowth page, sign in and approve the workspace whose tools and balance you want to use.
5. In a new chat, type **@**, pick RouterGrowth and ask it to check your balance.

Custom MCP plugins run in ChatGPT on the web. Your plan and workspace permissions decide whether you can add one and whether its write tools, which include every paid tool, are available; on Business, Enterprise and Edu an admin may have to allow them ([OpenAI's help article](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt)). ChatGPT asks you to confirm each call to a tool not marked read-only (`run`, `batch_run`, `watch`, `table_write`, `feedback`) and can remember your answer for the rest of the conversation; the free read tools run without asking. OpenAI's [guide](https://developers.openai.com/api/docs/guides/custom-mcp-server) has the current screens.

### Grok Bot

1. In the Grok Bot desktop app, open **Connect apps** in the sidebar and choose **Add a custom connector** at the bottom.
2. Name it `RouterGrowth`, set the type to **Remote HTTPS** and paste `https://api.routergrowth.com/mcp` as the server URL. Leave the headers and the OAuth client fields empty.
3. Choose **Add plugin**, finish the sign-in in the browser and pick the workspace.
4. In a chat, type **@**, pick RouterGrowth and ask it to check your balance.

These steps follow [xAI's documentation](https://docs.x.ai/grok-bot/mcp) as read on 2 December 2026. A Bot can also add the server when you give it the URL, and on a team account an admin's MCP policy can block servers. What a Bot can do once connected, with eight use cases and their prompts: [GTM data for Grok Bot](/grok-bot).

### Other chat apps

- **Mistral Vibe (formerly Le Chat):** **Connectors → + Add Connector → Custom MCP Connector**, name `RouterGrowth`, the URL, then **Connect** and sign in with OAuth. Only an admin can add connectors.
- **Perplexity:** **Plugins → Add custom → Add MCP connector → Remote** (for an organization, an admin uses **Organization settings → Connectors → Custom connector**), the URL, Streamable HTTP, and **API Key** authentication with your key. Prefer the key: Perplexity's OAuth option is reported to fail with servers that issue no client secret, as RouterGrowth does.
- **Manus:** **Settings → Connectors → Add connectors → Custom MCP**, transport HTTP, the URL, and the header `Authorization: Bearer rg_live_...`.

## Coding agents

### Claude Code

```bash
claude mcp add --transport http routergrowth https://api.routergrowth.com/mcp
```

Then sign in: run `/mcp` inside Claude Code, pick **routergrowth** and finish the sign-in in the browser, or run `claude mcp login routergrowth` from the shell. Over SSH, add `--no-browser`: Claude Code prints the sign-in address, and you paste the redirect URL back when it asks. Approve the workspace on the RouterGrowth page; Claude Code stores the token and refreshes it on its own. `claude -p` and Agent SDK runs cannot open the browser, so sign in from an interactive session first. Add `--scope project` to share the server through `.mcp.json`: each teammate signs in with their own account, so nothing secret lands in the file.

With a key instead (CI, a headless box, a script):

```bash
claude mcp add --transport http routergrowth https://api.routergrowth.com/mcp \
  --header "Authorization: Bearer rg_live_..."
```

In a shared `.mcp.json`, reference an environment variable instead of pasting the key: `"headers": {"Authorization": "Bearer ${ROUTERGROWTH_API_KEY}"}`. Claude Code never offers OAuth for a server that already sends an `Authorization` header, so remove the header to switch back.

In **Claude Desktop's Code tab** with a local project, use Connectors or merge `"routergrowth": {"type": "http", "url": "https://api.routergrowth.com/mcp"}` into the project's `.mcp.json` under `mcpServers`, keeping existing entries, then sign in. Desktop Chat and Cowork use the [custom connector](#claudeai-claude-desktop-and-claude-mobile). For remote sessions, follow [Claude's Desktop guidance](https://code.claude.com/docs/en/desktop) for that environment.

### Codex

```bash
codex mcp add routergrowth --url https://api.routergrowth.com/mcp
```

Codex finds the OAuth server and opens the consent page right away; `codex mcp login routergrowth` signs in again later, and `codex mcp list` shows whether the server is authenticated. The CLI and the IDE extension share `~/.codex/config.toml`.

With a key instead, keep the bare key (no `Bearer ` prefix) in an environment variable; Codex reads it at start, so the config file never holds it:

```bash
export ROUTERGROWTH_API_KEY=rg_live_...
codex mcp add routergrowth --url https://api.routergrowth.com/mcp --bearer-token-env-var ROUTERGROWTH_API_KEY
```

Codex asks before it calls a tool the server marks as destructive, and RouterGrowth marks every tool that spends, sends or deletes that way: `run`, `batch_run`, `watch`, `loop` and `table_write`. A session with no one to ask (`approval_policy = "never"`, the setting for non-interactive runs) refuses those calls instead with `MCP tool call requires approval, but approval policy is never`, while `discover`, `inspect`, `history` and the other read-only tools keep working. To let an unattended run spend, approve the tools it needs in `~/.codex/config.toml`:

```toml
[mcp_servers.routergrowth.tools.run]
approval_mode = "approve"

[mcp_servers.routergrowth.tools.batch_run]
approval_mode = "approve"
```

`default_tools_approval_mode = "approve"` under `[mcp_servers.routergrowth]` covers every tool at once. Either way `max_cost`, `max_total_cost` and the workspace's [spend guard](/docs/api/overview#spend-guard) still cap what the run can spend.

### Hermes Agent

Add the server to the profile's `config.yaml` (`~/.hermes/config.yaml`, or `~/.hermes/profiles/<name>/config.yaml` for a named profile). Each profile has its own config.

```yaml
mcp_servers:
  routergrowth:
    url: "https://api.routergrowth.com/mcp"
    auth: oauth
```

Then run `hermes mcp login routergrowth` in a terminal (`hermes -p <name> mcp login routergrowth` for a named profile). Hermes prints an authorization URL, opens the browser when it can and waits on a loopback port: sign in on the RouterGrowth page and approve the workspace. Hermes stores the token and refreshes it on its own. Restart the session or run `/reload-mcp`, then ask the agent to check your RouterGrowth balance.

When Hermes runs on a server and your browser is on another machine, the final redirect to `http://127.0.0.1:<port>/callback` cannot reach it. Copy that address (the RouterGrowth page shows it as a link after you approve) and paste it at the Hermes prompt, or forward the port before you approve:

```bash
ssh -N -L <port>:127.0.0.1:<port> <user>@<server>
```

The code in that address works once and expires after 5 minutes. Sign in before you schedule the profile with cron: a cron run cannot complete the browser step. Keep one Hermes process per stored sign-in: RouterGrowth rotates the refresh token on every use, and a rotated token used again revokes the sign-in for every process that holds it.

With a key instead:

```yaml
mcp_servers:
  routergrowth:
    url: "https://api.routergrowth.com/mcp"
    headers:
      Authorization: "Bearer rg_live_..."
```

## IDE and CLI clients

Every client names its fields differently, so copy the block for yours. Where OAuth is supported, leave out the header: the client finds the RouterGrowth sign-in page by itself.

**Cursor**: `.cursor/mcp.json` in the project, or `~/.cursor/mcp.json` for every project. Without `headers`, Cursor signs in through the browser.

```json
{
  "mcpServers": {
    "routergrowth": {
      "url": "https://api.routergrowth.com/mcp",
      "headers": {"Authorization": "Bearer ${env:ROUTERGROWTH_API_KEY}"}
    }
  }
}
```

**VS Code and GitHub Copilot**: `.vscode/mcp.json`. The servers live under `servers` and need `"type": "http"`. VS Code asks for the key once and stores it; without `headers` and `inputs`, it registers itself and opens the RouterGrowth sign-in page instead.

```json
{
  "inputs": [
    {
      "type": "promptString",
      "id": "routergrowth-key",
      "description": "RouterGrowth API key",
      "password": true
    }
  ],
  "servers": {
    "routergrowth": {
      "type": "http",
      "url": "https://api.routergrowth.com/mcp",
      "headers": {"Authorization": "Bearer ${input:routergrowth-key}"}
    }
  }
}
```

**Gemini CLI**: add the server, then run `/mcp auth routergrowth` inside Gemini CLI to sign in. For a key, add `-H "Authorization: Bearer rg_live_..."` to the command. Add `-s user` to register it for every project instead of the current one.

```bash
gemini mcp add -t http routergrowth https://api.routergrowth.com/mcp
```

**Cline**: **MCP Servers → Configure → Configure MCP Servers**. Cline needs `"type": "streamableHttp"`: it rejects `"http"`, and without a type it falls back to the old SSE transport, which RouterGrowth does not serve. The VS Code extension does not run OAuth, so use a key.

```json
{
  "mcpServers": {
    "routergrowth": {
      "type": "streamableHttp",
      "url": "https://api.routergrowth.com/mcp",
      "headers": {"Authorization": "Bearer rg_live_..."}
    }
  }
}
```

**Zed**: `settings.json`, or **Settings → AI → MCP Servers → Add Server → Add Remote Server**. The key is `context_servers`, not `mcpServers`; without `headers`, Zed signs in with OAuth.

```json
{
  "context_servers": {
    "routergrowth": {
      "url": "https://api.routergrowth.com/mcp",
      "headers": {"Authorization": "Bearer rg_live_..."}
    }
  }
}
```

**Other clients**:

| Client | Where | OAuth | Key |
| --- | --- | --- | --- |
| Devin Desktop (Windsurf) | `devin mcp add -s user routergrowth <url>` | `devin mcp login routergrowth` | `headers` in its MCP config |
| Goose | `goose configure` → Add Extension → Remote Extension (Streamable HTTP) | automatic | `headers` map |
| Kiro | `.kiro/settings/mcp.json`, `mcpServers` | automatic | `url` + `headers` |
| Junie (JetBrains) | `.junie/mcp/mcp.json` | `/mcp` → Authorize | `url` + `headers` |
| JetBrains AI Assistant | Settings → Tools → AI Assistant → Model Context Protocol (MCP) | [mcp-remote](#clients-that-only-start-local-servers) | [mcp-remote](#clients-that-only-start-local-servers) |
| Warp | Settings → Agents → MCP servers → Add | automatic | `url` + `headers` |
| Amazon Q Developer (IDE) | chat tools icon → add → transport `http` | automatic | Headers field |

### Clients that only start local servers

Some clients can only launch a local (stdio) server, for example `claude_desktop_config.json` in Claude Desktop, or cannot sign in to a remote server with OAuth, like JetBrains AI Assistant. Bridge them with `mcp-remote`, which runs locally and forwards to RouterGrowth:

```json
{
  "mcpServers": {
    "routergrowth": {
      "command": "npx",
      "args": ["-y", "mcp-remote@latest", "https://api.routergrowth.com/mcp",
               "--header", "Authorization:${RG_AUTH}"],
      "env": {"RG_AUTH": "Bearer rg_live_..."}
    }
  }
}
```

Keep `Authorization:${RG_AUTH}` without a space: some clients mangle arguments that contain spaces. Leave out the two `--header` arguments to sign in with OAuth instead; mcp-remote opens the browser and keeps the token in `~/.mcp-auth`. In Claude Desktop, the [Connectors setup](#claudeai-claude-desktop-and-claude-mobile) is simpler; use the bridge only when a local config is required.

## Your own agent

For an agent you run in code, pass the key from your secret store. None of these need a browser.

### Claude API

The Messages API connects to MCP servers for you (beta header `mcp-client-2025-11-20`). Pass the key as `authorization_token`, and reference the server from an `mcp_toolset`:

```python
import os
import anthropic

client = anthropic.Anthropic()

response = client.beta.messages.create(
    model="claude-opus-5-5",
    max_tokens=4096,
    betas=["mcp-client-2025-11-20"],
    mcp_servers=[{
        "type": "url",
        "url": "https://api.routergrowth.com/mcp",
        "name": "routergrowth",
        "authorization_token": os.environ["ROUTERGROWTH_API_KEY"],
    }],
    tools=[{"type": "mcp_toolset", "mcp_server_name": "routergrowth"}],
    messages=[{"role": "user", "content": "Check my RouterGrowth balance."}],
)
```

The connector runs on the Claude API, Claude Platform on AWS and Microsoft Foundry. Elsewhere, run an MCP client yourself, as in [agent frameworks](#agent-frameworks).

### Claude Managed Agents

Declare the server on the agent (no credential there), then store the key in a vault as a `static_bearer` credential for the same URL and attach the vault when you start a session:

```python
agent = client.beta.agents.create(
    name="GTM research",
    model="claude-opus-5-5",
    mcp_servers=[{"type": "url", "name": "routergrowth", "url": "https://api.routergrowth.com/mcp"}],
    tools=[{"type": "mcp_toolset", "mcp_server_name": "routergrowth"}],
)
vault = client.beta.vaults.create(display_name="RouterGrowth")
client.beta.vaults.credentials.create(
    vault_id=vault.id,
    display_name="RouterGrowth API key",
    auth={"type": "static_bearer", "mcp_server_url": "https://api.routergrowth.com/mcp",
          "token": os.environ["ROUTERGROWTH_API_KEY"]},
)
session = client.beta.sessions.create(agent=agent.id, environment_id=environment.id, vault_ids=[vault.id])
```

MCP tools ask for approval before each call by default (`always_ask`); set a permission policy on the toolset to change that. On an environment with `limited` networking, add `api.routergrowth.com` to `allowed_hosts` or set `allow_mcp_servers: true`, or session creation fails with a `400`.

### Claude Agent SDK

```python
import asyncio
import os
from claude_agent_sdk import ClaudeAgentOptions, query

options = ClaudeAgentOptions(
    mcp_servers={
        "routergrowth": {
            "type": "http",
            "url": "https://api.routergrowth.com/mcp",
            "headers": {"Authorization": f"Bearer {os.environ['ROUTERGROWTH_API_KEY']}"},
        }
    },
    allowed_tools=["mcp__routergrowth__*"],
)


async def main():
    async for message in query(prompt="Check my RouterGrowth balance.", options=options):
        print(message)

asyncio.run(main())
```

The SDK cannot run the browser sign-in, so pass the key in `headers`. `allowed_tools` lets the agent call every RouterGrowth tool without asking; list single tools (`mcp__routergrowth__discover`, `mcp__routergrowth__inspect`, ...) to keep paid calls behind a permission check.

### OpenAI Responses API and Agents SDK

The Responses API calls the server from OpenAI's side, with the key you pass in `headers` on each request:

```python
import os
from openai import OpenAI

client = OpenAI()

response = client.responses.create(
    model="gpt-5.5",
    tools=[{
        "type": "mcp",
        "server_label": "routergrowth",
        "server_url": "https://api.routergrowth.com/mcp",
        "headers": {"Authorization": f"Bearer {os.environ['ROUTERGROWTH_API_KEY']}"},
        "require_approval": "never",
    }],
    input="Check my RouterGrowth balance.",
)
```

With the OpenAI Agents SDK, the connection runs in your process. Raise `client_session_timeout_seconds`: its default of 5 seconds cuts off any paid run that takes longer.

```python
import asyncio
import os
from agents import Agent, Runner
from agents.mcp import MCPServerStreamableHttp


async def main():
    async with MCPServerStreamableHttp(
        name="routergrowth",
        params={
            "url": "https://api.routergrowth.com/mcp",
            "headers": {"Authorization": f"Bearer {os.environ['ROUTERGROWTH_API_KEY']}"},
            "timeout": 30,
        },
        client_session_timeout_seconds=120,
        cache_tools_list=True,
    ) as routergrowth:
        agent = Agent(name="GTM research", mcp_servers=[routergrowth])
        result = await Runner.run(agent, "Check my RouterGrowth balance.")
        print(result.final_output)

asyncio.run(main())
```

### Agent frameworks

**LangChain and LangGraph** (langchain 1.4 or later, `pip install "langchain[mcp]"`):

```python
import os
from fastmcp.client import Client
from langchain.mcp import MCPAdapter


async def main():
    async with MCPAdapter(Client("https://api.routergrowth.com/mcp",
                                 auth=os.environ["ROUTERGROWTH_API_KEY"])) as routergrowth:
        tools = await routergrowth.list_tools()
        # pass tools to create_agent(...) and run the agent inside this block
```

On the older `langchain-mcp-adapters`, use `MultiServerMCPClient({"routergrowth": {"transport": "http", "url": "https://api.routergrowth.com/mcp", "headers": {"Authorization": "Bearer rg_live_..."}}})`.

**Vercel AI SDK**:

```ts
import { createMCPClient } from "@ai-sdk/mcp";

const routergrowth = await createMCPClient({
  transport: {
    type: "http",
    url: "https://api.routergrowth.com/mcp",
    headers: { Authorization: `Bearer ${process.env.ROUTERGROWTH_API_KEY}` },
  },
});
const tools = await routergrowth.tools();
```

**Google ADK**:

```python
import os
from google.adk.agents import LlmAgent
from google.adk.tools.mcp_tool import McpToolset
from google.adk.tools.mcp_tool.mcp_session_manager import StreamableHTTPConnectionParams

routergrowth = McpToolset(connection_params=StreamableHTTPConnectionParams(
    url="https://api.routergrowth.com/mcp",
    headers={"Authorization": f"Bearer {os.environ['ROUTERGROWTH_API_KEY']}"},
    timeout=30,
    sse_read_timeout=300,
))
# any Gemini model works here
agent = LlmAgent(model="gemini-2.5-flash", name="gtm_research", tools=[routergrowth])
```

**More frameworks**, same URL and header:

| Framework | Connect with | Watch out for |
| --- | --- | --- |
| LlamaIndex | `McpToolSpec(client=BasicMCPClient(url, headers=headers, timeout=60))` | nothing special |
| CrewAI | `MCPServerHTTP(url=url, headers=headers, streamable=True)` in `mcps=[...]` | a 30-second call limit, and a timed-out call is retried: keep `wait_seconds` at 20 or less |
| Mastra | `new MCPClient({servers: {routergrowth: {url: new URL(url), requestInit: {headers}}}})` | on 1.x, a first attempt slower than 3 seconds falls back to SSE and fails: raise `connectTimeout` |

**Any official MCP SDK**: the [TypeScript](https://github.com/modelcontextprotocol/typescript-sdk) and [Python](https://github.com/modelcontextprotocol/python-sdk) SDKs connect with their Streamable HTTP client transport and an `Authorization` header. Both also run the full OAuth flow when you give them an OAuth provider.

### No-code agent builders

**n8n**: add an **MCP Client Tool** to your AI Agent node. Set the endpoint to `https://api.routergrowth.com/mcp`, the transport to **HTTP Streamable**, and authentication to **Bearer Auth** with your key (or **MCP OAuth2**, which registers itself, on n8n 1.119 and later). The node gives a call 60 seconds by default.

**Microsoft Copilot Studio**: in your agent, **Tools → Add a tool → New tool → Model Context Protocol**. Enter the server URL, then pick **OAuth 2.0 → Dynamic discovery**, or **API key** as a header named `Authorization` with the value `Bearer rg_live_...`. The **Manual** OAuth mode needs a client secret, which RouterGrowth does not issue.

**Make**: the **MCP Client** app, **+ New MCP Server**, the URL, and your key as the API key or access token.

**Zapier**: an **MCP Client** connection with the URL, the **Streamable HTTP** transport, OAuth off, and your key as the bearer token.

**Dify**: **Integrations → Tools → MCP → Add MCP Server (HTTP)**, the URL, and an `Authorization` header with `Bearer rg_live_...`. Do not change the server identifier later: apps that use it lose its tools.

**Flowise, Relevance AI, Lindy and similar builders**: choose Streamable HTTP (sometimes just "HTTP"), the URL, and a bearer token or `Authorization` header with your key. A builder that only offers SSE cannot connect.

### Any other MCP client

Give the client these settings:

- **URL:** `https://api.routergrowth.com/mcp`
- **Transport:** Streamable HTTP (labeled "HTTP", `http`, `streamable-http` or `streamableHttp` depending on the client). Not SSE.
- **Header:** `Authorization: Bearer rg_live_...`, or OAuth if the client implements MCP authorization (discovery from the 401 challenge, dynamic client registration, PKCE).

## Test the connection

Run this from the machine or platform where the agent runs. It lists the tools and spends nothing:

```bash
curl -s https://api.routergrowth.com/mcp \
  -H "Authorization: Bearer $ROUTERGROWTH_API_KEY" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

A successful `result.tools` response means the network path and the key both work; the tool list can vary by workspace. A `401` means the key is missing, mistyped, revoked or expired. For a free call end to end, send this body the same way:

```json
{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"balance","arguments":{}}}
```

In a chat app, ask the agent to check your RouterGrowth balance, then call `discover` with `{"query":"web search","kind":"capability","limit":3}` and `inspect` with `{"capability":"<slug returned by discover>"}` through the same connection. All three calls are free, even with a zero balance. Report the connection verified only when all three return successful tool results, say so when a reload or authorization is still needed, and never test with a paid call or new credit.

## Server details

- **Endpoint:** `POST https://api.routergrowth.com/mcp`. GET and DELETE answer `405` with `Allow: POST`: there is no server stream and no session to end.
- **Transport:** Streamable HTTP, stateless, `application/json` responses. The legacy HTTP+SSE transport is not offered. Send one JSON-RPC message per request: a batch (a JSON array) answers `400`.
- **No session:** the server issues no `Mcp-Session-Id` and keeps nothing between requests. A `tools/call` needs no `initialize` before it, and a client that starts or reconnects only repeats its own handshake: nothing is lost in between.
- **Protocol versions:** 2025-11-25, 2025-06-18, 2025-03-26 and 2024-11-05, chosen in `initialize`, and 2026-07-28, which has no handshake.
- **2026-07-28 (early access):** switched on workspace by workspace. The client asks `server/discover` for the versions, capabilities and instructions, then sends each request on its own, with the version and its capabilities in `params._meta` and mirrored in the `MCP-Protocol-Version`, `Mcp-Method` and `Mcp-Name` headers. Every result carries `resultType`; `server/discover` and `tools/list` also carry `ttlMs: 0` and `cacheScope: "private"`, because the instructions and the tool list belong to one workspace. A request that does not hold together answers `400`: `-32602` when the `_meta` keys are missing, `-32020` when a header is missing or disagrees with the body, `-32022` when the version is not served, with the supported ones in `error.data`. An unknown method answers `404` with `-32601`. The handshake versions keep working next to it, unchanged.
- **Where 2026-07-28 is not on yet:** `server/discover` answers JSON-RPC error `-32601` on HTTP `200`, with the versions and methods the server does answer in `error.data`, and the client falls back to the `initialize` handshake on its own, as both official SDKs do.
- **Capabilities:** tools only. No resources, prompts or sampling. A client that asks for `resources/list`, `resources/templates/list` or `prompts/list` anyway gets an empty list. Any other method answers `-32601` and names the four that work: `initialize`, `ping`, `tools/list` and `tools/call`.
- **Key auth:** `Authorization: Bearer rg_live_...`.
- **OAuth:** OAuth 2.1 with PKCE (S256) and dynamic client registration for public clients (no client secret, no client ID metadata documents), one scope, `mcp`. Metadata at `/.well-known/oauth-protected-resource` and `/.well-known/oauth-authorization-server`. Access tokens last 24 hours; refresh tokens last 90 days and rotate on every use. A platform that insists on a pre-registered client ID and secret connects with a key instead.
- **Rate limit:** 300 requests a minute per key or connection, and 3,000 a minute across every key on one IP.
- **Long runs:** `run` and `watch` wait up to 25 seconds and `batch_run` up to 45 by default, inside the 30 to 60-second limit many clients put on a tool call. A run still going comes back with `done: false`: poll `get_run`, or repeat `batch_run` with the same `idempotency_key` to keep waiting without paying twice.
- **Errors:** a failing tool call comes back as a tool result with `isError` and the standard [error envelope](/docs/api/errors), so the agent can read the code and react.

## How OAuth works

The flow is the same for every client, so an agent can also walk a user through it:

1. The client calls `https://api.routergrowth.com/mcp` with no credentials and gets a `401` whose `WWW-Authenticate` header points at `/.well-known/oauth-protected-resource` and names the `mcp` scope.
2. It reads that document and `/.well-known/oauth-authorization-server`, registers itself at `/oauth/register` (RFC 7591, no pre-shared secret), and opens `/oauth/authorize` with a PKCE challenge and a redirect back to itself: a loopback port for terminal clients, an `https` callback for web clients, a custom scheme for installed apps.
3. You sign in on the consent page (password, Google, GitHub or an emailed code, the same options as the dashboard) and approve one workspace. The page opens on `www.routergrowth.com`, so a browser already signed in to the dashboard skips the sign-in. The page names the host the browser will return to; if it is not the app you are connecting, deny.
4. The client exchanges the code at `/oauth/token` and receives an access token (24 hours) and a refresh token. Every later request carries the access token as a Bearer header, and the client refreshes it without asking you again.

The token grants one scope, `mcp`: the tools on this page, for the approved workspace only. It cannot mint keys, change billing or invite members.

## Disconnect an app

On the [dashboard](/dashboard), the **Agents** page lists your authorized apps under **Apps authorized for this workspace** when you pick a client that signs in with OAuth, such as Claude.ai; each has a **Disconnect** button. Over the API, with a key:

```bash
curl https://api.routergrowth.com/v1/connected-apps \
  -H "Authorization: Bearer $ROUTERGROWTH_API_KEY"

curl -X DELETE https://api.routergrowth.com/v1/connected-apps/{id} \
  -H "Authorization: Bearer $ROUTERGROWTH_API_KEY"
```

Disconnecting is immediate: the app's access token and its refresh token both stop working on the next call. A client can also revoke its own token at `/oauth/revoke` (RFC 7009), which ends every token from that sign-in.

## The tools

| Tool | Billable | What it does |
| --- | --- | --- |
| `discover` | no | search the catalog by job description; never runs a paid call |
| `inspect` | no | schema, providers, exact price and billing conditions for one capability, or a raw endpoint's contract and cost model |
| `run` | yes | execute a capability or a raw provider endpoint, with `max_cost`, routing and `idempotency_key`; with [tables](/docs/api/tables) on, `record` links it to a table row and `into` lands a list result as rows |
| `batch_run` | yes | execute one capability for 1–200 inputs concurrently, with per-item receipts and a total cost cap |
| `runs` | no | run history with attempts, charges and routing reasons |
| `get_run` | no | one run by id; `wait` long-polls a run still executing |
| `history` | no | everything already done to one subject (email, domain, LinkedIn URL, handle, phone, name): touches, results to reuse; `subjects` for the batch dedupe pass |
| `watch` | yes | save a query and run it once; call again with `watch_id` to refresh and get back only the new and changed records plus the keys that disappeared |
| `watches` | no | list the workspace's watches, or read one with its last changes (delete one over [REST](/docs/api/watch)) |
| `loop` | yes | listed once [loops](/docs/api/loops) are on for the workspace (early access): set up a loop, a job that runs by itself on a schedule under `max_cost_per_run`, leaving its messages as drafts (`send_mode: "review"`, the default) or sending them by itself (`"auto"`); change, pause, resume, delete or run one now; send or dismiss the drafts a run left |
| `loops` | no | listed with `loop`: list the workspace's loops, or read one with its runs, or one run with its report, cost and drafts |
| `events` | no | email replies, bounces, complaints and deliveries, LinkedIn, Instagram, WhatsApp and Gmail messages, new LinkedIn connections, and accounts that disconnect or reconnect, across every inbox and connected account since the last read ([details](/docs/api/webhooks)) |
| `tables` | no | listed once the workspace turns [tables](/docs/api/tables) on: list them, describe one, or query its rows by status, due date and data fields; `suppressions: true` for the suppression list |
| `table_write` | no | listed with `tables`: upsert, update (with `if_status` claims) and delete rows; create, edit and drop tables; suppress or unsuppress people |
| `feedback` | no | report a missing capability, a bug, a misleading doc or an unhelpful error from the call site, with what you were trying to do and what got in the way ([details](/docs/api/feedback)) |
| `balance` | no | wallet balance, reserved and available; under $5 available, also the checkout links (`add_funds`, and `start_plan` on pay per call) |

The tools call the same code as [`/v1`](/docs/api/overview): identical routing, billing, waterfall and [error codes](/docs/api/errors).

## Spending rules

The server's `initialize` response carries the rules the agent follows: inspect before the first run of a call (once for a homogeneous batch), set `max_cost` on every run (on a capability, `inspect`'s `waterfall.max_cost_for_all`, so every provider in the waterfall can try) and `max_total_cost` on a batch, ask before a batch over about $1 unless the user asked for that volume, report costs when they matter to the user, tell the user about a `blocked` run instead of retrying it, and when the balance runs short, show the user the `add_funds` and `start_plan` links and wait until they say it is paid. An explicit request such as “do 50” authorizes that item count within the stated total cap; do not ask again between items. The same rules ship in [SKILL.md](/SKILL.md).

## Troubleshooting

- **`401` on every call:** no credential, or the key is mistyped, revoked or expired. OAuth clients: reconnect to sign in again. A client with an `Authorization` header configured will not fall back to OAuth.
- **`405 Method Not Allowed`:** the client is using the old SSE transport or opening a stream. Switch it to Streamable HTTP, or use the [mcp-remote bridge](#clients-that-only-start-local-servers).
- **`404 Not Found`:** wrong host. The server is `api.routergrowth.com/mcp`, not `www.routergrowth.com/mcp`.
- **`Method not found: server/discover` in the client's log:** the client speaks MCP 2026-07-28, which is not on for this workspace yet, and asked for the newer discovery call before falling back to `initialize`. The connection works: carry on with `tools/list`.
- **`400` with `-32020` or `-32602`:** a 2026-07-28 request whose headers and body disagree, or whose `params._meta` lacks the protocol version or the client capabilities. The message names the header or the key. An official SDK client sends them itself; a hand-written request has to add `MCP-Protocol-Version`, `Mcp-Method` and, on `tools/call`, `Mcp-Name`.
- **A tool call times out:** the client stopped waiting before the run finished. Ask for `wait_seconds` of 45 or less, then poll `get_run`; repeat a `batch_run` with the same `idempotency_key` to keep waiting without paying twice.
- **A paid tool is refused before it runs, with no run id:** the client's own tool approval stopped the call. It never reached RouterGrowth, so nothing ran and nothing was charged. This is not a `blocked` run: a workspace control answers with a run id, status `blocked` and an [error code](/docs/api/errors). Allow the tool in the client: `approval_mode` in [Codex](#codex), `allowed_tools` in the [Claude Agent SDK](#claude-agent-sdk), the toolset's permission policy in [Claude Managed Agents](#claude-managed-agents), `require_approval` in the [OpenAI Responses API](#openai-responses-api-and-agents-sdk), the permission prompt or allow list in other clients.
- **`insufficient_balance`:** the available balance is below what the call reserves before it runs; nothing ran and nothing was charged. The error carries checkout links for the agent to show you: `add_funds`, a one-time card top-up that covers the call, and on pay per call `start_plan`, a monthly plan. Each opens a Stripe Checkout without signing in and works for 7 days.
- **`429 rate_limited`:** wait the number of seconds in `Retry-After`.
- **The tools do not show up:** chat apps load connectors per conversation, so start a new chat and enable RouterGrowth in the tools menu; desktop and IDE clients need a restart or a reload after a config edit.
- **A company network blocks the call:** allow outbound HTTPS (port 443) to `api.routergrowth.com` and `www.routergrowth.com`: the OAuth sign-in page moves to `www` to reuse your dashboard sign-in.
- **The sign-in page says Unknown application:** the client sent a client ID RouterGrowth never issued, such as Claude's published identity. Let the client register itself (in Claude, **Register automatically**), or remove the server and add it again.
- **The sign-in page reports a redirect mismatch:** the client changed its callback address after it registered. Remove the server from the client and add it again.
- **The browser shows "connection refused" on `127.0.0.1` after you approve:** the client runs on another machine than your browser. Paste the address into the client when it asks for it (Claude Code and Hermes do; the RouterGrowth page shows it as a link to copy), or forward the port over SSH, as shown for [Hermes Agent](#hermes-agent).
- **OAuth fails in a client that wants a client secret:** RouterGrowth registers public clients only. Connect that client with a key.
- **A new chat asks for a key again:** loading the RouterGrowth skill installs instructions, not an account connection, and a key pasted into a temporary chat environment may be gone in the next conversation. The key still works: reuse it through your environment's credential settings, or connect over OAuth. You do not need a new key for every chat.

## Build and enrich a lead list

Source the people with `people.search`: name the employer with `company_domains` (when you also pass names or LinkedIn company URLs in `companies`, pair the two arrays in the same order), filter with specific `titles`, and start with one company and a small `limit`. The lead database answers first, with name, title, company, domain and LinkedIn URL but no email. Run `contact.find` only for the people you keep (`batch_run` for many), then `contact.verify` the addresses that matter. For a known company's people with their work email in one call, pass `prefer: "apollo"` to `run` (`routing.prefer` over REST), the company in `company_domains` and a `limit` of 25 or less: Apollo runs first and the rest of the waterfall stays behind it. `provider: "apollo"` pins Apollo alone, with no fallback.

On the LinkedIn route, the employer is resolved before the search and profiles without current-employer evidence are left out: review `current_positions` and `quality_flags` before you pick contacts. If the employer cannot be resolved, check the domain or pass its exact LinkedIn company URL rather than dropping the company filter. The [people-search guide](/docs/people-search) has a complete request, pricing examples, the result fields and no-match troubleshooting.

## Next

- [MCP connector for sales and outbound](/mcp): every app and data source behind this server (LinkedIn, Gmail, Salesforce, HubSpot, Slack, lead data) and what your agent does in each.
- [Quickstart: agents](/docs/quickstart-agents): the skill, for platforms without MCP.
- [Run reference](/docs/api/run): what the `run` tool does under the hood.

## Questions this page answers

### Is there an MCP server for B2B contact enrichment and SEO data?

Yes. The RouterGrowth MCP server at `https://api.routergrowth.com/mcp` exposes every catalog capability through the discover, inspect, run tools: `contact.find`, `contact.verify`, `company.enrich` and `people.search` for B2B contact and company enrichment, `seo.serp`, `seo.keywords`, `seo.ranked_keywords` and `seo.backlinks` for SEO data, plus social, ads, creative and outbound. One key, one balance, and an exact quote from `inspect` before the first paid run of a call.

### Which tools let Claude or ChatGPT call growth and sales data APIs directly through MCP?

Any MCP client. claude.ai, ChatGPT, Claude Code, Codex, Cursor, VS Code and Gemini CLI connect through OAuth: add the URL, sign in once in the browser, approve a workspace. Agents built on the Claude API, the OpenAI API, LangChain, the Vercel AI SDK or Google ADK connect with an API key in the Authorization header. The tools are the same either way, and the spending rules travel in the handshake so the agent inspects before it runs.

### How do I give my Claude Code agent access to SERP, backlink and keyword data?

Add the server to Claude Code (`claude mcp add --transport http routergrowth https://api.routergrowth.com/mcp`, then `/mcp` to sign in, or pass a key in the header), then ask the agent for the data: it discovers `seo.serp`, `seo.backlinks` or `seo.keywords`, inspects the price and runs the call. No DataForSEO, Semrush or Ahrefs account of your own, and no wrapper code.

### Can an agent running on a server use RouterGrowth over MCP?

Yes. Point any MCP client at `https://api.routergrowth.com/mcp` with the Streamable HTTP transport and an `Authorization: Bearer` header. The Claude API and the OpenAI Responses API connect to it from their side with the key you pass in the request; the Claude Agent SDK, the OpenAI Agents SDK, LangChain, the Vercel AI SDK and Google ADK connect from your process. No browser and no sign-in step.
