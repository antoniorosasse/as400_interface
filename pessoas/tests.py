# pessoas/tests.py
# Testes do app pessoas. Nenhum toca no AS400: o pool (que abre conexao real)
# e mockado e as classes JDBC (Connection/PreparedStatement/ResultSet) sao
# substituidas por dubles em memoria.
import csv
import json
import re
import threading
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.hashers import PBKDF2PasswordHasher, check_password, make_password
from django.contrib.auth.models import User
from django.core.cache import cache
from django.db import DatabaseError
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from . import auth_backend, chat, views
from .context_processors import url_portfolio
from .pool import ConnectionPool
from .seguranca import (
    consumir_quota,
    identidade_requisicao,
    limpar_quota,
    mascarar_cpf,
    mascarar_email,
    mascarar_pessoa_lista,
    mascarar_telefone,
    next_seguro,
    parse_int_param,
    quota_excedida,
)
from .validators import validar_sql_gerado


class _FakeMetaData:
    """Duble de java.sql.ResultSetMetaData."""

    LABELS = ['ID_PESSOA', 'NOMECOMPL']

    def getColumnCount(self):
        return len(self.LABELS)

    def getColumnLabel(self, indice):
        return self.LABELS[indice - 1]


class _FakeResultSet:
    """Duble de java.sql.ResultSet, percorrido com next()/getString()."""

    def __init__(self, linhas):
        self._linhas = list(linhas)
        self._pos = -1
        self.fechado = False

    def getMetaData(self):
        return _FakeMetaData()

    def next(self):
        self._pos += 1
        return self._pos < len(self._linhas)

    def getString(self, indice):
        return self._linhas[self._pos][indice - 1]

    def getInt(self, indice):
        return len(self._linhas)

    def close(self):
        self.fechado = True


class _FakePreparedStatement:
    """Duble de java.sql.PreparedStatement."""

    def __init__(self, resultset):
        self._resultset = resultset
        self.fetch_size = None
        self.parametros = []
        self.fechado = False

    def setString(self, indice, valor):
        self.parametros.append(valor)

    def setFetchSize(self, tamanho):
        self.fetch_size = tamanho

    def executeQuery(self):
        return self._resultset

    def close(self):
        self.fechado = True


class _FakeConnection:
    """Duble de java.sql.Connection: serve o COUNT(*) e a query principal."""

    def __init__(self, linhas):
        self.linhas = list(linhas)
        self.statements = []
        self.rs_count = _FakeResultSet([(str(len(self.linhas)),)])
        self.rs_principal = _FakeResultSet(self.linhas)

    def prepareStatement(self, sql):
        if 'COUNT(' in sql:
            pstmt = _FakePreparedStatement(self.rs_count)
        else:
            pstmt = _FakePreparedStatement(self.rs_principal)
        self.statements.append((sql, pstmt))
        return pstmt


class ExportarCsvTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    def _exportar(self, linhas, **query):
        fake = _FakeConnection(linhas)
        request = RequestFactory().get('/pessoas/exportar-csv/', query)
        with patch.object(views.pool, 'get_connection', return_value=fake), \
                patch('builtins.print'):
            response = views.exportar_csv(request)
            # O gerador e preguicoso: consumir aqui mantem o print silenciado
            # e garante que o ResultSet foi fechado dentro do teste.
            pedacos = list(response._iterator) if hasattr(response, '_iterator') else None
        return fake, response, pedacos

    def test_streaming_entrega_bytes_utf8(self):
        fake, response, pedacos = self._exportar(
            [(1, 'JOSE ANTONIO'), (2, 'MARIA JOSÉ')])

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response['Content-Type'].startswith('text/csv'))
        self.assertIn('charset=utf-8', response['Content-Type'])
        self.assertIn('attachment;', response['Content-Disposition'])
        self.assertIn('pessoas_todos.csv', response['Content-Disposition'])

        # _iterator entrega o que o gerador da view produz, sem o make_bytes
        # do Django -- assim o teste prova que os pedacos ja saem em bytes.
        self.assertEqual(len(pedacos), 3)
        self.assertTrue(all(isinstance(p, bytes) for p in pedacos), pedacos)
        self.assertEqual(
            b''.join(pedacos),
            'ID_PESSOA,NOMECOMPL\n1,JOSE ANTONIO\n2,MARIA JOSÉ\n'.encode('utf-8'),
        )
        self.assertTrue(fake.rs_principal.fechado)

    def test_campos_com_virgula_e_aspas_sao_escapados(self):
        # Enderecos de PESSOAS trazem virgula ("ALA A, QD 12"): sem quoting a
        # linha ganharia colunas extras e o CSV ficaria corrompido.
        _, response, pedacos = self._exportar(
            [(3, 'ANA "A", SILVA; CENTRO')])

        self.assertEqual(response.status_code, 200)
        corpo = b''.join(pedacos).decode('utf-8')
        self.assertEqual(
            corpo,
            'ID_PESSOA,NOMECOMPL\n3,"ANA ""A"", SILVA; CENTRO"\n',
        )
        linhas = list(csv.reader(StringIO(corpo)))
        self.assertEqual(linhas, [['ID_PESSOA', 'NOMECOMPL'],
                                  ['3', 'ANA "A", SILVA; CENTRO']])

    def test_filtro_por_nome_usa_prepared_statement(self):
        fake, response, pedacos = self._exportar([(7, 'JOSE ANTONIO')], nome='jose')

        sql, pstmt = fake.statements[-1]
        self.assertIn('WHERE UPPER(NOMECOMPL) LIKE ?', sql)
        self.assertEqual(pstmt.parametros, ['%JOSE%'])
        self.assertEqual(pstmt.fetch_size, 2000)
        self.assertIn('pessoas_jose.csv', response['Content-Disposition'])
        self.assertEqual(
            b''.join(pedacos),
            'ID_PESSOA,NOMECOMPL\n7,JOSE ANTONIO\n'.encode('utf-8'),
        )

    def test_cabecalho_sozinho_quando_nao_ha_registros(self):
        fake, response, pedacos = self._exportar([])

        self.assertEqual(b''.join(pedacos), b'ID_PESSOA,NOMECOMPL\n')
        self.assertTrue(fake.rs_principal.fechado)

    def test_erro_no_jdbc_renderiza_pagina_de_erro(self):
        request = RequestFactory().get('/pessoas/exportar-csv/')
        with patch.object(views.pool, 'get_connection',
                          side_effect=RuntimeError('pub400 fora do ar')), \
                patch('builtins.print'), \
                self.assertLogs('pessoas.views', level='ERROR'):
            response = views.exportar_csv(request)

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'pub400 fora do ar')
        self.assertContains(response, 'Não foi possível exportar o CSV')

    def test_download_abortado_fecha_resultset_e_statement(self):
        # Cliente cancela o download no meio: o gerador recebe GeneratorExit.
        # Sem try/finally o cursor fica preso na conexao unica do pool e o
        # proximo request falha com "Cursor state not valid".
        fake = _FakeConnection([(1, 'JOSE ANTONIO'), (2, 'MARIA')])
        request = RequestFactory().get('/pessoas/exportar-csv/')
        with patch.object(views.pool, 'get_connection', return_value=fake), \
                patch('builtins.print'):
            response = views.exportar_csv(request)
            iterator = response._iterator
            next(iterator)  # cabecalho
            next(iterator)  # primeira linha
            iterator.close()  # simula o download abortado

        pstmt_count, pstmt_principal = [pstmt for _, pstmt in fake.statements]
        self.assertTrue(fake.rs_principal.fechado)
        self.assertTrue(pstmt_principal.fechado)
        self.assertTrue(pstmt_count.fechado)

    def test_download_cancelado_antes_do_primeiro_pedaco_fecha_recursos(self):
        # Cliente desconecta antes do primeiro pedaco: o Django fecha a
        # resposta sem nunca iterar. Gerador comum nao executaria o finally
        # nesse caso (gerador nao iniciado) -- por isso o _CsvStream da view.
        fake = _FakeConnection([(1, 'JOSE ANTONIO')])
        request = RequestFactory().get('/pessoas/exportar-csv/')
        with patch.object(views.pool, 'get_connection', return_value=fake), \
                patch('builtins.print'):
            response = views.exportar_csv(request)
            response.close()  # o handler do Django faz o mesmo no abort

        pstmt_count, pstmt_principal = [pstmt for _, pstmt in fake.statements]
        self.assertTrue(fake.rs_principal.fechado)
        self.assertTrue(pstmt_principal.fechado)
        self.assertTrue(pstmt_count.fechado)

    def test_erro_na_query_principal_fecha_statement(self):
        # Falha antes de existir ResultSet (ex: SQL0901): o Statement tambem
        # precisa ser fechado, senao a conexao do pool fica com cursor aberto.
        fake = _FakeConnection([])
        prepare_statement_original = fake.prepareStatement
        principal = _FakePreparedStatement(fake.rs_principal)

        def execute_query_com_erro():
            raise RuntimeError('SQL0901 falha no servidor')

        principal.executeQuery = execute_query_com_erro

        def prepare_statement(sql):
            if 'COUNT(' not in sql:
                fake.statements.append((sql, principal))
                return principal
            return prepare_statement_original(sql)

        fake.prepareStatement = prepare_statement
        request = RequestFactory().get('/pessoas/exportar-csv/')
        with patch.object(views.pool, 'get_connection', return_value=fake), \
                patch('builtins.print'), \
                self.assertLogs('pessoas.views', level='ERROR'):
            response = views.exportar_csv(request)

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'SQL0901')
        self.assertContains(response, 'Não foi possível exportar o CSV')
        self.assertTrue(principal.fechado)


class LoginObrigatorioTests(TestCase):
    """Telas de pessoas exigem login; health continua publico.

    Nenhum teste aqui abre conexao com o AS/400: ou o decorator intercepta
    (302), ou a rota usada nao consulta o banco.
    """

    ROTAS_PROTEGIDAS = [
        ('home', None),
        ('pessoas_paginadas', None),
        ('exportar_csv', None),
        ('api_pessoas', None),
        ('criar_pessoa', None),
        ('detalhe_pessoa', (1,)),
        ('editar_pessoa', (1,)),
        ('excluir_pessoa', (1,)),
        ('chat_pessoas', None),
        ('testar_deepseek', None),
    ]

    def test_rotas_de_pessoas_redirecionam_para_login(self):
        for nome, args in self.ROTAS_PROTEGIDAS:
            with self.subTest(rota=nome):
                resposta = self.client.get(reverse(nome, args=args))
                self.assertEqual(resposta.status_code, 302)
                self.assertTrue(
                    resposta['Location'].startswith(settings.LOGIN_URL),
                    resposta['Location'],
                )

    def test_formulario_novo_acessivel_apos_login(self):
        # /pessoas/novo/ (GET) so renderiza o formulario, sem tocar no AS/400.
        usuario = User.objects.create_user('teste_login', password='senha-teste-123')
        self.client.force_login(usuario)
        self.assertEqual(self.client.get(reverse('criar_pessoa')).status_code, 200)

    def test_login_de_usuario_comum_entra_no_sistema(self):
        # A tela de login e a do sistema (nao a do admin), entao usuario
        # ativo sem is_staff tambem entra -- caso do usuario 'demo'.
        User.objects.create_user('teste_comum', password='senha-teste-123')
        resposta = self.client.post(reverse('login'), {
            'username': 'teste_comum',
            'password': 'senha-teste-123',
        })
        self.assertEqual(resposta.status_code, 302)
        self.assertEqual(self.client.get(reverse('criar_pessoa')).status_code, 200)

    def test_health_continua_publico(self):
        # Monitoracao (acompanha_flip_dns.sh) nao pode receber 302.
        self.assertEqual(self.client.get(reverse('health')).status_code, 200)

    def test_logout_encerra_a_sessao(self):
        usuario = User.objects.create_user('teste_saida', password='senha-teste-123')
        self.client.force_login(usuario)
        self.assertEqual(self.client.post(reverse('logout')).status_code, 302)
        self.assertEqual(self.client.get(reverse('home')).status_code, 302)
        self.assertNotIn('_auth_user_id', self.client.session)


def _hash(senha, iteracoes=None):
    """Hash pbkdf2_sha256. Com `iteracoes`, simula um hash antigo do cnpj."""
    if iteracoes is None:
        return make_password(senha)
    hasher = PBKDF2PasswordHasher()
    hasher.iterations = iteracoes
    return hasher.encode(senha, hasher.salt())


class _UsuarioRemoto:
    """Duble do User vindo do Postgres do cnpj_interface."""

    def __init__(self, username='remoto', senha='senha-certa',
                 is_active=True, is_staff=False, is_superuser=False,
                 iteracoes=None):
        self.username = username
        self.password = _hash(senha, iteracoes)
        self.email = f'{username}@exemplo.test'
        self.first_name = 'Nome'
        self.last_name = 'Remoto'
        self.is_active = is_active
        self.is_staff = is_staff
        self.is_superuser = is_superuser

    def check_password(self, senha):
        # Reproduz o User.check_password do Django: quando o hash esta'
        # desatualizado ele chama o setter, que regrava a senha (UPDATE).
        def setter(nova_senha):
            self.save(update_fields=['password'])

        return check_password(senha, self.password, setter)

    def save(self, **kwargs):
        # O role do cnpj so' tem SELECT: qualquer escrita aqui e' o bug que
        # derrubava o login com 500 (permission denied for table auth_user).
        raise AssertionError(
            'tentativa de gravar no auth_user do cnpj (role somente leitura)'
        )


class BackendCnpjPostgresTests(TestCase):
    """Login valida no cnpj_interface e espelha o usuario no sqlite local."""

    def setUp(self):
        # Nos testes o alias "usuarios" nao e' criado (settings.RODANDO_TESTES),
        # entao sem este patch o backend cairia direto no espelho local.
        patcher = patch('pessoas.auth_backend.alias_disponivel', return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _autenticar(self, username, senha):
        return auth_backend.BackendCnpjPostgres().authenticate(
            None, username=username, password=senha
        )

    def test_senha_do_cnpj_autentica_e_espelha_o_usuario(self):
        remoto = _UsuarioRemoto('neto', 'senha-certa', is_staff=True, is_superuser=True)
        with patch('pessoas.auth_backend.buscar_usuario_remoto', return_value=remoto):
            local = self._autenticar('neto', 'senha-certa')

        self.assertIsNotNone(local)
        self.assertEqual(local.username, 'neto')
        self.assertTrue(local.is_staff)
        self.assertTrue(local.is_superuser)
        self.assertEqual(local.email, 'neto@exemplo.test')
        # o hash veio junto: o espelho aceita a mesma senha (modo degradado)
        self.assertTrue(User.objects.get(username='neto').check_password('senha-certa'))

    def test_senha_errada_no_cnpj_nao_entra_mesmo_com_espelho_valido(self):
        # Senha trocada no cnpj: o espelho local nao pode continuar aceitando
        # a senha antiga.
        User.objects.create_user('neto', password='senha-antiga')
        remoto = _UsuarioRemoto('neto', 'senha-nova')
        with patch('pessoas.auth_backend.buscar_usuario_remoto', return_value=remoto):
            self.assertIsNone(self._autenticar('neto', 'senha-antiga'))

    def test_hash_antigo_autentica_sem_escrever_no_cnpj(self):
        # Hash com iteracoes antigas: o User.check_password do Django chamaria
        # o setter e tentaria UPDATE em auth_user (role so' leitura = 500).
        # Aqui o login tem que passar sem nenhuma escrita no banco do cnpj.
        remoto = _UsuarioRemoto('demo', 'senha-certa', iteracoes=1000)
        with patch('pessoas.auth_backend.buscar_usuario_remoto', return_value=remoto):
            local = self._autenticar('demo', 'senha-certa')

        self.assertIsNotNone(local)
        self.assertEqual(local.username, 'demo')
        # o espelho local guardou o hash como veio do cnpj
        self.assertEqual(User.objects.get(username='demo').password, remoto.password)

    def test_usuario_inexistente_no_cnpj_e_negado(self):
        User.objects.create_user('fantasma', password='senha-teste-123')
        with patch('pessoas.auth_backend.buscar_usuario_remoto', return_value=None):
            self.assertIsNone(self._autenticar('fantasma', 'senha-teste-123'))

    def test_usuario_inativo_no_cnpj_e_negado(self):
        remoto = _UsuarioRemoto('bloqueado', 'senha-certa', is_active=False)
        with patch('pessoas.auth_backend.buscar_usuario_remoto', return_value=remoto):
            self.assertIsNone(self._autenticar('bloqueado', 'senha-certa'))

    def test_postgres_fora_do_ar_cai_no_espelho_local(self):
        User.objects.create_user('neto', password='senha-teste-123')
        with patch('pessoas.auth_backend.buscar_usuario_remoto',
                   side_effect=DatabaseError('fora do ar')):
            local = self._autenticar('neto', 'senha-teste-123')

        self.assertIsNotNone(local)
        self.assertEqual(local.username, 'neto')

    def test_sem_alias_configurado_usa_o_espelho_local(self):
        User.objects.create_user('local', password='senha-teste-123')
        with patch('pessoas.auth_backend.alias_disponivel', return_value=False):
            local = self._autenticar('local', 'senha-teste-123')

        self.assertIsNotNone(local)
        self.assertEqual(local.username, 'local')


class LinksDoSiteTests(TestCase):
    """Marca e item Inicio levam ao portfolio; a lista de pessoas fica em Pessoas."""

    @override_settings(PORTFOLIO_URL='', DEBUG=False)
    def test_url_portfolio_padrao_de_producao(self):
        self.assertEqual(url_portfolio(), 'https://arosasse.tec.br/')

    @override_settings(PORTFOLIO_URL='https://exemplo.test/pt/', DEBUG=False)
    def test_url_portfolio_vem_do_env(self):
        self.assertEqual(url_portfolio(), 'https://exemplo.test/pt/')

    @override_settings(PORTFOLIO_URL='', DEBUG=True)
    def test_url_portfolio_no_dev_usa_o_menu_na_8000(self):
        requisicao = RequestFactory().get('/', HTTP_HOST='localhost:8001')
        self.assertEqual(url_portfolio(requisicao), 'http://localhost:8000/menu/')

    @override_settings(PORTFOLIO_URL='', DEBUG=False)
    def test_nav_do_base_leva_ao_portfolio_e_tem_item_pessoas(self):
        usuario = User.objects.create_user('teste_nav', password='senha-teste-123')
        self.client.force_login(usuario)
        html = self.client.get(reverse('criar_pessoa')).content.decode()

        # marca + item Inicio
        self.assertEqual(html.count('href="https://arosasse.tec.br/"'), 2)
        self.assertIn('> Início', html)
        # a lista de pessoas continua no menu, agora como "Pessoas"
        self.assertIn(f'href="{reverse("home")}"', html)
        self.assertIn('> Pessoas', html)


class ValidarSqlGeradoTests(SimpleTestCase):
    """O SQL gerado pelo LLM nao pode sair de PESSOAS/CEPSGEN.

    O chat executa na mesma conexao do pool usada para INSERT/UPDATE (com as
    credenciais de escrita do ERP), entao o filtro aqui e a unica barreira
    entre a pergunta e o resto das tabelas do AS/400.
    """

    SQLS_PERMITIDOS = [
        'SELECT * FROM AROSASSE1.PESSOAS',
        'select nomecompl from pessoas fetch first 10 rows only',
        'SELECT P.NOMECOMPL, C.CEP FROM AROSASSE1.PESSOAS P '
        'JOIN AROSASSE1.CEPSGEN C ON C.CEP = P.CEP',
        'SELECT COUNT(*) FROM AROSASSE1.CEPSGEN;',
    ]

    def test_selects_das_tabelas_do_app_passam(self):
        for sql in self.SQLS_PERMITIDOS:
            with self.subTest(sql=sql):
                limpo, motivo = validar_sql_gerado(sql)
                self.assertIsNotNone(limpo, motivo)
                self.assertIsNone(motivo)
                self.assertFalse(limpo.endswith(';'))

    def test_tabela_fora_do_app_e_recusada(self):
        limpo, motivo = validar_sql_gerado('SELECT * FROM QGPL.QAQQINI')
        self.assertIsNone(limpo)
        self.assertIn('tabela nao permitida', motivo)

    def test_schema_diferente_mesmo_com_nome_conhecido_e_recusado(self):
        limpo, motivo = validar_sql_gerado('SELECT * FROM OUTRO.PESSOAS')
        self.assertIsNone(limpo)
        self.assertIn('tabela nao permitida', motivo)

    def test_join_com_tabela_de_fora_e_recusado(self):
        limpo, motivo = validar_sql_gerado(
            'SELECT * FROM AROSASSE1.PESSOAS P JOIN QGPL.QAQQINI Q ON 1 = 1'
        )
        self.assertIsNone(limpo)
        self.assertIn('tabela nao permitida', motivo)

    def test_dois_comandos_sao_recusados(self):
        limpo, motivo = validar_sql_gerado(
            'SELECT * FROM AROSASSE1.PESSOAS; DELETE FROM AROSASSE1.PESSOAS'
        )
        self.assertIsNone(limpo)
        self.assertIn('mais de um comando', motivo)

    def test_delete_update_insert_e_drop_sao_recusados(self):
        for sql in (
            'DELETE FROM AROSASSE1.PESSOAS',
            'UPDATE AROSASSE1.PESSOAS SET STATUS = 9',
            'INSERT INTO AROSASSE1.PESSOAS (CPF) VALUES (1)',
            'DROP TABLE AROSASSE1.PESSOAS',
        ):
            with self.subTest(sql=sql):
                limpo, motivo = validar_sql_gerado(sql)
                self.assertIsNone(limpo)
                self.assertIn('comecar com SELECT', motivo)

    def test_comentario_nao_esconde_tabela(self):
        limpo, motivo = validar_sql_gerado(
            'SELECT * FROM AROSASSE1.PESSOAS /* so pessoas */ '
            'UNION SELECT * FROM QGPL.QAQQINI'
        )
        self.assertIsNone(limpo)
        self.assertIn('tabela nao permitida', motivo)

    def test_sql_vazio_e_recusado(self):
        for sql in (None, '', '   \n '):
            with self.subTest(sql=sql):
                limpo, motivo = validar_sql_gerado(sql)
                self.assertIsNone(limpo)
                self.assertEqual(motivo, 'SQL vazio')


class CriarPessoaDataNascimentoTests(TestCase):
    """Data de nascimento invalida nao pode ser gravada como a data de hoje.

    Antes o try/except de criar_pessoa trocava qualquer data que o driver
    recusasse por date.today(): o ERP ganhava uma data de nascimento falsa e
    ninguem era avisado. Agora o POST volta com erro e o pool nao e tocado.
    """

    def setUp(self):
        usuario = User.objects.create_user('teste_data_nasc', password='senha-teste-123')
        self.client.force_login(usuario)

    def _post(self, data_nasc):
        return self.client.post(reverse('criar_pessoa'), {
            'cpf': '52998224725',
            'nomecompl': 'Fulano de Teste',
            'email': '',
            'telefone': '47999999999',
            'data_nasc': data_nasc,
            'status': 'A',
            'cep': '89201000',
            'numero': '100',
            'endereco': 'Rua de Teste',
            'complemento': '',
        })

    def test_data_impossivel_volta_com_erro_e_sem_tocar_no_erp(self):
        with patch.object(views.pool, 'get_connection') as get_connection:
            resposta = self._post('1990-13-01')
        self.assertEqual(resposta.status_code, 200)
        self.assertContains(resposta, 'Data de nascimento invalida')
        get_connection.assert_not_called()

    def test_data_em_formato_brasileiro_volta_com_erro(self):
        # O form manda AAAA-MM-DD (input type=date); dd/mm/aaaa e POST manual.
        with patch.object(views.pool, 'get_connection') as get_connection:
            resposta = self._post('01/02/1990')
        self.assertEqual(resposta.status_code, 200)
        self.assertContains(resposta, 'Data de nascimento invalida')
        get_connection.assert_not_called()

    def test_converter_data_nasc_nao_cai_para_hoje(self):
        data_java, erro = views.converter_data_nasc('1990-13-01')
        self.assertIsNone(data_java)
        self.assertIn('invalida', erro)

    def test_converter_data_nasc_vazia_devolve_none_sem_erro(self):
        self.assertEqual(views.converter_data_nasc(''), (None, None))


class _FakeChatStatement:
    """Duble de java.sql.Statement para executar_sql do chat."""

    def __init__(self, resultset, erro=None):
        self._resultset = resultset
        self._erro = erro
        self.fetch_size = None
        self.max_rows = None
        self.query_timeout = None
        self.sql = None
        self.fechado = False

    def setFetchSize(self, tamanho):
        self.fetch_size = tamanho

    def setMaxRows(self, maximo):
        self.max_rows = maximo

    def setQueryTimeout(self, segundos):
        self.query_timeout = segundos

    def executeQuery(self, sql):
        self.sql = sql
        if self._erro is not None:
            raise self._erro
        return self._resultset

    def close(self):
        self.fechado = True


class _FakeChatConnection:
    """Duble de java.sql.Connection para executar_sql do chat."""

    def __init__(self, linhas, erro=None):
        self.resultset = _FakeResultSet(linhas)
        self.statement = _FakeChatStatement(self.resultset, erro)

    def createStatement(self):
        return self.statement


class ExecutarSqlChatTests(SimpleTestCase):
    """executar_sql aplica limite estrutural, timeout e fecha recursos."""

    @override_settings(CHAT_SQL_MAX_ROWS=500, CHAT_SQL_TIMEOUT=30)
    def test_listagem_sem_limit_recebe_fetch_first_e_limites_no_statement(self):
        fake = _FakeChatConnection([(1, 'JOSE ANTONIO')])
        with patch.object(chat.pool, 'get_connection', return_value=fake):
            resultado = chat.executar_sql(
                'SELECT * FROM AROSASSE1.PESSOAS ORDER BY ID_PESSOA'
            )

        self.assertNotIn('erro', resultado)
        self.assertEqual(resultado['dados'],
                         [{'ID_PESSOA': '1', 'NOMECOMPL': 'JOSE ANTONIO'}])
        stmt = fake.statement
        self.assertTrue(stmt.sql.endswith('FETCH FIRST 500 ROWS ONLY'))
        self.assertEqual(stmt.fetch_size, 2000)
        self.assertEqual(stmt.max_rows, 500)
        self.assertEqual(stmt.query_timeout, 30)
        self.assertTrue(fake.resultset.fechado)
        self.assertTrue(stmt.fechado)

    @override_settings(CHAT_SQL_MAX_ROWS=25, CHAT_SQL_TIMEOUT=7)
    def test_fetch_first_maior_que_o_teto_e_reduzido_e_valores_sao_configuraveis(self):
        fake = _FakeChatConnection([(1, 'JOSE')])
        with patch.object(chat.pool, 'get_connection', return_value=fake):
            resultado = chat.executar_sql(
                'SELECT * FROM AROSASSE1.PESSOAS FETCH FIRST 1000 ROWS ONLY'
            )

        self.assertNotIn('erro', resultado)
        stmt = fake.statement
        self.assertIn('FETCH FIRST 25 ROWS ONLY', stmt.sql)
        self.assertNotIn('1000', stmt.sql)
        self.assertEqual(stmt.max_rows, 25)
        self.assertEqual(stmt.query_timeout, 7)
        self.assertTrue(stmt.fechado)

    @override_settings(CHAT_SQL_MAX_ROWS=500, CHAT_SQL_TIMEOUT=30)
    def test_count_continua_permitido_com_limite_estrutural(self):
        fake = _FakeChatConnection([(123, '')])
        with patch.object(chat.pool, 'get_connection', return_value=fake):
            resultado = chat.executar_sql(
                'SELECT COUNT(*) AS TOTAL FROM AROSASSE1.PESSOAS'
            )

        self.assertNotIn('erro', resultado)
        self.assertEqual(fake.statement.max_rows, 500)
        self.assertEqual(fake.statement.query_timeout, 30)
        self.assertTrue(fake.statement.sql.startswith('SELECT COUNT(*)'))

    def test_erro_no_execute_query_fecha_statement(self):
        fake = _FakeChatConnection([], erro=RuntimeError('SQL0901 falha'))
        with patch.object(chat.pool, 'get_connection', return_value=fake):
            resultado = chat.executar_sql(
                'SELECT * FROM AROSASSE1.PESSOAS'
            )

        self.assertIn('erro', resultado)
        self.assertTrue(fake.statement.fechado)


class _FakePoolConnection:
    def __init__(self):
        self.fechada = False
        self.validacoes = 0

    def isValid(self, timeout):
        self.validacoes += 1
        return True

    def close(self):
        self.fechada = True


class ConnectionPoolThreadTests(SimpleTestCase):
    """Cada thread recebe a sua propria conexao; threads nao compartilham."""

    def test_threads_concorrentes_recebem_conexoes_distintas(self):
        criadas = []
        trava = threading.Lock()

        def fake_get_connection():
            conn = _FakePoolConnection()
            with trava:
                criadas.append(conn)
            return conn

        pool = ConnectionPool(max_age=300)
        results = {}
        erros = []
        barrier = threading.Barrier(2, timeout=5)

        def worker(nome):
            try:
                primeira = pool.get_connection()
                barrier.wait()
                segunda = pool.get_connection()
                results[nome] = (primeira, segunda)
                pool.fechar()
            except Exception as exc:
                erros.append(exc)

        with patch('pessoas.pool.get_connection', side_effect=fake_get_connection):
            threads = [
                threading.Thread(target=worker, args=(nome,))
                for nome in ('a', 'b')
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)

            self.assertEqual(erros, [])
            self.assertEqual(len(criadas), 2)
            self.assertEqual(len(results), 2)
            conn_a1, conn_a2 = results['a']
            conn_b1, conn_b2 = results['b']
            self.assertIs(conn_a1, conn_a2)
            self.assertIs(conn_b1, conn_b2)
            self.assertIsNot(conn_a1, conn_b1)
            self.assertTrue(conn_a1.fechada)
            self.assertTrue(conn_b1.fechada)

            # A thread principal tambem tem a sua conexao e fechar() so atinge
            # a conexao daquela thread.
            conn_main = pool.get_connection()
            self.assertIs(conn_main, pool.get_connection())
            self.assertIsNot(conn_main, conn_a1)
            pool.fechar()
            self.assertTrue(conn_main.fechada)
            self.assertIsNot(conn_main, pool.get_connection())


class ChatTemplateXssTests(SimpleTestCase):
    """chat.html so insere texto dinamico escapado (sem XSS armazenado)."""

    def setUp(self):
        caminho = Path(settings.BASE_DIR) / 'pessoas' / 'templates' / 'pessoas' / 'chat.html'
        html = caminho.read_text(encoding='utf-8')
        self.script = '\n'.join(
            re.findall(r'<script>(.*?)</script>', html, flags=re.DOTALL)
        )

    def test_template_tem_escape_e_nao_insere_texto_cru_em_innerhtml(self):
        self.assertIn('function escaparHtml', self.script)
        self.assertIn("'&': '&amp;'", self.script)
        self.assertIn("'<': '&lt;'", self.script)
        self.assertIn("'>': '&gt;'", self.script)
        self.assertIn('&quot;', self.script)
        self.assertIn('&#39;', self.script)
        self.assertIn('formatarComQuebras', self.script)
        self.assertIn('escaparHtml(texto)', self.script)
        self.assertNotRegex(self.script, r'innerHTML\s*=\s*[^;]*\+\s*texto\b')


class SegurancaHelpersTests(SimpleTestCase):
    """Mascara de PII, parse de parametros e redirect seguro."""

    def test_mascarar_cpf_esconde_os_digitos_identificadores(self):
        self.assertEqual(mascarar_cpf('12345678901'), '***.***.789-**')
        self.assertEqual(mascarar_cpf('123.456.789-01'), '***.***.789-**')
        self.assertNotIn('123456', mascarar_cpf('12345678901'))
        self.assertEqual(mascarar_cpf(''), '-')
        self.assertEqual(mascarar_cpf(None), '-')
        self.assertNotIn('123', mascarar_cpf('123'))

    def test_mascarar_email_esconde_parte_local_e_invalido(self):
        self.assertEqual(mascarar_email('joao@exemplo.com'), 'j***@exemplo.com')
        self.assertNotIn('joao@', mascarar_email('joao@exemplo.com'))
        self.assertEqual(mascarar_email(''), '-')
        self.assertEqual(mascarar_email(None), '-')
        self.assertEqual(mascarar_email('semarroba'), '***')

    def test_mascarar_telefone_nao_expoe_numero_completo(self):
        mascarado = mascarar_telefone('47999998888')
        self.assertEqual(mascarado, '(**) *****-**88')
        self.assertNotIn('99999', mascarado)
        self.assertEqual(mascarar_telefone(''), '-')
        self.assertEqual(mascarar_telefone('1'), '***')

    def test_mascarar_pessoa_lista_nao_altera_original(self):
        original = {
            'id_pessoa': '1',
            'cpf': '12345678901',
            'nomecompl': 'JOAO',
            'email': 'joao@exemplo.com',
            'telefone': '47999998888',
        }
        mascarada = mascarar_pessoa_lista(original)
        self.assertEqual(original['cpf'], '12345678901')
        self.assertEqual(mascarada['cpf'], '***.***.789-**')
        self.assertEqual(mascarada['email'], 'j***@exemplo.com')
        self.assertEqual(mascarada['telefone'], '(**) *****-**88')
        self.assertEqual(mascarada['id_pessoa'], '1')
        self.assertEqual(mascarada['nomecompl'], 'JOAO')

    def test_parse_int_param_usa_fallback_e_limites(self):
        self.assertEqual(parse_int_param(None, 10), 10)
        self.assertEqual(parse_int_param('', 10), 10)
        self.assertEqual(parse_int_param('abc', 10), 10)
        self.assertEqual(parse_int_param('0', 1, minimo=1), 1)
        self.assertEqual(parse_int_param('-3', 0, minimo=0), 0)
        self.assertEqual(parse_int_param('500', 10, minimo=1, maximo=100), 100)
        self.assertEqual(parse_int_param('25', 10, minimo=1, maximo=100), 25)

    def test_next_seguro_aceita_mesmo_host_e_bloqueia_externo(self):
        request = RequestFactory().get('/', HTTP_HOST='localhost:8001')
        self.assertEqual(
            next_seguro(request, '/pessoas/paginadas/?page=2'),
            '/pessoas/paginadas/?page=2',
        )
        self.assertEqual(
            next_seguro(request, 'http://localhost:8001/pessoas/'),
            'http://localhost:8001/pessoas/',
        )
        self.assertEqual(next_seguro(request, 'https://evil.test/'), '')
        self.assertEqual(next_seguro(request, '//evil.test/'), '')
        self.assertEqual(next_seguro(request, ''), '')
        self.assertEqual(next_seguro(request, None, '/home/'), '/home/')


class QuotaTests(SimpleTestCase):
    """Quota simples no cache: respeita limite, reseta e aceita limite 0."""

    def setUp(self):
        cache.clear()

    def tearDown(self):
        cache.clear()

    def test_consumir_quota_bloqueia_depois_do_limite(self):
        chave = 'teste:quota'
        self.assertTrue(consumir_quota(chave, 2, 60))
        self.assertFalse(quota_excedida(chave, 2))
        self.assertTrue(consumir_quota(chave, 2, 60))
        self.assertTrue(quota_excedida(chave, 2))
        self.assertFalse(consumir_quota(chave, 2, 60))
        limpar_quota(chave)
        self.assertFalse(quota_excedida(chave, 2))
        self.assertTrue(consumir_quota(chave, 2, 60))

    def test_limite_zero_desliga_a_quota(self):
        self.assertTrue(consumir_quota('teste:zero', 0, 60))
        self.assertFalse(quota_excedida('teste:zero', 0))

    def test_identidade_usa_usuario_quando_autenticado(self):
        class _UsuarioFake:
            pk = 7
            is_authenticated = True

        request = RequestFactory().get('/', REMOTE_ADDR='10.0.0.1')
        request.user = _UsuarioFake()
        self.assertEqual(identidade_requisicao(request), 'user:7')

        anon = RequestFactory().get('/', REMOTE_ADDR='10.0.0.1')
        anon.user = None
        self.assertEqual(identidade_requisicao(anon), 'ip:10.0.0.1')


class LoginLimiteTests(TestCase):
    """Login bloqueia com 429 depois de N tentativas falhas seguidas."""

    def setUp(self):
        cache.clear()
        self.usuario = User.objects.create_user(
            'teste_lockout', password='senha-certa-123')

    def tearDown(self):
        cache.clear()

    @override_settings(
        LOGIN_RATE_LIMIT=2, LOGIN_IP_RATE_LIMIT=100, LOGIN_RATE_WINDOW=60)
    def test_bloqueia_apos_tentativas_falhas(self):
        for _ in range(2):
            resposta = self.client.post(reverse('login'), {
                'username': 'teste_lockout',
                'password': 'senha-errada',
            })
            self.assertEqual(resposta.status_code, 200)

        resposta = self.client.post(reverse('login'), {
            'username': 'teste_lockout',
            'password': 'senha-certa-123',
        })
        self.assertEqual(resposta.status_code, 429)
        self.assertContains(resposta, 'Muitas tentativas de login', status_code=429)


class ChatLimitesTests(TestCase):
    """Limite de tamanho e quota no chat e no testar_deepseek."""

    def setUp(self):
        cache.clear()
        self.usuario = User.objects.create_user(
            'teste_chat_limite', password='senha-teste-123')
        self.client.force_login(self.usuario)

    def tearDown(self):
        cache.clear()

    @override_settings(CHAT_PERGUNTA_MAX_CHARS=10)
    def test_pergunta_muito_longa_e_recusada_com_400(self):
        resposta = self.client.post(reverse('chat_pessoas'), {
            'pergunta': 'a' * 11,
        })
        self.assertEqual(resposta.status_code, 400)
        self.assertFalse(resposta.json()['success'])

    @override_settings(
        CHAT_PERGUNTA_MAX_CHARS=500, CHAT_RATE_LIMIT=2, CHAT_RATE_WINDOW=60)
    def test_chat_respeita_quota_por_usuario(self):
        with patch('pessoas.chat.processar_pergunta',
                   return_value={'success': True, 'resposta': 'ok'}):
            for _ in range(2):
                resposta = self.client.post(reverse('chat_pessoas'), {
                    'pergunta': 'Quantas pessoas?',
                })
                self.assertEqual(resposta.status_code, 200)
            bloqueada = self.client.post(reverse('chat_pessoas'), {
                'pergunta': 'Quantas pessoas?',
            })
        self.assertEqual(bloqueada.status_code, 429)
        self.assertFalse(bloqueada.json()['success'])

    @override_settings(
        DEEPSEEK_API_KEY='', TESTAR_DEEPSEEK_RATE_LIMIT=1,
        TESTAR_DEEPSEEK_RATE_WINDOW=60)
    def test_testar_deepseek_respeita_quota(self):
        primeira = self.client.get(reverse('testar_deepseek'))
        self.assertEqual(primeira.status_code, 200)
        segunda = self.client.get(reverse('testar_deepseek'))
        self.assertEqual(segunda.status_code, 429)
        self.assertFalse(segunda.json()['success'])


class ErroGenericoTests(SimpleTestCase):
    """Erros internos vao para o log, nao para o usuario."""

    def test_health_deep_nao_expoe_excecao_interna(self):
        request = RequestFactory().get('/health/deep/')
        with patch.object(views.pool, 'get_connection',
                          side_effect=RuntimeError('detalhe interno secreto')), \
                self.assertLogs('pessoas.views', level='WARNING'):
            response = views.health_deep(request)
        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content)
        self.assertEqual(payload['status'], 'error')
        self.assertNotIn('detalhe interno secreto', payload['erro'])
        self.assertIn('AS/400', payload['erro'])

    def test_api_pessoas_mascara_cpf_e_email(self):
        class _FakeRs:
            def close(self):
                pass

        class _FakeStmt:
            def setFetchSize(self, tamanho):
                pass

            def executeQuery(self, sql):
                return _FakeRs()

            def close(self):
                pass

        class _FakeConn:
            def createStatement(self):
                return _FakeStmt()

        linhas = [{
            'id_pessoa': '1',
            'cpf': '12345678901',
            'nomecompl': 'JOAO',
            'email': 'joao@exemplo.com',
        }]
        request = RequestFactory().get('/api/pessoas/')
        with patch.object(views.pool, 'get_connection', return_value=_FakeConn()), \
                patch.object(views, 'result_set_generator', return_value=linhas):
            response = views.api_pessoas(request)
        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content)
        self.assertEqual(payload[0]['cpf'], '***.***.789-**')
        self.assertEqual(payload[0]['email'], 'j***@exemplo.com')
        self.assertNotIn('12345678901', response.content.decode())
        self.assertNotIn('joao@exemplo.com', response.content.decode())


