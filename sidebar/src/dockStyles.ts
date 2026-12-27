// The dock's stylesheet, attached to its own shadow root like the sidebar's. Hosts theme it
// through the `--aigator-dock-*` custom properties; each has a light and a dark default.

const css = String.raw;

/**
 * Height in px of the faded edge that says the apps go on. An entry brought into view stops
 * clear of it.
 */
export const EDGE = 18;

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
    /* A column that may not grow past the room it is given: with more apps than fit, the apps
       scroll inside the capsule. The room is the height of the container or, where that has
       none, a max-height the host sets on the outer element. */
    display: inline-flex;
    flex-direction: column;
    vertical-align: top;
    max-height: 100%;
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

  .frame {
    position: relative;
    display: flex;
    flex-direction: column;
    min-height: 0;
  }
  .dock {
    display: flex;
    flex-direction: column;
    align-items: center;
    min-height: 0;
    gap: var(--gap);
    padding: var(--pad);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    background: var(--bg);
    box-shadow: var(--shadow);
  }
  .rule {
    flex: none;
    width: 60%;
    height: 1px;
    background: var(--border);
  }
  /* The apps: the part that scrolls. The pinned entry above it always stays in view, and so
     does the host's footer below it, where there is one. The padding (taken back by the margin)
     keeps the active mark and the focus ring inside the scrolling box, where they are not
     clipped. */
  .apps {
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: var(--gap);
    min-height: 0;
    margin: -3px calc(-1 * var(--pad));
    padding: 3px var(--pad);
    overflow-x: hidden;
    overflow-y: auto;
    overscroll-behavior: contain;
    /* An entry scrolled into view by keyboard focus stops clear of the faded edge. */
    scroll-padding-block: ${EDGE}px;
    scrollbar-width: none;
  }
  .apps::-webkit-scrollbar {
    display: none;
  }
  /* However little room there is, one app shows. */
  .apps:not(:empty) {
    min-height: calc(var(--icon) + 18px);
  }
  .apps:focus {
    outline: none;
  }
  .apps.more-up {
    -webkit-mask-image: linear-gradient(to bottom, transparent, #000 ${EDGE}px);
    mask-image: linear-gradient(to bottom, transparent, #000 ${EDGE}px);
  }
  .apps.more-down {
    -webkit-mask-image: linear-gradient(to top, transparent, #000 ${EDGE}px);
    mask-image: linear-gradient(to top, transparent, #000 ${EDGE}px);
  }
  .apps.more-up.more-down {
    -webkit-mask-image: linear-gradient(
      to bottom,
      transparent,
      #000 ${EDGE}px,
      #000 calc(100% - ${EDGE}px),
      transparent
    );
    mask-image: linear-gradient(
      to bottom,
      transparent,
      #000 ${EDGE}px,
      #000 calc(100% - ${EDGE}px),
      transparent
    );
  }

  /* The host's content at the foot of the capsule, under the apps. It keeps its size while the
     apps above it give way and scroll, and what is in it is centred as an entry is. */
  .footer {
    flex: none;
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: var(--gap);
  }

  .entry {
    position: relative;
    flex: none;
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

  /* The name of the entry under the pointer or with keyboard focus, shown beside the dock,
     level with its entry. One element, outside the scrolling part. Where the browser has a top
     layer it is a popover, placed in the viewport above everything on the page; elsewhere it is
     placed inside the frame. The reset lines undo the browser's own popover look. */
  .tip {
    position: absolute;
    z-index: 1;
    inset: auto;
    width: max-content;
    height: auto;
    margin: 0;
    padding: 4px 8px;
    border: 0;
    border-radius: 6px;
    overflow: visible;
    background: var(--tip-bg);
    color: var(--tip-text);
    font-size: 12px;
    white-space: nowrap;
    pointer-events: none;
    transform: translateY(-50%);
    animation: tip-in 0.12s;
  }
  .tip[popover] {
    position: fixed;
  }
  /* The dock is on the right: the label ends where the dock begins. */
  .tip.right {
    transform: translate(-100%, -50%);
  }
  @keyframes tip-in {
    from {
      opacity: 0;
    }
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
    .tip,
    .entry[aria-busy='true'] .avatar {
      animation: none;
    }
    .entry,
    .entry::before {
      transition: none;
    }
  }
`;
