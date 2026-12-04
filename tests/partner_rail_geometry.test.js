const assert = require('assert');
const fs = require('fs');
const path = require('path');
const test = require('node:test');

const {
  RAIL_WIDTH,
  PANE_WIDTH,
  railBounds,
  paneBounds,
  rectToBounds,
  sameBounds,
} = require('../shell/partner-rail-geometry');

const WORK = { x: 0, y: 0, width: 1920, height: 1040 };

test('rail width is 56', () => {
  assert.strictEqual(RAIL_WIDTH, 56);
});

test('rectToBounds converts edges to a size', () => {
  assert.deepStrictEqual(rectToBounds({ left: 100, top: 50, right: 900, bottom: 650 }), {
    x: 100,
    y: 50,
    width: 800,
    height: 600,
  });
});

test('docks beside the host when there is room', () => {
  const host = { x: 100, y: 50, width: 800, height: 600 };
  assert.deepStrictEqual(railBounds(host, WORK), { x: 900, y: 50, width: 56, height: 600 });
});

test('overlays the right edge below the host toolbar when the host leaves no room', () => {
  const host = { x: 100, y: 50, width: 1780, height: 600 };
  assert.deepStrictEqual(railBounds(host, WORK), { x: 1864, y: 160, width: 56, height: 490 });
});

test('a maximized window with a negative-offset frame is clamped to the work area', () => {
  const host = rectToBounds({ left: -8, top: -8, right: 1928, bottom: 1048 });
  assert.deepStrictEqual(railBounds(host, WORK), { x: 1864, y: 102, width: 56, height: 938 });
});

test('works on a second monitor with an offset work area', () => {
  const work = { x: 1920, y: 0, width: 1920, height: 1040 };
  const host = { x: 2000, y: 100, width: 800, height: 600 };
  assert.deepStrictEqual(railBounds(host, work), { x: 2800, y: 100, width: 56, height: 600 });
});

test('a host taller than the work area is cut at the bottom', () => {
  const host = { x: 100, y: 50, width: 800, height: 2000 };
  assert.deepStrictEqual(railBounds(host, WORK), { x: 900, y: 50, width: 56, height: 990 });
});

test('with a pane open the pane sits at the host edge and the dock after it', () => {
  const host = { x: 100, y: 50, width: 800, height: 600 };
  assert.deepStrictEqual(paneBounds(host, WORK), { x: 900, y: 50, width: PANE_WIDTH, height: 600 });
  assert.deepStrictEqual(railBounds(host, WORK, 56, PANE_WIDTH), {
    x: 900 + PANE_WIDTH,
    y: 50,
    width: 56,
    height: 600,
  });
});

test('pane and dock slide left together near the right screen edge', () => {
  const host = { x: 100, y: 50, width: 1500, height: 600 };
  assert.deepStrictEqual(paneBounds(host, WORK), { x: 1444, y: 160, width: PANE_WIDTH, height: 490 });
  assert.deepStrictEqual(railBounds(host, WORK, 56, PANE_WIDTH), {
    x: 1864,
    y: 160,
    width: 56,
    height: 490,
  });
});

test('sameBounds compares every field', () => {
  const a = { x: 1, y: 2, width: 3, height: 4 };
  assert.strictEqual(sameBounds(a, { ...a }), true);
  assert.strictEqual(sameBounds(a, { ...a, height: 5 }), false);
  assert.strictEqual(sameBounds(a, null), false);
});

test('packaged app includes the partner rail modules', () => {
  const pkg = JSON.parse(
    fs.readFileSync(path.join(__dirname, '..', 'shell', 'package.json'), 'utf8'),
  );
  assert(pkg.build.files.includes('partner-rail.js'));
  assert(pkg.build.files.includes('partner-pane.js'));
  assert(pkg.build.files.includes('partner-rail-geometry.js'));
});
