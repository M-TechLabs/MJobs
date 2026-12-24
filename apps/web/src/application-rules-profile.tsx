import React from 'react';

export type ProfileApplicationRule = {
  id: string;
  field: string;
  op: string;
  value?: unknown;
  allow_unknown: boolean;
};

export type ProfileApplicationRulesValue = {
  enabled: boolean;
  rules: ProfileApplicationRule[];
};

export type ProfileApplicationRulesProps = {
  value: ProfileApplicationRulesValue;
  onValueChange: (value: ProfileApplicationRulesValue) => void;
  disabled?: boolean;
};

const OPERATORS = [
  ['gte', 'at least'], ['gt', 'greater than'], ['lte', 'at most'], ['lt', 'less than'],
  ['eq', 'equals'], ['ne', 'does not equal'], ['is_true', 'is true'], ['is_false', 'is false'],
  ['in', 'is one of'], ['not_in', 'is not one of'], ['level_below', 'below experience level'],
  ['salary_minimum', 'meets minimum salary'],
] as const;

const NO_VALUE_OPERATORS = new Set(['is_true', 'is_false']);
const NUMBER_OPERATORS = new Set(['gte', 'gt', 'lte', 'lt', 'salary_minimum']);

function newRule(rules: ProfileApplicationRule[]): ProfileApplicationRule {
  let index = rules.length + 1;
  while (rules.some(rule => rule.id === `profile-rule-${index}`)) index += 1;
  return { id: `profile-rule-${index}`, field: 'match_score', op: 'gte', value: 85, allow_unknown: false };
}

function defaultValue(op: string): unknown {
  if (NUMBER_OPERATORS.has(op)) return 0;
  if (op === 'in' || op === 'not_in') return [''];
  if (op === 'level_below') return 'SENIOR';
  if (NO_VALUE_OPERATORS.has(op)) return undefined;
  return '';
}

function updateRule(
  value: ProfileApplicationRulesValue,
  onValueChange: ProfileApplicationRulesProps['onValueChange'],
  id: string,
  patch: Partial<ProfileApplicationRule>,
) {
  onValueChange({
    ...value,
    rules: value.rules.map(rule => rule.id === id ? { ...rule, ...patch } : rule),
  });
}

export function ProfileApplicationRules({ value, onValueChange, disabled = false }: ProfileApplicationRulesProps) {
  const changeEnabled = (enabled: boolean) => onValueChange({ ...value, enabled });
  const addRule = () => onValueChange({ ...value, rules: [...value.rules, newRule(value.rules)] });
  const removeRule = (id: string) => onValueChange({ ...value, rules: value.rules.filter(rule => rule.id !== id) });

  return <section className="panel" aria-labelledby="profile-application-rules-heading">
    <h2 id="profile-application-rules-heading">Automatic application rules</h2>
    <p className="muted">Every rule must pass. Missing information blocks a rule unless you allow unknown values for that rule.</p>
    <p role="note">These rules can only add eligibility checks. They do not enable or submit applications.</p>
    <label>
      <input type="checkbox" aria-label="Enable this profile’s application rules"
        checked={value.enabled} disabled={disabled || value.rules.length === 0}
        onChange={event => changeEnabled(event.currentTarget.checked)}/>
      Apply these rules to this profile
    </label>
    {value.rules.length === 0
      ? <p className="muted">No rules yet. Add a rule before enabling this profile’s rule checks.</p>
      : <div aria-label="Profile application rules">
        {value.rules.map((rule, index) => {
          const noValue = NO_VALUE_OPERATORS.has(rule.op);
          const numeric = NUMBER_OPERATORS.has(rule.op);
          const label = `Rule ${index + 1}`;
          return <fieldset key={rule.id} className="panel">
            <legend>{label}</legend>
            <label>{label} field
              <input aria-label={`${label} field`} value={rule.field} disabled={disabled}
                onChange={event => updateRule(value, onValueChange, rule.id, { field: event.currentTarget.value })}/>
            </label>
            <label>{label} condition
              <select aria-label={`${label} condition`} value={rule.op} disabled={disabled}
                onChange={event => {
                  const op = event.currentTarget.value;
                  updateRule(value, onValueChange, rule.id, {
                    op,
                    ...(NO_VALUE_OPERATORS.has(op) ? { value: undefined } : { value: defaultValue(op) }),
                  });
                }}>
                {OPERATORS.map(([op, text]) => <option key={op} value={op}>{text}</option>)}
              </select>
            </label>
            {!noValue && <label>{label} value
              <input aria-label={`${label} value`} type={numeric ? 'number' : 'text'}
                value={Array.isArray(rule.value) ? rule.value.join(', ') : rule.value == null ? '' : String(rule.value)}
                disabled={disabled}
                onChange={event => {
                  const raw = event.currentTarget.value;
                  const next: unknown = numeric ? Number(raw) : rule.op === 'in' || rule.op === 'not_in'
                    ? raw.split(',').map(item => item.trim()) : raw;
                  updateRule(value, onValueChange, rule.id, { value: next });
                }}/>
            </label>}
            <label>
              <input type="checkbox" aria-label={`${label} allow unknown values`}
                checked={rule.allow_unknown} disabled={disabled}
                onChange={event => updateRule(value, onValueChange, rule.id, { allow_unknown: event.currentTarget.checked })}/>
              Allow unknown values for this rule
            </label>
            <button type="button" disabled={disabled} onClick={() => removeRule(rule.id)}>
              Remove {label.toLowerCase()}
            </button>
          </fieldset>;
        })}
      </div>}
    <button type="button" disabled={disabled || value.rules.length >= 50} onClick={addRule}>Add rule</button>
  </section>;
}
