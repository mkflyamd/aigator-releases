# Changelog

Changes to the `aigator-sidebar` package. The AI Gator desktop app has its own releases.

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
