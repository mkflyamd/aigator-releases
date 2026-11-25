# AI Gator sidebar

`aigator-sidebar` is AI Gator's context sidebar as a React component that any web app can mount: the list of connected apps, browse and search inside one app, and pinned items with a "use in this chat" switch.

It does not need the AI Gator desktop shell or backend. The host application supplies the data, keeps the pins, and decides what "use in this chat" means. The component makes no network request of its own.

The AI Gator desktop app does not use this package yet. Its own sidebar (`web/static/third-pane.js`) is unchanged; see [What stays in the desktop sidebar](#what-stays-in-the-desktop-sidebar).

## Use it in a host app

Requirements: React 19 (peer dependency), an ESM-aware bundler, Node 22+ to build. Checked with Next.js 16 (App Router).

The package is not published to npm. Take it from this repository, for example as a git submodule pinned to a release tag, then build it and install the packed result:

```bash
git submodule add https://github.com/mkflyamd/aigator-releases vendor/aigator
cd vendor/aigator/sidebar
npm ci && npm run build
npm pack --pack-destination ../..     # writes vendor/aigator-sidebar-<version>.tgz
cd -
npm install ./vendor/aigator-sidebar-<version>.tgz
```

Install the packed file, not the folder. Installing the folder links to it, and the folder has its own copy of React for its tests; two copies of React in one page break hooks.

If the host type-checks every `.ts` file in its tree (Next.js does), exclude `vendor` in the host's `tsconfig.json`.

Then render it. The file that builds the `data` and `pins` objects must be a client component (`'use client'` in Next.js):

```tsx
'use client';
import { useState } from 'react';
import { AIGatorSidebar, itemKey, type SidebarData, type SidebarPins } from 'aigator-sidebar';

const data: SidebarData = {
  listSources: () => api('/sources'),
  search: (source, query, { signal } = {}) =>
    api(`/sources/${source}/items?q=${query}`, { signal }),
  getItem: (source, id, { signal } = {}) => api(`/sources/${source}/items/${id}`, { signal }),
};

export function ContextPanel() {
  // The chips in the host's message box. The sidebar's switches mirror this list.
  const [inUse, setInUse] = useState<string[]>([]);

  const pins: SidebarPins = {
    getPins: () => api('/pins'),
    onPin: (item) => api('/pins', { method: 'POST', body: JSON.stringify(item) }),
    onUnpin: (item) => api(`/pins/${itemKey(item)}`, { method: 'DELETE' }),
    onToggleUse: (item, on) =>
      setInUse((keys) =>
        on ? [...keys, itemKey(item)] : keys.filter((key) => key !== itemKey(item)),
      ),
  };

  return <AIGatorSidebar data={data} pins={pins} inUse={inUse} style={{ width: 360 }} />;
}
```

`api` stands for the host's own request helper: its `fetch`, its sign-in, its base URL. On the server the component renders an empty `<div>`; the content appears in the browser.

`npm run demo` in this folder starts a small host page that does all of this with in-memory data (`demo/main.tsx`).

## The host interface

### Items and sources

```ts
interface SidebarItem {
  source: string; // id of the app it belongs to
  id: string; // unique within that app
  label: string;
  url?: string; // only http(s) links are offered to the user
  meta?: Record<string, unknown>; // host data; never read, handed back unchanged
  subtitle?: string; // optional second line
  group?: string; // optional section heading in a list
}

interface SidebarSource {
  id: string;
  label: string;
  connected: boolean; // false: listed, but cannot be opened
  icon?: string; // image URL; default is the first letter of the label
  searchable?: boolean; // default true
  searchPlaceholder?: string;
}
```

`itemKey(item)` returns `<source>::<id>`, the identity of an item across apps. Pins and "in use" state are keyed by it.

### `data`: what the sidebar shows

| Method                            | Returns                      | Called                                                                 |
| --------------------------------- | ---------------------------- | ---------------------------------------------------------------------- |
| `listSources(options?)`           | `Promise<SidebarSource[]>`   | On mount, on refresh, and when a connect finishes.                     |
| `search(source, query, options?)` | `Promise<SidebarItem[]>`     | When an app is opened (`query` is `''`: browse) and as the user types. |
| `getItem(source, id, options?)`   | `Promise<SidebarItemDetail>` | When an item is opened.                                                |

`SidebarItemDetail` is a `SidebarItem` plus `fields?: { label, value }[]` and `body?: string`. Both are shown as plain text; the sidebar renders no HTML or Markdown from the host.

`options.signal` is an `AbortSignal`. It is aborted when the answer is no longer needed (the user typed again, left the view, or the component unmounted). Passing it to `fetch` is optional; late answers are ignored either way.

A rejected promise is shown as an error with a "Try again" button, using the error's `message`.

### `pins`: the host owns the pins

| Method                   | Meaning                                                                                      |
| ------------------------ | -------------------------------------------------------------------------------------------- |
| `getPins(options?)`      | The current pins. Called on mount, after every pin or unpin, and when `contextKey` changes.  |
| `onPin(item)`            | The user pinned `item`. May return a promise. Reject or throw to undo it and show the error. |
| `onUnpin(item)`          | The user unpinned `item`. Same rules.                                                        |
| `onToggleUse?(item, on)` | The user switched "use in this chat". Leave it out and the sidebar shows no switch.          |

The sidebar shows a pin at once, calls the host, and then asks `getPins()` again, so the list always ends up as the host has it.

If pins are kept per chat (or per tab), pass the chat's identity as `contextKey`. When it changes, the sidebar drops the pins it shows at once and asks `getPins()` again, so the host does not have to call `refresh()` on every switch and nothing can be unpinned against the wrong chat.

### "Use in this chat"

The host owns this state too. Pass it as `inUse`, a list of `itemKey` values. Two rules keep the switch and the chip in the host's message box in agreement:

1. The sidebar never changes a switch by itself. A click calls `onToggleUse(item, on)` and nothing else; the switch moves when the host passes a new `inUse`.
2. Unpinning an item that is in use first calls `onToggleUse(item, false)`, then `onUnpin(item)`.

`onToggleUse` must be idempotent. Until the host passes the new `inUse`, a second click sends the same call again, and rule 2 can send `false` for an item the host has already dropped. Turning on what is on, or off what is off, must change nothing.

Hosts that do not keep this in React state can use the `ref` instead of the prop: `ref.current.setInUse(keys)`. If the `inUse` prop is set, it wins.

### Other props

| Prop                 | Type                                       | Meaning                                                                                                                                                                                                   |
| -------------------- | ------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `contextKey`         | `string \| number`                         | Identity of the chat the pins belong to. A change drops the pins on screen and reads them again.                                                                                                          |
| `ref`                | `Ref<SidebarHandle>`                       | `{ setInUse(keys), refresh() }`. `refresh()` asks the host again for sources and pins.                                                                                                                    |
| `theme`              | `'auto' \| 'light' \| 'dark'`              | `'auto'` (default) follows the device.                                                                                                                                                                    |
| `title`              | `string`                                   | Heading of the panel. Default `Context`.                                                                                                                                                                  |
| `headerActions`      | `ReactNode`                                | Host controls for the header, between the heading and Refresh.                                                                                                                                            |
| `onClose`            | `() => void`                               | Adds a Close button at the end of the header.                                                                                                                                                             |
| `onConnect`          | `(source: SidebarSource) => unknown`       | The user asked to connect an app. Without it there is no Connect button. Sign-in is the host's job. Return a promise and the sidebar re-reads the apps when it settles; a rejection is shown as an error. |
| `onOpenUrl`          | `(url: string, item: SidebarItem) => void` | Called instead of opening a new tab when the user follows an item's link.                                                                                                                                 |
| `className`, `style` |                                            | For the outer element: size and position.                                                                                                                                                                 |
| `styleNonce`         | `string`                                   | CSP nonce for the `<style>` fallback (see below).                                                                                                                                                         |

`headerActions` is shown through a slot: it stays in the page's own DOM, as a child of the outer element, so the page's styles apply to it and the sidebar's do not. Style it as you would anywhere else in the host. With `headerActions` and `onClose` the sidebar's header can be the only header.

If `onConnect` returns nothing, call `ref.current.refresh()` when the sign-in is over.

The `data` and `pins` objects may be new on every render; the sidebar does not ask again because of that.

## Styles

All content is rendered in a shadow root on the outer `<div>`. That choice, instead of a class prefix, is what makes the isolation hold in both directions:

- The sidebar's rules cannot match anything on the page.
- Page rules cannot match anything in the sidebar. A class prefix only prevents name clashes; a host reset such as `button { … }` or `* { … }` would still restyle a prefixed component.
- Custom properties do cross the boundary, so theming still works.

Text properties that inherit across the boundary (font, colour, letter spacing, …) are set on the root, so page typography does not come in either.

Set any of these on the component or on any ancestor:

| Variable                            | Light default  | Dark default |
| ----------------------------------- | -------------- | ------------ |
| `--aigator-sidebar-bg`              | `#ffffff`      | `#111827`    |
| `--aigator-sidebar-surface`         | `#eef2f7`      | `#1a2332`    |
| `--aigator-sidebar-border`          | `#cbd5e1`      | `#2a4a6b`    |
| `--aigator-sidebar-text`            | `#0f172a`      | `#dbeafe`    |
| `--aigator-sidebar-text-muted`      | `#475569`      | `#8fa9c9`    |
| `--aigator-sidebar-accent`          | `#15803d`      | `#4ade80`    |
| `--aigator-sidebar-on-accent`       | `#ffffff`      | `#052e16`    |
| `--aigator-sidebar-danger`          | `#b91c1c`      | `#f87171`    |
| `--aigator-sidebar-switch-track`    | `#64748b`      | `#64748b`    |
| `--aigator-sidebar-switch-track-on` | the accent     | the accent   |
| `--aigator-sidebar-switch-knob`     | `#ffffff`      | `#0b1220`    |
| `--aigator-sidebar-radius`          | `8px`          | `8px`        |
| `--aigator-sidebar-font`            | system UI font | same         |
| `--aigator-sidebar-font-size`       | `14px`         | `14px`       |

The switch has its own three variables (track when off, track when on, knob) and does not use the background or border colour, so it stays visible on a transparent panel or with a hairline border.

Dark mode: `theme="auto"` follows `prefers-color-scheme`. A host with its own switch passes `theme="dark"` or `theme="light"`. A variable the host sets applies in both modes, so a host that sets colours should set them per mode in its own CSS.

The stylesheet is attached as a constructable stylesheet, which a Content Security Policy without `'unsafe-inline'` allows. Browsers without that feature get a `<style>` element in the shadow root; pass `styleNonce` if the policy needs one.

## AI Gator as a host

`aigator-sidebar/aigator` implements `data` and `pins` on top of AI Gator's local backend, as the reference host and as the way AI Gator's own page can adopt the component:

```tsx
import { createAIGatorHost } from 'aigator-sidebar/aigator';

const { data, pins } = createAIGatorHost({
  fetch: window.fetch, // AI Gator's page: already adds the CSRF header
  contextId: () => activeTabId, // pins are kept per chat tab
});

<AIGatorSidebar data={data} pins={pins} contextKey={activeTabId} />;
```

Pass the same tab id as `contextKey`, so the sidebar reads the pins of the new tab when the user switches.

- Apps: Jira, Confluence, Outlook mail, OneDrive, Teams. Each is browsed and searched through the routes the desktop sidebar already uses.
- Pins: read and written through `/api/context/pin*`, with the same `source`, `id`, `label` and `meta` the desktop sidebar stores. A pin made in one shows up in the other.
- It sends nothing until the sidebar asks. It reads connection status from `/api/auth/status`, `/api/config/jira/status` and `/api/config/confluence/status`. It does not read `/api/config`, fetch a CSRF token or start a sign-in.
- OneDrive: AI Gator may store a pin under another id than the list row it was pinned from. The adapter keeps showing it under the row's id and uses the stored id to open and unpin it. A file that cannot be looked up (the recent list does not say which drive it is on) is shown with what the list said about it.
- `onToggleUse` is left to the page, because it belongs to the composer.

`AIGATOR_URL=http://127.0.0.1:8003 npm run demo` shows the demo host with this adapter against a running backend.

## Changes from the starting contract

The component was specified as `listSources()`, `search(source, query)`, `getItem(source, id)`, `getPins()`, `onPin(item)`, `onUnpin(item)`, `setInUse(ids)`, `onToggleUse(item, on)` and the item shape `{ source, id, label, url, meta }`. What changed and why:

| Change                                                                                                                        | Why                                                                                                                                     |
| ----------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| Two objects, `data` and `pins`, instead of eight loose props.                                                                 | A host can take the data from one place and keep the pins in another. The AI Gator adapter returns exactly these two.                   |
| `setInUse(ids)` is the `inUse` prop first, and `ref.setInUse(keys)` second.                                                   | In React the natural form of "the host tells the panel" is a prop. The method stays for hosts whose composer is not React state.        |
| In-use entries are `itemKey` values (`source::id`), not bare ids.                                                             | Ids are only unique within an app.                                                                                                      |
| `search` and `getItem` (and `listSources`, `getPins`) take an optional `{ signal }`.                                          | Typing sends a query per pause; the host can cancel the ones that no longer matter.                                                     |
| An empty `query` means browse.                                                                                                | One method covers the list shown on opening an app and the search.                                                                      |
| `url` and `meta` are optional; `subtitle` and `group` were added.                                                             | Mail and chats have no link. Lists need a second line, and Jira's own view is sectioned.                                                |
| `getItem` returns the item plus `fields` and `body`.                                                                          | The open item needs something to show; plain text only, so host data cannot inject markup.                                              |
| `onToggleUse` is optional. `contextKey`, `headerActions`, `onClose`, `onConnect`, `onOpenUrl` and `ref.refresh()` were added. | Sign-in, link handling and the header's own controls come from the host; pins can be per chat; the host needs a way to say "ask again". |

## What stays in the desktop sidebar

This package is the part of the sidebar that a host needs to pick context for a chat. Everything else is still only in `web/static/third-pane.js`:

- Reading and writing conversations: Teams threads, channels, reactions, presence, replies, new chats; Slack; mail compose, reply and forward; rich HTML rendering of mail and pages.
- Changing things in an app: Jira create, transition, assign, comment; Confluence create and edit; OneDrive upload, rename, delete, new folder.
- Views with no list-and-item shape: Calendar, the OneDrive folder and site browser, the Confluence space tree, OneNote, GitHub, meeting transcripts.
- Everything tied to the Electron shell: native app panes, pin buttons injected into those apps, window layout and drag handles.
- List conveniences: cached lists, paging, keyboard navigation between rows, context menus, resizable columns.

Also not in this version: translations of the built-in labels, paging of results, and Slack, OneNote, Calendar and GitHub in the AI Gator adapter (their pins are listed, but cannot be opened).

## Develop

```bash
npm ci
npm run typecheck
npm test                                      # vitest + jsdom
AIGATOR_URL=http://127.0.0.1:8003 npm test    # also runs the adapter against that backend
npm run build                                 # dist/: ESM + type declarations
npm run demo                                  # host demo; prints its address
npm run format                                # prettier, same version as the repository's hook
```
