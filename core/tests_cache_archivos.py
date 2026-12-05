"""v1.117.62: la caché en archivos no da error 500 si Windows tiene el archivo bloqueado por otro proceso."""
import builtins
import shutil
import tempfile
from unittest import mock

from django.test import SimpleTestCase

from erp import cache_archivos
from erp.cache_archivos import CacheArchivos


class CacheArchivosTests(SimpleTestCase):

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.cache = CacheArchivos(self.dir, {})
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        parche = mock.patch.object(cache_archivos, 'ESPERA', 0)
        parche.start()
        self.addCleanup(parche.stop)

    def _open_bloqueado(self, veces):
        original = builtins.open
        estado = {'n': 0}

        def falso(archivo, modo='r', *a, **kw):
            if str(archivo).endswith('.djcache') and 'r' in modo and estado['n'] < veces:
                estado['n'] += 1
                raise PermissionError(13, 'Permission denied', str(archivo))
            return original(archivo, modo, *a, **kw)
        return mock.patch('builtins.open', falso)

    def test_lee_bien_sin_bloqueo(self):
        self.cache.set('k', {'etapa': 2})
        self.assertEqual(self.cache.get('k'), {'etapa': 2})

    def test_bloqueo_pasajero_se_reintenta(self):
        self.cache.set('k', {'etapa': 3})
        with self._open_bloqueado(2):
            self.assertEqual(self.cache.get('k'), {'etapa': 3})

    def test_bloqueo_persistente_es_como_si_no_estuviera(self):
        self.cache.set('k', 'valor')
        with self._open_bloqueado(99):
            self.assertEqual(self.cache.get('k', 'nada'), 'nada')
            self.assertFalse(self.cache.has_key('k'))

    def test_escritura_bloqueada_se_reintenta(self):
        import os
        original = os.replace
        estado = {'n': 0}

        def falso(*a, **kw):
            if estado['n'] < 2:
                estado['n'] += 1
                raise PermissionError(13, 'Permission denied')
            return original(*a, **kw)
        with mock.patch('erp.cache_archivos.os.replace', falso):
            self.cache.set('k', 'nuevo')
        self.assertEqual(self.cache.get('k'), 'nuevo')

    def test_escritura_siempre_bloqueada_no_rompe(self):
        import os
        with mock.patch('erp.cache_archivos.os.replace', side_effect=PermissionError(13, 'Permission denied')):
            self.cache.set('k', 'x')  # no lanza
        self.assertIsNone(self.cache.get('k'))
        self.assertEqual([n for n in os.listdir(self.dir) if not n.endswith('.djcache')], [])  # sin temporales

    def test_borrar_bloqueado_no_rompe(self):
        self.cache.set('k', 'x')
        with mock.patch('os.remove', side_effect=PermissionError(13, 'Permission denied')):
            self.assertFalse(self.cache.delete('k'))
