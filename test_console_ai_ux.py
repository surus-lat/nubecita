"""Contrato UX de AI Endpoints en la consola web.

Extrae las funciones puras del bloque AI de web/index.html y las ejecuta con
Node (sin DOM) para verificar el flujo que ve una persona. Los checks de CSS
son estáticos porque validan reglas puntuales de responsive y especificidad.
"""
import json
import os
import re
import shutil
import subprocess
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HTML = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
BEGIN = "/* AI_TESTABLE_BEGIN */"
END = "/* AI_TESTABLE_END */"
NODE = shutil.which("node")


def ai_block():
    if BEGIN not in HTML or END not in HTML:
        raise AssertionError("No se encontró el bloque testeable de AI Endpoints")
    return HTML.split(BEGIN, 1)[1].split(END, 1)[0]


def run_js(body):
    if not NODE:
        raise unittest.SkipTest("node no está disponible")
    prelude = r"""
const assert = require('node:assert/strict');
function esc(s){return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
function jsq(s){return "'" + String(s ?? '').replace(/\\/g, '\\\\').replace(/'/g, "\\'") + "'";}
const ICO = {ai: 'AI'};
let __root = {innerHTML: ''};
function $(sel){return sel === '#aiRoot' ? __root : null;}
"""
    script = prelude + "\n" + ai_block() + "\n" + textwrap.dedent(body)
    proc = subprocess.run([NODE, "-e", script], text=True, capture_output=True, cwd=ROOT)
    if proc.returncode:
        raise AssertionError((proc.stderr or proc.stdout).strip())
    return proc.stdout


class AIEndpointUXTest(unittest.TestCase):
    def test_created_modal_distinguishes_created_from_ready(self):
        run_js("""
            const provisioning = aiCreatedTitle({name: 'qwen-prod', status: 'provisioning'});
            const running = aiCreatedTitle({name: 'qwen-prod', status: 'running'});
            assert.match(provisioning, /creado/i);
            assert.match(provisioning, /preparando/i);
            assert.doesNotMatch(provisioning, /está listo/i);
            assert.match(running, /está listo/i);
            const body = aiCreatedBody({name: 'qwen-prod', status: 'provisioning', url: 'https://api.test/v1', api_key: 'sk-test', model: 'qwen'});
            assert.match(body, /sk-test/);
            assert.match(body, /guardá/i);
        """)

    def test_api_labels_cover_openai_aliases(self):
        run_js(r"""
            assert.equal(aiApiLabel('openai'), 'OpenAI · Chat Completions');
            assert.equal(aiApiLabel('chat_completions'), 'OpenAI · Chat Completions');
            assert.equal(aiApiLabel('responses'), 'OpenAI · Responses');
        """)

    def test_created_connection_updates_when_endpoint_becomes_ready(self):
        run_js(r"""
            const nodes = {
                '#aiKeyModal': {},
                '#aiKeyTitle': {textContent: ''},
                '#aiCreatedIntro': {textContent: ''},
                '#aiKeyModal .ai-success-icon': {className: '', textContent: '', classList: {toggle(){}}},
                '#aiCreatedKey': {textContent: 'sk-real'},
                '#aiCreatedUrlBlock': {outerHTML: ''},
                '#aiCreatedTest': {outerHTML: ''}
            };
            global.$ = sel => nodes[sel] || null;
            aiState.createdId = 'ep1';
            aiState.endpoints = [{
                id: 'ep1', name: 'qwen-prod', status: 'running', model: 'qwen',
                url: 'https://api.test/v1', image_id: 'qwen', resources: {}
            }];
            aiSyncCreated();
            assert.match(nodes['#aiCreatedUrlBlock'].outerHTML, /https:\/\/api\.test\/v1/);
            assert.doesNotMatch(nodes['#aiCreatedUrlBlock'].outerHTML, /Disponible cuando/);
            assert.match(nodes['#aiCreatedTest'].outerHTML, /curl/);
            assert.match(nodes['#aiCreatedTest'].outerHTML, /Bearer sk-real/);
            assert.doesNotMatch(nodes['#aiCreatedTest'].outerHTML, /curl \/responses/);
        """)

    def test_provisioning_modal_does_not_offer_an_incomplete_curl(self):
        run_js(r"""
            const body = aiCreatedBody({name: 'qwen-prod', status: 'provisioning', model: 'qwen', api_key: 'sk-test'});
            assert.doesNotMatch(body, /curl \/responses/);
            assert.doesNotMatch(body, /id="aiCurl"/);
            assert.match(body, /cuando el endpoint esté activo/i);
        """)

    def test_curl_uses_the_real_key_and_has_valid_authorization(self):
        run_js(r"""
            const curl = aiCurlSnippet('https://api.test/v1', 'qwen', 'sk-test');
            assert.match(curl, /Authorization: Bearer sk-test/);
            assert.doesNotMatch(curl, /TU_API_KEY|\*\*\*/);
            const placeholder = aiCurlSnippet('https://api.test/v1', 'qwen');
            assert.match(placeholder, /Authorization: Bearer TU_API_KEY/);
            assert.doesNotMatch(placeholder, /\*\*\*/);
        """)

    def test_endpoint_card_exposes_provisioning_cancellation(self):
        run_js("""
            const ep = {id: 'ep1', name: 'qwen-prod', image_id: 'qwen', model: 'Qwen', status: 'provisioning', resources: {gpu: 1, cpu: 8, ram_mb: 16384, disk_gb: 30}, autostop_minutes: 15, created_at: 1};
            const html = aiEndpointCard(ep);
            assert.match(html, /qwen-prod/);
            assert.match(html, /Desplegando/);
            assert.match(html, /Cancelar despliegue/);
            assert.doesNotMatch(html, />Eliminar</);
        """)

    def test_endpoint_card_has_operational_facts_and_actions(self):
        run_js("""
            const ep = {id: 'ep1', name: 'qwen-prod', image_id: 'qwen', model: 'Qwen', status: 'running', url: 'https://api.test/v1', resources: {gpu: 1, gpu_model: 'RTX A5000', cpu: 8, ram_mb: 16384, disk_gb: 30}, autostop_minutes: 15, last_request_at: 0, created_at: 1, api: 'openai'};
            const html = aiEndpointCard(ep);
            assert.match(html, /qwen-prod/);
            assert.match(html, /Activo/);
            assert.match(html, /Autostop/);
            assert.match(html, /Cómo usarlo/);
            assert.match(html, /Detener/);
        """)

    def test_failed_endpoint_surfaces_error_detail(self):
        run_js("""
            const ep = {id: 'ep1', name: 'qwen-prod', image_id: 'qwen', status: 'failed', error: 'health check timeout', resources: {}, created_at: 1};
            const html = aiEndpointCard(ep);
            assert.match(html, /Ver detalle del error/);
            assert.match(html, /health check timeout/);
        """)

    def test_catalog_card_has_no_endpoint_operations(self):
        run_js("""
            aiState.endpoints = [];
            const html = aiImageCard({id: 'qwen', name: 'Qwen 7B', model: 'qwen', available: true, engine: 'vLLM', resources: {gpu: 1, cpu: 8, ram_mb: 16384, disk_gb: 30}, api: 'openai'});
            assert.match(html, /Qwen 7B/);
            assert.match(html, /Desplegar/);
            assert.doesNotMatch(html, /Cómo usarlo|Cancelar despliegue|Activo/);
        """)

    def test_overview_separates_endpoints_from_catalog(self):
        run_js("""
            aiState.images = [{id: 'qwen', name: 'Qwen 7B', model: 'qwen', available: true, resources: {}, api: 'openai'}];
            aiState.endpoints = [{id: 'ep1', name: 'qwen-prod', image_id: 'qwen', model: 'qwen', status: 'running', resources: {}, created_at: 2, api: 'openai'}];
            aiDraw();
            const html = __root.innerHTML;
            assert.match(html, /Mis endpoints/);
            assert.match(html, /Catálogo de modelos/);
            assert.ok(html.indexOf('Mis endpoints') < html.indexOf('Catálogo de modelos'));
            assert.match(html, /qwen-prod/);
        """)

    def test_empty_endpoints_leads_with_catalog(self):
        run_js("""
            aiState.images = [{id: 'qwen', name: 'Qwen 7B', model: 'qwen', available: true, resources: {}, api: 'openai'}];
            aiState.endpoints = [];
            aiDraw();
            assert.doesNotMatch(__root.innerHTML, /Mis endpoints/);
            assert.match(__root.innerHTML, /Catálogo de modelos/);
        """)

    def test_deploy_review_does_not_reopen_full_catalog(self):
        run_js("""
            const images = [
                {id: 'qwen', name: 'Qwen 7B', model: 'qwen', available: true, engine: 'vLLM', resources: {}, autostop_minutes: 15},
                {id: 'whisper', name: 'Whisper', model: 'whisper', available: true, engine: 'vLLM', resources: {}, autostop_minutes: 15}
            ];
            const html = aiDeployContent(images[0], images, false);
            assert.match(html, /Qwen 7B/);
            assert.match(html, /Cambiar modelo/);
            assert.doesNotMatch(html, /<fieldset class="ai-image-list"/);
            assert.match(html, /deja de facturar/i);
            assert.match(html, /0 = nunca/i);
        """)

    def test_focus_trap_is_registered_once(self):
        marker = 'document.querySelector(".modal.show .ai-modal")'
        self.assertEqual(HTML.count(marker), 1)

    def test_modal_width_and_mobile_priorities_are_explicit(self):
        self.assertRegex(HTML, re.compile(r"\.modal\s+\.cbox\.ai-modal\s*\{[^}]*width\s*:\s*min\(760px", re.S))
        # Hay varios breakpoints de 900px: el de AI es el que contiene sus selectores.
        blocks = re.findall(r"@media\s*\(max-width:900px\)\s*\{(.*?)\n\}", HTML, re.S)
        mobile = next((block for block in blocks if ".ai-steps" in block), None)
        self.assertIsNotNone(mobile, "falta el breakpoint mobile de AI")
        self.assertIn(".ai-steps,.ai-stats{display:none}", mobile.replace(" ", ""))
        for selector in (".ai-eyebrow", ".ai-status", ".ai-chip", ".ai-facts dt",
                         ".ai-connect-label", ".ai-error-detail", ".ai-minichat-label",
                         ".ai-image-model"):
            self.assertRegex(mobile, re.compile(
                re.escape(selector) + r"[^{}]*\{[^}]*font-size\s*:\s*12px", re.S),
                f"{selector} debe ser legible en mobile (>=12px)")
        self.assertRegex(HTML, re.compile(r"\.ai-actions\s+\.sm\s*\{[^}]*min-height\s*:\s*44px", re.S))
        self.assertRegex(HTML, re.compile(r"\.modal\s+\.cbox\.ai-modal\s+button[^{]*\{[^}]*min-height\s*:\s*44px", re.S))
        self.assertRegex(HTML, re.compile(r"\.modal\s+\.cbox\.ai-modal\s*>\s*\.x\s*\{[^}]*width\s*:\s*44px[^}]*height\s*:\s*44px", re.S))
        self.assertRegex(HTML, re.compile(r"\.modal\s+\.cbox\.ai-modal\s+input:not\(\[type=radio\]\):not\(\[type=checkbox\]\)[^{]*\{[^}]*min-height\s*:\s*44px", re.S))

    def test_primary_deploy_targets_are_at_least_44px(self):
        self.assertRegex(HTML, re.compile(
            r"\.ai-hero\s+\.ai-primary\s*\{[^}]*min-height\s*:\s*44px", re.S))
        base = re.search(r"^\.ai-primary\{([^}]*)\}", HTML, re.M)
        self.assertIsNotNone(base, "falta la regla base de .ai-primary")
        self.assertRegex(base.group(1), r"min-height\s*:\s*44px")

    def test_deploy_close_button_does_not_submit(self):
        # La × vive dentro del form de despliegue: sin type=button puede disparar aiSubmit.
        self.assertRegex(ai_block(), re.compile(
            r'<button class="x" type="button" onclick="aiCloseDeploy\(\)"', re.S))


if __name__ == "__main__":
    unittest.main()
