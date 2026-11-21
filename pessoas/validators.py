import re

def limpar_telefone(telefone):
    """Remove caracteres não numéricos e limita a 15 dígitos."""
    if not telefone:
        return ''
    telefone = re.sub(r'\D', '', telefone)  # remove tudo que não é dígito
    return telefone[:15]  # máximo 15 caracteres

def limpar_cep(cep):
    """Remove caracteres não numéricos e limita a 8 dígitos."""
    if not cep:
        return ''
    cep = re.sub(r'\D', '', cep)
    return cep[:8]

def limpar_estado(estado):
    """Converte para maiúsculas e remove espaços."""
    if not estado:
        return ''
    return estado.strip().upper()[:2]

def validar_cpf(cpf):
    """Valida se CPF tem 11 dígitos (apenas números)."""
    if not cpf:
        return False
    cpf = re.sub(r'\D', '', cpf)
    return len(cpf) == 11

def validar_email(email):
    """Valida formato básico de email."""
    if not email:
        return True  # opcional, pode ser vazio
    pattern = r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$'
    return re.match(pattern, email) is not None
# pessoas/validators.py (adicione no final)
from .ceps import buscar_cep
from django.core.exceptions import ValidationError

def validar_cep_existe(cep):
    """
    Valida se o CEP existe na tabela CEPSGEN.
    Retorna os dados do CEP se existir, ou levanta ValidationError.
    """
    dados = buscar_cep(cep)
    if dados is None:
        raise ValidationError("CEP não encontrado na base de dados. Verifique o número informado.")
    return dados


# ==================== VALIDACAO DE SQL (chat) ====================
# O chat roda o SQL gerado pelo LLM na MESMA conexao do pool usada pelos
# INSERT/UPDATE de views.py, ou seja, com as credenciais de escrita do ERP.
# O guard antigo (startswith('SELECT')) aceitava qualquer tabela: bastava a
# pergunta mandar o modelo consultar outra tabela para ler o que nenhuma tela
# do app mostra. Aqui o SQL so passa se for um SELECT sobre PESSOAS/CEPSGEN.
TABELAS_PERMITIDAS = ('PESSOAS', 'CEPSGEN')
SCHEMA_PERMITIDO = 'AROSASSE1'

_RE_TABELA = re.compile(r'\b(?:FROM|JOIN)\s+([A-Z0-9_$.]+)', re.IGNORECASE)
_RE_COMENTARIO = re.compile(r'--[^\n]*|/\*.*?\*/', re.DOTALL)


def tabela_permitida(nome):
    """Aceita PESSOAS / CEPSGEN, com ou sem o schema AROSASSE1 na frente."""
    partes = [p for p in nome.replace('"', '').upper().split('.') if p]
    if not partes or len(partes) > 2:
        return False
    if partes[-1] not in TABELAS_PERMITIDAS:
        return False
    if len(partes) == 2 and partes[0] != SCHEMA_PERMITIDO:
        return False
    return True


def validar_sql_gerado(sql):
    """Valida o SQL gerado pelo LLM antes de executar no AS/400.

    Devolve (sql_limpo, None) quando pode executar, ou (None, motivo) quando
    recusa. Remove comentarios e o ';' final antes de conferir, senao um
    comentario esconderia a tabela de verdade (ex.: UNION com outra tabela).
    """
    if not sql or not sql.strip():
        return None, 'SQL vazio'
    corpo = _RE_COMENTARIO.sub(' ', sql).strip().rstrip(';').strip()
    if not corpo:
        return None, 'SQL vazio'
    if ';' in corpo:
        return None, 'mais de um comando na mesma consulta'
    if corpo.split(None, 1)[0].upper() != 'SELECT':
        return None, 'a consulta precisa comecar com SELECT'
    for tabela in _RE_TABELA.findall(corpo):
        if not tabela_permitida(tabela):
            return None, 'tabela nao permitida: {}'.format(tabela)
    return corpo, None