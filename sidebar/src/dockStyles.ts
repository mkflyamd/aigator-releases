// The dock's stylesheet, attached to its own shadow root like the sidebar's. Hosts theme it
// through the `--aigator-dock-*` custom properties; each has a light and a dark default.

const css = String.raw;

const LIGHT = css`
  --bg: var(--aigator-dock-bg, #ffffff);
  --border: var(--aigator-dock-border, #cbd5e1);
  --hover: var(--aigator-dock-hover, #e8eef5);
  --text: var(--aigator-dock-text, #0f172a);
  --muted: #64748b;
  --indicator: var(--aigator-dock-indicator, var(--aigator-sidebar-accent, #15803d));
  --badge-text: var(--aigator-dock-badge-text, #ffffff);
  --tip-bg: var(--aigator-dock-tooltip-bg, #0f172a);
  --tip-text: var(--aigator-dock-tooltip-text, #ffffff);
  --shadow: var(--aigator-dock-shadow, 0 6px 20px rgba(15, 23, 42, 0.14));
  --danger: #b91c1c;
  color-scheme: light;
`;

const DARK = css`
  --bg: var(--aigator-dock-bg, #1a2332);
  --border: var(--aigator-dock-border, #2a4a6b);
  --hover: var(--aigator-dock-hover, #2a3950);
  --text: var(--aigator-dock-text, #dbeafe);
  --muted: #8fa9c9;
  --indicator: var(--aigator-dock-indicator, var(--aigator-sidebar-accent, #4ade80));
  --badge-text: var(--aigator-dock-badge-text, #052e16);
  --tip-bg: var(--aigator-dock-tooltip-bg, #e2e8f0);
  --tip-text: var(--aigator-dock-tooltip-text, #0f172a);
  --shadow: var(--aigator-dock-shadow, 0 6px 20px rgba(0, 0, 0, 0.5));
  --danger: #f87171;
  color-scheme: dark;
`;

export const dockStyles = css`
  :host {
    ${LIGHT}
    --radius: var(--aigator-dock-radius, 16px);
    --pad: var(--aigator-dock-padding, 6px);
    --icon: var(--aigator-dock-icon-size, 28px);
    --gap: var(--aigator-dock-gap, 6px);
    --badge-bg: var(--aigator-dock-badge-bg, var(--indicator));
    display: inline-block;
    vertical-align: top;
    box-sizing: border-box;
    /* Text properties inherit across the shadow boundary; pin them so page styles stay out. */
    font: 400 13px / 1.3
      var(
        --aigator-dock-font,
        var(
          --aigator-sidebar-font,
          -apple-system,
          BlinkMacSystemFont,
          'Segoe UI',
          system-ui,
          sans-serif
        )
      );
    letter-spacing: normal;
    word-spacing: normal;
    text-align: start;
    text-indent: 0;
    text-transform: none;
    text-shadow: none;
    white-space: normal;
    color: var(--text);
  }
  :host([data-theme='dark']) {
    ${DARK}
  }
  @media (prefers-color-scheme: dark) {
    :host([data-theme='auto']) {
      ${DARK}
    }
  }

  *,
  *::before,
  *::after {
    box-sizing: border-box;
  }
  button {
    font: inherit;
    color: inherit;
    margin: 0;
    padding: 0;
    border: 0;
    background: none;
    cursor: pointer;
  }
  svg {
    display: block;
  }

  .dock {
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: var(--gap);
    padding: var(--pad);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    background: var(--bg);
    box-shadow: var(--shadow);
  }
  .rule {
    width: 60%;
    height: 1px;
    background: var(--border);
  }

  .entry {
    position: relative;
    display: flex;
    align-items: center;
    justify-content: center;
    width: calc(var(--icon) + 12px);
    height: calc(var(--icon) + 12px);
    /* Concentric with the dock's own corners. */
    border-radius: max(4px, calc(var(--radius) - var(--pad)));
    transition: background 0.15s;
  }
  .entry:hover,
  .entry[aria-pressed='true'] {
    background: var(--hover);
  }
  .entry:focus-visible {
    outline: 2px solid var(--indicator);
    outline-offset: 1px;
  }
  .entry[aria-disabled='true'] {
    cursor: default;
  }

  /* The active mark: a short bar on the edge of the dock that faces the panel. */
  .entry::before {
    content: '';
    position: absolute;
    top: 50%;
    width: 3px;
    height: 0;
    border-radius: 3px;
    background: var(--indicator);
    transform: translateY(-50%);
    transition: height 0.15s;
  }
  .right .entry::before {
    left: calc(-1 * var(--pad));
  }
  .left .entry::before {
    right: calc(-1 * var(--pad));
  }
  .entry[aria-pressed='true']::before {
    height: 55%;
  }

  /* The name, shown beside the dock on hover and on keyboard focus. */
  .entry::after {
    content: attr(data-tip);
    position: absolute;
    top: 50%;
    z-index: 1;
    padding: 4px 8px;
    border-radius: 6px;
    background: var(--tip-bg);
    color: var(--tip-text);
    font-size: 12px;
    white-space: nowrap;
    opacity: 0;
    pointer-events: none;
    transform: translateY(-50%);
    transition: opacity 0.12s;
  }
  .right .entry::after {
    right: calc(100% + var(--pad) + 8px);
  }
  .left .entry::after {
    left: calc(100% + var(--pad) + 8px);
  }
  .entry:hover::after,
  .entry:focus-visible::after {
    opacity: 1;
  }

  .glyph,
  .avatar {
    display: flex;
    align-items: center;
    justify-content: center;
    width: var(--icon);
    height: var(--icon);
  }
  .glyph svg {
    width: 64%;
    height: 64%;
  }
  .entry[aria-pressed='true'] .glyph {
    color: var(--indicator);
  }
  .avatar {
    border-radius: 28%;
    background: var(--hover);
    color: var(--muted);
    font-size: calc(var(--icon) * 0.5);
    font-weight: 700;
    overflow: hidden;
  }
  .avatar.logo {
    border-radius: 0;
    background: none;
    color: var(--text);
  }
  .avatar > img,
  .avatar > svg {
    width: 100%;
    height: 100%;
    object-fit: contain;
  }

  /* An app that is not connected: faded and grey, with a mark in the corner. */
  .entry[data-off] .avatar {
    opacity: 0.45;
    filter: grayscale(1);
  }
  .entry[aria-busy='true'] .avatar {
    animation: working 1.1s ease-in-out infinite;
  }
  .mark,
  .badge {
    position: absolute;
    top: 1px;
    inset-inline-end: 1px;
    border: 2px solid var(--bg);
    border-radius: 999px;
  }
  .mark {
    width: 12px;
    height: 12px;
    background: var(--muted);
  }
  .entry[data-problem] .mark {
    background: var(--danger);
  }
  .badge {
    min-width: 18px;
    height: 18px;
    padding: 0 3px;
    background: var(--badge-bg);
    color: var(--badge-text);
    font-size: 10px;
    font-weight: 700;
    line-height: 14px;
    text-align: center;
  }

  .skeleton {
    width: var(--icon);
    height: var(--icon);
    margin: 6px;
    border-radius: 28%;
    background: var(--hover);
    animation: pulse 1.2s ease-in-out infinite;
  }
  @keyframes pulse {
    50% {
      opacity: 0.45;
    }
  }
  @keyframes working {
    50% {
      opacity: 0.15;
    }
  }

  .visually-hidden {
    position: absolute;
    width: 1px;
    height: 1px;
    margin: -1px;
    overflow: hidden;
    clip-path: inset(50%);
    white-space: nowrap;
  }

  @media (prefers-reduced-motion: reduce) {
    .skeleton,
    .entry[aria-busy='true'] .avatar {
      animation: none;
    }
    .entry,
    .entry::before,
    .entry::after {
      transition: none;
    }
  }
`;
