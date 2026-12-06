import { useState } from 'react';
import { Alert, Button, Card, Collapse, Divider, Form, Input } from 'antd';
import {
  AuditOutlined,
  CheckCircleOutlined,
  ClockCircleOutlined,
  LockOutlined,
  SafetyCertificateOutlined,
  UserOutlined,
} from '@ant-design/icons';
import { Navigate, useNavigate, useSearchParams } from 'react-router-dom';
import { useAuth } from '../auth/useAuth';
import type { Role } from '../api/types';
import { t, useLocale } from '../i18n';
import { LanguageSwitcher } from '../components/layout/LanguageSwitcher';

interface LoginFormValues {
  username: string;
  password?: string;
}

const QUICK_ACCOUNTS = [
  { username: 'employee', role: 'employee', labelKey: 'login.role.employee' },
  { username: 'admin', role: 'platform-admin', labelKey: 'login.role.admin' },
  { username: 'tenant-admin', role: 'tenant-admin', labelKey: 'login.role.tenantAdmin' },
  { username: 'auditor', role: 'auditor', labelKey: 'login.role.auditor' },
] as const;

const FLOW_STEPS = [
  {
    icon: <ClockCircleOutlined />,
    titleKey: 'login.flow.night.title',
    hintKey: 'login.flow.night.hint',
  },
  {
    icon: <AuditOutlined />,
    titleKey: 'login.flow.review.title',
    hintKey: 'login.flow.review.hint',
  },
  {
    icon: <CheckCircleOutlined />,
    titleKey: 'login.flow.adopt.title',
    hintKey: 'login.flow.adopt.hint',
  },
];

function TidalArt() {
  return (
    <figure className="login-tide" aria-hidden="true">
      <svg viewBox="0 0 520 150" role="presentation" focusable="false">
        <defs>
          <linearGradient id="tide-fill" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#22d3ee" stopOpacity="0.22" />
            <stop offset="100%" stopColor="#22d3ee" stopOpacity="0" />
          </linearGradient>
        </defs>
        <path
          d="M0 108 C70 78 110 126 172 96 C234 66 276 112 338 88 C400 64 442 106 520 78 L520 150 L0 150 Z"
          fill="url(#tide-fill)"
        />
        <path
          d="M0 108 C70 78 110 126 172 96 C234 66 276 112 338 88 C400 64 442 106 520 78"
          fill="none"
          stroke="#67e8f9"
          strokeOpacity="0.85"
          strokeWidth="1.6"
        />
        <path
          d="M0 124 C78 102 118 136 184 116 C250 96 286 130 352 110 C418 90 458 120 520 104"
          fill="none"
          stroke="#a5f3fc"
          strokeOpacity="0.28"
          strokeWidth="1.2"
        />
        <line
          x1="338"
          y1="18"
          x2="338"
          y2="132"
          stroke="#a5f3fc"
          strokeOpacity="0.32"
          strokeDasharray="3 5"
        />
        <circle cx="338" cy="88" r="5" fill="#a5f3fc" />
        <circle cx="338" cy="88" r="10" fill="none" stroke="#a5f3fc" strokeOpacity="0.32" />
        <text x="0" y="146" fill="#a9c9d1" fontSize="10">
          18:00
        </text>
        <text x="300" y="146" fill="#a9c9d1" fontSize="10">
          02:00
        </text>
        <text x="482" y="146" fill="#a9c9d1" fontSize="10">
          08:00
        </text>
      </svg>
      <figcaption className="login-tide__caption">{t('login.tideCaption')}</figcaption>
    </figure>
  );
}

function BrandPanel() {
  useLocale();
  return (
    <section className="login-brand" data-testid="login-brand" aria-label={t('login.brandAria')}>
      <header className="login-brand__head">
        <span className="login-brand__mark" aria-hidden="true">
          <svg width="24" height="24" viewBox="0 0 24 24" fill="none">
            <path
              d="M3 14c3.2 0 3.2-4 6.4-4s3.2 4 6.4 4 3.2-4 5.2-4"
              stroke="currentColor"
              strokeWidth="1.9"
              strokeLinecap="round"
            />
            <path
              d="M3 9c3.2 0 3.2-4 6.4-4s3.2 4 6.4 4 3.2-4 5.2-4"
              stroke="currentColor"
              strokeWidth="1.4"
              strokeLinecap="round"
              opacity="0.55"
            />
            <path
              d="M3 19c3.2 0 3.2-4 6.4-4s3.2 4 6.4 4 3.2-4 5.2-4"
              stroke="currentColor"
              strokeWidth="1.4"
              strokeLinecap="round"
              opacity="0.35"
            />
          </svg>
        </span>
        <div>
          <p className="login-brand__name">TidalAgent</p>
          <p className="login-brand__meta">AI Productivity · Data Sovereignty</p>
        </div>
      </header>

      <div className="login-brand__body">
        <p className="login-brand__eyebrow">{t('login.eyebrow')}</p>
        <h2 className="login-brand__headline">
          {t('login.headline')}
          <br />
          {t('login.headlineLine2')}
          <em>{t('login.headlineEm')}</em>
          {t('login.headlineTail')}
        </h2>
        <p className="login-brand__lead">{t('login.lead')}</p>
        <ul className="login-flow">
          {FLOW_STEPS.map((step) => (
            <li key={step.titleKey}>
              <span className="login-flow__icon" aria-hidden="true">
                {step.icon}
              </span>
              <p className="login-flow__title">{t(step.titleKey)}</p>
              <p className="login-flow__hint">{t(step.hintKey)}</p>
            </li>
          ))}
        </ul>
        <TidalArt />
      </div>

      <ul className="login-brand__foot">
        <li>{t('login.foot.sovereignty')}</li>
        <li>{t('login.foot.isolation')}</li>
        <li>{t('login.foot.marginal')}</li>
      </ul>
    </section>
  );
}

export function safeReturnTo(raw: string | null): string {
  if (!raw) return '/review';
  // Browsers fold backslashes into slashes, so `/\evil.example.com` must not
  // be treated as a local path. Control characters are rejected too.
  if (/[\\\u0000-\u001f\u007f]/.test(raw)) return '/review';
  if (!raw.startsWith('/') || raw.startsWith('//')) return '/review';
  if (raw.startsWith('/login')) return '/review';
  return raw;
}

export default function LoginPage() {
  useLocale();
  const { login, user } = useAuth();
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const returnTo = safeReturnTo(searchParams.get('returnTo'));

  if (user) return <Navigate to={returnTo} replace />;

  const doLogin = async (username: string, role?: Role): Promise<void> => {
    setSubmitting(true);
    setError(null);
    try {
      await login(username.trim(), role);
      navigate(returnTo, { replace: true });
    } catch (loginError) {
      setError(loginError instanceof Error ? loginError.message : t('login.failed'));
    } finally {
      setSubmitting(false);
    }
  };

  const handleOAuth2 = (): void => {
    if (import.meta.env.VITE_DATA_MODE === 'mock') {
      void doLogin('employee');
      return;
    }
    window.location.href = `/api/v1/auth/oauth2/login?returnTo=${encodeURIComponent(returnTo)}`;
  };

  return (
    <div className="login-screen">
      <a className="skip-link" href="#login-panel">
        {t('login.skip')}
      </a>
      <BrandPanel />
      <section
        className="login-auth"
        style={{ backgroundColor: '#072b33' }}
        aria-label={t('login.sectionAria')}
      >
        <div className="login-lang">
          <LanguageSwitcher />
        </div>
        <Card id="login-panel" className="login-card" variant="borderless">
          <h1 className="login-card__title">{t('login.title')}</h1>
          <p className="login-card__subtitle">{t('login.subtitle')}</p>

          {error ? (
            <Alert
              type="error"
              showIcon
              message={t('login.failed')}
              description={error}
              role="alert"
              style={{ margin: '16px 0' }}
            />
          ) : null}

          <Button
            type="primary"
            size="large"
            block
            className="login-oauth"
            icon={<SafetyCertificateOutlined />}
            loading={submitting}
            onClick={handleOAuth2}
            style={{ marginTop: 20 }}
          >
            {t('login.oauth2')}
          </Button>

          <Divider plain style={{ margin: '20px 0 14px' }}>
            {t('login.quickLogin')}
          </Divider>

          <div className="login-accounts">
            {QUICK_ACCOUNTS.map((account) => (
              <Button
                key={account.username}
                block
                className="login-account"
                disabled={submitting}
                onClick={() => void doLogin(account.username, account.role)}
              >
                <span className="login-account__role">{t(account.labelKey)}</span>
                <span className="login-account__uid">{account.username}</span>
              </Button>
            ))}
          </div>

          <Collapse
            ghost
            size="small"
            className="login-dev"
            style={{ marginTop: 12 }}
            items={[
              {
                key: 'dev',
                label: t('login.devForm'),
                children: (
                  <Form<LoginFormValues>
                    layout="vertical"
                    onFinish={(values) => void doLogin(values.username)}
                    initialValues={{ username: 'employee' }}
                    requiredMark={false}
                  >
                    <Form.Item
                      name="username"
                      label={t('login.username')}
                      rules={[{ required: true, message: t('login.usernameRequired') }]}
                    >
                      <Input
                        prefix={<UserOutlined />}
                        placeholder={t('login.usernamePlaceholder')}
                        autoComplete="username"
                      />
                    </Form.Item>
                    <Form.Item name="password" label={t('login.password')}>
                      <Input.Password prefix={<LockOutlined />} autoComplete="current-password" />
                    </Form.Item>
                    <Button htmlType="submit" block loading={submitting}>
                      {t('login.submit')}
                    </Button>
                  </Form>
                ),
              },
            ]}
          />

          <p className="login-hint">{t('login.devHint')}</p>
        </Card>
      </section>
    </div>
  );
}
