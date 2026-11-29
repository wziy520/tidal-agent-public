import { theme, type ThemeConfig } from 'antd';
import { COLOR, RADIUS, SHADOW, TYPE } from './tokens';

/**
 * 全站主题（Ant Design token 层）。
 *
 * - 文本/语义色按画布底色 #f3f7f8 校准，全部 ≥ 4.5:1；
 * - 主色品牌 teal #0e7490（白底 5.36:1）；
 * - 字体走系统栈，中文优先 PingFang/微软雅黑，数字使用 tabular-nums；
 * - 圆角/阴影与 tokens.ts 保持单一事实源。
 */
export const appTheme: ThemeConfig = {
  algorithm: theme.defaultAlgorithm,
  token: {
    colorPrimary: COLOR.brand[700],
    colorInfo: COLOR.brand[700],
    colorLink: COLOR.brand[700],
    colorLinkHover: COLOR.brand[800],
    colorError: COLOR.semantic.error,
    colorErrorText: COLOR.semantic.error,
    colorWarning: COLOR.semantic.warning,
    colorWarningText: COLOR.semantic.warning,
    colorSuccess: COLOR.semantic.success,
    colorSuccessText: COLOR.semantic.success,
    colorText: COLOR.text.primary,
    colorTextSecondary: COLOR.text.secondary,
    colorTextTertiary: COLOR.text.tertiary,
    colorTextQuaternary: COLOR.text.quaternary,
    colorBgLayout: COLOR.surface.canvas,
    colorBgContainer: COLOR.surface.raised,
    colorBgElevated: COLOR.surface.raised,
    colorBorder: COLOR.border.strong,
    colorBorderSecondary: COLOR.border.subtle,
    colorFillAlter: COLOR.surface.tint,
    colorFillSecondary: 'rgba(16, 42, 51, 0.06)',
    colorFillTertiary: 'rgba(16, 42, 51, 0.04)',
    fontFamily: TYPE.family,
    fontSize: TYPE.size.base,
    fontSizeSM: TYPE.size.sm,
    fontSizeLG: TYPE.size.lg,
    borderRadius: RADIUS.md,
    borderRadiusLG: RADIUS.lg,
    borderRadiusSM: RADIUS.sm,
    controlHeight: 36,
    controlHeightLG: 44,
    controlHeightSM: 28,
    lineWidth: 1,
    motionDurationFast: '140ms',
    motionDurationMid: '180ms',
    motionDurationSlow: '260ms',
    boxShadow: SHADOW.card,
    boxShadowSecondary: SHADOW.raised,
    wireframe: false,
  },
  components: {
    Layout: {
      headerBg: COLOR.surface.raised,
      bodyBg: COLOR.surface.canvas,
      siderBg: COLOR.surface.inverse,
      headerHeight: 60,
      headerPadding: '0 24px',
    },
    Menu: {
      darkItemBg: COLOR.surface.inverse,
      darkSubMenuItemBg: COLOR.surface.inverse,
      darkItemColor: 'rgba(255, 255, 255, 0.72)',
      darkItemHoverColor: '#ffffff',
      darkItemHoverBg: 'rgba(255, 255, 255, 0.06)',
      darkItemSelectedBg: 'rgba(34, 211, 238, 0.14)',
      darkItemSelectedColor: '#e8feff',
      darkGroupTitleColor: COLOR.text.inverseMuted,
      itemBorderRadius: RADIUS.md,
      itemMarginInline: 8,
      itemHeight: 40,
    },
    Table: {
      headerBg: COLOR.surface.tint,
      headerColor: COLOR.text.primary,
      headerSplitColor: 'transparent',
      borderColor: COLOR.border.subtle,
      rowHoverBg: COLOR.brand[50],
      cellPaddingBlock: 10,
      cellPaddingInline: 14,
    },
    Card: {
      headerFontSize: TYPE.size.base,
      headerHeight: 46,
      headerBg: 'transparent',
      bodyPadding: 20,
    },
    Button: {
      fontWeight: TYPE.weight.medium,
      primaryShadow: 'none',
      defaultShadow: 'none',
      dangerShadow: 'none',
    },
    Segmented: {
      trackBg: COLOR.surface.sunken,
      itemSelectedBg: COLOR.surface.raised,
      itemSelectedColor: COLOR.text.primary,
      itemColor: COLOR.text.secondary,
    },
    Tabs: {
      inkBarColor: COLOR.brand[700],
      itemSelectedColor: COLOR.text.primary,
      itemColor: COLOR.text.secondary,
      titleFontSize: TYPE.size.base,
    },
    Tooltip: {
      colorBgSpotlight: COLOR.surface.inverseRaised,
    },
    Modal: {
      contentBg: COLOR.surface.raised,
      headerBg: COLOR.surface.raised,
    },
    Drawer: {
      colorBgElevated: COLOR.surface.raised,
    },
    Progress: {
      defaultColor: COLOR.brand[700],
      remainingColor: COLOR.surface.sunken,
    },
    Descriptions: {
      labelBg: COLOR.surface.tint,
      titleMarginBottom: 12,
    },
    Statistic: {
      contentFontSize: 26,
    },
  },
};