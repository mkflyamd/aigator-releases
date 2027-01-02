# AI Gator — Development Guidelines

## LLM Gateway

All LLM calls must go through `llm.gateway` — never construct headers or URLs inline.
Configure your gateway in `config.json` (see `docs/gateway-setup.md`).
Subscription plans (`web/llm/subscriptions/`) are the exception: they call the ChatGPT and GitHub Copilot vendors directly with the user's own sign-in.

### How to add a new LLM call site

```python
# For browser-use ChatAnthropic:
from llm.gateway import create_gateway_chat_anthropic
llm = create_gateway_chat_anthropic(model, api_key, base_url)

# For raw Anthropic SDK client:
from llm.gateway import gateway_headers, get_gateway_url
client = anthropic.Anthropic(
    api_key=api_key,
    base_url=get_gateway_url(),
    default_headers=gateway_headers(api_key),
)
```

## Git Commits

Do not add `Co-Authored-By` lines in commit messages.

## Naming

This project is called **AI Gator** — never refer to it as a POC.

## Fake Credentials

Use `aigator-fake-api-key` as the only fake credential in tests, examples, fixtures, and documentation. Do not invent alternate fake API keys, tokens, passwords, or secrets.

## New API Routes

Every new POST/PUT/PATCH/DELETE route must use `dependencies=[Depends(verify_csrf)]` from `web/security.py`. `tests/test_csrf_route_inventory.py` fails CI otherwise; do not add routes to `tests/csrf_route_baseline.txt`.

## Human-in-the-Loop

Email, Teams, and Slack messages must NEVER auto-send. Always draft-only and require explicit human approval before sending.

Exception: a Teams or Slack message may auto-send only when the recipient is verified as the user's own private self-chat or DM; messages to other people, channels, group chats and email stay draft-only with explicit human approval.
