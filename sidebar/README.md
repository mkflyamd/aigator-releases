# AI Gator sidebar

`aigator-sidebar` is AI Gator's context sidebar as React components that any web app can mount:

- `AIGatorSidebar`: the list of connected apps, browse and search inside one app, an open item, and pinned items with a "use in this chat" switch.
- `AIGatorDock`: a slim vertical strip of app logos for the edge of the page, which opens the sidebar at the chosen app. With more apps than fit, it scrolls. The host can put content of its own at its foot.
- `AIGatorSidebarProvider`: reads the host once and feeds both.

They do not need the AI Gator desktop shell or backend. The host application supplies the data, keeps the pins, and decides what "use in this chat" means. The components make no network request of their own.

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

The package has one runtime dependency, [`marked`](https://github.com/markedjs/marked) (MIT), which npm installs with it. It is only loaded when a Markdown body is opened (see [Item bodies](#item-bodies)).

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

### With a dock

The dock and the panel are separate components, because a host places them in different parts of its layout: the strip stays at the edge, and the panel is mounted beside it only while something is open. The host keeps one piece of state, the open view, and passes it to both:

```tsx
'use client';
import { useState } from 'react';
import {
  AIGatorDock,
  AIGatorSidebar,
  AIGatorSidebarProvider,
  type DockView,
} from 'aigator-sidebar';

export function ChatPage({ chatId }: { chatId: string }) {
  const [view, setView] = useState<DockView | null>(null); // 'pins', { source: 'jira' } or closed

  return (
    <AIGatorSidebarProvider data={data} pins={pins} contextKey={chatId}>
      <Chat />
      {view && <AIGatorSidebar view={view} inUse={inUse} onClose={() => setView(null)} />}
      <AIGatorDock active={view} onSelect={setView} />
    </AIGatorSidebarProvider>
  );
}
```

- Choosing an app in the dock calls `onSelect({ source: id })`; choosing the pinned entry calls `onSelect('pins')`; choosing the entry that is already active calls `onSelect(null)`.
- The sidebar shows exactly the `view` it is given. Opening an item and going back from it happen inside it.
- The provider can sit anywhere above both. It calls `listSources()` and `getPins()` once, however often the panel is mounted, and a pin made in the panel shows on the dock's badge at once. Without a provider each component reads the host itself, so pass `data` and `pins` to each and expect two reads.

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
  icon?: string | SidebarThemedIcon | ReactElement | null; // the app's logo, see below
  searchable?: boolean; // default true
  searchPlaceholder?: string;
}

interface SidebarThemedIcon {
  light: string; // image URL for a light panel
  dark: string; // image URL for a dark panel
}
```

`itemKey(item)` returns `<source>::<id>`, the identity of an item across apps. Pins and "in use" state are keyed by it.

### Logos

Every place that names an app shows its logo: the list of apps, the dock, and each pinned row. `SidebarSource.icon` decides which:

| `icon`            | Shown                                                                                                                                                                     |
| ----------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| a string          | The image at that URL.                                                                                                                                                    |
| `{ light, dark }` | The image at `light` on a light panel and the one at `dark` on a dark panel. For marks in one colour, and for hosts that have a file per theme.                           |
| a React element   | The element, for example an inline `<svg>`. It is rendered inside the shadow root, where page styles do not reach, so give it its own colours and no class-based styling. |
| left out          | The built-in logo if the source `id` is `jira`, `confluence`, `outlook`, `email`, `teams`, `onedrive` or `slack`; otherwise the first letter of the label.                |
| `null`            | The first letter of the label, also for a well-known id.                                                                                                                  |

A `{ light, dark }` pair follows the `theme` of the component that shows it, the sidebar and the dock each by their own prop: `light` and `dark` as given, and with `theme="auto"` the device's `prefers-color-scheme`, also when that changes while the page is open. It follows the theme, not the colours: a host that makes an `auto` or `light` panel dark through the CSS variables passes `theme="dark"` as well.

```ts
{ id: 'notes', label: 'Notes', connected: true,
  icon: { light: '/logos/notes-black.svg', dark: '/logos/notes-white.svg' } }
```

An image that fails to load falls back to the next choice; for a pair that is the built-in logo or the letter, never the image for the other theme. Logos are decoration (`aria-hidden`); the app's name is always there as text or as the accessible name.

The built-in logos are the icon files the AI Gator desktop app ships in `web/static/icons`. They are read from there when the package is built (`scripts/build-logos.mjs`); the package keeps no copy of its own. They are trademarks of their owners (see [TRADEMARKS.md](../TRADEMARKS.md)); a host that would rather not show them sets `icon`.

### `data`: what the sidebar shows

| Method                            | Returns                      | Called                                                                 |
| --------------------------------- | ---------------------------- | ---------------------------------------------------------------------- |
| `listSources(options?)`           | `Promise<SidebarSource[]>`   | On mount, on refresh, and when a connect finishes.                     |
| `search(source, query, options?)` | `Promise<SidebarItem[]>`     | When an app is opened (`query` is `''`: browse) and as the user types. |
| `getItem(source, id, options?)`   | `Promise<SidebarItemDetail>` | When an item is opened.                                                |

`SidebarItemDetail` is a `SidebarItem` plus `fields?: { label, value }[]`, `body?: string` and `bodyFormat?: 'text' | 'markdown'`. Fields are shown as plain text.

### Item bodies

`body` is shown as plain text unless `getItem` returns `bodyFormat: 'markdown'`. A Markdown body is rendered: headings, emphasis and strikethrough, lists and task lists, links, inline code and code blocks, block quotes, rules and tables (CommonMark with the GitHub additions). Wide tables and code blocks scroll inside their own box.

Host text never becomes live markup, in either format:

- The Markdown is turned into React elements token by token; there is no HTML string and no `innerHTML`.
- Raw HTML in the text is shown as the characters it is. The one exception is `<br>`, which is a line break.
- Only `http:` and `https:` links become links. They open in a new tab or go through `onOpenUrl`, like the item's own link. Any other link keeps its words and loses the link.
- Images are not loaded; an image is shown as a link to it.

A backslash before a character makes it literal, as in any Markdown: `\*\*text\*\*` is shown as `**text**`, not as bold. If the host's text has such escapes where it meant formatting, it should remove them before passing the text on.

The renderer and `marked` are imported the first time a Markdown body is opened, so the host's bundler puts them in a chunk of their own (about 56 kB minified, 17 kB gzipped). If that chunk cannot be loaded, the body is shown as plain text.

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

| Prop                 | Type                                       | Meaning                                                                                                                                                                                                         |
| -------------------- | ------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `data`, `pins`       | `SidebarData`, `SidebarPins`               | Required, unless an `AIGatorSidebarProvider` above supplies them. Under a provider, `contextKey` is set on the provider too.                                                                                    |
| `contextKey`         | `string \| number`                         | Identity of the chat the pins belong to. A change drops the pins on screen and reads them again.                                                                                                                |
| `ref`                | `Ref<SidebarHandle>`                       | `{ setInUse(keys), refresh() }`. `refresh()` asks the host again for sources and pins.                                                                                                                          |
| `theme`              | `'auto' \| 'light' \| 'dark'`              | `'auto'` (default) follows the device.                                                                                                                                                                          |
| `view`               | `'home' \| 'pins' \| { source: string }`   | The root view to show: the pinned list and the apps, the pinned list alone, or one app. Left out, the sidebar starts at `'home'` and follows the person.                                                        |
| `onViewChange`       | `(view: SidebarView) => void`              | The person chose an app in the list of apps, or pressed Back from an app (`'home'`). With `view` set, nothing moves until the host passes the new one, and Back at the root is only offered when this is given. |
| `title`              | `string`                                   | Heading of the panel. Default `Context`.                                                                                                                                                                        |
| `headerActions`      | `ReactNode`                                | Host controls for the header, between the heading and Refresh.                                                                                                                                                  |
| `onClose`            | `() => void`                               | Adds a Close button at the end of the header.                                                                                                                                                                   |
| `onConnect`          | `(source: SidebarSource) => unknown`       | The user asked to connect an app. Without it there is no Connect button. Sign-in is the host's job. Return a promise and the sidebar re-reads the apps when it settles; a rejection is shown as an error.       |
| `onOpenUrl`          | `(url: string, item: SidebarItem) => void` | Called instead of opening a new tab when the user follows an item's link.                                                                                                                                       |
| `className`, `style` |                                            | For the outer element: size and position.                                                                                                                                                                       |
| `styleNonce`         | `string`                                   | CSP nonce for the `<style>` fallback (see below).                                                                                                                                                               |

`headerActions` is shown through a slot: it stays in the page's own DOM, as a child of the outer element, so the page's styles apply to it and the sidebar's do not. Style it as you would anywhere else in the host. With `headerActions` and `onClose` the sidebar's header can be the only header.

If `onConnect` returns nothing, call `ref.current.refresh()` when the sign-in is over.

The `data` and `pins` objects may be new on every render; the sidebar does not ask again because of that.

### `AIGatorSidebarProvider`

| Prop         | Type               | Meaning                                                           |
| ------------ | ------------------ | ----------------------------------------------------------------- |
| `data`       | `SidebarData`      | As above.                                                         |
| `pins`       | `SidebarPins`      | As above.                                                         |
| `contextKey` | `string \| number` | As above.                                                         |
| `children`   | `ReactNode`        | The host's tree; every sidebar and dock in it uses this provider. |

It renders nothing of its own.

### `AIGatorDock`

A vertical toolbar: one entry for the pinned list, with a count badge, then one logo per app.

| Prop                 | Type                                                   | Meaning                                                                                                                              |
| -------------------- | ------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------ |
| `data`, `pins`       | `SidebarData`, `SidebarPins`                           | Required, unless an `AIGatorSidebarProvider` above supplies them.                                                                    |
| `contextKey`         | `string \| number`                                     | As on the sidebar; under a provider, set it on the provider.                                                                         |
| `active`             | `'home' \| 'pins' \| { source: string } \| null`       | The view that is open in the host's panel. Its entry is marked. The dock marks nothing by itself.                                    |
| `onSelect`           | `(view: 'pins' \| { source: string } \| null) => void` | Required. The view to open, or `null` when the active entry was chosen again.                                                        |
| `onConnect`          | `(source: SidebarSource) => unknown`                   | Called when an app that is not connected is chosen; same contract as on the sidebar. Without it such an app cannot be activated.     |
| `side`               | `'left' \| 'right'`                                    | The edge of the page the dock sits on. The active mark and the name labels face the other way, towards the panel. Default `'right'`. |
| `label`              | `string`                                               | Accessible name of the toolbar. Default `Apps`.                                                                                      |
| `footer`             | `ReactNode`                                            | The host's own content at the foot of the dock, inside the capsule. See [The footer](#the-footer).                                   |
| `ref`                | `Ref<DockHandle>`                                      | `{ refresh() }`.                                                                                                                     |
| `theme`              | `'auto' \| 'light' \| 'dark'`                          | As on the sidebar.                                                                                                                   |
| `className`, `style` |                                                        | For the outer element: where the dock sits and how tall it may get. It is as wide as one icon plus padding.                          |
| `styleNonce`         | `string`                                               | As on the sidebar.                                                                                                                   |

- Each entry's accessible name is the app's name (`Pinned, 2 items` for the pinned list). The name is also shown in a label beside the dock, for the entry under the pointer or the one with keyboard focus.
- The active entry has `aria-pressed="true"`, a highlighted tile and a bar on the edge that faces the panel.
- An app that is not connected is faded and grey with a mark in the corner; its name says "not connected". Choosing it calls `onConnect`.
- Keyboard: the dock is one stop in the tab order. Arrow up and down, Home and End move between entries; Enter or Space activates. A `footer` is not an entry; see [The footer](#the-footer).

#### More apps than fit

The dock is as tall as its entries until it runs out of room. Then the apps scroll inside the capsule, and a faded edge shows where the list goes on. The pinned entry and its badge are not part of the scrolling list; they stay in place above it, and a `footer` stays in place below it.

- The wheel, touch and the keyboard scroll it. There is no scrollbar.
- An entry that gets keyboard focus is brought into view, clear of the faded edge.
- So is the active entry when the host changes `active`. Only the dock scrolls for that, never the page.

The room is what the host gives the outer element, which has `max-height: 100%`: the height of its container where that has one of its own (a full-height column, a stretched flex or grid cell), and the height of the viewport for a dock with `position: fixed`. Where the container has no height, or to keep a margin, set a `max-height`:

```tsx
<AIGatorDock
  style={{ position: 'fixed', right: 12, top: 72, maxHeight: 'calc(100vh - 84px)' }}
  active={view}
  onSelect={setView}
/>
```

The outer element is an `inline-flex` column. A host that sets its `display` keeps it a flex one (`flex` or `inline-flex`); as a block it cannot make the list shorter than its entries. With room for less than one app, one app still shows.

#### The name label

There is one label for the whole dock, level with its entry, on the side that faces the panel. It goes with whichever moved last, the pointer or the keyboard focus, and stays with its entry while the list scrolls.

It is drawn in the browser's top layer (the Popover API: Chrome and Edge 114, Safari 17, Firefox 125 and later). There, a container that clips (`overflow: hidden`) does not cut it off and nothing on the page covers it, so the dock can sit in any container. In an older browser the label is drawn beside the dock in the page, and a container that clips cuts it off; the entries keep their accessible names either way.

#### The footer

`footer` is content of the host's own at the foot of the dock: a mark, a help or a settings button. It is the last thing inside the capsule, under the apps and a divider like the one under the pinned entry, and centred as an entry is.

```tsx
<AIGatorDock
  active={view}
  onSelect={setView}
  footer={
    <button type="button" className="my-help" aria-label="About these apps" onClick={openHelp}>
      ?
    </button>
  }
/>
```

- It is not part of the scrolling list. With more apps than fit, the apps give way and scroll; the footer keeps its size and stays in view, as the pinned entry does.
- Like `headerActions` on the sidebar it is shown through a slot: it stays in the page's own DOM, as a child of the outer element, so the page's styles and event handlers apply to it and the dock's styles do not. Style it as you would anywhere else in the host. What it does not set itself it inherits from the dock, whose font and text colour are set on the outer element.
- Keep it no wider than an entry (the icon size plus 12px). A wider footer makes the capsule wider.
- It is not one of the dock's entries. Arrow up and down, Home and End move between the entries and pass it by, and a button or a link in it is a tab stop of its own, right after the dock's. The dock shows no name label for it: give it an accessible name, and a tooltip of the host's where it needs one.
- Without `footer`, or with `null` or `false`, the dock is as it is without the prop: no divider and no empty box.
- Like the rest of the dock, it is not rendered on the server; it appears once the shadow root is attached.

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
| `--aigator-sidebar-divider`         | the border     | the border   |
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

`--aigator-sidebar-border` is the edge of fields and buttons; `--aigator-sidebar-divider` is the lines between parts of the panel (under the header, above the body, in tables). Set the divider alone for hairline dividers with a clear control edge.

The switch has its own three variables (track when off, track when on, knob) and does not use the background or border colour, so it stays visible on a transparent panel or with a hairline border.

Dark mode: `theme="auto"` follows `prefers-color-scheme`. A host with its own switch passes `theme="dark"` or `theme="light"`. A variable the host sets applies in both modes, so a host that sets colours should set them per mode in its own CSS.

The dock has a shadow root and variables of its own:

| Variable                      | Light default                              | Dark default                               |
| ----------------------------- | ------------------------------------------ | ------------------------------------------ |
| `--aigator-dock-bg`           | `#ffffff`                                  | `#1a2332`                                  |
| `--aigator-dock-border`       | `#cbd5e1`                                  | `#2a4a6b`                                  |
| `--aigator-dock-radius`       | `16px`                                     | `16px`                                     |
| `--aigator-dock-padding`      | `6px`                                      | `6px`                                      |
| `--aigator-dock-icon-size`    | `28px`                                     | `28px`                                     |
| `--aigator-dock-gap`          | `6px`                                      | `6px`                                      |
| `--aigator-dock-indicator`    | `--aigator-sidebar-accent`, else `#15803d` | `--aigator-sidebar-accent`, else `#4ade80` |
| `--aigator-dock-hover`        | `#e8eef5`                                  | `#2a3950`                                  |
| `--aigator-dock-text`         | `#0f172a`                                  | `#dbeafe`                                  |
| `--aigator-dock-badge-bg`     | the indicator                              | the indicator                              |
| `--aigator-dock-badge-text`   | `#ffffff`                                  | `#052e16`                                  |
| `--aigator-dock-tooltip-bg`   | `#0f172a`                                  | `#e2e8f0`                                  |
| `--aigator-dock-tooltip-text` | `#ffffff`                                  | `#0f172a`                                  |
| `--aigator-dock-shadow`       | `0 6px 20px rgba(15, 23, 42, 0.14)`        | `0 6px 20px rgba(0, 0, 0, 0.5)`            |
| `--aigator-dock-font`         | `--aigator-sidebar-font`, else system UI   | same                                       |

`--aigator-dock-hover` is the tile behind a hovered or active entry and behind a monogram. `--aigator-dock-indicator` is the active bar, the focus ring and, by default, the badge. `--aigator-dock-tooltip-bg` and `--aigator-dock-tooltip-text` colour the name label.

The height of the dock is not a variable: set `max-height` (or `height`) on the outer element, see [More apps than fit](#more-apps-than-fit).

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
| `AIGatorDock`, `AIGatorSidebarProvider`, `view` and `onViewChange` were added.                                                | A host with a launcher of its own opens the panel at one app; two components showing the same host should read it once.                 |
| `getItem` returns the item plus `fields` and `body`.                                                                          | The open item needs something to show; plain text, or Markdown turned into elements, so host data cannot inject markup.                 |
| `onToggleUse` is optional. `contextKey`, `headerActions`, `onClose`, `onConnect`, `onOpenUrl` and `ref.refresh()` were added. | Sign-in, link handling and the header's own controls come from the host; pins can be per chat; the host needs a way to say "ask again". |

## What stays in the desktop sidebar

This package is the part of the sidebar that a host needs to pick context for a chat. Everything else is still only in `web/static/third-pane.js`:

- Reading and writing conversations: Teams threads, channels, reactions, presence, replies, new chats; Slack; mail compose, reply and forward; HTML rendering of mail and pages (this package renders plain text and Markdown only).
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
npm run logos                                 # rewrite src/builtinLogos.generated.ts from web/static/icons
```

`typecheck`, `test`, `build` and `demo` run `logos` first. The generated file is not committed.
