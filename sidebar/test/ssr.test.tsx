// @vitest-environment node
import { renderToString } from 'react-dom/server';
import { AIGatorSidebar } from '../src/index.js';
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
