# Atualização do DGM-MAT no Windows — V1

## Método recomendado

Não apagues manualmente o executável instalado nem desinstales a aplicação antes de existir um pacote verificado. O atualizador suportado faz uma substituição controlada no local e preserva os dados existentes. É mais seguro do que remover primeiro a instalação atual.

O artefacto Windows inclui:
- `DGM-MAT.exe` e o respetivo ficheiro SHA-256;
- `scripts/install_windows_update.ps1`, o motor de atualização governado;
- `scripts/install_dgm_mat_update.ps1`, o wrapper de validação e elevação;
- `Install-DGM-MAT-Update.bat`, o lançador de duplo clique;
- `scripts/rollback_windows_update.ps1`;
- a extensão do browser e o respetivo instalador.

## Procedimento

1. Descarrega o ZIP e o artefacto separado `.zip.sha256` da execução bem-sucedida de **Windows Executable Build** no GitHub Actions.
2. Verifica o SHA-256 do ZIP com o checksum separado, antes de extrair ou executar qualquer ficheiro.
3. Extrai o ZIP para uma pasta normal com permissões de escrita. Não o extraías por cima da pasta de instalação do DGM-MAT.
4. Fecha a janela do cockpit DGM-MAT Chat. Não apagues nem alteres a instalação ou os dados locais.
5. Faz duplo clique em `Install-DGM-MAT-Update.bat`. Aprova o pedido UAC do Windows apenas depois de confirmares o checksum do ZIP.
6. O atualizador valida o hash do executável, confirma que o processo que escuta na porta 8181 pertence ao executável DGM-MAT esperado, pede o encerramento normal e aguarda. Não força o encerramento de processos preexistentes ou não relacionados. Se o arranque da nova versão falhar após timeout, o service manager pode terminar apenas o processo-filho que ele próprio iniciou, como limpeza da tentativa falhada.
7. O atualizador guarda cópias do executável anterior, do launcher de serviço, das pastas de runtime/recuperação/relatórios e do Vault local completo em `update-backups`. Não elimina backups antigos nem dados do utilizador.
8. Substitui apenas os ficheiros geridos do runtime. Antes de tentar iniciar o runtime, grava `INSTALL-MANIFEST.json` com hashes, localizações das cópias e um estado inicial de arranque pendente. Credenciais, worktrees e memória persistente ficam intocadas.
9. Procura candidatos Python com `psutil`. Um candidato sem esse módulo é rejeitado e a procura continua; a preferência de erros do PowerShell é restaurada após cada probe. Depois executa `backend_service.py start --mode full`. Exceções de arranque são capturadas e o resultado final é atualizado no manifesto. O service manager só devolve sucesso quando a API, a sessão autenticada, o estado `running` e o worker da fila persistente estão prontos. O cockpit continua a ser um cliente separado e pode ser aberto pelo atalho após essa validação.
10. Se o código de saída for `3`, a nova versão já foi instalada e o backup foi preservado, mas o runtime não passou a validação. O wrapper encaminha explicitamente esse código para o BAT. Não apagues o backup nem declares a atualização concluída; consulta `logs/backend-service.log` e o `INSTALL-MANIFEST.json`.

Se um pré-requisito ou checksum falhar, a atualização é abortada antes da substituição do executável. Se o processo não pertencer ao DGM-MAT esperado ou não encerrar normalmente, o atualizador recusa-se a pará-lo.

## Reversão

Usa `scripts/rollback_windows_update.ps1` incluído no pacote, indicando a pasta exata de backup criada pelo instalador. A reversão valida os hashes do manifesto e prepara os ficheiros anteriores antes de substituir qualquer um. Não apagues o backup até a nova instalação passar a aceitação local.

## Limites importantes

- A substituição é deliberadamente limitada aos ficheiros geridos (executável e launcher); não apaga o perfil de dados, Vault, credenciais, worktrees ou memória persistente. Uma desinstalação destrutiva desses dados não faz parte do procedimento seguro.
- A atualização só é considerada operacional quando o service manager confirma API, runtime autenticado e worker da fila. Um executável copiado para o disco não é prova de arranque.
- Nunca executes um ZIP não verificado ou cujo checksum independente não corresponda.
- Nunca copies o Vault privado, credenciais, perfis do browser ou arquivos locais para o GitHub.
- Um build Windows bem-sucedido na CI não prova que a aplicação funciona no PC. É obrigatório fazer os testes locais depois da atualização.
