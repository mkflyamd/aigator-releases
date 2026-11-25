import { waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { AIGatorSidebar, type SidebarItemDetail } from '../src/index.js';
import { makeHost, renderInShadow } from './helpers.js';

/** Open PROJ-123 with this body and return the rendered body element. */
async function openBody(
  body: string,
  detail: Partial<SidebarItemDetail> = { bodyFormat: 'markdown' },
  onOpenUrl?: (url: string) => void,
) {
  const user = userEvent.setup();
  const { data, pins } = makeHost();
  data.getItem.mockResolvedValue({
    source: 'jira',
    id: 'PROJ-123',
    label: 'PROJ-123: Fix login redirect',
    body,
    ...detail,
  });
  const view = renderInShadow(
    <AIGatorSidebar data={data} pins={pins} view={{ source: 'jira' }} onOpenUrl={onOpenUrl} />,
  );
  await user.click(await view.panel.findByRole('button', { name: /^PROJ-123/ }));
  await waitFor(() => expect(view.root.querySelector('.md, .body-text')).not.toBeNull());
  return { ...view, user, md: view.root.querySelector<HTMLElement>('.md, .body-text')! };
}

const texts = (root: Element, selector: string) =>
  [...root.querySelectorAll(selector)].map((el) => el.textContent);

// What a host passed for a real ticket (names changed).
const TICKET = [
  '## Summary',
  '`libfoo` 2.6 is incompatible with \\*\\*urllib3 >= 2.0\\*\\*. Its generated REST layer calls `getheaders()` / `getheader()`, both \\*\\*removed in urllib3 2.0\\*\\*.',
  'Net effect: the library cannot report \\*why\\* a call failed.',
  '## Environment',
  '|Component|Version|',
  '|---|---|',
  '|libfoo|2.6|',
].join('\n');

describe('a Markdown body', () => {
  it('renders the ticket a host sent: headings, code, a table, and escaped asterisks as asterisks', async () => {
    const { md } = await openBody(TICKET);

    expect(md.className).toBe('md');
    expect(texts(md, 'h5')).toEqual(['Summary', 'Environment']);
    expect(texts(md, 'p code')).toEqual(['libfoo', 'getheaders()', 'getheader()']);
    // `\*\*` is two literal asterisks in Markdown: shown as written, not as bold.
    expect(md.querySelector('strong, em')).toBeNull();
    const paragraph = md.querySelector('p')!.textContent!;
    expect(paragraph).toContain('incompatible with **urllib3 >= 2.0**.');
    expect(paragraph).toContain('both **removed in urllib3 2.0**.');
    expect(paragraph).toContain('cannot report *why* a call failed.');
    expect(md.textContent).not.toContain('\\');
    expect(md.textContent).not.toContain('##');
    expect(md.textContent).not.toContain('|');

    expect(texts(md, 'table thead th')).toEqual(['Component', 'Version']);
    expect(texts(md, 'table tbody td')).toEqual(['libfoo', '2.6']);
    // The table sits in a box of its own that can scroll and be reached by keyboard.
    const box = md.querySelector('table')!.parentElement!;
    expect(box.className).toBe('md-table');
    expect(box.tabIndex).toBe(0);
  });

  it('renders emphasis, lists, quotes, rules, code blocks and aligned tables', async () => {
    const { md } = await openBody(
      [
        '# Title',
        'Some **bold**, *italic*, ~~gone~~ and `code`. AT&amp;T &#169; 2026  ',
        'next line',
        '',
        '1. one',
        '2. two',
        '   - nested **item**',
        '',
        '- [x] done',
        '- [ ] todo',
        '',
        '> quoted *text*',
        '',
        '---',
        '',
        '```py',
        'if a < b and "x" > y:',
        '    print("<b>not bold</b>")',
        '```',
        '',
        '| Left | Centre | Right |',
        '|:-----|:------:|------:|',
        '| `a` | **b**<br>c | 3 |',
      ].join('\n'),
    );

    expect(md.querySelector('h4')?.textContent).toBe('Title');
    expect(md.querySelector('strong')?.textContent).toBe('bold');
    expect(md.querySelector('em')?.textContent).toBe('italic');
    expect(md.querySelector('del')?.textContent).toBe('gone');
    expect(md.querySelector('p')?.textContent).toContain('AT&T © 2026');
    expect(md.querySelector('p br')).not.toBeNull();

    expect(texts(md, 'ol > li')).toEqual(['one', 'twonested item']);
    expect(md.querySelector('ol > li ul li strong')?.textContent).toBe('item');
    const boxes = [...md.querySelectorAll<HTMLInputElement>('li.md-task input[type="checkbox"]')];
    expect(boxes.map((box) => [box.checked, box.disabled])).toEqual([
      [true, true],
      [false, true],
    ]);
    expect(md.querySelector('blockquote em')?.textContent).toBe('text');
    expect(md.querySelector('hr')).not.toBeNull();
    // Code is text, character for character.
    expect(md.querySelector('pre code')?.textContent).toBe(
      'if a < b and "x" > y:\n    print("<b>not bold</b>")',
    );
    expect(md.querySelector('pre b')).toBeNull();

    const cells = [...md.querySelectorAll<HTMLElement>('tbody td')];
    expect(cells.map((cell) => cell.style.textAlign)).toEqual(['left', 'center', 'right']);
    expect(cells[0]!.querySelector('code')?.textContent).toBe('a');
    expect(cells[1]!.querySelector('strong')?.textContent).toBe('b');
    expect(cells[1]!.querySelector('br')).not.toBeNull();
  });

  it('makes web links real links and sends them through onOpenUrl', async () => {
    const onOpenUrl = vi.fn();
    const { md, user } = await openBody(
      'See [the docs](https://docs.example.com/a "Docs") or https://example.com/bare.',
      { bodyFormat: 'markdown' },
      onOpenUrl,
    );
    const links = [...md.querySelectorAll('a')];

    expect(links.map((a) => [a.textContent, a.getAttribute('href')])).toEqual([
      ['the docs', 'https://docs.example.com/a'],
      ['https://example.com/bare', 'https://example.com/bare'],
    ]);
    for (const a of links) {
      expect(a.getAttribute('target')).toBe('_blank');
      expect(a.getAttribute('rel')).toBe('noopener noreferrer');
    }
    await user.click(links[0]!);
    expect(onOpenUrl).toHaveBeenCalledWith(
      'https://docs.example.com/a',
      expect.objectContaining({ source: 'jira', id: 'PROJ-123' }),
    );
  });

  it('never turns host text into markup: HTML is shown as text and unsafe links are not links', async () => {
    const hostile = [
      '<script>window.__pwned = 1</script>',
      '',
      '<img src="x" onerror="window.__pwned = 2">',
      '',
      '<div onclick="window.__pwned = 3">click me</div>',
      '',
      'Inline <b onmouseover="window.__pwned = 4">bold</b> <iframe src="https://evil.example.com"></iframe>',
      '<a href="javascript:window.__pwned = 5">html link</a>',
      '',
      '[script link](javascript:window.__pwned=6) [data link](data:text/html,<script>1</script>)',
      '[vb link](vbscript:msgbox) [relative](/admin) [file](file:///etc/passwd) [JS](JaVaScRiPt:alert(1))',
      '',
      '![tracker](https://evil.example.com/pixel.png) ![bad](javascript:alert(1))',
      '',
      '<style>* { display: none }</style>',
    ].join('\n');
    const { md, root } = await openBody(hostile);

    // Nothing the host wrote became an element of its own.
    for (const tag of ['script', 'img', 'iframe', 'style', 'b', 'div', 'object', 'embed', 'form']) {
      expect(md.querySelector(tag), `<${tag}> in the rendered body`).toBeNull();
    }
    for (const el of md.querySelectorAll('*')) {
      for (const attribute of el.getAttributeNames()) {
        expect(attribute.startsWith('on'), `${el.tagName} has ${attribute}`).toBe(false);
      }
    }
    // The only link left is the one web address; the rest keep their words and lose the link.
    expect(
      [...md.querySelectorAll('a')].map((a) => [a.textContent, a.getAttribute('href')]),
    ).toEqual([['tracker', 'https://evil.example.com/pixel.png']]);
    for (const words of ['script link', 'data link', 'vb link', 'relative', 'file', 'JS', 'bad']) {
      expect(md.textContent).toContain(words);
    }
    // The HTML is still there to read, as characters.
    expect(md.textContent).toContain('<script>window.__pwned = 1</script>');
    expect(md.textContent).toContain('<img src="x" onerror="window.__pwned = 2">');
    expect(md.textContent).toContain('<b onmouseover="window.__pwned = 4">');
    expect((window as { __pwned?: number }).__pwned).toBeUndefined();
    // And the rest of the panel is as it was.
    expect(root.querySelector('.panel .header')).not.toBeNull();
  });

  it('leaves a body alone unless the host says it is Markdown', async () => {
    const { md } = await openBody(TICKET, {});

    expect(md.className).toBe('body-text');
    expect(md.textContent).toBe(TICKET);
    expect(md.querySelector('table, h5, code')).toBeNull();

    const explicit = await openBody(TICKET, { bodyFormat: 'text' });
    expect(explicit.md.className).toBe('body-text');
  });

  it('scrolls wide tables and code inside their own boxes', async () => {
    const { root } = await openBody(TICKET);
    const rules = [...root.adoptedStyleSheets[0]!.cssRules].map((rule) => rule.cssText);
    const ruleFor = (selector: string) => rules.find((rule) => rule.startsWith(`${selector} {`))!;

    expect(ruleFor('.md-table')).toContain('overflow-x: auto');
    expect(ruleFor('.md pre')).toContain('overflow-x: auto');
    expect(ruleFor('.md pre')).toContain('white-space: pre');
  });
});
