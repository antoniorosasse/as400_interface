import time
#inicio = time.time()
import re
import csv
from io import StringIO
from django.http import StreamingHttpResponse
from datetime import date, datetime
import jpype
from django.http import JsonResponse

from django.conf import settings
from django.shortcuts import render, redirect
from django.http import JsonResponse, StreamingHttpResponse
from django.views.decorators.cache import cache_page, never_cache
from django.views.decorators.vary import vary_on_headers
from django.core.cache import cache
from django.contrib.auth.views import LoginView
from .pool import pool
from .validators import limpar_telefone, limpar_cep, limpar_estado, validar_cpf, validar_email
from django.core.exceptions import ValidationError
from .validators import validar_cep_existe
from django.http import JsonResponse
from .ceps import buscar_cep
from .seguranca import (
    consumir_quota,
    descricao_usuario,
    incrementar_quota,
    identidade_requisicao,
    limite_config,
    limpar_quota,
    mascarar_cpf,
    mascarar_email,
    mascarar_pessoa_lista,
    next_seguro,
    obter_ip,
    parse_int_param,
    quota_excedida,
)
import json
import time
import logging
import unicodedata

logger = logging.getLogger(__name__)


def sem_acentos(texto):
    """Remove acentos (ex.: 'Itajaí' -> 'Itajai')."""
    return ''.join(c for c in unicodedata.normalize('NFKD', texto) if not unicodedata.combining(c))


# ==================== GERADOR ====================
from datetime import date, datetime  # Certifique-se de que está no topo do arquivo

def result_set_generator(rs):
    """
    Converte um ResultSet JDBC em um gerador de dicionários Python.
    - Converte java.lang.String para str nativa
    - DATA_NASC: converte para date (trata anos com 2 dígitos)
    - DATACADAST: converte para datetime
    """
    meta = rs.getMetaData()
    num_colunas = meta.getColumnCount()
    colunas = [str(meta.getColumnLabel(i + 1)) for i in range(num_colunas)]

    while rs.next():
        linha = {}
        for i, nome_col in enumerate(colunas, start=1):
            valor = rs.getString(i)

            if valor is not None:
                # ----- CONVERTE JAVA.STRING PARA STR NATIVA -----
                valor_str = str(valor)   # <-- ESSA LINHA RESOLVE O ERRO
                nome_lower = nome_col.lower()

                # --- DATA_NASC (DATE) ---
                if nome_lower == 'data_nasc':
                    try:
                        # Se tiver formato 'YY-MM-DD' (ex: '65-08-04')
                        if len(valor_str) == 8 and valor_str[2] == '-' and valor_str[5] == '-':
                            ano = int(valor_str[:2])
                            if ano > 50:
                                valor_corrigido = f"19{valor_str}"
                            else:
                                valor_corrigido = f"20{valor_str}"
                            linha[nome_lower] = datetime.strptime(valor_corrigido, '%Y-%m-%d').date()
                        else:
                            # Tenta formato padrão YYYY-MM-DD
                            linha[nome_lower] = datetime.strptime(valor_str, '%Y-%m-%d').date()
                    except Exception as e:
                        print(f"Erro ao converter DATA_NASC: {valor_str} -> {e}")
                        linha[nome_lower] = valor_str  # fallback

                # --- DATACADAST (TIMESTAMP) ---
                elif nome_lower == 'datacadast':
                    try:
                        linha[nome_lower] = datetime.strptime(valor_str, '%Y-%m-%d %H:%M:%S.%f')
                    except Exception as e:
                        print(f"Erro ao converter DATACADAST: {valor_str} -> {e}")
                        linha[nome_lower] = valor_str  # fallback

                # --- DEMAIS CAMPOS ---
                else:
                    linha[nome_lower] = valor_str

            else:
                linha[nome_lower] = None

        yield linha

# ==================== LISTAGEM LIMITADA ====================
@cache_page(60 * 2)
@never_cache
def listar_pessoas(request):
    try:
        conn = pool.get_connection()
        stmt = conn.createStatement()
        stmt.setFetchSize(2000)

        rs_count = stmt.executeQuery("SELECT COUNT(*) FROM AROSASSE1.PESSOAS")
        rs_count.next()
        total = rs_count.getInt(1)
        rs_count.close()

        sql = "SELECT * FROM AROSASSE1.PESSOAS ORDER BY ID_PESSOA FETCH FIRST 1000 ROWS ONLY"
        rs = stmt.executeQuery(sql)
        pessoas = [mascarar_pessoa_lista(p) for p in result_set_generator(rs)]
        rs.close()

        context = {
            'pessoas': pessoas,
            'total': total,
            'limitado': True,
            'mostrados': len(pessoas),
        }
        return render(request, 'pessoas/lista.html', context)
    except Exception:
        logger.exception('Erro ao listar pessoas')
        return render(request, 'pessoas/erro.html', {
            'erro': 'Não foi possível listar as pessoas. Tente novamente.'
        })

# ==================== PAGINAÇÃO COM FILTROS ====================
@cache_page(60 * 5)
@vary_on_headers('Accept-Encoding')
@never_cache
def pessoas_paginadas(request):
    try:
        # Parâmetros (page/size/ultimo_id invalidos caem no padrao sem 500)
        page = parse_int_param(request.GET.get('page'), 1, minimo=1)
        size = parse_int_param(request.GET.get('size'), 10, minimo=1, maximo=100)
        nome = request.GET.get('nome', '').strip()
        cpf = request.GET.get('cpf', '').strip()
        status = request.GET.get('status', '').strip()
        estado = request.GET.get('estado', '').strip()
        cep = request.GET.get('cep', '').strip()
        data_nasc_inicio = request.GET.get('data_nasc_inicio', '').strip()
        data_nasc_fim = request.GET.get('data_nasc_fim', '').strip()
        ordering = request.GET.get('ordering', 'id_pessoa').strip()
        order = request.GET.get('order', 'asc').strip()

        # Keyset
        ultimo_id = parse_int_param(request.GET.get('ultimo_id'), 0, minimo=0)

        # Validações
        if order not in ['asc', 'desc']: order = 'asc'
        colunas_validas = ['id_pessoa', 'cpf', 'nomecompl', 'email', 'telefone', 'data_nasc', 'status', 'cep', 'estado']
        if ordering.lower() not in colunas_validas:
            ordering = 'id_pessoa'
        coluna_db = {
            'id_pessoa': 'ID_PESSOA', 'cpf': 'CPF', 'nomecompl': 'NOMECOMPL',
            'email': 'EMAIL', 'telefone': 'TELEFONE', 'data_nasc': 'DATA_NASC',
            'status': 'STATUS', 'cep': 'CEP', 'estado': 'ESTADO'
        }[ordering.lower()]

        conn = pool.get_connection()
        stmt = conn.createStatement()
        stmt.setFetchSize(2000)

        # ---------- WHERE (filtros) ----------
        where_parts = []
        params = []
        avisos = []
        if nome:
            where_parts.append("UPPER(NOMECOMPL) LIKE ?")
            params.append(f"%{nome.upper()}%")
        if cpf:
            where_parts.append("CPF LIKE ?")
            params.append(f"%{cpf}%")
        if status:
            where_parts.append("STATUS = ?")
            params.append(status)
        if estado:
            where_parts.append("ESTADO = ?")
            params.append(estado)
        if cep:
            where_parts.append("CEP LIKE ?")
            params.append(f"%{cep}%")
        if data_nasc_inicio:
            try:
                dt = datetime.strptime(data_nasc_inicio, '%Y-%m-%d').date()
            except ValueError:
                # Sem aviso o usuario acha que filtrou por data e recebe a
                # lista inteira (ou exporta CSV com escopo errado).
                avisos.append('Data Nasc (inicio) invalida: {} - filtro ignorado.'.format(data_nasc_inicio))
            else:
                where_parts.append("DATA_NASC >= ?")
                params.append(dt)
        if data_nasc_fim:
            try:
                dt = datetime.strptime(data_nasc_fim, '%Y-%m-%d').date()
            except ValueError:
                avisos.append('Data Nasc (fim) invalida: {} - filtro ignorado.'.format(data_nasc_fim))
            else:
                where_parts.append("DATA_NASC <= ?")
                params.append(dt)

        where_clause = " WHERE " + " AND ".join(where_parts) if where_parts else ""

        # ---------- CACHE DA CONTAGEM ----------
        cache_key = f"total_pessoas_{nome}_{cpf}_{status}_{estado}_{cep}_{data_nasc_inicio}_{data_nasc_fim}"
        total = cache.get(cache_key)
        if total is None:
            count_sql = f"SELECT COUNT(*) FROM AROSASSE1.PESSOAS{where_clause}"
            pstmt_count = conn.prepareStatement(count_sql)
            pstmt_count.setFetchSize(500)
            for i, p in enumerate(params, start=1):
                pstmt_count.setObject(i, p)
            rs_count = pstmt_count.executeQuery()
            rs_count.next()
            total = rs_count.getInt(1)
            rs_count.close()
            pstmt_count.close()
            cache.set(cache_key, total, 60 * 5)

        # ---------- DECISÃO: KEYSET OU OFFSET ----------
        # Keyset só é usado na navegação sequencial (botão "Próxima"), que é a
        # única que carrega "ultimo_id". Saltos diretos (Primeira/Última/Anterior)
        # usam OFFSET por número de página, permitindo qualquer ordenação.
        usar_keyset = (
            (not nome)
            and (ordering == 'id_pessoa')
            and (order == 'asc')
            and ultimo_id > 0
        )

        if usar_keyset:
            # Monta a cláusula keyset corretamente
            if ultimo_id and ultimo_id > 0:
                if where_clause:
                    keyset_condition = f" AND ID_PESSOA > ?"
                else:
                    keyset_condition = f" WHERE ID_PESSOA > ?"
                params_main = params.copy()
                params_main.append(ultimo_id)
            else:
                keyset_condition = ""
                params_main = params.copy()

            params_main.append(size)  # FETCH FIRST ? ROWS ONLY

            sql = f"""
                SELECT * FROM AROSASSE1.PESSOAS
                {where_clause}
                {keyset_condition}
                ORDER BY ID_PESSOA
                FETCH FIRST ? ROWS ONLY
            """
            pstmt = conn.prepareStatement(sql)
            pstmt.setFetchSize(2000)
            for i, p in enumerate(params_main, start=1):
                pstmt.setObject(i, p)
            rs = pstmt.executeQuery()
        else:
            # OFFSET (com ordenação dinâmica)
            offset = (page - 1) * size
            sql = f"""
                SELECT * FROM AROSASSE1.PESSOAS
                {where_clause}
                ORDER BY {coluna_db} {order}
                OFFSET ? ROWS FETCH NEXT ? ROWS ONLY
            """
            params_main = params.copy()
            params_main.append(offset)
            params_main.append(size)
            pstmt = conn.prepareStatement(sql)
            pstmt.setFetchSize(2000)
            for i, p in enumerate(params_main, start=1):
                pstmt.setObject(i, p)
            rs = pstmt.executeQuery()

        pessoas = [mascarar_pessoa_lista(p) for p in result_set_generator(rs)]
        rs.close()
        pstmt.close()
        stmt.close()

        proximo_ultimo_id = pessoas[-1]['id_pessoa'] if pessoas else None
        total_pages = (total + size - 1) // size if size > 0 else 0

        context = {
            'pessoas': pessoas,
            'page': page,
            'size': size,
            'total': total,
            'total_pages': total_pages,
            'nome': nome,
            'cpf': cpf,
            'status': status,
            'estado': estado,
            'cep': cep,
            'data_nasc_inicio': data_nasc_inicio,
            'data_nasc_fim': data_nasc_fim,
            'avisos': avisos,
            'ordering': ordering,
            'order': order,
            'ultimo_id': ultimo_id,
            'proximo_ultimo_id': proximo_ultimo_id,
            'usando_keyset': usar_keyset,
        }
        return render(request, 'pessoas/lista_paginada.html', context)

    except Exception:
        logger.exception('Erro ao listar pessoas paginadas')
        return render(request, 'pessoas/erro.html', {
            'erro': 'Não foi possível listar as pessoas. Tente novamente.'
        })

# ==================== EXPORTAÇÃO CSV ====================
def _fechar_recursos(*recursos):
    """Fecha ResultSet/Statement do JDBC ignorando None e erros de close.

    Existe para ser chamado em `finally`: se o cliente abortar o download o
    gerador recebe GeneratorExit e os recursos precisam ser liberados mesmo
    assim (a conexao do pool e unica; cursor preso = "Cursor state not valid").
    """
    for recurso in recursos:
        if recurso is None:
            continue
        try:
            recurso.close()
        except Exception:
            pass


def exportar_csv(request):
    nome = request.GET.get('nome', '').strip()
    usuario = descricao_usuario(request)
    ip = obter_ip(request)
    limite_quota = limite_config('EXPORT_RATE_LIMIT', 20)
    janela_quota = limite_config('EXPORT_RATE_WINDOW', 3600)
    if not consumir_quota(
            f'export:{identidade_requisicao(request)}',
            limite_quota, janela_quota):
        logger.warning(
            'Exportacao CSV bloqueada por quota: usuario=%s ip=%s',
            usuario, ip,
        )
        return render(request, 'pessoas/erro.html', {
            'erro': 'Limite de exportações atingido. Tente novamente mais tarde.'
        }, status=429)

    max_rows = max(1, limite_config('EXPORT_MAX_ROWS', 50000))
    try:
        conn = pool.get_connection()

        # Primeiro, contar total para log
        count_sql = "SELECT COUNT(*) FROM AROSASSE1.PESSOAS" + (" WHERE UPPER(NOMECOMPL) LIKE ?" if nome else "")
        pstmt_count = conn.prepareStatement(count_sql)
        rs_count = None
        try:
            if nome:
                pstmt_count.setString(1, f"%{nome.upper()}%")
            rs_count = pstmt_count.executeQuery()
            rs_count.next()
            total = rs_count.getInt(1)
        finally:
            _fechar_recursos(rs_count, pstmt_count)
        logger.info(
            'Exportacao CSV iniciada: usuario=%s ip=%s filtro_nome=%s total=%s limite_linhas=%s',
            usuario, ip, bool(nome), total, max_rows,
        )
        if total > max_rows:
            logger.warning(
                'Exportacao CSV truncada: usuario=%s ip=%s total=%s limite_linhas=%s',
                usuario, ip, total, max_rows,
            )

        # Query principal (teto de linhas para nao varrer a base inteira)
        sql = "SELECT * FROM AROSASSE1.PESSOAS" + (
            " WHERE UPPER(NOMECOMPL) LIKE ? ORDER BY ID_PESSOA"
            if nome else " ORDER BY ID_PESSOA"
        ) + f" FETCH FIRST {max_rows} ROWS ONLY"
        pstmt = conn.prepareStatement(sql)
        rs = None
        try:
            pstmt.setFetchSize(2000)  # Busca 2000 linhas por vez
            if nome:
                pstmt.setString(1, f"%{nome.upper()}%")
            rs = pstmt.executeQuery()
        except Exception:
            # Statement aberto sem ResultSet tambem prende cursor
            _fechar_recursos(rs, pstmt)
            raise

        # Gerador de linhas CSV (streaming)
        def csv_generator():
            try:
                meta = rs.getMetaData()
                num_colunas = meta.getColumnCount()
                cabecalho = [str(meta.getColumnLabel(i + 1)) for i in range(num_colunas)]
                yield cabecalho

                count = 0
                while rs.next():
                    linha = []
                    for i in range(1, num_colunas + 1):
                        valor = rs.getString(i)
                        linha.append(str(valor) if valor is not None else "")
                    yield linha
                    count += 1
                    if count % 50000 == 0:
                        logger.info(
                            'Exportacao CSV em andamento: usuario=%s ip=%s linhas=%s',
                            usuario, ip, count,
                        )
                logger.info(
                    'Exportacao CSV concluida: usuario=%s ip=%s linhas=%s',
                    usuario, ip, count,
                )
            finally:
                # Fecha tambem quando o download e abortado (GeneratorExit) ou
                # quando uma linha falha no meio do stream.
                _fechar_recursos(rs, pstmt)

        # Criar resposta CSV com streaming
        # StreamingHttpResponse espera pedacos em bytes; o CSV e montado com
        # csv.writer (que faz o quoting dos campos com virgula/aspas) e
        # codificado em utf-8, igual ao charset do content_type.
        class _CsvStream:
            """Entrega o CSV em bytes e garante o fechamento do cursor.

            Classe (e nao gerador) de proposito: `close()` num gerador que nunca
            comecou nao executa o `finally`, e a `StreamingHttpResponse` registra
            o `close()` do objeto para chamar quando o download e abortado.
            """

            def __init__(self):
                self._buffer = StringIO()
                self._writer = csv.writer(self._buffer, lineterminator='\n')
                self._linhas = csv_generator()
                self._fechado = False

            def __iter__(self):
                return self

            def __next__(self):
                linha = next(self._linhas)
                self._writer.writerow(linha)
                pedaco = self._buffer.getvalue().encode('utf-8')
                self._buffer.seek(0)
                self._buffer.truncate()
                return pedaco

            def close(self):
                if self._fechado:
                    return
                self._fechado = True
                self._linhas.close()
                _fechar_recursos(rs, pstmt)

        response = StreamingHttpResponse(
            _CsvStream(),
            content_type='text/csv;charset=utf-8'
        )
        filename = f"pessoas_{nome if nome else 'todos'}.csv"
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        return response

    except Exception:
        logger.exception('Erro na exportacao CSV: usuario=%s ip=%s', usuario, ip)
        return render(request, 'pessoas/erro.html', {
            'erro': 'Não foi possível exportar o CSV. Tente novamente.'
        })

# ==================== API JSON ====================
@cache_page(60 * 10)
@never_cache
def api_pessoas(request):
    rs = None
    stmt = None
    try:
        conn = pool.get_connection()
        stmt = conn.createStatement()
        stmt.setFetchSize(2000)
        rs = stmt.executeQuery("SELECT ID_PESSOA, CPF, NOMECOMPL, EMAIL FROM AROSASSE1.PESSOAS FETCH FIRST 100 ROWS ONLY")
        data = [
            {
                **linha,
                'cpf': mascarar_cpf(linha.get('cpf')),
                'email': mascarar_email(linha.get('email')),
            }
            for linha in result_set_generator(rs)
        ]
        return JsonResponse(data, safe=False)
    except Exception:
        logger.exception('Erro na API de pessoas')
        return JsonResponse(
            {'error': 'Erro interno ao consultar pessoas.'}, status=500
        )
    finally:
        _fechar_recursos(rs, stmt)

# ==================== DETALHE ====================
@never_cache
def detalhe_pessoa(request, id_pessoa):
    try:
        conn = pool.get_connection()
        pstmt = conn.prepareStatement("SELECT * FROM AROSASSE1.PESSOAS WHERE ID_PESSOA = ?")
        pstmt.setFetchSize(2000)
        pstmt.setInt(1, id_pessoa)
        rs = pstmt.executeQuery()

        if rs.next():
            # --- Extrair metadados ---
            meta = rs.getMetaData()
            num_colunas = meta.getColumnCount()
            pessoa = {}

            for i in range(1, num_colunas + 1):
                nome_col = str(meta.getColumnLabel(i))
                valor = rs.getString(i)

                if valor is not None:
                    valor_str = str(valor)  # converte java.lang.String para str
                    nome_lower = nome_col.lower()

                    # --- DATA_NASC (DATE) ---
                    if nome_lower == 'data_nasc':
                        try:
                            # Trata formato 'YY-MM-DD'
                            if len(valor_str) == 8 and valor_str[2] == '-' and valor_str[5] == '-':
                                ano = int(valor_str[:2])
                                if ano > 50:
                                    valor_corrigido = f"19{valor_str}"
                                else:
                                    valor_corrigido = f"20{valor_str}"
                                pessoa[nome_lower] = datetime.strptime(valor_corrigido, '%Y-%m-%d').date()
                            else:
                                pessoa[nome_lower] = datetime.strptime(valor_str, '%Y-%m-%d').date()
                        except Exception as e:
                            print(f"Erro ao converter DATA_NASC no detalhe: {valor_str} -> {e}")
                            pessoa[nome_lower] = valor_str

                    # --- DATACADAST (TIMESTAMP) ---
                    elif nome_lower == 'datacadast':
                        try:
                            pessoa[nome_lower] = datetime.strptime(valor_str, '%Y-%m-%d %H:%M:%S.%f')
                        except Exception as e:
                            print(f"Erro ao converter DATACADAST no detalhe: {valor_str} -> {e}")
                            pessoa[nome_lower] = valor_str

                    # --- DEMAIS CAMPOS ---
                    else:
                        pessoa[nome_lower] = valor_str
                else:
                    pessoa[nome_lower] = None

            rs.close()
            pstmt.close()
            return render(request, 'pessoas/detalhe.html', {'pessoa': pessoa})

        else:
            rs.close()
            pstmt.close()
            return render(request, 'pessoas/erro.html', {'erro': 'Pessoa não encontrada.'})

    except Exception:
        logger.exception('Erro ao carregar detalhe da pessoa %s', id_pessoa)
        return render(request, 'pessoas/erro.html', {
            'erro': 'Não foi possível carregar os dados da pessoa. Tente novamente.'
        })

def converter_data_nasc(valor):
    """Converte 'AAAA-MM-DD' em java.sql.Date.

    Devolve (data_java, None) quando a data e valida, (None, mensagem) quando
    e invalida e (None, None) quando vem vazia. Nunca devolve a data de hoje
    no lugar de uma data invalida: o ERP passaria a guardar data de nascimento
    falsa sem ninguem perceber (era o comportamento antigo do try/except).
    """
    if not valor:
        return None, None
    try:
        dt = date.fromisoformat(valor)
    except ValueError:
        return None, 'Data de nascimento invalida: {} (use AAAA-MM-DD).'.format(valor)
    return jpype.JClass('java.sql.Date').valueOf(dt.isoformat()), None


# ==================== CRIAR ====================
def criar_pessoa(request):
    if request.method == 'POST':
        cpf = request.POST.get('cpf', '').strip()
        nomecompl = request.POST.get('nomecompl', '').strip()
        email = request.POST.get('email', '').strip()
        telefone = request.POST.get('telefone', '').strip()
        data_nasc = request.POST.get('data_nasc', '').strip()
        status = request.POST.get('status', 'A').strip()
        cep = request.POST.get('cep', '').strip()
        # Campos que serão preenchidos pelo CEP (mas endereco pode ser editado)
        estado = ''
        cidade = ''
        bairro = ''
        endereco = ''
        numero = request.POST.get('numero', '').strip()
        complemento = request.POST.get('complemento', '').strip()

        # ----- LIMPEZA -----
        cpf = re.sub(r'\D', '', cpf)
        telefone = limpar_telefone(telefone)
        cep = limpar_cep(cep)

        # ----- VALIDAÇÕES DE CAMPOS OBRIGATÓRIOS -----
        if not cpf:
            return render(request, 'pessoas/form_pessoa.html', {'erro': 'CPF é obrigatório.', 'pessoa': request.POST, 'edicao': False})
        if not nomecompl:
            return render(request, 'pessoas/form_pessoa.html', {'erro': 'Nome completo é obrigatório.', 'pessoa': request.POST, 'edicao': False})
        if not telefone:
            return render(request, 'pessoas/form_pessoa.html', {'erro': 'Telefone é obrigatório.', 'pessoa': request.POST, 'edicao': False})
        if not cep:
            return render(request, 'pessoas/form_pessoa.html', {'erro': 'CEP é obrigatório.', 'pessoa': request.POST, 'edicao': False})
        if not data_nasc:
            return render(request, 'pessoas/form_pessoa.html', {'erro': 'Data de Nascimento é obrigatória.', 'pessoa': request.POST, 'edicao': False})
        if not numero:
            return render(request, 'pessoas/form_pessoa.html', {'erro': 'Número é obrigatório.', 'pessoa': request.POST, 'edicao': False})

        # ----- VALIDAÇÕES DE FORMATO -----
        if not validar_cpf(cpf):
            return render(request, 'pessoas/form_pessoa.html', {'erro': 'CPF inválido.', 'pessoa': request.POST, 'edicao': False})
        if email and not validar_email(email):
            return render(request, 'pessoas/form_pessoa.html', {'erro': 'Email inválido.', 'pessoa': request.POST, 'edicao': False})
        if len(cep) != 8:
            return render(request, 'pessoas/form_pessoa.html', {'erro': 'CEP deve ter 8 dígitos.', 'pessoa': request.POST, 'edicao': False})

        # ----- DATA DE NASCIMENTO -----
        # Antes da consulta de CEP e do INSERT: data invalida para aqui.
        data_java, erro_data = converter_data_nasc(data_nasc)
        if erro_data:
            return render(request, 'pessoas/form_pessoa.html', {'erro': erro_data, 'pessoa': request.POST, 'edicao': False})

        # ----- VALIDAÇÃO DO CEP NA TABELA CEPSGEN -----
        from .validators import validar_cep_existe
        try:
            dados_cep = validar_cep_existe(cep)
        except ValidationError as e:
            return render(request, 'pessoas/form_pessoa.html', {'erro': str(e), 'pessoa': request.POST, 'edicao': False})

        # Preencher campos a partir do CEP
        # Endereço: se o usuário já digitou algo, mantém; senão, usa o logradouro
        endereco = request.POST.get('endereco', '').strip()
        if not endereco:
            endereco = dados_cep['logradouro']

        bairro = dados_cep['localidade']      # sempre do CEPSGEN (readonly)
        cidade = dados_cep['nome_municipio']  # sempre do CEPSGEN (readonly)
        estado = dados_cep['sigla_uf']        # sempre do CEPSGEN (readonly)

        # ----- INSERÇÃO -----
        try:
            conn = pool.get_connection()

            sql = """INSERT INTO AROSASSE1.PESSOAS
                     (CPF, NOMECOMPL, EMAIL, TELEFONE, DATA_NASC, STATUS, CEP, ESTADO,
                      CIDADE, BAIRRO, ENDERECO, NUMERO, COMPLEMENTO)
                     VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""
            pstmt = conn.prepareStatement(sql)

            pstmt.setString(1, cpf)
            pstmt.setString(2, nomecompl)
            pstmt.setString(3, email if email else '')
            pstmt.setString(4, telefone)
            pstmt.setDate(5, data_java)
            pstmt.setString(6, status)
            pstmt.setString(7, cep)
            pstmt.setString(8, estado)
            pstmt.setString(9, cidade)
            pstmt.setString(10, bairro)
            pstmt.setString(11, endereco)
            pstmt.setString(12, numero)
            pstmt.setString(13, complemento)

            try:
                pstmt.executeUpdate()
            except Exception as e:
                if 'SQL0803' in str(e):
                    return render(request, 'pessoas/form_pessoa.html', {'erro': 'Este CPF já está cadastrado.', 'pessoa': request.POST, 'edicao': False})
                raise

            pstmt.close()
            cache.clear()
            next_url = next_seguro(request, request.POST.get('next', ''))
            if next_url:
                return redirect(next_url)
            return redirect('home')

        except Exception:
            logger.exception('Erro ao incluir pessoa')
            return render(request, 'pessoas/form_pessoa.html', {
                'erro': 'Não foi possível salvar a pessoa. Tente novamente.',
                'pessoa': request.POST,
                'edicao': False,
            })

    # GET
    next_url = next_seguro(request, request.GET.get('next', ''))
    return render(request, 'pessoas/form_pessoa.html', {'pessoa': None, 'edicao': False, 'next_url': next_url})

# ==================== EDITAR ====================
def editar_pessoa(request, id_pessoa):
    try:
        conn = pool.get_connection()
        if request.method == 'POST':
            # Injeta id_pessoa no POST para o link "Cancelar" do form (evita NoReverseMatch)
            request.POST = request.POST.copy()
            request.POST['id_pessoa'] = str(id_pessoa)
            cpf = request.POST.get('cpf', '').strip()
            nomecompl = request.POST.get('nomecompl', '').strip()
            email = request.POST.get('email', '').strip()
            telefone = request.POST.get('telefone', '').strip()
            data_nasc = request.POST.get('data_nasc', '').strip()
            status = request.POST.get('status', 'A').strip()
            cep = request.POST.get('cep', '').strip()
            # Campos que serão preenchidos pelo CEP (endereco pode ser editado)
            estado = ''
            cidade = ''
            bairro = ''
            endereco = ''
            numero = request.POST.get('numero', '').strip()
            complemento = request.POST.get('complemento', '').strip()

            # ----- LIMPEZA -----
            cpf = re.sub(r'\D', '', cpf)
            telefone = limpar_telefone(telefone)
            cep = limpar_cep(cep)

            # ----- VALIDAÇÕES DE CAMPOS OBRIGATÓRIOS -----
            if not cpf:
                return render(request, 'pessoas/form_pessoa.html', {'erro': 'CPF é obrigatório.', 'pessoa': request.POST, 'edicao': True})
            if not nomecompl:
                return render(request, 'pessoas/form_pessoa.html', {'erro': 'Nome completo é obrigatório.', 'pessoa': request.POST, 'edicao': True})
            if not telefone:
                return render(request, 'pessoas/form_pessoa.html', {'erro': 'Telefone é obrigatório.', 'pessoa': request.POST, 'edicao': True})
            if not cep:
                return render(request, 'pessoas/form_pessoa.html', {'erro': 'CEP é obrigatório.', 'pessoa': request.POST, 'edicao': True})
            if not data_nasc:
                return render(request, 'pessoas/form_pessoa.html', {'erro': 'Data de Nascimento é obrigatória.', 'pessoa': request.POST, 'edicao': True})
            if not numero:
                return render(request, 'pessoas/form_pessoa.html', {'erro': 'Número é obrigatório.', 'pessoa': request.POST, 'edicao': True})

            # ----- VALIDAÇÕES DE FORMATO -----
            if not validar_cpf(cpf):
                return render(request, 'pessoas/form_pessoa.html', {'erro': 'CPF inválido.', 'pessoa': request.POST, 'edicao': True})
            if email and not validar_email(email):
                return render(request, 'pessoas/form_pessoa.html', {'erro': 'Email inválido.', 'pessoa': request.POST, 'edicao': True})
            if len(cep) != 8:
                return render(request, 'pessoas/form_pessoa.html', {'erro': 'CEP deve ter 8 dígitos.', 'pessoa': request.POST, 'edicao': True})

            # ----- DATA DE NASCIMENTO -----
            data_java, erro_data = converter_data_nasc(data_nasc)
            if erro_data:
                return render(request, 'pessoas/form_pessoa.html', {'erro': erro_data, 'pessoa': request.POST, 'edicao': True})

            # ----- VALIDAÇÃO DO CEP NA TABELA CEPSGEN -----
            from .validators import validar_cep_existe
            try:
                dados_cep = validar_cep_existe(cep)
            except ValidationError as e:
                return render(request, 'pessoas/form_pessoa.html', {'erro': str(e), 'pessoa': request.POST, 'edicao': True})

            # Preencher campos a partir do CEP (endereco mantém o que o usuário digitou)
            endereco = request.POST.get('endereco', '').strip()
            if not endereco:
                endereco = dados_cep['logradouro']

            bairro = dados_cep['localidade']      # sempre do CEPSGEN (readonly)
            cidade = dados_cep['nome_municipio']  # sempre do CEPSGEN (readonly)
            estado = dados_cep['sigla_uf']        # sempre do CEPSGEN (readonly)

            # ----- DATA DE NASCIMENTO -----
            # Ja validada acima por converter_data_nasc: data invalida para o
            # fluxo antes daqui. A consulta da "data original" e o fallback
            # para a data de hoje sairam porque so existiam para mascarar data
            # invalida -- e mascaravam gravando hoje por cima da data do ERP.
            data_valida = data_java

            # ----- UPDATE -----
            sql = """UPDATE AROSASSE1.PESSOAS
                     SET CPF=?, NOMECOMPL=?, EMAIL=?, TELEFONE=?, DATA_NASC=?, STATUS=?,
                         CEP=?, ESTADO=?, CIDADE=?, BAIRRO=?, ENDERECO=?, NUMERO=?, COMPLEMENTO=?
                     WHERE ID_PESSOA=?"""
            pstmt = conn.prepareStatement(sql)
            pstmt.setString(1, cpf)
            pstmt.setString(2, nomecompl)
            pstmt.setString(3, email if email else '')
            pstmt.setString(4, telefone)
            pstmt.setDate(5, data_valida)
            pstmt.setString(6, status)
            pstmt.setString(7, cep)
            pstmt.setString(8, estado)
            pstmt.setString(9, cidade)
            pstmt.setString(10, bairro)
            pstmt.setString(11, endereco)
            pstmt.setString(12, numero)
            pstmt.setString(13, complemento)
            pstmt.setInt(14, id_pessoa)

            try:
                rows = pstmt.executeUpdate()
            except Exception as e:
                if 'SQL0803' in str(e):
                    return render(request, 'pessoas/form_pessoa.html', {'erro': 'Este CPF já está cadastrado por outra pessoa.', 'pessoa': request.POST, 'edicao': True})
                raise

            pstmt.close()
            if rows == 0:
                return render(request, 'pessoas/erro.html', {'erro': 'Pessoa não encontrada.'})
            cache.clear()
            next_url = next_seguro(request, request.POST.get('next', ''))
            if next_url:
                return redirect(next_url)
            return redirect('detalhe_pessoa', id_pessoa=id_pessoa)

        # ----- GET: carregar dados para edição -----
        pstmt = conn.prepareStatement("SELECT * FROM AROSASSE1.PESSOAS WHERE ID_PESSOA = ?")
        pstmt.setFetchSize(2000)
        pstmt.setInt(1, id_pessoa)
        rs = pstmt.executeQuery()
        if rs.next():
            meta = rs.getMetaData()
            num_colunas = meta.getColumnCount()
            pessoa = {}
            for i in range(1, num_colunas + 1):
                nome_col = str(meta.getColumnLabel(i))
                valor = rs.getString(i)
                if valor is not None:
                    valor_str = str(valor)
                    nome_lower = nome_col.lower()
                    if nome_lower == 'data_nasc':
                        if len(valor_str) == 8 and valor_str[2] == '-' and valor_str[5] == '-':
                            ano = int(valor_str[:2])
                            if ano > 50:
                                valor_str = f"19{valor_str}"
                            else:
                                valor_str = f"20{valor_str}"
                        pessoa[nome_lower] = valor_str
                    else:
                        pessoa[nome_lower] = valor_str
                else:
                    pessoa[nome_lower] = None
            rs.close()
            pstmt.close()
            next_url = next_seguro(request, request.GET.get('next', ''))
            return render(request, 'pessoas/form_pessoa.html', {
                'pessoa': pessoa,
                'edicao': True,
                'next_url': next_url,
            })
        else:
            rs.close()
            pstmt.close()
            return render(request, 'pessoas/erro.html', {'erro': 'Pessoa não encontrada.'})
    except Exception:
        logger.exception('Erro ao carregar/editar pessoa %s', id_pessoa)
        return render(request, 'pessoas/erro.html', {
            'erro': 'Não foi possível carregar os dados da pessoa. Tente novamente.'
        })

# ==================== EXCLUIR ====================
def excluir_pessoa(request, id_pessoa):
    try:
        conn = pool.get_connection()
        if request.method == 'POST':
            pstmt = conn.prepareStatement("DELETE FROM AROSASSE1.PESSOAS WHERE ID_PESSOA = ?")
            pstmt.setInt(1, id_pessoa)
            rows = pstmt.executeUpdate()
            pstmt.close()
            if rows == 0:
                return render(request, 'pessoas/erro.html', {'erro': 'Pessoa não encontrada.'})
            cache.clear()
            next_url = next_seguro(request, request.POST.get('next', ''))
            if next_url:
               return redirect(next_url)
            return redirect('home')

        # GET: confirmar exclusão
        pstmt = conn.prepareStatement("SELECT NOMECOMPL FROM AROSASSE1.PESSOAS WHERE ID_PESSOA = ?")
        pstmt.setFetchSize(2000)
        pstmt.setInt(1, id_pessoa)
        rs = pstmt.executeQuery()
        if rs.next():
            nome = rs.getString('NOMECOMPL')
            rs.close()
            pstmt.close()
            next_url = next_seguro(request, request.GET.get('next', ''))
            return render(request, 'pessoas/confirmar_exclusao.html', {
                'id_pessoa': id_pessoa,
                'nome': str(nome) if nome else '',
                'next_url': next_url,
            })
        else:
            rs.close()
            pstmt.close()
            return render(request, 'pessoas/erro.html', {'erro': 'Pessoa não encontrada.'})
    except Exception:
        logger.exception('Erro ao excluir pessoa %s', id_pessoa)
        return render(request, 'pessoas/erro.html', {
            'erro': 'Não foi possível excluir a pessoa. Tente novamente.'
        })



def buscar_cep_ajax(request):
    """
    View para buscar dados do CEP via AJAX.
    Retorna JSON com os dados do CEP.
    """
    from .ceps import buscar_cep
    from django.http import JsonResponse

    cep = request.GET.get('cep', '').strip()
    if not cep or len(cep) != 8:
        return JsonResponse({'success': False, 'error': 'CEP inválido'})

    dados = buscar_cep(cep)
    if dados:
        return JsonResponse({
            'success': True,
            'uf': dados['sigla_uf'],
            'cidade': dados['nome_municipio'],
            'bairro': dados['localidade'],
            'logradouro': dados['logradouro'],
        })
    else:
        return JsonResponse({'success': False, 'error': 'CEP não encontrado'})

def lista_ceps(request):
    """
    Página para filtrar CEPs por estado, cidade e logradouro.
    Exibe lista paginada com botão para selecionar e ver estabelecimento.
    """
    from .ceps import pool

    # Parâmetros de filtro (page/size invalidos caem no padrao sem 500)
    estado = request.GET.get('estado', '').strip().upper()
    cidade = sem_acentos(request.GET.get('cidade', '').strip().upper())
    logradouro = sem_acentos(request.GET.get('logradouro', '').strip().upper())
    page = parse_int_param(request.GET.get('page'), 1, minimo=1)
    size = parse_int_param(request.GET.get('size'), 20, minimo=1, maximo=100)

    try:
        conn = pool.get_connection()
        # Montar cláusula WHERE dinâmica
        where_parts = []
        params = []
        if estado:
            where_parts.append("SIGLA_UF = ?")
            params.append(estado)
        if cidade:
            where_parts.append("TRANSLATE(UPPER(NOME_MUNICIPIO), 'AAAAAEEEIIOOOOUUCN', 'ÁÀÂÃÄÉÊËÍÏÓÔÕÖÚÜÇÑ') LIKE ?")
            params.append(f"%{cidade}%")
        if logradouro:
            where_parts.append("TRANSLATE(UPPER(LOGRADOURO), 'AAAAAEEEIIOOOOUUCN', 'ÁÀÂÃÄÉÊËÍÏÓÔÕÖÚÜÇÑ') LIKE ?")
            params.append(f"%{logradouro}%")
        where_clause = " WHERE " + " AND ".join(where_parts) if where_parts else ""

        # Contar total
        count_sql = f"SELECT COUNT(*) FROM AROSASSE1.CEPSGEN{where_clause}"
        pstmt_count = conn.prepareStatement(count_sql)
        for i, p in enumerate(params, start=1):
            pstmt_count.setObject(i, p)
        rs_count = pstmt_count.executeQuery()
        rs_count.next()
        total = rs_count.getInt(1)
        rs_count.close()
        pstmt_count.close()

        # Consulta paginada
        offset = (page - 1) * size
        sql = f"""
            SELECT CEP, LOGRADOURO, LOCALIDADE, NOME_MUNICIPIO, SIGLA_UF
            FROM AROSASSE1.CEPSGEN
            {where_clause}
            ORDER BY CEP
            OFFSET ? ROWS FETCH NEXT ? ROWS ONLY
        """
        params_main = params.copy()
        params_main.append(offset)
        params_main.append(size)
        pstmt = conn.prepareStatement(sql)
        pstmt.setFetchSize(2000)
        for i, p in enumerate(params_main, start=1):
            pstmt.setObject(i, p)
        rs = pstmt.executeQuery()

        # Converter resultados para lista de dicionários
        ceps = []
        while rs.next():
            ceps.append({
                'cep': str(rs.getString('CEP')).strip(),
                'logradouro': str(rs.getString('LOGRADOURO')).strip() if rs.getString('LOGRADOURO') else '',
                'localidade': str(rs.getString('LOCALIDADE')).strip() if rs.getString('LOCALIDADE') else '',
                'nome_municipio': str(rs.getString('NOME_MUNICIPIO')).strip() if rs.getString('NOME_MUNICIPIO') else '',
                'sigla_uf': str(rs.getString('SIGLA_UF')).strip() if rs.getString('SIGLA_UF') else '',
            })
        rs.close()
        pstmt.close()

        total_pages = (total + size - 1) // size if size > 0 else 0

        context = {
            'ceps': ceps,
            'page': page,
            'size': size,
            'total': total,
            'total_pages': total_pages,
            'estado': estado,
            'cidade': cidade,
            'logradouro': logradouro,
        }
        return render(request, 'pessoas/lista_ceps.html', context)

    except Exception:
        logger.exception('Erro ao listar CEPs')
        return render(request, 'pessoas/erro.html', {
            'erro': 'Não foi possível consultar os CEPs. Tente novamente.'
        })


def exibir_estabelecimento(request, cep):
    """
    Exibe o conteúdo do campo ESTABELECIMENTOS (CLOB) para um CEP específico.
    """
    from .ceps import pool

    conn = pool.get_connection()
    try:
        pstmt = conn.prepareStatement("""
            SELECT CEP, ESTABELECIMENTOS
            FROM AROSASSE1.CEPSGEN
            WHERE CEP = ?
        """)
        pstmt.setString(1, cep)
        rs = pstmt.executeQuery()
        if rs.next():
            cep_str = str(rs.getString('CEP')).strip()
            estabelecimento = rs.getString('ESTABELECIMENTOS')  # Pode ser CLOB
            if estabelecimento is not None:
                estabelecimento_str = str(estabelecimento)  # Converte para string Python
            else:
                estabelecimento_str = ''
            rs.close()
            pstmt.close()
            context = {
                'cep': cep_str,
                'estabelecimento': estabelecimento_str,
            }
            return render(request, 'pessoas/estabelecimento.html', context)
        else:
            rs.close()
            pstmt.close()
            return render(request, 'pessoas/erro.html', {'erro': 'CEP não encontrado.'})
    except Exception:
        logger.exception('Erro ao exibir estabelecimento do CEP %s', cep)
        return render(request, 'pessoas/erro.html', {
            'erro': 'Não foi possível consultar o estabelecimento. Tente novamente.'
        })


def chat_pessoas(request):
    """
    View para o chat com IA (DeepSeek) com suporte a contexto.
    """
    from .chat import processar_pergunta
    from .contexto import limpar_conversa
    from django.http import JsonResponse

    # Gerar um ID de sessão (usando a sessão do Django)
    session_id = request.session.session_key
    if not session_id:
        request.session.create()
        session_id = request.session.session_key

    if request.method == 'POST':
        pergunta = request.POST.get('pergunta', '').strip()
        acao = request.POST.get('acao', '')

        # Limpar conversa
        if acao == 'limpar':
            limpar_conversa(session_id)
            return JsonResponse({
                'success': True,
                'resposta': '🧹 Conversa limpa! Pode começar de novo.'
            })

        if not pergunta:
            return JsonResponse({
                'success': False,
                'erro': 'Digite uma pergunta.'
            })

        max_chars = limite_config('CHAT_PERGUNTA_MAX_CHARS', 500)
        if len(pergunta) > max_chars:
            return JsonResponse({
                'success': False,
                'erro': f'Pergunta muito longa (máximo de {max_chars} caracteres).'
            }, status=400)

        chave_quota = f'chat:{identidade_requisicao(request)}'
        if not consumir_quota(
                chave_quota,
                limite_config('CHAT_RATE_LIMIT', 20),
                limite_config('CHAT_RATE_WINDOW', 600)):
            logger.warning('Rate limit do chat atingido: %s', chave_quota)
            return JsonResponse({
                'success': False,
                'erro': 'Muitas perguntas em pouco tempo. Aguarde alguns minutos e tente novamente.'
            }, status=429)

        # Processar a pergunta com contexto
        resultado = processar_pergunta(pergunta, session_id)

        return JsonResponse(resultado)

    # GET - exibe a página do chat
    return render(request, 'pessoas/chat.html', {
        'max_pergunta': limite_config('CHAT_PERGUNTA_MAX_CHARS', 500),
    })


def testar_deepseek(request):
    """
    View para testar a conexão com a DeepSeek (nova API).
    """
    from django.http import JsonResponse
    from django.conf import settings
    from openai import OpenAI

    try:
        chave_quota = f'testar_deepseek:{identidade_requisicao(request)}'
        if not consumir_quota(
                chave_quota,
                limite_config('TESTAR_DEEPSEEK_RATE_LIMIT', 5),
                limite_config('TESTAR_DEEPSEEK_RATE_WINDOW', 3600)):
            logger.warning('Rate limit do testar_deepseek atingido: %s', chave_quota)
            return JsonResponse({
                'success': False,
                'erro': 'Limite de testes atingido. Tente novamente mais tarde.'
            }, status=429)

        if not settings.DEEPSEEK_API_KEY:
            return JsonResponse({
                'success': False,
                'erro': 'DEEPSEEK_API_KEY não está configurada no .env'
            })

        # Criar cliente com a nova API
        client = OpenAI(
            api_key=settings.DEEPSEEK_API_KEY,
            base_url="https://api.deepseek.com/v1",
        )

        # Fazer uma chamada de teste
        response = client.chat.completions.create(
            model="deepseek-chat",
            messages=[
                {"role": "system", "content": "Você é um assistente."},
                {"role": "user", "content": "Diga 'OK' se estiver funcionando."}
            ],
            max_tokens=10
        )

        return JsonResponse({
            'success': True,
            'resposta': response.choices[0].message.content,
            'chave_configurada': True,
            'chave_tamanho': len(settings.DEEPSEEK_API_KEY)
        })

    except Exception:
        logger.exception('Erro ao testar conexao com a DeepSeek')
        return JsonResponse({
            'success': False,
            'erro': 'Falha ao testar a conexão com a DeepSeek.',
            'chave_configurada': bool(settings.DEEPSEEK_API_KEY)
        })

def health_deep(request):
    """
    Health check profundo: testa conexao real com o AS/400.

    Usa o pool (pessoas.pool) em vez de abrir conexao nova a cada chamada.
    O pool ja valida a conexao antes de entregar (isValid), entao aqui
    basta pegar a conexao e rodar um SELECT 1.

    Devolve JSON:
      {"status": "ok", "db": "as400", "ms": 123}
      {"status": "error", "db": "as400", "erro": "..."}

    Sempre HTTP 200 (o menu le o JSON, nao o HTTP code).
    """
    from django.http import JsonResponse
    from .pool import pool

    inicio = time.monotonic()
    conn = None
    try:
        conn = pool.get_connection()

        stmt = conn.createStatement()
        rs = stmt.executeQuery("SELECT 1 FROM SYSIBM.SYSDUMMY1")
        rs.next()
        rs.close()
        stmt.close()

        ms = int((time.monotonic() - inicio) * 1000)
        return JsonResponse({'status': 'ok', 'db': 'as400', 'ms': ms})

    except Exception as exc:
        ms = int((time.monotonic() - inicio) * 1000)
        logger.warning('Health deep as400 falhou: %s', exc, exc_info=True)
        return JsonResponse({
            'status': 'error',
            'db': 'as400',
            'erro': 'Falha ao consultar o AS/400.',
            'ms': ms,
        })


class LoginViewComLimite(LoginView):
    """Login com limite simples de tentativas falhas por IP e por usuario.

    Usa o cache do Django (LocMem), sem dependencia nova. Um login bem-sucedido
    zera o contador daquele IP+usuario; bloqueios devolvem HTTP 429.
    """

    def _dados_quota(self, request):
        ip = obter_ip(request)
        username = (request.POST.get('username') or '').strip().lower()[:150]
        chave_ip = f'login:ip:{ip}'
        chave_usuario = f'login:usuario:{ip}:{username}'
        return ip, username, chave_ip, chave_usuario

    def post(self, request, *args, **kwargs):
        ip, username, chave_ip, chave_usuario = self._dados_quota(request)
        limite_usuario = limite_config('LOGIN_RATE_LIMIT', 10)
        limite_ip = limite_config('LOGIN_IP_RATE_LIMIT', 50)
        if (quota_excedida(chave_usuario, limite_usuario)
                or quota_excedida(chave_ip, limite_ip)):
            logger.warning(
                'Login bloqueado por excesso de tentativas: ip=%s usuario=%s',
                ip, username,
            )
            form = self.get_form()
            return self.render_to_response(
                self.get_context_data(
                    form=form,
                    bloqueio='Muitas tentativas de login. Aguarde alguns minutos e tente novamente.',
                ),
                status=429,
            )
        return super().post(request, *args, **kwargs)

    def form_invalid(self, form):
        request = self.request
        _, username, chave_ip, chave_usuario = self._dados_quota(request)
        janela = limite_config('LOGIN_RATE_WINDOW', 900)
        incrementar_quota(chave_ip, janela)
        if username:
            incrementar_quota(chave_usuario, janela)
        return super().form_invalid(form)

    def form_valid(self, form):
        request = self.request
        _, username, _, chave_usuario = self._dados_quota(request)
        if username:
            limpar_quota(chave_usuario)
        return super().form_valid(form)

#fim = time.time()
# print(f"Tempo total: {fim - inicio:.2f}s")
