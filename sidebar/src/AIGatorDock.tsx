'use client';

import { useImperativeHandle, useRef, useState, type KeyboardEvent } from 'react';
import { ShadowHost } from './ShadowHost.js';
import { SourceIcon } from './SourceIcon.js';
import { dockStyles } from './dockStyles.js';
import { PinIcon, RefreshIcon } from './icons.js';
import { WithHostState, type HostState } from './state.js';
import type { AIGatorDockProps, DockView, SidebarSource } from './types.js';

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

  const count = pinned.length;
  const pinsActive = active === 'pins';

  return (
    <ShadowHost
      css={dockStyles}
      nonce={styleNonce}
      className={className}
      style={style}
      theme={theme}
    >
      <div
        ref={dockRef}
        className={`dock ${side}`}
        role="toolbar"
        aria-orientation="vertical"
        aria-label={label}
        onKeyDown={onKeyDown}
      >
        <button
          type="button"
          className="entry"
          aria-pressed={pinsActive}
          aria-label={count === 0 ? 'Pinned' : `Pinned, ${count} ${count === 1 ? 'item' : 'items'}`}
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
                  <SourceIcon source={source} id={source.id} />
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
                <SourceIcon source={source} id={source.id} />
                <span className="mark" aria-hidden="true" />
              </button>
            );
          })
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
