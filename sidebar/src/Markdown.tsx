import { lexer, type Token, type Tokens } from 'marked';
import { createElement, useMemo, type MouseEvent, type ReactNode } from 'react';
import { webUrl } from './util.js';

// Markdown as React elements. The text is split into tokens by `marked` and every token is turned
// into an element here, so nothing from the host is ever parsed as HTML: raw HTML in the text is
// shown as the characters it is, and a link is only a link when it is a web address.

interface MarkdownProps {
  text: string;
  /** Called for a click on a link. Call `event.preventDefault()` to open the link another way. */
  onLinkClick?(url: string, event: MouseEvent<HTMLAnchorElement>): void;
}

const ENTITIES: Record<string, string> = {
  amp: '&',
  lt: '<',
  gt: '>',
  quot: '"',
  apos: "'",
  nbsp: ' ',
};

/** `&amp;` and friends are the characters they name; the tokens keep them as written. */
function decodeEntities(text: string): string {
  if (!text.includes('&')) return text;
  return text.replace(/&(#x[0-9a-f]+|#\d+|[a-z]+);/gi, (whole, name: string) => {
    if (name[0] !== '#') return ENTITIES[name.toLowerCase()] ?? whole;
    const code = /^#x/i.test(name) ? parseInt(name.slice(2), 16) : parseInt(name.slice(1), 10);
    return code > 0 && code <= 0x10ffff ? String.fromCodePoint(code) : whole;
  });
}

export function Markdown({ text, onLinkClick }: MarkdownProps) {
  const tokens = useMemo(() => {
    try {
      return lexer(text, { gfm: true });
    } catch {
      return null;
    }
  }, [text]);
  // Text the tokenizer cannot handle is still text.
  if (!tokens) return <p className="body-text">{text}</p>;

  const link = (url: string | null, children: ReactNode, key: number) =>
    url ? (
      <a
        key={key}
        href={url}
        target="_blank"
        rel="noopener noreferrer"
        onClick={(event) => onLinkClick?.(url, event)}
      >
        {children}
      </a>
    ) : (
      // Not a web address (a script, a file, a relative path): the words stay, the link does not.
      <span key={key}>{children}</span>
    );

  const inline = (list: Token[] | undefined): ReactNode =>
    (list ?? []).map((token, key) => {
      const t = token as Tokens.Generic;
      switch (t.type) {
        case 'text':
          return t.tokens ? <span key={key}>{inline(t.tokens)}</span> : decodeEntities(t.text);
        case 'escape':
          return t.text as string;
        case 'strong':
          return <strong key={key}>{inline(t.tokens)}</strong>;
        case 'em':
          return <em key={key}>{inline(t.tokens)}</em>;
        case 'del':
          return <del key={key}>{inline(t.tokens)}</del>;
        case 'codespan':
          return <code key={key}>{t.text as string}</code>;
        case 'br':
          return <br key={key} />;
        case 'link':
          return link(webUrl(t.href), inline(t.tokens), key);
        case 'image':
          // Images are not loaded: a remote image would tell its server who opened the item.
          return link(webUrl(t.href), t.text || 'image', key);
        case 'html':
          // The one tag hosts use for layout inside table cells; every other tag is shown as text.
          return /^<br\s*\/?>$/i.test(t.text.trim()) ? <br key={key} /> : (t.text as string);
        default:
          return t.tokens ? <span key={key}>{inline(t.tokens)}</span> : (t.raw as string);
      }
    });

  const blocks = (list: Token[]): ReactNode =>
    list.map((token, key) => {
      const t = token as Tokens.Generic;
      switch (t.type) {
        case 'space':
        case 'def':
          return null;
        case 'heading':
          // The panel's own headings are h2 and h3; the text starts below them.
          return createElement(
            `h${Math.min(6, (t.depth as number) + 3)}`,
            { key, className: `md-h${Math.min(3, t.depth as number)}` },
            inline(t.tokens),
          );
        case 'paragraph':
          return <p key={key}>{inline(t.tokens)}</p>;
        case 'text':
          return <span key={key}>{inline(t.tokens ?? [token])}</span>;
        case 'code':
          return (
            <pre key={key}>
              <code>{t.text as string}</code>
            </pre>
          );
        case 'blockquote':
          return <blockquote key={key}>{blocks(t.tokens ?? [])}</blockquote>;
        case 'hr':
          return <hr key={key} />;
        case 'checkbox':
          return <input key={key} type="checkbox" checked={Boolean(t.checked)} disabled readOnly />;
        case 'list': {
          const list = t as Tokens.List;
          const items = list.items.map((item, index) => (
            <li key={index} className={item.task ? 'md-task' : undefined}>
              {blocks(item.tokens)}
            </li>
          ));
          return list.ordered ? (
            <ol key={key} start={typeof list.start === 'number' ? list.start : undefined}>
              {items}
            </ol>
          ) : (
            <ul key={key}>{items}</ul>
          );
        }
        case 'table': {
          const table = t as Tokens.Table;
          const align = (index: number) => {
            const side = table.align[index];
            return side ? { textAlign: side } : undefined;
          };
          return (
            // Its own scroll box: a wide table scrolls here instead of stretching the panel.
            <div key={key} className="md-table" tabIndex={0} role="group" aria-label="Table">
              <table>
                <thead>
                  <tr>
                    {table.header.map((cell, index) => (
                      <th key={index} style={align(index)}>
                        {inline(cell.tokens)}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {table.rows.map((row, rowIndex) => (
                    <tr key={rowIndex}>
                      {row.map((cell, index) => (
                        <td key={index} style={align(index)}>
                          {inline(cell.tokens)}
                        </td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          );
        }
        case 'html':
          // Raw HTML is never passed through. It is shown as the text it is.
          return <p key={key}>{(t.text as string).trim()}</p>;
        default:
          return t.tokens ? (
            <p key={key}>{inline(t.tokens)}</p>
          ) : (
            <p key={key}>{t.raw as string}</p>
          );
      }
    });

  return <div className="md">{blocks(tokens)}</div>;
}
