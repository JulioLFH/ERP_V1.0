"""Caché en archivos tolerante al bloqueo de Windows (v1.117.62).

Con varios procesos del servidor (servir.py), uno puede estar reemplazando o borrando un archivo de la caché justo
cuando otro lo abre: en Windows eso da PermissionError [Errno 13] por un instante (lo vimos en /progreso/, que se
consulta cada segundo). FileBasedCache de Django solo tolera FileNotFoundError; aquí se reintenta unas veces con una
espera corta y, si sigue bloqueado, se trata como si la clave no estuviera (get) o se omite la escritura (set): una
caché nunca debe tumbar la página.
"""
import logging
import os
import pickle
import tempfile
import time
import zlib

from django.core.cache.backends.base import DEFAULT_TIMEOUT
from django.core.cache.backends.filebased import FileBasedCache

log = logging.getLogger(__name__)

REINTENTOS = 5
ESPERA = 0.02  # segundos; crece con cada intento (0.02, 0.04, 0.06…)
_ILEGIBLE = (EOFError, pickle.UnpicklingError, zlib.error)


def _reintentar(funcion, si_falla):
    for intento in range(REINTENTOS):
        try:
            return funcion()
        except PermissionError:
            if intento + 1 < REINTENTOS:
                time.sleep(ESPERA * (intento + 1))
    log.warning('Caché en archivos bloqueada tras %s intentos; se sigue sin ella.', REINTENTOS)
    return si_falla


class CacheArchivos(FileBasedCache):

    def get(self, key, default=None, version=None):
        def leer():
            try:
                return super(CacheArchivos, self).get(key, default, version)
            except _ILEGIBLE:  # archivo a medio escribir por otro proceso
                return default
        return _reintentar(leer, default)

    def set(self, key, value, timeout=DEFAULT_TIMEOUT, version=None):
        # Django mueve el temporal con file_move_safe, que en Windows (destino existente) copia y luego copystat: con
        # otro proceso reemplazando el mismo archivo falla con FileNotFoundError/PermissionError. os.replace es atómico
        # y reemplaza el destino; si otro proceso lo tiene abierto, se reintenta.
        self._createdir()
        fname = self._key_to_file(key, version)
        self._cull()
        fd, tmp_path = tempfile.mkstemp(dir=self._dir)
        movido = False
        try:
            with open(fd, 'wb') as f:
                self._write_content(f, timeout, value)
            movido = _reintentar(lambda: os.replace(tmp_path, fname) or True, False)
        finally:
            if not movido:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    def has_key(self, key, version=None):
        def ver():
            try:
                return super(CacheArchivos, self).has_key(key, version)
            except _ILEGIBLE:
                return False
        return _reintentar(ver, False)

    def touch(self, key, timeout=DEFAULT_TIMEOUT, version=None):
        return _reintentar(lambda: super(CacheArchivos, self).touch(key, timeout, version), False)

    def _delete(self, fname):
        try:
            return super()._delete(fname)
        except PermissionError:  # otro proceso lo tiene abierto: ya lo borrará quien lo venza o lo reemplace
            return False
