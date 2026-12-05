"""Ceiba ERP sobre PostgreSQL local (el mismo motor que se usará en el servidor).

    python manage.py runserver 8001 --settings=erp.settings_postgres

Los datos de conexión se leen de las variables de entorno o del archivo local `.env.postgres` (no se sube al
repositorio). Cada empresa tiene su propia base en el mismo servidor PostgreSQL:
    default  -> ceiba_principal      (PG_BASE_PRINCIPAL)
    empresa2 -> ceiba_empresa2       (PG_BASE_EMPRESA2)
Guía completa: docs/POSTGRESQL.md
"""
import os

from .settings import *  # noqa: F401,F403
from .settings import BASE_DIR


def _leer_env(ruta):
    datos = {}
    if ruta.exists():
        for linea in ruta.read_text(encoding='utf-8').splitlines():
            linea = linea.strip()
            if linea and not linea.startswith('#') and '=' in linea:
                clave, valor = linea.split('=', 1)
                datos[clave.strip()] = valor.strip()
    return datos


_ENV = _leer_env(BASE_DIR / '.env.postgres')


def _dato(clave, defecto=''):
    return os.environ.get(clave) or _ENV.get(clave) or defecto


def _llave_instalacion():
    """SECRET_KEY de esta instalación (v1.115): la del proceso, la de .env.postgres o la de .env.clave. Antes solo se
    leía del proceso: un comando ejecutado a mano o por una tarea, sin esa variable, trabajaba sobre la base real con
    la llave de desarrollo, y lo que guardaba cifrado (claves SOL, client_secret del SIRE...) la instalación ya no lo
    podía leer y terminaba «borrándose» al volver a guardar."""
    llave = _dato('SECRET_KEY')
    if not llave and (BASE_DIR / '.env.clave').exists():
        llave = (BASE_DIR / '.env.clave').read_text(encoding='utf-8-sig').strip()
    if not llave and 'test' not in __import__('sys').argv[1:2]:
        from django.core.exceptions import ImproperlyConfigured
        raise ImproperlyConfigured('Falta SECRET_KEY de la instalación (variable SECRET_KEY, .env.postgres o '
                                   '.env.clave): sin ella las claves guardadas cifradas no se pueden leer.')
    return llave or SECRET_KEY  # noqa: F405 (pruebas: la de settings)


SECRET_KEY = _llave_instalacion()


_CONEXION = {
    'ENGINE': 'django.db.backends.postgresql',
    'USER': _dato('PG_USUARIO', 'ceiba'),
    'PASSWORD': _dato('PG_CLAVE'),
    'HOST': _dato('PG_HOST', '127.0.0.1'),
    'PORT': _dato('PG_PUERTO', '5432'),
    # conexión persistente por hilo: en un PostgreSQL local, 10 minutos (más rápido). En uno remoto compartido por
    # varias instalaciones, 0 = cada pedido abre su conexión y la cierra al terminar, porque las persistentes (una por
    # hilo y por base, aunque el hilo no atienda) agotaban max_connections del servidor. PG_CONN_MAX_AGE la fija.
    'CONN_MAX_AGE': int(_dato('PG_CONN_MAX_AGE') or (600 if _dato('PG_HOST', '127.0.0.1') in ('127.0.0.1', 'localhost')
                                                     else 0)),
    'CONN_HEALTH_CHECKS': True,
}


def _pool():
    """v1.117.57: con la base en otro servidor, abrir la conexión (red + SSL + usuario) tomaba ~70 ms en CADA pedido
    (y guardar son dos: el envío y la página que se abre después), mientras que guardar en sí tomaba ~30 ms. Un pool
    por proceso reutiliza las conexiones ya abiertas: se piden prestadas al empezar el pedido y se devuelven al
    terminar. Queda 1 abierta por base y proceso (min_size), sube hasta PG_POOL_MAX con varios pedidos a la vez y las
    que sobran se cierran a los 5 minutos sin uso (max_idle), así no se agota max_connections del servidor como con
    las persistentes por hilo. Antes de prestar una se comprueba que siga viva. PG_POOL=0 lo desactiva."""
    import sys
    if (_dato('PG_POOL', '1') == '0' or 'test' in sys.argv[1:2] or _dato('PG_CONN_MAX_AGE')
            or _CONEXION['HOST'] in ('127.0.0.1', 'localhost')):
        return None
    try:
        import psycopg_pool  # noqa: F401
    except ImportError:  # librería aún no instalada en el .venv: como antes (una conexión por pedido)
        return None
    # la comprobación de que siga viva la agrega Django por CONN_HEALTH_CHECKS
    return {'min_size': 1, 'max_size': int(_dato('PG_POOL_MAX', '6')), 'max_idle': 300, 'timeout': 30}


if _pool():
    _CONEXION.update(CONN_MAX_AGE=0, OPTIONS={'pool': _pool()})  # con pool, Django exige CONN_MAX_AGE=0
DATABASES = {'default': {**_CONEXION, 'NAME': _dato('PG_BASE_PRINCIPAL', 'ceiba_principal')},
             # tickets de soporte: base central del mismo servidor, compartida por todas las instalaciones
             'tickets': {**_CONEXION, 'NAME': _dato('TICKETS_BASE', 'ceiba_tickets')}}
if 'test' in __import__('sys').argv[1:2]:  # las pruebas no tocan la base central: usan una de prueba
    DATABASES['tickets'] = {'ENGINE': 'django.db.backends.sqlite3', 'NAME': BASE_DIR / 'tickets.sqlite3',
                            'TEST': {'NAME': None}}
TICKETS_INSTALACION = _dato('INSTALACION') or DATABASES['default']['NAME']
EMPRESAS = {'default': os.environ.get('EMPRESA_PRINCIPAL', 'Empresa principal')}
# segunda empresa configurada a mano (PG_BASE_EMPRESA2=- para una instalación sin ella; las demás empresas se crean
# desde el Panel del grupo). Las pruebas siempre la usan.
_EMPRESA2 = _dato('PG_BASE_EMPRESA2', 'ceiba_empresa2')
_SIN_EMPRESA2 = _EMPRESA2.lower() in ('-', 'ninguna')
if not _SIN_EMPRESA2 or 'test' in __import__('sys').argv[1:2]:
    DATABASES['empresa2'] = {**_CONEXION, 'NAME': 'ceiba_empresa2' if _SIN_EMPRESA2 else _EMPRESA2}
    EMPRESAS['empresa2'] = 'SEGUNDA EMPRESA'


def _empresas_registradas():
    """Empresas creadas desde el sistema (Ajustes › Empresas del grupo): así migrate y los comandos las conocen."""
    import sys
    if 'test' in sys.argv[1:2]:
        return []
    try:
        import psycopg
        with psycopg.connect(dbname=DATABASES['default']['NAME'], user=_CONEXION['USER'],
                             password=_CONEXION['PASSWORD'], host=_CONEXION['HOST'], port=_CONEXION['PORT'],
                             connect_timeout=3) as conexion:
            return conexion.execute("SELECT alias, base, razon_social FROM core_empresagrupo "
                                    "WHERE estado NOT IN ('ERROR', 'INACTIVA')").fetchall()
    except Exception:  # sin servidor o sin la tabla todavía: solo las empresas configuradas
        return []


for _alias, _base, _nombre in _empresas_registradas():
    DATABASES.setdefault(_alias, {**_CONEXION, 'NAME': _base})
    EMPRESAS.setdefault(_alias, _nombre)
# detrás de IIS (proxy en el mismo servidor): el dominio real llega en X-Forwarded-Host y el protocolo en
# X-Forwarded-Proto (https/http). Sin esto los enlaces que se arman para los correos (recuperar contraseña, clave de
# instalación) salen con 127.0.0.1:<puerto>. PROXY_IIS=0 lo desactiva (instalación sin IIS delante).
if _dato('PROXY_IIS', '1') == '1':
    USE_X_FORWARDED_HOST = True
    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
# dominio público detrás de un proxy (p. ej. Cloudflare): sin esto el login responde «La verificación CSRF ha
# fallado», porque la petición llega al servidor por http o con otro Host. Separados por coma, con https://
CSRF_TRUSTED_ORIGINS = list(dict.fromkeys(
    [*CSRF_TRUSTED_ORIGINS, *(o.strip() for o in _dato('CSRF_TRUSTED_ORIGINS').split(',') if o.strip())]))
# cada instalación con su propia cookie (PG_COOKIE): dos copias del sistema en el mismo equipo no cruzan sesiones
_COOKIE = _dato('PG_COOKIE', 'ceiba_pg')
SESSION_COOKIE_NAME = f'{_COOKIE}_sesion'  # no se mezcla con las sesiones de las bases SQLite
CSRF_COOKIE_NAME = f'{_COOKIE}_csrf'
# caché compartida por los procesos del servidor (servir.py atiende con varios): el inicio de sesión corporativo,
# los tokens de SUNAT, los avisos de envío repetido y los límites de intentos valen igual en todos. Una carpeta por
# instalación (PG_COOKIE), como las cookies. v1.117.62: CacheArchivos reintenta si Windows tiene el archivo bloqueado
# por otro proceso (PermissionError en /progreso/) en lugar de dar error 500.
CACHES = {'default': {'BACKEND': 'erp.cache_archivos.CacheArchivos',
                      'LOCATION': str(BASE_DIR / '.cache_ceiba' / (
                          'pruebas' if 'test' in __import__('sys').argv[1:2] else _COOKIE)),
                      'KEY_FUNCTION': 'erp.empresas.clave_cache',
                      'OPTIONS': {'MAX_ENTRIES': 20000}}}
