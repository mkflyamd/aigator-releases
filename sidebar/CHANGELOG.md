# Changelog

Changes to the `aigator-sidebar` package. The AI Gator desktop app has its own releases.

## 0.1.0 (unreleased)

First version.

- `AIGatorSidebar`: connected apps, browse and search per app, open an item, pin and unpin, and a "use in this chat" switch per pin.
- Host interface: `data` (`listSources`, `search`, `getItem`) and `pins` (`getPins`, `onPin`, `onUnpin`, `onToggleUse`), plus the `inUse` prop and `ref.setInUse()` / `ref.refresh()`.
- Styles in a shadow root, themed through `--aigator-sidebar-*` variables, with light and dark defaults.
- `aigator-sidebar/aigator`: `createAIGatorHost()`, the host interface on top of AI Gator's local backend and pin store (Jira, Confluence, Outlook mail, OneDrive, Teams).
