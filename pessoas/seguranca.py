# pessoas/seguranca.py
# Helpers puros de hardening: mascaramento de PII, parsing seguro de
# parametros, validacao de redirect e quota simples no cache do Django.
import logging
import re

from django.conf import settings
from django.core.cache import cache
from django.utils.http import url_has_allowed_host_and_scheme

logger = logging.getLogger(__name__)


# ==================== PII ====================
def mascarar_cpf(valor):
    """Devolve o CPF mascarado (nunca os 11 digitos completos)."""
    if valor is None:
        return '-'
    texto = str(valor).strip()
    if not texto:
        return '-'
    digitos = re.sub(r'\D', '', texto)
    if len(digitos) == 11:
        return f'***.***.{digitos[6:9]}-**'
    return '***.***.***-**'


def mascarar_email(valor):
    """Devolve o e-mail mascarado (ex.: j***@exemplo.com)."""
    if valor is None:
        return '-'
    texto = str(valor).strip()
    if not texto:
        return '-'
    if '@' not in texto:
        return '***'
    local, dominio = texto.split('@', 1)
    if not local or not dominio:
        return '***'
    return f'{local[0]}***@{dominio}'


def mascarar_telefone(valor):
    """Devolve o telefone mascarado, mantendo apenas os 2 ultimos digitos."""
    if valor is None:
        return '-'
    texto = str(valor).strip()
    if not texto:
        return '-'
    digitos = re.sub(r'\D', '', texto)
    if len(digitos) < 2:
        return '***'
    return f'(**) *****-**{digitos[-2:]}'


def mascarar_pessoa_lista(pessoa):
    """Copia um registro de pessoa mascarando CPF, e-mail e telefone."""
    if not isinstance(pessoa, dict):
        return pessoa
    mascarada = dict(pessoa)
    if 'cpf' in mascarada:
        mascarada['cpf'] = mascarar_cpf(mascarada.get('cpf'))
    if 'email' in mascarada:
        mascarada['email'] = mascarar_email(mascarada.get('email'))
    if 'telefone' in mascarada:
        mascarada['telefone'] = mascarar_telefone(mascarada.get('telefone'))
    return mascarada


# ==================== PARAMETROS ====================
def parse_int_param(valor, padrao, minimo=None, maximo=None):
    """Converte parametro inteiro com fallback seguro (sem levantar erro).

    Valor ausente/invalido ou abaixo de `minimo` devolve `padrao`; valor acima
    de `maximo` e' limitado a `maximo`.
    """
    try:
        numero = int(str(valor).strip())
    except (TypeError, ValueError):
        return padrao
    if minimo is not None and numero < minimo:
        return padrao
    if maximo is not None and numero > maximo:
        return maximo
    return numero


def next_seguro(request, valor, padrao=''):
    """So aceita `next` relativo ou do mesmo host (evita open redirect)."""
    if not valor:
        return padrao
    alvo = str(valor).strip()
    if not alvo:
        return padrao
    try:
        permitido = url_has_allowed_host_and_scheme(
            alvo,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        )
    except Exception:
        permitido = False
    return alvo if permitido else padrao


# ==================== IDENTIDADE / QUOTA ====================
def obter_ip(request):
    """IP do cliente, respeitando o X-Forwarded-For do nginx quando presente."""
    encaminhado = request.META.get('HTTP_X_FORWARDED_FOR', '')
    if encaminhado:
        primeiro = encaminhado.split(',')[0].strip()
        if primeiro:
            return primeiro
    return request.META.get('REMOTE_ADDR', 'desconhecido') or 'desconhecido'


def identidade_requisicao(request):
    """Chave de identidade: usuario autenticado ou IP do cliente."""
    usuario = getattr(request, 'user', None)
    if usuario is not None and getattr(usuario, 'is_authenticated', False):
        return f'user:{usuario.pk}'
    return f'ip:{obter_ip(request)}'


def descricao_usuario(request):
    """Nome seguro para log de auditoria (nunca senha/token)."""
    usuario = getattr(request, 'user', None)
    if usuario is not None and getattr(usuario, 'is_authenticated', False):
        return getattr(usuario, 'username', '') or f'id:{usuario.pk}'
    return 'anonimo'


def incrementar_quota(chave, janela):
    """Incrementa o contador da chave dentro da janela; devolve o total."""
    janela = max(1, int(janela))
    try:
        criado = cache.add(chave, 1, timeout=janela)
        if criado:
            return 1
        try:
            return cache.incr(chave)
        except ValueError:
            # Chave expirou entre add e incr: recomeca a contagem.
            cache.set(chave, 1, timeout=janela)
            return 1
    except Exception as exc:
        # Cache indisponivel nao deve derrubar a tela; registra e libera.
        logger.warning('Falha no cache de quota (%s): %s', chave, exc)
        return 0


def consumir_quota(chave, limite, janela):
    """Consome uma unidade se ainda houver limite; devolve True/False."""
    try:
        limite = int(limite)
    except (TypeError, ValueError):
        limite = 0
    if limite <= 0:
        return True
    atual = incrementar_quota(chave, janela)
    if atual == 0:
        return True
    return atual <= limite


def quota_excedida(chave, limite):
    """Consulta se a chave ja atingiu o limite, sem incrementar."""
    try:
        limite = int(limite)
    except (TypeError, ValueError):
        limite = 0
    if limite <= 0:
        return False
    try:
        atual = cache.get(chave, 0) or 0
    except Exception:
        return False
    return atual >= limite


def limpar_quota(chave):
    """Zera o contador de uma chave (ex.: login bem-sucedido)."""
    try:
        cache.delete(chave)
    except Exception:
        pass


def limite_config(nome, padrao):
    """Le um limite inteiro de settings com fallback."""
    try:
        return int(getattr(settings, nome, padrao))
    except (TypeError, ValueError):
        return padrao
