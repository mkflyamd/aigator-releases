// @vitest-environment node
import { renderToString } from 'react-dom/server';
import { AIGatorDock, AIGatorSidebar } from '../src/index.js';
import { makeHost } from './helpers.js';

it('renders on a server, where there is no window, as an empty placeholder', () => {
  expect(typeof window).toBe('undefined');
  const { data, pins } = makeHost();

  const html = renderToString(
    <AIGatorSidebar
      data={data}
      pins={pins}
      className="slot"
      headerActions={<button type="button">Pop out</button>}
      onClose={() => {}}
    />,
  );

  expect(html).toBe('<div class="slot" data-theme="auto"></div>');
  expect(data.listSources).not.toHaveBeenCalled();
  expect(pins.getPins).not.toHaveBeenCalled();
});

it('renders a dock on a server as an empty placeholder, its footer included', () => {
  const { data, pins } = makeHost();

  const html = renderToString(
    <AIGatorDock
      data={data}
      pins={pins}
      onSelect={() => {}}
      className="slot"
      footer={<button type="button">About</button>}
    />,
  );

  // The footer waits for the shadow root like the rest: without one it would show unplaced.
  expect(html).toBe('<div class="slot" data-theme="auto"></div>');
  expect(data.listSources).not.toHaveBeenCalled();
});
