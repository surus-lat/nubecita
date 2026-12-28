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

ROOT = Path(__file__).resolve().parent.parent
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
function fmtCr(v){return String(v);}
function tipIco(t){return `<span class="tip" tabindex="0" role="note" title="${esc(t)}" aria-label="${esc(t)}">?</span>`;}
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
        run_js(r"""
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

    def test_model_names_leave_engine_and_technical_suffixes_to_details(self):
        run_js(r"""
            assert.equal(aiDisplayName({name: 'Qwen 32B en vLLM', engine: 'vLLM'}), 'Qwen 32B');
            assert.equal(aiDisplayName({name: 'BGE M3 Embeddings', engine: 'vLLM'}), 'BGE M3');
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
            assert.match(placeholder, /Authorization: Bearer TU_TOKEN/);
            assert.doesNotMatch(placeholder, /\*\*\*/);
        """)

    def test_endpoint_card_exposes_provisioning_cancellation(self):
        run_js(r"""
            const ep = {id: 'ep1', name: 'qwen-prod', image_id: 'qwen', model: 'Qwen', status: 'provisioning', resources: {gpu: 1, cpu: 8, ram_mb: 16384, disk_gb: 30}, autostop_minutes: 15, created_at: 1};
            const html = aiEndpointCard(ep);
            assert.match(html, /qwen-prod/);
            assert.match(html, /Desplegando/);
            assert.match(html, /Cancelar despliegue/);
            assert.doesNotMatch(html, />Eliminar</);
        """)

    def test_endpoint_card_has_operational_facts_and_actions(self):
        run_js(r"""
            const ep = {id: 'ep1', name: 'qwen-prod', image_id: 'qwen', model: 'Qwen', status: 'running', url: 'https://api.test/v1', resources: {gpu: 1, gpu_model: 'RTX A5000', cpu: 8, ram_mb: 16384, disk_gb: 30}, autostop_minutes: 15, last_request_at: 0, created_at: 1, api: 'openai'};
            const html = aiEndpointCard(ep);
            assert.match(html, /qwen-prod/);
            assert.match(html, /Activo/);
            assert.match(html, /Apagado automático/);
            assert.match(html, /Cómo usarlo/);
            assert.match(html, /Detener/);
        """)

    def test_deploy_form_offers_private_and_org_public_visibility(self):
        run_js(r"""
            const im = {id: 'qwen', name: 'Qwen 7B', model: 'Qwen/Qwen2.5-7B',
                        engine: 'vLLM', api: 'openai', available: true, resources: {}};
            const form = aiDeployContent(im, [im], false, null);
            assert.match(form, /id="aiVisibility"/);
            assert.match(form, /<option value="private" selected>Privado/);
            assert.match(form, /<option value="public">Público/);
            assert.match(form, /cualquiera de la org/i);
            assert.match(form, /solo vos podés detenerlo/i);
        """)

    def test_visibility_confirmation_uses_action_label_and_neutral_button(self):
        ask_match = re.search(r"^let cfResolve=null;function askConfirm.*$", HTML, re.M)
        self.assertIsNotNone(ask_match)
        start = HTML.index("async function aiToggleVisibility")
        toggle_src = HTML[start:HTML.index("\n}\n", start) + 3]
        script = (
            "const assert=require('node:assert/strict');\n"
            "const els={cfTitle:{textContent:''},cfText:{textContent:''},cfYes:{textContent:'',className:''}};\n"
            "const modal={classList:{add(){this.shown=true;}}};\n"
            "function $(sel){return sel==='#confirmModal'?modal:els[sel.slice(1)];}\n"
            f"eval({json.dumps(ask_match.group(0))});\n"
            "askConfirm('Borrar VM','x');\n"
            "assert.equal(els.cfYes.textContent,'Borrar');\n"
            "assert.equal(els.cfYes.className,'danger');\n"
            "askConfirm('Hacer público «demo»','x','Hacer público',false);\n"
            "assert.equal(els.cfYes.textContent,'Hacer público');\n"
            "assert.equal(els.cfYes.className,'');\n"
            "assert.equal(modal.classList.shown,true);\n"
            f"eval({json.dumps(toggle_src)});\n"
            "let captured;\n"
            "askConfirm=async (...args)=>{captured=args;return false;};\n"
            "(async()=>{\n"
            "  await aiToggleVisibility('ep1','public','demo',null);\n"
            "  assert.equal(captured[2],'Hacer público');\n"
            "  assert.equal(captured[3],false);\n"
            "  assert.doesNotMatch(captured[2],/borrar/i);\n"
            "  await aiToggleVisibility('ep1','private','demo',null);\n"
            "  assert.equal(captured[2],'Hacer privado');\n"
            "  assert.equal(captured[3],false);\n"
            "})().catch(e=>{console.error(e);process.exit(1);});\n"
        )
        proc = subprocess.run([NODE, "-e", script], text=True, capture_output=True, cwd=ROOT)
        if proc.returncode:
            raise AssertionError((proc.stderr or proc.stdout).strip())

    def test_endpoint_card_marks_public_and_private_with_owner_control(self):
        run_js(r"""
            const base = {id: 'ep1', name: 'qwen-prod', image_id: 'qwen', model: 'Qwen',
                          status: 'running', resources: {}, created_at: 1, api: 'openai'};
            const priv = aiEndpointCard({...base, visibility: 'private', is_owner: true, can_manage: true});
            assert.match(priv, /Privado/);
            assert.match(priv, /Hacer público/);
            const pub = aiEndpointCard({...base, visibility: 'public', is_owner: true, can_manage: true});
            assert.match(pub, /Público/);
            assert.match(pub, /Hacer privado/);
            assert.match(pub, /Cualquier usuario de la org/);
        """)

    def test_shared_public_endpoint_is_usable_but_not_manageable(self):
        run_js(r"""
            const ep = {id: 'ep1', name: 'qwen-compartido', image_id: 'qwen', model: 'Qwen',
                        status: 'running', visibility: 'public', owner: 'alice',
                        is_owner: false, can_manage: false, resources: {}, created_at: 1,
                        api: 'openai'};
            const html = aiEndpointCard(ep);
            assert.match(html, /Compartido con la org/);
            assert.match(html, /alice/);
            assert.match(html, /Cómo usarlo/);
            assert.doesNotMatch(html, /Hacer privado/);
            assert.doesNotMatch(html, />Detener</);
            assert.doesNotMatch(html, />Eliminar</);
        """)

    def test_admin_can_manage_shared_endpoint_without_owner_copy(self):
        run_js(r"""
            const ep = {id: 'ep1', name: 'qwen-ajeno', image_id: 'qwen', model: 'Qwen',
                        status: 'running', visibility: 'public', owner: 'alice',
                        is_owner: false, can_manage: true, resources: {}, created_at: 1,
                        api: 'openai'};
            const html = aiEndpointCard(ep);
            assert.match(html, /Endpoint de la org/);
            assert.match(html, /Hacer privado/);
            assert.match(html, />Detener</);
            assert.doesNotMatch(html, /Solo vos podés verlo y usarlo/);
        """)

    def test_draw_groups_own_and_org_shared_endpoints(self):
        run_js(r"""
            aiState.images = [];
            aiState.endpoints = [
                {id: 'mine', name: 'mio', status: 'running', visibility: 'private', is_owner: true, can_manage: true},
                {id: 'shared', name: 'de-alice', status: 'running', visibility: 'public', owner: 'alice', is_owner: false, can_manage: false}
            ];
            aiDraw();
            assert.match(__root.innerHTML, /Mis endpoints/);
            assert.match(__root.innerHTML, /Compartidos con la org/);
            assert.ok(__root.innerHTML.indexOf('mio') < __root.innerHTML.indexOf('de-alice'));
            aiState.endpoints = [];
        """)

    def test_created_intro_explains_who_can_use_it(self):
        run_js(r"""
            const pub = aiCreatedIntro({status: 'running', visibility: 'public'});
            assert.match(pub, /cualquier usuario de la org/);
            assert.match(pub, /solo vos podés administrarlo/);
            const priv = aiCreatedIntro({status: 'running', visibility: 'private'});
            assert.match(priv, /solo vos podés verlo y usarlo/);
        """)

    def test_connect_modal_is_stepped_and_keeps_selector(self):
        self.assertRegex(HTML, re.compile(
            r'<ol class="ai-connect-steps">[\s\S]*?'
            r'Hacé la primera llamada[\s\S]*?'
            r'Probar en vivo'))
        self.assertIn("x-nubecita-ai-endpoint: ${esc(ep.id)}", HTML)
        self.assertIn('style="white-space:nowrap">Authorization: Bearer TU_TOKEN</code>', HTML)
        self.assertRegex(HTML, re.compile(
            r"\.ai-connect-step\s*\{[^}]*grid-template-columns\s*:\s*28px", re.S))

    def test_visibility_styles_work_on_mobile_and_desktop(self):
        css_ai = HTML.split('/* ── AI Endpoints', 1)[1].split('</style>', 1)[0]
        self.assertRegex(css_ai, re.compile(
            r"\.ai-visibility-row\s*\{[^}]*grid-template-columns\s*:\s*1fr", re.S))
        self.assertRegex(css_ai, re.compile(
            r"\.ai-card-badges\s*\{[^}]*flex-wrap\s*:\s*wrap", re.S))
        self.assertRegex(css_ai, re.compile(
            r"@media\(max-width:800px\)[\s\S]*?"
            r"\.ai-connect-step\s*\{[^}]*grid-template-columns\s*:\s*26px", re.S))

    def test_failed_endpoint_surfaces_error_detail(self):
        run_js(r"""
            const ep = {id: 'ep1', name: 'qwen-prod', image_id: 'qwen', status: 'failed', error: 'health check timeout', resources: {}, created_at: 1};
            const html = aiEndpointCard(ep);
            assert.match(html, /Ver detalle del error/);
            assert.match(html, /health check timeout/);
        """)

    def test_catalog_card_has_no_endpoint_operations(self):
        run_js(r"""
            aiState.endpoints = [];
            const html = aiImageCard({id: 'qwen', name: 'Qwen 7B', model: 'qwen', available: true, engine: 'vLLM', resources: {gpu: 1, cpu: 8, ram_mb: 16384, disk_gb: 30}, api: 'openai'});
            assert.match(html, /Qwen 7B/);
            assert.match(html, /Desplegar/);
            assert.doesNotMatch(html, /Cómo usarlo|Cancelar despliegue|Activo/);
        """)

    def test_overview_separates_endpoints_from_catalog(self):
        run_js(r"""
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
        run_js(r"""
            aiState.images = [{id: 'qwen', name: 'Qwen 7B', model: 'qwen', available: true, resources: {}, api: 'openai'}];
            aiState.endpoints = [];
            aiDraw();
            assert.doesNotMatch(__root.innerHTML, /Mis endpoints/);
            assert.match(__root.innerHTML, /Catálogo de modelos/);
        """)

    def test_deploy_review_does_not_reopen_full_catalog(self):
        run_js(r"""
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

    def test_overview_uses_plain_language_and_discloses_steps(self):
        run_js(r"""
            aiState.images = [];
            aiState.endpoints = [];
            aiDraw();
            const html = __root.innerHTML;
            const hero = html.split('</section>', 1)[0];
            assert.doesNotMatch(hero, /Docker|GPU|puerto|parámetros|infraestructura/i);
            assert.match(html, /<details class="ai-disclosure ai-how"><summary>Cómo funciona<\/summary>/);
            assert.match(html, /<details class="ai-disclosure ai-how">[\s\S]*ai-steps/);
            assert.doesNotMatch(html, /ai-stats/);
        """)

    def test_endpoint_discloses_resources_only_after_request(self):
        run_js(r"""
            const ep = {
                id: 'ep1', name: 'qwen-prod', image_id: 'qwen', model: 'qwen',
                status: 'running', url: 'https://api.test/v1', api: 'chat_completions',
                resources: {gpu: 1, gpu_name: 'RTX A5000', vcpu: 8, ram_gb: 32},
                autostop_minutes: 15, usage_usd: 3.25, created_at: 1700000000
            };
            const html = aiEndpointCard(ep);
            const before = html.replace(/<details\b[\s\S]*?<\/details>/g, '');
            assert.match(before, /Activo/);
            assert.match(before, /Apagado automático/);
            assert.match(before, /Cómo usarlo/);
            assert.doesNotMatch(before, /RTX A5000|vCPU|RAM|OpenAI · Chat Completions|Última actividad|Creado/);
            const details = html.match(/<details class="ai-disclosure ai-tech">[\s\S]*?<\/details>/)[0];
            assert.match(details, /Detalles técnicos/);
            assert.match(details, /RTX A5000/);
            assert.match(details, /OpenAI · Chat Completions/);
            assert.match(details, /Última actividad/);
        """)

    def test_catalog_discloses_specs_only_after_request(self):
        run_js(r"""
            const im = {
                id: 'qwen', name: 'Qwen 7B', model: 'Qwen/Qwen2.5-7B-Instruct',
                engine: 'vLLM', available: true, api: 'openai',
                description: 'Responde preguntas y genera texto.',
                resources: {gpu: 1, gpu_name: 'RTX A5000', vcpu: 8, ram_gb: 32, disk_gb: 50}
            };
            const html = aiImageCard(im);
            const before = html.replace(/<details\b[\s\S]*?<\/details>/g, '');
            assert.match(before, /<h1 class="ai-card-model">Qwen 7B<\/h1>/);
            assert.match(before, /<h2 class="ai-card-engine">vLLM<\/h2>/);
            assert.match(before, /Responde preguntas y genera texto/);
            assert.match(before, /Desplegar/);
            assert.doesNotMatch(before, /Qwen\/Qwen2\.5|RTX A5000|vCPU|RAM|Chat Completions/);
            const details = html.match(/<details class="ai-disclosure ai-tech ai-catalog-tech">[\s\S]*?<\/details>/)[0];
            assert.match(details, /Detalles del modelo y engine/);
            assert.match(details, /Qwen\/Qwen2\.5-7B-Instruct/);
            assert.match(details, /vLLM/);
            assert.match(details, /RTX A5000/);
        """)

    def test_image_card_shows_model_h1_and_engine_h2_with_version(self):
        run_js(r"""
            const im = {id: 'basalt-qwen4-35b', name: 'Qwen4-35B-A3B', model: 'Qwen3.8-Flash-Next',
                        engine: 'basalt', image: 'nubecita/basalt-qwen4-35b:0.2',
                        available: true, api: 'openai',
                        resources: {gpu: 1, gpu_model: 'RTX A5000', cpu: 8, ram_mb: 32768, disk_gb: 100}};
            const html = aiImageCard(im);
            const before = html.replace(/<details\b[\s\S]*?<\/details>/g, '');
            assert.match(before, /<h1 class="ai-card-model">Qwen4-35B-A3B<\/h1>/);
            assert.match(before, /<h2 class="ai-card-engine">basalt <span class="ai-card-ver">v0\.2<\/span><\/h2>/);
            assert.doesNotMatch(before, /Qwen3\.8-Flash-Next|RTX A5000|Chat Completions/);
            const details = html.match(/<details class="ai-disclosure ai-tech ai-catalog-tech">[\s\S]*?<\/details>/)[0];
            assert.match(details, /Detalles del modelo y engine/);
            assert.match(details, /Qwen3\.8-Flash-Next/);
            assert.match(details, /Engine: basalt v0\.2/);
        """)

    def test_deploy_flow_discloses_specs_only_after_request(self):
        run_js(r"""
            const im = {
                id: 'qwen', name: 'Qwen 7B', model: 'Qwen/Qwen2.5-7B-Instruct',
                engine: 'vLLM', available: true, api: 'openai',
                description: 'Responde preguntas y genera texto.',
                resources: {gpu: 1, gpu_name: 'RTX A5000', vcpu: 8, ram_gb: 32, disk_gb: 50}
            };
            const option = aiImageOption(im, 'qwen');
            const optionBefore = option.split('<details', 1)[0];
            assert.match(optionBefore, /Responde preguntas y genera texto/);
            assert.doesNotMatch(optionBefore, /Qwen\/Qwen2\.5|vLLM|RTX A5000|vCPU|RAM|Chat Completions/);
            assert.doesNotMatch(option, /<details/);

            const review = aiPickerContent(im, [im], false);
            const reviewBefore = review.replace(/<details\b[\s\S]*?<\/details>/g, '');
            assert.match(reviewBefore, /Qwen 7B/);
            assert.match(reviewBefore, /Cambiar modelo/);
            assert.doesNotMatch(reviewBefore, /Qwen\/Qwen2\.5|vLLM|RTX A5000|vCPU|RAM|Chat Completions/);
            const details = review.match(/<details class="ai-disclosure ai-tech ai-deploy-tech">[\s\S]*?<\/details>/)[0];
            assert.match(details, /Detalles técnicos/);
            assert.match(details, /Qwen\/Qwen2\.5-7B-Instruct/);
            assert.match(details, /vLLM/);
            assert.match(details, /RTX A5000/);
        """)

    def test_created_modal_keeps_secret_visible_and_discloses_connection(self):
        run_js(r"""
            const ep = {
                id: 'ep1', name: 'qwen-prod', image_id: 'qwen', model: 'qwen',
                status: 'running', url: 'https://api.test/v1', api_key: 'sk-test',
                api: 'openai', resources: {}
            };
            const html = aiCreatedBody(ep);
            const before = html.replace(/<details\b[\s\S]*?<\/details>/g, '');
            assert.match(before, /API key/);
            assert.match(before, /sk-test/);
            assert.doesNotMatch(before, /https:\/\/api\.test\/v1|curl/);
            const details = html.match(/<details class="ai-disclosure ai-created-connect">[\s\S]*?<\/details>/)[0];
            assert.match(details, /Ver conexión/);
            assert.match(details, /https:\/\/api\.test\/v1/);
            assert.match(details, /curl/);
        """)

    def test_disclosures_use_native_controls_with_touch_targets(self):
        self.assertRegex(HTML, re.compile(
            r"\.ai-disclosure\s*>\s*summary\s*\{[^}]*min-height\s*:\s*44px", re.S))
        self.assertRegex(HTML, re.compile(
            r'\.ai-disclosure\s*>\s*summary:focus-visible\s*\{[^"]*outline', re.S))

    def test_css_custom_properties_are_defined(self):
        # Un var() inexistente invalida la declaración: el foco y los colores
        # pueden desaparecer sin que fallen los tests de contenido.
        css_ai = HTML.split('/* ── AI Endpoints', 1)[1].split('</style>', 1)[0]
        js_ai = HTML[HTML.index('function aiDisplayName'):]
        defined = set(re.findall(r"--([A-Za-z0-9_-]+)\s*:", HTML))
        used = set(re.findall(r"var\(--([A-Za-z0-9_-]+)(?=[,)])", css_ai + js_ai))
        self.assertFalse(used - defined,
                         f"tokens CSS sin definir: {sorted(used - defined)}")

    def test_disclosure_summaries_have_distinct_accessible_names(self):
        run_js(r"""
            const endpoint = aiEndpointCard({id: 'ep1', name: 'qwen-prod', image_id: 'qwen', model: 'qwen', status: 'running', url: 'https://api.test/v1', resources: {}, created_at: 1});
            assert.match(endpoint, /<summary aria-label="Detalles técnicos de qwen-prod">/);
            const image = aiImageCard({id: 'qwen', name: 'Qwen 7B en vLLM', engine: 'vLLM', available: true, resources: {}, api: 'openai'});
            assert.match(image, /<summary aria-label="Detalles del modelo y engine de Qwen 7B">Detalles del modelo y engine<\/summary>/);
        """)

    def test_unavailable_reason_is_plain_until_details_requested(self):
        run_js(r"""
            const im = {
                id: 'vision', name: 'Llama Vision', model: 'meta-llama/vision',
                available: false,
                unavailable_reason: 'Sin capacidad ahora; requiere una GPU compatible libre',
                resources: {gpu: 1, gpu_model: 'RTX A6000'}, engine: 'vLLM'
            };
            assert.strictEqual(aiUnavailableMessage(im),
                'No disponible para desplegar ahora. Volvé a intentarlo más tarde.');
            const html = aiImageCard(im);
            const visible = html.replace(/<details\b[\s\S]*?<\/details>/g, '');
            assert.doesNotMatch(visible, /GPU compatible/);
            assert.match(html, /Sin capacidad ahora; requiere una GPU compatible libre/);
        """)

    def test_technical_descriptions_move_behind_disclosure(self):
        run_js(r"""
            const im = {
                id: 'qwen', name: 'Qwen 7B', model: 'Qwen/Qwen2.5-7B',
                available: true, engine: 'llama.cpp', api: 'openai',
                description: 'Chat general en una GPU de nubecita. Ideal para asistentes y respuestas rápidas.',
                resources: {gpu: 1, gpu_model: 'RTX A5000'}
            };
            assert.strictEqual(aiVisibleDescription(im), 'Ideal para asistentes y respuestas rápidas.');
            const html = aiImageCard(im);
            const visible = html.replace(/<details\b[\s\S]*?<\/details>/g, '');
            assert.doesNotMatch(visible, /GPU de nubecita/);
            assert.match(visible, /Ideal para asistentes/);
            assert.match(html, /Chat general en una GPU de nubecita/);
            assert.strictEqual(aiImageOption(im).includes('GPU de nubecita'), false);
        """)

    def test_technical_only_descriptions_keep_a_plain_language_hint(self):
        run_js(r"""
            const bge = aiVisibleDescription({
                name: 'BGE M3', description: 'Embeddings multilingües para búsqueda semántica y RAG.'
            });
            const vision = aiVisibleDescription({
                name: 'Llama Vision', description: 'Respuestas multimodales para documentos e imágenes.'
            });
            assert.match(bge, /documentos/i);
            assert.match(vision, /imágenes/i);
            assert.doesNotMatch(bge, /embeddings|rag/i);
            assert.doesNotMatch(vision, /multimodal/i);
        """)

    def test_ai_typography_does_not_drop_below_12px(self):
        css_ai = HTML.split('/* ── AI Endpoints', 1)[1].split('</style>', 1)[0]
        js_ai = HTML[HTML.index('function aiDisplayName'):]
        for scope, text in (("css", css_ai), ("js", js_ai)):
            sizes = [int(v) for v in re.findall(r"font(?:-size)?:\s*(\d+)px", text)]
            self.assertTrue(sizes)
            self.assertGreaterEqual(min(sizes), 12, f"{scope}: {sorted(set(sizes))}")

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

    def test_ai_refresh_target_is_44px(self):
        self.assertRegex(HTML, re.compile(
            r"\.ai-refresh\s*\{[^}]*min-height\s*:\s*44px", re.S))

    def test_model_choice_target_is_44px(self):
        self.assertRegex(HTML, re.compile(
            r"\.ai-image-body\s*\{[^}]*min-height\s*:\s*44px", re.S))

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


    def test_stopped_endpoint_offers_restart(self):
        run_js(r"""
            const ep = {id: 'ep1', name: 'qwen-prod', image_id: 'qwen', model: 'Qwen', status: 'stopped', resources: {gpu: 1, cpu: 8, ram_mb: 16384, disk_gb: 30}, autostop_minutes: 15, created_at: 1, api: 'openai'};
            const html = aiEndpointCard(ep);
            assert.match(html, /Detenido/);
            assert.match(html, /onclick="aiStart\('ep1','qwen-prod',this\)"/);
            assert.match(html, /Podés arrancarlo cuando quieras/);
            assert.doesNotMatch(html, /Desplegar de nuevo|Reintentar|no se puede reanudar/);
        """)

    def test_starting_endpoint_shows_booting_and_allows_stop(self):
        run_js(r"""
            const ep = {id: 'ep1', name: 'qwen-prod', image_id: 'qwen', model: 'Qwen', status: 'starting', resources: {gpu: 1, cpu: 8, ram_mb: 16384, disk_gb: 30}, autostop_minutes: 15, created_at: 1, api: 'openai'};
            const html = aiEndpointCard(ep);
            assert.match(html, /Arrancando…/);
            assert.match(html, /onclick="aiStop\('ep1','qwen-prod',this\)"/);
            assert.doesNotMatch(html, /aiStart\(|Cancelar despliegue/);
        """)

    def test_ai_start_fn_and_start_route_wired(self):
        block = ai_block()
        self.assertIn("async function aiStart(", block)
        self.assertIn("/ai/endpoints/${encodeURIComponent(id)}/start", block)
        self.assertIn('starting:["Arrancando…","provisioning"]', HTML)

    def test_docs_separate_ai_service_from_vms(self):
        self.assertIn("No incluye las VMs de soporte de AI endpoints", HTML)
        self.assertIn("AI endpoints (servicio independiente)", HTML)
        self.assertIn("/ai/endpoints/{id}/start", HTML)


if __name__ == "__main__":
    unittest.main()
