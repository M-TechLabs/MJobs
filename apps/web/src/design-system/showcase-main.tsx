import React from 'react';
import {createRoot} from 'react-dom/client';
import '../style.css';
import './showcase.css';
import {DesignSystemShowcase, themeFromSearch} from './showcase';

// Development-only entry for design-system.html; vite build only bundles index.html.
createRoot(document.getElementById('root')!).render(<React.StrictMode><DesignSystemShowcase initialTheme={themeFromSearch(window.location.search)}/></React.StrictMode>);
