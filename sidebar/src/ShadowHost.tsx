import { useEffect, useRef, useState, type CSSProperties, type ReactNode } from 'react';
import { createPortal } from 'react-dom';

interface ShadowHostProps {
  css: string;
  /** Nonce for the `<style>` fallback. */
  nonce?: string;
  className?: string;
  style?: CSSProperties;
  theme: string;
  /**
   * Host content shown through a `<slot>` in `children`. It stays in the page's own DOM, as a
   * child of the outer element, so the page's styles apply to it.
   */
  slotted?: ReactNode;
  children: ReactNode;
}

// One parsed stylesheet per document, shared by every sidebar on the page.
const sheets = new WeakMap<Document, Map<string, CSSStyleSheet>>();

/** Attach `css` as a constructable stylesheet. False where the browser cannot (then use `<style>`). */
function adoptStyles(root: ShadowRoot, css: string): boolean {
  const doc = root.ownerDocument;
  const Sheet = doc.defaultView?.CSSStyleSheet;
  if (!Sheet || !('adoptedStyleSheets' in root) || !('replaceSync' in Sheet.prototype)) {
    return false;
  }
  try {
    let perDoc = sheets.get(doc);
    if (!perDoc) sheets.set(doc, (perDoc = new Map()));
    let sheet = perDoc.get(css);
    if (!sheet) {
      sheet = new Sheet();
      sheet.replaceSync(css);
      perDoc.set(css, sheet);
    }
    if (!root.adoptedStyleSheets.includes(sheet)) {
      root.adoptedStyleSheets = [...root.adoptedStyleSheets, sheet];
    }
    return true;
  } catch {
    return false;
  }
}

/**
 * Renders `children` inside an open shadow root on a plain `<div>`. On the server and during
 * hydration only the empty `<div>` is rendered; the content appears once the root is attached.
 */
export function ShadowHost({
  css,
  nonce,
  className,
  style,
  theme,
  slotted,
  children,
}: ShadowHostProps) {
  const hostRef = useRef<HTMLDivElement>(null);
  const [mount, setMount] = useState<{ root: ShadowRoot; adopted: boolean } | null>(null);

  useEffect(() => {
    const host = hostRef.current;
    if (!host) return;
    // An element can only ever have one shadow root; reuse it when effects run twice.
    const root = host.shadowRoot ?? host.attachShadow({ mode: 'open' });
    setMount({ root, adopted: adoptStyles(root, css) });
  }, [css]);

  return (
    <div ref={hostRef} className={className} style={style} data-theme={theme}>
      {/* Only once the shadow root exists: before that, slotted content would show unplaced. */}
      {mount && slotted}
      {mount &&
        createPortal(
          <>
            {!mount.adopted && <style nonce={nonce}>{css}</style>}
            {children}
          </>,
          mount.root,
        )}
    </div>
  );
}
