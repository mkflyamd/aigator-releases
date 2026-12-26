'use client';

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react';
import { itemKey } from './keys.js';
import type {
  AIGatorSidebarProviderProps,
  SidebarData,
  SidebarItem,
  SidebarPins,
  SidebarSource,
} from './types.js';
import { asList, errorText, toItem, useLatest, type Status } from './util.js';

/**
 * What the host has, as far as the components have read it: the apps and the pins, and the pin
 * and connect actions on them. One of these per provider, or one per component without one.
 */
export interface HostState {
  /** The host's `data`, always the object of the latest render. */
  dataRef: { readonly current: SidebarData };
  sources: { status: Status; list: SidebarSource[]; message?: string };
  loadSources(): Promise<void>;
  pinned: SidebarItem[];
  pinnedByKey: ReadonlyMap<string, SidebarItem>;
  pinsStatus: { status: Status; message?: string };
  loadPins(): Promise<void>;
  /** Keys of the items whose pin change is still being saved. */
  busy: ReadonlySet<string>;
  togglePin(target: SidebarItem, inUse: boolean): Promise<void>;
  canUse: boolean;
  toggleUse(item: SidebarItem, on: boolean): Promise<void>;
  /** Ids of the sources whose connect is still running. */
  connecting: ReadonlySet<string>;
  /** Resolves to what went wrong, or `null`, once the host's connect is over. */
  connect(
    source: SidebarSource,
    onConnect: (source: SidebarSource) => unknown,
  ): Promise<string | null>;
  /** The last error from a pin, use or connect action. */
  notice: string | null;
  setNotice(text: string | null): void;
  refresh(): Promise<void>;
}

function useHostState(
  data: SidebarData,
  pins: SidebarPins,
  contextKey: string | number | undefined,
): HostState {
  const dataRef = useLatest(data);
  const pinsRef = useLatest(pins);

  const [sources, setSources] = useState<HostState['sources']>({ status: 'loading', list: [] });
  const [pinned, setPinned] = useState<SidebarItem[]>([]);
  const [pinsStatus, setPinsStatus] = useState<HostState['pinsStatus']>({ status: 'loading' });
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState<ReadonlySet<string>>(new Set());
  const [connecting, setConnecting] = useState<ReadonlySet<string>>(new Set());

  const pinnedByKey = useMemo(() => new Map(pinned.map((p) => [itemKey(p), p])), [pinned]);
  const pinnedRef = useLatest(pinnedByKey);
  const busyRef = useRef(new Set<string>());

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

  const refresh = useCallback(async () => {
    await Promise.all([loadSources(), loadPins()]);
  }, [loadSources, loadPins]);

  const connect = useCallback(
    (source: SidebarSource, onConnect: (source: SidebarSource) => unknown) => {
      const failed = (error: unknown) => {
        const text = `Could not connect ${source.label}. ${errorText(error)}`;
        setNotice(text);
        return text;
      };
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
        return Promise.resolve(failed(error));
      }
      // A host that returns a promise is saying when the sign-in is over. Whether it worked or
      // not, ask for the apps again then, so the person does not have to press Refresh.
      if (typeof (outcome as PromiseLike<unknown> | null)?.then !== 'function') {
        return Promise.resolve(null);
      }
      markConnecting(true);
      return Promise.resolve(outcome)
        .then(() => null, failed)
        .then((problem) => {
          markConnecting(false);
          setSourcesTick((tick) => tick + 1);
          return problem;
        });
    },
    [],
  );

  const togglePin = useCallback(
    async (target: SidebarItem, inUse: boolean) => {
      const key = itemKey(target);
      if (busyRef.current.has(key)) return;
      const setItemBusy = (on: boolean) => {
        if (on) busyRef.current.add(key);
        else busyRef.current.delete(key);
        setBusy(new Set(busyRef.current));
      };
      const existing = pinnedRef.current.get(key);
      const context = contextRef.current;
      setItemBusy(true);
      setNotice(null);
      try {
        if (existing) {
          // An unpinned item cannot stay in use: tell the host to drop it from the chat first.
          if (inUse && pinsRef.current.onToggleUse) {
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
        setItemBusy(false);
        // The host is the record of what is pinned: show what it has, whatever happened above.
        setPinsTick((tick) => tick + 1);
      }
    },
    [pinnedRef, pinsRef, contextRef],
  );

  const toggleUse = useCallback(
    async (item: SidebarItem, on: boolean) => {
      setNotice(null);
      try {
        // What the switch shows changes only when the host reports it back through `inUse`.
        await pinsRef.current.onToggleUse?.(item, on);
      } catch (error) {
        setNotice(`Could not update “${item.label}” for this chat. ${errorText(error)}`);
      }
    },
    [pinsRef],
  );

  return {
    dataRef,
    sources,
    loadSources,
    pinned,
    pinnedByKey,
    pinsStatus,
    loadPins,
    busy,
    togglePin,
    canUse: typeof pins.onToggleUse === 'function',
    toggleUse,
    connecting,
    connect,
    notice,
    setNotice,
    refresh,
  };
}

const HostStateContext = createContext<HostState | null>(null);

/**
 * Reads the apps and the pins from the host once and shares them with every `AIGatorSidebar` and
 * `AIGatorDock` below it, wherever the host places them. Those components then need no `data`,
 * `pins` or `contextKey` of their own, and a pin made in one shows in the other at once.
 */
export function AIGatorSidebarProvider({
  data,
  pins,
  contextKey,
  children,
}: AIGatorSidebarProviderProps) {
  const state = useHostState(data, pins, contextKey);
  return <HostStateContext.Provider value={state}>{children}</HostStateContext.Provider>;
}

function OwnHostState({
  data,
  pins,
  contextKey,
  children,
}: {
  data: SidebarData;
  pins: SidebarPins;
  contextKey: string | number | undefined;
  children: (state: HostState) => ReactNode;
}) {
  return children(useHostState(data, pins, contextKey));
}

/** Gives `children` the state of the provider above, or state of the component's own. */
export function WithHostState({
  component,
  data,
  pins,
  contextKey,
  children,
}: {
  component: string;
  data: SidebarData | undefined;
  pins: SidebarPins | undefined;
  contextKey: string | number | undefined;
  children: (state: HostState) => ReactNode;
}) {
  const shared = useContext(HostStateContext);
  if (shared) return children(shared);
  if (!data || !pins) {
    throw new Error(
      `<${component}> needs \`data\` and \`pins\`, or an <AIGatorSidebarProvider> above it.`,
    );
  }
  return (
    <OwnHostState data={data} pins={pins} contextKey={contextKey}>
      {children}
    </OwnHostState>
  );
}
