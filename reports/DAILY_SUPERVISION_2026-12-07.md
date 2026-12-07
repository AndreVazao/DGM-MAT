# DGM-MAT — Supervisão diária — 2026-12-07

**Data/hora:** 2026-12-07 02:39 UTC  
**Estado:** VERIFICAÇÃO INCOMPLETA — GitHub e CI verificados; PC, missão funcional, providers e ingestão multi-IA não verificáveis.

## 1. Estado geral

O repositório `AndreVazao/DGM-MAT` está ativo, público e mantém `main` como default branch. O HEAD observado de `main` é `db7727d40dca5b48bc9a360826cbea32021b29d2`. A única PR aberta encontrada é #407, ainda Draft e não merged, dedicada ao arranque e verificação do runtime completo após atualização Windows.

A pesquisa de branches devolveu quatro refs: `main`, `feat/post-update-runtime-start-2026-12-02`, `reports/daily-supervision-2026-12-03` e `reports/daily-supervision-2026-12-04`. Não foram apagadas nem reescritas branches.

## 2. Comportamento local

Desktop Commander confirmou `PC-Vazao-Anjos` **Offline**, última presença há aproximadamente **485 horas**, versão DC 0.2.52. Não foi possível consultar processos, working tree, API `127.0.0.1:8181`, autenticação, fila, missões, scheduler, auto-help, repository intelligence, controlos SAFE/approval ou auditoria.

Não foi criada missão read-only: sem visibilidade da fila e das missões ativas, a criação poderia interferir com trabalho não observado.

**Resultado:** comportamento local não verificado; nenhuma atualização local confirmada.

## 3. Missão funcional

Não executada. Sem `mission_id`, timestamps, progresso, resultado ou estado terminal. Os workflows CI não são uma missão funcional do DGM-MAT.

## 4. GitHub, branches, PRs e checks

- Default branch: `main`.
- HEAD de main: `db7727d40dca5b48bc9a360826cbea32021b29d2`.
- PR #407: aberta, Draft, não merged, base `main`, head `c7552af7b5bb17f61063af0dda8934869e038349`; 15 commits ahead / 0 behind segundo o registo atual da PR.
- Focused PR Validation run [47640271389](https://github.com/AndreVazao/DGM-MAT/actions/runs/47640271389): **SUCCESS** no HEAD exato. Jobs de regressões afetadas e Windows installer digest gate concluídos com sucesso.
- Windows Executable Build run [47640271337](https://github.com/AndreVazao/DGM-MAT/actions/runs/47640271337): **SUCCESS** no mesmo HEAD. Build 3.12, deep executable check, assertions finais e upload concluídos com sucesso.
- O commit adicional `c7552af7b5bb17f61063af0dda8934869e038349` acrescenta regressão para garantir que a falha no arranque emite erro sem lançar exceção antes do `exit 3`.
- PR #407 continua Draft; esta verificação não encontrou prova de revisão independente pós-fix. Não foi feito merge.
- Issue #402 permanece aberta e documenta que a proteção efetiva de `main` não foi confirmada; a integração não tem acesso ao endpoint detalhado de proteção.

Ligações:
- [PR #407](https://github.com/AndreVazao/DGM-MAT/pull/407)
- [Focused PR Validation #1077](https://github.com/AndreVazao/DGM-MAT/actions/runs/47640271389)
- [Windows Build #728](https://github.com/AndreVazao/DGM-MAT/actions/runs/47640271337)
- [HEAD da PR](https://github.com/AndreVazao/DGM-MAT/commit/c7552af7b5bb17f61063af0dda8934869e038349)
- [Issue #402 — proteção de main](https://github.com/AndreVazao/DGM-MAT/issues/402)

## 5. Alterações/correções

Nenhuma alteração de código nesta execução. A PR #407 continua a ser a linha funcional correta; não foi duplicada. A alteração de teste mais recente foi inspecionada no diff do commit e ambos os workflows foram confirmados no mesmo HEAD.

Não foi identificado defeito adicional claro e de baixo risco que justificasse uma nova PR sem execução local/Windows.

Este relatório foi guardado numa branch documental isolada, sem abrir uma segunda PR nem misturar o relatório com a PR funcional #407.

## 6. Sincronização e self-update

Artefacto da Build #728 confirmado pela API do GitHub:
- Nome: `DGM-MAT-Windows-3.12-a1a01d7`
- ID: `15983837848`
- Tamanho: 115,523,981 bytes
- SHA-256 reportado pelo GitHub: `6000a91817b64175c47ea4303c31e3a0d0a76a2d06b464f1410aaa119dbcfb3b`
- Criado em 2026-12-06 10:51:27 UTC; expira em 2027-03-06 10:46:55 UTC.

O artefacto não foi descarregado nem verificado independentemente neste ambiente. O digest é metadado GitHub, não uma verificação local. Não foram executados backup, rollback, instalação ou readiness no Windows.

## 7. Conversas e memória multi-IA

Nenhuma conversa foi recuperada nesta execução. Não houve acesso a browser autenticado, exportações ou Vault local. Cobertura ChatGPT, Grok, Gemini, Claude e outras plataformas: **não medida**. Não foram confundidos registos de navegação, DOM parcial e transcrições integrais.

## 8. Providers e agentes

Nenhum teste real de Codex, Claude Code/FCC, agentes de pesquisa ou providers DGM-HUB foi executado. A documentação do repositório descreve auto-help free-only por Kilo e LLM7, condicionado por `DGM_AUTONOMY_HELP_ENABLED`; indica também que ChatGPT, Grok e Gemini não estão registados como adapters DGM-HUB. Isto confirma documentação/capacidade prevista, não disponibilidade runtime nem resposta recebida.

## 9. DGM-HUB

A documentação consultada descreve consulta durável, deduplicação, respostas externas não confiáveis e revisão interna. A ligação DGM-MAT ↔ DGM-HUB, estado do worker, fluxo real de mensagens e modo Observer/Respond não foram testados. Nenhum modo foi alterado.

## 10. Segurança e governação

A issue #402 continua a registar a necessidade de confirmar proteção de `main`. Não foram alteradas regras, permissões, secrets, bypasses, modos SAFE/approval ou controlos de mutação. A ausência de confirmação de proteção continua a ser um risco de governação; não foi alterada automaticamente.

## 11. Limitações e próximos passos

1. Quando PC-Vazao-Anjos voltar online, inspecionar primeiro working tree, processos e controlos; depois validar API autenticada, fila e scheduler.
2. Só depois de confirmar ausência de trabalho incompatível, executar uma missão read-only e guardar ID, timestamps, progresso, evidências e estado terminal.
3. No Windows real, validar digest independente, backup, aplicação autorizada, arranque full, sessão autenticada, worker e rollback.
4. Testar providers e DGM-HUB com pedidos mínimos não destrutivos, registando modelo/provider, latência, resposta e evidência.
5. Retomar importação autorizada e medir cobertura por plataforma, distinguindo inventário, captura parcial e transcrição integral.
6. Confirmar proteção efetiva de `main` através de Settings/API com permissões adequadas; não alterar regras nesta ronda.
7. Manter #407 Draft até revisão independente e aceitação Windows real.

**Conclusão:** os dois workflows da PR #407 passaram no HEAD atual e existe artefacto Windows associado. Isto valida CI/build, não instalação nem operação real. A missão funcional, runtime local, recuperação multi-IA, providers e DGM-HUB permanecem não verificados devido ao PC offline.


---

## Aditamento — continuação de engenharia, 2026-12-07

Após a publicação deste relatório, foi concluída uma revisão CodeRabbit da PR #407 sobre o HEAD anterior `c7552af7b5bb17f61063af0dda8934869e038349`. A revisão registou quatro findings, dois Major e dois Minor. Os quatro foram confirmados diretamente no código e corrigidos na mesma PR:

1. **Major — probe Python/psutil:** em Windows PowerShell 5.1, stderr do comando nativo podia ser promovido a erro terminante sob `$ErrorActionPreference = Stop`, impedindo a tentativa de candidatos Python seguintes. A preferência agora é temporariamente `Continue`, restaurada em `finally`, e a seleção usa o exit code capturado.
2. **Major — manifesto e rollback:** o manifesto agora é persistido antes do probe/arranque do service manager. Exceções de arranque são capturadas e o resultado é registado; a cópia de segurança e o manifesto inicial ficam disponíveis para rollback.
3. **Minor — código de saída 3:** o instalador interno devolve o código 3 como resultado; o wrapper captura-o e termina explicitamente com código 3, permitindo ao BAT apresentar as instruções de recuperação.
4. **Minor — atalho do cockpit:** a mensagem de sucesso inclui uma alternativa de execução direta do cockpit com `--cockpit-only` caso o atalho não exista.

Commits publicados na branch funcional:
- `77e39224f1646a1cdd96d7f3657705bcefb72391`
- `d9a42a6e76019b049bfc1bbb32aed6b136eaf22d`
- `8631e34141d2669edf5f71cca2fbe9b96d5ec08a`
- `182c7451feb3e5f5a62ea4fc73cca2b6f480f5b7`

No HEAD `182c7451feb3e5f5a62ea4fc73cca2b6f480f5b7`, a PR #407 continua aberta em Draft, com 19 commits ahead e zero behind relativamente à main `db7727d40dca5b48bc9a360826cbea32021b29d2`. Os workflows Focused PR Validation #1078 e Windows Executable Build #729 foram iniciados; a validação focada já executou com sucesso os testes selecionados e o digest gate, mas os workflows ainda estavam em execução na última consulta. Não declarar CI 2/2 até ambos terminarem.

A revisão CodeRabbit refere-se ao HEAD anterior; ainda não existe uma revisão independente pós-correção. Não houve merge, instalação local, alteração à main, execução de missão ou validação operacional no PC. O PC permanece fora de alcance nesta execução.

A pesquisa de branches devolveu agora cinco refs visíveis: `main`, a branch funcional #407 e os relatórios de 3, 4 e 7 de dezembro. Isto atualiza o número de quatro refs indicado na observação anterior; não explica a discrepância histórica de 69 refs e não justifica qualquer eliminação/recriação. Issue #406 continua aberta para reconciliação com evidência histórica.

**Estado:** correções de revisão publicadas; CI do novo HEAD em execução; revisão independente pós-fix, instalação Windows, runtime, missão read-only, providers, Vault e DGM-HUB continuam pendentes.


## Aditamento 2 — validação após as correções, 2026-12-07 11:10 UTC

A documentação operacional foi alinhada com a nova sequência: manifesto de recuperação antes do probe/arranque, continuação da procura de Python quando falta psutil, captura de exceções e encaminhamento explícito do código 3. Foi acrescentado teste de contrato documental.

HEAD atual da PR #407: d589c6678d2be203f76fa7ac2cee419768ea7001 (21 commits ahead, 0 behind da main db7727d40dca5b48bc9a360826cbea32021b29d2; 6 ficheiros alterados). A CI foi novamente iniciada neste SHA:
- Focused PR Validation #1079: os dois jobs (regressões afetadas e digest gate) terminaram com sucesso na última consulta.
- Windows Executable Build #730: ainda em execução, na fase de instalação de dependências.
- Não existe ainda artefacto novo confirmado para este HEAD.

A revisão CodeRabbit existente continua a ser do HEAD anterior e não foi reexecutada após as correções. Os quatro findings foram tratados no código e os testes focados passaram; a revisão independente pós-fix permanece pendente.

A pesquisa de refs devolveu cinco branches visíveis, incluindo o relatório de 7/12. main continua em db7727d40dca5b48bc9a360826cbea32021b29d2. PR #407 permanece aberta em Draft, sem merge. PC offline; nenhuma instalação, missão, API local, Vault, provider ou DGM-HUB foi testado.
