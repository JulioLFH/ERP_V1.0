"""v1.117.21: la solicitud de recojo que entra por correo o WhatsApp deja, además de su oportunidad ganada en el CRM,
una cotización en borrador con una línea por guía (precio por completar)."""
from decimal import Decimal as D

from django.urls import reverse

from ventas.crm_canales import whatsapp_entrante
from ventas.crm_web import procesar_correo
from ventas.models import Cotizacion, Oportunidad

from . import servicios as srv
from .cotizacion import cotizacion_de
from .tests import RUC_CLIENTE, Base, correo, xml_guia


class CotizacionBorradorTest(Base):
    def correo_con_guias(self, *numeros, **kw):
        return procesar_correo(correo('despachos@cliente.pe', 'Pedidos', 'Bultos: 6', [
            (f'EG01-{n}.xml', xml_guia(numero=n, **kw), 'application/xml') for n in numeros]))

    def test_correo_con_guias_deja_cotizacion_borrador(self):
        sol = self.correo_con_guias(201, 202, peso='36.00', bultos=3)
        o = Oportunidad.objects.get()
        cot = Cotizacion.objects.get()
        self.assertEqual((cot.tipo, cot.estado, cot.tercero_id, cot.oportunidad_id), ('COT', 'PENDIENTE',
                                                                                       self.cliente.pk, o.pk))
        self.assertEqual(o.cotizacion_id, cot.pk)
        self.assertEqual(cotizacion_de(sol), cot)
        self.assertTrue(cot.numero.startswith('CT01-'))
        self.assertIn(f'solicitud de recojo {sol.numero}', cot.glosa)
        self.assertEqual(cot.condicion_pago, 'Crédito 30 días')
        lineas = list(cot.items.values_list('descripcion', 'cantidad', 'precio_unitario'))
        self.assertEqual(lineas, [
            ('Servicio de transporte de carga · Guía EG01-201 · destino AREQUIPA · Destino Arequipa SAC · 3 bultos · '
             '36 kg', D('1'), D('0')),
            ('Servicio de transporte de carga · Guía EG01-202 · destino AREQUIPA · Destino Arequipa SAC · 3 bultos · '
             '36 kg', D('1'), D('0'))])
        self.assertEqual(cot.total, D('0'))
        # el segundo correo se une a la misma solicitud: su guía entra en la misma cotización, sin duplicar
        self.correo_con_guias(202, 203)
        self.assertEqual(Cotizacion.objects.count(), 1)
        self.assertEqual(cot.items.count(), 3)

    def test_whatsapp_sin_guias_lleva_una_linea_que_cambia_al_escanear(self):
        sol = whatsapp_entrante({'from': '51987654321', 'type': 'text', 'text': {'body': 'Bultos: 2'}})
        cot = cotizacion_de(sol)
        self.assertEqual(list(cot.items.values_list('descripcion', flat=True)),
                         [f'Recojo y transporte de carga · solicitud {sol.numero} (2 bultos indicados)'])
        srv.registrar_recojo(self.admin, f'{RUC_CLIENTE}|09|EG02|77')  # guía sin XML: datos pendientes
        self.assertEqual(list(cot.items.values_list('descripcion', flat=True)),
                         ['Servicio de transporte de carga · Guía EG02-77 · datos pendientes'])
        srv.registrar_guia_xml(xml_guia(serie='EG02', numero=77), self.cliente)  # llega su XML: la línea se completa
        self.assertIn('destino AREQUIPA', cot.items.get().descripcion)

    def test_guia_qr_que_toma_su_numero_real_deja_una_sola_linea(self):
        """v1.117.34: SUNAT no respondió al escanear (la guía quedó «QR-…»); al leerla después toma su serie y número
        reales y su línea de la cotización pasa a ese número, sin dejar la de «QR-…»."""
        from unittest.mock import patch

        from . import lector_qr
        from .tests_qr_sunat import URL, pdf_sunat_columnas
        sol = whatsapp_entrante({'from': '51987654321', 'type': 'text', 'text': {'body': 'Bultos: 2'}})
        cot = cotizacion_de(sol)
        with patch.object(lector_qr, '_descargar', side_effect=TimeoutError('lento')):
            g = srv.registrar_recojo(self.admin, URL, solicitud=sol)
        g.refresh_from_db()
        self.assertEqual(g.serie, 'QR')
        [linea] = cot.items.all()
        self.assertIn(f'Guía {g.numero_completo} · datos pendientes', linea.descripcion)
        linea.precio_unitario = D('80')  # comercial ya le puso precio: se conserva
        linea.save()
        with patch.object(lector_qr, '_descargar', return_value=pdf_sunat_columnas('00000903')):
            self.assertTrue(srv.completar_desde_sunat(g))
        [linea] = cot.items.all()
        self.assertTrue(linea.descripcion.startswith('Servicio de transporte de carga · Guía EG07-903 · destino PIURA'))
        self.assertEqual(linea.precio_unitario, D('80'))

    def test_linea_de_guia_que_ya_no_esta_sale(self):
        sol = self.correo_con_guias(501, 502)
        cot = cotizacion_de(sol)
        type(sol.guias.get(numero='502')).objects.filter(numero='502').update(solicitud=None)
        srv.registrar_guia_xml(xml_guia(numero=503), self.cliente, sol)  # al cargar otra, la de la 502 sale
        self.assertEqual(sorted(d.split(' · ')[1] for d in cot.items.values_list('descripcion', flat=True)),
                         ['Guía EG01-501', 'Guía EG01-503'])

    def test_cotizacion_ya_trabajada_no_se_toca(self):
        sol = self.correo_con_guias(301)
        cot = cotizacion_de(sol)
        linea = cot.items.get()
        linea.precio_unitario = D('150')
        linea.save()
        Cotizacion.objects.filter(pk=cot.pk).update(estado='APROBADO')
        srv.registrar_guia_xml(xml_guia(numero=302), self.cliente, sol)
        self.assertEqual(list(cot.items.values_list('precio_unitario', flat=True)), [D('150.0000')])

    def test_se_ve_en_la_solicitud_y_en_la_oportunidad(self):
        sol = self.correo_con_guias(401)
        cot = cotizacion_de(sol)
        self.client.force_login(self.admin)
        r = self.client.get(reverse('operador_logistico:solicitud', args=[sol.pk]))
        self.assertContains(r, cot.numero)
        self.assertContains(r, 'falta el precio')
        r = self.client.get(reverse('crm:oportunidad', args=[sol.oportunidad_id]))
        self.assertContains(r, cot.numero)
        self.assertEqual(self.client.get(reverse('ventas:cot_detalle', args=[cot.pk])).status_code, 200)
