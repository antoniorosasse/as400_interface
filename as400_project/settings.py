# Django settings for as400_project project.
import os
import sys
from pathlib import Path
from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
LOG_DIR = BASE_DIR / 'logs'
LOG_DIR.mkdir(exist_ok=True)

# Carregar variáveis do .env
load_dotenv(BASE_DIR / '.env')

# ==================== SEGURANÇA ====================
# Sem valor padrao de proposito: com um default publico o app sobe normal e a
# chave fica no git, o que permite forjar sessao e token CSRF sem ninguem ver.
SECRET_KEY = os.getenv('SECRET_KEY')
if not SECRET_KEY:
    raise ImproperlyConfigured(
        'SECRET_KEY nao definida. Copie .env.example para .env e preencha '
        'SECRET_KEY com uma chave longa e aleatoria.'
    )
DEBUG = os.getenv('DEBUG', 'False') == 'True'
ALLOWED_HOSTS = os.getenv('ALLOWED_HOSTS', '').split(',')

# ==================== APPS ====================
INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'pessoas',
]

# ==================== MIDDLEWARE ====================
MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'as400_project.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                # Portfolio (arosasse.tec.br): usado pela marca e pelo item
                # Inicio de pessoas/base.html.
                'pessoas.context_processors.links_do_site',
            ],
        },
    },
]

WSGI_APPLICATION = 'as400_project.wsgi.application'

# ==================== BANCO DE DADOS (SQLite para sessões) ====================
DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': BASE_DIR / 'db.sqlite3',
    }
}

# ==================== BANCO DE USUARIOS (cnpj_interface) ====================
# Fonte unica da senha: auth_user do Postgres do cnpj_interface. O sqlite
# local continua guardando sessao, admin log e o espelho dos usuarios (User),
# para o admin e as permissoes seguirem funcionando. A validacao e' feita por
# pessoas/auth_backend.py, que so' LE o Postgres (role com SELECT em auth_user).
#
# Sem USUARIOS_DB_NAME o alias nao existe e o login usa so' o espelho local
# (modo degradado: dev sem Postgres, ou servidor ainda sem a variavel).
USUARIOS_DB_NAME = os.getenv('USUARIOS_DB_NAME', '').strip()

# Durante `manage.py test` o alias nao e' criado: os testes nao devem tocar no
# Postgres (o backend e' mockado) e o runner nao cria banco de teste extra.
RODANDO_TESTES = 'test' in sys.argv

if USUARIOS_DB_NAME and not RODANDO_TESTES:
    DATABASES['usuarios'] = {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': USUARIOS_DB_NAME,
        'USER': os.getenv('USUARIOS_DB_USER', ''),
        'PASSWORD': os.getenv('USUARIOS_DB_PASSWORD', ''),
        'HOST': os.getenv('USUARIOS_DB_HOST', 'localhost'),
        'PORT': os.getenv('USUARIOS_DB_PORT', '5432'),
        # Falha rapido: Postgres fora do ar cai no espelho local sem travar.
        'OPTIONS': {'connect_timeout': 4},
    }

AUTHENTICATION_BACKENDS = [
    # ModelBackend por baixo (permissoes do admin); authenticate() sobrescrito
    # para validar no cnpj_interface. O ModelBackend "puro" nao entra na lista:
    # com ele, uma senha antiga do espelho local continuaria entrando depois de
    # a senha ser trocada no cnpj.
    'pessoas.auth_backend.BackendCnpjPostgres',
]

# ==================== VALIDAÇÃO DE SENHA ====================
AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

# ==================== AUTENTICACAO ====================
# Telas de pessoas (listagem, detalhe, criacao, edicao, exclusao, exportacao
# e API) exigem login. A tela de login e a do sistema (registration/login.html),
# que aceita qualquer usuario ativo -- o /admin/login/ so aceita is_staff.
# CEP, estabelecimento e health continuam publicos (monitoracao).
LOGIN_URL = '/accounts/login/'
LOGIN_REDIRECT_URL = '/'
LOGOUT_REDIRECT_URL = '/accounts/login/'

# ==================== LINKS DO SITE ====================
# A marca e o item "Inicio" do menu levam ao portfolio (arosasse.tec.br); a
# lista de pessoas continua no item "Pessoas" (home). Vazio = padrao por
# ambiente, resolvido em pessoas/context_processors.py: dev
# http://<host>:8000/menu/ e producao https://arosasse.tec.br/.
PORTFOLIO_URL = os.getenv('PORTFOLIO_URL', '').strip()

# ==================== INTERNACIONALIZAÇÃO ====================
LANGUAGE_CODE = 'pt-br'
TIME_ZONE = 'America/Sao_Paulo'
USE_I18N = True
USE_TZ = True

#SCRIPT_NAME_PREFIX = os.getenv('SCRIPT_NAME_PREFIX', '').strip('/')

#if SCRIPT_NAME_PREFIX:
#    FORCE_SCRIPT_NAME = f'/{SCRIPT_NAME_PREFIX}'
#    STATIC_URL = f'/{SCRIPT_NAME_PREFIX}/static/'
#    MEDIA_URL  = f'/{SCRIPT_NAME_PREFIX}/media/'
#    CSRF_COOKIE_PATH    = f'/{SCRIPT_NAME_PREFIX}'
#    SESSION_COOKIE_PATH = f'/{SCRIPT_NAME_PREFIX}'
#    USE_X_FORWARDED_HOST = True
#    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
#else:
#    FORCE_SCRIPT_NAME = None
#    STATIC_URL = '/static/'
#    MEDIA_URL  = '/media/'

# ==================== SUBPATH (sempre raiz agora) ====================
# Estamos usando subdomínios, então não precisamos de FORCE_SCRIPT_NAME.
FORCE_SCRIPT_NAME = None
STATIC_URL = '/static/'
MEDIA_URL  = '/media/'

# Proxy HTTPS atrás do Nginx
USE_X_FORWARDED_HOST = True
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')


# ==================== ARQUIVOS ESTÁTICOS ====================
#STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'

# ==================== CACHE (em memória, suficiente para testes) ====================
CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'as400-cache',
        'TIMEOUT': 300,
        'OPTIONS': {'MAX_ENTRIES': 1000},
    }
}

# ==================== LOGS ====================
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'detalhado': {
            'format': '{asctime} {levelname} {name} {message}',
            'style': '{',
            'datefmt': '%Y-%m-%d %H:%M:%S',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'detalhado',
        },
        'file': {
            'level': 'ERROR',
            'class': 'logging.FileHandler',
            'filename': str(LOG_DIR / 'django_errors.log'),
            'formatter': 'detalhado',
        },
    },
    'loggers': {
        'django': {
            'handlers': ['file', 'console'],
            'level': 'ERROR',
            'propagate': True,
        },
        # Host invalido (scanner/GPTBot) e ruido: vai so para o console e
        # nunca para django_errors.log. A origem e cortada no nginx, no
        # server block 00-default (return 444 / ssl_reject_handshake).
        'django.security.DisallowedHost': {
            'handlers': ['console'],
            'level': 'ERROR',
            'propagate': False,
        },
        'pessoas': {
            'handlers': ['file', 'console'],
            'level': 'INFO',
            'propagate': True,
        },
    },
}

# ==================== VARIÁVEIS DO AS/400 ====================
AS400_HOST = os.getenv('AS400_HOST')
AS400_USER = os.getenv('AS400_USER')
AS400_PASSWORD = os.getenv('AS400_PASSWORD')
AS400_LIBRARY = os.getenv('AS400_LIBRARY')

# ==================== UPLOAD ====================
DATA_UPLOAD_MAX_MEMORY_SIZE = 1024 * 1024 * 100  # 100 MB
# ==================== DEEPSEEK ====================
DEEPSEEK_API_KEY = os.getenv('DEEPSEEK_API_KEY', '')
