import userEvent from '@testing-library/user-event';
import { AIGatorSidebar } from '../src/index.js';
import { makeHost, renderInShadow } from './helpers.js';

// The renderer is a chunk of its own that is fetched on first use. This is that fetch failing.
vi.mock('../src/Markdown.js', () => {
  throw new Error('The chunk could not be loaded.');
});

it('shows a Markdown body as plain text when the renderer cannot be loaded', async () => {
  const user = userEvent.setup();
  const { data, pins } = makeHost();
  data.getItem.mockResolvedValue({
    source: 'jira',
    id: 'PROJ-123',
    label: 'PROJ-123: Fix login redirect',
    body: '## Summary\nStill **readable**.',
    bodyFormat: 'markdown',
  });
  const { panel, root } = renderInShadow(
    <AIGatorSidebar data={data} pins={pins} view={{ source: 'jira' }} />,
  );
  await user.click(await panel.findByRole('button', { name: /^PROJ-123/ }));

  expect(await panel.findByText(/Still \*\*readable\*\*\./)).toBeTruthy();
  expect(root.querySelector('.body-text')?.textContent).toBe('## Summary\nStill **readable**.');
  expect(root.querySelector('.md')).toBeNull();
});
