# Setup: Pi against a remote LLM, with a host browser

A complete, reproducible setup for the **Pi** harness that:

- talks to a **remote OpenAI-compatible LLM** (e.g. llama.cpp on another machine),
- sees **only its own working directory**,
- reaches the web solely through a **dedicated headed Playwright browser** on the
  host that you can watch.

Start a session from **[`docs/examples/pi-remote-llm.glove-session.yml`](examples/pi-remote-llm.glove-session.yml)**;
this doc explains the pieces.

```sh
glove new ~/work/remote-1 -t <glove-repo>/docs/examples/pi-remote-llm.glove-session.yml
cd ~/work/remote-1
$EDITOR glove-session.yml      # remote host, model, key reference
glove check                    # schema, secrets exist, doctor + the extensions' checks
glove plan                     # preview
glove up                       # launch
```

## The LLM (`llm` extension)

The harness container is attached only to an `internal: true` bridge: no route
off the host, no LAN, no mDNS. It reaches its model through **one forwarder**,
`glove-<session>-llm`, which the `llm` extension renders from `location:`:

- **`lan`**: the server is directly reachable on your network. Set
  `endpoint: <host>:<port>`; the forwarder dials exactly that address (over a
  session network the harness never joins).
- **`host`** with an SSH tunnel: when the server is only reachable over SSH,
  open the tunnel before `glove up` with
  `ssh -fN -L 127.0.0.1:8899:127.0.0.1:8080 <remote>`, and the model is then at
  `location: host, endpoint: 127.0.0.1:8899`. glove starts no host processes
  for a session (only `playwright`'s host mode runs the host's Chrome).

`model: auto` takes the single model the server lists at `/v1/models`, and
`capabilities: auto` asks the server for vision and context size (llama.cpp:
`/props`). Both run at launch from a throwaway container on the harness network,
never from the host. glove then renders Pi's `models.json`: vision →
`input: ["text","image"]`, plus `contextWindow` and `maxTokens`. Set them
explicitly with `capabilities: {vision: true, context_window: 131072}` when the
server can't be probed.

- Raise the default reasoning effort with
  the llm extension's `harness: {defaultThinkingLevel: …}` (`off|low|medium|xhigh`).
- Override any generated model field via `harness: {model: {…}}`.
- A model that refuses tools with a reasoning effort on chat/completions
  (gpt-6-luna) needs the Responses API: `provider: openai-responses-compatible`,
  see [the llm README](../extensions/llm/README.md#responses-api-servers-openai-responses-compatible).
- **Sampling** (`temperature`, `top_p`, …) is **not** sent by Pi; pin it
  **server-side** (e.g. llama.cpp flags).

## API key handling

`extensions.llm.api_key` must be a reference: `keychain:<service>` or
`env:<VAR>`. A literal key is refused. glove resolves it in memory at launch
and hands it only to the `llm` extension's `llm-auth` sidecar, which adds it to
Pi's model requests. Pi never holds it: `GLOVE_LLM_API_KEY` (which `models.json`
refers to as `"$GLOVE_LLM_API_KEY"`) holds the placeholder `glove-injected`, so
neither Pi nor a shell command can read the key. Store the key once with
`security add-generic-password -U -a "$USER" -s <service> -w` (it prompts; the
key never appears in argv).

## Docker Desktop (macOS/Windows)

Supported out of the box. The `/home/agent` bind mount is a virtiofs/gRPC-FUSE
share that can't host a Unix-domain socket, so glove backs the nono enforcer's
state roots with tmpfs.

## Browser (`playwright` extension, `mode: host`)

The harness can't open a browser itself (it's offline). Host mode runs a
**Playwright MCP server on the host** (`playwright-core@1.63.0 mcp`, pinned),
attached over CDP to a **headed Chrome you can watch**, and bridges the harness
to it through one forwarder:

```
 harness container ──internal net──▶ glove-<session>-browser (forwarder)
   Pi's MCP (mcp.json: playwright)          │
                                            ▼
                                    host 127.0.0.1:<mcp port>  (Playwright MCP)
                                           │ CDP 127.0.0.1:<cdp port>
                                           ▼
                                    headed Chrome on your desktop (you watch)
```

- **Which Chrome.** glove uses a system Google Chrome/Chromium if installed,
  else Playwright's **Chrome for Testing** (`npx playwright install chromium`,
  once). `glove check` reports which it found.
- **Per session.** The Chrome profile and MCP output live in the session's
  extension state, never in your repo and never shared between sessions. So
  are the two loopback ports: free ones picked at the first launch and kept
  (`port`/`cdp_port` pin them). Chrome stops on `glove down` unless
  `keep_browser: true`.
- **Pinned to the forwarder.** `--allowed-hosts` accepts only requests arriving
  through `glove-<session>-browser`. Shell commands can't reach it (ring 1 blocks
  their network).
- **Tools.** Pi offers only the `tools:` setting's list (as
  `mcp__playwright__browser_*`; its enforcer extension refuses any other), and
  never `browser_run_code_unsafe` in host mode (it runs arbitrary code in the
  MCP process, on your Mac). Vibe and Claude Code hide or deny every other tool
  too, but that is a client filter, not a boundary, so glove refuses them in
  host mode unless you set `i_accept_host_rce: true`.
- **No anonymity.** The browser uses your Mac's network directly, so host mode
  is refused with a `vpn` or `tor` egress. For a browser that goes through the
  egress (and that you can still watch), use `mode: novnc`: see
  [extensions/playwright/README.md](../extensions/playwright/README.md).

`browser_take_screenshot` returns the image to the agent inline.

## Security recap

The container is internal-only; the LLM and browser forwarders are the only
routable endpoints. The browser endpoint is in the **harness** ring-1 policy but
not the **tool** policy, so `browser_*` tools can use it while shell commands
have no network at all. See **[SECURITY.md](SECURITY.md)** for the full model.
