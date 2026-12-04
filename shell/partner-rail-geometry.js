const RAIL_WIDTH = 56;
const PANE_WIDTH = 420;
const MIN_HEIGHT = 200;
const OVERLAY_TOP_INSET = 110;

function rectToBounds({ left, top, right, bottom }) {
  return { x: left, y: top, width: right - left, height: bottom - top };
}

// Pane (if any) then dock, left to right, starting at the host's right edge.
function strip(host, workArea, railWidth, paneWidth) {
  const workRight = workArea.x + workArea.width;
  const workBottom = workArea.y + workArea.height;
  const total = paneWidth + railWidth;
  const beside = host.x + host.width + total <= workRight;
  const x = beside ? host.x + host.width : workRight - total;
  // Overlaying the host: stay below its title bar and toolbar so they remain usable.
  const top = beside ? host.y : host.y + OVERLAY_TOP_INSET;
  const y = Math.min(Math.max(top, workArea.y), workBottom - MIN_HEIGHT);
  const bottom = Math.min(host.y + host.height, workBottom);
  return { x, y, height: Math.max(bottom - y, MIN_HEIGHT) };
}

function railBounds(host, workArea, railWidth = RAIL_WIDTH, paneWidth = 0) {
  const s = strip(host, workArea, railWidth, paneWidth);
  return { x: s.x + paneWidth, y: s.y, width: railWidth, height: s.height };
}

function paneBounds(host, workArea, paneWidth = PANE_WIDTH, railWidth = RAIL_WIDTH) {
  const s = strip(host, workArea, railWidth, paneWidth);
  return { x: s.x, y: s.y, width: paneWidth, height: s.height };
}

function sameBounds(a, b) {
  return (
    !!a && !!b && a.x === b.x && a.y === b.y && a.width === b.width && a.height === b.height
  );
}

module.exports = { RAIL_WIDTH, PANE_WIDTH, rectToBounds, railBounds, paneBounds, sameBounds };
