"""v1.117.20: recojo guía por guía. Cada QR confirma solo su guía, el celular muestra cuántas faltan, la solicitud se
atiende con la última y «Terminar recojo» la cierra aunque falte un bulto (las que faltan quedan «sin escanear»)."""
from django.urls import reverse

from . import servicios as srv
from .models import BitacoraEstado, GuiaCliente, SolicitudRecojo
from .tests import RUC_CLIENTE, Base


class RecojoGuiaPorGuiaTest(Base):
    def setUp(self):
        super().setUp()
        self.sol = self.solicitud_con_guias({'numero': 11}, {'numero': 12}, {'numero': 13})
        self.op = self.usuario('op', ['operador_logistico'], ['operador_logistico.operar'])

    def qr(self, n):
        return f'{RUC_CLIENTE}|09|EG01|{n}'

    def estados(self):
        return dict(GuiaCliente.objects.values_list('numero', 'estado__codigo'))

    def test_cada_qr_confirma_solo_su_guia(self):
        srv.registrar_recojo(self.op, self.qr(11))
        self.assertEqual(self.estados(), {'11': 'CONFIRMADO', '12': 'ATENDIDO', '13': 'ATENDIDO'})
        srv.registrar_recojo(self.op, self.qr(12))  # antes respondía «ya fue recogida»
        self.assertEqual(self.estados(), {'11': 'CONFIRMADO', '12': 'CONFIRMADO', '13': 'ATENDIDO'})
        self.assertEqual(SolicitudRecojo.objects.get(pk=self.sol.pk).estado, 'ASIGNADO')
        self.assertEqual(srv.progreso_recojo(self.sol), f'{self.sol.numero}: 2 de 3 guías recogidas · faltan EG01-13')
        srv.registrar_recojo(self.op, self.qr(13))
        sol = SolicitudRecojo.objects.get(pk=self.sol.pk)
        self.assertEqual(sol.estado, 'ATENDIDO')
        self.assertEqual(sol.atendida_por, self.op)
        self.assertIn('última guía EG01-13', sol.bitacora.last().detalle)
        # ninguna guía se confirmó sola: todas por escaneo
        self.assertFalse(BitacoraEstado.objects.filter(a='Confirmado', origen='SISTEMA').exists())

    def test_terminar_recojo_con_una_guia_faltante(self):
        srv.registrar_recojo(self.op, self.qr(11))
        srv.registrar_recojo(self.op, self.qr(12))
        sol, faltan = srv.terminar_recojo(self.op, self.sol, '-12.1', '-77.0')
        self.assertEqual([g.numero for g in faltan], ['13'])
        self.assertEqual(sol.estado, 'ATENDIDO')
        self.assertIn('sin escanear: EG01-13', sol.bitacora.last().detalle)
        g13 = GuiaCliente.objects.get(numero='13')
        self.assertEqual(g13.estado.codigo, 'ATENDIDO')  # no se recogió
        self.assertTrue(g13.bitacora.filter(detalle__startswith='Sin escanear').exists())
        with self.assertRaises(srv.ErrorOperador) as e:
            srv.terminar_recojo(self.op, sol)
        self.assertTrue(e.exception.repetida)

    def test_no_se_termina_sin_escanear_ninguna(self):
        with self.assertRaises(srv.ErrorOperador):
            srv.terminar_recojo(self.op, self.sol)
        self.assertEqual(SolicitudRecojo.objects.get(pk=self.sol.pk).estado, 'ASIGNADO')

    def test_celular_muestra_el_avance_y_termina(self):
        self.client.force_login(self.op)
        url = reverse('operador_logistico:movil_registrar')
        j = self.client.post(url, {'paso': 'RECOJO', 'qr': self.qr(11)}).json()
        self.assertTrue(j['ok'])
        self.assertIn('1 de 3 guías recogidas · faltan EG01-12, EG01-13', j['mensaje'])
        self.assertEqual(j['recojo'], {'solicitud': self.sol.pk, 'numero': self.sol.numero, 'faltan': 2,
                                       'guias': ['EG01-12', 'EG01-13'], 'total': 3})
        j = self.client.post(reverse('operador_logistico:movil_verificar'), {'paso': 'RECOJO', 'qr': self.qr(11)}).json()
        self.assertTrue(j['repetida'])
        self.assertIn('ya fue recogida', j['mensaje'])
        self.assertEqual(j['recojo']['faltan'], 2)
        j = self.client.get(reverse('operador_logistico:movil_pendientes'), {'paso': 'RECOJO'}).json()
        self.assertEqual([i['detalle'].split(' · ')[0] for i in j['items']], ['Guía EG01-12', 'Guía EG01-13'])
        self.assertEqual(j['recojo']['numero'], self.sol.numero)
        self.assertContains(self.client.get(reverse('operador_logistico:movil')), 'terminar-recojo')
        j = self.client.post(reverse('operador_logistico:movil_terminar'), {'solicitud': self.sol.pk}).json()
        self.assertEqual(j, {'ok': True, 'mensaje': f'Recojo de {self.sol.numero} terminado · sin escanear: '
                                                    'EG01-12, EG01-13'})
        self.assertEqual(SolicitudRecojo.objects.get(pk=self.sol.pk).estado, 'ATENDIDO')
        j = self.client.get(reverse('operador_logistico:movil_pendientes'), {'paso': 'RECOJO'}).json()
        self.assertEqual((j['items'], j['recojo']), ([], None))

    def test_terminar_en_el_celular_exige_permiso(self):
        srv.registrar_recojo(self.op, self.qr(11))
        self.client.force_login(self.usuario('mirada', ['operador_logistico'], []))
        r = self.client.post(reverse('operador_logistico:movil_terminar'), {'solicitud': self.sol.pk})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(SolicitudRecojo.objects.get(pk=self.sol.pk).estado, 'ASIGNADO')

    def test_boton_terminar_en_la_solicitud(self):
        self.client.force_login(self.admin)
        url = reverse('operador_logistico:solicitud', args=[self.sol.pk])
        self.assertNotContains(self.client.get(url), 'Terminar recojo')  # aún no empieza
        srv.registrar_recojo(self.op, self.qr(11))
        r = self.client.get(url)
        self.assertContains(r, '1 de 3 guías recogidas')
        self.assertContains(r, 'Terminar recojo (faltan 2)')
        r = self.client.post(url, {'accion': 'terminar'}, follow=True)
        self.assertContains(r, 'Sin escanear: EG01-12, EG01-13.')
        self.assertEqual(SolicitudRecojo.objects.get(pk=self.sol.pk).estado, 'ATENDIDO')
        self.assertNotContains(self.client.get(url), 'Terminar recojo (')

    def test_una_sola_guia_se_atiende_al_escanearla(self):
        from .tests import xml_guia
        sol = srv.crear_solicitud(self.cliente, 'MANUAL', unir=False)
        srv.registrar_guia_xml(xml_guia(numero=20), self.cliente, sol)
        srv.registrar_recojo(self.op, self.qr(20))
        self.assertEqual(SolicitudRecojo.objects.get(pk=sol.pk).estado, 'ATENDIDO')


class AppCelularJSTest(Base):
    def test_ningun_texto_del_script_queda_cortado(self):
        """v1.117.22: un salto de línea dentro de un texto entre comillas rompía todo el script y la app quedaba sin
        los botones de los pasos."""
        import re
        from pathlib import Path

        from django.conf import settings
        ruta = Path(settings.BASE_DIR) / 'static' / 'js' / 'operador_movil.js'
        cortadas = [n for n, linea in enumerate(ruta.read_text(encoding='utf-8').splitlines(), 1)
                    if re.sub(r'\.', '', linea.split('//')[0]).count("'") % 2]
        self.assertEqual(cortadas, [])
