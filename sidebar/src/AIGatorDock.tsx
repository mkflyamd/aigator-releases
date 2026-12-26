'use client';

import { useEffect, useImperativeHandle, useRef, useState, type KeyboardEvent } from 'react';
import { ShadowHost } from './ShadowHost.js';
import { SourceIcon } from './SourceIcon.js';
import { EDGE, dockStyles } from './dockStyles.js';
import { PinIcon, RefreshIcon } from './icons.js';
import { WithHostState, type HostState } from './state.js';
import { useResolvedTheme } from './theme.js';
import type { AIGatorDockProps, DockView, SidebarSource } from './types.js';

/** Space between the dock and the name label, in px. */
const TIP_GAP = 8;

/**
 * How much the CSS `zoom` of the elements around it scales `element`. `getBoundingClientRect` gives
 * pixels of the window, while a style and `scrollTop` count in the element's own, zoomed ones.
 */
const zoomOf = (element: Element) =>
  (element as Element & { currentCSSZoom?: number }).currentCSSZoom || 1;

/** True where the name label can go in the top layer (the Popover API). */
const hasTopLayer = () =>
  typeof HTMLElement !== 'undefined' && typeof HTMLElement.prototype.showPopover === 'function';

/** Ref of the name label: show it in the top layer, where the browser has one. */
function raise(label: HTMLElement | null) {
  if (!label?.hasAttribute('popover')) return;
  try {
    label.showPopover();
  } catch {
    // The browser keeps a popover it could not open hidden. The entry's accessible name still
    // says what the label would have.
  }
}

const entryOf = (target: EventTarget | null) =>
  target instanceof Element ? target.closest<HTMLElement>('.entry') : null;

/** Whether the focus came from the keyboard; a click on an entry does not ask for its name. */
function keyboardFocus(target: Element) {
  try {
    return target.matches(':focus-visible');
  } catch {
    return true;
  }
}

/**
 * A slim vertical strip of app logos for the edge of the page. It does not open anything
 * itself: it tells the host which view the person chose (`onSelect`) and marks the one the host
 * says is open (`active`). Under an `AIGatorSidebarProvider` it shares the apps and pins the
 * sidebar has already read.
 */
export function AIGatorDock(props: AIGatorDockProps) {
  return (
    <WithHostState
      component="AIGatorDock"
      data={props.data}
      pins={props.pins}
      contextKey={props.contextKey}
    >
      {(state) => <Dock {...props} state={state} />}
    </WithHostState>
  );
}

function Dock({
  state,
  active = null,
  onSelect,
  onConnect,
  side = 'right',
  label = 'Apps',
  footer,
  ref,
  theme = 'auto',
  className,
  style,
  styleNonce,
}: AIGatorDockProps & { state: HostState }) {
  const { sources, pinned, connecting, loadSources, refresh } = state;
  useImperativeHandle(ref, () => ({ refresh }), [refresh]);

  const activeSource = typeof active === 'object' && active !== null ? active.source : null;
  // The last connect that failed, so its entry can say so.
  const [problem, setProblem] = useState<{ id: string; text: string } | null>(null);

  // A toolbar is one stop in the tab order; the arrow keys move inside it.
  const dockRef = useRef<HTMLDivElement>(null);
  const [current, setCurrent] = useState(0);
  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    const entries = [...(dockRef.current?.querySelectorAll<HTMLElement>('.entry') ?? [])];
    const at = entries.indexOf(event.target as HTMLElement);
    if (at < 0 || entries.length === 0) return;
    const last = entries.length - 1;
    const next =
      event.key === 'ArrowDown'
        ? at === last
          ? 0
          : at + 1
        : event.key === 'ArrowUp'
          ? at === 0
            ? last
            : at - 1
          : event.key === 'Home'
            ? 0
            : event.key === 'End'
              ? last
              : -1;
    if (next < 0) return;
    event.preventDefault();
    setCurrent(next);
    entries[next]?.focus();
    // Focusing scrolled the entry into view; its label goes where the entry is now.
    placeTip();
  };
  const entryCount = 1 + sources.list.length + (sources.status === 'error' ? 1 : 0);
  const tabStop = Math.min(current, entryCount - 1);
  /** Tab order and focus tracking for the entry at `index`. */
  const stop = (index: number) => ({
    tabIndex: index === tabStop ? 0 : -1,
    onFocus: () => setCurrent(index),
  });

  const choose = (view: DockView, isActive: boolean) => onSelect(isActive ? null : view);
  const connect = (source: SidebarSource) => {
    if (!onConnect || connecting.has(source.id)) return;
    setProblem(null);
    void state.connect(source, onConnect).then((text) => {
      if (text) setProblem({ id: source.id, text });
    });
  };

  // The apps scroll inside the capsule when there are more than fit. Faded edges say which way
  // there is more.
  const [apps, setApps] = useState<HTMLDivElement | null>(null);
  const [more, setMore] = useState({ up: false, down: false });
  const measure = () => {
    if (!apps) return;
    const up = apps.scrollTop > 1;
    const down = apps.scrollTop + apps.clientHeight < apps.scrollHeight - 1;
    setMore((prev) => (prev.up === up && prev.down === down ? prev : { up, down }));
  };
  // The active entry is brought into view when the host changes it. Only the capsule scrolls for
  // that, never the page, and the entry stops clear of the faded edge.
  useEffect(() => {
    const entry = apps?.querySelector<HTMLElement>('[aria-pressed="true"]');
    if (!apps || !entry) return;
    const view = apps.getBoundingClientRect();
    const box = entry.getBoundingClientRect();
    const zoom = zoomOf(apps);
    const above = (view.top - box.top) / zoom + EDGE;
    const below = (box.bottom - view.bottom) / zoom + EDGE;
    if (above > 0) apps.scrollTop -= above;
    else if (below > 0) apps.scrollTop += below;
  }, [apps, activeSource, sources.list.length]);

  // One name label for the whole dock, for the entry under the pointer or the one with keyboard
  // focus, whichever the person moved last. It is not inside the scrolling part, which would
  // clip it, and where the browser can it is drawn in the top layer, so nothing around the dock
  // clips or covers it.
  const frameRef = useRef<HTMLDivElement>(null);
  const hovered = useRef<HTMLElement | null>(null);
  const focused = useRef<HTMLElement | null>(null);
  const keysLast = useRef(false);
  const [tip, setTip] = useState<{ text: string; x: number; y: number } | null>(null);
  const topLayer = hasTopLayer();
  const placeTip = () => {
    const entry = keysLast.current
      ? (focused.current ?? hovered.current)
      : (hovered.current ?? focused.current);
    const frame = frameRef.current;
    const dock = dockRef.current;
    const text = entry?.isConnected ? entry.dataset.tip : undefined;
    if (!entry || !text || !frame || !dock) return setTip(null);
    const box = entry.getBoundingClientRect();
    const middle = box.top + box.height / 2;
    // An entry that has scrolled out of the capsule has no label until it is back.
    if (apps?.contains(entry)) {
      const view = apps.getBoundingClientRect();
      if (middle < view.top || middle > view.bottom) return setTip(null);
    }
    const edge = dock.getBoundingClientRect();
    // In the top layer the label is placed in the viewport, otherwise inside the frame.
    const origin = topLayer ? { left: 0, top: 0 } : frame.getBoundingClientRect();
    const zoom = zoomOf(dock);
    const left = dock.classList.contains('left');
    const x = ((left ? edge.right : edge.left) - origin.left) / zoom + (left ? TIP_GAP : -TIP_GAP);
    const y = (middle - origin.top) / zoom;
    setTip((prev) =>
      prev && prev.text === text && prev.x === x && prev.y === y ? prev : { text, x, y },
    );
  };
  // After every render: the list, an entry's label or the layout may have changed.
  useEffect(() => {
    measure();
    placeTip();
  });
  // Between renders: the room for the apps changed, or the page moved under a label.
  useEffect(() => {
    if (!apps) return;
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(measure);
    observer?.observe(apps);
    window.addEventListener('scroll', placeTip, true);
    window.addEventListener('resize', placeTip);
    return () => {
      observer?.disconnect();
      window.removeEventListener('scroll', placeTip, true);
      window.removeEventListener('resize', placeTip);
    };
    // `measure` and `placeTip` read only `apps`, refs and the DOM, so the ones from this render
    // stay right until `apps` changes.
  }, [apps]);
  const resolvedTheme = useResolvedTheme(theme);

  const count = pinned.length;
  const pinsActive = active === 'pins';
  const hasFooter = footer != null && typeof footer !== 'boolean';

  return (
    <ShadowHost
      css={dockStyles}
      nonce={styleNonce}
      className={className}
      style={style}
      theme={theme}
      slotted={
        hasFooter && (
          // `display: contents` lets what the host passed be centred in the dock as its own item.
          <div slot="footer" style={{ display: 'contents' }}>
            {footer}
          </div>
        )
      }
    >
      <div className="frame" ref={frameRef}>
        <div
          ref={dockRef}
          className={`dock ${side}`}
          role="toolbar"
          aria-orientation="vertical"
          aria-label={label}
          onKeyDown={onKeyDown}
          onMouseOver={(event) => {
            hovered.current = entryOf(event.target);
            if (hovered.current) keysLast.current = false;
            placeTip();
          }}
          onMouseLeave={() => {
            hovered.current = null;
            placeTip();
          }}
          onFocus={(event) => {
            focused.current = keyboardFocus(event.target) ? entryOf(event.target) : null;
            if (focused.current) keysLast.current = true;
            placeTip();
          }}
          onBlur={(event) => {
            // Moving on to another entry: its focus sets the label, without a gap in between.
            if (entryOf(event.relatedTarget)) return;
            focused.current = null;
            placeTip();
          }}
        >
          <button
            type="button"
            className="entry"
            aria-pressed={pinsActive}
            aria-label={
              count === 0 ? 'Pinned' : `Pinned, ${count} ${count === 1 ? 'item' : 'items'}`
            }
            data-tip="Pinned"
            onClick={() => choose('pins', pinsActive)}
            {...stop(0)}
          >
            <span className="glyph">
              <PinIcon filled={pinsActive} />
            </span>
            {count > 0 && (
              <span className="badge" aria-hidden="true">
                {count > 99 ? '99+' : count}
              </span>
            )}
          </button>
          <span className="rule" role="separator" />

          <div
            ref={setApps}
            className={`apps${more.up ? ' more-up' : ''}${more.down ? ' more-down' : ''}`}
            // The entries are the tab stops; a box that scrolls would otherwise be one as well.
            tabIndex={-1}
            onScroll={() => {
              measure();
              placeTip();
            }}
          >
            {sources.status === 'error' ? (
              <button
                type="button"
                className="entry"
                aria-label={`Could not load apps. ${sources.message} Try again`}
                data-tip="Could not load apps. Try again"
                onClick={() => void loadSources()}
                {...stop(1)}
              >
                <span className="glyph">
                  <RefreshIcon />
                </span>
              </button>
            ) : sources.status === 'loading' && sources.list.length === 0 ? (
              <div role="status">
                <span className="visually-hidden">Loading apps</span>
                <div className="skeleton" />
                <div className="skeleton" />
                <div className="skeleton" />
              </div>
            ) : (
              sources.list.map((source, index) => {
                const isActive = source.id === activeSource;
                const failed = problem?.id === source.id ? problem.text : null;
                const busy = connecting.has(source.id);
                if (source.connected) {
                  return (
                    <button
                      key={source.id}
                      type="button"
                      className="entry"
                      aria-pressed={isActive}
                      aria-label={source.label}
                      data-tip={source.label}
                      onClick={() => choose({ source: source.id }, isActive)}
                      {...stop(index + 1)}
                    >
                      <SourceIcon source={source} id={source.id} theme={resolvedTheme} />
                    </button>
                  );
                }
                // Not connected: the entry starts the host's sign-in instead of opening a panel.
                const status = busy ? 'connecting' : (failed ?? 'not connected');
                return (
                  <button
                    key={source.id}
                    type="button"
                    className="entry"
                    data-off=""
                    data-problem={failed ? '' : undefined}
                    aria-label={`${source.label}, ${status}`}
                    aria-busy={busy}
                    aria-disabled={!onConnect || busy}
                    data-tip={
                      busy
                        ? `${source.label}: connecting…`
                        : onConnect
                          ? `Connect ${source.label}`
                          : `${source.label}: not connected`
                    }
                    onClick={() => connect(source)}
                    {...stop(index + 1)}
                  >
                    <SourceIcon source={source} id={source.id} theme={resolvedTheme} />
                    <span className="mark" aria-hidden="true" />
                  </button>
                );
              })
            )}
          </div>
          {hasFooter && (
            // The host's own content, under the apps and outside the part that scrolls. It is
            // not an entry: the arrow keys and the name label leave it alone.
            <>
              <span className="rule" role="separator" />
              <div className="footer">
                <slot name="footer" />
              </div>
            </>
          )}
        </div>
        {tip && (
          // The entry's accessible name already says this; the label is for the eye.
          <span
            ref={raise}
            className={`tip ${side}`}
            popover={topLayer ? 'manual' : undefined}
            aria-hidden="true"
            style={{ left: tip.x, top: tip.y }}
          >
            {tip.text}
          </span>
        )}
      </div>
      {problem && (
        <span className="visually-hidden" role="alert">
          {problem.text}
        </span>
      )}
    </ShadowHost>
  );
}
