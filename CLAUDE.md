## Fluxo de publicação (obrigatório)

O site está publicado no Railway (https://jdrel.up.railway.app), com deploy automático a partir da branch main do GitHub (fncntrl/JDREL-HUB).

Sempre que terminar uma melhoria ou correção pedida, sem eu precisar pedir, faça nesta ordem:

1. Rode os testes (pytest). Se algum falhar, corrija. Se não conseguir corrigir, PARE e me explique. Nunca publique com teste falhando.
2. Confira se nenhum segredo vai junto: nunca faça commit de .env, banco de dados (data/, *.db) ou storage/.
3. Faça commit com uma mensagem clara em português descrevendo o que mudou.
4. Envie a branch para o GitHub (git push).
5. Abra um pull request para a main (gh pr create) com um resumo simples das mudanças.
6. Faça o merge do pull request (gh pr merge --merge --delete-branch=false).
7. Atualize a main local (git checkout main && git pull) e crie uma branch nova para as próximas melhorias.
8. Aguarde o deploy do Railway e confirme que o site está no ar: https://jdrel.up.railway.app/api/health deve responder "ok": true. Se o deploy falhar, veja os logs (railway logs), corrija e repita o fluxo.
9. No final, me diga em 2 ou 3 linhas o que foi publicado.

Regras:
- Nunca use "railway up". Publique sempre pelo GitHub, para o GitHub e o site ficarem iguais.
- Se a mudança envolver apagar dados, mudar o banco, variáveis de ambiente do Railway ou o login com Google, me explique e peça confirmação ANTES de publicar.
- Se eu disser "não publica" ou "só testa", não faça o fluxo.
