'use client';

import {
  lazy,
  Suspense,
  useEffect,
  useImperativeHandle,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react';
import { ShadowHost } from './ShadowHost.js';
import { SourceIcon } from './SourceIcon.js';
import {
  BackIcon,
  ChevronIcon,
  CloseIcon,
  ExternalIcon,
  PinIcon,
  RefreshIcon,
  SearchIcon,
} from './icons.js';
import { itemKey } from './keys.js';
import { WithHostState, type HostState } from './state.js';
import { styles } from './styles.js';
import { useResolvedTheme } from './theme.js';
import type {
  AIGatorSidebarProps,
  SidebarView,
  SidebarItem,
  SidebarItemDetail,
  SidebarSource,
} from './types.js';
import { asList, errorText, toItem, useLatest, webUrl, type Status } from './util.js';

interface ResultsState {
  sourceId: string;
  status: Status;
  items: SidebarItem[];
  message?: string;
}
interface DetailState {
  key: string;
  status: Status;
  value?: SidebarItemDetail;
  message?: string;
}

// The Markdown renderer and its parser are loaded when the first Markdown body is opened, so a
// host that only passes plain text never downloads them. If they cannot be loaded, the body is
// shown as the text it is.
const Markdown = lazy(() =>
  import('./Markdown.js').then(
    (module) => ({ default: module.Markdown }),
    () => ({ default: ({ text }: { text: string }) => <p className="body-text">{text}</p> }),
  ),
);

/** Wait this long after the last keystroke before asking the host to search. */
const SEARCH_DELAY_MS = 250;

/** Split a list into runs of consecutive items that share a `group`. */
function groupRuns(items: SidebarItem[]): Array<{ group: string; items: SidebarItem[] }> {
  const runs: Array<{ group: string; items: SidebarItem[] }> = [];
  for (const item of items) {
    const group = item.group ?? '';
    const last = runs[runs.length - 1];
    if (last && last.group === group) last.items.push(item);
    else runs.push({ group, items: [item] });
  }
  return runs;
}

/**
 * The AI Gator context sidebar: connected apps, browse and search per app, and pinned items with
 * a "use in this chat" switch. Everything it shows and changes goes through `data` and `pins`,
 * its own or those of the `AIGatorSidebarProvider` above it.
 */
export function AIGatorSidebar(props: AIGatorSidebarProps) {
  return (
    <WithHostState
      component="AIGatorSidebar"
      data={props.data}
      pins={props.pins}
      contextKey={props.contextKey}
    >
      {(state) => <SidebarPanel {...props} state={state} />}
    </WithHostState>
  );
}

function SidebarPanel({
  state,
  inUse,
  ref,
  theme = 'auto',
  title = 'Context',
  view,
  onViewChange,
  headerActions,
  onClose,
  onOpenUrl,
  onConnect,
  className,
  style,
  styleNonce,
}: AIGatorSidebarProps & { state: HostState }) {
  const {
    dataRef,
    sources,
    loadSources,
    pinned,
    pinnedByKey,
    pinsStatus,
    loadPins,
    busy,
    connecting,
    canUse,
    notice,
    setNotice,
    refresh,
  } = state;

  // The root is what the host asked for, or what the person chose when the host leaves it to
  // them. One item can be open on top of it.
  const [ownRoot, setOwnRoot] = useState<SidebarView>('home');
  const root = view ?? ownRoot;
  const rootSource = typeof root === 'object' ? root.source : null;
  const rootKey = rootSource === null ? String(root) : `source:${rootSource}`;
  const [openItem, setOpenItem] = useState<SidebarItem | null>(null);
  const [query, setQuery] = useState('');
  const [results, setResults] = useState<ResultsState | null>(null);
  const [resultsTick, setResultsTick] = useState(0);
  const [detail, setDetail] = useState<DetailState | null>(null);
  const [detailTick, setDetailTick] = useState(0);
  const [ownInUse, setOwnInUse] = useState<readonly string[]>([]);

  // A new root starts clean: no open item and no search text left over from the last one.
  const [shownRoot, setShownRoot] = useState(rootKey);
  if (shownRoot !== rootKey) {
    setShownRoot(rootKey);
    setOpenItem(null);
    setQuery('');
  }
  const inUseSet = useMemo(() => new Set(inUse ?? ownInUse), [inUse, ownInUse]);

  useImperativeHandle(ref, () => ({ setInUse: (keys) => setOwnInUse([...keys]), refresh }), [
    refresh,
  ]);

  /* ── Browse and search one source ─────────────────────────── */

  const browsingId = rootSource;
  const trimmedQuery = query.trim();

  useEffect(() => {
    if (browsingId === null) return;
    const sourceId = browsingId;
    const request = new AbortController();
    setResults((prev) => ({
      sourceId,
      status: 'loading',
      items: prev?.sourceId === sourceId ? prev.items : [],
    }));
    const timer = setTimeout(
      () => {
        Promise.resolve()
          .then(() => dataRef.current.search(sourceId, trimmedQuery, { signal: request.signal }))
          .then((items) => {
            if (request.signal.aborted) return;
            setResults({ sourceId, status: 'ready', items: asList<SidebarItem>(items, 'search') });
          })
          .catch((error: unknown) => {
            if (request.signal.aborted) return;
            setResults({ sourceId, status: 'error', items: [], message: errorText(error) });
          });
      },
      trimmedQuery ? SEARCH_DELAY_MS : 0,
    );
    return () => {
      clearTimeout(timer);
      request.abort();
    };
  }, [browsingId, trimmedQuery, resultsTick, dataRef]);

  /* ── One open item ────────────────────────────────────────── */

  const openKey = openItem ? itemKey(openItem) : null;
  const openItemRef = useLatest(openItem);

  useEffect(() => {
    const item = openItemRef.current;
    if (openKey === null || !item) return;
    const key = openKey;
    const request = new AbortController();
    setDetail({ key, status: 'loading' });
    Promise.resolve()
      .then(() => dataRef.current.getItem(item.source, item.id, { signal: request.signal }))
      .then(
        (value) => {
          if (!request.signal.aborted) setDetail({ key, status: 'ready', value });
        },
        (error: unknown) => {
          if (!request.signal.aborted) {
            setDetail({ key, status: 'error', message: errorText(error) });
          }
        },
      );
    return () => request.abort();
  }, [openKey, detailTick, dataRef, openItemRef]);

  /* ── Navigation ───────────────────────────────────────────── */

  const titleRef = useRef<HTMLHeadingElement>(null);
  const place = `${rootKey}|${openKey ?? ''}`;
  const lastPlace = useRef(place);
  useEffect(() => {
    if (lastPlace.current === place) return;
    lastPlace.current = place;
    // The control the user just activated is gone; put focus on the new view's heading.
    titleRef.current?.focus();
  }, [place]);

  // Moving to another root is the person's request. Without `view` the sidebar follows it; with
  // `view` the host decides, and nothing moves until it passes the new one.
  const goTo = (next: SidebarView) => {
    if (view === undefined) setOwnRoot(next);
    onViewChange?.(next);
  };
  const canLeaveRoot = root !== 'home' && (view === undefined || onViewChange !== undefined);
  const back = () => {
    if (openItem) setOpenItem(null);
    else goTo('home');
  };

  const connect = (source: SidebarSource) => {
    if (onConnect) void state.connect(source, onConnect);
  };
  const togglePin = (item: SidebarItem) => state.togglePin(item, inUseSet.has(itemKey(item)));
  const toggleUse = state.toggleUse;

  /* ── Render ───────────────────────────────────────────────── */

  const resolvedTheme = useResolvedTheme(theme);
  const sourceById = useMemo(() => new Map(sources.list.map((s) => [s.id, s])), [sources.list]);

  const renderPinButton = (item: SidebarItem) => {
    const key = itemKey(item);
    const isPinned = pinnedByKey.has(key);
    const label = `${isPinned ? 'Unpin' : 'Pin'} ${item.label}`;
    return (
      <button
        type="button"
        className="icon-btn"
        data-pinned={isPinned || undefined}
        aria-label={label}
        title={isPinned ? 'Unpin' : 'Pin'}
        disabled={busy.has(key)}
        onClick={() => void togglePin(item)}
      >
        <PinIcon filled={isPinned} />
      </button>
    );
  };

  const renderUseSwitch = (item: SidebarItem, text?: string) => {
    const on = inUseSet.has(itemKey(item));
    return (
      <button
        type="button"
        role="switch"
        className="switch"
        aria-checked={on}
        aria-label={`Use ${item.label} in this chat`}
        title="Use in this chat"
        onClick={() => void toggleUse(item, !on)}
      >
        <span className="switch-track" />
        {text && <span aria-hidden="true">{text}</span>}
      </button>
    );
  };

  let heading = title;
  let onRefresh = () => {
    void loadSources();
    void loadPins();
  };
  let content: ReactNode;

  if (!openItem && rootSource === null) {
    // 'pins' is the pinned list on its own, for hosts that list the apps elsewhere (a dock).
    const pinsOnly = root === 'pins';
    if (pinsOnly) heading = 'Pinned';
    content = (
      <>
        {!pinsOnly && (
          <h3 className="section-head">
            Pinned {pinned.length > 0 && <span className="count">{pinned.length}</span>}
          </h3>
        )}
        {pinsStatus.status === 'loading' ? (
          <Loading rows={1} />
        ) : pinsStatus.status === 'error' ? (
          <Problem text={`Could not load pins. ${pinsStatus.message}`} onRetry={loadPins} />
        ) : pinned.length === 0 ? (
          <p className="empty">
            {pinsOnly
              ? 'Nothing pinned yet. Open an app and pin what the chat needs.'
              : 'Nothing pinned yet. Open an app below and pin what the chat needs.'}
          </p>
        ) : (
          <ul aria-label="Pinned">
            {pinned.map((item) => (
              <li className="row" key={itemKey(item)}>
                <button type="button" className="row-main" onClick={() => setOpenItem(item)}>
                  <SourceIcon
                    source={sourceById.get(item.source)}
                    id={item.source}
                    theme={resolvedTheme}
                  />
                  <span className="row-text">
                    <span className="row-label">{item.label}</span>
                    <span className="row-sub">
                      {item.subtitle ?? sourceById.get(item.source)?.label ?? item.source}
                    </span>
                  </span>
                </button>
                {canUse && renderUseSwitch(item)}
                {renderPinButton(item)}
              </li>
            ))}
          </ul>
        )}

        {!pinsOnly && (
          <>
            <h3 className="section-head">Apps</h3>
            {sources.status === 'error' ? (
              <Problem text={`Could not load apps. ${sources.message}`} onRetry={loadSources} />
            ) : sources.status === 'loading' && sources.list.length === 0 ? (
              <Loading rows={3} />
            ) : sources.list.length === 0 ? (
              <p className="empty">No apps are available.</p>
            ) : (
              <ul aria-label="Apps">
                {sources.list.map((source) => (
                  <li className="row" key={source.id}>
                    {source.connected ? (
                      <button
                        type="button"
                        className="row-main"
                        onClick={() => goTo({ source: source.id })}
                      >
                        <SourceIcon source={source} id={source.id} theme={resolvedTheme} />
                        <span className="row-text">
                          <span className="row-label">{source.label}</span>
                        </span>
                        <span className="chevron">
                          <ChevronIcon />
                        </span>
                      </button>
                    ) : (
                      <>
                        <div className="row-main">
                          <SourceIcon source={source} id={source.id} theme={resolvedTheme} />
                          <span className="row-text">
                            <span className="row-label">{source.label}</span>
                            <span className="row-sub">Not connected</span>
                          </span>
                        </div>
                        {onConnect && (
                          <button
                            type="button"
                            className="btn"
                            aria-label={`Connect ${source.label}`}
                            disabled={connecting.has(source.id)}
                            onClick={() => connect(source)}
                          >
                            {connecting.has(source.id) ? 'Connecting…' : 'Connect'}
                          </button>
                        )}
                      </>
                    )}
                  </li>
                ))}
              </ul>
            )}
          </>
        )}
      </>
    );
  } else if (!openItem && rootSource !== null) {
    const source = sourceById.get(rootSource);
    const label = source?.label ?? rootSource;
    const shown = results?.sourceId === rootSource ? results : null;
    const loading = !shown || shown.status === 'loading';
    heading = label;
    onRefresh = () => setResultsTick((tick) => tick + 1);
    content = (
      <>
        {source?.searchable !== false && (
          <label className="search">
            <SearchIcon />
            <span className="visually-hidden">Search {label}</span>
            <input
              type="search"
              value={query}
              placeholder={source?.searchPlaceholder ?? `Search ${label}`}
              autoComplete="off"
              spellCheck={false}
              onChange={(event) => setQuery(event.target.value)}
            />
          </label>
        )}
        {shown?.status === 'error' ? (
          <Problem
            text={`Could not load ${label}. ${shown.message}`}
            onRetry={() => setResultsTick((tick) => tick + 1)}
          />
        ) : loading && (!shown || shown.items.length === 0) ? (
          <Loading rows={4} />
        ) : shown && shown.items.length === 0 ? (
          <p className="empty">
            {trimmedQuery
              ? `Nothing in ${label} matches “${trimmedQuery}”.`
              : `Nothing to show in ${label}.`}
          </p>
        ) : (
          <div aria-busy={loading}>
            {groupRuns(shown?.items ?? []).map((run, index) => (
              <section key={`${index}:${run.group}`}>
                {run.group && <h3 className="section-head">{run.group}</h3>}
                <ul aria-label={run.group || `${label} items`}>
                  {run.items.map((item) => (
                    <li className="row" key={itemKey(item)}>
                      <button type="button" className="row-main" onClick={() => setOpenItem(item)}>
                        <span className="row-text">
                          <span className="row-label">{item.label}</span>
                          {item.subtitle && <span className="row-sub">{item.subtitle}</span>}
                        </span>
                      </button>
                      {renderPinButton(item)}
                    </li>
                  ))}
                </ul>
              </section>
            ))}
          </div>
        )}
      </>
    );
  } else if (openItem) {
    const base = openItem;
    const key = itemKey(base);
    const loaded = detail?.key === key ? detail : null;
    // Whatever the host returns, the open item keeps the identity it was opened (and pinned) under.
    const item: SidebarItem =
      loaded?.status === 'ready' && loaded.value
        ? { ...loaded.value, source: base.source, id: base.id }
        : base;
    const isPinned = pinnedByKey.has(key);
    const link = webUrl(item.url);
    heading = sourceById.get(base.source)?.label ?? base.source;
    onRefresh = () => setDetailTick((tick) => tick + 1);
    content = (
      <article className="detail">
        <h3 className="detail-title">{item.label}</h3>
        {item.subtitle && <p className="detail-sub">{item.subtitle}</p>}
        <div className="actions">
          <button
            type="button"
            className={isPinned ? 'btn' : 'btn primary'}
            disabled={busy.has(key)}
            onClick={() => void togglePin(item)}
          >
            {isPinned ? 'Unpin' : 'Pin'}
          </button>
          {isPinned && canUse && renderUseSwitch(pinnedByKey.get(key) ?? item, 'Use in this chat')}
          {link && (
            <a
              className="btn"
              href={link}
              target="_blank"
              rel="noopener noreferrer"
              onClick={(event) => {
                if (!onOpenUrl) return;
                event.preventDefault();
                onOpenUrl(link, toItem(item));
              }}
            >
              Open <ExternalIcon />
            </a>
          )}
        </div>
        {!loaded || loaded.status === 'loading' ? (
          <Loading rows={3} />
        ) : loaded.status === 'error' ? (
          <Problem
            text={`Could not load the details. ${loaded.message}`}
            onRetry={() => setDetailTick((tick) => tick + 1)}
          />
        ) : (
          <>
            {loaded.value?.fields && loaded.value.fields.length > 0 && (
              <dl className="fields">
                {loaded.value.fields.map((field, index) => (
                  <FieldRow key={index} label={field.label} value={field.value} />
                ))}
              </dl>
            )}
            {loaded.value?.body &&
              (loaded.value.bodyFormat === 'markdown' ? (
                <Suspense fallback={<Loading rows={3} />}>
                  <Markdown
                    text={loaded.value.body}
                    onLinkClick={(url, event) => {
                      if (!onOpenUrl) return;
                      event.preventDefault();
                      onOpenUrl(url, toItem(item));
                    }}
                  />
                </Suspense>
              ) : (
                <p className="body-text">{loaded.value.body}</p>
              ))}
          </>
        )}
      </article>
    );
  }

  const hasHeaderActions = headerActions != null && typeof headerActions !== 'boolean';

  return (
    <ShadowHost
      css={styles}
      nonce={styleNonce}
      className={className}
      style={style}
      theme={theme}
      slotted={
        hasHeaderActions && (
          // `display: contents` lets the host's controls line up in the header as its own items.
          <div slot="header-actions" style={{ display: 'contents' }}>
            {headerActions}
          </div>
        )
      }
    >
      <div className="panel">
        <div className="header">
          {(openItem || canLeaveRoot) && (
            <button
              type="button"
              className="icon-btn"
              aria-label="Back"
              title="Back"
              onClick={back}
            >
              <BackIcon />
            </button>
          )}
          <h2 className="title" tabIndex={-1} ref={titleRef}>
            {heading}
          </h2>
          {hasHeaderActions && <slot name="header-actions" />}
          <button
            type="button"
            className="icon-btn"
            aria-label="Refresh"
            title="Refresh"
            onClick={onRefresh}
          >
            <RefreshIcon />
          </button>
          {onClose && (
            <button
              type="button"
              className="icon-btn"
              aria-label="Close"
              title="Close"
              onClick={() => onClose()}
            >
              <CloseIcon />
            </button>
          )}
        </div>
        {notice && (
          <div className="notice" role="alert">
            <span className="notice-text">{notice}</span>
            <button
              type="button"
              className="icon-btn"
              aria-label="Dismiss"
              onClick={() => setNotice(null)}
            >
              <CloseIcon />
            </button>
          </div>
        )}
        <div className="scroll">{content}</div>
      </div>
    </ShadowHost>
  );
}

function FieldRow({ label, value }: { label: string; value: string }) {
  return (
    <>
      <dt>{label}</dt>
      <dd>{value}</dd>
    </>
  );
}

function Loading({ rows }: { rows: number }) {
  return (
    <div role="status">
      <span className="visually-hidden">Loading</span>
      {Array.from({ length: rows }, (_, index) => (
        <div className="skeleton" key={index} />
      ))}
    </div>
  );
}

function Problem({ text, onRetry }: { text: string; onRetry: () => void }) {
  return (
    <div className="empty" role="alert">
      <p>{text}</p>
      <button type="button" className="btn" onClick={() => onRetry()}>
        Try again
      </button>
    </div>
  );
}
