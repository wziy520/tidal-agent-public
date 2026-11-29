import { Button, Form } from 'antd';
import { fireEvent, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import type { TaskType, TemplateParamSchema } from '../src/api/types';
import { FALLBACK_TEMPLATES, fallbackTemplateFor } from '../src/components/form/fallbackTemplates';
import { ParamFormRenderer } from '../src/components/form/ParamFormRenderer';
import { createTemplates } from '../src/mocks/fixtures';
import { renderWithProviders } from './renderWithProviders';

interface HarnessProps {
  schema: TemplateParamSchema;
  onValues: (values: { params: Record<string, unknown> }) => void;
}

function Harness({ schema, onValues }: HarnessProps) {
  const [form] = Form.useForm();
  return (
    <Form form={form} layout="vertical" onFinish={onValues}>
      <ParamFormRenderer schema={schema} />
      <Button htmlType="submit">保存</Button>
    </Form>
  );
}

function schemaFor(taskType: TaskType): TemplateParamSchema {
  return fallbackTemplateFor(taskType).params_schema;
}

describe('五类动态参数表单（TC-09）', () => {
  it('code_dev：必填校验 + URL/最短长度/去重校验 + 合法提交', async () => {
    const user = userEvent.setup();
    const onValues = vi.fn();
    renderWithProviders(<Harness schema={schemaFor('code_dev')} onValues={onValues} />);

    await user.click(screen.getByRole('button', { name: '保存' }));
    await waitFor(() => expect(screen.getAllByText('此项必填').length).toBeGreaterThanOrEqual(3));
    expect(onValues).not.toHaveBeenCalled();

    fireEvent.change(screen.getByLabelText('仓库地址'), { target: { value: 'not-a-url' } });
    fireEvent.change(screen.getByLabelText('任务说明'), { target: { value: 'abc' } });
    fireEvent.change(screen.getByLabelText('目标路径'), { target: { value: 'src/a\nsrc/a' } });
    await user.click(screen.getByRole('button', { name: '保存' }));
    expect(await screen.findByText('请输入合法地址（http/https/s3/oss/gs）')).toBeInTheDocument();
    expect(await screen.findByText('至少 5 个字符')).toBeInTheDocument();
    // 数组控件在输入时即去重，重复项不会进入表单值
    expect(screen.getByLabelText('目标路径')).toHaveValue('src/a');

    fireEvent.change(screen.getByLabelText('仓库地址'), { target: { value: 'https://git.example.com/team/svc' } });
    fireEvent.change(screen.getByLabelText('任务说明'), { target: { value: '补齐支付模块单元测试' } });
    fireEvent.change(screen.getByLabelText('目标路径'), { target: { value: 'src/payments\nsrc/utils' } });
    await user.click(screen.getByRole('button', { name: '保存' }));

    await waitFor(() => expect(onValues).toHaveBeenCalledTimes(1));
    expect(onValues.mock.calls[0][0].params).toMatchObject({
      repo_url: 'https://git.example.com/team/svc',
      instruction: '补齐支付模块单元测试',
      target_paths: ['src/payments', 'src/utils'],
    });
  });

  it('code_eval：整数与 multipleOf 校验', async () => {
    const user = userEvent.setup();
    const onValues = vi.fn();
    renderWithProviders(<Harness schema={schemaFor('code_eval')} onValues={onValues} />);
    fireEvent.change(screen.getByLabelText('评测集 ID'), { target: { value: 'golden-set-v4' } });
    fireEvent.change(screen.getByLabelText('候选版本'), { target: { value: 'refs/heads/feature-x' } });
    fireEvent.change(screen.getByLabelText('超时（秒）'), { target: { value: '100' } });
    await user.click(screen.getByRole('button', { name: '保存' }));
    expect(await screen.findByText('必须是 60 的倍数')).toBeInTheDocument();
    expect(onValues).not.toHaveBeenCalled();

    fireEvent.change(screen.getByLabelText('超时（秒）'), { target: { value: '120' } });
    await user.click(screen.getByRole('button', { name: '保存' }));
    await waitFor(() => expect(onValues).toHaveBeenCalledTimes(1));
    expect(onValues.mock.calls[0][0].params).toMatchObject({ suite_id: 'golden-set-v4', timeout_s: 120 });
  });

  it('review：枚举 Select 必填并命中枚举', async () => {
    const user = userEvent.setup();
    const onValues = vi.fn();
    renderWithProviders(<Harness schema={schemaFor('review')} onValues={onValues} />);
    await user.click(screen.getByRole('button', { name: '保存' }));
    await waitFor(() => expect(screen.getAllByText('此项必填').length).toBeGreaterThanOrEqual(2));
    expect(onValues).not.toHaveBeenCalled();

    fireEvent.change(screen.getByLabelText('审查范围'), { target: { value: 'src\ntests' } });
    await user.click(screen.getByLabelText('规则集'));
    await user.click(await screen.findByTitle('security'));
    await user.click(screen.getByRole('button', { name: '保存' }));
    await waitFor(() => expect(onValues).toHaveBeenCalledTimes(1));
    expect(onValues.mock.calls[0][0].params).toMatchObject({
      ruleset: 'security',
      scope_paths: ['src', 'tests'],
    });
  });

  it('doc：文件字段回填 URI 数组并提交', async () => {
    const user = userEvent.setup();
    const onValues = vi.fn();
    renderWithProviders(<Harness schema={schemaFor('doc')} onValues={onValues} />);
    const fileArea = screen.getByLabelText('对象存储 URI');
    fireEvent.change(fileArea, { target: { value: 's3://team-docs/specs/prd-2026.docx' } });
    await user.click(screen.getByLabelText('文档模板'));
    await user.click(await screen.findByTitle('结构化摘要'));
    await user.click(screen.getByRole('button', { name: '保存' }));
    await waitFor(() => expect(onValues).toHaveBeenCalledTimes(1));
    expect(onValues.mock.calls[0][0].params).toMatchObject({
      source_files: ['s3://team-docs/specs/prd-2026.docx'],
      doc_template: '结构化摘要',
    });
  });

  it('doc：本地文件按扩展名白名单转换为对象存储 URI', async () => {
    renderWithProviders(<Harness schema={schemaFor('doc')} onValues={vi.fn()} />);
    const fileInput = document.querySelector('input[type="file"]');
    if (!(fileInput instanceof HTMLInputElement)) throw new Error('找不到文件输入');
    const badFile = new File(['x'], 'virus.exe', { type: 'application/octet-stream' });
    fireEvent.change(fileInput, { target: { files: [badFile] } });
    expect(await screen.findByText('文件类型或大小不符合模板要求')).toBeInTheDocument();

    const goodFile = new File(['pdf'], 'spec.pdf', { type: 'application/pdf' });
    fireEvent.change(fileInput, { target: { files: [goodFile] } });
    await waitFor(() => {
      const textarea = screen.getByLabelText('对象存储 URI') as HTMLTextAreaElement;
      expect(textarea.value).toContain('spec.pdf');
    });
  });

  it('data：数值上下限校验', async () => {
    const user = userEvent.setup();
    const onValues = vi.fn();
    renderWithProviders(<Harness schema={schemaFor('data')} onValues={onValues} />);
    fireEvent.change(screen.getByLabelText('数据集'), { target: { value: 'warehouse.finance.weekly' } });
    fireEvent.change(screen.getByLabelText('取数语句'), { target: { value: 'SELECT week, revenue FROM finance.weekly' } });
    fireEvent.change(screen.getByLabelText('行数上限'), { target: { value: '200000' } });
    await user.click(screen.getByRole('button', { name: '保存' }));
    expect(await screen.findByText('不能大于 100000')).toBeInTheDocument();
    expect(onValues).not.toHaveBeenCalled();

    fireEvent.change(screen.getByLabelText('行数上限'), { target: { value: '100' } });
    await user.click(screen.getByRole('button', { name: '保存' }));
    await waitFor(() => expect(onValues).toHaveBeenCalledTimes(1));
  });

  it('不支持的 schema 组合降级为 JSON 并就地提示错误', async () => {
    const user = userEvent.setup();
    const onValues = vi.fn();
    const template = createTemplates().find((item) => item.id === 'tpl-data-sql');
    if (!template) throw new Error('缺少 SQL 模板');

    renderWithProviders(<Harness schema={template.params_schema} onValues={onValues} />);
    expect(screen.getByText('该参数组合暂不支持可视化编辑，已降级为 JSON')).toBeInTheDocument();

    const jsonArea = screen.getByLabelText('JSON 参数');
    fireEvent.change(jsonArea, { target: { value: '{bad' } });
    fireEvent.blur(jsonArea);
    expect(await screen.findByText('JSON 格式错误')).toBeInTheDocument();

    fireEvent.change(jsonArea, { target: { value: '{"region":["cn-north"]}' } });
    fireEvent.blur(jsonArea);
    await waitFor(() => expect(screen.queryByText('JSON 格式错误')).not.toBeInTheDocument());

    fireEvent.change(screen.getByLabelText('数据集'), { target: { value: 'warehouse.sales.orders' } });
    fireEvent.change(screen.getByLabelText('取数语句'), { target: { value: 'SELECT * FROM sales.orders' } });
    await user.click(screen.getByRole('button', { name: '保存' }));
    await waitFor(() => expect(onValues).toHaveBeenCalledTimes(1));
    expect(onValues.mock.calls[0][0].params).toMatchObject({ filters: { region: ['cn-north'] } });
  });

  it('五个兜底模板全部具备契约要求的必填字段', () => {
    const requiredByType: Record<TaskType, string[]> = {
      code_dev: ['repo_url', 'instruction', 'target_paths'],
      code_eval: ['suite_id', 'candidate_ref'],
      review: ['scope_paths', 'ruleset'],
      doc: ['source_files', 'doc_template'],
      data: ['dataset_ref', 'query_or_sql'],
    };
    for (const template of FALLBACK_TEMPLATES) {
      expect([...template.params_schema.required].sort()).toEqual(requiredByType[template.task_type].sort());
    }
  });
});