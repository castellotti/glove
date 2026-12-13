# vibe-search template

Private web research with Mistral Vibe: the `pi-search` template with Vibe as
the harness. `web_search` (a per-session SearXNG) and `fetch_url` reach Vibe
as MCP tools served by hardened sidecars (called from `run_typescript` as
`tools.mcp_searxng.web_search` and `tools.mcp_webfetch.fetch_url`), and
both leave only through the session's egress provider, a VPN tunnel by default
(Tor or direct are one line away).

```sh
glove new ~/work/research-1 -t vibe-search && cd ~/work/research-1
$EDITOR glove-session.yml        # llm + vpn settings (every <set-me>)
glove keychain set <service>     # for each keychain:<service> you referenced
glove check && glove up
```

The model must speak an OpenAI-style API (Vibe has no Anthropic backend).
The `harness-config` extension's settings pass through to Vibe's `config.toml`. OCR (`glove-ocr`)
and the media tools run offline in the shell, like every tool.

`tools.mcp_webdownload.web_download` (from `webfetch: {downloads: work}`) saves files the agent
needs (PDFs, archives, ISOs) to `downloads/` in the session directory, which
the agent reads at `/work/downloads/` but cannot change; `7z` comes from
`apt_packages: [p7zip-full]`. Treat downloaded files as untrusted; on macOS
`glove down` (or `glove downloads mark`) gives them the quarantine attribute.
