// The sidebar's whole stylesheet. It is attached to the component's shadow root, so none of it
// reaches the page and no page rule reaches the content. Hosts theme it through the
// `--aigator-sidebar-*` custom properties (custom properties do cross the shadow boundary); every
// one of them has a light and a dark default below.

const css = String.raw;

const LIGHT = css`
  --bg: var(--aigator-sidebar-bg, #ffffff);
  --surface: var(--aigator-sidebar-surface, #eef2f7);
  --border: var(--aigator-sidebar-border, #cbd5e1);
  --text: var(--aigator-sidebar-text, #0f172a);
  --muted: var(--aigator-sidebar-text-muted, #475569);
  --accent: var(--aigator-sidebar-accent, #15803d);
  --on-accent: var(--aigator-sidebar-on-accent, #ffffff);
  --danger: var(--aigator-sidebar-danger, #b91c1c);
  --switch-track: var(--aigator-sidebar-switch-track, #64748b);
  --switch-knob: var(--aigator-sidebar-switch-knob, #ffffff);
  color-scheme: light;
`;

const DARK = css`
  --bg: var(--aigator-sidebar-bg, #111827);
  --surface: var(--aigator-sidebar-surface, #1a2332);
  --border: var(--aigator-sidebar-border, #2a4a6b);
  --text: var(--aigator-sidebar-text, #dbeafe);
  --muted: var(--aigator-sidebar-text-muted, #8fa9c9);
  --accent: var(--aigator-sidebar-accent, #4ade80);
  --on-accent: var(--aigator-sidebar-on-accent, #052e16);
  --danger: var(--aigator-sidebar-danger, #f87171);
  --switch-track: var(--aigator-sidebar-switch-track, #64748b);
  --switch-knob: var(--aigator-sidebar-switch-knob, #0b1220);
  color-scheme: dark;
`;

export const styles = css`
  :host {
    ${LIGHT}
    --radius: var(--aigator-sidebar-radius, 8px);
    /* Lines between parts of the panel. Controls (fields, buttons) keep the border colour, so a
       host can have hairline dividers and still a clear edge on what can be clicked. */
    --divider: var(--aigator-sidebar-divider, var(--border));
    /* The switch has colours of its own: a host may make the background transparent or the
       border a faint hairline, and the switch must stay visible either way. */
    --switch-track-on: var(--aigator-sidebar-switch-track-on, var(--accent));
    display: block;
    box-sizing: border-box;
    min-width: 0;
    height: 100%;
    overflow: hidden;
    /* Text properties inherit across the shadow boundary; pin them so page styles stay out. */
    font: 400 var(--aigator-sidebar-font-size, 14px) / 1.4
      var(
        --aigator-sidebar-font,
        -apple-system,
        BlinkMacSystemFont,
        'Segoe UI',
        system-ui,
        sans-serif
      );
    letter-spacing: normal;
    word-spacing: normal;
    text-align: start;
    text-indent: 0;
    text-transform: none;
    text-shadow: none;
    white-space: normal;
    color: var(--text);
    background: var(--bg);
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
  button,
  input {
    font: inherit;
    color: inherit;
    margin: 0;
  }
  button {
    background: none;
    border: 0;
    padding: 0;
    cursor: pointer;
    text-align: inherit;
  }
  button:disabled {
    cursor: default;
    opacity: 0.55;
  }
  :focus-visible {
    outline: 2px solid var(--accent);
    outline-offset: 1px;
  }
  h2,
  h3,
  p,
  ul,
  dl,
  dd {
    margin: 0;
    padding: 0;
  }
  ul {
    list-style: none;
  }
  svg {
    display: block;
    flex: none;
  }

  .panel {
    display: flex;
    flex-direction: column;
    height: 100%;
    min-height: 0;
  }
  .header {
    display: flex;
    align-items: center;
    gap: 0.4em;
    min-height: 3em;
    padding: 0.4em 0.6em;
    border-bottom: 1px solid var(--divider);
  }
  .title {
    flex: 1;
    min-width: 0;
    font-size: 1em;
    font-weight: 600;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .title:focus {
    outline: none;
  }
  .icon-btn {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    flex: none;
    width: 2em;
    height: 2em;
    border-radius: var(--radius);
    color: var(--muted);
  }
  .icon-btn:hover:not(:disabled) {
    background: var(--surface);
    color: var(--text);
  }
  .icon-btn[data-pinned] {
    color: var(--accent);
  }
  .scroll {
    flex: 1;
    min-height: 0;
    overflow-y: auto;
    padding: 0.4em 0 0.8em;
  }

  .notice {
    display: flex;
    align-items: flex-start;
    gap: 0.5em;
    margin: 0.5em 0.6em 0;
    padding: 0.5em 0.6em;
    border: 1px solid var(--danger);
    border-radius: var(--radius);
    color: var(--danger);
    font-size: 0.9em;
  }
  .notice-text {
    flex: 1;
    min-width: 0;
    overflow-wrap: anywhere;
  }

  .section-head {
    display: flex;
    align-items: baseline;
    gap: 0.4em;
    padding: 0.8em 0.9em 0.3em;
    font-size: 0.78em;
    font-weight: 600;
    letter-spacing: 0.04em;
    text-transform: uppercase;
    color: var(--muted);
  }
  .count {
    font-weight: 400;
  }

  .row {
    display: flex;
    align-items: center;
    gap: 0.25em;
    padding: 0 0.4em;
  }
  .row-main {
    display: flex;
    align-items: center;
    gap: 0.6em;
    flex: 1;
    min-width: 0;
    padding: 0.45em 0.5em;
    border-radius: var(--radius);
  }
  button.row-main:hover:not(:disabled) {
    background: var(--surface);
  }
  .row-text {
    display: flex;
    flex-direction: column;
    flex: 1;
    min-width: 0;
  }
  .row-label,
  .row-sub {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .row-sub {
    font-size: 0.85em;
    color: var(--muted);
  }
  .chevron {
    color: var(--muted);
  }
  .avatar {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    flex: none;
    width: 1.7em;
    height: 1.7em;
    border-radius: 0.4em;
    background: var(--surface);
    color: var(--muted);
    font-size: 0.9em;
    font-weight: 700;
    overflow: hidden;
  }
  /* A logo stands on its own; only the monogram gets the tile behind it. */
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
  .status {
    flex: none;
    font-size: 0.8em;
    color: var(--muted);
  }
  .status.on {
    color: var(--accent);
  }

  .btn {
    flex: none;
    padding: 0.3em 0.7em;
    border: 1px solid var(--border);
    border-radius: var(--radius);
    font-size: 0.9em;
    font-weight: 600;
  }
  .btn:hover:not(:disabled) {
    background: var(--surface);
  }
  .btn.primary {
    border-color: var(--accent);
    background: var(--accent);
    color: var(--on-accent);
  }
  .btn.primary:hover:not(:disabled) {
    background: var(--accent);
    filter: brightness(1.08);
  }
  a.btn {
    display: inline-flex;
    align-items: center;
    gap: 0.35em;
    color: inherit;
    text-decoration: none;
  }

  .switch {
    display: inline-flex;
    align-items: center;
    gap: 0.45em;
    flex: none;
    padding: 0.2em;
    border-radius: 999px;
    font-size: 0.85em;
    color: var(--muted);
  }
  .switch-track {
    position: relative;
    flex: none;
    width: 2.2em;
    height: 1.25em;
    border-radius: 999px;
    background: var(--switch-track);
    transition: background 0.15s;
  }
  .switch-track::after {
    content: '';
    position: absolute;
    top: 0.15em;
    inset-inline-start: 0.15em;
    width: 0.95em;
    height: 0.95em;
    border-radius: 50%;
    background: var(--switch-knob);
    transition: inset-inline-start 0.15s;
  }
  .switch[aria-checked='true'] {
    color: var(--text);
  }
  .switch[aria-checked='true'] .switch-track {
    background: var(--switch-track-on);
  }
  .switch[aria-checked='true'] .switch-track::after {
    inset-inline-start: 1.1em;
  }

  .search {
    display: flex;
    align-items: center;
    gap: 0.5em;
    margin: 0.6em 0.6em 0.2em;
    padding: 0 0.6em;
    border: 1px solid var(--border);
    border-radius: var(--radius);
    color: var(--muted);
  }
  .search:focus-within {
    border-color: var(--accent);
  }
  .search input {
    flex: 1;
    min-width: 0;
    padding: 0.45em 0;
    border: 0;
    background: none;
    color: var(--text);
    outline: none;
  }
  .search input::placeholder {
    color: var(--muted);
    opacity: 1;
  }

  .empty {
    padding: 1.2em 0.9em;
    color: var(--muted);
    font-size: 0.9em;
  }
  .empty .btn {
    display: inline-block;
    margin-top: 0.6em;
    color: var(--text);
  }
  .skeleton {
    height: 2.2em;
    margin: 0.4em 0.9em;
    border-radius: var(--radius);
    background: var(--surface);
    animation: pulse 1.2s ease-in-out infinite;
  }
  @keyframes pulse {
    50% {
      opacity: 0.45;
    }
  }

  .detail {
    padding: 0.8em 0.9em;
  }
  .detail-title {
    font-size: 1.1em;
    font-weight: 600;
    overflow-wrap: anywhere;
  }
  .detail-title:focus {
    outline: none;
  }
  .detail-sub {
    margin-top: 0.2em;
    color: var(--muted);
    font-size: 0.9em;
    overflow-wrap: anywhere;
  }
  .actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.5em;
    margin: 0.8em 0;
  }
  .fields {
    display: grid;
    grid-template-columns: max-content 1fr;
    gap: 0.25em 0.9em;
    margin: 0.8em 0;
    font-size: 0.9em;
  }
  .fields dt {
    color: var(--muted);
  }
  .fields dd {
    min-width: 0;
    overflow-wrap: anywhere;
  }
  .body-text {
    margin: 0.8em 0 0;
    padding-top: 0.8em;
    border-top: 1px solid var(--divider);
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }

  /* A Markdown body. Sized for a narrow panel: what is wide scrolls inside its own box. */
  .md {
    margin: 0.8em 0 0;
    padding-top: 0.8em;
    border-top: 1px solid var(--divider);
    overflow-wrap: anywhere;
  }
  .md > :first-child {
    margin-top: 0;
  }
  .md > :last-child {
    margin-bottom: 0;
  }
  .md p,
  .md ul,
  .md ol,
  .md blockquote,
  .md pre,
  .md hr,
  .md-table {
    margin: 0 0 0.7em;
  }
  .md h4,
  .md h5,
  .md h6 {
    margin: 1.1em 0 0.4em;
    font-weight: 600;
    line-height: 1.3;
  }
  .md .md-h1 {
    font-size: 1.15em;
  }
  .md .md-h2 {
    font-size: 1.05em;
  }
  .md .md-h3 {
    font-size: 1em;
    color: var(--muted);
  }
  .md ul,
  .md ol {
    padding-inline-start: 1.4em;
  }
  .md ul {
    list-style: disc;
  }
  .md ol {
    list-style: decimal;
  }
  .md li > p {
    margin: 0 0 0.3em;
  }
  .md li > ul,
  .md li > ol {
    margin: 0.2em 0 0;
  }
  .md .md-task {
    list-style: none;
    margin-inline-start: -1.4em;
  }
  .md input[type='checkbox'] {
    margin: 0 0.45em 0 0;
    vertical-align: -0.1em;
  }
  .md a {
    color: var(--accent);
    text-decoration: underline;
    text-underline-offset: 0.15em;
  }
  .md code {
    padding: 0.1em 0.3em;
    border-radius: 0.3em;
    background: var(--surface);
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 0.9em;
  }
  .md pre {
    padding: 0.6em 0.7em;
    border-radius: var(--radius);
    background: var(--surface);
    overflow-x: auto;
    white-space: pre;
    overflow-wrap: normal;
  }
  .md pre code {
    padding: 0;
    background: none;
  }
  .md blockquote {
    padding-inline-start: 0.8em;
    border-inline-start: 3px solid var(--border);
    color: var(--muted);
  }
  .md blockquote > :last-child {
    margin-bottom: 0;
  }
  .md hr {
    height: 0;
    border: 0;
    border-top: 1px solid var(--divider);
  }
  .md-table {
    overflow-x: auto;
  }
  .md table {
    border-collapse: collapse;
    font-size: 0.92em;
    /* Cells break between words only, so a wide table overflows its box instead of squeezing. */
    overflow-wrap: normal;
  }
  .md th,
  .md td {
    padding: 0.3em 0.6em;
    border: 1px solid var(--divider);
    text-align: start;
    vertical-align: top;
  }
  .md th {
    background: var(--surface);
    font-weight: 600;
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
    .skeleton {
      animation: none;
    }
    .switch-track,
    .switch-track::after {
      transition: none;
    }
  }
`;
