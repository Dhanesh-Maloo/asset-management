// Condition grades for an asset. One list, shared by the Assets page (column + add form)
// and the edit dialog, so the stored values never drift apart.
export const ASSET_GRADES = [
  { value: 'A', label: 'A — Excellent' },
  { value: 'B', label: 'B — Good' },
  { value: 'C', label: 'C — Fair' },
  { value: 'D', label: 'D — Poor' },
];

// Badge colours run best (emerald) to worst (red) so a column of grades scans at a glance.
export const GRADE_STYLES = {
  A: 'bg-emerald-500/10 text-emerald-700 dark:text-emerald-400 border-emerald-500/20',
  B: 'bg-blue-500/10 text-blue-700 dark:text-blue-400 border-blue-500/20',
  C: 'bg-amber-500/10 text-amber-700 dark:text-amber-400 border-amber-500/20',
  D: 'bg-red-500/10 text-red-700 dark:text-red-400 border-red-500/20',
};

export const gradeLabel = (v) => ASSET_GRADES.find((g) => g.value === v)?.label || v || '';
