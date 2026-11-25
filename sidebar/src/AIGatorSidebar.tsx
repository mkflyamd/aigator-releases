'use client';

import {
  useCallback,
  useEffect,
  useImperativeHandle,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react';
import { ShadowHost } from './ShadowHost.js';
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
import { styles } from './styles.js';
import type {
  AIGatorSidebarProps,
  SidebarItem,
  SidebarItemDetail,
  SidebarSource,
} from './types.js';

type View =
  | { name: 'home' }
  | { name: 'source'; sourceId: string }
  | { name: 'item'; item: SidebarItem };

type Status = 'loading' | 'ready' | 'error';

interface SourcesState {
  status: Status;
  list: SidebarSource[];
  message?: string;
}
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

const HOME: View = { name: 'home' };
/** Wait this long after the last keystroke before asking the host to search. */
const SEARCH_DELAY_MS = 250;

function errorText(error: unknown): string {
  return error instanceof Error && error.message ? error.message : 'Something went wrong.';
}

function asList<T>(value: unknown, method: string): T[] {
  if (!Array.isArray(value)) throw new TypeError(`${method}() must resolve to an array.`);
  return value as T[];
}

/** Only web links are offered; a host that passes through raw data cannot inject other schemes. */
function webUrl(url: string | undefined): string | null {
  return url && /^https?:\/\//i.test(url) ? url : null;
}

/** The plain item, without what `getItem` added, so hosts always receive the same shape. */
function toItem(item: SidebarItem): SidebarItem {
  const { source, id, label, url, meta, subtitle, group } = item;
  const plain: SidebarItem = { source, id, label };
  if (url !== undefined) plain.url = url;
  if (meta !== undefined) plain.meta = meta;
  if (subtitle !== undefined) plain.subtitle = subtitle;
  if (group !== undefined) plain.group = group;
  return plain;
}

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

/** Always-current value for callbacks, so a host may pass new objects on every render. */
function useLatest<T>(value: T) {
  const ref = useRef(value);
  ref.current = value;
  return ref;
}

/**
 * The AI Gator context sidebar: connected apps, browse and search per app, and pinned items with
 * a "use in this chat" switch. Everything it shows and changes goes through `data` and `pins`.
 */
export function AIGatorSidebar({
  data,
  pins,
  inUse,
  contextKey,
  ref,
  theme = 'auto',
  title = 'Context',
  headerActions,
  onClose,
  onOpenUrl,
  onConnect,
  className,
  style,
  styleNonce,
}: AIGatorSidebarProps) {
  const dataRef = useLatest(data);
  const pinsRef = useLatest(pins);

  const [sources, setSources] = useState<SourcesState>({ status: 'loading', list: [] });
  const [pinned, setPinned] = useState<SidebarItem[]>([]);
  const [pinsStatus, setPinsStatus] = useState<{ status: Status; message?: string }>({
    status: 'loading',
  });
  const [stack, setStack] = useState<View[]>([HOME]);
  const [query, setQuery] = useState('');
  const [results, setResults] = useState<ResultsState | null>(null);
  const [resultsTick, setResultsTick] = useState(0);
  const [detail, setDetail] = useState<DetailState | null>(null);
  const [detailTick, setDetailTick] = useState(0);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState<ReadonlySet<string>>(new Set());
  const [ownInUse, setOwnInUse] = useState<readonly string[]>([]);

  const view = stack[stack.length - 1] ?? HOME;
  const pinnedByKey = useMemo(() => new Map(pinned.map((p) => [itemKey(p), p])), [pinned]);
  const pinnedRef = useLatest(pinnedByKey);
  const inUseSet = useMemo(() => new Set(inUse ?? ownInUse), [inUse, ownInUse]);
  const inUseRef = useLatest(inUseSet);
  const busyRef = useRef(new Set<string>());

  /* ── Sources and pins ─────────────────────────────────────── */

  const sourcesRequest = useRef<AbortController | null>(null);
  const loadSources = useCallback(async () => {
    sourcesRequest.current?.abort();
    const request = new AbortController();
    sourcesRequest.current = request;
    setSources((prev) => ({ status: 'loading', list: prev.list }));
    try {
      const list = asList<SidebarSource>(
        await dataRef.current.listSources({ signal: request.signal }),
        'listSources',
      );
      if (!request.signal.aborted) setSources({ status: 'ready', list });
    } catch (error) {
      if (!request.signal.aborted) {
        setSources({ status: 'error', list: [], message: errorText(error) });
      }
    }
  }, [dataRef]);

  const pinsRequest = useRef<AbortController | null>(null);
  const loadPins = useCallback(async () => {
    pinsRequest.current?.abort();
    const request = new AbortController();
    pinsRequest.current = request;
    try {
      const list = asList<SidebarItem>(
        await pinsRef.current.getPins({ signal: request.signal }),
        'getPins',
      );
      if (request.signal.aborted) return;
      // A pin that is still being saved is on screen but not in this answer yet. Leave the list
      // alone; that change reads the pins again when it is done.
      if (busyRef.current.size > 0) return;
      setPinned(list);
      setPinsStatus({ status: 'ready' });
    } catch (error) {
      if (!request.signal.aborted) setPinsStatus({ status: 'error', message: errorText(error) });
    }
  }, [pinsRef]);

  // Read on mount and again after a connect. As with pins, reading from an effect lets a host
  // that keeps "connected" in React state re-render before it is asked.
  const [sourcesTick, setSourcesTick] = useState(0);
  useEffect(() => {
    void loadSources();
    return () => sourcesRequest.current?.abort();
  }, [loadSources, sourcesTick]);

  // Pins belong to one chat. When the host says the chat changed, the pins on screen are the
  // other chat's: drop them at once, so nothing can be unpinned against the wrong chat.
  const [pinsContext, setPinsContext] = useState(contextKey);
  if (pinsContext !== contextKey) {
    setPinsContext(contextKey);
    setPinned([]);
    setPinsStatus({ status: 'loading' });
  }
  const contextRef = useLatest(contextKey);

  // Pins are read on mount, after every change and when the chat changes. Doing it from an effect
  // means the host has re-rendered first, so a host that keeps its pins in React state answers
  // with the new list.
  const [pinsTick, setPinsTick] = useState(0);
  useEffect(() => {
    void loadPins();
    return () => pinsRequest.current?.abort();
  }, [loadPins, pinsTick, contextKey]);

  useImperativeHandle(
    ref,
    () => ({
      setInUse: (keys) => setOwnInUse([...keys]),
      refresh: async () => {
        await Promise.all([loadSources(), loadPins()]);
      },
    }),
    [loadSources, loadPins],
  );

  /* ── Browse and search one source ─────────────────────────── */

  let browsingId: string | null = null;
  for (const entry of stack) if (entry.name === 'source') browsingId = entry.sourceId;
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

  const openItem = view.name === 'item' ? view.item : null;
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
  const lastView = useRef(view);
  useEffect(() => {
    if (lastView.current === view) return;
    lastView.current = view;
    // The control the user just activated is gone; put focus on the new view's heading.
    titleRef.current?.focus();
  }, [view]);

  const push = (next: View) => setStack((prev) => [...prev, next]);
  const back = () => setStack((prev) => (prev.length > 1 ? prev.slice(0, -1) : prev));
  const openSource = (source: SidebarSource) => {
    setQuery('');
    push({ name: 'source', sourceId: source.id });
  };

  const [connecting, setConnecting] = useState<ReadonlySet<string>>(new Set());
  const connect = (source: SidebarSource) => {
    if (!onConnect) return;
    const failed = (error: unknown) =>
      setNotice(`Could not connect ${source.label}. ${errorText(error)}`);
    const markConnecting = (on: boolean) =>
      setConnecting((prev) => {
        const next = new Set(prev);
        if (on) next.add(source.id);
        else next.delete(source.id);
        return next;
      });
    setNotice(null);
    let outcome: unknown;
    try {
      outcome = onConnect(source);
    } catch (error) {
      failed(error);
      return;
    }
    // A host that returns a promise is saying when the sign-in is over. Whether it worked or
    // not, ask for the apps again then, so the person does not have to press Refresh.
    if (typeof (outcome as PromiseLike<unknown> | null)?.then !== 'function') return;
    markConnecting(true);
    void Promise.resolve(outcome)
      .catch(failed)
      .then(() => {
        markConnecting(false);
        setSourcesTick((tick) => tick + 1);
      });
  };

  /* ── Pin, unpin, use ──────────────────────────────────────── */

  const setItemBusy = (key: string, on: boolean) => {
    if (on) busyRef.current.add(key);
    else busyRef.current.delete(key);
    setBusy(new Set(busyRef.current));
  };

  const togglePin = async (target: SidebarItem) => {
    const key = itemKey(target);
    if (busyRef.current.has(key)) return;
    const existing = pinnedRef.current.get(key);
    const context = contextRef.current;
    setItemBusy(key, true);
    setNotice(null);
    try {
      if (existing) {
        // An unpinned item cannot stay in use: tell the host to drop it from the chat first.
        if (inUseRef.current.has(key) && pinsRef.current.onToggleUse) {
          await pinsRef.current.onToggleUse(existing, false);
        }
        const index = [...pinnedRef.current.keys()].indexOf(key);
        setPinned((prev) => prev.filter((p) => itemKey(p) !== key));
        try {
          await pinsRef.current.onUnpin(existing);
        } catch (error) {
          setPinned((prev) => {
            // The list now on screen may be another chat's; this pin does not belong in it.
            if (contextRef.current !== context) return prev;
            if (prev.some((p) => itemKey(p) === key)) return prev;
            const next = [...prev];
            next.splice(Math.min(index, next.length), 0, existing);
            return next;
          });
          throw error;
        }
      } else {
        const item = toItem(target);
        setPinned((prev) => (prev.some((p) => itemKey(p) === key) ? prev : [...prev, item]));
        try {
          await pinsRef.current.onPin(item);
        } catch (error) {
          setPinned((prev) => prev.filter((p) => itemKey(p) !== key));
          throw error;
        }
      }
    } catch (error) {
      setNotice(`Could not ${existing ? 'unpin' : 'pin'} “${target.label}”. ${errorText(error)}`);
    } finally {
      setItemBusy(key, false);
      // The host is the record of what is pinned: show what it has, whatever happened above.
      setPinsTick((tick) => tick + 1);
    }
  };

  const toggleUse = async (item: SidebarItem, on: boolean) => {
    setNotice(null);
    try {
      // What the switch shows changes only when the host reports it back through `inUse`.
      await pinsRef.current.onToggleUse?.(item, on);
    } catch (error) {
      setNotice(`Could not update “${item.label}” for this chat. ${errorText(error)}`);
    }
  };

  /* ── Render ───────────────────────────────────────────────── */

  const sourceById = useMemo(() => new Map(sources.list.map((s) => [s.id, s])), [sources.list]);
  const canUse = typeof pins.onToggleUse === 'function';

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

  if (view.name === 'home') {
    content = (
      <>
        <h3 className="section-head">
          Pinned {pinned.length > 0 && <span className="count">{pinned.length}</span>}
        </h3>
        {pinsStatus.status === 'loading' ? (
          <Loading rows={1} />
        ) : pinsStatus.status === 'error' ? (
          <Problem text={`Could not load pins. ${pinsStatus.message}`} onRetry={loadPins} />
        ) : pinned.length === 0 ? (
          <p className="empty">
            Nothing pinned yet. Open an app below and pin what the chat needs.
          </p>
        ) : (
          <ul aria-label="Pinned">
            {pinned.map((item) => (
              <li className="row" key={itemKey(item)}>
                <button
                  type="button"
                  className="row-main"
                  onClick={() => push({ name: 'item', item })}
                >
                  <SourceIcon source={sourceById.get(item.source)} fallback={item.source} />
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
                  <button type="button" className="row-main" onClick={() => openSource(source)}>
                    <SourceIcon source={source} fallback={source.id} />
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
                      <SourceIcon source={source} fallback={source.id} />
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
    );
  } else if (view.name === 'source') {
    const source = sourceById.get(view.sourceId);
    const label = source?.label ?? view.sourceId;
    const shown = results?.sourceId === view.sourceId ? results : null;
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
                      <button
                        type="button"
                        className="row-main"
                        onClick={() => push({ name: 'item', item })}
                      >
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
  } else {
    const base = view.item;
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
            {loaded.value?.body && <p className="body-text">{loaded.value.body}</p>}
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
          {view.name !== 'home' && (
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

function SourceIcon({ source, fallback }: { source: SidebarSource | undefined; fallback: string }) {
  const [broken, setBroken] = useState<string | null>(null);
  const icon = source?.icon;
  const letter = (source?.label ?? fallback).trim().charAt(0).toUpperCase() || '?';
  return (
    <span className="avatar" aria-hidden="true">
      {icon && broken !== icon ? <img src={icon} alt="" onError={() => setBroken(icon)} /> : letter}
    </span>
  );
}
