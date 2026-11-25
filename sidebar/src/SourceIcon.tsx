import { isValidElement, useState } from 'react';
import { builtinLogos } from './builtinLogos.generated.js';
import type { SidebarSource } from './types.js';

/**
 * The logo of an app: what the host supplied on the source, else the built-in logo for a
 * well-known app id, else the first letter of its name.
 */
export function SourceIcon({ source, id }: { source: SidebarSource | undefined; id: string }) {
  // Image URLs that failed to load, so the next choice is shown instead.
  const [failed, setFailed] = useState<readonly string[]>([]);
  const icon = source?.icon;

  if (isValidElement(icon)) {
    return (
      <span className="avatar logo" aria-hidden="true">
        {icon}
      </span>
    );
  }
  // `null` is the host saying "no logo": straight to the monogram.
  const candidates = icon === null ? [] : [typeof icon === 'string' ? icon : '', builtinLogos[id]];
  const url = candidates.find((candidate) => candidate && !failed.includes(candidate));
  if (url) {
    return (
      <span className="avatar logo" aria-hidden="true">
        <img src={url} alt="" draggable={false} onError={() => setFailed([...failed, url])} />
      </span>
    );
  }
  const letter = (source?.label ?? id).trim().charAt(0).toUpperCase() || '?';
  return (
    <span className="avatar" aria-hidden="true">
      {letter}
    </span>
  );
}
