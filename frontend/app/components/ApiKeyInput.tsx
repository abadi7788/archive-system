'use client';
import React from 'react';
import PasswordInput from './PasswordInput';

// API tokens are NOT account passwords. Keep native password masking (including
// assistive-technology protection), but give managers a separate, explicit
// identity and never invite autofill of an existing site's current password.
// Browser/extension hints are best-effort; old saved credentials must be removed
// from the user's password manager, which a web page cannot modify.
type ApiKeyInputProps = Omit<React.ComponentProps<typeof PasswordInput>, 'autoComplete' | 'name' | 'id'> & {
  id: string;
  name: `gemini_${string}`;
  showLabel: string;
  hideLabel: string;
};

export default function ApiKeyInput(props: ApiKeyInputProps) {
  return <PasswordInput
    {...props}
    autoComplete="new-password"
    spellCheck={false}
    autoCapitalize="none"
    autoCorrect="off"
    data-lpignore="true"
    data-1p-ignore="true"
    data-bwignore="true"
    data-protonpass-ignore="true"
    data-form-type="other"
  />;
}
