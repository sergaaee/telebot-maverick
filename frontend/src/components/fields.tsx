import { useState, type ReactNode } from 'react';
import { HELP, type HelpKey } from '../helpTexts';
import Help from './Help';

/** Общие поля панели параметров (используются обычными режимами и режимом TradFi). */
export function Label({ text, help }: { text: string; help?: HelpKey }) {
  return (
    <span className="label">
      {text}
      {help && <Help text={HELP[help]} />}
    </span>
  );
}

export function Num({ label, help, value, onChange, step = 0.05, suffix, placeholder }: {
  label: string; help: HelpKey; value: number | null; onChange: (v: number | null) => void; step?: number; suffix?: string; placeholder?: string;
}) {
  return (
    <label className="field">
      <Label text={label} help={help} />
      <span className="input-wrap">
        <input type="number" step={step} placeholder={placeholder} value={value ?? ''} onChange={(e) => onChange(e.target.value === '' ? null : Number(e.target.value))} />
        {suffix && <em>{suffix}</em>}
      </span>
    </label>
  );
}

/** Текстовое поле для чисел «как в наборах tradfi_smart»: строка с точкой или запятой, пустая строка — «не задано». */
export function Txt({ label, help, value, onChange, suffix, placeholder, invalid, testId }: {
  label: string; help: HelpKey; value: string; onChange: (v: string) => void; suffix?: string; placeholder?: string; invalid?: boolean; testId?: string;
}) {
  return (
    <label className="field">
      <Label text={label} help={help} />
      <span className="input-wrap">
        <input type="text" inputMode="decimal" className={`tf-in${invalid ? ' bad' : ''}`} placeholder={placeholder} value={value} onChange={(e) => onChange(e.target.value)} data-testid={testId} aria-invalid={invalid || undefined} />
        {suffix && <em>{suffix}</em>}
      </span>
    </label>
  );
}

export function Section({ title, help, children, open = true }: { title: string; help?: HelpKey; children: ReactNode; open?: boolean }) {
  const [o, setO] = useState(open);
  return (
    <section className="group">
      <div className="group-head">
        <button className="group-title" onClick={() => setO(!o)} type="button">
          <span>{o ? '▾' : '▸'}</span> {title}
        </button>
        {help && <Help text={HELP[help]} />}
      </div>
      {o && <div className="group-body">{children}</div>}
    </section>
  );
}

/** Переключатель единиц стопа и тейков: % от цены входа или число ATR. */
export function UnitSwitch({ value, onChange, testId }: { value: 'pct' | 'atr'; onChange: (v: 'pct' | 'atr') => void; testId: string }) {
  return (
    <div className="seg seg-sm" data-testid={testId}>
      {([['pct', '%'], ['atr', 'ATR']] as const).map(([k, t]) => (
        <button type="button" key={k} className={value === k ? 'on' : ''} onClick={() => onChange(k)} data-testid={`${testId}-${k}`}>{t}</button>
      ))}
    </div>
  );
}
