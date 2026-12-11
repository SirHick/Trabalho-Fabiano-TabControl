# TabControl — rastreamento de tablets do CentroWEG

## Como executar (SQLite, padrão)
1. Python 3.10 ou superior (sem dependências extras).
2. Na pasta do projeto: `python Servidor.py` e acesse `http://localhost:8000`.
3. Na primeira execução é criado o administrador `admin@tabcontrol.local`; a senha aparece **uma única vez** no terminal.
   Para redefinir: `python auth.py senha admin@tabcontrol.local`.

## Como usar um banco na Aiven (PostgreSQL)
O sistema usa **PostgreSQL** (Aiven) ou, sem configuração, o arquivo local SQLite. O MySQL não é mais suportado no sistema (o plano gratuito da Aiven para MySQL termina em 21/12/2026).
1. No console da Aiven, crie um serviço **PostgreSQL** (plano Free). Em *Overview*, copie o **Service URI** e baixe o **CA certificate** (`ca.pem`).
2. Em *Allowed IP addresses*, libere o IP da máquina que roda o servidor.
3. Instale o driver: `pip install "psycopg[binary]"`.
4. Crie o arquivo **`.env`** na pasta do projeto (copie o `.env.exemplo`) e preencha, uma vez por computador:
   ```
   DATABASE_URL=postgres://avnadmin:SENHA@HOST:PORTA/defaultdb?sslmode=require
   DB_CA=ca.pem
   ```
   Coloque o `ca.pem` na mesma pasta (ou use o caminho completo). O servidor lê o `.env` sozinho, então basta rodar `python Servidor.py` ou dar duplo clique em `iniciar.bat`. O `.env` e o `ca.pem` **não vão no zip**: ao extrair uma versão nova por cima, eles continuam lá.
   Variáveis de ambiente definidas no sistema têm prioridade sobre o `.env`.
   As tabelas são criadas sozinhas. Ao iniciar, o terminal mostra `Banco de dados: PostgreSQL` (ou SQLite). Sem `DATABASE_URL`, o sistema usa o `tabcontrol.db`.
   Se a senha tiver caracteres especiais (`@`, `/`, `#`), codifique-os na URL (ex.: `@` vira `%40`).
5. **Levar os dados atuais** (opcional), com `DATABASE_URL` apontando para o **novo** banco:
   - do arquivo local: `python migrar_para_banco.py tabcontrol.db`
   - do MySQL antigo da Aiven (antes de 21/12/2026): `python migrar_para_banco.py "mysql://avnadmin:SENHA@HOST:PORTA/defaultdb"` (use `MYSQL_CA=ca.pem` do MySQL antigo, se necessário).
   Copia tablets, professores, reservas, histórico, usuários e senhas, preservando os ids. Pode rodar de novo sem duplicar: só preenche tabelas vazias.

## E-mail pelo Gmail (redefinição de senha e alertas)
O sistema envia e-mails de verdade por uma conta Gmail. Sem configurar, os e-mails ficam **simulados** (aparecem só no console do `Servidor.py`).
1. Na conta Google que enviará os e-mails, ative a **Verificação em duas etapas**.
2. Acesse https://myaccount.google.com/apppasswords e crie uma **Senha de app** (16 letras). Não use a senha normal do Gmail.
3. No arquivo `.env` (copie de `.env.exemplo`), preencha `GMAIL_USUARIO` e `GMAIL_SENHA_APP`. Reinicie o servidor: o console mostra "E-mail: Gmail/SMTP (…)".
4. Em **Cadastros > E-mail (Gmail)** o administrador vê o estado da conexão e envia um e-mail de teste.
5. Defina `APP_URL` com o endereço pelo qual as pessoas acessam o sistema (por exemplo, o link do zrok). Ele vai no link do e-mail de redefinição de senha.

A rede da escola precisa liberar a saída para `smtp.gmail.com` na porta 587.

## Redefinição de senha ("Esqueci minha senha")
Na tela de login, **Esqueci minha senha** pede o e-mail da conta e envia um link que vale por 30 minutos e só funciona uma vez. A resposta é a mesma exista o e-mail ou não (ninguém descobre quem tem conta), e há limite de 3 pedidos por hora por e-mail. Ao redefinir, todas as sessões abertas dessa conta são encerradas. Quem já está logado continua podendo trocar a senha em Meu perfil.

## Alertas de reserva
Uma rotina em segundo plano confere as reservas a cada minuto:
- **Reserva não retirada:** a reserva começou há mais de 30 minutos e o tablet não foi retirado. Ao terminar o horário sem retirada, a reserva passa a "expirada" e libera o tablet.
- **Devolução atrasada:** o tablet foi retirado numa reserva e não voltou 15 minutos após o fim.

Cada alerta aparece na aba **Alertas** (com contador no menu e aviso no Armário) e é enviado por e-mail uma única vez ao professor e à coordenação. Professores veem só os próprios alertas; Orientação e Administração veem todos. Os alertas se resolvem sozinhos quando a situação acaba (retirada, cancelamento ou devolução) e também podem ser dispensados. A coordenação recebe em `EMAIL_ALERTAS` (separe por vírgula); se vazio, vão as contas de Administração e Orientação com e-mail real. Os prazos mudam com `ATRASO_RETIRADA_MIN` e `ATRASO_DEVOLUCAO_MIN`.

## Tipos de acesso
Há três perfis. Quem já tinha conta antes continua **administrador**.

| Perfil | Abas | O que pode |
|---|---|---|
| **Administrador** | Armário, Reservas, Histórico, Acessos, Observações, Cadastros | Tudo: cadastros, contas de acesso, **atualizar a leitura do tablet** e **escolher quem está retirando** |
| **Orientação** | Armário, Reservas, Histórico, Acessos, Observações | Consulta histórico e acessos (sem tags RFID nem crachás); retira, devolve e reserva **apenas em seu próprio nome** |
| **Professor** | Armário, Reservas, Observações | Retira, devolve e reserva **apenas em seu próprio nome**; edita o próprio perfil |

- **Somente o administrador** atualiza a leitura do tablet (bateria e situação) ou troca quem está retirando; para Orientação e Professor essas opções nem aparecem no detalhe do tablet. Também não veem tags RFID no Armário.
- Orientação e Professor cancelam só as suas reservas e não acessam cadastros, contas nem o histórico de bateria.
- No perfil, qualquer pessoa pode mudar apelido, foto, avatar, cor, tema, animações e senha. **Nome e setor** só a administração altera.
- A conta é ligada ao cadastro de professor pelo **mesmo e-mail**. Sem esse cadastro, a pessoa entra, mas não retira, devolve nem reserva.
- Em **Cadastros > Contas de acesso** o administrador cria contas, escolhe o perfil (Professor, Orientação ou Administrador), redefine senhas e exclui contas (nunca a própria nem o único administrador).
- Pela linha de comando: `python auth.py criar email@escola.com "Nome" orientacao` (ou `professor`, `admin`), `python auth.py papel email orientacao`, `python auth.py listar`.
- As regras valem no servidor: esconder abas ou botões na tela não é a proteção; o servidor recusa (403) qualquer pedido fora do perfil.

## Novidades
- **Reservas em lote:** na aba Reservas, marque quantos tablets quiser (ou "Selecionar todos") e reserve todos de uma vez para o mesmo professor. Não há limite de quantidade. A operação é "tudo ou nada": se algum tablet estiver em manutenção ou já reservado no horário, nenhum é reservado e a mensagem informa quais.
- **Foto de perfil:** em Meu perfil > Foto de perfil, envie PNG, JPG, WEBP ou GIF de até 2 MB. O formato é conferido pelo conteúdo do arquivo (SVG não é aceito). A foto fica no banco (tabela `fotos_usuario`), então também vai para o MySQL e é incluída por `migrar_para_mysql.py`. Ao escolher um dos avatares de pixels ou clicar em "Remover foto", a foto é apagada ao salvar.

- **Calendário de reservas:** na aba Reservas, o calendário mostra, para cada dia dentro do prazo de 7 dias, quantos tablets estão livres o dia todo (verde: há livres; amarelo: poucos; vermelho: nenhum). Clicar em um dia preenche as datas do formulário e mostra quem reservou o quê naquele dia; na lista de tablets, os que já têm reserva no dia aparecem marcados. Tablets em manutenção não entram na conta; no dia de hoje, tablets com bateria abaixo do mínimo também não (e o servidor recusa a reserva para hoje), porque não há tempo de recarregar. Para dias futuros a bateria não é considerada.
- **Correções:** removido o botão "Carregar dados de exemplo". A criação de contas e os cadastros agora dizem exatamente o que já existe (e-mail ou tag); no PostgreSQL os contadores de id são alinhados na inicialização, o que evitava falsos avisos de "e-mail já existe" após importar dados.

## Arquivos
- `Servidor.py`: servidor HTTP, rotas e API.
- `banco.py`: conexão SQLite ou PostgreSQL (com reaproveitamento de conexões, que reduz a demora), leitura do `.env` e as tabelas.
- `.env.exemplo` e `iniciar.bat`: modelo de configuração e atalho para iniciar no Windows.
- `emailer.py`: envio de e-mails (Gmail/SMTP) e modelo HTML.
- `auth.py`: usuários, papéis, senhas (PBKDF2), sessões, limite de tentativas e redefinição de senha por e-mail.
- `tabcontrol.py`: regras do armário.
- `migrar_para_banco.py`: cópia do SQLite (ou de um MySQL antigo, só para migrar; exige `pip install pymysql` na hora) para o PostgreSQL.
- `login.html` e `index.html`: telas (logos embutidas). `static/`: logos em PNG (opcional).
- `frontend.py`: front-end original em Streamlit.

## Reserva por quantidade
- O professor informa **quantos tablets** precisa, para o período desejado (não escolhe tablets específicos).
- O sistema reserva a quantidade pedida e valida a disponibilidade no período; para reservas **de hoje**, tablets com bateria abaixo do mínimo não contam como livres.
- Na **retirada**, o professor pode pegar **qualquer tablet disponível** (com bateria suficiente); a reserva pendente é consumida automaticamente.
- Alertas de "reserva não retirada" e "devolução pendente" são **agrupados** por reserva (um alerta/e-mail por pedido, não por tablet).

## Abas de gestão
- **Cadastros:** professores e tablets.
- **Contas de acesso:** criação e gestão das contas de login (e-mail Gmail e senhas). Visível apenas ao administrador.

## Horário de retirada e lembrete
- O horário de início da reserva não pode ser anterior ao atual (vale o minuto atual). Para reservar "para agora", o formulário orienta usar uns 3 minutos à frente e traz o botão **Usar agora + 3 min**.
- O professor recebe um **e-mail de lembrete 1 dia antes** da retirada (enviado pela verificação que roda a cada minuto, uma vez por reserva, agrupando os tablets do mesmo pedido). Reservas feitas com menos de 24 h de antecedência não geram lembrete, pois a confirmação já serve de aviso.
- Bancos já existentes ganham a coluna `lembrete_enviado` automaticamente (SQLite e PostgreSQL); reservas antigas não recebem lembrete.
