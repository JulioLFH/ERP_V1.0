"""v1.117.20: recojo guía por guía. Cada QR confirma solo su guía, el celular muestra cuántas faltan, la solicitud se
atiende con la última y «Terminar recojo» la cierra aunque falte un bulto (las que faltan quedan «sin escanear»)."""
from django.urls import reverse

from . import servicios as srv
from .models import BitacoraEstado, ClienteLogistico, GuiaCliente, SolicitudRecojo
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


class SolicitudElegidaTest(Base):
    """v1.117.27: en el celular el operador primero elige la solicitud de recojo; escanea sus guías (varias) y tras
    cada una elige «Escanear la siguiente» o «Finalizar». Los demás pasos van en «Otras tareas»."""

    def setUp(self):
        super().setUp()
        self.op = self.usuario('op', ['operador_logistico'], ['operador_logistico.operar'])
        self.sol = srv.crear_solicitud(self.cliente, 'MANUAL', unir=False)

    def qr(self, n, ruc=RUC_CLIENTE):
        return f'{ruc}|09|T001|{n}'

    def cargar(self, sol, *numeros, ruc=RUC_CLIENTE):
        """Guías ya cargadas por su XML antes del recojo (v1.117.32: también pueden entrar al escanearlas)."""
        from .tests import xml_guia
        for n in numeros:
            srv.registrar_guia_xml(xml_guia(serie='T001', numero=n, ruc=ruc), sol.cliente, sol)

    def test_varias_guias_en_la_solicitud_y_finalizar(self):
        self.cargar(self.sol, 531, 532)
        self.client.force_login(self.op)
        url = reverse('operador_logistico:movil_registrar')
        for n, esperado in ((531, '1 guía escaneada'), (532, '2 guías escaneadas')):
            j = self.client.post(reverse('operador_logistico:movil_verificar'),
                                 {'paso': 'RECOJO', 'qr': self.qr(n), 'solicitud': self.sol.pk}).json()
            self.assertTrue(j['ok'], j)
            j = self.client.post(url, {'paso': 'RECOJO', 'qr': self.qr(n), 'solicitud': self.sol.pk}).json()
            self.assertTrue(j['ok'], j)
            self.assertIn(f'{self.sol.numero}: {esperado}', j['mensaje'])
            # no se cierra sola: espera «Escanear la siguiente» o «Finalizar»
            self.assertEqual(SolicitudRecojo.objects.get(pk=self.sol.pk).estado, 'ASIGNADO')
        self.assertEqual(j['recojo']['recogidas'], 2)
        self.assertEqual(j['recojo']['faltan'], 0)
        self.assertEqual(sorted(self.sol.guias.values_list('numero', 'estado__codigo')),
                         [('531', 'CONFIRMADO'), ('532', 'CONFIRMADO')])
        j = self.client.post(reverse('operador_logistico:movil_terminar'), {'solicitud': self.sol.pk}).json()
        self.assertEqual(j, {'ok': True, 'mensaje': f'Recojo de {self.sol.numero} terminado'})
        self.assertEqual(SolicitudRecojo.objects.get(pk=self.sol.pk).estado, 'ATENDIDO')
        j = self.client.post(url, {'paso': 'RECOJO', 'qr': self.qr(533), 'solicitud': self.sol.pk}).json()
        self.assertFalse(j['ok'])
        self.assertIn('ya no está por recoger', j['mensaje'])

    def test_con_guias_del_xml_tampoco_se_cierra_sola(self):
        from .tests import xml_guia
        srv.registrar_guia_xml(xml_guia(numero=20), self.cliente, self.sol)
        srv.registrar_recojo(self.op, f'{RUC_CLIENTE}|09|EG01|20', solicitud=self.sol)
        # v1.117.32: la guía que no vino en el pedido entra al escanearla (el pedido ya no trae guías)
        srv.registrar_recojo(self.op, self.qr(21), solicitud=self.sol)
        sol = SolicitudRecojo.objects.get(pk=self.sol.pk)
        self.assertEqual((sol.estado, sol.guias.count()), ('ASIGNADO', 2))
        self.assertEqual(srv.texto_avance(sol), f'{sol.numero}: 2 guías escaneadas')

    def test_guia_de_otra_solicitud_se_rechaza(self):
        from core.models import Tercero
        otro = Tercero.objects.create(tipo='CLIENTE', tipo_doc='6', numero_doc='20611111119', nombre='Comercial Andina')
        ClienteLogistico.objects.create(tercero=otro)
        sol2 = srv.crear_solicitud(otro, 'MANUAL', unir=False)
        with self.assertRaises(srv.ErrorOperador) as e:
            srv.verificar(self.op, 'RECOJO', self.qr(101, '20611111119'), solicitud=self.sol)
        self.assertIn(f'es de la solicitud {sol2.numero} (Comercial Andina)', str(e.exception))
        with self.assertRaises(srv.ErrorOperador):
            srv.registrar_recojo(self.op, self.qr(101, '20611111119'), solicitud=self.sol)
        self.assertFalse(GuiaCliente.objects.filter(numero='101').exists())
        # una guía ya cargada en la otra solicitud tampoco entra
        self.cargar(sol2, 102, ruc='20611111119')
        g = srv.registrar_recojo(self.op, self.qr(102, '20611111119'), solicitud=sol2)
        self.assertEqual(g.solicitud, sol2)
        GuiaCliente.objects.filter(pk=g.pk).update(estado=srv.EstadoLogistico.objects.get(codigo='ATENDIDO'))
        with self.assertRaises(srv.ErrorOperador) as e:
            srv.registrar_recojo(self.op, self.qr(102, '20611111119'), solicitud=self.sol)
        self.assertIn(sol2.numero, str(e.exception))

    def test_finalizar_sin_ninguna_guia_no_se_permite(self):
        with self.assertRaises(srv.ErrorOperador):
            srv.terminar_recojo(self.op, self.sol)
        self.assertEqual(SolicitudRecojo.objects.get(pk=self.sol.pk).estado, 'ASIGNADO')

    def test_pantalla_inicial_muestra_las_solicitudes_y_otras_tareas_aparte(self):
        import json
        self.client.force_login(self.op)
        r = self.client.get(reverse('operador_logistico:movil'))
        self.assertContains(r, 'Mis solicitudes de recojo')
        self.assertContains(r, 'Otras tareas')
        self.assertNotContains(r, '¿Qué está haciendo?')
        datos = json.loads(json.dumps(r.context['datos'], default=str))
        self.assertEqual([s['numero'] for s in datos['solicitudes']], [self.sol.numero])
        self.assertEqual(datos['solicitudes'][0]['cliente'], 'Cliente Logístico SAC')
        self.assertNotIn('RECOJO', [p['clave'] for p in datos['pasos']])
        j = self.client.get(reverse('operador_logistico:movil_pendientes'), {'paso': 'SOLICITUDES'}).json()
        self.assertEqual([(s['numero'], s['recogidas']) for s in j['items']], [(self.sol.numero, 0)])
        self.cargar(self.sol, 531)
        srv.registrar_recojo(self.op, self.qr(531), solicitud=self.sol)
        j = self.client.get(reverse('operador_logistico:movil_pendientes'),
                            {'paso': 'RECOJO', 'solicitud': self.sol.pk}).json()
        self.assertEqual((j['items'], j['recojo']['recogidas']), ([], 1))


    def test_las_del_dia_siguen_en_la_lista_con_su_estado(self):
        """v1.117.48: la solicitud recogida no desaparece del celular: sigue el resto del día como «Recepcionado»."""
        from datetime import timedelta

        from django.utils import timezone
        otra = srv.crear_solicitud(self.cliente, 'MANUAL', unir=False)
        self.cargar(self.sol, 531, 532)
        srv.registrar_recojo(self.op, self.qr(531), solicitud=self.sol)
        srv.terminar_recojo(self.op, self.sol)
        lista = {s['numero']: s for s in srv.solicitudes_por_recoger(self.op)}
        self.assertEqual(set(lista), {self.sol.numero, otra.numero})
        r = lista[self.sol.numero]
        self.assertTrue(r['recepcionada'])
        self.assertEqual((r['recogidas'], r['sin_escanear'], r['faltan']), (1, 1, 0))
        self.assertFalse(lista[otra.numero].get('recepcionada'))
        # al día siguiente solo queda la que sigue en espera
        manana = timezone.localdate() + timedelta(days=1)
        self.assertEqual([s['numero'] for s in srv.solicitudes_por_recoger(self.op, manana)], [otra.numero])
        # la que recogió otro operador no le sale
        otro = self.usuario('op2', ['operador_logistico'], ['operador_logistico.operar'])
        self.assertEqual([s['numero'] for s in srv.solicitudes_por_recoger(otro)], [otra.numero])
        self.client.force_login(self.op)
        j = self.client.get(reverse('operador_logistico:movil_pendientes'), {'paso': 'SOLICITUDES'}).json()
        self.assertEqual(len(j['items']), 2)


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
