import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
// Zen Kaku Gothic New for text; Shippori Mincho (day) and Shippori Mincho B1 (night) for headings.
// Only the Latin slices load up front. The Japanese slices (~120 @font-face rules per weight, which
// used to make the main stylesheet ~500 KB) load the first time Japanese appears (lib/fonts.ts);
// until then Japanese uses the system's Japanese font from the --font-sans stack.
import '@fontsource/zen-kaku-gothic-new/latin-400.css';
import '@fontsource/zen-kaku-gothic-new/latin-500.css';
import '@fontsource/zen-kaku-gothic-new/latin-700.css';
import '@fontsource/zen-kaku-gothic-new/latin-ext-400.css';
import '@fontsource/zen-kaku-gothic-new/latin-ext-500.css';
import '@fontsource/zen-kaku-gothic-new/latin-ext-700.css';
import '@fontsource/shippori-mincho/latin-500.css';
import '@fontsource/shippori-mincho/latin-600.css';
import '@fontsource/shippori-mincho-b1/latin-500.css';
import '@fontsource/shippori-mincho-b1/latin-600.css';
import App from './App';
import './index.css';
import { registerServiceWorker } from './lib/pwa';

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);

registerServiceWorker();
