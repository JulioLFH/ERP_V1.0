"""v1.117.59: el recojo con su carga (varios tipos por guía: sacos / paquetes, cajas, toppers), el peso sugerido de la
guía del cliente y editable, y una guía transportista por cada guía del cliente que solo se emite con su punto de
llegada confirmado (por el operador al recoger o por administración). Asignación masiva de solicitudes. Datos
ficticios; nunca se consulta SUNAT de verdad."""
import json
from decimal import Decimal
from unittest.mock import patch

from django.urls import reverse
from django.utils import timezone

from . import rutas as rr
from . import servicios as srv
from core.models import Sustento

from .models import BitacoraEstado, Consolidado, GuiaCliente, OperadorDestino, SolicitudRecojo
from .tests import RUC_CLIENTE, Base, foto, fotos
from .tests_pedido import URL_A, URL_B, URL_C, TransportistaRecojoTest

AREQUIPA, TACNA = 'AREQUIPA|AREQUIPA', 'TACNA|TACNA'
CARGA = json.dumps([{'tipo': 'CAJAS', 'cantidad': 3}, {'tipo': 'SACOS', 'cantidad': 2}, {'tipo': 'cajas', 'cantidad': '1'}])


class CargaYLlegadaTest(TransportistaRecojoTest):
    test_una_guia_transportista_por_punto_de_llegada = None  # las de la clase base ya corren allí
    test_el_producto_del_pedido_va_en_la_guia_transportista = None
    test_solo_las_recogidas_y_desde_la_pantalla = None

    def test_carga_de_varios_tipos_y_peso(self):
        g = srv.registrar_recojo(self.admin, URL_A, solicitud=self.sol, destino=AREQUIPA, cargas=CARGA, peso='12,5')
        g.refresh_from_db()
        self.assertEqual(g.cargas, [{'tipo': 'CAJAS', 'cantidad': 4}, {'tipo': 'SACOS', 'cantidad': 2}])
        self.assertEqual((g.bultos, g.peso, g.unidad_peso), (6, Decimal('12.500'), 'KGM'))
        self.assertEqual(g.texto_cargas, '4 cajas · 2 sacos / paquetes')
        self.assertTrue(g.bitacora.filter(detalle__contains='4 cajas · 2 sacos / paquetes · 12.500 kg').exists())

    def test_carga_mal_llenada(self):
        for carga, error in ((json.dumps([{'tipo': 'BOLSAS', 'cantidad': 1}]), 'Elija el tipo de carga'),
                             (json.dumps([{'tipo': 'TOPPERS', 'cantidad': 0}]), 'cuántos toppers'),
                             ('no es json', 'No se pudo leer la carga')):
            with self.assertRaisesMessage(srv.ErrorOperador, error):
                srv.registrar_recojo(self.admin, URL_A, solicitud=self.sol, destino=AREQUIPA, cargas=carga)
        with self.assertRaisesMessage(srv.ErrorOperador, 'peso en kilos'):
            srv.registrar_recojo(self.admin, URL_A, solicitud=self.sol, destino=AREQUIPA, cargas=CARGA, peso='-3')
        self.assertFalse(GuiaCliente.objects.exclude(recogida_en=None).exists())  # nada quedó a medias

    def test_sin_confirmar_la_llegada_no_se_emite(self):
        g = srv.registrar_recojo(self.admin, URL_A, solicitud=self.sol, destino=AREQUIPA,
                                 llegada={'confirmada': False, 'ubigeo': '', 'direccion': ''})
        self.assertIsNone(g.grt_emitida)
        self.assertEqual(srv.por_confirmar_llegada(self.sol), [g])
        with self.assertRaisesMessage(srv.ErrorOperador, 'Confirme el punto de llegada de EG01-1'):
            srv.emitir_transportista_recojo(self.sol, self.admin, self.vehiculo, self.conductor)

    def test_una_guia_transportista_por_cada_guia_del_cliente(self):
        a = srv.registrar_recojo(self.admin, URL_A, solicitud=self.sol, destino=AREQUIPA, cargas=CARGA, peso='30')
        b = srv.registrar_recojo(self.admin, URL_B, solicitud=self.sol, destino=AREQUIPA)
        for g in (a, b):  # misma llegada: antes iban en una sola guía transportista
            srv.poner_llegada_grt(g, usuario=self.admin, confirmar=True)
        emitidas = srv.emitir_transportista_recojo(self.sol, self.admin, self.vehiculo, self.conductor)
        self.assertEqual(len(emitidas), 2)
        a.refresh_from_db()
        gr = a.guia_transportista
        self.assertEqual((gr.tipo, gr.peso_bruto, gr.numero_bultos), ('31', Decimal('30.000'), 6))
        self.assertEqual([(i.descripcion, i.cantidad) for i in gr.items.order_by('pk')],
                         [('CAJAS: MERCADERÍA SEGÚN GUÍA NRO. EG01-1', 4),
                          ('SACOS / PAQUETES: MERCADERÍA SEGÚN GUÍA NRO. EG01-1', 2)])
        self.assertEqual([d.numero for d in gr.relacionados.all()], ['EG01-1'])

    def test_llegada_editada_y_confirmada(self):
        g = srv.registrar_recojo(self.admin, URL_A, solicitud=self.sol, destino=AREQUIPA)
        with self.assertRaisesMessage(srv.ErrorOperador, 'es un código postal'):
            srv.poner_llegada_grt(g, '15033', 'Agencia Shalom, Av. Luna Pizarro 123', self.admin, True)
        srv.poner_llegada_grt(g, '150115', 'Agencia Shalom, Av. Luna Pizarro 123', self.admin, True)
        self.assertTrue(BitacoraEstado.objects.filter(
            guia=g, detalle__startswith='Llegada de la guía transportista confirmada y editada: Agencia Shalom').exists())
        [gr] = srv.emitir_transportista_recojo(self.sol, self.admin, self.vehiculo, self.conductor)
        self.assertEqual((gr.llegada_ubigeo, gr.llegada_direccion), ('150115', 'Agencia Shalom, Av. Luna Pizarro 123'))
        g.refresh_from_db()
        self.assertEqual(g.llegada_ubigeo, '040101')  # la guía del cliente no cambia
        with self.assertRaisesMessage(srv.ErrorOperador, 'ya tiene su guía transportista'):
            srv.poner_llegada_grt(g, '150101', 'Otra', self.admin, True)

    def test_confirmada_al_recoger_se_emite_con_el_transporte_de_la_ruta(self):
        ruta = rr.nueva(timezone.localdate(), self.admin)
        rr.agregar(self.sol, ruta)
        rr.asignar(ruta, self.admin, 'A7A-897', self.conductor, timezone.localdate(), self.admin)
        g = srv.registrar_recojo(self.admin, URL_A, solicitud=self.sol, destino=AREQUIPA, cargas=CARGA, peso='8',
                                 llegada={'confirmada': True, 'ubigeo': '', 'direccion': ''})
        self.assertIsNotNone(g.grt_emitida)
        self.assertEqual((g.grt_emitida.vehiculo, g.grt_emitida.llegada_ubigeo), (self.vehiculo, '040101'))

    def test_confirmada_sin_transporte_queda_pendiente_pero_se_recoge(self):
        g = srv.registrar_recojo(self.admin, URL_A, solicitud=self.sol, destino=AREQUIPA,
                                 llegada={'confirmada': True, 'ubigeo': '', 'direccion': ''})
        self.assertIsNone(g.grt_emitida)
        self.assertIn('Elija el vehículo y el conductor', g.grt_pendiente)
        g.refresh_from_db()
        self.assertEqual(g.estado.codigo, 'CONFIRMADO')
        self.assertTrue(g.llegada_grt_confirmada)


@patch('operador_logistico.lector_qr.obtener_datos_de_enlace', side_effect=AssertionError)
class CelularYPantallaTest(TransportistaRecojoTest):
    test_una_guia_transportista_por_punto_de_llegada = None
    test_el_producto_del_pedido_va_en_la_guia_transportista = None
    test_solo_las_recogidas_y_desde_la_pantalla = None

    def test_el_celular_pide_carga_peso_y_llegada(self, _):
        self.client.force_login(self.admin)
        j = self.client.post(reverse('operador_logistico:movil_verificar'),
                             {'paso': 'RECOJO', 'qr': URL_A, 'solicitud': self.sol.pk, 'grupo_destino': AREQUIPA}).json()
        self.assertTrue(j['ok'], j)
        self.assertTrue(j['carga'])
        self.assertEqual([t['clave'] for t in j['tipos']], ['SACOS', 'CAJAS', 'TOPPERS'])
        self.assertEqual(j['llegada']['ubigeo'], '040101')
        self.assertIn('Arequipa', j['llegada']['lugar'])
        r = self.client.get(reverse('operador_logistico:movil'))
        self.assertContains(r, 'Punto de llegada de la guía transportista')
        self.assertContains(r, '"tipos_carga"')

    def test_el_celular_registra_carga_y_deja_la_guia_transportista_pendiente(self, _):
        self.client.force_login(self.admin)
        j = self.client.post(reverse('operador_logistico:movil_registrar'), {
            'paso': 'RECOJO', 'qr': URL_A, 'solicitud': self.sol.pk, 'grupo_destino': AREQUIPA, 'cargas': CARGA,
            'peso': '15.2', 'bultos': '6', 'llegada_ok': '0', 'llegada_ubigeo': '', 'llegada_direccion': ''}).json()
        self.assertTrue(j['ok'], j)
        self.assertIn('4 cajas · 2 sacos / paquetes', j['mensaje'])
        self.assertIn('guía transportista pendiente: falta confirmar el punto de llegada', j['mensaje'])
        g = GuiaCliente.objects.get(numero='1')
        self.assertEqual((g.bultos, g.peso), (6, Decimal('15.200')))
        self.assertFalse(g.llegada_grt_confirmada)

    def test_la_pantalla_confirma_edita_y_emite(self, _):
        a = srv.registrar_recojo(self.admin, URL_A, solicitud=self.sol, destino=AREQUIPA)
        c = srv.registrar_recojo(self.admin, URL_C, solicitud=self.sol, destino=TACNA)
        self.client.force_login(self.admin)
        url = reverse('operador_logistico:solicitud', args=[self.sol.pk])
        r = self.client.get(url)
        self.assertContains(r, 'Confirmar y emitir guía transportista')
        self.assertContains(r, f'name="ok_{a.pk}"')
        r = self.client.post(url, {'accion': 'transportista', 'vehiculo': self.vehiculo.pk,
                                   'conductor': self.conductor.pk, 'guia': [a.pk, c.pk],
                                   f'direccion_{a.pk}': 'Agencia Marvisur, Av. Ejército 900', f'ubigeo_{a.pk}': '040101',
                                   f'ok_{a.pk}': '1', f'direccion_{c.pk}': '', f'ubigeo_{c.pk}': ''}, follow=True)
        self.assertContains(r, 'Guía(s) transportista emitida(s): V001-')
        a.refresh_from_db()
        c.refresh_from_db()
        self.assertEqual(a.guia_transportista.llegada_direccion, 'Agencia Marvisur, Av. Ejército 900')
        self.assertIsNone(c.guia_transportista)  # sin marcar «Correcto» no se emite

    def test_asignacion_masiva(self, _):
        otra = srv.crear_solicitud(self.cliente, 'MANUAL', unir=False)
        self.client.force_login(self.admin)
        url = reverse('operador_logistico:solicitudes')
        self.assertContains(self.client.get(url), 'Asignar las marcadas')
        dia = timezone.localdate()
        r = self.client.post(url, {'accion': 'asignar_varias', 'sol': [self.sol.pk, otra.pk],
                                   'operador': self.admin.pk, 'fecha_recojo': dia.isoformat()}, follow=True)
        self.assertContains(r, '2 solicitud(es) asignada(s)')
        for s in SolicitudRecojo.objects.filter(pk__in=[self.sol.pk, otra.pk]):
            self.assertEqual((s.operador, s.fecha_recojo), (self.admin, dia))
        r = self.client.post(url, {'accion': 'asignar_varias', 'operador': '', 'fecha_recojo': dia.isoformat()},
                             follow=True)
        self.assertContains(r, 'Marque las solicitudes')


class DespachoYEntregaTest(Base):
    """v1.117.59, parte 2: solo viaja en la guía remitente lo confirmado para despacho (por ruta o por grupo); el
    agente de recepción ve sus recojos en la agencia; la entrega pide las 4 fotos de las guías o queda en custodia."""

    def setUp(self):
        super().setUp()
        self.op = self.usuario('op', ['operador_logistico'], ['operador_logistico.operar'])
        self.aqp = self.usuario('aqp', ['operador_logistico'], ['operador_logistico.operar'])
        OperadorDestino.objects.create(departamento='AREQUIPA', usuario=self.aqp, direccion='Casa AQP')

    def qr(self, n):
        return f'{RUC_CLIENTE}|09|EG01|{n}'

    def recoger(self, *numeros):
        return [srv.registrar_recojo(self.op, self.qr(n)) for n in numeros]

    def en_destino(self):
        self.solicitud_con_guias({'numero': 1}, {'numero': 2, 'dest_doc': '20100070971'})
        self.recoger(1, 2)
        grupo = Consolidado.objects.get()
        srv.confirmar_grupo(grupo, self.admin)
        srv.emitir_consolidada(grupo, self.admin, llegada_ubigeo='040101', llegada_direccion='Agencia AQP')
        srv.registrar_embarque(self.op, grupo.qr_texto, foto=foto(), numero='0012-345')
        return grupo

    def test_solo_viaja_lo_confirmado_para_despacho(self):
        self.solicitud_con_guias({'numero': 1}, {'numero': 2})
        uno, dos = self.recoger(1, 2)
        grupo = Consolidado.objects.get()
        with self.assertRaisesMessage(srv.ErrorOperador, 'está confirmada para despacho'):
            srv.emitir_consolidada(grupo, self.admin, llegada_ubigeo='040101', llegada_direccion='Agencia AQP')
        srv.marcar_para_despacho([GuiaCliente.objects.get(pk=uno.pk)], self.op)
        gr = srv.emitir_consolidada(grupo, self.admin, llegada_ubigeo='040101', llegada_direccion='Agencia AQP')
        self.assertEqual(list(gr.relacionados.values_list('numero', flat=True)), ['EG01-1'])
        dos.refresh_from_db()
        self.assertNotEqual(dos.consolidado_id, grupo.pk)  # la otra espera su confirmación en otro grupo
        self.assertTrue(dos.consolidado.abierto)

    def test_el_operador_finaliza_lo_recogido_hoy(self):
        self.solicitud_con_guias({'numero': 1})
        self.recoger(1)
        grupos, n = srv.confirmar_despacho(self.op)
        self.assertEqual((n, [g.departamento for g in grupos]), (1, ['AREQUIPA']))
        self.assertIsNotNone(GuiaCliente.objects.get().despacho_listo_en)
        with self.assertRaisesMessage(srv.ErrorOperador, 'No hay guías recogidas por confirmar para despacho hoy'):
            srv.confirmar_despacho(self.op)

    def test_el_agente_ve_sus_recojos_en_la_agencia(self):
        self.en_destino()
        [item] = srv.pendientes(self.aqp, 'LLEGADA')
        self.assertIn('AREQUIPA', item['titulo'])
        self.assertIn('Recoger en Agencia AQP', item['detalle'])
        self.assertIn('guía de envío 0012-345', item['detalle'])
        self.assertIn('2 guía(s)', item['detalle'])

    def test_entrega_con_las_4_fotos_o_en_custodia(self):
        grupo = self.en_destino()
        srv.registrar_llegada(self.aqp, grupo.qr_texto, foto=foto())
        uno, dos = GuiaCliente.objects.get(numero='1'), GuiaCliente.objects.get(numero='2')
        v = srv.verificar(self.aqp, 'ENTREGA', self.qr(1))
        self.assertEqual((v['fotos'], v['dni'], list(v['opciones_entrega'])), (4, False, ['ENTREGADO', 'CUSTODIA']))
        with self.assertRaisesMessage(srv.ErrorOperador, 'Tome las 4 fotos de las guías (lleva 3)'):
            srv.registrar_entrega(self.aqp, self.qr(1), fotos=fotos(3))
        srv.registrar_entrega(self.aqp, self.qr(1), fotos=fotos())
        uno.refresh_from_db()
        self.assertEqual(uno.estado.codigo, 'ENTREGADO')
        self.assertEqual(Sustento.objects.filter(object_id=uno.pk, descripcion__startswith='Foto de la entrega').count(), 4)
        mensaje = srv.registrar(self.aqp, 'ENTREGA', self.qr(2), destino='CUSTODIA')
        self.assertIn('En custodia', mensaje)
        dos.refresh_from_db()
        self.assertEqual(dos.estado.codigo, 'EN_CUSTODIA')
        self.assertTrue(dos.bitacora.filter(detalle__contains='para otra coordinación').exists())
        with self.assertRaises(srv.ErrorOperador) as e:
            srv.dejar_en_custodia(self.aqp, self.qr(2))
        self.assertTrue(e.exception.repetida)

    def test_el_celular_envia_las_4_fotos(self):
        grupo = self.en_destino()
        srv.registrar_llegada(self.aqp, grupo.qr_texto, foto=foto())
        self.client.force_login(self.aqp)
        url = reverse('operador_logistico:movil_registrar')
        j = self.client.post(url, {'paso': 'ENTREGA', 'qr': self.qr(1), 'destino': 'ENTREGADO', 'fotos': fotos(2)}).json()
        self.assertFalse(j['ok'])
        self.assertIn('lleva 2', j['mensaje'])
        j = self.client.post(url, {'paso': 'ENTREGA', 'qr': self.qr(1), 'destino': 'ENTREGADO', 'fotos': fotos()}).json()
        self.assertTrue(j['ok'], j)
        self.assertEqual(GuiaCliente.objects.get(numero='1').estado.codigo, 'ENTREGADO')
        self.assertContains(self.client.get(reverse('operador_logistico:movil')), '"al_entregar"')
