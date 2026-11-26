import type { CSSProperties, ReactElement, ReactNode, Ref } from 'react';

/**
 * One thing the sidebar can list, open, pin and offer to the chat: a ticket, a page, a file,
 * a mail, a conversation. `source` + `id` identify it; see {@link itemKey}.
 */
export interface SidebarItem {
  /** Id of the {@link SidebarSource} this item belongs to. */
  source: string;
  /** Id of the item, unique within its source. */
  id: string;
  /** The one-line name shown for the item. */
  label: string;
  /** Where the item lives in its own app. Only `http:` and `https:` links are offered to the user. */
  url?: string;
  /** Host data. The sidebar never reads it and hands it back unchanged in every callback. */
  meta?: Record<string, unknown>;
  /** Optional second line under the label (status, sender, folder, …). */
  subtitle?: string;
  /** Optional section heading. Consecutive items with the same `group` are listed under it. */
  group?: string;
}

/** What {@link SidebarData.getItem} returns: the item plus what to show when it is opened. */
export interface SidebarItemDetail extends SidebarItem {
  /** Name/value pairs shown above the body. */
  fields?: ReadonlyArray<{ label: string; value: string }>;
  /** The text of the item, read as `bodyFormat` says. */
  body?: string;
  /**
   * How to read `body`. `text` (default) shows it as it is. `markdown` renders CommonMark with
   * tables, strikethrough and task lists; raw HTML in it is shown as text, never as markup, and
   * only `http(s)` links become links.
   */
  bodyFormat?: 'text' | 'markdown';
}

/**
 * A logo with one image for a light panel and one for a dark panel, for marks in a single
 * colour that would vanish on one of them. The sidebar and the dock each show the one for their
 * own `theme`.
 */
export interface SidebarThemedIcon {
  /** URL of the image to show on a light panel. */
  light: string;
  /** URL of the image to show on a dark panel. */
  dark: string;
}

/** An app the user can browse. */
export interface SidebarSource {
  id: string;
  label: string;
  /** False when the user still has to sign in. A source that is not connected cannot be opened. */
  connected: boolean;
  /**
   * The app's logo: the URL of an image, a `{ light, dark }` pair of URLs chosen by the theme on
   * screen (with `theme="auto"`, by the device), or a React element (an inline `<svg>`, say). An
   * element is rendered inside the component's shadow root, where page styles do not reach, so
   * it must carry its own look. Left out, a well-known app id gets the built-in logo and any
   * other the first letter of the label; `null` asks for the letter.
   */
  icon?: string | SidebarThemedIcon | ReactElement | null;
  /** Set to false when the source can list items but not search them. Default true. */
  searchable?: boolean;
  /** Placeholder for the search box. Default `Search <label>`. */
  searchPlaceholder?: string;
}

export interface RequestOptions {
  /** Aborted when the sidebar no longer needs the answer (newer query, view closed, unmount). */
  signal?: AbortSignal;
}

/** Where the sidebar gets what it shows. The host implements this on top of its own backend. */
export interface SidebarData {
  /** Apps to list, connected or not. */
  listSources(options?: RequestOptions): Promise<SidebarSource[]>;
  /**
   * Items of one source that match `query`. An empty query is the browse case: return what the
   * user most likely wants to see first (recent, assigned, …).
   */
  search(source: string, query: string, options?: RequestOptions): Promise<SidebarItem[]>;
  /** Everything to show when one item is opened. */
  getItem(source: string, id: string, options?: RequestOptions): Promise<SidebarItemDetail>;
}

/** The host's pin store. The host keeps the pins; the sidebar only asks and reports. */
export interface SidebarPins {
  /** The current pins. Called on mount and again after every pin or unpin. */
  getPins(options?: RequestOptions): Promise<SidebarItem[]>;
  /** The user pinned `item`. Reject (or throw) to make the sidebar undo it and show the error. */
  onPin(item: SidebarItem): unknown;
  /** The user unpinned `item`. Reject (or throw) to make the sidebar undo it and show the error. */
  onUnpin(item: SidebarItem): unknown;
  /**
   * The user switched "use in this chat" for a pinned item. The sidebar does not change what it
   * shows until the host reports the new state through `inUse` (or `setInUse`). Leave it out to
   * hide the switch.
   */
  onToggleUse?(item: SidebarItem, on: boolean): unknown;
}

/** Methods on the component's `ref`. */
export interface SidebarHandle {
  /**
   * Tell the sidebar which pins are in use in the current chat, as {@link itemKey} values.
   * For hosts that do not keep this in React state; ignored while the `inUse` prop is set.
   */
  setInUse(keys: readonly string[]): void;
  /** Ask the host again for sources and pins, for example after a sign-in or a pin made elsewhere. */
  refresh(): Promise<void>;
}

export type SidebarTheme = 'auto' | 'light' | 'dark';

/**
 * What the sidebar shows at its root: `'home'` (the pinned list and the apps), `'pins'` (the
 * pinned list on its own) or one app.
 */
export type SidebarView = 'home' | 'pins' | { source: string };

/** Props of `AIGatorSidebarProvider`. */
export interface AIGatorSidebarProviderProps {
  data: SidebarData;
  pins: SidebarPins;
  /**
   * Identity of the chat (or tab) the pins belong to. When it changes, the pins are dropped and
   * `getPins()` is asked again. Leave it out when pins are not kept per chat.
   */
  contextKey?: string | number;
  children?: ReactNode;
}

/** What a dock entry opens: the pinned list or one app. */
export type DockView = Exclude<SidebarView, 'home'>;

/** Methods on the dock's `ref`. */
export interface DockHandle {
  /** Ask the host again for sources and pins. */
  refresh(): Promise<void>;
}

export interface AIGatorDockProps {
  /** Required unless an `AIGatorSidebarProvider` above supplies it. */
  data?: SidebarData;
  /** Required unless an `AIGatorSidebarProvider` above supplies it. */
  pins?: SidebarPins;
  /** As on the sidebar. Ignored under an `AIGatorSidebarProvider`, which has its own. */
  contextKey?: string | number;
  /**
   * The view that is open in the host's panel, if any. Its entry is marked as active. Pass the
   * same value you give the sidebar's `view`.
   */
  active?: SidebarView | null;
  /**
   * The person chose an entry: the view to open, or `null` when they chose the active entry
   * again (close the panel).
   */
  onSelect(view: DockView | null): void;
  /**
   * Called when the person chooses an app that is not connected. As on the sidebar: return a
   * promise and the apps are read again when it settles. Without it such an app cannot be
   * activated.
   */
  onConnect?(source: SidebarSource): unknown;
  /**
   * The edge of the page the dock sits on. The active mark and the name labels are placed on the
   * opposite side, towards the panel. Default `right`.
   */
  side?: 'left' | 'right';
  /** Accessible name of the toolbar. Default `Apps`. */
  label?: string;
  /**
   * Host content for the foot of the dock: the last thing inside the capsule, under the apps and
   * a divider, centred like an entry. It is not part of the scrolling list, so it stays in view
   * with more apps than fit. It stays in the page's own DOM (shown through a slot), so the page's
   * styles and event handlers apply to it, not the dock's. It is not one of the dock's entries:
   * the arrow keys pass it by, and what can take focus in it is a tab stop of its own, after the
   * dock's.
   */
  footer?: ReactNode;
  ref?: Ref<DockHandle>;
  /** `auto` (default) follows the `prefers-color-scheme` of the device. */
  theme?: SidebarTheme;
  /**
   * Class and style of the outer element, for position and for how tall the dock may get: it has
   * `max-height: 100%`, and with more apps than fit in that, the apps scroll inside the dock.
   * They do not reach the content.
   */
  className?: string;
  style?: CSSProperties;
  /** CSP nonce for the `<style>` element used where constructable stylesheets are unavailable. */
  styleNonce?: string;
}

export interface AIGatorSidebarProps {
  /** Required unless an `AIGatorSidebarProvider` above supplies it. */
  data?: SidebarData;
  /** Required unless an `AIGatorSidebarProvider` above supplies it. */
  pins?: SidebarPins;
  /**
   * {@link itemKey} values of the pins that are in use in the current chat. The switch in the
   * sidebar always shows exactly this.
   */
  inUse?: readonly string[];
  /**
   * Identity of the chat (or tab) the pins belong to. When it changes, the sidebar drops the pins
   * it shows and asks `getPins()` again. Leave it out when pins are not kept per chat. Ignored
   * under an `AIGatorSidebarProvider`, which has its own.
   */
  contextKey?: string | number;
  ref?: Ref<SidebarHandle>;
  /** `auto` (default) follows the `prefers-color-scheme` of the device. */
  theme?: SidebarTheme;
  /** Heading of the panel. Default `Context`. */
  title?: string;
  /**
   * Which root view to show. Leave it out and the sidebar starts at `'home'` and follows the
   * person. Set it and the host decides: the sidebar shows exactly this view, and opening an item
   * and going back from it still happen inside.
   */
  view?: SidebarView;
  /**
   * The person asked for another root view: an app chosen in the list of apps, or Back from an
   * app (`'home'`). With `view` set, nothing moves until the host passes the new one, and Back is
   * only offered at the root when this is given.
   */
  onViewChange?(view: SidebarView): void;
  /**
   * Host controls for the sidebar's header, placed between the heading and Refresh. They stay in
   * the page's own DOM (shown through a slot), so the page's styles apply to them, not the
   * sidebar's.
   */
  headerActions?: ReactNode;
  /** Adds a Close button at the end of the header and is called when the user presses it. */
  onClose?(): void;
  /**
   * Called instead of opening a new browser tab when the user follows an item's link, for hosts
   * that open links their own way.
   */
  onOpenUrl?(url: string, item: SidebarItem): void;
  /**
   * Called when the user asks to connect a source. Without it there is no Connect button. Return
   * a promise that settles when the sign-in is over and the sidebar asks for the sources again by
   * itself; a rejection is shown as an error. Return nothing and the host calls `refresh()`.
   */
  onConnect?(source: SidebarSource): unknown;
  /** Class and style of the outer element, for size and position. They do not reach the content. */
  className?: string;
  style?: CSSProperties;
  /** CSP nonce for the `<style>` element used where constructable stylesheets are unavailable. */
  styleNonce?: string;
}
