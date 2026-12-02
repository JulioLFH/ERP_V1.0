"""v1.117.49: agencias de envío con sus sedes (donde se deja la carga y donde llega) y la guía remitente del despacho
otra vez agrupada por departamento y provincia de destino."""
from django.urls import reverse

from . import servicios as srv
from .models import AgenciaEnvio, Consolidado, GuiaCliente
from .tests import RUC_CLIENTE, Base, foto


class AgenciasTest(Base):
    def setUp(self):
        super().setUp()
        self.op = self.usuario('op', ['operador_logistico'], ['operador_logistico.operar'])

    def agencia(self):
        agencia, creada = srv.registrar_agencia('20 100 000 001', 'Transportes Envío Rápido SAC', 'Envío Rápido',
                                                '01 400 1234')
        self.assertTrue(creada)
        victoria = srv.agregar_sede(agencia, 'La Victoria', 'Av. Luna Pizarro 450', '150115', embarque=True)
        aqp = srv.agregar_sede(agencia, 'Arequipa Parra', 'Av. Parra 300', '040101', llegada=True)
        return agencia, victoria, aqp

    def test_registra_la_agencia_con_sus_sedes(self):
        agencia, victoria, aqp = self.agencia()
        self.assertEqual((agencia.tercero.tipo, agencia.tercero.numero_doc), ('PROVEEDOR', '20100000001'))
        self.assertEqual((victoria.departamento, victoria.provincia, victoria.distrito), ('LIMA', 'LIMA', 'LA VICTORIA'))
        self.assertEqual(victoria.lugar, 'LA VICTORIA - LIMA')
        # el mismo RUC no se duplica: se actualiza
        otra, creada = srv.registrar_agencia('20100000001', '', 'Envío Rápido Express')
        self.assertFalse(creada)
        self.assertEqual((otra.pk, str(otra)), (agencia.pk, 'Envío Rápido Express'))
        for mal in [dict(ruc='123', razon_social='X SAC'), dict(ruc='20100000099', razon_social='')]:
            with self.assertRaises(srv.ErrorOperador):
                srv.registrar_agencia(**mal)
        with self.assertRaises(srv.ErrorOperador):
            srv.agregar_sede(agencia, 'Sin uso', 'Av. Uno 1', '150115')
        with self.assertRaises(srv.ErrorOperador):
            srv.agregar_sede(agencia, 'Mal ubigeo', 'Av. Uno 1', '999999', embarque=True)

    def test_despacho_con_las_sedes_de_la_agencia(self):
        agencia, victoria, aqp = self.agencia()
        self.solicitud_con_guias({'numero': 1})
        srv.registrar_recojo(self.op, f'{RUC_CLIENTE}|09|EG01|1')
        grupo = Consolidado.objects.get()
        self.assertEqual(srv.sedes_de_llegada(grupo), [aqp])
        srv.planificar_destino(grupo, self.admin, sede_embarque=victoria, sede_llegada=aqp)
        grupo.refresh_from_db()
        self.assertTrue(grupo.planificado)
        self.assertEqual((grupo.transportista, grupo.agencia_destino), (agencia.tercero, agencia.tercero))
        self.assertEqual((grupo.embarque_direccion, grupo.embarque_ubigeo), ('Av. Luna Pizarro 450', '150115'))
        # la guía remitente sale de la sede de La Victoria y llega a la sede de destino
        srv.confirmar_grupo(grupo, self.admin)
        gr = srv.emitir_consolidada(grupo, self.admin)
        self.assertEqual((gr.partida_direccion, gr.partida_ubigeo), ('Av. Luna Pizarro 450', '150115'))
        self.assertEqual((gr.llegada_direccion, gr.llegada_ubigeo), ('Av. Parra 300', '040101'))
        # el operador de recojo ve la agencia y la sede donde deja la carga, y da la conformidad con la foto
        [item] = srv.pendientes(self.op, 'EMBARQUE')
        self.assertIn('Envío Rápido', item['titulo'])
        self.assertIn('Sede La Victoria', item['detalle'])
        srv.registrar_embarque(self.op, grupo.qr_texto, foto=foto(), numero='0045-778')
        g = GuiaCliente.objects.get()
        self.assertEqual(g.estado.codigo, 'EN_TRAYECTO')
        self.assertIn('Entregada en Envío Rápido (sede La Victoria)', g.bitacora.latest('id').detalle)
        # el siguiente despacho a ese destino ya viene planificado con las mismas sedes
        self.solicitud_con_guias({'numero': 2})
        nuevo = Consolidado.objects.get(estado='ARMANDO')
        self.assertEqual((nuevo.sede_embarque, nuevo.sede_llegada), (victoria, aqp))

    def test_sede_de_otra_agencia_no_se_mezcla(self):
        agencia, victoria, aqp = self.agencia()
        otra, _ = srv.registrar_agencia('20100000002', 'Otra Agencia SAC')
        self.solicitud_con_guias({'numero': 1})
        with self.assertRaises(srv.ErrorOperador):
            srv.planificar_destino(Consolidado.objects.get(), self.admin, otra.tercero, sede_embarque=victoria)

    def test_pantalla_de_agencias_y_plan_desde_el_tablero(self):
        self.client.force_login(self.admin)
        url = reverse('operador_logistico:agencias')
        self.assertContains(self.client.get(url), 'Aún no hay agencias de envío')
        self.client.post(url, {'accion': 'agencia', 'ruc': '20100000001', 'razon_social': 'Envío Rápido SAC',
                               'nombre': 'Envío Rápido'})
        agencia = AgenciaEnvio.objects.get()
        self.client.post(url, {'accion': 'sede', 'agencia': agencia.pk, 'nombre': 'La Victoria',
                               'direccion': 'Av. Luna Pizarro 450', 'ubigeo': '150115', 'embarque': '1'})
        self.client.post(url, {'accion': 'sede', 'agencia': agencia.pk, 'nombre': 'Arequipa',
                               'direccion': 'Av. Parra 300', 'ubigeo': '040101', 'llegada': '1'})
        r = self.client.get(url)
        self.assertContains(r, 'Av. Luna Pizarro 450')
        self.assertContains(r, 'Se deja la carga')
        victoria, aqp = agencia.sedes.order_by('pk')
        self.solicitud_con_guias({'numero': 1})
        grupo = Consolidado.objects.get()
        tablero = reverse('operador_logistico:planificacion')
        self.assertContains(self.client.get(tablero), 'Envío Rápido · La Victoria (LA VICTORIA')
        self.client.post(tablero, {'accion': 'plan_destino', 'grupo': grupo.pk, 'sede_embarque': victoria.pk,
                                   'sede_llegada': aqp.pk, 'transportista': '', 'embarque_direccion': '',
                                   'llegada_direccion': ''})
        grupo.refresh_from_db()
        self.assertEqual((grupo.sede_embarque, grupo.llegada_direccion), (victoria, 'Av. Parra 300'))
        self.client.post(url, {'accion': 'quitar_sede', 'fila': victoria.pk})
        self.assertNotContains(self.client.get(tablero), 'Envío Rápido · La Victoria (LA VICTORIA')


class EditarAgenciaTest(Base):
    """v1.117.50: la agencia y sus sedes se editan, con su ubigeo."""

    def test_edita_agencia_y_sede(self):
        agencia, _ = srv.registrar_agencia('10400000001', 'Courier Prueba', direccion='Av. 28 de Julio 1204',
                                           ubigeo='150115')
        self.assertEqual((agencia.tercero.direccion, agencia.tercero.ubigeo), ('Av. 28 de Julio 1204', '150115'))
        srv.editar_agencia(agencia, 'Courier Prueba EIRL', 'CP Courier', '999000111', 'Av. Grau 10', '150101')
        agencia.refresh_from_db()
        agencia.tercero.refresh_from_db()
        self.assertEqual((str(agencia), agencia.tercero.nombre, agencia.tercero.ubigeo, agencia.telefono),
                         ('CP Courier', 'Courier Prueba EIRL', '150101', '999000111'))
        with self.assertRaises(srv.ErrorOperador):
            srv.editar_agencia(agencia, 'Courier Prueba EIRL', ubigeo='123')
        # la sede corregida pasa a los despachos que aún no salen
        sede = srv.agregar_sede(agencia, '', 'Av. 28 de Julio 1204', '150115', embarque=True)
        self.solicitud_con_guias({'numero': 1})
        grupo = Consolidado.objects.get()
        srv.planificar_destino(grupo, self.admin, sede_embarque=sede)
        sede, n = srv.editar_sede(sede, 'La Victoria', 'Av. 28 de Julio 1250', '150115', embarque=True, llegada=True)
        grupo.refresh_from_db()
        self.assertEqual((n, sede.nombre, sede.llegada, grupo.embarque_direccion),
                         (1, 'La Victoria', True, 'Av. 28 de Julio 1250'))
        with self.assertRaises(srv.ErrorOperador):
            srv.editar_sede(sede, 'X', 'Av. 28 de Julio 1250', '150115')  # sin uso

    def test_pantalla_de_edicion(self):
        agencia, _ = srv.registrar_agencia('10400000001', 'Courier Prueba')
        sede = srv.agregar_sede(agencia, 'La Victoria', 'Av. 28 de Julio 1204', '150115', embarque=True)
        self.client.force_login(self.admin)
        url = reverse('operador_logistico:agencias')
        r = self.client.get(url, {'editar_sede': sede.pk})
        self.assertContains(r, 'Editar sede La Victoria')
        self.assertContains(r, 'data-valor="150115"')
        self.assertContains(self.client.get(url, {'editar_agencia': agencia.pk}), 'Editar agencia')
        r = self.client.post(url, {'accion': 'editar_sede', 'fila': sede.pk, 'nombre': 'La Victoria',
                                   'direccion': 'Av. 28 de Julio 1204', 'ubigeo': '150101', 'llegada': '1'})
        self.assertEqual(r.status_code, 302)
        sede.refresh_from_db()
        self.assertEqual((sede.ubigeo, sede.distrito, sede.embarque, sede.llegada), ('150101', 'LIMA', False, True))
        r = self.client.post(url, {'accion': 'editar_sede', 'fila': sede.pk, 'direccion': 'Av. 28 de Julio 1204',
                                   'ubigeo': '', 'llegada': '1'})
        self.assertIn(f'editar_sede={sede.pk}', r['Location'])  # con error vuelve a la edición
        r = self.client.post(url, {'accion': 'editar_agencia', 'fila': agencia.pk, 'razon_social': 'Courier Prueba SAC',
                                   'nombre': 'JF', 'direccion': 'Av. Grau 10', 'ubigeo': '150115', 'telefono': ''})
        agencia.tercero.refresh_from_db()
        self.assertEqual((agencia.tercero.nombre, agencia.tercero.ubigeo), ('Courier Prueba SAC', '150115'))
        # v1.117.51: basta escribir el código en la casilla Ubigeo
        self.client.post(url, {'accion': 'sede', 'agencia': agencia.pk, 'nombre': 'Iquitos', 'direccion': 'Jr. Lima 1',
                               'ubigeo_codigo': ' 160101 ', 'llegada': '1'})
        iquitos = agencia.sedes.get(nombre='Iquitos')
        self.assertEqual((iquitos.ubigeo, iquitos.provincia), ('160101', 'MAYNAS'))
        self.assertContains(self.client.get(url, {'editar_sede': iquitos.pk}), 'data-ubigeo-codigo')
        # v1.117.52: la casilla manda sobre la lista, y el código postal (5 números) no se guarda en silencio
        self.client.post(url, {'accion': 'editar_sede', 'fila': iquitos.pk, 'direccion': 'Jr. Lima 1',
                               'ubigeo_codigo': '160112', 'ubigeo': '160101', 'llegada': '1'})
        iquitos.refresh_from_db()
        self.assertEqual(iquitos.ubigeo, '160112')
        r = self.client.post(url, {'accion': 'editar_sede', 'fila': iquitos.pk, 'direccion': 'Jr. Lima 1',
                                   'ubigeo_codigo': '15033', 'ubigeo': '160112', 'llegada': '1'}, follow=True)
        self.assertContains(r, 'es un código postal')
        iquitos.refresh_from_db()
        self.assertEqual(iquitos.ubigeo, '160112')


class PorProvinciaTest(Base):
    """La guía remitente agrupa por departamento y provincia de destino (lo pidió el operador logístico)."""

    def test_cada_provincia_su_despacho(self):
        self.solicitud_con_guias({'numero': 1}, {'numero': 2, 'ubigeo': '040201', 'direccion': 'Jr. Camaná 5'},
                                 {'numero': 3})
        g1, g2, g3 = (GuiaCliente.objects.get(numero=n) for n in '123')
        self.assertEqual(g1.consolidado, g3.consolidado)
        self.assertNotEqual(g1.consolidado, g2.consolidado)
        self.assertEqual((g2.consolidado.departamento, g2.consolidado.provincia), ('AREQUIPA', 'CAMANÁ'))
        self.assertEqual(g2.consolidado.destino, 'CAMANÁ (AREQUIPA)')
        with self.assertRaises(srv.ErrorOperador):
            srv.mover_guia(g2, g1.consolidado, self.admin)

    def test_la_migracion_separa_lo_que_se_estaba_agrupando(self):
        from importlib import import_module

        from django.apps import apps
        self.solicitud_con_guias({'numero': 1}, {'numero': 2, 'ubigeo': '040201', 'direccion': 'Jr. Camaná 5'})
        g1, g2 = (GuiaCliente.objects.get(numero=n) for n in '12')
        viejo = g1.consolidado  # como lo dejaba la v1.117.25: todo Arequipa en un grupo
        GuiaCliente.objects.filter(pk=g2.pk).update(consolidado=viejo)
        Consolidado.objects.filter(pk=viejo.pk).update(provincia='AREQUIPA')
        Consolidado.objects.exclude(pk=viejo.pk).delete()
        import_module('operador_logistico.migrations.0013_agencias_envio').por_provincia(apps, None)
        g1.refresh_from_db()
        g2.refresh_from_db()
        self.assertEqual(g1.consolidado_id, viejo.pk)
        self.assertNotEqual(g2.consolidado_id, viejo.pk)
        self.assertEqual((g2.consolidado.provincia, g2.consolidado.numero), ('CAMANÁ', f'CL-{g2.consolidado_id:06d}'))
