import { useState } from 'react';
import { LayerProvider } from '@astryxdesign/core/Layer';
import { Theme } from '@astryxdesign/core/theme';
import { defaultThemeSlug, themes } from './astryx-themes';
import { AppFrame } from './components/AppFrame';
import { AuditQueriesPage } from './pages/AuditQueriesPage';
import { ClientsHubPage } from './pages/ClientsHubPage';
import { FinalizationWorkspacePage } from './pages/FinalizationWorkspacePage';
import { AppProvider, useApp } from './state/AppContext';

function ActiveView() {
  const { view } = useApp();
  if (view === 'workspace') return <FinalizationWorkspacePage />;
  if (view === 'queries') return <AuditQueriesPage />;
  return <ClientsHubPage />;
}

export function App() {
  const [colorMode, setColorMode] = useState<'light' | 'dark'>('light');

  return (
    <Theme theme={themes[defaultThemeSlug]} mode={colorMode}>
      <LayerProvider>
        <AppProvider
          colorMode={colorMode}
          onToggleColorMode={() => setColorMode((m) => (m === 'light' ? 'dark' : 'light'))}
        >
          <AppFrame>
            <ActiveView />
          </AppFrame>
        </AppProvider>
      </LayerProvider>
    </Theme>
  );
}

export default App;
