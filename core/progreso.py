"""v1.117.56: avance de un guardado en 3 etapas, para ver dónde se demora o falla.

Al enviar un formulario (POST), la página pone la cookie «ceiba_progreso» con un número al azar y muestra 3 puntitos:

  1. Envío a la base: el servidor mandó el primer cambio (INSERT/UPDATE/DELETE) a la base de datos.
  2. Confirmación: la base confirmó los cambios (commit) y no se deshizo nada.
  3. Todo OK: el servidor terminó de responder sin error (el 3.º puntito se pone verde al cargar la página siguiente).

Este middleware anota cada etapa (con los milisegundos desde que llegó el pedido) en la caché, compartida por los
procesos del servidor, y la página la consulta en /progreso/<id>/ mientras espera.
"""
import re
import time
from contextlib import ExitStack

from django.core.cache import cache
from django.db import connections, transaction
from django.http import JsonResponse

COOKIE = 'ceiba_progreso'
_ID = re.compile(r'^[A-Za-z0-9-]{8,40}$')
_ESCRITURA = re.compile(r'^\s*(INSERT|UPDATE|DELETE)\b', re.I)
_DURACION = 300  # segundos que se guarda el avance (la página lo muestra 45 s)


def _clave(ident):
    return f'grupo_progreso_{ident}'  # «grupo_»: la misma clave en cualquier empresa del grupo


class _Avance:
    def __init__(self, ident):
        self.ident, self.inicio = ident, time.monotonic()
        self.datos = {'etapa': 0, 'fin': False}
        self.escrituras = self.confirmadas = 0
        self.guardar()

    def ms(self):
        return round((time.monotonic() - self.inicio) * 1000)

    def guardar(self):
        try:
            cache.set(_clave(self.ident), self.datos, _DURACION)
        except Exception:  # el aviso nunca debe impedir guardar
            pass

    def confirmar(self):
        self.confirmadas += 1
        self.datos['t2'] = self.ms()
        if self.datos['etapa'] < 2 and self.confirmadas >= self.escrituras:  # todo lo enviado ya está confirmado
            self.datos['etapa'] = 2
            self.guardar()

    def vigilar(self, alias):
        def envoltura(execute, sql, params, many, context):
            resultado = execute(sql, params, many, context)
            if _ESCRITURA.match(sql or '') and 'django_session' not in sql:
                self.escrituras += 1
                if not self.datos['etapa']:
                    self.datos.update(etapa=1, t1=self.ms())
                    self.guardar()
                transaction.on_commit(self.confirmar, using=alias)  # sin transacción abierta corre al instante
            return resultado
        return envoltura

    def terminar(self, estado):
        d = self.datos
        d.update(fin=True, estado=estado, t3=self.ms(), escrituras=self.escrituras)
        if not self.escrituras:
            if estado >= 400:
                d['error'] = 1
                d['motivo'] = 'El servidor respondió con error antes de enviar algo a la base.'
            elif estado == 200:
                d['error'] = 1
                d['motivo'] = 'No se envió nada a la base: el formulario volvió con observaciones (revise los avisos).'
            else:
                d['sin_cambios'] = True
                d['etapa'] = 3
        elif self.confirmadas < self.escrituras and estado >= 400:
            d['error'] = 2
            d['motivo'] = 'La base no confirmó los cambios: se deshicieron por un error.'
        elif estado >= 400:
            d['error'] = 3
            d['motivo'] = f'Los cambios se guardaron, pero el servidor terminó con error ({estado}).'
        else:
            d['etapa'] = 3
            d.setdefault('t2', d.get('t1'))
        self.guardar()


class ProgresoMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        ident = request.COOKIES.get(COOKIE, '')
        if request.method != 'POST' or not _ID.match(ident):
            return self.get_response(request)
        avance = _Avance(ident)
        estado = 500
        try:
            with ExitStack() as pila:
                for conexion in connections.all():
                    pila.enter_context(conexion.execute_wrapper(avance.vigilar(conexion.alias)))
                respuesta = self.get_response(request)
            estado = respuesta.status_code
            return respuesta
        finally:
            avance.terminar(estado)


def consultar(request, ident):
    """Avance del guardado (solo etapas y tiempos, sin datos del formulario)."""
    if not _ID.match(ident):
        return JsonResponse({}, status=404)
    respuesta = JsonResponse(cache.get(_clave(ident)) or {'etapa': 0, 'fin': False, 'desconocido': True})
    respuesta['Cache-Control'] = 'no-store'
    return respuesta
