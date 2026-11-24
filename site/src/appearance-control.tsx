import { type KeyboardEvent, useId, useRef } from 'react';
import { Monitor, Moon, Sun } from 'lucide-react';
import { type Appearance, chooseAppearance, useAppearance } from '@/appearance';

/* The appearance control: one radio group, Light / Dark / System. Arrow keys move the choice (and the focus with
   it), as in any radio group; only the chosen option is in the tab order. `cards` is the account dashboard's
   setting, each option with a small preview of the interface; `compact` is the footer's three small buttons. */
const OPTIONS: { value: Appearance; label: string; hint: string; icon: typeof Sun }[] = [
  { value: 'light', label: 'Light', hint: 'Bright surfaces', icon: Sun },
  { value: 'dark', label: 'Dark', hint: 'Easier in low light', icon: Moon },
  { value: 'system', label: 'System', hint: 'Follows this device', icon: Monitor },
];

export function AppearanceControl({ variant = 'compact', labelledBy }: { variant?: 'compact' | 'cards'; labelledBy?: string }) {
  const chosen = useAppearance();
  const group = useRef<HTMLDivElement>(null);
  const hintId = useId();
  const onKey = (event: KeyboardEvent<HTMLButtonElement>, index: number) => {
    const step = event.key === 'ArrowRight' || event.key === 'ArrowDown' ? 1
      : event.key === 'ArrowLeft' || event.key === 'ArrowUp' ? -1 : 0;
    if (!step) return;
    event.preventDefault();
    const next = (index + step + OPTIONS.length) % OPTIONS.length;
    chooseAppearance(OPTIONS[next].value);
    group.current?.querySelectorAll<HTMLButtonElement>('[role="radio"]')[next]?.focus();
  };
  return (
    <div ref={group} className={`appearance appearance-${variant}`} role="radiogroup" data-testid={`appearance-${variant}`}
      aria-label={labelledBy ? undefined : 'Appearance'} aria-labelledby={labelledBy}>
      {OPTIONS.map(({ value, label, hint, icon: Icon }, index) => (
        <button key={value} type="button" role="radio" className="appearance-option" aria-checked={chosen === value}
          tabIndex={chosen === value ? 0 : -1} data-appearance-choice={value} data-testid={`appearance-${variant}-${value}`}
          aria-describedby={variant === 'cards' ? `${hintId}-${value}` : undefined} title={variant === 'compact' ? `${label} appearance` : undefined}
          onClick={() => chooseAppearance(value)} onKeyDown={(event) => onKey(event, index)}>
          {variant === 'cards' && <span className={`appearance-preview appearance-preview-${value}`} aria-hidden="true"><i/><i/><i/></span>}
          <span className="appearance-label"><Icon size={variant === 'cards' ? 17 : 15} aria-hidden="true" /><span>{label}</span></span>
          {variant === 'cards' && <span className="appearance-hint" id={`${hintId}-${value}`}>{hint}</span>}
        </button>))}
    </div>
  );
}
