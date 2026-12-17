import { defineTheme } from '@astryxdesign/core/theme';
import { neutralTheme } from '@astryxdesign/theme-neutral';

export const colorModes = ['light', 'dark'] as const;

export const munshiMetaTheme = defineTheme({
  name: 'munshi-meta',
  extends: neutralTheme,
  color: {
    accent: ['#0866FF', '#4599FF'],
    neutralStyle: 'cool',
    contrast: 'high',
  },
  typography: {
    scale: { base: 14, ratio: 1.15 },
    body: {
      family: 'Inter Variable',
      fallbacks: '-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif',
    },
    heading: {
      family: 'Inter Variable',
      fallbacks: '-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif',
    },
  },
  radius: { base: 6, multiplier: 1 },
  motion: { character: 'crisp', tempo: 0.9 },
  tokens: {
    '--color-accent': ['#0866FF', '#4599FF'],
    '--color-accent-muted': ['#E7F3FF', '#1D3557'],
    '--color-on-accent': ['#FFFFFF', '#0A1317'],
    '--color-text-accent': ['#0866FF', '#66ADFF'],
    '--color-icon-accent': ['#0866FF', '#4599FF'],

    '--color-background-body': ['#F0F2F5', '#18191A'],
    '--color-background-surface': ['#FFFFFF', '#242526'],
    '--color-background-card': ['#FFFFFF', '#242526'],
    '--color-background-popover': ['#FFFFFF', '#2D2F31'],
    '--color-background-muted': ['#F7F8FA', '#2D2F31'],

    '--color-border': ['#E4E6EB', '#3E4042'],
    '--color-border-emphasized': ['#CED0D4', '#525457'],
    '--color-border-control': ['#8A8D91', '#6E7074'],

    '--color-text-primary': ['#1C1E21', '#E4E6EB'],
    '--color-text-secondary': ['#65676B', '#B0B3B8'],
    '--color-icon-primary': ['#1C1E21', '#E4E6EB'],
    '--color-icon-secondary': ['#65676B', '#B0B3B8'],

    '--color-success': ['#047857', '#34D399'],
    '--color-success-muted': ['#ECFDF5', '#064E3B'],
    '--color-on-success': ['#FFFFFF', '#062C22'],
    '--color-text-success': ['#047857', '#34D399'],
    '--color-on-success-muted': ['#047857', '#6EE7B7'],

    '--color-warning': ['#B45309', '#FBBF24'],
    '--color-warning-muted': ['#FFFBEB', '#451A03'],
    '--color-on-warning': ['#FFFFFF', '#2D1202'],
    '--color-text-warning': ['#B45309', '#FBBF24'],
    '--color-on-warning-muted': ['#92400E', '#FDE68A'],

    '--color-error': ['#BE123C', '#FB7185'],
    '--color-error-muted': ['#FFF1F2', '#4C0519'],
    '--color-on-error': ['#FFFFFF', '#2E0310'],
    '--color-text-error': ['#BE123C', '#FB7185'],
    '--color-on-error-muted': ['#9F1239', '#FECDD3'],
  },
});
