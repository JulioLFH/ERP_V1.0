"""Configuración de Ceiba ERP — lista para desarrollo local y despliegue en la nube.

Variables de entorno (ver .env.example):
  SECRET_KEY, DEBUG, ALLOWED_HOSTS, CSRF_TRUSTED_ORIGINS, DATABASE_URL
"""
import json
import os
import sys
from pathlib import Path

import dj_database_url

BASE_DIR = Path(__file__).resolve().parent.parent

# Versión visible en el menú del usuario; actualizarla junto con CHANGELOG.md y la etiqueta de git
ERP_NOMBRE = 'Ceiba ERP'
ERP_VERSION = '1.117.59'
# franja arriba de todas las pantallas (p. ej. «Base de datos de prueba» en el ERP de pruebas); vacío = sin franja
ERP_AVISO = os.environ.get('ERP_AVISO', '').strip()[:120]

SECRET_KEY = os.environ.get('SECRET_KEY', 'dev-insegura-cambiar-en-produccion')
DEBUG = os.environ.get('DEBUG', '1') == '1'
# páginas técnicas de error de Django (rutas, código, configuración): solo si el desarrollador las pide
DEBUG_TECNICO = os.environ.get('DEBUG_TECNICO', '') == '1'

ALLOWED_HOSTS = [h.strip() for h in os.environ.get('ALLOWED_HOSTS', '*').split(',') if h.strip()]
CSRF_TRUSTED_ORIGINS = [o.strip() for o in os.environ.get('CSRF_TRUSTED_ORIGINS', '').split(',') if o.strip()]

# Railway expone el hostname público en esta variable (v1.117.47: sin Render)
for var in ('RAILWAY_PUBLIC_DOMAIN',):
    host = os.environ.get(var)
    if host:
        ALLOWED_HOSTS.append(host)
        CSRF_TRUSTED_ORIGINS.append(f'https://{host}')

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.humanize',
    'core',
    'compras',
    'ventas',
    'finanzas',
    'logistica',
    'contabilidad',
    'inventario',
    'proveedores',
    'produccion',
    'activos',
    'flota',
    'obras',
    'planillas',
    'historial',
    'calidad',
    'sst',
    'colaboracion',
    'distribucion',
    'operador_logistico',  # Go Just In Time: solo con el giro «Operador logístico»
    'asistente',
    'agentes',
    'soporte',
]

MIDDLEWARE = [
    'core.middleware.PaginasErrorMiddleware',  # 404 / 500 de Ceiba también con DEBUG (sin rutas ni datos técnicos)
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'core.acceso_ip.ControlIpMiddleware',  # solo las IP permitidas (si el control está activo) y registro de intentos
    'django.contrib.sessions.middleware.SessionMiddleware',
    'erp.empresas.EmpresaMiddleware',  # multiempresa: activa la base de la empresa de la sesión
    'core.progreso.ProgresoMiddleware',  # v1.117.56: etapas del guardado (los 3 puntitos de «Procesando…»)
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'core.middleware.SeguridadMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'core.auditoria.AuditoriaMiddleware',
    'core.politicas.PoliticasAccesoMiddleware',  # inactividad, doble factor obligatorio y contraseña vencida
    'core.middleware.AccesoModulosMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'erp.urls'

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
                'core.context_processors.empresa',
                'core.context_processors.csp',
            ],
        },
    },
]

WSGI_APPLICATION = 'erp.wsgi.application'

# SQLite en local; en la nube basta con definir DATABASE_URL (PostgreSQL)
DATABASES = {
    'default': dj_database_url.config(
        default=f'sqlite:///{BASE_DIR / "db.sqlite3"}',
        conn_max_age=600,
    )
}
# Solo para trasladar una base migrada en local a la nube (manage.py trasladar_migracion)
if os.environ.get('MIGRACION_ORIGEN'):
    DATABASES['origen'] = {'ENGINE': 'django.db.backends.sqlite3', 'NAME': os.environ['MIGRACION_ORIGEN']}

# Multiempresa (erp/empresas.py): una base de datos por empresa. EMPRESAS_EXTRA = JSON
# {"alias": {"nombre": "Razón social", "url": "postgres://…"}} o {"alias": {"nombre": "…", "base": "erp_alias"}}
# (otra base en el mismo servidor de la principal); la principal es 'default'.
# o simplemente los nombres: EMPRESAS_EXTRA = "OTRA S.A.C." (varias separadas por ';').
from erp.empresas import config_base, leer_empresas_extra  # noqa: E402

EMPRESAS = {'default': os.environ.get('EMPRESA_PRINCIPAL', 'Empresa principal')}
for _alias, _cfg in leer_empresas_extra(os.environ.get('EMPRESAS_EXTRA')).items():
    DATABASES[_alias] = config_base(_cfg, DATABASES['default'])
    EMPRESAS[_alias] = _cfg.get('nombre', _alias)
# Tickets de soporte: base CENTRAL compartida por todas las instalaciones (erp/empresas.py · EmpresaRouter). En local,
# un archivo SQLite; con PostgreSQL, la base TICKETS_BASE del mismo servidor (settings_postgres) o TICKETS_URL.
DATABASES['tickets'] = dj_database_url.parse(os.environ['TICKETS_URL'], conn_max_age=600)     if os.environ.get('TICKETS_URL') else {'ENGINE': 'django.db.backends.sqlite3', 'NAME': BASE_DIR / 'tickets.sqlite3'}
DATABASES['tickets'].setdefault('TEST', {'NAME': None} if 'sqlite' in DATABASES['tickets']['ENGINE'] else {})
# nombre de esta instalación en los tickets (cada ERP: rotonda, forward-capital…); si no, su base principal
TICKETS_INSTALACION = os.environ.get('INSTALACION', '')
# a quién avisar por correo de cada ticket nuevo o respondido por el cliente (el administrador de Ceiba)
TICKETS_AVISO = [c.strip() for c in os.environ.get('TICKETS_AVISO', os.environ.get('CORREO_INSTALACION', '')).split(',')
                 if c.strip()]
# v1.117.0: token de Decolecta compartido por todos los Ceiba ERP (lo guarda el panel de servicios :4321)
TOKENS_COMPARTIDOS = os.environ.get('CEIBA_TOKENS_COMPARTIDOS', '' if 'test' in sys.argv[1:2] else str(
    Path(r'C:\Users\Administrator\Desktop\Ceiba_Servicios') / 'compartido.json'))
MONITOREO_SINCRONO = 'test' in sys.argv[1:2]  # en las pruebas el aviso de errores no usa otro hilo
if 'test' in sys.argv[1:2]:  # una segunda empresa para las pruebas de multiempresa
    DATABASES.setdefault('empresa2', {'ENGINE': 'django.db.backends.sqlite3', 'NAME': BASE_DIR / 'empresa2.sqlite3',
                                      'TEST': {'NAME': None}})
    EMPRESAS.setdefault('empresa2', 'Empresa de prueba 2')
DATABASE_ROUTERS = ['erp.empresas.EmpresaRouter']
CACHES = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
                      'KEY_FUNCTION': 'erp.empresas.clave_cache'}}

# política de contraseñas de Ajustes › Empresa (largo, mayúsculas, números, símbolos y sin repetir las últimas)
AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'core.politicas.PoliticaClaveValidator'},
]

LANGUAGE_CODE = 'es'
FORMAT_MODULE_PATH = ['erp.formatos']  # punto decimal y coma de miles (formato Perú)
TIME_ZONE = 'America/Lima'
USE_I18N = True
USE_TZ = True

STATIC_URL = 'static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
STATICFILES_DIRS = [BASE_DIR / 'static']
STORAGES = {
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage' if DEBUG
                    else 'whitenoise.storage.CompressedManifestStaticFilesStorage'},
}

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# Errores y avisos: a la consola y a logs/errores.log (rota cada 5 MB, guarda 10 archivos). Además, cada error
# 500 queda como incidencia en Ajustes › Incidencias y se avisa por correo (core/monitoreo.py).
CARPETA_LOGS = Path(os.environ.get('CARPETA_LOGS', BASE_DIR / 'logs'))
CARPETA_LOGS.mkdir(parents=True, exist_ok=True)
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {'detalle': {'format': '{asctime} {levelname} {name} {message}', 'style': '{'}},
    'handlers': {
        'consola': {'class': 'logging.StreamHandler', 'level': 'WARNING'},
        'archivo': {'class': 'logging.handlers.RotatingFileHandler', 'level': 'WARNING', 'formatter': 'detalle',
                    'filename': CARPETA_LOGS / 'errores.log', 'maxBytes': 5 * 1024 * 1024, 'backupCount': 10,
                    'encoding': 'utf-8', 'delay': True},
    },
    'root': {'handlers': ['consola', 'archivo'], 'level': 'WARNING'},
    'loggers': {'django.request': {'handlers': ['consola', 'archivo'], 'level': 'ERROR', 'propagate': False}},
}

LOGIN_URL = 'login'
LOGIN_REDIRECT_URL = 'home'
LOGOUT_REDIRECT_URL = 'login'

if not DEBUG:
    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
    # COOKIES_SEGURAS=0 solo para un servidor propio sin certificado (http): si no, el inicio de sesión no funciona
    SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = os.environ.get('COOKIES_SEGURAS', '1') == '1'
    # HSTS: el navegador solo usa HTTPS con el sistema durante un año
    SECURE_SSL_REDIRECT = os.environ.get('SECURE_SSL_REDIRECT', '1') == '1'
    SECURE_HSTS_SECONDS = int(os.environ.get('SECURE_HSTS_SECONDS', '31536000'))
    SECURE_HSTS_INCLUDE_SUBDOMAINS = False  # el dominio de Render es compartido
    SECURE_REFERRER_POLICY = 'same-origin'
    SECURE_CROSS_ORIGIN_OPENER_POLICY = 'same-origin'
elif os.environ.get('COOKIES_SEGURAS') == '1':
    # SEG-09: instalación local servida por HTTPS (proxy o certificado propio) con DEBUG: cookies solo por HTTPS
    SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = True
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = CSRF_COOKIE_SAMESITE = 'Lax'

# Política de seguridad de contenido (CSP): solo recursos propios y los CDN que usan las pantallas. SEG-09: sin
# 'unsafe-inline' en los scripts: cada <script> propio lleva el nonce de la petición ({nonce}, core.middleware) y
# las acciones de los botones van en static/js/app.js (atributos data-*, sin onclick)
CONTENT_SECURITY_POLICY = '; '.join([
    "default-src 'self'",
    "script-src 'self' 'nonce-{nonce}' https://cdn.jsdelivr.net https://cdnjs.cloudflare.com",
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com",
    "font-src 'self' data: https://cdn.jsdelivr.net https://fonts.gstatic.com",
    "img-src 'self' data: blob:",
    "connect-src 'self'",
    "frame-ancestors 'none'",
    "form-action 'self'",
    "base-uri 'self'",
    "object-src 'none'",
])

# Panel de administración de Django: en producción solo existe si se define ADMIN_URL (una ruta difícil de
# adivinar) y solo lo abren superusuarios desde las IP de ADMIN_IPS (separadas por coma; vacío = cualquiera)
ADMIN_URL = os.environ.get('ADMIN_URL', 'admin/' if DEBUG else '').strip().strip('/')
ADMIN_IPS = [ip.strip() for ip in os.environ.get('ADMIN_IPS', '').split(',') if ip.strip()]
