# website/ — landing de nubecita

Un solo sitio con la consola: `app.py` sirve la landing en `/` y la consola SPA (`web/`)
en `/consola`. Se deploya con el mismo hook post-receive que el backend (sin deploy aparte).

- `public/` se sirve tal cual (sin build), con allowlist en `app.py` (`LANDING_FILES`):
  `/`, `/support.js`, `/assets/favicon.svg`, `/assets/og.png`, `/assets/consola.png`
  (captura real de la consola: `web/index.html` con datos de ejemplo). Un archivo nuevo en
  `public/` hay que sumarlo a esa allowlist.
- `public/index.html` — landing (formato x-dc); `public/support.js` — runtime x-dc
  (React/Babel por CDN). No editar `support.js`.
- "Ingresar" lleva a `/consola`; el login de la consola tiene "Conocé nubecita" → `/`.
- Si `website/public/index.html` no está deployado, `/` cae a la consola (nada se rompe).
- Test: `tests/test_site.py` (corre en `ci/check.py`).

## Identidad (Minka 3b · Vivid Textile Band)

- Símbolo: tres bandas tejidas en zigzag (`<symbol id="mk">` en `index.html`, `assets/favicon.svg`).
- Wordmark `NUBECITA` en Archivo 800; títulos Archivo, cuerpo IBM Plex Sans, etiquetas IBM Plex Mono.
- Paleta: tinta `#241a3a` · magenta `#d63f86` (texto chico `#a62868`) · teal `#2aa39a` (red/aporte) · azafrán `#e2a73a` · crema `#f6efe4`.
- `assets/og.png` se renderiza desde `src/og-image.dc.html` (1200×630).
