# website/ — landing de nubecita

Sitio estático servido por Cloudflare Pages (proyecto `nubecita-web`, dominio https://nubecita.lat;
https://nubecita-web.pages.dev). Independiente del backend: no lo sirve `app.py`.

- `public/` es lo que se publica tal cual (sin build).
- `public/index.html` — landing (formato x-dc); `public/support.js` — runtime x-dc
  (React/Babel por CDN). No editar `support.js`.
- Deploy: `.github/workflows/website-deploy.yml` corre al mergear a `main` cambios en
  `website/**`. Cambios al backend no disparan este workflow.
- Para actualizar la landing: reemplazar `public/index.html` en una rama + PR.
