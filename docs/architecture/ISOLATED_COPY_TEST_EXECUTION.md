# Execução pytest em cópia isolada — contrato de segurança

## Âmbito

IsolatedCopyTestRunner é o único caminho novo de execução para uma cópia criada e confirmada como APPLIED por TransactionalIsolatedPatchApplier. Não executa numa Git worktree nem no checkout original.

## Comando fechado

- O chamador fornece apenas caminhos de ficheiros de teste; nunca comando, shell, executável, opção pytest, plugin ou ambiente.
- Cada caminho tem de ser canónico, começar em tests/, terminar em .py e constar do mapa final_sha256 do manifesto APPLIED.
- Antes de executar, o runner exige o proposal_sha256 e o mapa after_sha256 provenientes do PatchApplyResult ainda em memória. O manifesto tem de coincidir exatamente com esses valores e com o source_root/destination fornecidos pelo resultado de aplicação em memória; a identidade inode/device do diretório de cópia é confirmada e ficheiros com hardlinks são recusados. Não basta confiar num manifesto editável em disco.
- Confirma ainda a localização da cópia, a separação face ao original, o conjunto exato de ficheiros e todos os hashes.
- O argv pytest é construído internamente, sem shell. Usa configuração vazia, cache desativada e PYTEST_DISABLE_PLUGIN_AUTOLOAD=1.
- O ambiente herdado é limpo. Só são definidos PATH, HOME/TMP temporários e variáveis Python/pytest de segurança. Credenciais, proxies, PYTHONPATH, PYTEST_ADDOPTS e variáveis de plugins externos não são herdados.
- O filesystem do host é montado read-only; HOME, ROOT, RUN, caminhos comuns de credenciais e o checkout original são mascarados; apenas a cópia aplicada é montada read-write e /tmp é temporário.

## Isolamento imposto pelo SO

No Linux, a execução exige bubblewrap executável, regular, pertencente a root e não gravável por grupo/outros, com namespaces de rede, PID e mount. Um bootstrap confiável confirma que o inode do namespace de rede difere do host, que não existem interfaces além de loopback e que não existe rota default externa. Só depois aplica limites CPU, tamanho de ficheiros, descritores, processos e core dumps e faz exec do pytest fixo. O namespace PID, die-with-parent e terminação do grupo limitam descendentes.

Se bubblewrap não existir, a criação de namespaces for recusada ou qualquer prova falhar, nenhum teste do projeto é iniciado. Se os limites de recursos não puderem ser aplicados, o bootstrap também recusa o arranque com runner_error/resource_limits_unavailable. O resultado é network_isolation_unavailable.

Windows e outros sistemas operativos recusam execução com network_isolation_unavailable. Não foi instalada nem alegada uma política Windows Filtering Platform/AppContainer. Um backend Windows equivalente terá de ser implementado e validado de forma independente antes de permitir execução.

## Evidência

test-run-result.json é gravado junto do manifesto do applier e liga:
- SHA-256 da proposta, comparado com o valor fornecido pelo resultado de aplicação em memória;
- SHA-256 canónico da cópia antes da execução e depois da execução, calculado a partir do mapa after_sha256 confiável;
- paths exatos de teste;
- exit code / timeout;
- stdout e stderr limitados e com redação de padrões de segredo;
- indicador de truncagem, duração e resultado da prova de isolamento.

O runner não aplica patches, não escreve no checkout original e não faz Git commit, push ou merge. A antiga execução em Git worktree foi desativada em WorktreeRuntime.execute_in_worktree e IsolatedRuntime.run_safe; o adaptador só aceita agora a nova operação run_applied_copy_tests com digests confiáveis do resultado de aplicação. O SELF-001 do SelfRepairEngine também fica bloqueado até receber contexto de uma cópia aplicada verificada.

## Validação

Os testes em tests/execution_fabric/test_isolated_copy_test_runner.py foram escritos, mas não executados nesta tarefa. Nenhum teste do projeto DGM-MAT foi executado nesta tarefa. A Muse deve validar pass/fail/timeout, saída limitada, processo descendente, tentativas socket/DNS e recusas por path escape na cópia isolada.
