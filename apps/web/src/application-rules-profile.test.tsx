import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import {
  ProfileApplicationRules,
  type ProfileApplicationRulesValue,
} from './application-rules-profile';

function controls(value: ProfileApplicationRulesValue, onValueChange = vi.fn(), disabled = false) {
  const result: React.ReactElement[] = [];
  const visit = (node: unknown) => {
    if (!React.isValidElement(node)) return;
    if (['input', 'select', 'button'].includes(String(node.type))) result.push(node);
    React.Children.forEach((node.props as { children?: React.ReactNode }).children, visit);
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
    (add!.props as React.ButtonHTMLAttributes<HTMLButtonElement>).onClick?.({} as React.MouseEvent<HTMLButtonElement>);
    expect(onValueChange).toHaveBeenCalledWith({
      enabled: false,
      rules: [{ id: 'profile-rule-1', field: 'match_score', op: 'gte', value: 85, allow_unknown: false }],
    });
  });

  it('edits only the selected rule field and keeps the remaining settings', () => {
    const { result, onValueChange } = controls(oneRule);
    const field = result.find(node => node.type === 'input' && node.props['aria-label'] === 'Rule 1 field');
    (field!.props as React.InputHTMLAttributes<HTMLInputElement>).onChange?.({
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
    (allowUnknown!.props as React.InputHTMLAttributes<HTMLInputElement>).onChange?.({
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
    (remove!.props as React.ButtonHTMLAttributes<HTMLButtonElement>).onClick?.({} as React.MouseEvent<HTMLButtonElement>);
    expect(onValueChange).toHaveBeenCalledWith({ enabled: true, rules: [] });
  });

  it('disables every editing control while profile saving is unavailable', () => {
    const { result } = controls(oneRule, vi.fn(), true);
    expect(result.every(node => node.props.disabled === true)).toBe(true);
  });
});
