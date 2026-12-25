import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import {
  ProfileApplicationRules,
  type ProfileApplicationRulesValue,
} from './application-rules-profile';

type TestControlProps = {
  children?: React.ReactNode;
  disabled?: boolean;
  onClick?: (event: React.MouseEvent<HTMLButtonElement>) => void;
  onChange?: (event: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => void;
  [key: string]: unknown;
};

function controls(value: ProfileApplicationRulesValue, onValueChange = vi.fn(), disabled = false) {
  const result: React.ReactElement<TestControlProps>[] = [];
  const visit = (node: unknown) => {
    if (!React.isValidElement(node)) return;
    if (['input', 'select', 'button'].includes(String(node.type))) result.push(node as React.ReactElement<TestControlProps>);
    React.Children.forEach((node.props as TestControlProps).children, visit);
  };
  visit(ProfileApplicationRules({ value, onValueChange, disabled }));
  return { result, onValueChange };
}

const empty: ProfileApplicationRulesValue = { enabled: false, rules: [] };
const oneRule: ProfileApplicationRulesValue = {
  enabled: false,
  rules: [{ id: 'score', field: 'match_score', op: 'gte', value: 85, allow_unknown: false }],
};

describe('per-profile automatic application rules', () => {
  it('renders a safe empty state and does not imply submission is enabled', () => {
    const html = renderToStaticMarkup(<ProfileApplicationRules value={empty} onValueChange={vi.fn()} />);
    expect(html).toContain('No rules yet');
    expect(html).toContain('Add a rule before enabling');
    expect(html).toContain('do not enable or submit applications');
    expect(html).toContain('type="checkbox" aria-label="Enable this profile’s application rules" disabled=""');
  });

  it('adds a conservative match score rule without enabling the rule set', () => {
    const { result, onValueChange } = controls(empty);
    const add = result.find(node => node.type === 'button' && node.props.children === 'Add rule');
    add!.props.onClick?.({} as React.MouseEvent<HTMLButtonElement>);
    expect(onValueChange).toHaveBeenCalledWith({
      enabled: false,
      rules: [{ id: 'profile-rule-1', field: 'match_score', op: 'gte', value: 85, allow_unknown: false }],
    });
  });

  it('edits only the selected rule field and keeps the remaining settings', () => {
    const { result, onValueChange } = controls(oneRule);
    const field = result.find(node => node.type === 'input' && node.props['aria-label'] === 'Rule 1 field');
    field!.props.onChange?.({
      currentTarget: { value: 'remote' },
    } as React.ChangeEvent<HTMLInputElement>);
    expect(onValueChange).toHaveBeenCalledWith({
      enabled: false,
      rules: [{ ...oneRule.rules[0], field: 'remote' }],
    });
  });

  it('lets the user opt into unknown facts only for the selected rule', () => {
    const { result, onValueChange } = controls(oneRule);
    const allowUnknown = result.find(node => node.type === 'input' && node.props['aria-label'] === 'Rule 1 allow unknown values');
    allowUnknown!.props.onChange?.({
      currentTarget: { checked: true },
    } as React.ChangeEvent<HTMLInputElement>);
    expect(onValueChange).toHaveBeenCalledWith({
      enabled: false,
      rules: [{ ...oneRule.rules[0], allow_unknown: true }],
    });
  });

  it('removes a rule without changing the enabled flag', () => {
    const { result, onValueChange } = controls({ ...oneRule, enabled: true });
    const remove = result.find(node => node.type === 'button' && node.props.disabled !== true);
    remove!.props.onClick?.({} as React.MouseEvent<HTMLButtonElement>);
    expect(onValueChange).toHaveBeenCalledWith({ enabled: false, rules: [] });
  });

  it('disables every editing control while profile saving is unavailable', () => {
    const { result } = controls(oneRule, vi.fn(), true);
    expect(result.every(node => node.props.disabled === true)).toBe(true);
  });

  it('does not enable an empty rule set', () => {
    const { result, onValueChange } = controls(empty);
    const enabled = result.find(node => node.type === 'input' && node.props['aria-label'] === 'Enable this profile’s application rules');
    enabled!.props.onChange?.({ currentTarget: { checked: true } } as React.ChangeEvent<HTMLInputElement>);
    expect(onValueChange).not.toHaveBeenCalled();
  });

  it('uses a bounded experience-level choice and emits only valid levels', () => {
    const value: ProfileApplicationRulesValue = {
      enabled: false,
      rules: [{ id: 'level', field: 'experience_level', op: 'level_below', value: 'SENIOR', allow_unknown: false }],
    };
    const { result, onValueChange } = controls(value);
    const level = result.find(node => node.type === 'select' && node.props['aria-label'] === 'Rule 1 value');
    level!.props.onChange?.({ currentTarget: { value: 'LEAD' } } as React.ChangeEvent<HTMLSelectElement>);
    expect(onValueChange).toHaveBeenCalledWith({
      enabled: false,
      rules: [{ ...value.rules[0], value: 'LEAD' }],
    });
  });

  it('ignores cleared or negative minimum salary values', () => {
    const value: ProfileApplicationRulesValue = {
      enabled: false,
      rules: [{ id: 'salary', field: 'salary', op: 'salary_minimum', value: 70000, allow_unknown: true }],
    };
    const { result, onValueChange } = controls(value);
    const salary = result.find(node => node.type === 'input' && node.props['aria-label'] === 'Rule 1 value');
    salary!.props.onChange?.({ currentTarget: { value: '' } } as React.ChangeEvent<HTMLInputElement>);
    salary!.props.onChange?.({ currentTarget: { value: '-1' } } as React.ChangeEvent<HTMLInputElement>);
    expect(onValueChange).not.toHaveBeenCalled();
  });

  it('omits value entirely for operators that take no value', () => {
    const { result, onValueChange } = controls(oneRule);
    const condition = result.find(node => node.type === 'select' && node.props['aria-label'] === 'Rule 1 condition');
    condition!.props.onChange?.({ currentTarget: { value: 'is_true' } } as React.ChangeEvent<HTMLSelectElement>);
    const emitted = onValueChange.mock.calls[0][0];
    expect(emitted.rules[0].op).toBe('is_true');
    expect(Object.prototype.hasOwnProperty.call(emitted.rules[0], 'value')).toBe(false);
  });

  it('does not forward unknown settings or rule keys', () => {
    const invalid = {
      ...oneRule,
      unexpected: true,
      rules: [{ ...oneRule.rules[0], unexpected: true } as unknown as ProfileApplicationRulesValue['rules'][number]],
    } as unknown as ProfileApplicationRulesValue;
    const { result, onValueChange } = controls(invalid);
    const field = result.find(node => node.type === 'input' && node.props['aria-label'] === 'Rule 1 field');
    field!.props.onChange?.({ currentTarget: { value: 'remote' } } as React.ChangeEvent<HTMLInputElement>);
    expect(onValueChange).not.toHaveBeenCalled();
  });
});
