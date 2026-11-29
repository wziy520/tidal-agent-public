import type { DistributionTarget } from '../../api/types';
import type { WizardFormValues } from './wizardTypes';

function trimmedOrNull(value: string | undefined): string | null {
  const next = value?.trim();
  return next ? next : null;
}

function hostFromUrl(value: string | undefined): string | null {
  const raw = value?.trim();
  if (!raw) return null;
  try {
    return new URL(raw).host;
  } catch {
    return null;
  }
}

/** 把向导步骤的扁平表单值收敛为契约 §13.1 的 DistributionTarget（不可变）。 */
export function buildDistributionTarget(values: WizardFormValues): DistributionTarget | null {
  const kind = values.distribution_kind;
  if (!kind) return null;
  const base: DistributionTarget = {
    kind,
    host: null,
    repo: null,
    branch: null,
    create_mr: true,
    mr_title: null,
    path_prefix: null,
    webhook_url: null,
  };
  if (kind === 'git_push') {
    return {
      ...base,
      host: trimmedOrNull(values.distribution_host),
      repo: trimmedOrNull(values.distribution_repo),
      branch: trimmedOrNull(values.distribution_branch),
      create_mr: values.distribution_create_mr !== false,
      mr_title: trimmedOrNull(values.distribution_mr_title),
    };
  }
  if (kind === 'file_sync') {
    return { ...base, path_prefix: trimmedOrNull(values.distribution_path_prefix) };
  }
  if (kind === 'webhook') {
    const webhookUrl = trimmedOrNull(values.distribution_webhook_url);
    return { ...base, webhook_url: webhookUrl, host: hostFromUrl(values.distribution_webhook_url) };
  }
  return base;
}

export function distributionFieldNames(kind: WizardFormValues['distribution_kind']): string[] {
  if (kind === 'git_push') {
    return ['distribution_host', 'distribution_repo', 'distribution_branch'];
  }
  if (kind === 'file_sync') return ['distribution_path_prefix'];
  if (kind === 'webhook') return ['distribution_webhook_url'];
  return [];
}