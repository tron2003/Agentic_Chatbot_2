import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
// Zen Kaku Gothic New for text; Shippori Mincho (day) and Shippori Mincho B1 (night) for headings.
// Text keeps the Japanese slices so Japanese messages render in the same font (the browser downloads
// only the slices a page uses). Headings are English, so they load the Latin subset only, which keeps
// the build small; any Japanese heading glyph falls back through the --display-font stack.
import '@fontsource/zen-kaku-gothic-new/400.css';
import '@fontsource/zen-kaku-gothic-new/500.css';
import '@fontsource/zen-kaku-gothic-new/700.css';
import '@fontsource/shippori-mincho/latin-500.css';
import '@fontsource/shippori-mincho/latin-600.css';
import '@fontsource/shippori-mincho-b1/latin-500.css';
import '@fontsource/shippori-mincho-b1/latin-600.css';
import App from './App';
import './index.css';

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
