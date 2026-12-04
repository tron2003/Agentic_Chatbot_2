import { RouteMark } from './ui/Marks';
import type { Route } from '@/lib/types';
import { cn } from '@/lib/utils';

/**
 * The three paths a message can take, drawn still: a mark, the route's name and
 * what it does. The one a suggestion would take is brought forward on hover.
 * (It used to bend with the pointer; nothing on the home screen moves now.)
 */
const ORDER: Route[] = ['chat', 'rag', 'agent'];

interface Props {
  highlight: Route | null;
  descriptions: Record<Route, string>;
  labels: Record<Route, string>;
}

export function RouteMap({ highlight, descriptions, labels }: Props) {
  return (
    <ul className="space-y-3" aria-label="The three routes">
      {ORDER.map((r) => (
        <li
          key={r}
          className={cn(
            'flex items-center gap-3 transition-opacity duration-500',
            highlight && highlight !== r ? 'opacity-45' : 'opacity-100',
          )}
        >
          <RouteMark route={r} />
          <span className="text-[15px] font-medium text-ink">{labels[r]}</span>
          <span className="text-[14px] text-muted">{descriptions[r]}</span>
        </li>
      ))}
    </ul>
  );
}
