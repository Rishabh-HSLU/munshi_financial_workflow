import { useState } from 'react';
import * as stylex from '@stylexjs/stylex';
import { Button } from '@astryxdesign/core/Button';
import { Heading } from '@astryxdesign/core/Heading';
import { Layout, LayoutContent, LayoutHeader } from '@astryxdesign/core/Layout';
import { Text } from '@astryxdesign/core/Text';
import { Theme } from '@astryxdesign/core/theme';
import { spacingVars, colorVars } from '@astryxdesign/core/theme/tokens.stylex';
import { defaultThemeSlug, themes } from './astryx-themes';

const styles = stylex.create({
  shell: {
    minHeight: '100dvh',
    backgroundColor: colorVars['--color-background-body'],
  },
  headerRow: {
    display: 'flex',
    alignItems: 'center',
    justifyContent: 'space-between',
    gap: spacingVars['--spacing-4'],
    paddingBlock: spacingVars['--spacing-3'],
    paddingInline: spacingVars['--spacing-5'],
    backgroundColor: colorVars['--color-background-surface'],
    borderBottomWidth: '1px',
    borderBottomStyle: 'solid',
    borderBottomColor: colorVars['--color-border'],
  },
  contentWrap: {
    padding: spacingVars['--spacing-6'],
  },
});

export function App() {
  const [mode, setMode] = useState<'light' | 'dark'>('light');

  return (
    <Theme theme={themes[defaultThemeSlug]} mode={mode}>
      <Layout
        xstyle={styles.shell}
        header={
          <LayoutHeader xstyle={styles.headerRow}>
            <Heading level={4}>Munshi · CA Firm Finalization</Heading>
            <Button
              label={mode === 'light' ? 'Switch to Dark' : 'Switch to Light'}
              variant="secondary"
              size="sm"
              onClick={() => setMode((m) => (m === 'light' ? 'dark' : 'light'))}
            />
          </LayoutHeader>
        }
        content={
          <LayoutContent xstyle={styles.contentWrap}>
            <Text type="body" color="primary">
              Meta Business Suite Precision theme ready for Chartered Accountants.
            </Text>
          </LayoutContent>
        }
      />
    </Theme>
  );
}

export default App;
