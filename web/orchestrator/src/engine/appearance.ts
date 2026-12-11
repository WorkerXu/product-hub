export function readPreference(key: string): string | null {
  try { return localStorage.getItem(`geefox.appearance.${key}`); }
  catch { return null; }
}

export function savePreference(key: string, value: string): void {
  try { localStorage.setItem(`geefox.appearance.${key}`, value); }
  catch { /* The setting remains active for this tab. */ }
}
