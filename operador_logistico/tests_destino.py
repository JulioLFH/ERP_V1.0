"""v1.117.23: no hay almacén de Go. Del recojo la guía va directo al transporte; logística define desde el recojo quién
la recibe en destino (operador de destino) y, al llegar, ese operador la entrega o la guarda en custodia en su casa."""
from django.urls import reverse

from . import servicios as srv
from .models import Consolidado, GuiaCliente, OperadorDestino
from .tests import RUC_CLIENTE, Base, foto


class DestinoSinAlmacenTest(Base):
    def setUp(self):
        super().setUp()
        self.op = self.usuario('op', ['operador_logistico'], ['operador_logistico.operar'])
        self.aqp = self.usuario('aqp', ['operador_logistico'], ['operador_logistico.operar'])
        self.otro = self.usuario('otro', ['operador_logistico'], ['operador_logistico.operar'])
        OperadorDestino.objects.create(departamento='AREQUIPA', usuario=self.aqp, direccion='Casa AQP')

    def qr(self, n):
        return f'{RUC_CLIENTE}|09|EG01|{n}'

    def recoger(self, *numeros):
        for n in numeros:
            srv.registrar_recojo(self.op, self.qr(n))

    def despachar(self, grupo):
        srv.confirmar_grupo(grupo, self.admin)
        srv.emitir_consolidada(grupo, self.admin, llegada_ubigeo='040101', llegada_direccion='Agencia AQP')
        grupo.refresh_from_db()
        return grupo

    def test_operador_propuesto_por_destino(self):
        self.solicitud_con_guias({'numero': 1}, {'numero': 2, 'ubigeo': '130101', 'direccion': 'Jr. Pizarro 1'})
        self.assertEqual(GuiaCliente.objects.get(numero='1').operador_destino, self.aqp)
        self.assertIsNone(GuiaCliente.objects.get(numero='2').operador_destino)  # Trujillo: nadie registrado
        self.assertEqual(OperadorDestino.para('arequipa', 'CAYLLOMA'), self.aqp)  # cae al departamento
        OperadorDestino.objects.create(departamento='AREQUIPA', provincia='CAYLLOMA', usuario=self.otro)
        self.assertEqual(OperadorDestino.para('AREQUIPA', 'CAYLLOMA'), self.otro)

    def test_sin_almacen_del_recojo_al_trayecto(self):
        self.solicitud_con_guias({'numero': 1})
        self.recoger(1)
        grupo = self.despachar(Consolidado.objects.get())
        self.assertEqual(grupo.operador_destino, self.aqp)
        g = GuiaCliente.objects.get()
        self.assertEqual(list(g.bitacora.values_list('estado__codigo', flat=True).order_by('fecha', 'id')),
                         ['ATENDIDO', 'CONFIRMADO', 'EN_TRAYECTO'])
        self.assertNotIn('INGRESO', srv.PASOS)

    def transportista(self):
        from core.models import Tercero
        return Tercero.objects.create(tipo='PROVEEDOR', tipo_doc='6', numero_doc='20111111119', nombre='Agencia Sur SAC',
                                      direccion='Av. Carlos Zavala 120, Lima', ubigeo='150101')

    def test_ruta_de_destino_se_planifica_antes_del_recojo(self):
        self.solicitud_con_guias({'numero': 1}, {'numero': 2, 'dest_doc': '20100070971'})
        grupo = Consolidado.objects.get()  # el XML ya agrupa por destino, antes del recojo
        self.assertEqual(set(grupo.guias.values_list('estado__codigo', flat=True)), {'ATENDIDO'})
        self.assertFalse(grupo.planificado)
        agencia = self.transportista()
        srv.planificar_destino(grupo, self.admin, agencia, llegada_ubigeo='040101',
                               llegada_direccion='Agencia Sur, Av. Parra 300, Arequipa', operador=self.otro)
        grupo.refresh_from_db()
        self.assertTrue(grupo.planificado)
        self.assertEqual((grupo.embarque_direccion, grupo.embarque_ubigeo), ('Av. Carlos Zavala 120, Lima', '150101'))
        self.assertEqual(set(grupo.guias.values_list('operador_destino', flat=True)), {self.otro.pk})
        with self.assertRaises(srv.ErrorOperador):
            srv.planificar_destino(grupo, self.admin, agencia, llegada_ubigeo='0401')
        # la ruta de recojo termina en la agencia de embarque
        from . import rutas as rr
        from .models import SolicitudRecojo
        sol = SolicitudRecojo.objects.get()
        detalles = [rr.detalle(sol)]
        e = rr.entregas(detalles)
        self.assertEqual((e[0]['agencia'], e[0]['guias'], e[0]['destinos']), (agencia, 2, ['AREQUIPA']))
        # el despacho parte de la agencia de embarque y solo lleva lo recogido; lo demás pasa al siguiente
        self.recoger(1)
        srv.confirmar_grupo(grupo, self.admin)
        gr = srv.emitir_consolidada(grupo, self.admin)
        self.assertEqual((gr.partida_direccion, gr.partida_ubigeo), ('Av. Carlos Zavala 120, Lima', '150101'))
        self.assertEqual(gr.llegada_direccion, 'Agencia Sur, Av. Parra 300, Arequipa')
        self.assertEqual(list(grupo.guias.values_list('numero', flat=True)), ['1'])
        g2 = GuiaCliente.objects.get(numero='2')
        self.assertNotEqual(g2.consolidado, grupo)
        self.assertEqual(g2.consolidado.estado, 'ARMANDO')
        self.assertEqual(g2.consolidado.transportista, agencia)  # hereda la ruta de destino
        self.assertEqual(g2.consolidado.operador_destino, self.otro)

    def test_cambiar_operador_del_grupo(self):
        self.solicitud_con_guias({'numero': 1}, {'numero': 2, 'dest_doc': '20100070971'})
        grupo = Consolidado.objects.get()
        self.assertEqual(grupo.operador_destino, self.aqp)  # propuesto por Operadores de destino
        srv.asignar_operador_destino(grupo, self.otro, self.admin)
        self.assertEqual(set(grupo.guias.values_list('operador_destino', flat=True)), {self.otro.pk})
        self.assertTrue(GuiaCliente.objects.get(numero='1').bitacora.filter(
            detalle__startswith='Operador de destino').exists())

    def test_llegada_en_custodia_y_luego_reparto(self):
        self.solicitud_con_guias({'numero': 1}, {'numero': 2, 'dest_doc': '20100070971', 'dest_nombre': 'Otro'})
        self.recoger(1, 2)
        grupo = self.despachar(Consolidado.objects.get())
        # solo su operador de destino lo ve en la lista del celular
        self.assertEqual([x['id'] for x in srv.pendientes(self.aqp, 'LLEGADA')], [grupo.pk])
        self.assertEqual(srv.pendientes(self.otro, 'LLEGADA'), [])
        srv.registrar_llegada(self.aqp, grupo.qr_texto, foto=foto(), destino='CUSTODIA')
        self.assertEqual(set(GuiaCliente.objects.values_list('estado__codigo', flat=True)), {'EN_CUSTODIA'})
        self.assertFalse(GuiaCliente.objects.filter(ultimo_tramo__isnull=False).exists())
        # en custodia no se entrega sin salir a reparto
        with self.assertRaises(srv.ErrorOperador) as e:
            srv.registrar_entrega(self.aqp, self.qr(1), foto=foto(), dni='45678912')
        self.assertIn('Salida a reparto', str(e.exception))
        self.assertEqual(len(srv.pendientes(self.aqp, 'REPARTO')), 2)
        self.assertEqual(srv.pendientes(self.otro, 'REPARTO'), [])
        guia, emitidas = srv.registrar_reparto(self.aqp, self.qr(1))
        guia.refresh_from_db()
        self.assertEqual(guia.estado.codigo, 'EN_REPARTO')
        self.assertIsNotNone(guia.ultimo_tramo)
        self.assertEqual(GuiaCliente.objects.get(numero='2').estado.codigo, 'EN_CUSTODIA')  # otro destinatario
        with self.assertRaises(srv.ErrorOperador) as e:
            srv.registrar_reparto(self.aqp, self.qr(1))
        self.assertTrue(e.exception.repetida)
        srv.registrar_entrega(self.aqp, self.qr(1), foto=foto(), dni='45678912', nombre='Ana')
        self.assertEqual(GuiaCliente.objects.get(numero='1').estado.codigo, 'ENTREGADO')

    def test_llegada_directa_a_reparto(self):
        self.solicitud_con_guias({'numero': 1})
        self.recoger(1)
        grupo = self.despachar(Consolidado.objects.get())
        srv.registrar(self.aqp, 'LLEGADA', grupo.qr_texto, foto=foto(), destino='REPARTO')
        self.assertEqual(GuiaCliente.objects.get().estado.codigo, 'EN_REPARTO')

    def test_celular_ofrece_reparto_o_custodia(self):
        self.solicitud_con_guias({'numero': 1})
        self.recoger(1)
        grupo = self.despachar(Consolidado.objects.get())
        self.client.force_login(self.aqp)
        self.assertContains(self.client.get(reverse('operador_logistico:movil')), 'Queda en custodia en mi casa')
        r = self.client.post(reverse('operador_logistico:movil_registrar'),
                             {'paso': 'LLEGADA', 'qr': grupo.qr_texto, 'destino': 'CUSTODIA', 'foto': foto()})
        self.assertTrue(r.json()['ok'], r.json())
        self.assertEqual(GuiaCliente.objects.get().estado.codigo, 'EN_CUSTODIA')

    def test_pantallas_de_destino(self):
        self.solicitud_con_guias({'numero': 1})
        grupo = Consolidado.objects.get()
        agencia = self.transportista()
        self.client.force_login(self.admin)
        datos = {'accion': 'plan_destino', 'grupo': grupo.pk, 'transportista': agencia.pk, 'embarque_direccion': '',
                 'embarque_ubigeo': '', 'llegada_direccion': 'Agencia AQP', 'llegada_ubigeo': '040101',
                 'operador': self.otro.pk}
        r = self.client.post(reverse('operador_logistico:rutas'), datos)
        self.assertEqual(r.status_code, 302)
        grupo.refresh_from_db()
        self.assertEqual((grupo.transportista, grupo.operador_destino), (agencia, self.otro))
        r = self.client.post(reverse('operador_logistico:planificacion'), dict(datos, operador=self.aqp.pk))
        self.assertEqual(Consolidado.objects.get(pk=grupo.pk).operador_destino, self.aqp)
        r = self.client.get(reverse('operador_logistico:rutas'))
        self.assertContains(r, 'Ruta de destino')
        self.assertContains(r, 'Agencia Sur SAC')
        self.assertContains(self.client.get(reverse('operador_logistico:planificacion')), 'Agencia AQP')
        r = self.client.post(reverse('operador_logistico:operadores_destino'),
                             {'accion': 'guardar', 'departamento': 'la libertad', 'operador': self.otro.pk})
        self.assertTrue(OperadorDestino.objects.filter(departamento='LA LIBERTAD', usuario=self.otro).exists())
        g = GuiaCliente.objects.get()
        self.assertContains(self.client.get(reverse('operador_logistico:solicitud', args=[g.solicitud_id])),
                            'Recibe en destino')
