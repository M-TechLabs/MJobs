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
const EXPERIENCE_LEVELS = ['INTERNSHIP', 'ENTRY', 'JUNIOR', 'ASSOCIATE', 'MID', 'SENIOR', 'LEAD', 'MANAGER', 'DIRECTOR', 'EXECUTIVE'] as const;
const SUPPORTED_OPERATORS = new Set<string>(OPERATORS.map(([op]) => op));

function isJsonValue(value: unknown): boolean {
  if (value === null || typeof value === 'string' || typeof value === 'boolean') return true;
  if (typeof value === 'number') return Number.isFinite(value);
  if (Array.isArray(value)) return value.every(isJsonValue);
  if (typeof value === 'object') {
    return Object.values(value).every(isJsonValue);
  }
  return false;
}

function validSettings(candidate: ProfileApplicationRulesValue): boolean {
  if (Object.keys(candidate).some(key => key !== 'enabled' && key !== 'rules')
    || typeof candidate.enabled !== 'boolean' || !Array.isArray(candidate.rules)
    || candidate.rules.length > 50 || (candidate.enabled && candidate.rules.length === 0)) return false;
  const ids = new Set<string>();
  return candidate.rules.every(rule => {
    if (!rule || Object.keys(rule).some(key => !['id', 'field', 'op', 'value', 'allow_unknown'].includes(key))
      || typeof rule.id !== 'string' || !/^[A-Za-z0-9_-]{1,64}$/.test(rule.id)
      || ids.has(rule.id) || typeof rule.field !== 'string' || !rule.field
      || !SUPPORTED_OPERATORS.has(rule.op) || typeof rule.allow_unknown !== 'boolean') return false;
    ids.add(rule.id);
    const hasValue = Object.prototype.hasOwnProperty.call(rule, 'value');
    if (NO_VALUE_OPERATORS.has(rule.op)) return !hasValue;
    if (!hasValue || !isJsonValue(rule.value)) return false;
    if (NUMBER_OPERATORS.has(rule.op)) {
      return typeof rule.value === 'number' && Number.isFinite(rule.value)
        && (rule.op !== 'salary_minimum' || rule.value >= 0);
    }
    if (rule.op === 'in' || rule.op === 'not_in') return Array.isArray(rule.value) && rule.value.length > 0;
    if (rule.op === 'level_below') return typeof rule.value === 'string'
      && EXPERIENCE_LEVELS.includes(rule.value as typeof EXPERIENCE_LEVELS[number]);
    return true;
  });
}

function emitSettings(
  candidate: ProfileApplicationRulesValue,
  onValueChange: ProfileApplicationRulesProps['onValueChange'],
) {
  if (validSettings(candidate)) onValueChange(candidate);
}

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
  emitSettings({
    ...value,
    rules: value.rules.map(rule => {
      if (rule.id !== id) return rule;
      const updated = { ...rule, ...patch };
      if (Object.prototype.hasOwnProperty.call(patch, 'value') && patch.value === undefined) delete updated.value;
      return updated;
    }),
  }, onValueChange);
}

export function ProfileApplicationRules({ value, onValueChange, disabled = false }: ProfileApplicationRulesProps) {
  const changeEnabled = (enabled: boolean) => emitSettings({ ...value, enabled }, onValueChange);
  const addRule = () => emitSettings({ ...value, rules: [...value.rules, newRule(value.rules)] }, onValueChange);
  const removeRule = (id: string) => emitSettings({
    ...value,
    enabled: value.enabled && value.rules.some(rule => rule.id !== id),
    rules: value.rules.filter(rule => rule.id !== id),
  }, onValueChange);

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
              {rule.op === 'level_below'
                ? <select aria-label={`${label} value`} value={String(rule.value)} disabled={disabled}
                  onChange={event => updateRule(value, onValueChange, rule.id, { value: event.currentTarget.value })}>
                  {EXPERIENCE_LEVELS.map(level => <option key={level} value={level}>{level.toLowerCase()}</option>)}
                </select>
                : <input aria-label={`${label} value`} type={numeric ? 'number' : 'text'}
                  {...(rule.op === 'salary_minimum' ? { min: 0 } : {})}
                  value={Array.isArray(rule.value) ? rule.value.join(', ') : rule.value == null ? '' : String(rule.value)}
                  disabled={disabled}
                  onChange={event => {
                    const raw = event.currentTarget.value;
                    if (numeric && raw.trim() === '') return;
                    const numericValue = numeric ? Number(raw) : undefined;
                    if (numeric && (!Number.isFinite(numericValue)
                      || (rule.op === 'salary_minimum' && numericValue! < 0))) return;
                    const next: unknown = numeric ? numericValue : rule.op === 'in' || rule.op === 'not_in'
                      ? raw.split(',').map(item => item.trim()) : raw;
                    updateRule(value, onValueChange, rule.id, { value: next });
                  }}/>
              }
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
