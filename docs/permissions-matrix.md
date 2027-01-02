# AI Gator permission design

What AI Gator asks before it acts, how each tool is classified, and where "Always allow" can be set. This is the design record. `tests/test_permission_actions.py` enforces the tool lists below.

## Action types

Every tool, built in or from an MCP server, has one of four action types.

| Action type                      | What it does                                                                                          | Always allow | Examples                                                                        |
| -------------------------------- | ----------------------------------------------------------------------------------------------------- | ------------ | ------------------------------------------------------------------------------- |
| Read                             | Changes nothing anywhere.                                                                             | Yes          | Search mail, read a Jira issue, list OneDrive files.                            |
| Write to private                 | Changes only things the user alone sees.                                                              | Yes          | Open a draft in the compose window, create a contact, create a OneNote page.    |
| Write to public (reversible)     | Changes something others can see, and the app keeps real version history or a recycle bin to undo it. | Yes          | Move a OneDrive file, edit a OneNote page.                                      |
| Write to public (not reversible) | Others are notified or see it in a way that cannot be undone.                                         | Never        | Send a message, send or cancel an invite, comment on an issue, delete for good. |

Always allow is granted per app plus action type. "Always allow read for Outlook mail" does not allow writing to Outlook mail, and allowing changes in OneNote does not allow anything in OneDrive.

Settings → Permissions lists one row per app and action type, using the same words as the table above.

## Notifying someone is not reversible

A change that notifies another person counts as not reversible, even when the content can be deleted afterwards. A notification, an email or a chat message has already been seen by then. Jira and Confluence changes notify watchers and nothing in AI Gator suppresses that, so they count too. This covers:

- sending, replying to and forwarding email
- Teams and Slack messages
- calendar invites, added attendees, cancellations and responses
- @mentions and comments that notify watchers
- GitHub issues and comments
- Jira and Confluence changes that notify watchers
- permanent deletes

Teams and Slack messages are therefore not reversible, which is what keeps them draft-only. CLAUDE.md requires that email, Teams and Slack messages never auto-send, except to the user's own private self-chat or DM.

Reversible requires real version history or a recycle bin. A tool whose undo is unclear is treated as not reversible. A tool with no action type is also not reversible, and a built-in tool without one fails the test.

A not-reversible tool is never remembered or allowed for a tab. It does one of two things:

- Draft card. The tool only prepares a draft or is refused. The draft's approval card is the per-call approval, and the access gate in front of it is the app's "Write to private" permission.
- Asks every time. The tool acts as soon as it runs, so each call gets its own card with only Allow this time and Deny.

Some tools depend on the call. Creating an out-of-office event with nobody to notify is a private write. Running `gh` with a read-only command is a read. Moving or copying a OneDrive file within one drive is a reversible shared write, and into another drive is not reversible. Creating a OneNote notebook, section or page with a `site_id` is a reversible shared write, because a team notebook is visible to others. Any other call to these tools is not reversible.

A tab's Read approval for Outlook calendar also covers the people directory and Outlook contacts, and the card names all three. Their write permissions stay separate.

## MCP tools

An MCP tool is a read when its server declares `readOnlyHint: true` and does not declare `destructiveHint: true`. Everything else from an MCP server asks every time. Tools that AI Gator parks as approval drafts (gated Google Workspace writes, unverified Jira writes) are filed under the server's "Write to private" permission, and the draft card remains the per-call approval. An MCP server can be granted read and, for drafts, save drafts. It can never be granted anything that sends or changes shared content.

Tools from installed marketplace skills (`skill__tool`) are listed as an "(MCP server)" and follow the same rules. None of them has a read-only declaration, so every call asks.

## Button meanings

| Button            | Effect                                                            |
| ----------------- | ----------------------------------------------------------------- |
| Always allow      | Remembered across tabs and restarts until removed in Settings.    |
| Allow in this tab | Lasts until that tab closes. Other tabs still ask.                |
| Allow once        | Covers only this one request. Nothing is saved.                   |
| Allow this time   | Covers only this one request of a kind that cannot be remembered. |
| Deny              | Refuses the request. Always shown.                                |

## Other permissions

"Primary" is the highlighted button. Low-risk permissions lead with Always allow. High-risk permissions lead with Allow in this tab.

| Permission                                      | Risk | Card buttons                    | Primary           | "Always allow" set from                                   | Remembered as                          |
| ----------------------------------------------- | ---- | ------------------------------- | ----------------- | --------------------------------------------------------- | -------------------------------------- |
| Websites (fetch a page or a public image)       | Low  | Always allow, Allow in this tab | Always allow      | Card only                                                 | One host, for example `github.com`     |
| MCP server: read-only tools                     | Low  | Always allow, Allow in this tab | Always allow      | Card or Settings                                          | One server, read                       |
| MCP server: tools parked as drafts              | Low  | Always allow, Allow in this tab | Always allow      | Card or Settings                                          | One server, save drafts                |
| Browser control                                 | High | Allow in this tab               | Allow in this tab | Settings only                                             | Whole category                         |
| Scheduled tasks (create)                        | High | Allow in this tab               | Allow in this tab | Settings only                                             | Whole category                         |
| Run Python code (a skill needs it)              | High | Allow in this tab               | Allow in this tab | Settings only                                             | Whole category                         |
| Run shell commands (a skill needs it)           | High | Allow in this tab               | Allow in this tab | Settings only                                             | Whole category                         |
| Switch to the fallback model                    | High | Allow in this tab, Allow once   | Allow in this tab | Settings only                                             | Whole category                         |
| Shell command access (extra folders or network) | High | Always allow, Allow in this tab | Allow in this tab | Card only, when every program in the command can be saved | One set of folders, hosts and programs |
| Python code access (extra folders or network)   | High | Allow in this tab, Allow once   | Allow in this tab | Never                                                     | Not rememberable                       |

Settings → Permissions shows an Ask / Always allow toggle for each whole-category permission. Websites and shell command access are listed under "Remembered for specific items", each with Remove and Remove all.

## Never remembered

These have no Always allow button. Some of them can count down in [Auto approve](#auto-approve).

| Action                                                                   | Rule                                                                                                                                        |
| ------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------- |
| Sending email, Teams or Slack messages, Jira writes, calendar changes    | Always a draft card or a per-call card that needs an explicit approval click, even when every other permission for the app is Always allow. |
| Raw Rovo or MCP Jira writes, gated MCP writes                            | Parked as approval drafts.                                                                                                                  |
| Payments, fetching a URL with a very long path or query                  | Refused, no card.                                                                                                                           |
| Fetching a private-network address                                       | The website card, like any other site.                                                                                                      |
| Connecting an MCP server, testing or signing in from the extension setup | A card for each call that shows the command or address. A saved credential is never shown.                                                  |
| Recorder consent, marketplace digest consent                             | Use their own consent cards.                                                                                                                |

## Auto approve

Each chat is in **Auto approve** (the default) or **Ask first**. Shift+Tab in the message box, or the switch above it, changes the mode. In Auto approve, the approve button of an allowed card fills over 5 seconds and then presses itself. Deny or Cancel stops it, and hover or keyboard focus pauses it. The server approves nothing, so a run with no page to draw the card (scheduled, background, phone chat) waits as before.

Settings → Access → Auto approve holds one list of what may count down. Anything not listed asks, and `tests/test_auto_approve.py` fails when a category or per-call tool has no entry.

| Kind                              | Default | What a countdown allows |
| --------------------------------- | ------- | ----------------------- |
| Look things up in your apps       | Allow   | This tab (see below)    |
| Change things only you see        | Allow   | This request            |
| Open websites                     | Allow   | This request            |
| Run Python in the sandbox         | Allow   | This tab                |
| Run commands in the sandbox       | Allow   | This tab                |
| Switch models if one fails        | Allow   | This tab                |
| Change shared pages and files     | Ask     | This request            |
| Give code more folders or network | Ask     | This request            |
| Changes that can't be undone      | Ask     | This request            |
| Schedule tasks                    | Ask     | This request            |
| Sending messages and invites      | Locked  | Never                   |
| Jira changes                      | Locked  | Never                   |
| GitHub and Confluence changes     | Locked  | Never                   |
| Connected tools that may send     | Locked  | Never                   |
| Controlling the browser           | Locked  | Never                   |
| Running outside the sandbox       | Locked  | Never                   |
| Connecting servers and extensions | Locked  | Never                   |

A card waits, and says why, when:

- the list says Ask for it;
- it is a website, or code asking for the network, and the chat has read private data;
- it is a lookup on a connected (MCP) server and the chat has read private data, because the server receives the request;
- it is code asking for the network together with a folder;
- it is a new scheduled task and the chat has read private data;
- it is Python or a shell command while the code sandbox is off.

A countdown on a connected server's lookup allows that one request, not the tab. The server's answer counts as private data, so the next lookup waits for a click; "Allow for this tab" and "Always allow" pressed by you still cover it.

Private data means the result of any tool that can return something of the user's, plus attachments, pinned pages, restored or forked history, task results and messages added from outside the chat. A countdown's approval of network access that has not been used yet is dropped once the chat reads private data.

Switching a chat to Ask first stops its countdowns. It also takes back what countdowns approved in that chat and have not used; your own clicks and "Always allow" rules stay. Setting a row to Ask in Settings does not take back what a countdown already approved in an open chat.

The admin setting `auto_approve: deny` removes the switch and the countdown; a managed policy file that omits the key means `deny`. `persistent_permissions: deny` locks the list: your "Ask" choices are kept and your "Allow" changes are dropped.

## Rules that apply to everything

1. Check order: admin policy, then saved Always allow rule, then this-tab grant, then a card.
2. Always allow rules never apply to background runs, which keep their existing restrictions. A call that asks every time is refused in a background run, because nobody is there to approve it; a tool that only stages an approval draft still works. Some of these are saved instead and run only if you approve them within 7 days: a file move or copy (saved as a copy, so the original stays), a Confluence page change, and an upload, deck, document, notebook or text file change that other people see. A saved shell set applies to scheduled runs as it did before. Browser control that would need a click is refused the same way. A run that could not do something it needed for one of these reasons ends as Needs you, not as done.
3. The admin setting `persistent_permissions: deny` hides Always allow everywhere and ignores saved rules. The admin setting `saved_permissions` also controls saved shell sets.
4. A card only appears in the tab that asked. A card for another tab waits for that tab.
5. Removing a rule in Settings takes effect on the next call, with no refresh.
6. Each tool call let through by a saved rule is recorded in turn telemetry as `approval=saved`, with category names only. No paths, hosts or content are recorded.

## Built-in tools and their action types

The tables list every built-in tool of the connected apps. The tool names in `web/permissions/actions.py` are the source of truth, and the test fails when a built-in tool is missing from it.

### Outlook mail

| Action type                | Tools                                            |
| -------------------------- | ------------------------------------------------ |
| Read                       | `get_email_detail`, `read_email`, `search_email` |
| Write to private           | `email_open_compose`                             |
| Not reversible, draft card | `forward_email`, `reply_email`, `send_email`     |

### Outlook calendar

| Action type                     | Tools                                                                                                                    |
| ------------------------------- | ------------------------------------------------------------------------------------------------------------------------ |
| Read                            | `check_availability`, `find_meeting_times`, `get_calendar_event_detail`, `read_calendar`, `show_availability_grid`       |
| Not reversible, draft card      | `draft_calendar_event`                                                                                                   |
| Not reversible, asks every time | `add_calendar_attendees`, `create_ooo_event`, `delete_calendar_event`, `respond_calendar_event`, `update_calendar_event` |

### Outlook contacts

| Action type                     | Tools             |
| ------------------------------- | ----------------- |
| Read                            | `search_contacts` |
| Write to private                | `create_contact`  |
| Not reversible, asks every time | `delete_contact`  |

### The people directory

| Action type | Tools                                 |
| ----------- | ------------------------------------- |
| Read        | `get_person_profile`, `search_people` |

### Microsoft Teams

| Action type                | Tools                                                                                                                                                                                                                                                |
| -------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Read                       | `find_meeting_transcripts`, `get_meeting_transcript_full`, `get_meeting_transcript_header`, `get_meeting_transcript_range`, `get_meeting_transcript_speaker`, `list_teams`, `read_channel_messages`, `read_teams_chats`, `search_meeting_transcript` |
| Write to private           | `save_meeting_transcript`, `teams_open_compose`                                                                                                                                                                                                      |
| Not reversible, draft card | `send_teams_message`                                                                                                                                                                                                                                 |

### SharePoint and OneDrive

| Action type                  | Tools                                                                                                                                                                                                                                                  |
| ---------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Read                         | `download_onedrive_file`, `get_onedrive_item`, `list_onedrive_files`, `list_sharepoint_drives`, `list_sharepoint_files`, `list_sharepoint_sites`, `read_onedrive_file`, `resolve_teams_attachment`, `search_onedrive_files`, `search_sharepoint_sites` |
| Write to public (reversible) | `copy_onedrive_file`, `move_onedrive_file` (within one drive; across drives not reversible, asks every time)                                                                                                                                           |

### OneNote

| Action type                  | Tools                                                                                                                 |
| ---------------------------- | --------------------------------------------------------------------------------------------------------------------- |
| Read                         | `find_onenote_notebook`, `list_onenote_notebooks`, `list_onenote_pages`, `list_onenote_sections`, `read_onenote_page` |
| Write to private             | `create_onenote_notebook`, `create_onenote_page`, `create_onenote_section` (without `site_id`), `pin_onenote_page`    |
| Write to public (reversible) | `update_onenote_page`, and the three create tools with a `site_id`                                                    |

### Jira

| Action type                | Tools                                                                                                                                                                                                                          |
| -------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Read                       | `jira_get`, `jira_get_epic_children`, `jira_get_issue`, `jira_get_issue_links`, `jira_get_project_meta`, `jira_list_fields`, `jira_list_link_types`, `jira_search`, `jira_search_user`, `jira_show_issues`, `list_jira_issues` |
| Write to private           | `jira_open_create_form`, `jira_stage_teams_attachment`, `jira_stage_teams_image`, `jira_update_form_fields`                                                                                                                    |
| Not reversible, draft card | `jira_add_comment`, `jira_add_remote_link`, `jira_add_watcher`, `jira_create_issue`, `jira_link_issues`, `jira_mutate`, `jira_stage_attachment`, `jira_transition`, `jira_unlink_issues`, `jira_update_issue`                  |

### Confluence

| Action type                     | Tools                                                                                                                                                                                      |
| ------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Read                            | `confluence_show_pages`, `get_confluence_child_pages`, `get_confluence_edit_context`, `get_confluence_page_outline`, `list_confluence_spaces`, `read_confluence_page`, `search_confluence` |
| Write to private                | `confluence_open_create_form`, `confluence_open_edit_form`                                                                                                                                 |
| Not reversible, asks every time | `create_confluence_page`, `patch_confluence_page`, `update_confluence_page`                                                                                                                |

### Slack

| Action type                | Tools                                                                                                                                                  |
| -------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Read                       | `slack_read_channel`, `slack_read_thread`, `slack_read_user_profile`, `slack_search_channels`, `slack_search_public_and_private`, `slack_search_users` |
| Not reversible, draft card | `slack_send_message`                                                                                                                                   |

### GitHub

| Action type                     | Tools                                                                                                                                                                                                                         |
| ------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Read                            | `github_get_issue`, `github_get_pr`, `github_list_issues`, `github_list_my_issues`, `github_list_my_prs`, `github_list_my_repos`, `github_list_review_requests`, `github_search_code`, `github_search_repos`, `github_whoami` |
| Not reversible, asks every time | `github_add_issue_comment`, `github_create_issue`, `github_gh`                                                                                                                                                                |
