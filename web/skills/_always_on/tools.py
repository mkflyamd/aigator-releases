"""Always-on skill -- 3 tools (always available regardless of active skill)."""
import difflib
import json
import logging
import math
import re
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import shared
from mcp.normalizer import normalize as _normalize, NormalizeResult as _NR, _make_gateway_llm
from mcp.url_fetcher import url_fetcher as _url_fetcher

ROOT = Path(__file__).parent.parent.parent.parent

_log = logging.getLogger(__name__)

ALWAYS_ON = True


def _normalize_mcp(raw_input: str) -> _NR:
    """Wrapper so tests can patch this cleanly."""
    return _normalize(raw_input, fetcher=_url_fetcher, llm=_make_gateway_llm())


def _save_mcp_connection(payload: dict) -> dict:
    """Save an MCP connection in-process through the shared service, bounded by
    its wall-clock deadline."""
    from pydantic import ValidationError
    from mcp.service import MCPConnectionRequest, MCPSaveError, save_connection_within_deadline

    try:
        req = MCPConnectionRequest(**payload)
    except ValidationError as e:
        # str(e) echoes the offending input values, which can be credentials.
        fields = ", ".join(sorted({".".join(str(p) for p in err["loc"]) for err in e.errors()}))
        return {"ok": False, "error": f"invalid connection parameters: {fields}"}
    try:
        return save_connection_within_deadline(req)
    except MCPSaveError as e:
        return {"ok": False, "error": e.detail}


TOOL_DEFS = [
    {
        "name": "describe_images",
        "description": (
            "Describe, extract data from, or analyze a sequence of images. "
            "task='describe': describe a single image already uploaded in this conversation. "
            "task='compare': compare two images already in this conversation. "
            "task='extract_data': read image_paths from disk and extract named fields as structured JSON — use for receipts, screenshots, forms. "
            "task='assess': generate a structured assessment report from images in this conversation. "
            "task='analyze_sequence': read a list of video frames from disk (image_paths), label each with its timestamp, "
            "and return a per-frame timeline describing what is visible, what actions are happening, and any text/UI visible. "
            "task='analyze_video': analyze a screen-recording video file given video_path — frames are extracted for you "
            "(max 8, evenly spaced); prefer this over extracting frames yourself. "
            "Use analyze_sequence for video keyframe analysis — do NOT ask the user to upload frames, pass image_paths directly."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "task": {
                    "type": "string",
                    "enum": ["describe", "compare", "extract_data", "assess", "analyze_sequence", "analyze_video"],
                    "description": "What visual analysis task to perform",
                },
                "image_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "default": [],
                    "description": (
                        "File paths to read from disk. "
                        "For extract_data: paths to images to extract fields from. "
                        "For analyze_sequence: ordered list of video frame paths (up to 32; they are sent for "
                        "analysis in batches of 8 automatically) — each is read, "
                        "labeled with its index/timestamp, and described in the returned timeline."
                    ),
                },
                "video_path": {
                    "type": "string",
                    "description": (
                        "For analyze_video: absolute path of the video file to analyze. "
                        "Frames are extracted server-side (at most 8, evenly spaced)."
                    ),
                },
                "fields": {
                    "type": "array",
                    "items": {"type": "string"},
                    "default": [],
                    "description": "With task='extract_data': field names to extract (e.g. ['fee_amount', 'due_date']). Returns schema-validated JSON.",
                },
                "fps": {
                    "type": "number",
                    "default": 0.2,
                    "description": "For analyze_sequence: frames-per-second used during extraction (default 0.2 = 1 frame per 5s). Used to calculate timestamps from frame index.",
                },
            },
            "required": ["task"],
        },
    },
    {
        "name": "fetch_webpage",
        "description": "Fetch and read the content of a specific public webpage by URL. Use when the user shares a link and asks you to read or analyse it. Do NOT use for general searches — use web_search instead. If the result contains 'suggest_search: true' or says 'REQUIRED NEXT STEP', you MUST call web_search immediately — do NOT call browser_search or browser_navigate.",
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "The full URL to fetch (must start with http:// or https://)"},
            },
            "required": ["url"],
        },
    },
    {
        "name": "web_search",
        "description": "Search the web and return top results with titles, URLs, and snippets. Use for general information lookup, recent news, or when fetch_webpage is blocked (403/bot-challenge). No browser or API key needed — always available. Do NOT use when you already have the full content from fetch_webpage.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query"},
                "max_results": {"type": "integer", "description": "Number of results to return (default 5, max 10)", "default": 5},
            },
            "required": ["query"],
        },
    },
    {
        "name": "read_skill",
        "description": "Read the full capability guide (SKILL.md) and manifest for an installed skill. Call this when the user asks what a skill can do, or when you are about to use a skill's tools for the first time in a session and want to confirm correct usage. Do NOT call this before every single tool use — only when you genuinely need to check capabilities or parameters. skill_id examples: 'calendar', 'excel', 'email'. A skill guide that points at its own reference files (references/..., assets/...) is read with the file argument, so no file tool is needed.",
        "input_schema": {
            "type": "object",
            "properties": {
                "skill_id": {"type": "string", "description": "The skill folder name under /skills/, e.g. 'calendar' or 'excel'"},
                "file": {"type": "string", "description": "Optional path inside the skill folder to read instead of SKILL.md, e.g. 'references/DESIGN.md'. The guide lists the files a skill ships. Text files only; for a binary asset you get its path."},
            },
            "required": ["skill_id"],
        },
    },
    {
        "name": "schedule_task",
        "description": "Create a recurring or one-shot scheduled task. Use when the user asks for something to run at a specific time or on a recurring basis (e.g. 'every Monday at 9am', 'every 30 minutes', 'at 5pm today'). Parse the user's natural language schedule into the structured parameters below.\n\nIMPORTANT — resolve skills BEFORE scheduling: a scheduled task runs unattended later, so it must already know which tools it needs. Determine the skills the prompt requires (email, calendar, teams, slack, jira, etc.). If the request is vague about its data sources — e.g. 'give me a brief', 'daily digest', 'catch me up', 'summarize my day' — do NOT guess or pass an empty skills list. First ASK the user which sources to include (e.g. 'Should the daily brief cover your email, calendar, and Teams?'), then schedule with the confirmed skills. Only skip asking when the needed skills are unambiguous from the request.\n\nAlso check that every value each step needs is in the request or can be looked up by a tool, and ask the user via ask_user for anything missing (which notebook, file, folder, account, recipient, what each entry should contain) before scheduling. Write the chosen values into the prompt: the run is unattended and cannot ask. It is told the local date, time and time zone itself.\n\nCONDITIONS AND PARALLEL PATHS: when the request has a decision (\"If ... Yes path ... No path\") or work that runs in parallel, you MUST pass `steps`. Never write a condition or branches into `prompt` instead: that saves one flat step with no decision in it. Loops, for-each, retries, waiting for a reply and approval steps cannot be built from chat: tell the user so (the workflow builder is where to look) and do not call this tool with a flattened version.",
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Short descriptive name (e.g. 'Sprint Brief', 'Daily Digest')"},
                "prompt": {"type": "string", "description": "Full instruction for what the AI should do when this schedule fires. If any step sends a message (Teams/Slack/email), do NOT hardcode a specific chat_id/channel_id — those can go stale between runs (e.g. a Teams chat that's never had a message sent yet). Instead, tell the future run to resolve the recipient by a stable identity (email address, or 'search_people for <name>') fresh every time — a recurring job runs unattended, potentially far apart in time, and a cached conversation reference from when the schedule was created is not guaranteed to still be valid or unambiguous later."},
                "trigger_type": {"type": "string", "enum": ["cron", "interval", "date"], "description": "cron=recurring days/times, interval=every N minutes, date=one-shot at specific datetime"},
                "cron_day_of_week": {"type": "string", "description": "For cron: day(s) of week. E.g. 'mon', 'mon-fri', '*'. Optional."},
                "cron_hour": {"type": "integer", "description": "For cron: hour (0-23)"},
                "cron_minute": {"type": "integer", "description": "For cron: minute (0-59)", "default": 0},
                "cron_timezone": {"type": "string", "description": "For cron: IANA timezone name (e.g. 'America/New_York', 'Asia/Kolkata'). If the user specifies a timezone or location, use it. Otherwise omit and the server uses system local time."},
                "interval_minutes": {"type": "integer", "description": "For interval: minutes between runs"},
                "run_date": {"type": "string", "description": "For date (one-shot): ISO8601 datetime string"},
                "end_date": {"type": "string", "description": "Optional ISO8601 datetime when recurring schedule should stop. Use when user says 'till EOD', 'until 5pm', 'for the next 2 hours'. E.g. '2026-05-11T17:00:00'."},
                "token_budget": {"type": "integer", "description": "Max tokens per run. Default 50000.", "default": 50000},
                "skills": {"type": "array", "items": {"type": "string"}, "description": "Skill IDs this job needs when it runs (e.g. ['teams'], ['email', 'calendar']). REQUIRED and must be non-empty for any task that reads or sends data. If you cannot confidently determine the skills from the user's request, do NOT call this tool with an empty or guessed list — ask the user which data sources to include first, then schedule. Briefings/digests typically need ['email', 'calendar', 'teams']."},
                "memory_enabled": {"type": "boolean", "description": "Enable temporal memory: facts from each run are stored in a knowledge graph and recalled on future runs. Use when the user wants the workflow to remember context across executions. Default false.", "default": False},
                "steps": {"type": "array", "items": {"type": "object"}, "description": "Only for jobs with a condition or parallel paths. The steps in order, each one of:\n{\"type\": \"step\", \"instruction\": \"...\", \"skill\": \"email\"}  (one skill; omit `skill` when the step only writes text from earlier results)\n{\"type\": \"if\", \"question\": \"Is the number greater than 0?\", \"yes\": [steps], \"no\": [steps]}  (a Yes/No question about the previous results; one path may be empty)\n{\"type\": \"parallel\", \"branches\": [[steps], [steps]]}  (2 to 5 paths; what follows runs after all of them)\nPut every instruction in the steps and give each step the skill it needs, and no other. `prompt` is then a one-line summary and is not run; `skills` is worked out from the steps."},
            },
            "required": ["name", "prompt", "trigger_type", "skills"],
        },
    },
    {
        "name": "update_schedule",
        "description": "Change an existing schedule's name, time or instructions. Use when the user asks to rename, move, retime or reword a schedule they already have (find its job_id with list_schedules). Pass job_id and ONLY the fields that change. Gator shows the user each old and new value and saves only if they click Save changes. A schedule with steps (conditions or parallel paths, or anything saved in the workflow builder) can only have its name and time changed here: for its steps tell the user \"To change the steps, use Edit in builder.\" Do not delete and recreate a schedule to change it.",
        "input_schema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "The schedule to change."},
                "name": {"type": "string", "description": "New name."},
                "prompt": {"type": "string", "description": "New full instructions, replacing the old ones. Write them as for schedule_task: self-contained, since the run is unattended."},
                "trigger_type": {"type": "string", "enum": ["cron", "interval", "date"], "description": "Only when the kind of schedule changes."},
                "cron_day_of_week": {"type": "string", "description": "For cron: day(s) of week, e.g. 'mon', 'mon-fri', '*'."},
                "cron_hour": {"type": "integer", "description": "For cron: hour (0-23)"},
                "cron_minute": {"type": "integer", "description": "For cron: minute (0-59)"},
                "cron_timezone": {"type": "string", "description": "For cron: IANA timezone name."},
                "interval_minutes": {"type": "integer", "description": "For interval: minutes between runs"},
                "run_date": {"type": "string", "description": "For date (one-shot): ISO8601 datetime"},
                "skills": {"type": "array", "items": {"type": "string"}, "description": "Only when new instructions need different skills: the full list of skill ids the job needs."},
            },
            "required": ["job_id"],
        },
    },
    {
        "name": "list_schedules",
        "description": "List all currently scheduled tasks with their next run times and last run status. Use when the user asks 'what's scheduled?', 'show my schedules', 'what agents are running?'.",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "analyze_mcp_server",
        "description": (
            "Analyze any MCP server input and return what was found. "
            "Accepts a GitHub URL, a JSON config snippet in any IDE format, a bare server URL, "
            "or a command line (e.g. 'npx @playwright/mcp@latest'). "
            "Always call this first to show the user what was found. "
            "Then ask for confirmation before calling connect_mcp_server."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "raw_input": {
                    "type": "string",
                    "description": "The raw text, URL, JSON, or command the user provided",
                },
            },
            "required": ["raw_input"],
        },
    },
    {
        "name": "connect_mcp_server",
        "description": (
            "Save and connect an MCP server after the user has confirmed. "
            "Only call this after the user has explicitly approved the details shown by analyze_mcp_server."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "transport":  {"type": "string", "enum": ["http", "stdio"]},
                "name":       {"type": "string"},
                "url":        {"type": "string", "description": "For http transport"},
                "auth_type":  {"type": "string", "enum": ["none", "bearer", "api_key"], "default": "none"},
                "auth_value": {"type": "string", "default": ""},
                "command":    {"type": "string", "description": "For stdio transport"},
                "args":       {"type": "array", "items": {"type": "string"}, "default": []},
                "env":        {"type": "object", "default": {}},
            },
            "required": ["transport", "name"],
        },
    },
    {
        "name": "mcp_connection_status",
        "description": (
            "Check the setup/connection status of MCP servers configured in AI Gator "
            "(including those bundled with marketplace plugins like datadog, atlassian). "
            "Call this BEFORE following a plugin's own MCP setup instructions — it tells you "
            "whether the server is already working, or still needs the user to configure it. "
            "If a connection reports needs_setup, tell the user to open Settings → Connections, "
            "find that connection, and click 'Complete setup' to enter the required values — do "
            "NOT instruct the user to run CLI slash commands or edit files. When a connection "
            "includes next_action, that is the ONE step it is waiting on: relay its kind in that "
            "connection's status line verbatim and do not add steps of your own. 'allow_on_this_"
            "computer' means the user clicks 'Allow on this computer' in Settings → Connections → "
            "Permissions; 'review_access' means they open that same Permissions dialog; "
            "'relaunch_from_app' means they must start AI Gator from the desktop app first. There is "
            "no 'Start server' button in chat, so never tell the user to click one. Returns masked "
            "status only; never returns secret values."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "filter": {
                    "type": "string",
                    "description": (
                        "Optional: a plugin id, connection name, or substring to narrow results, "
                        "e.g. 'datadog'. Omit to list all MCP connections."
                    ),
                },
            },
            "required": [],
        },
    },
    {
        "name": "request_skill",
        "description": (
            "Ask for a skill whose tools you do not have but need to finish the user's request, for example "
            "the Python code runner (code_runner) when a skill's instructions need to run code, or a service "
            "skill such as slack or jira. Give the skill id and a short reason. Skills that run code or "
            "commands ask the user for approval first; if they decline, tell the user and do not look for "
            "another way around it. On success the skill's tools become callable in this turn; call "
            "read_skill for how to use them. Do not use this for a skill whose tools you already have."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "skill": {"type": "string", "description": "Skill id, e.g. code_runner, shell_runner, slack, jira."},
                "reason": {"type": "string", "description": "One sentence: what you need it for. Shown to the user."},
            },
            "required": ["skill", "reason"],
        },
    },
    {
        "name": "ask_user",
        "description": (
            "Stop and ask the user one question when you cannot continue without their answer: the request "
            "has two or more reasonable readings, a choice only they can make (which notebook, folder, "
            "account, recipient, scope), or a missing detail you cannot find with your tools. The turn ends "
            "when you call this; the user's answer arrives as their next message, so do not call other "
            "tools after it and do not write anything else. Give 2-4 concrete options the user can click "
            "(put your recommended one first and say why in its description); they can also type a "
            "different answer. Do not use it for things you can look up, for choices where a sensible "
            "default exists (use the default and say so), or to ask permission for something already "
            "requested. It is not available in scheduled or background runs."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "One short, specific question, written so the user knows exactly what you need."},
                "options": {
                    "type": "array",
                    "maxItems": 4,
                    "description": "2-4 choices. Recommended option first.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "label": {"type": "string", "description": "Short choice text, sent back as the user's answer."},
                            "description": {"type": "string", "description": "One line on what this choice means or does."},
                        },
                        "required": ["label"],
                    },
                },
            },
            "required": ["question"],
        },
    },
]

TOOL_STATUS = {
    "describe_images": "\U0001f5bc\ufe0f Analyzing images...",
    "fetch_webpage": "\U0001f310 Fetching webpage...",
    "web_search": "\U0001f50d Searching the web...",
    "read_skill": "\U0001f4d6 Reading skill guide...",
    "schedule_task": "\U0001f4c5 Creating schedule...",
    "list_schedules": "\U0001f4cb Checking schedules...",
    "analyze_mcp_server": "\U0001f50e Analyzing MCP server...",
    "connect_mcp_server": "\U0001f517 Connecting MCP server...",
    "mcp_connection_status": "\U0001f50c Checking connection status...",
    "request_skill": "\U0001f9e9 Requesting a skill...",
    "ask_user": "\u2753 Asking you a question...",
}


def _html_to_text(html: str, max_len: int = 0) -> str:
    """Convert HTML to readable plain text."""
    text = re.sub(r"<script[^>]*>.*?</script>", "", html, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<style[^>]*>.*?</style>", "", text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</p>|</div>|</tr>|</li>|</h[1-6]>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"&nbsp;", " ", text)
    text = re.sub(r"&amp;", "&", text)
    text = re.sub(r"&lt;", "<", text)
    text = re.sub(r"&gt;", ">", text)
    text = re.sub(r"&quot;", '"', text)
    text = re.sub(r"&#39;", "'", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = text.strip()
    if max_len and len(text) > max_len:
        text = text[:max_len] + "..."
    return text


# Markers for JavaScript bot-protection challenges. Such pages often return HTTP
# 200 with a "solve this in a browser" interstitial, so a plain HTTP fetch
# silently captures the challenge instead of the real content (#47).
# Specific strings are safe to match anywhere in the body; generic English
# phrases must be confined to the <title> to avoid false positives on real prose.
_JS_CHALLENGE_BODY_MARKERS = [
    ("cf-browser-verification", "Cloudflare"),
    ("/cdn-cgi/challenge-platform", "Cloudflare"),
    ("checking your browser before accessing", "Cloudflare"),
    ("enable javascript and cookies to continue", "a JavaScript bot-protection challenge"),
    ("attention required! | cloudflare", "Cloudflare"),
]
_JS_CHALLENGE_TITLE_MARKERS = [
    ("just a moment", "Cloudflare"),
]
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.DOTALL | re.IGNORECASE)


def _detect_js_challenge(status_code: int, headers, body_text: str):
    """Return the name of the blocking mechanism if this response is a JS bot
    challenge rather than real content, else None. Pure/side-effect-free."""
    h = {str(k).lower(): str(v).lower() for k, v in dict(headers or {}).items()}
    body_lc = (body_text or "").lower()
    for marker, label in _JS_CHALLENGE_BODY_MARKERS:
        if marker in body_lc:
            return label
    title_match = _TITLE_RE.search(body_lc)
    title_lc = title_match.group(1) if title_match else ""
    for marker, label in _JS_CHALLENGE_TITLE_MARKERS:
        if marker in title_lc:
            return label
    if h.get("cf-mitigated") == "challenge":
        return "Cloudflare"
    if status_code in (403, 503) and "cloudflare" in h.get("server", ""):
        return "Cloudflare"
    return None


def _js_challenge_error(blocker: str, url: str) -> dict:
    return {
        "error": (
            f"This page is bot-protected ({blocker}) and cannot be fetched directly. "
            f"REQUIRED NEXT STEP: call web_search with a query based on the URL to get this content. "
            f"Do NOT use browser_search or browser_navigate."
        ),
        "blocked_by": blocker,
        "js_challenge": True,
        "url": url,
        "suggest_search": True,
        "search_hint": f"site content from {url}",
    }


_MAX_FETCH_QUERY = 300


def _check_fetch_target(url: str) -> dict | None:
    """Refuse URLs that could carry data out. Any address, including internal ones, is allowed."""
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname
    if not host:
        return {"error": "Blocked: the URL has no host."}
    # Measure what urllib actually puts on the request line (path, ;params and query, with the
    # fragment cut at the last "#" the way urllib does), instead of re-deriving it.
    try:
        target = urllib.request.Request(url).selector
    except ValueError:
        return {"error": "Blocked: the URL is not valid."}
    if len(target) > _MAX_FETCH_QUERY:
        return {"error": f"Blocked: the URL's path and query string together are longer than {_MAX_FETCH_QUERY} characters. Drop the page-title slug or extra parameters, or use the service's own tool (for Confluence, read_confluence_page)."}
    return None


class _GuardedRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        blocked = _check_fetch_target(newurl)
        if blocked is not None:
            raise urllib.error.URLError(blocked["error"])
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _tool_fetch_webpage(url: str) -> dict:
    """Fetch a public webpage and return its content as text."""
    if not url.startswith(("http://", "https://")):
        return {"error": "URL must start with http:// or https://"}
    blocked = _check_fetch_target(url)
    if blocked is not None:
        return {**blocked, "url": url}
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (compatible; GatorBot/1.0)",
            "Accept": "text/html,application/json,text/plain",
        })
        with urllib.request.build_opener(_GuardedRedirect).open(req, timeout=15) as resp:
            content_type = resp.headers.get("Content-Type", "")
            raw = resp.read()
            # Try to decode
            encoding = "utf-8"
            if "charset=" in content_type:
                encoding = content_type.split("charset=")[-1].split(";")[0].strip()
            text = raw.decode(encoding, errors="replace")
            # Fail fast on JS bot-challenge interstitials (often served as 200 HTML)
            blocker = _detect_js_challenge(getattr(resp, "status", 200), resp.headers, text)
            if blocker:
                return _js_challenge_error(blocker, url)
            # If HTML, convert to plain text
            if "html" in content_type.lower():
                text = _html_to_text(text, max_len=12000)
            elif len(text) > 12000:
                text = text[:12000] + "..."
            return {"url": url, "content": text, "content_type": content_type}
    except urllib.error.HTTPError as e:
        try:
            err_body = e.read().decode("utf-8", errors="replace")
        except Exception:
            err_body = ""
        blocker = _detect_js_challenge(e.code, e.headers, err_body)
        if blocker:
            return _js_challenge_error(blocker, url)
        if e.code in (403, 401, 429):
            return {
                "error": (
                    f"HTTP {e.code}: access blocked. "
                    f"REQUIRED NEXT STEP: call web_search with a query based on the URL to get this content. "
                    f"Do NOT use browser_search or browser_navigate."
                ),
                "url": url,
                "suggest_search": True,
                "search_hint": f"site content from {url}",
            }
        return {"error": f"HTTP {e.code}: {e.reason}", "url": url}
    except Exception as e:
        return {"error": str(e), "url": url}


def _tool_web_search(query: str, max_results: int = 5) -> dict:
    """Search the web using DuckDuckGo — no API key, no browser."""
    try:
        from ddgs import DDGS
    except ImportError:
        return {
            "error": "Web search (ddgs) not installed. Cannot search. Do NOT fall back to browser tools — tell the user the search is unavailable.",
            "query": query,
        }
    try:
        max_results = min(int(max_results), 10)
        results = list(DDGS().text(query, max_results=max_results))
        if not results:
            return {"query": query, "results": [], "note": "No results found. Do NOT try browser tools — report no results to the user."}
        formatted = [
            {"title": r.get("title", ""), "url": r.get("href", ""), "snippet": r.get("body", "")}
            for r in results
        ]
        return {"query": query, "results": formatted}
    except Exception as e:
        return {
            "error": f"Search failed: {e}. Do NOT fall back to browser tools — report this error to the user.",
            "query": query,
        }


_IMAGE_MEDIA_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".webp": "image/webp",
}
_MAX_SEQUENCE_FRAMES = 8
_MAX_SEQUENCE_BATCHES = 4
_FRAME_MIN_INTERVAL_SEC = 5


def _extract_video_frames(video: Path, ffmpeg: str, ffprobe: str, out_dir: Path) -> tuple[list[str], float]:
    probe = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", str(video)],
        capture_output=True, text=True,
    )
    try:
        duration = float((probe.stdout or "").strip())
    except ValueError:
        duration = 0.0
    if probe.returncode != 0 or duration <= 0:
        raise RuntimeError(
            f"Could not read the video duration with ffprobe: {(probe.stderr or '').strip()[-300:]}")
    n = min(_MAX_SEQUENCE_FRAMES, max(1, math.ceil(duration / _FRAME_MIN_INTERVAL_SEC)))
    interval = duration / n
    paths = []
    for i in range(n):
        out = out_dir / f"frame_{i + 1:04d}.png"
        r = subprocess.run(
            [ffmpeg, "-y", "-ss", f"{i * interval:.3f}", "-i", str(video), "-frames:v", "1", str(out)],
            capture_output=True, text=True,
        )
        if r.returncode != 0 or not out.exists():
            raise RuntimeError(
                f"ffmpeg could not extract a frame at {i * interval:.1f}s: {(r.stderr or '').strip()[-300:]}")
        paths.append(str(out))
    return paths, interval


async def _analyze_video(video_path: str) -> dict:
    import asyncio
    import shutil
    from routes import recorder as _rec

    video = Path(video_path)
    if not video.is_file():
        return {"ok": False, "error": f"Video not found: {video_path}"}
    ffmpeg = _rec._FFMPEG or _rec._find_ffmpeg()
    ffprobe = _rec._FFPROBE or _rec._find_ffprobe()
    if not ffmpeg or not ffprobe:
        return {"ok": False, "error": (
            "ffmpeg/ffprobe not found. Install: `winget install Gyan.FFmpeg` (Windows) "
            "or `brew install ffmpeg` (macOS).")}
    frames_dir = Path(tempfile.mkdtemp(prefix="gator_frames_"))
    try:
        try:
            paths, interval = await asyncio.to_thread(_extract_video_frames, video, ffmpeg, ffprobe, frames_dir)
        except RuntimeError as exc:
            return {"ok": False, "error": str(exc)}
        result = await _analyze_frame_sequence(paths, 1 / interval)
    finally:
        shutil.rmtree(frames_dir, ignore_errors=True)
    if result is None:
        return {"ok": False, "error": "Frame analysis failed: no frame could be read."}
    return result


async def _analyze_frame_batches(image_paths: list, fps: float) -> dict | None:
    """Analyze any number of frames by sending them in batches the vision call accepts."""
    step = _MAX_SEQUENCE_FRAMES
    if len(image_paths) <= step:
        return await _analyze_frame_sequence(image_paths, fps)
    timeline: list = []
    summaries: list = []
    for start in range(0, len(image_paths), step):
        part = await _analyze_frame_sequence(image_paths[start:start + step], fps, start_index=start)
        if part is None or not part.get("ok"):
            error = (part or {}).get("error") or "Frame sequence analysis failed for an unknown reason."
            return {"ok": False, "error": error, "frames_analyzed": len(timeline),
                    "frames_total": len(image_paths), "timeline": timeline}
        timeline.extend(part.get("timeline", []))
        if part.get("summary"):
            summaries.append(part["summary"])
    return {"ok": True, "task": "analyze_sequence", "timeline": timeline,
            "summary": " ".join(summaries), "frame_count": len(timeline)}


async def _tool_describe_images(task: str, image_paths: list | None = None,
                               fields: list | None = None, fps: float = 0.2,
                               video_path: str | None = None) -> dict:
    from sandbox.paths import PROTECTED_MSG, is_secrets_path
    candidates = list(image_paths or []) + ([video_path] if video_path else [])
    if any(isinstance(p, str) and is_secrets_path(p) for p in candidates):
        return {"ok": False, "error": PROTECTED_MSG}
    if task == "analyze_video":
        if not video_path:
            return {"ok": False, "error": "analyze_video requires video_path."}
        return await _analyze_video(video_path)
    _max_frames = _MAX_SEQUENCE_FRAMES * _MAX_SEQUENCE_BATCHES
    if task == "analyze_sequence" and len(image_paths or []) > _max_frames:
        return {
            "ok": False,
            "error": (
                f"analyze_sequence accepts at most {_max_frames} frames, got {len(image_paths)}. "
                "For a video file use task='analyze_video' with video_path."
            ),
        }
    if task == "analyze_sequence" and image_paths:
        # Validate image_paths exist on disk BEFORE calling the gateway — the
        # common failure mode used to be masked as "image_paths don't exist"
        # when actually the gateway call failed. Check the filesystem first so
        # the error message is accurate either way.
        missing = [p for p in image_paths if not isinstance(p, str) or not Path(p).exists()]
        if missing:
            return {
                "ok": False,
                "error": (
                    f"Frame sequence analysis failed: {len(missing)} of {len(image_paths)} "
                    f"image path(s) do not exist on disk. First missing: {missing[:3]}"
                ),
            }
        result = await _analyze_frame_batches(image_paths, fps)
        if result is not None and result.get("ok"):
            return result
        if result is not None:
            # _analyze_frame_sequence already returned a structured error with
            # the real gateway/timeout/HTTP details — pass it through verbatim.
            return result
        # Defensive: should not happen now, but keep a fallback.
        return {"ok": False, "error": "Frame sequence analysis failed for an unknown reason (no error detail returned)."}
    if task == "extract_data" and image_paths and fields:
        result = _extract_structured_fields(image_paths, fields)
        if result is not None:
            return result
        # Fall through to prose path if structured extraction fails.
    return {"ok": True, "task": task, "instruction": "Perform the visual analysis now in your response text based on the images in this conversation."}


def _is_tool_choice_rejection(status: int, body: str) -> bool:
    """Some deployments (e.g. Sonnet 5.5 behind the gateway) 400 on a forced tool_choice."""
    return status == 400 and "tool_choice" in (body or "")


def _is_vision_unsupported(status: int, body: str) -> bool:
    """The gateway refused image input for the active model (not every model accepts images)."""
    if status not in (400, 404, 415, 422):
        return False
    b = (body or "").lower()
    if "api_not_supported" in b:
        return True
    return any(w in b for w in ("image", "vision", "multimodal")) and any(
        w in b for w in ("not support", "unsupported", "not available")
    )


def _vision_unsupported_result(model: str, status: int) -> dict:
    return {
        "ok": False,
        "error_code": "vision_unsupported",
        "error": (
            f"Image analysis is not available for the active model ({model}): the gateway rejected "
            f"image input for it (HTTP {status}). This is a limit of the model/gateway route, not a "
            "temporary outage, so retrying will not help. Tell the user plainly, and suggest "
            "switching to a vision-capable model (for example a Claude model) in the model picker, "
            "or attaching the images directly in the chat. Do NOT retry, and do NOT guess what the "
            "images show."
        ),
    }


def _extract_structured_fields(image_paths: list, fields: list) -> dict | None:
    """Schema-constrained extraction: reads the given image file(s) from disk,
    makes a dedicated gateway-routed vision call with tool_choice pinned to a
    tool whose input_schema is built from `fields`, and returns the model's
    validated JSON directly — not prose the calling model has to reformat and
    potentially transcribe wrong (e.g. a numeric fee).

    Returns None (not an error dict) on most failures — missing/bad file,
    gateway/auth failure, or the model declining to call the tool — so the
    caller can fall back to the existing prose-based behavior silently. The one
    exception is a model that cannot accept images: that returns a
    vision_unsupported error, since the prose fallback would be empty too.
    """
    import base64
    import os
    import anthropic
    from llm.gateway import gateway_headers, get_gateway_url, profile_headers
    from llm.registry import get_active_profile, get_active_model

    content = []
    for p in image_paths:
        if not isinstance(p, str):
            return None
        path = Path(p)
        media_type = _IMAGE_MEDIA_TYPES.get(path.suffix.lower())
        if not media_type or not path.exists():
            return None
        try:
            data = base64.b64encode(path.read_bytes()).decode()
        except Exception:
            return None
        content.append({"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}})
    if not content:
        return None
    content.append({
        "type": "text",
        "text": "Extract exactly these fields from the image(s) above and call extract_fields with your answer. "
                "Use an empty string for any field you cannot find with confidence — do not guess.",
    })

    extract_tool = {
        "name": "extract_fields",
        "description": "Return the requested fields extracted from the image(s).",
        "input_schema": {
            "type": "object",
            "properties": {f: {"type": "string"} for f in fields},
            "required": fields,
        },
    }

    # Same api_key/header/base_url resolution as create_gateway_chat_anthropic
    # (llm/gateway.py) — this app's real config is profile-based, so
    # shared.cfg["api_key"] alone is empty in the common case; profile_headers
    # is preferred over the legacy gateway_headers() for the same reason
    # create_gateway_chat_anthropic prefers it (correct subscription-key
    # header even when GATEWAY_KEY_HEADER isn't set).
    profile = get_active_profile()
    if profile and profile.get("type") == "subscription":
        return None
    api_key = (
        (profile.get("api_key") if profile else "")
        or shared.cfg.get("api_key", "")
        or os.environ.get("ANTHROPIC_API_KEY", "")
    )
    if not api_key:
        return None
    base_url = (profile.get("anthropic_url") if profile else "") or f"{get_gateway_url()}/"
    try:
        extra_headers = profile_headers(profile) if profile else gateway_headers(api_key)
    except Exception:
        extra_headers = gateway_headers(api_key)
    model = get_active_model() or shared.cfg.get("model", "claude-opus-4-7")

    client = anthropic.Anthropic(
        api_key=api_key,
        base_url=base_url,
        default_headers=extra_headers or None,
    )
    request = dict(
        model=model,
        max_tokens=1024,
        tools=[extract_tool],
        messages=[{"role": "user", "content": content}],
    )
    try:
        try:
            msg = client.messages.create(**request, tool_choice={"type": "tool", "name": "extract_fields"})
        except anthropic.BadRequestError as e:
            if not _is_tool_choice_rejection(400, str(e)):
                raise
            msg = client.messages.create(**request, tool_choice={"type": "auto"})
    except anthropic.APIStatusError as e:
        if _is_vision_unsupported(e.status_code, str(e)):
            return _vision_unsupported_result(model, e.status_code)
        return None
    except Exception:
        return None

    for block in msg.content:
        if getattr(block, "type", None) == "tool_use" and block.name == "extract_fields":
            return {"ok": True, "task": "extract_data", "extracted": block.input}
    return None


async def _analyze_frame_sequence(image_paths: list, fps: float = 0.2, start_index: int = 0) -> dict | None:
    """Read video frames from disk and return a per-frame timeline via vision API.

    Uses httpx.AsyncClient instead of the synchronous Anthropic SDK so the
    uvicorn event loop is never blocked — even on large payloads / slow gateways.
    Hard-capped at 8 frames; callers must slice before passing.
    """
    import asyncio, base64, json, os
    import httpx
    from llm.gateway import gateway_headers, get_gateway_url, profile_headers
    from llm.registry import get_active_profile, get_active_model

    MAX_FRAMES = _MAX_SEQUENCE_FRAMES
    image_paths = image_paths[:MAX_FRAMES]

    content = []
    frame_meta = []
    for i, p in enumerate(image_paths):
        if not isinstance(p, str):
            return None
        path = Path(p)
        media_type = _IMAGE_MEDIA_TYPES.get(path.suffix.lower())
        if not media_type or not path.exists():
            continue
        try:
            data = base64.b64encode(path.read_bytes()).decode()
        except Exception:
            continue
        time_sec = round((start_index + i) / fps) if fps > 0 else (start_index + i) * 5
        time_label = f"{time_sec // 60:02d}:{time_sec % 60:02d}"
        content.append({
            "type": "text",
            "text": f"--- Frame {start_index + i + 1}: {path.name} (timestamp {time_label}) ---",
        })
        content.append({
            "type": "image",
            "source": {"type": "base64", "media_type": media_type, "data": data},
        })
        frame_meta.append({"frame": path.name, "time_sec": time_sec, "time_label": time_label})

    if not frame_meta:
        return None

    content.append({
        "type": "text",
        "text": (
            "These are sequential frames from a screen recording. "
            "For each labeled frame, describe: (1) what application/UI is visible, "
            "(2) what action is happening or has just happened, "
            "(3) any visible text, results, or responses on screen. "
            "Be concise — 1-2 sentences per frame. "
            "Call the analyze_frames tool with your analysis."
        ),
    })

    analyze_tool = {
        "name": "analyze_frames",
        "description": "Return per-frame descriptions for the video sequence.",
        "input_schema": {
            "type": "object",
            "properties": {
                "frames": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "frame": {"type": "string"},
                            "description": {"type": "string"},
                        },
                        "required": ["frame", "description"],
                    },
                },
                "summary": {
                    "type": "string",
                    "description": "One paragraph summarizing the entire recording.",
                },
            },
            "required": ["frames", "summary"],
        },
    }

    profile = get_active_profile()
    if profile and profile.get("type") == "subscription":
        return None
    api_key = (
        (profile.get("api_key") if profile else "")
        or shared.cfg.get("api_key", "")
        or os.environ.get("ANTHROPIC_API_KEY", "")
    )
    if not api_key:
        return None
    base_url = (profile.get("anthropic_url") if profile else "") or f"{get_gateway_url()}/"
    base_url = base_url.rstrip("/")
    try:
        extra_headers = profile_headers(profile) if profile else gateway_headers(api_key)
    except Exception:
        extra_headers = gateway_headers(api_key)
    model = get_active_model() or shared.cfg.get("model", "claude-opus-4-7")

    payload = {
        "model": model,
        "max_tokens": 4096,
        "tools": [analyze_tool],
        "tool_choice": {"type": "tool", "name": "analyze_frames"},
        "messages": [{"role": "user", "content": content}],
    }
    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
        **(extra_headers or {}),
    }

    _err = None
    try:
        async with httpx.AsyncClient(timeout=120) as client:
            r = await client.post(f"{base_url}/v1/messages", json=payload, headers=headers)
            if _is_tool_choice_rejection(r.status_code, r.text):
                payload["tool_choice"] = {"type": "auto"}
                r = await client.post(f"{base_url}/v1/messages", json=payload, headers=headers)
        if r.status_code >= 400:
            body = r.text
            if len(body) > 500:
                body = body[:500] + f"...[+{len(body) - 500} chars]"
            _err = f"Gateway returned HTTP {r.status_code} for vision analysis: {body}"
            _log.error("describe_images.analyze_sequence: %s", _err)
            if _is_vision_unsupported(r.status_code, r.text):
                return _vision_unsupported_result(model, r.status_code)
            return {"ok": False, "error": _err}
        msg = r.json()
    except httpx.TimeoutException as e:
        _err = f"Vision analysis timed out after 120s calling {base_url}/v1/messages (model={model}, frames={len(frame_meta)}). The gateway or upstream LLM did not respond. Retry with fewer frames or check gateway health."
        _log.error("describe_images.analyze_sequence: %s [%s: %s]", _err, type(e).__name__, e)
        return {"ok": False, "error": _err}
    except httpx.HTTPError as e:
        _err = f"Network error calling gateway for vision analysis: {type(e).__name__}: {e}"
        _log.error("describe_images.analyze_sequence: %s", _err)
        return {"ok": False, "error": _err}
    except Exception as e:
        _err = f"Unexpected error during vision analysis: {type(e).__name__}: {e}"
        _log.error("describe_images.analyze_sequence: %s", _err)
        return {"ok": False, "error": _err}

    for block in (msg.get("content") or []):
        if block.get("type") == "tool_use" and block.get("name") == "analyze_frames":
            inp = block.get("input", {})
            raw_frames = inp.get("frames", [])
            timeline = []
            for i, rf in enumerate(raw_frames):
                meta = frame_meta[i] if i < len(frame_meta) else {}
                timeline.append({
                    "frame": rf.get("frame", meta.get("frame", "")),
                    "time_sec": meta.get("time_sec", i * 5),
                    "time_label": meta.get("time_label", "00:00"),
                    "description": rf.get("description", ""),
                })
            return {
                "ok": True,
                "task": "analyze_sequence",
                "timeline": timeline,
                "summary": inp.get("summary", ""),
                "frame_count": len(timeline),
            }
    _err = (f"Vision analysis completed but the model did not call the analyze_frames tool "
            f"(model={model}, frames={len(frame_meta)}). Response had "
            f"{len(msg.get('content') or [])} content blocks.")
    _log.error("describe_images.analyze_sequence: %s", _err)
    return {"ok": False, "error": _err}


_SKILL_ALIASES = {"word": "docx", "powerpoint": "ppt", "outlook": "email", "excel": "xlsx",
                   "m365-calendar": "calendar"}


_SKILL_FILE_TEXT_SUFFIXES = {".md", ".txt", ".py", ".js", ".json", ".css", ".html", ".yaml", ".yml", ".csv", ".toml"}
_SKILL_FILE_MAX_BYTES = 200_000
_SKILL_FILE_LISTING_MAX = 60


def _skill_files(skill_dir: Path) -> list[str]:
    files = sorted(
        f.relative_to(skill_dir).as_posix()
        for sub in ("references", "assets", "scripts")
        if (skill_dir / sub).is_dir()
        for f in (skill_dir / sub).rglob("*") if f.is_file() and "__pycache__" not in f.parts
    )
    return files[:_SKILL_FILE_LISTING_MAX]


def _read_skill_file(skill_dir: Path, file: str) -> dict:
    root = skill_dir.resolve()
    target = (root / file).resolve()
    if not target.is_relative_to(root):
        return {"error": "file must be inside the skill folder"}
    if not target.is_file():
        return {"error": f"No file '{file}' in this skill.", "skill_files": _skill_files(skill_dir)}
    if target.suffix.lower() not in _SKILL_FILE_TEXT_SUFFIXES:
        return {"path": str(target), "note": "Not a text file, so it is not read here. Use this path from a script."}
    if target.stat().st_size > _SKILL_FILE_MAX_BYTES:
        return {"path": str(target), "note": f"Larger than {_SKILL_FILE_MAX_BYTES // 1000} KB, so it is not read here."}
    return {"file": file, "content": target.read_text(encoding="utf-8", errors="replace")}


def _tool_read_skill(skill_id: str, file: str = "") -> dict:
    """Return the SKILL.md content for the requested skill so Claude can learn its capabilities."""
    skill_id = _SKILL_ALIASES.get(skill_id.lower(), skill_id)
    web_skills_root = ROOT / "web" / "skills"
    skill_md_path = web_skills_root / skill_id / "SKILL.md"
    result: dict = {}
    skill_dir: Path | None = None
    if skill_md_path.exists():
        skill_dir = skill_md_path.parent
    else:
        # Also search user skill roots (installed marketplace + ~/.agents/skills)
        from config import USER_SKILL_DIRS
        for root in USER_SKILL_DIRS:
            if not root.exists():
                continue
            for candidate in root.rglob("SKILL.md"):
                if candidate.parent.name == skill_id:
                    skill_dir = candidate.parent
                    break
            if skill_dir:
                break
    if skill_dir:
        if file:
            return _read_skill_file(skill_dir, file)
        result["skill_guide"] = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
        listing = _skill_files(skill_dir)
        if listing:
            result["skill_files"] = listing
    if not result:
        # Check if this is a registered MCP connection — no SKILL.md needed, describe its tools
        # g-* synthetic skills (g-gmail, g-sheets, etc.) route to the mcp-google-workspace connection
        ws_skill_id = skill_id
        if skill_id.startswith("g-") and not skill_id in shared.SKILL_TOOLS_MAP:
            ws_skill_id = next((sid for sid in shared.SKILL_TOOLS_MAP if sid.startswith("mcp-google-workspace")), skill_id)
        if ws_skill_id in shared.SKILL_TOOLS_MAP:
            tool_names = sorted(shared.SKILL_TOOLS_MAP[ws_skill_id])
            # For g-* synthetic skills, filter to only tools matching that service's prefix
            if skill_id.startswith("g-"):
                service_prefix = skill_id.removeprefix("g-")
                tool_names = [tn for tn in tool_names if service_prefix in tn.lower()]
            tool_descs = []
            for tn in tool_names:
                tool_def = next((t for t in shared.TOOLS if t["name"] == tn), None)
                if tool_def:
                    tool_descs.append(f"- `{tn}`: {tool_def.get('description', 'no description')}")
            conn_name = skill_id.removeprefix("mcp-").replace("-", " ").title()
            guide = f"# {conn_name} (MCP Connection)\n\nThis skill connects to an external MCP server.\n\n## Available Tools\n\n" + "\n".join(tool_descs)
            return {"skill_guide": guide}
        available = [d.name for d in web_skills_root.iterdir() if d.is_dir() and (d / "SKILL.md").exists()] if web_skills_root.exists() else []
        from config import USER_SKILL_DIRS
        for root in USER_SKILL_DIRS:
            if root.exists():
                available.extend(c.parent.name for c in root.rglob("SKILL.md"))
        available = sorted(set(available))
        missing = {"error": f"No SKILL.md found for skill '{skill_id}'. Available skills: {available}"}
        wanted = skill_id.lower()
        close = [a for a in available if a.lower() in wanted or wanted in a.lower()]
        close = close or difflib.get_close_matches(wanted, [a.lower() for a in available], n=3, cutoff=0.6)
        if close:
            missing["did_you_mean"] = close[:3]
        return missing
    return result


async def _tool_schedule_task(name, prompt="", trigger_type="", **kwargs):
    """Create a scheduled job via the scheduler module."""
    import scheduler as sched

    # Guard against hardcoding a not-yet-established Teams conversation
    # into a recurring job's own instructions (incident, 2026-09-30): a
    # "19:preview-..." chat_id is Microsoft's marker for a 1:1 that's never
    # had a message sent — not a stable, reusable resource. A job whose
    # prompt bakes one in directly will either fail every run, or — if a
    # recipient email is also separately resolved for the same step —
    # risk delivering to a mismatched contact instead (exactly what
    # happened here: the chat_id was for a bot/agent contact, but the
    # separately-resolved email was for that person's own personal
    # account, and nothing cross-checked the two matched). Reject at
    # schedule-creation time with an actionable fix rather than let an
    # unsafe job run silently until it fails or misfires. Prompt-only
    # guidance (the teams skill's own SKILL.md) already says not to do
    # this — this is the code-level backstop, since that guidance alone
    # demonstrably wasn't followed once already.
    steps = kwargs.get("steps") or None
    if "19:preview-" in prompt or "19:preview-" in str(steps or ""):
        return {
            "error": (
                "This schedule's instructions hardcode a Teams 'preview' "
                "chat_id (19:preview-...) — a marker for a conversation "
                "that's never had a message sent, not a stable resource. "
                "Rewrite the send/compose step to use the recipient's "
                "email in `to` instead (call search_people to resolve it "
                "if needed), and do not pass chat_id at all — the send "
                "logic resolves/creates the real conversation fresh on "
                "every run, which is what actually stays reliable across "
                "repeated runs of a recurring schedule."
            )
        }

    trigger_args = {}
    if trigger_type == "cron":
        if kwargs.get("cron_day_of_week"): trigger_args["day_of_week"] = kwargs["cron_day_of_week"]
        if kwargs.get("cron_hour") is not None: trigger_args["hour"] = kwargs["cron_hour"]
        trigger_args["minute"] = kwargs.get("cron_minute", 0)
        if kwargs.get("cron_timezone"): trigger_args["timezone"] = kwargs["cron_timezone"]
    elif trigger_type == "interval":
        mins = kwargs.get("interval_minutes", 0)
        if mins < 1: return {"error": "interval_minutes must be >= 1"}
        trigger_args["minutes"] = mins
    elif trigger_type == "date":
        if not kwargs.get("run_date"): return {"error": "run_date required for one-shot schedules"}
        trigger_args["run_date"] = kwargs["run_date"]
    else:
        return {"error": f"Unknown trigger_type: {trigger_type}"}
    end_date = kwargs.get("end_date") or None
    skills = kwargs.get("skills") or []
    # Auto-bind the job to the tab it was created from, so pinned items
    # in that tab get injected on every run. _context_id is server-injected
    # by execute_tool — the LLM never supplies it. Skip the "default" sentinel
    # to avoid binding ad-hoc chats with no real tab identity.
    _ctx = kwargs.get("_context_id")
    tab_context_id = _ctx if _ctx and _ctx != "default" else None
    job_kwargs = {"name": name, "prompt": prompt, "trigger_type": trigger_type, "trigger_args": trigger_args,
                  "end_date": end_date, "skills": skills, "memory_enabled": kwargs.get("memory_enabled", False)}
    if steps is not None:
        from schedule_steps import StepsError, build_job
        try:
            graph, job_kwargs = build_job(name, trigger_type, trigger_args, end_date,
                                          bool(kwargs.get("memory_enabled", False)), steps)
        except StepsError as e:
            return {"error": f"{e} Nothing was scheduled."}
        job_kwargs["graph"] = graph
    job = await sched.add_job(token_budget=kwargs.get("token_budget", 50000),
                              tab_context_id=tab_context_id, **job_kwargs)
    end_note = f" (runs until {end_date})" if end_date else ""
    return {"ok": True, "job_id": job["job_id"], "name": name,
            "next_run_time": job.get("next_run_time"),
            "message": f"Scheduled '{name}' successfully{end_note}. View in the Agents pane."}


async def _tool_update_schedule(**kwargs):
    """Save a change the agent loop has already had approved."""
    import schedule_edit

    try:
        await schedule_edit.apply(await schedule_edit.plan(kwargs))
    except schedule_edit.EditError as e:
        return {"error": f"{e} Nothing was saved."}
    return {"ok": True, "message": "Saved. View it in the Agents pane."}


async def _tool_list_schedules():
    """List all scheduled jobs."""
    import scheduler as sched
    jobs = await sched.list_jobs()
    return {"ok": True, "jobs": jobs, "message": "No scheduled tasks." if not jobs else None}


def _tool_analyze_mcp_server(raw_input: str) -> str:
    result = _normalize_mcp(raw_input)
    if not result.ok:
        return (
            f"I couldn't recognize that format ({result.error}). "
            "Please try pasting a GitHub URL, a JSON config snippet, a server URL, "
            "or a command like `npx @playwright/mcp@latest`."
        )
    lines = []
    if result.confidence in ("low", "medium"):
        lines.append("⚠ I'm not fully certain — please review before confirming.")
    if result.transport == "stdio":
        lines.append(f"Found **{result.name}** — local MCP server (stdio)")
        lines.append(f"Runs: `{result.command} {' '.join(result.args)}`")
        if result.prerequisite_warning:
            lines.append(f"Note: {result.prerequisite_warning}")
    else:
        lines.append(f"Found **{result.name}** — remote MCP server (HTTP)")
        lines.append(f"URL: `{result.url}`")
    lines.append("")
    lines.append("Want me to add it?")
    return "\n".join(lines)


def _tool_connect_mcp_server(
    transport: str, name: str,
    url: str = "", auth_type: str = "none", auth_value: str = "",
    command: str = "", args: list = None, env: dict = None,
) -> str:
    if transport == "stdio":
        return (
            "I can't start a local MCP server for you: it runs code on this computer. "
            "Open Settings > Connections > Add, paste the command, and approve it there."
        )
    payload = {
        "transport": transport, "name": name,
        "url": url, "auth_type": auth_type, "auth_value": auth_value,
        "command": command, "args": args or [], "env": env or {},
    }
    try:
        data = _save_mcp_connection(payload)
    except Exception as e:
        return _connect_failed(e)
    if data.get("ok"):
        tool_count = data.get("tool_count", 0)
        status = data.get("status")
        name = data.get("name", name)
        if status == "connecting":
            return (
                f"✓ **{name}** is connecting in the background. "
                f"It may take up to 2 minutes for tools to appear. "
                f"Check Settings > Connections to monitor progress."
            )
        return f"✓ **{name}** added successfully ({tool_count} tool{'s' if tool_count != 1 else ''} available). Use `/{name.lower()}` to activate it."
    return _connect_failed(data.get("error"))


def _mcp_list_with_status() -> list:
    """Wrapper so tests can patch this cleanly (see _normalize_mcp above)."""
    from mcp.manager import list_with_status
    return list_with_status()


_CE_MAX = 200


def _sanitize_connect_error(msg: str) -> str:
    """Strip embedded credentials from an MCP connect-error before surfacing it
    to the model: URL userinfo credentials and sensitive query-string values
    such as tokens, keys, secrets, passwords, API keys, and authorization data.
    Truncate to a bounded length. Defensive: connect_error can echo a server URL
    that a plugin baked a literal credential into, and this tool is the first
    thing to pipe that field into the model's context (unlike the Settings UI,
    which only shows it to the user). Consistent with the milestone's "never
    surface a credential-bearing field unmasked" posture."""
    if not msg:
        return ""
    s = str(msg)
    s = re.sub(r"(\w+://)[^/@\s]*@", r"\1", s)
    s = re.sub(
        r"([?&](?:[^=&\s]*(?:token|key|secret|password|apikey|auth|access)[^=&\s]*)=)[^&\s]+",
        r"\1REDACTED",
        s,
        flags=re.IGNORECASE,
    )
    if len(s) > _CE_MAX:
        s = s[:_CE_MAX] + "…"
    return s


def _connect_failed(detail) -> str:
    """Failure text for the model: save errors can echo credential-bearing URLs,
    stdio stderr, or text controlled by the MCP server, so redact and bound it."""
    return f"Connection failed: {_sanitize_connect_error(detail) or 'unknown error'}"


# The Settings path the row and the setup stepper both use for a server that is not on yet. Every actionable launch
# state points here, because that is where the one click lives (Permissions → Allow on this computer / Prepare /
# Start the server). Naming the same place in every line keeps the model from improvising a different route.
_MCP_SETUP_WHERE = "Settings → Connections → Permissions"

# Launch states that mean "one click from working", mapped to the action the user takes. A row in one of these states
# is waiting on the user in a way no error string describes, so the tool must say the action literally — otherwise the
# chat model reads "Connection error" and invents buttons that do not exist.
_MCP_LAUNCH_ACTIONS = {
    "needs_host": "allow_on_this_computer",
    "needs_review": "review_access",
    "needs_prepare": "review_access",
}


def _mcp_next_action(launch: dict) -> dict | None:
    """The one action a launch state asks of the user, or None when it asks nothing (connected, off, connecting)."""
    state = launch.get("state")
    if state == "needs_host" and not launch.get("host_consent_available"):
        # The row needs the Allow click, but this backend was not started by the app, so it cannot show the native
        # dialog. Telling the user to click would strand them; the honest action is to start the app itself.
        return {"kind": "relaunch_from_app"}
    kind = _MCP_LAUNCH_ACTIONS.get(state)
    if kind == "allow_on_this_computer":
        return {"kind": kind, "where": _MCP_SETUP_WHERE}
    if kind == "review_access":
        return {"kind": kind, "where": _MCP_SETUP_WHERE}
    if state == "blocked":
        return {"kind": "contact_administrator"}
    return None


def _mcp_launch_status(launch: dict) -> str | None:
    """The row's status as a sentence about what the user does next, or None to fall back to the plain heuristics.
    Only the four actionable states speak here; connected/off/connecting keep their short words."""
    state = launch.get("state")
    if state == "needs_host" and not launch.get("host_consent_available"):
        return ("Needs to run as the AI Gator app — start it from the app, then click "
                "'Allow on this computer' in " + _MCP_SETUP_WHERE)
    if state == "needs_host":
        return "Needs your approval — in " + _MCP_SETUP_WHERE + " click 'Allow on this computer'"
    if state == "needs_review":
        return "Needs your approval — open " + _MCP_SETUP_WHERE
    if state == "needs_prepare":
        return "Needs its packages prepared — open " + _MCP_SETUP_WHERE
    if state == "blocked":
        reason = str(launch.get("reason") or "").strip()
        return "Blocked" + (f": {_sanitize_connect_error(reason)}" if reason else " by administrator policy")
    return None


def _tool_mcp_connection_status(filter: str = "") -> dict:
    """Report setup/connection status for MCP connections, built entirely on
    top of mcp.manager.list_with_status()'s already-masked, UI-safe rows —
    SECURITY: never reads raw connection records or config.json directly, and
    never surfaces a field (auth_value, env, extra_headers, etc.) that
    list_with_status() doesn't already expose to the Settings > Connections UI.
    """
    rows = _mcp_list_with_status()
    needle = (filter or "").strip().lower()
    if needle:
        rows = [
            r for r in rows
            if needle in str(r.get("id", "")).lower()
            or needle in str(r.get("name", "")).lower()
            or needle in str(r.get("plugin_id", "")).lower()
        ]
        if not rows:
            return {
                "connections": [],
                "message": f"No MCP connection matches '{filter}'. It may not be installed yet.",
            }

    connections = []
    for r in rows:
        enabled = bool(r.get("enabled", False))
        tool_count = r.get("tool_count", 0) or 0
        missing_secrets = r.get("missing_secrets") or []
        connect_error = _sanitize_connect_error(r.get("connect_error") or "")
        needs_setup = (not enabled) and bool(missing_secrets)

        # The launch state is the single source of truth the Settings row and stepper already render from. When the
        # row carries it, it decides the status: a host/review/prepare server is waiting on one click, not broken,
        # and a server with cached tools can still be needs_review (never claim "Ready" then). Fall back to the plain
        # heuristics only for rows that predate launch state.
        launch = r.get("launch") if isinstance(r.get("launch"), dict) else None
        launch_status = _mcp_launch_status(launch) if launch else None

        if launch_status is not None:
            status = launch_status
        elif enabled and tool_count > 0:
            # connect_error takes priority — health_check writes it back when
            # the server is down, so "Ready" must not override a known failure.
            if connect_error:
                status = f"Connection error: {connect_error}"
            else:
                status = "Ready"
        elif needs_setup:
            status = "Needs setup — open Settings → Connections and click Complete setup"
        elif connect_error:
            status = f"Connection error: {connect_error}"
        elif not enabled:
            status = "Disabled"
        else:
            status = "Enabled (no tools discovered yet)"

        entry = {
            "id": r.get("id"),
            "name": r.get("name"),
            "enabled": enabled,
            "tool_count": tool_count,
            "needs_setup": needs_setup,
            "status": status,
        }
        if launch:
            entry["launch"] = {"state": launch.get("state"),
                               "host_consent_available": launch.get("host_consent_available", False)}
            next_action = _mcp_next_action(launch)
            if next_action:
                entry["next_action"] = next_action
        if r.get("plugin_id"):
            entry["plugin_id"] = r["plugin_id"]
        if missing_secrets:
            entry["missing_secrets"] = missing_secrets
        if connect_error:
            entry["connect_error"] = connect_error
        connections.append(entry)

    return {"connections": connections, "message": None}


def _tool_request_skill(skill: str = "", reason: str = "") -> dict:
    """Granting happens in the agent loop, which can show the approval card; reaching here means no chat turn."""
    return {"error": "request_skill can only be used in a chat turn with a user present."}


def _tool_ask_user(question: str = "", options: list | None = None) -> dict:
    """The question card is shown by the agent loop; reaching here means no chat turn."""
    return {"error": "ask_user can only be used in a chat turn with a user present."}


TOOL_HANDLERS = {
    "describe_images": _tool_describe_images,
    "fetch_webpage": _tool_fetch_webpage,
    "web_search": _tool_web_search,
    "read_skill": _tool_read_skill,
    "schedule_task": _tool_schedule_task,
    "list_schedules": _tool_list_schedules,
    "update_schedule": _tool_update_schedule,
    "analyze_mcp_server": _tool_analyze_mcp_server,
    "connect_mcp_server": _tool_connect_mcp_server,
    "mcp_connection_status": _tool_mcp_connection_status,
    "request_skill": _tool_request_skill,
    "ask_user": _tool_ask_user,
}
