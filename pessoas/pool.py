# pool.py
# Gerencia conexoes JDBC com o AS400, uma por thread, com validacao antes de entregar.
import logging
import threading
import time
from typing import Any

from .as400_conn import get_connection

logger = logging.getLogger(__name__)


class ConnectionPool:
    """
    Pool de conexoes JDBC com o AS400, uma conexao por thread.

    A conexao JDBC nao pode ser usada por duas threads ao mesmo tempo (o
    gunicorn roda com --threads 2 em cada worker). Em vez de compartilhar um
    unico Connection global, cada thread guarda a sua propria conexao em
    threading.local: assim `get_connection()` continua compativel com todo o
    codigo existente (que nao devolve a conexao ao pool), sem lock global e
    sem risco de duas threads usarem o mesmo Statement/ResultSet.

    O custo fica limitado ao numero de threads do gunicorn (workers * threads,
    ex.: 3 * 2 = 6 conexoes), pequeno frente a cota do pub400.

    `conn` guarda um java.sql.Connection (objeto JPype) ou None enquanto nada
    foi aberto. Vem anotado como Any porque as classes JDBC so existem dentro
    da JVM: sem a anotacao o Pylance infere "None" a partir do `self.conn =
    None` e acusa reportOptionalMemberAccess em todo `conn.createStatement()`
    / `prepareStatement()` do projeto.
    """

    def __init__(self, max_age=300, valid_timeout=2):
        self.max_age = max_age
        self.valid_timeout = valid_timeout
        self._local = threading.local()

    def _conn_atual(self) -> Any:
        return getattr(self._local, 'conn', None)

    def _set_conn(self, conn: Any) -> None:
        self._local.conn = conn

    def _last_used_atual(self) -> float:
        return getattr(self._local, 'last_used', 0)

    def _set_last_used(self, valor: float) -> None:
        self._local.last_used = valor

    def _fechar_atual(self) -> None:
        conn = self._conn_atual()
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        self._set_conn(None)

    def _criar_nova(self) -> None:
        self._fechar_atual()
        self._set_conn(get_connection())
        self._set_last_used(time.time())

    def get_connection(self) -> Any:
        now = time.time()
        conn = self._conn_atual()

        # 1) Sem conexao nesta thread ou passou do max_age -> cria nova
        if conn is None or (now - self._last_used_atual()) > self.max_age:
            self._criar_nova()
            return self._conn_atual()

        # 2) Conexao "velha" mas dentro do max_age -> valida antes de entregar
        try:
            if not conn.isValid(self.valid_timeout):
                logger.info("Conexao AS/400 invalida, recriando.")
                self._criar_nova()
        except Exception as exc:
            logger.warning("Erro ao validar conexao AS/400 (%s), recriando.", exc)
            self._criar_nova()

        self._set_last_used(now)
        return self._conn_atual()

    def fechar(self) -> None:
        """Fecha a conexao atual desta thread (usado em shutdown / testes)."""
        self._fechar_atual()


pool = ConnectionPool(max_age=300)
