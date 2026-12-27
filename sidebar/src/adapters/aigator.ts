// AI Gator as a host: `data` and `pins` for <AIGatorSidebar>, built on the routes AI Gator's local
// backend already serves and on its pin store (`/api/context/pin*`). It shows how AI Gator's own
// page can adopt the component, and it is the reference for writing another host.
//
// It makes no request until the sidebar asks for something, never reads `/api/config`, and never
// fetches a CSRF token: requests go through the `fetch` it is given. AI Gator's page passes
// `window.fetch`, which already adds the CSRF header to the calls that need it.

import type {
  RequestOptions,
  SidebarData,
  SidebarItem,
  SidebarItemDetail,
  SidebarPins,
  SidebarSource,
} from '../types.js';

export type AIGatorSourceId = 'jira' | 'confluence' | 'email' | 'onedrive' | 'teams';

export interface AIGatorHostOptions {
  /** The fetch to use for every request. */
  fetch: typeof globalThis.fetch;
  /** Origin of the AI Gator backend, without a trailing slash. Default: the page's own origin. */
  baseUrl?: string;
  /** The chat tab the pins belong to (`context_id`). A function is read on every call. */
  contextId?: string | (() => string);
  /** Which apps to offer, in this order. Default: all of them. */
  sources?: readonly AIGatorSourceId[];
}

export interface AIGatorHost {
  data: SidebarData;
  /** Add `onToggleUse` yourself: what "use in this chat" does belongs to the page's composer. */
  pins: SidebarPins;
}

type Json = Record<string, unknown>;

const SOURCES: Record<AIGatorSourceId, { label: string; icon: string }> = {
  jira: { label: 'Jira', icon: 'jira.svg' },
  confluence: { label: 'Confluence', icon: 'confluence.svg' },
  email: { label: 'Outlook', icon: 'outlook.svg' },
  onedrive: { label: 'OneDrive', icon: 'onedrive.svg' },
  teams: { label: 'Teams', icon: 'teams.svg' },
};
const ALL_SOURCES = Object.keys(SOURCES) as AIGatorSourceId[];

const JIRA_SECTIONS: ReadonlyArray<[key: string, heading: string]> = [
  ['assigned', 'Assigned to me'],
  ['reported', 'Reported by me'],
  ['watched', 'Watching'],
  ['recent', 'Recently updated'],
];
const ISSUE_KEY = /^[A-Za-z][A-Za-z0-9_]*-\d+$/;
const BODY_LIMIT = 6000;
const THREAD_MESSAGES = 20;

function text(value: unknown): string {
  return typeof value === 'string' ? value : value == null ? '' : String(value);
}

function list(value: unknown): Json[] {
  return Array.isArray(value) ? (value as Json[]) : [];
}

function joined(parts: unknown[], separator = ' · '): string | undefined {
  const present = parts.map(text).filter(Boolean);
  return present.length ? present.join(separator) : undefined;
}

function when(value: unknown): string {
  const raw = text(value);
  if (!raw) return '';
  const date = new Date(raw);
  if (Number.isNaN(date.getTime())) return raw;
  return date.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' });
}

function clip(value: string): string {
  const tidy = value
    .replace(/[ \t]+\n/g, '\n')
    .replace(/\n{3,}/g, '\n\n')
    .trim();
  return tidy.length > BODY_LIMIT ? `${tidy.slice(0, BODY_LIMIT)}…` : tidy;
}

/** Text of an HTML fragment. The sidebar shows plain text only, so markup never reaches the page. */
export function htmlToText(html: string): string {
  if (!html) return '';
  if (typeof DOMParser === 'undefined') return clip(html.replace(/<[^>]*>/g, ' '));
  // A parsed document is inert: its scripts do not run and its images are not fetched.
  const doc = new DOMParser().parseFromString(html, 'text/html');
  doc.querySelectorAll('script, style, template').forEach((node) => node.remove());
  doc.querySelectorAll('br').forEach((node) => node.replaceWith('\n'));
  doc
    .querySelectorAll('p, div, li, tr, h1, h2, h3, h4, h5, h6, blockquote, pre')
    .forEach((node) => node.append('\n'));
  return clip(doc.body.textContent ?? '');
}

function fields(pairs: Array<[label: string, value: unknown]>): SidebarItemDetail['fields'] {
  return pairs
    .map(([label, value]) => ({ label, value: text(value) }))
    .filter((field) => field.value);
}

/** Search text as JQL: an issue key finds that issue, anything else is a text search. */
function jiraQuery(query: string): string {
  if (ISSUE_KEY.test(query)) return `key = "${query.toUpperCase()}"`;
  const quoted = query.replace(/\\/g, '\\\\').replace(/"/g, '\\"');
  return `text ~ "${quoted}" ORDER BY updated DESC`;
}

function jiraItem(issue: Json, group?: string): SidebarItem {
  const key = text(issue.key);
  const url = text(issue.url);
  const item: SidebarItem = {
    source: 'jira',
    id: key,
    label: joined([key, issue.summary], ': ') ?? key,
    meta: { url, priority: text(issue.priority) },
  };
  if (url) item.url = url;
  const subtitle = joined([issue.status, issue.priority]);
  if (subtitle) item.subtitle = subtitle;
  if (group) item.group = group;
  return item;
}

function confluenceItem(page: Json): SidebarItem {
  const url = text(page.url);
  const item: SidebarItem = {
    source: 'confluence',
    id: text(page.id),
    label: text(page.title) || '(untitled)',
    meta: { url, space: text(page.space) },
  };
  if (url) item.url = url;
  if (page.space) item.subtitle = text(page.space);
  return item;
}

function emailItem(message: Json): SidebarItem {
  const item: SidebarItem = {
    source: 'email',
    id: text(message.id),
    label: text(message.subject) || '(no subject)',
    meta: { from: text(message.from_name) },
  };
  const subtitle = joined([message.from_name || message.from_email, when(message.received_at)]);
  if (subtitle) item.subtitle = subtitle;
  return item;
}

function driveItem(file: Json): SidebarItem {
  const url = text(file.web_url);
  const name = text(file.name);
  const item: SidebarItem = {
    source: 'onedrive',
    id: text(file.id),
    label: name || '(unnamed)',
    meta: { file_path: text(file.path) || name, web_url: url, drive_id: text(file.drive_id) },
  };
  if (url) item.url = url;
  const subtitle = when(file.modified);
  if (subtitle) item.subtitle = subtitle;
  return item;
}

function chatItem(chat: Json): SidebarItem {
  const item: SidebarItem = {
    source: 'teams',
    id: text(chat.id),
    label: text(chat.topic) || 'Chat',
    meta: { type: text(chat.chat_type) || 'chat' },
  };
  const subtitle = joined([chat.last_sender, htmlToText(text(chat.last_message))], ': ');
  if (subtitle) item.subtitle = subtitle;
  return item;
}

/** A stored pin (`{source, id, label, meta}`) as a sidebar item. */
function pinItem(pin: Json): SidebarItem {
  const meta = (pin.meta && typeof pin.meta === 'object' ? pin.meta : {}) as Json;
  const item: SidebarItem = {
    source: text(pin.source),
    id: text(pin.id),
    label: text(pin.label) || text(pin.id),
    meta,
  };
  const url = text(meta.url) || text(meta.web_url);
  if (url) item.url = url;
  return item;
}

function unique(items: SidebarItem[]): SidebarItem[] {
  const seen = new Set<string>();
  return items.filter((item) => {
    if (!item.id || seen.has(item.id)) return false;
    seen.add(item.id);
    return true;
  });
}

const key = (source: string, id: string) => `${source}::${id}`;
const KNOWN_LIMIT = 500;

export function createAIGatorHost(options: AIGatorHostOptions): AIGatorHost {
  // Called as a plain function: `window.fetch` throws when invoked as a method of another object.
  const doFetch = options.fetch;
  const base = (options.baseUrl ?? '').replace(/\/+$/, '');
  const wanted = options.sources ?? ALL_SOURCES;

  const contextId = () => {
    const id = typeof options.contextId === 'function' ? options.contextId() : options.contextId;
    return id || 'default';
  };
  const withContext = (path: string) =>
    `${path}${path.includes('?') ? '&' : '?'}context_id=${encodeURIComponent(contextId())}`;

  async function request(path: string, init: RequestInit = {}): Promise<unknown> {
    const response = await doFetch(`${base}${path}`, {
      ...init,
      headers: { Accept: 'application/json', ...init.headers },
    });
    const body: unknown = await response.json().catch(() => null);
    if (!response.ok) {
      const detail = body && typeof body === 'object' ? (body as Json).detail : null;
      throw new Error(
        typeof detail === 'string' && detail
          ? detail
          : `AI Gator answered ${response.status} for ${path.split('?')[0]}.`,
      );
    }
    return body;
  }
  const get = async (path: string, signal?: AbortSignal) =>
    ((await request(path, signal ? { signal } : {})) ?? {}) as Json;
  const send = (method: string, path: string, body?: unknown, signal?: AbortSignal) =>
    request(path, {
      method,
      ...(body === undefined
        ? {}
        : { body: JSON.stringify(body), headers: { 'Content-Type': 'application/json' } }),
      ...(signal ? { signal } : {}),
    });

  async function find(source: string, query: string, signal?: AbortSignal): Promise<SidebarItem[]> {
    const q = encodeURIComponent(query);
    switch (source as AIGatorSourceId) {
      case 'jira': {
        if (query) {
          const path = `/api/jira/filter-issues?jql=${encodeURIComponent(jiraQuery(query))}`;
          const found = await get(withContext(path), signal);
          return list(found.issues).map((issue) => jiraItem(issue));
        }
        const work = await get(withContext('/api/jira/my-work'), signal);
        return JIRA_SECTIONS.flatMap(([section, heading]) =>
          list(work[section]).map((issue) => jiraItem(issue, heading)),
        );
      }
      case 'confluence': {
        const found = query
          ? ((await send(
              'POST',
              '/api/confluence/search',
              { query, scope: 'pages' },
              signal,
            )) as Json)
          : await get('/api/confluence/recent-pages', signal);
        return list(found?.pages).map(confluenceItem);
      }
      case 'email': {
        const path = query ? `/api/email/search?q=${q}&top=25` : '/api/email/inbox?top=25';
        return list((await get(path, signal)).messages).map(emailItem);
      }
      case 'onedrive': {
        const path = query ? `/api/onedrive/search?q=${q}` : '/api/onedrive/recent';
        return list((await get(path, signal)).items)
          .map(driveItem)
          .map(asPinned);
      }
      case 'teams': {
        const path = query ? `/api/teams/search?q=${q}` : '/api/teams/chats';
        return list((await get(path, signal)).chats).map(chatItem);
      }
      default:
        throw new Error(`AI Gator has no "${source}" app in this sidebar.`);
    }
  }

  // Items already handed to the sidebar. Two routes describe an item less fully than the list it
  // came from (a chat's name, a file's drive), so `getItem` fills the gap from here.
  const known = new Map<string, SidebarItem>();
  const remember = (items: SidebarItem[]) => {
    if (known.size > KNOWN_LIMIT) known.clear();
    for (const item of items) known.set(key(item.source, item.id), item);
    return items;
  };

  // OneDrive only. AI Gator looks the file up when it is pinned and may store the pin under
  // another id than the row it was pinned from. The sidebar must keep seeing one id per file, or
  // the row would offer "Pin" again. These translate between the row's id and the stored one.
  const rowIdOf = new Map<string, string>(); // stored id -> id the sidebar knows
  const storedIdOf = new Map<string, string>(); // id the sidebar knows -> stored id
  let drivePins: SidebarItem[] = [];
  /** A listed file that is already pinned under another id (same link) takes the pin's identity. */
  function asPinned(file: SidebarItem): SidebarItem {
    const pin = drivePins.find((entry) => entry.url && entry.url === file.url);
    return pin && pin.id !== file.id
      ? { ...file, id: pin.id, meta: { ...file.meta, ...pin.meta } }
      : file;
  }

  const data: SidebarData = {
    async listSources({ signal }: RequestOptions = {}): Promise<SidebarSource[]> {
      const needsMicrosoft = wanted.some((id) => id !== 'jira' && id !== 'confluence');
      const checks = await Promise.allSettled([
        needsMicrosoft ? get('/api/auth/status', signal) : Promise.resolve<Json>({}),
        wanted.includes('jira')
          ? get('/api/config/jira/status', signal)
          : Promise.resolve<Json>({}),
        wanted.includes('confluence')
          ? get('/api/config/confluence/status', signal)
          : Promise.resolve<Json>({}),
      ]);
      const failed = checks.find((check) => check.status === 'rejected');
      if (failed && checks.every((check) => check.status === 'rejected')) throw failed.reason;
      const [microsoft, jira, confluence] = checks.map((check) =>
        check.status === 'fulfilled' ? check.value : {},
      ) as [Json, Json, Json];

      const connected: Record<AIGatorSourceId, boolean> = {
        jira: jira.configured === true,
        confluence: confluence.configured === true,
        email: microsoft.authenticated === true,
        onedrive: microsoft.authenticated === true,
        teams: microsoft.teams_token_ok === true,
      };
      return wanted.map((id) => ({
        id,
        label: SOURCES[id].label,
        connected: connected[id],
        icon: `${base}/static/icons/${SOURCES[id].icon}`,
      }));
    },

    async search(source, query, options: RequestOptions = {}): Promise<SidebarItem[]> {
      return remember(unique(await find(source, query, options.signal)));
    },

    async getItem(source, id, { signal }: RequestOptions = {}): Promise<SidebarItemDetail> {
      const encoded = encodeURIComponent(id);
      const listed = known.get(key(source, id));
      switch (source as AIGatorSourceId) {
        case 'jira': {
          const issue = await get(withContext(`/api/jira/issue/${encoded}`), signal);
          return {
            ...jiraItem({ ...issue, key: id }),
            fields: fields([
              ['Type', issue.type],
              ['Status', issue.status],
              ['Priority', issue.priority],
              ['Assignee', issue.assignee],
              ['Reporter', issue.reporter],
              ['Updated', issue.updated],
            ]),
            body: clip(text(issue.description)),
          };
        }
        case 'confluence': {
          const page = await get(`/api/confluence/page/${encoded}`, signal);
          return {
            ...confluenceItem({ ...page, id }),
            fields: fields([
              ['Space', page.space],
              ['Last changed', when(page.last_modified)],
              ['Changed by', page.last_modifier],
            ]),
            body: htmlToText(text(page.body_view) || text(page.body_html)),
          };
        }
        case 'email': {
          const mail = await get(`/api/email/messages/${encoded}`, signal);
          const people = (value: unknown) =>
            joined(
              list(value).map((person) => person.name || person.email),
              ', ',
            );
          return {
            // Keep the id the sidebar asked for, so the open item still matches its pin.
            ...emailItem({ ...mail, id }),
            fields: fields([
              ['From', joined([mail.from_name, mail.from_email], ' — ')],
              ['To', people(mail.to)],
              ['Cc', people(mail.cc)],
              ['Received', when(mail.received_at)],
            ]),
            body: clip(text(mail.body_text)) || htmlToText(text(mail.body_html)),
          };
        }
        case 'onedrive': {
          const drive = text(listed?.meta?.drive_id);
          const path = `/api/onedrive/items/${encodeURIComponent(storedIdOf.get(id) ?? id)}`;
          try {
            const file = await get(
              drive ? `${path}?drive_id=${encodeURIComponent(drive)}` : path,
              signal,
            );
            return { ...listed, ...driveItem({ ...file, id, drive_id: drive }) };
          } catch (error) {
            // The recent list does not say which drive a file is on, so a file on a shared drive
            // cannot be looked up. What the list said about it is enough to show and open it.
            if (listed) return listed;
            throw error;
          }
        }
        case 'teams': {
          const thread = await get(
            `/api/teams/chats/${encoded}/messages?top=${THREAD_MESSAGES}`,
            signal,
          );
          const lines = list(thread.messages)
            .map((message) => {
              const said = htmlToText(text(message.body) || text(message.body_html));
              return said ? `${text(message.sender_name) || 'Someone'}: ${said}` : '';
            })
            .filter(Boolean);
          // The message route does not name the chat; that comes from the list it was opened from.
          return {
            ...(listed ?? { source: 'teams', id, label: 'Chat' }),
            body: clip(lines.join('\n\n')),
          };
        }
        default:
          throw new Error(`AI Gator cannot show "${source}" items in this sidebar yet.`);
      }
    },
  };

  const pins: SidebarPins = {
    async getPins({ signal }: RequestOptions = {}) {
      const stored = await request(withContext('/api/context/pins'), signal ? { signal } : {});
      const items = list(stored)
        .map(pinItem)
        .map((pin) => {
          const rowId = pin.source === 'onedrive' ? rowIdOf.get(pin.id) : undefined;
          return rowId ? { ...pin, id: rowId } : pin;
        });
      drivePins = items.filter((pin) => pin.source === 'onedrive');
      return remember(items);
    },
    async onPin(item) {
      const saved = await send('POST', '/api/context/pin', {
        source: item.source,
        id: item.id,
        label: item.label,
        meta: item.meta ?? {},
        context_id: contextId(),
      });
      const storedId = saved && typeof saved === 'object' ? text((saved as Json).id) : '';
      if (item.source === 'onedrive' && storedId && storedId !== item.id) {
        rowIdOf.set(storedId, item.id);
        storedIdOf.set(item.id, storedId);
      }
    },
    async onUnpin(item) {
      const storedId = (item.source === 'onedrive' && storedIdOf.get(item.id)) || item.id;
      const path = `/api/context/pin/${encodeURIComponent(item.source)}/${encodeURIComponent(storedId)}`;
      await send('DELETE', withContext(path));
      if (storedId !== item.id) {
        rowIdOf.delete(storedId);
        storedIdOf.delete(item.id);
      }
    },
  };

  return { data, pins };
}
