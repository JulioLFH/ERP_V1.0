"""v1.117.56: etapas del guardado (los 3 puntitos de «Procesando…»): 1 envío a la base, 2 confirmación, 3 todo OK."""
from django.contrib.auth.models import Group, User
from django.core.cache import cache
from django.db import transaction
from django.http import HttpResponse, HttpResponseRedirect
from django.test import RequestFactory, TestCase, TransactionTestCase
from django.urls import reverse

from .progreso import COOKIE, ProgresoMiddleware, _clave

ID = 'prueba-1234-abcd'


def pedir(vista, metodo='post', cookie=ID):
    request = getattr(RequestFactory(), metodo)('/algo/')
    if cookie:
        request.COOKIES[COOKIE] = cookie
    return ProgresoMiddleware(vista)(request)


class EtapasTest(TransactionTestCase):  # con commits reales: la etapa 2 es la confirmación de la base
    databases = {'default'}

    def setUp(self):
        cache.delete(_clave(ID))

    def avance(self):
        return cache.get(_clave(ID))

    def test_guardado_completo_pasa_las_3_etapas(self):
        def vista(request):
            with transaction.atomic():
                Group.objects.create(name='uno')
                self.assertEqual(self.avance()['etapa'], 1)  # ya se envió a la base, aún sin confirmar
                Group.objects.create(name='dos')
            self.assertEqual(self.avance()['etapa'], 2)  # confirmado
            return HttpResponseRedirect('/listo/')
        pedir(vista)
        d = self.avance()
        self.assertEqual((d['etapa'], d['fin'], d['estado'], d['escrituras']), (3, True, 302, 2))
        self.assertNotIn('error', d)
        self.assertLessEqual(d['t1'], d['t2'])
        self.assertLessEqual(d['t2'], d['t3'])

    def test_sin_transaccion_cada_cambio_se_confirma_al_instante(self):
        def vista(request):
            Group.objects.create(name='suelto')
            self.assertEqual(self.avance()['etapa'], 2)
            return HttpResponseRedirect('/listo/')
        pedir(vista)
        self.assertEqual(self.avance()['etapa'], 3)

    def test_error_que_deshace_los_cambios_marca_la_etapa_2(self):
        def vista(request):
            with transaction.atomic():
                Group.objects.create(name='se-deshace')
                raise RuntimeError('falla a mitad del guardado')
        with self.assertRaises(RuntimeError):
            pedir(vista)
        d = self.avance()
        self.assertEqual((d['error'], d['estado']), (2, 500))
        self.assertFalse(Group.objects.filter(name='se-deshace').exists())

    def test_formulario_con_observaciones_marca_la_etapa_1(self):
        pedir(lambda request: HttpResponse('formulario con errores'))
        d = self.avance()
        self.assertEqual(d['error'], 1)
        self.assertIn('observaciones', d['motivo'])

    def test_guardado_y_error_al_final_marca_la_etapa_3(self):
        def vista(request):
            Group.objects.create(name='guardado')
            return HttpResponse(status=500)
        pedir(vista)
        self.assertEqual(self.avance()['error'], 3)

    def test_redireccion_sin_cambios_no_es_error(self):
        pedir(lambda request: HttpResponseRedirect('/otra/'))
        d = self.avance()
        self.assertTrue(d['sin_cambios'])
        self.assertEqual(d['etapa'], 3)
        self.assertNotIn('error', d)

    def test_sin_cookie_o_en_get_no_se_anota(self):
        pedir(lambda request: HttpResponse(), cookie='')
        pedir(lambda request: HttpResponse(), metodo='get')
        pedir(lambda request: HttpResponse(), cookie='../malo')
        self.assertIsNone(self.avance())


class ConsultaTest(TestCase):
    def test_consulta_del_avance_y_pantalla_real(self):
        from .models import Empresa
        Empresa.actual()  # la empresa ya existe (si no, la primera consulta la crea y eso es una escritura)
        user = User.objects.create_superuser('prog56', 'p@p.com', 'x')
        self.client.force_login(user)
        self.client.cookies[COOKIE] = ID
        cache.delete(_clave(ID))
        r = self.client.post(reverse('cambiar_clave'), {})  # formulario vacío: vuelve con observaciones
        self.assertEqual(r.status_code, 200)
        d = self.client.get(reverse('progreso', args=[ID])).json()
        self.assertEqual((d['fin'], d['error']), (True, 1))
        self.assertEqual(self.client.get(reverse('progreso', args=['otro-id-sin-datos'])).json()['desconocido'], True)
        self.assertContains(self.client.get(reverse('home')), 'ERP_PROGRESO_URL')
