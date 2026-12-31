# Changelog

Changes to the `aigator-sidebar` package. The AI Gator desktop app has its own releases.

## 0.4.1 (unreleased)

- Dock: in a page that scales the dock with CSS `zoom`, the name label is beside its entry again. It was placed too far to one side, and too high or too low. The active entry is also scrolled into view by the right distance there.
- No new props and no new CSS variables.

## 0.4.0 (unreleased)

- Dock: `footer` prop, content of the host's own as the last thing inside the capsule, under the apps and a divider. It is outside the scrolling list, so it stays in view with more apps than fit. Like `headerActions` it is shown through a slot and stays in the page's DOM, where the page's styles and handlers apply to it. It is not an entry: the arrow keys pass it by and it is a tab stop of its own after the dock's.
- Without `footer` the dock renders as in 0.3.0. No new CSS variables.

## 0.3.0 (unreleased)

- Dock: with more apps than fit, the apps scroll inside the capsule. The pinned entry and its badge stay in place above the list, a faded edge shows where the list goes on, and an entry that gets keyboard focus, or that the host makes `active`, is brought into view. To make this possible the outer element is now `display: inline-flex` with `max-height: 100%` (it was `inline-block` with no limit); a host whose container has no height sets a `max-height` on the dock.
- Dock: the name label is one element, drawn in the browser's top layer where there is one (the Popover API). A container that clips (`overflow: hidden`) no longer cuts it off, so the dock may sit in one. Older browsers draw it beside the dock as before. The label goes with the pointer or the keyboard focus, whichever moved last, instead of one label for each.
- Logos: `SidebarSource.icon` may be a `{ light, dark }` pair of image URLs (`SidebarThemedIcon`, a new exported type). The sidebar and the dock show the one for their theme, and with `theme="auto"` follow the device. A string, a React element and `null` work as before.
- No new props and no new CSS variables.

## 0.2.0 (unreleased)

- `AIGatorDock`: a vertical dock of app logos with a pinned entry and count badge. It reports the chosen view through `onSelect` and marks the view passed as `active`. Themed through `--aigator-dock-*` variables.
- `AIGatorSidebarProvider`: reads the host once for every sidebar and dock below it. `data` and `pins` are optional on components under a provider.
- `view` and `onViewChange` on the sidebar: the host can open it at one app (`{ source }`) or at the pinned list (`'pins'`), and is told when the person asks for another view.
- Logos: `SidebarSource.icon` may be an image URL, a React element or `null`. Without an icon, the ids `jira`, `confluence`, `outlook`, `email`, `teams`, `onedrive` and `slack` get the logo the desktop app ships; other apps get a monogram. Pinned rows show the logo of their app.
- Markdown: `getItem` may return `bodyFormat: 'markdown'`. The body is rendered as elements; raw HTML stays text, only `http(s)` links are links, images are not loaded. New runtime dependency: `marked`, loaded on first use.
- `--aigator-sidebar-divider` for the lines between parts of the panel; it falls back to `--aigator-sidebar-border`, which now only paints controls.

## 0.1.0 (unreleased)

First version.

- `AIGatorSidebar`: connected apps, browse and search per app, open an item, pin and unpin, and a "use in this chat" switch per pin.
- Host interface: `data` (`listSources`, `search`, `getItem`) and `pins` (`getPins`, `onPin`, `onUnpin`, `onToggleUse`), plus the `inUse` prop and `ref.setInUse()` / `ref.refresh()`.
- Styles in a shadow root, themed through `--aigator-sidebar-*` variables, with light and dark defaults.
- `aigator-sidebar/aigator`: `createAIGatorHost()`, the host interface on top of AI Gator's local backend and pin store (Jira, Confluence, Outlook mail, OneDrive, Teams).

Added after the first review and a first embedding in a host application:

- `contextKey` prop: when it changes, the sidebar drops the pins it shows and reads them again. Hosts that keep pins per chat pass the chat's id.
- `headerActions` prop (host controls in the header, through a slot) and `onClose` prop (a Close button).
- `onConnect` may return a promise; the sidebar re-reads the apps when it settles and shows a rejection as an error. Its return type is now `unknown` instead of `void`.
- Switch colours: `--aigator-sidebar-switch-track`, `--aigator-sidebar-switch-track-on` and `--aigator-sidebar-switch-knob`. The switch no longer uses `--aigator-sidebar-bg` or `--aigator-sidebar-border`.
- A pin that is still being saved stays on screen when another pin is re-read first.
- AI Gator adapter: a OneDrive pin that AI Gator stores under another id stays matched to its list row; a OneDrive file that cannot be looked up is shown with what the list said about it.
