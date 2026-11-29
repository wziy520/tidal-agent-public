import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import type { Credential, CredentialCreate } from '../src/api/types';
import { CredentialForm } from '../src/components/credentials/CredentialForm';
import { CredentialTable } from '../src/components/credentials/CredentialTable';
import { createCredentials } from '../src/mocks/fixtures';
import { renderApp, renderWithProviders } from './renderWithProviders';
import { employeeSession } from './session';

type RegisterFn = (payload: CredentialCreate) => Promise<void>;

describe('凭据注册表单与元数据列表（N-001/D-017）', () => {
  it('缺少主机与 git 类仓库 scope 时阻止提交', async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn<RegisterFn>(async () => undefined);
    renderWithProviders(<CredentialForm onSubmit={onSubmit} />);

    await user.click(screen.getByRole('button', { name: '注册凭据' }));

    expect(await screen.findByText('请输入凭据主机')).toBeInTheDocument();
    expect(await screen.findByText('git 类凭据需填写仓库 scope')).toBeInTheDocument();
    expect(await screen.findByText('请输入明文密钥')).toBeInTheDocument();
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it('密钥输入框为密码类型，提交后载荷包含 secret 且不含密文字段', async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn<RegisterFn>(async () => undefined);
    renderWithProviders(<CredentialForm onSubmit={onSubmit} />);

    const secret = screen.getByLabelText('明文密钥');
    expect(secret).toHaveAttribute('type', 'password');

    fireEvent.change(screen.getByLabelText('主机'), { target: { value: 'git.example.com' } });
    fireEvent.change(screen.getByLabelText('仓库（scope）'), { target: { value: 'team/svc' } });
    fireEvent.change(screen.getByLabelText('分支（scope）'), { target: { value: 'main' } });
    fireEvent.change(secret, { target: { value: 'glpat-super-secret' } });
    await user.click(screen.getByRole('button', { name: '注册凭据' }));

    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    const payload = onSubmit.mock.calls[0][0];
    expect(payload).toMatchObject({
      purpose: 'git_push',
      host: 'git.example.com',
      scope: { repo: 'team/svc', branch: 'main' },
      secret: 'glpat-super-secret',
      ttl_s: 86_400,
    });
    expect(payload).not.toHaveProperty('ciphertext');
    expect(payload).not.toHaveProperty('dek_wrapped');
  });

  it('列表仅展示元数据，密文与明文永不渲染', () => {
    const credential = createCredentials()[0];
    const withSecret: Credential & { ciphertext: string } = {
      ...credential,
      ciphertext: 'ciphertext-MUST-NOT-RENDER',
    };
    renderWithProviders(<CredentialTable credentials={[withSecret]} onRevoke={vi.fn()} />);

    expect(screen.getByText('git.example.com')).toBeInTheDocument();
    expect(screen.getByText('team/payments')).toBeInTheDocument();
    expect(screen.getByText('Git 推送')).toBeInTheDocument();
    expect(screen.getByText('生效中')).toBeInTheDocument();
    expect(screen.queryByText(/ciphertext-MUST-NOT-RENDER/)).not.toBeInTheDocument();
    expect(screen.queryByText(/ciphertext/i)).not.toBeInTheDocument();
  });

  it('吊销按钮需二次确认后才调用 onRevoke', async () => {
    const user = userEvent.setup();
    const onRevoke = vi.fn();
    const credential = createCredentials()[0];
    renderWithProviders(<CredentialTable credentials={[credential]} onRevoke={onRevoke} />);

    await user.click(screen.getByRole('button', { name: '吊销' }));
    expect(await screen.findByText('确认吊销该凭据？')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: '确认' }));

    await waitFor(() => expect(onRevoke).toHaveBeenCalledWith(credential));
  });

  it('凭据页注册成功后列表出现新主机，且页面不出现明文密钥', async () => {
    const user = userEvent.setup();
    renderApp({ initialEntries: ['/credentials'], session: employeeSession });

    expect(await screen.findByText('git.example.com', undefined, { timeout: 20000 })).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: '打开注册凭据表单' }));
    await screen.findByRole('dialog');

    fireEvent.change(screen.getByLabelText('主机'), { target: { value: 'git.dept-a.example.com' } });
    fireEvent.change(screen.getByLabelText('仓库（scope）'), { target: { value: 'team/new-svc' } });
    fireEvent.change(screen.getByLabelText('明文密钥'), { target: { value: 'glpat-integration-secret' } });
    await user.click(screen.getByRole('button', { name: '注册凭据' }));

    expect(
      await screen.findByText('git.dept-a.example.com', undefined, { timeout: 20000 }),
    ).toBeInTheDocument();
    expect(screen.queryByText('glpat-integration-secret')).not.toBeInTheDocument();
  });

  it('凭据页吊销后行内状态变为已吊销', async () => {
    const user = userEvent.setup();
    renderApp({ initialEntries: ['/credentials'], session: employeeSession });

    const host = await screen.findByText('git.corp.example.com', undefined, { timeout: 20000 });
    const row = host.closest('tr');
    if (!row) throw new Error('找不到凭据行');
    await user.click(within(row).getByRole('button', { name: '吊销' }));
    await user.click(await screen.findByRole('button', { name: '确认' }));

    await waitFor(
      () => {
        expect(within(row).getByText('已吊销')).toBeInTheDocument();
      },
      { timeout: 20000 },
    );
  });
});