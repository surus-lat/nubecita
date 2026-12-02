# website/ — landing de nubecita

Sitio estático servido por Cloudflare Pages (proyecto `nubecita-web`, dominio https://nubecita.lat;
https://nubecita-web.pages.dev). Independiente del backend: no lo sirve `app.py`.

- `public/` es lo que se publica tal cual (sin build).
- `public/index.html` — landing (formato x-dc); `public/support.js` — runtime x-dc
  (React/Babel por CDN). No editar `support.js`.
- Deploy: `.github/workflows/website-deploy.yml` corre al mergear a `main` cambios en
  `website/**`. Cambios al backend no disparan este workflow.
- Para actualizar la landing: reemplazar `public/index.html` en una rama + PR.

## Identidad (Minka 3b · Vivid Textile Band)

- Símbolo: tres bandas tejidas en zigzag (`<symbol id="mk">` en `index.html`, `assets/favicon.svg`).
- Wordmark `NUBECITA` en Archivo 800; títulos Archivo, cuerpo IBM Plex Sans, etiquetas IBM Plex Mono.
- Paleta: tinta `#241a3a` · magenta `#d63f86` (texto chico `#a62868`) · teal `#2aa39a` (red/aporte) · azafrán `#e2a73a` · crema `#f6efe4`.
- `assets/og.png` se renderiza desde `src/og-image.dc.html` (1200×630).
