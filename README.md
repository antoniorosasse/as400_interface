# AS/400 Interface

Aplicação Django de demonstração com CRUD de pessoas e chat em linguagem
natural sobre uma base IBM i (DB2), acessada via JDBC.

## Funcionalidades

- Consulta paginada, filtros, cadastro, edição e exclusão de pessoas.
- Exportação CSV e validação de CPF e CEP.
- Chat IA que traduz perguntas em português para SQL executado no DB2.
- Autenticação local com área de login e tema claro/escuro.
- API auxiliar de CEP em Java (`ceps-api/`).

## Stack

- Django 6.1, Python 3.13
- JPype + driver JDBC jt400 para IBM i / DB2
- DeepSeek via SDK `openai` no chat
- Java (Maven) para o serviço `ceps-api`
- Bootstrap 5.3 e Bootstrap Icons

## Estrutura

```text
as400_project/   configuração Django
pessoas/         CRUD, autenticação, chat e templates
ceps-api/        serviço Java auxiliar de CEP
lib/             posição do driver JDBC da IBM (não versionado)
static/          CSS, JavaScript e imagens
```

## Como rodar local

```bash
python -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # configure SECRET_KEY, AS400_* e DEEPSEEK_*
python manage.py migrate
python manage.py runserver
```

O driver JDBC `jt400.jar` não é versionado; veja `lib/README.md` para
obtê-lo. O `ceps-api/` é opcional para o CRUD principal.

## Testes

```bash
python manage.py test
```
