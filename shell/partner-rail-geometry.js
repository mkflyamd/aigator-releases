const RAIL_WIDTH = 340;
const MIN_HEIGHT = 200;

function rectToBounds({ left, top, right, bottom }) {
  return { x: left, y: top, width: right - left, height: bottom - top };
}

function railBounds(host, workArea, railWidth = RAIL_WIDTH) {
  const workRight = workArea.x + workArea.width;
  const workBottom = workArea.y + workArea.height;
  const beside = host.x + host.width + railWidth <= workRight;
  const x = beside ? host.x + host.width : workRight - railWidth;
  const y = Math.min(Math.max(host.y, workArea.y), workBottom - MIN_HEIGHT);
  const bottom = Math.min(host.y + host.height, workBottom);
  return { x, y, width: railWidth, height: Math.max(bottom - y, MIN_HEIGHT) };
}

function sameBounds(a, b) {
  return (
    !!a && !!b && a.x === b.x && a.y === b.y && a.width === b.width && a.height === b.height
  );
}

module.exports = { RAIL_WIDTH, rectToBounds, railBounds, sameBounds };
