from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

router = APIRouter(tags=["operator-review-ui"])

_PAGE = r"""<!doctype html>
<html lang="pt-PT">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DGM-MAT · Revisão de alterações</title>
<meta name="color-scheme" content="light">
<style>
:root{font-family:Segoe UI,Arial,sans-serif;color:#182230;background:#f3f5f8;font-synthesis:none}
*{box-sizing:border-box}body{margin:0}header{background:#14263d;color:#fff;padding:22px max(20px,calc((100vw - 1120px)/2))}
header h1{font-size:22px;margin:0 0 6px}header p{margin:0;color:#d5e0ec;font-size:14px}
main{max-width:1120px;margin:22px auto;padding:0 16px}
.notice{background:#fff8e7;border:1px solid #f0d99b;border-radius:10px;padding:13px 16px;margin-bottom:18px;font-size:14px;line-height:1.5}
.layout{display:grid;grid-template-columns:310px minmax(0,1fr);gap:18px;align-items:start}
.panel{background:#fff;border:1px solid #dfe5ec;border-radius:12px;overflow:hidden}
.panel h2{font-size:16px;margin:0;padding:16px;border-bottom:1px solid #e8edf2}
#proposal-list{padding:8px;max-height:70vh;overflow:auto}
.proposal{display:block;width:100%;text-align:left;background:#fff;border:1px solid transparent;border-radius:8px;padding:12px;margin:3px 0;color:inherit;cursor:pointer}
.proposal:hover,.proposal.selected{background:#f0f5fb;border-color:#c8d8ea}
.proposal strong{display:block;font-size:14px;overflow-wrap:anywhere;margin-bottom:6px}
.proposal small{display:block;color:#637286;line-height:1.4}
.status{display:inline-block;font-size:11px;font-weight:700;border-radius:20px;padding:3px 8px;background:#edf1f5;color:#46566a;margin-top:8px}
.status.pending{background:#fff2cf;color:#795600}.status.done{background:#e2f5e9;color:#17643a}.status.bad{background:#fde8e7;color:#9a2924}
#detail{padding:18px;min-height:320px}
#empty{color:#66758a;text-align:center;padding:70px 20px}
h3{font-size:15px;margin:18px 0 8px}
#objective{line-height:1.55;white-space:pre-wrap}
#files{display:flex;flex-wrap:wrap;gap:7px}
.file{font-family:Consolas,monospace;font-size:12px;background:#eef2f6;border-radius:6px;padding:5px 8px;overflow-wrap:anywhere}
pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#101b2a;color:#e5edf7;border-radius:9px;padding:14px;font:12px/1.5 Consolas,monospace;max-height:420px;overflow:auto}
.actions{display:flex;flex-wrap:wrap;gap:10px;margin:18px 0}
button.action{border:0;border-radius:8px;padding:11px 15px;font-weight:700;font-size:13px;cursor:pointer}
button:disabled{opacity:.45;cursor:not-allowed}
.yes{background:#176b43;color:white}.no{background:#fff;color:#9b302a;border:1px solid #d8a4a0!important}.run{background:#245b91;color:#fff}.refresh{background:#e9eef4;color:#26394e}
#message{padding:11px 13px;border-radius:8px;background:#edf3fa;color:#29425e;font-size:13px;line-height:1.5;white-space:pre-wrap}
#message.error{background:#fdebea;color:#8f2924}
#test-output{margin-top:12px}
.meta{font-size:12px;color:#66758a;line-height:1.6;overflow-wrap:anywhere}
@media(max-width:760px){.layout{grid-template-columns:1fr}#proposal-list{max-height:260px}.actions{display:grid;grid-template-columns:1fr}button.action{width:100%}}
</style>
</head>
<body>
<header><h1>DGM-MAT · Revisão de alterações</h1><p>Área privada deste computador · propostas, autorização e testes</p></header>
<main>
<div class="notice"><strong>Importante:</strong> ler uma proposta não altera nada. Ao escolher SIM, o DGM-MAT só pode aplicar a alteração numa cópia isolada. O projeto original não é modificado. Os testes são uma ação separada e ficam registados.</div>
<section id="connect-panel" class="panel" style="padding:20px;margin-bottom:18px">
<p>Para começar, confirma que estás a abrir esta página no teu próprio computador.</p>
<button id="connect-button" type="button" class="action run">Ligar ao DGM-MAT neste computador</button>
<p id="connect-message" class="meta">A sessão só é iniciada quando carregares neste botão.</p>
</section>
<div class="layout" id="workspace" hidden>
<section class="panel"><h2>Propostas recentes</h2><div id="proposal-list"><p class="meta">A ligar ao DGM-MAT local…</p></div></section>
<section class="panel"><div id="empty">Escolhe uma proposta na lista para veres o que vai mudar.</div><div id="detail" hidden>
<h2 id="title">Proposta</h2><p class="meta" id="meta"></p>
<h3>O que se pretende fazer</h3><div id="objective"></div>
<h3>Ficheiros envolvidos</h3><div id="files"></div>
<h3>Alterações propostas</h3><pre id="diff"></pre>
<div id="decision" class="actions"></div>
<div id="message" role="status" aria-live="polite">Aguardando decisão.</div>
<div id="test-output"></div>
</div></section>
</div>
</main>
<script>
(() => {
"use strict";
const $ = id => document.getElementById(id);
let token = sessionStorage.getItem("dgm_operator_review_token") || "";
let selectedId = "";
let selected = null;
const CLIENT_ID = "dgm-mat-operator-review";

async function rawFetch(path, options={}) {
  return fetch(path, {...options, cache:"no-store", credentials:"same-origin", redirect:"error"});
}
async function createSession() {
  const codeResponse = await rawFetch("/auth/pairing-code");
  if (!codeResponse.ok) throw new Error("Não foi possível iniciar a sessão local. Abre esta página no próprio computador onde corre o DGM-MAT.");
  const codeData = await codeResponse.json();
  const pairResponse = await rawFetch("/auth/pair", {
    method:"POST", headers:{"Content-Type":"application/json"},
    body:JSON.stringify({code:codeData.pairing_code, client_id:CLIENT_ID})
  });
  if (!pairResponse.ok) throw new Error("O DGM-MAT recusou a sessão local (" + pairResponse.status + ").");
  const pairData = await pairResponse.json();
  token = pairData.access_token;
  sessionStorage.setItem("dgm_operator_review_token", token);
}
async function api(path, options={}) {
  if (!token) throw new Error("Sessão não iniciada. Carrega em Ligar ao DGM-MAT neste computador.");
  const headers = new Headers(options.headers || {});
  headers.set("Authorization","Bearer " + token);
  if (options.body && !headers.has("Content-Type")) headers.set("Content-Type","application/json");
  let response = await rawFetch(path,{...options,headers});
  if (response.status === 401) {
    token = ""; sessionStorage.removeItem("dgm_operator_review_token");
    $("connect-panel").hidden=false; $("workspace").hidden=true;
    $("connect-button").disabled=false; $("connect-button").textContent="Ligar ao DGM-MAT neste computador";
    throw new Error("A sessão local expirou. Carrega novamente em Ligar para continuares.");
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.detail?.message || data.detail || ("Pedido recusado (" + response.status + ")."));
  return data;
}
function message(text,error=false) {
  $("message").textContent = text;
  $("message").className = error ? "error" : "";
}
function makeButton(label,kind,handler) {
  const button=document.createElement("button");
  button.type="button"; button.className="action "+kind; button.textContent=label;
  button.addEventListener("click",handler); return button;
}
function statusLabel(status) {
  return ({
    PROPOSED:"À espera da tua decisão",CONFIRMED:"Autorizada",REJECTED:"Rejeitada",
    APPLYING:"A aplicar na cópia",APPLIED:"Cópia preparada · testes por fazer",
    TESTING:"Testes em execução",TEST_PASSED:"Testes passaram",TEST_FAILED:"Testes falharam",
    TEST_UNAVAILABLE:"Testes indisponíveis",ROLLED_BACK:"Alteração revertida",
    APPLY_RECOVERY_REQUIRED:"Aplicação requer verificação",TEST_RECOVERY_REQUIRED:"Testes requerem verificação"
  })[status] || status || "Estado não disponível";
}
function statusClass(status) {
  if (["TEST_PASSED","ROLLED_BACK","REJECTED"].includes(status)) return status==="REJECTED"?"bad":"done";
  if (["TEST_FAILED","TEST_UNAVAILABLE","APPLY_RECOVERY_REQUIRED","TEST_RECOVERY_REQUIRED"].includes(status)) return "bad";
  if (["PROPOSED","CONFIRMED","APPLYING","TESTING","APPLIED"].includes(status)) return "pending";
  return "";
}
async function loadList(keepSelection=true) {
  const data=await api("/operator/patch-proposals?limit=50");
  const list=$("proposal-list"); list.replaceChildren();
  if (!data.proposals.length) {
    const p=document.createElement("p");p.className="meta";p.textContent="Ainda não existem propostas guardadas.";list.append(p);return;
  }
  for (const item of data.proposals) {
    const button=document.createElement("button");button.type="button";button.className="proposal"+(item.proposal_id===selectedId?" selected":"");
    const title=document.createElement("strong");title.textContent=item.objective;
    const sub=document.createElement("small");sub.textContent=item.files.join(", ") || "Sem ficheiros indicados";
    const badge=document.createElement("span");badge.className="status "+statusClass(item.execution_status || item.status);badge.textContent=statusLabel(item.execution_status || item.status);
    button.append(title,sub,badge);button.addEventListener("click",()=>showProposal(item.proposal_id));list.append(button);
  }
  if (keepSelection && selectedId) await showProposal(selectedId);
}
function showTestResult(execution) {
  const root=$("test-output");root.replaceChildren();
  if (!execution) return;
  const status=execution.status;
  const heading=document.createElement("h3");heading.textContent="Resultado dos testes";root.append(heading);
  const state=document.createElement("p");state.className="status "+statusClass(status);state.textContent=statusLabel(status);root.append(state);
  const result=execution.test_result;
  if (result) {
    const summary=document.createElement("p");summary.className="meta";
    summary.textContent="Código de saída: "+(result.exit_code===null?"não disponível":result.exit_code)+" · Isolamento de rede: "+(result.network_isolation || "não comprovado");
    root.append(summary);
    if (result.stdout) {const out=document.createElement("pre");out.textContent="Saída dos testes\n"+result.stdout;root.append(out);}
    if (result.stderr) {const err=document.createElement("pre");err.textContent="Erros\n"+result.stderr;root.append(err);}
    if (result.error_code) {const error=document.createElement("p");error.className="meta";error.textContent="Motivo técnico: "+result.error_code;root.append(error);}
  } else if (status==="APPLIED") {
    const pending=document.createElement("p");pending.className="meta";pending.textContent="A cópia está preparada. Os testes ainda não foram executados.";root.append(pending);
  }
}
async function showProposal(id) {
  selectedId=id; message("A carregar proposta…"); $("empty").hidden=true; $("detail").hidden=false;
  try {
    selected=await api("/operator/patch-proposals/"+encodeURIComponent(id));
    const p=selected.proposal;
    $("title").textContent=p.objective || "Proposta de alteração";
    $("meta").textContent="Projeto: "+selected.proposal.project_id+" · Criada: "+selected.audit?.[0]?.occurred_at_utc+" · ID: "+id;
    $("objective").textContent=p.objective || "Sem descrição.";
    const files=$("files");files.replaceChildren();
    for(const name of Object.keys(p.source_sha256 || {})){const tag=document.createElement("span");tag.className="file";tag.textContent=name;files.append(tag);}
    $("diff").textContent=p.diff || "Não existe diff legível. Não autorizes esta proposta.";
    const actions=$("decision");actions.replaceChildren();
    const execution=selected.execution;
    if (selected.status==="PROPOSED") {
      actions.append(
        makeButton("SIM — autorizar e aplicar na cópia isolada","yes",approveAndApply),
        makeButton("NÃO — rejeitar esta proposta","no",rejectProposal)
      );
    } else if (selected.status==="CONFIRMED" && !execution) {
      actions.append(makeButton("Aplicar na cópia isolada","yes",applyConfirmed));
    }
    if (execution && ["APPLIED","TEST_UNAVAILABLE"].includes(execution.status) && selected.available_test_paths?.length) {
      actions.append(makeButton("Executar testes agora","run",runTests));
    }
    actions.append(makeButton("Atualizar estado","refresh",()=>showProposal(id)));
    showTestResult(execution);
    message("Confere a descrição e o diff antes de tomares uma decisão.");
    await loadList(false);
  } catch(error) { message(error.message,true); }
}
async function approveAndApply() {
  if (!selected) return;
  if (!window.confirm("Confirmas que leste a alteração e autorizas a aplicação APENAS numa cópia isolada? O original não será alterado.")) return;
  try {
    message("A registar a tua autorização…");
    await api("/operator/patch-proposals/"+encodeURIComponent(selectedId)+"/confirm",{
      method:"POST",body:JSON.stringify({
        proposal_sha256:selected.proposal_sha256,
        base_sha256:selected.base_sha256,
        context_sha256:selected.context_sha256
      })
    });
    message("Autorização registada. A preparar a cópia isolada…");
    await applyConfirmed();
  } catch(error) { message(error.message,true); await showProposal(selectedId); }
}
async function applyConfirmed() {
  try {
    message("A aplicar apenas na cópia isolada…");
    await api("/operator/patch-proposals/"+encodeURIComponent(selectedId)+"/apply",{method:"POST"});
    await showProposal(selectedId);
    message("Cópia isolada preparada. O projeto original não foi alterado. Decide agora se queres executar os testes.");
  } catch(error) { message(error.message,true); await showProposal(selectedId); }
}
async function rejectProposal() {
  if (!selected || !window.confirm("Rejeitar esta proposta? Não será aplicada.")) return;
  try {
    await api("/operator/patch-proposals/"+encodeURIComponent(selectedId)+"/reject",{method:"POST"});
    await showProposal(selectedId);message("Proposta rejeitada e decisão guardada. Nada foi aplicado.");
  } catch(error) { message(error.message,true); }
}
async function runTests() {
  if (!selected) return;
  const paths=selected.available_test_paths || [];
  if (!paths.length) {message("Não há testes permitidos configurados para esta proposta.",true);return;}
  if (!window.confirm("Executar os testes permitidos na cópia isolada? O código original não será alterado.")) return;
  try {
    message("A executar testes na cópia isolada…");
    await api("/operator/patch-proposals/"+encodeURIComponent(selectedId)+"/tests",{
      method:"POST",body:JSON.stringify({test_paths:paths})
    });
    await showProposal(selectedId);
    message("Execução terminada. Consulta o resultado apresentado abaixo.");
  } catch(error) { message(error.message,true); await showProposal(selectedId); }
}
async function start() {
  const button=$("connect-button");
  button.disabled=true; button.textContent="A ligar…";
  $("connect-message").textContent="A criar uma sessão local de curta duração…";
  try {
    if (!token) await createSession();
    await loadList(false);
    $("connect-panel").hidden=true;
    $("workspace").hidden=false;
  } catch(error) {
    $("connect-message").textContent=error.message;
    button.disabled=false; button.textContent="Tentar novamente";
  }
}
$("connect-button").addEventListener("click",start);
})();
</script>
</body>
</html>"""


@router.get("/operator/review", response_class=HTMLResponse, include_in_schema=False)
def operator_review_page(request: Request) -> HTMLResponse:
    client = request.client
    host = client.host.strip("[]").casefold() if client else ""
    if host not in {"localhost", "127.0.0.1", "::1"}:
        raise HTTPException(status_code=403, detail="Esta página só está disponível neste computador.")
    return HTMLResponse(
        _PAGE,
        headers={
            "Cache-Control": "no-store",
            "Pragma": "no-cache",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
        },
    )
