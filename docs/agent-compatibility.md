# Coding agents × LLM profiles

Which coding agent works with which LLM profile type, and how each one is
wired. Every combination in the table below works; rows describe _how_, not
_whether_.

## Profile types

- **API-key profiles** — Enterprise Gateway, OpenAI-compatible (e.g. NVIDIA NIM,
  OpenAI), Anthropic, Gemini, Local. Configured in Settings > LLM with a base
  URL and an API key (plus an optional custom key header / user field).
- **Subscription profiles** — ChatGPT or GitHub Copilot sign-in
  (`web/llm/subscriptions/`). These have **no API key**; they authenticate with
  the user's own OAuth session and call the vendor directly.

## Matrix

| Agent                                      | API-key profile                                                      | Subscription profile                               |
| ------------------------------------------ | -------------------------------------------------------------------- | -------------------------------------------------- |
| Claude Code                                | direct (Anthropic-format provider) or local bridge                   | local bridge                                       |
| Codex                                      | its own config; gateway-routed when its config points at the gateway | its own config (native ChatGPT sign-in)            |
| OpenCode                                   | injected gateway providers (`OPENCODE_CONFIG_CONTENT`)               | unmanaged — sign in with `/connect` inside the tab |
| Crush                                      | injected crushrc (`CRUSH_GLOBAL_CONFIG`)                             | unmanaged — sign in with `crush login`             |
| Pi                                         | pi extension registering the gateway                                 | unmanaged — sign in with `/login`                  |
| Catalog agents (copilot, gemini, goose, …) | own config                                                           | own config                                         |

"Unmanaged" means Gator starts the agent with no injected LLM config: the agent
uses its own credentials and update flow, exactly as it would outside Gator.
The **+** menu marks these rows with an "Unmanaged" badge whose tooltip names
the sign-in step, and disables agents that genuinely cannot start with the
active profile, with the reason.

## The local Anthropic bridge (`/agent-llm`)

Claude Code only speaks Anthropic wire format (`POST /v1/messages`). When the
active profile does not natively accept it, Gator points Claude Code at a
localhost endpoint it serves itself:

- `ANTHROPIC_BASE_URL=http://127.0.0.1:<port>/agent-llm`
- `ANTHROPIC_API_KEY=<per-process bridge token>` — the agent never sees the
  profile's real credentials; requests are translated to the provider layer
  (`llm.registry.get_provider().stream_turn`) and streamed back as Anthropic SSE.

Providers that already speak Claude format (an `anthropic_url`, or a provider
that passed the one-token Claude-format probe) keep the previous direct
wiring with no translation hop.

## History notes

- A profile without a custom `api_key_header` gets no `headers`/`--extra-header`
  entry in the opencode/crush config — an empty header name crashes Bun
  ("Invalid header name") and breaks the crushrc shell continuation.
- Future end-state (not built): a single bidirectional bridge that every agent
  uses for every profile type, sharing Gator's sign-in with all of them.
  Revisit if per-agent wiring grows new special cases.
