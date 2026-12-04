"""v1.117.31: el pedido de recojo con formato (RECOJO / ENTREGA, o la plantilla Excel): una solicitud por cada
dirección de recojo, el QR leído del PDF, la solicitud «Observada» si algo no cuadra, el recojo destino por destino con
validación y la guía transportista (31) del recojo. v1.117.32: el pedido no trae guías (PRODUCTO y CANTIDAD por
ENTREGA): entran al escanearlas y la escaneada por error se quita. Nunca se consulta SUNAT de verdad: las guías y sus
QR se arman aquí (datos ficticios)."""
import zlib
from unittest.mock import patch

from django.urls import reverse

from ventas.crm_web import procesar_correo

from . import entrada, lector_qr, pedido
from . import rutas as rr
from . import servicios as srv
from .models import GuiaCliente, SolicitudRecojo
from .tests import RUC_CLIENTE, Base, correo, xml_guia

URL_A = 'https://e-factura.sunat.gob.pe/v1/contribuyente/gre/comprobantes/descargaqr?hashqr=QUFBQS9iYmIrY2Nj'
URL_B = 'https://e-factura.sunat.gob.pe/v1/contribuyente/gre/comprobantes/descargaqr?hashqr=QkJCQi9kZGQrZWVl'
URL_C = 'https://e-factura.sunat.gob.pe/v1/contribuyente/gre/comprobantes/descargaqr?hashqr=Q0NDQy9mZmYrZ2dn'


def pdf_con_qr(texto_qr, lineas=(), bits=8):
    """PDF con la imagen del QR (como la representación impresa de la guía) y unas líneas de texto."""
    import zxingcpp
    vista = memoryview(zxingcpp.write_barcode(zxingcpp.BarcodeFormat.QRCode, texto_qr, 132, 132))
    alto, ancho = vista.shape
    crudo = vista.tobytes()
    if bits == 1:
        fila = (ancho + 7) // 8
        empacado = bytearray(fila * alto)
        for y in range(alto):
            for x in range(ancho):
                if crudo[y * ancho + x] > 127:
                    empacado[y * fila + (x >> 3)] |= 0x80 >> (x & 7)
        crudo = bytes(empacado)
    imagen = zlib.compress(crudo)

    def esc(s):
        return s.replace('\\', '\\\\').replace('(', '\\(').replace(')', '\\)')
    flujo = (b'q 132 0 0 132 420 640 cm /Im0 Do Q ' + ' '.join(
        f'BT /F1 9 Tf 1 0 0 1 40 {780 - 14 * i} Tm ({esc(t)}) Tj ET' for i, t in enumerate(lineas)).encode('latin-1'))
    objetos = [b'<< /Type /Catalog /Pages 2 0 R >>',
               b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
               b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 842] /Contents 4 0 R '
               b'/Resources << /Font << /F1 5 0 R >> /XObject << /Im0 6 0 R >> >> >>',
               b'<< /Length %d >>\nstream\n' % len(flujo) + flujo + b'\nendstream',
               b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>',
               b'<< /Type /XObject /Subtype /Image /Width %d /Height %d /ColorSpace /DeviceGray /BitsPerComponent %d '
               b'/Filter /FlateDecode /Length %d >>\nstream\n' % (ancho, alto, bits, len(imagen)) + imagen +
               b'\nendstream']
    salida, posiciones = bytearray(b'%PDF-1.4\n'), []
    for n, obj in enumerate(objetos, 1):
        posiciones.append(len(salida))
        salida += b'%d 0 obj\n' % n + obj + b'\nendobj\n'
    xref = len(salida)
    salida += b'xref\n0 %d\n0000000000 65535 f \n' % (len(objetos) + 1)
    for pos in posiciones:
        salida += b'%010d 00000 n \n' % pos
    salida += b'trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n' % (len(objetos) + 1, xref)
    return bytes(salida)


def confirmar_llegadas(sol):
    """v1.117.59: la guía transportista solo se emite con el punto de llegada confirmado."""
    for g in srv.por_confirmar_llegada(sol):
        srv.poner_llegada_grt(g, confirmar=True)


def pdf_guia(serie, numero, url):
    """PDF de la guía que no es de SUNAT (formato propio del cliente): solo su QR y su número."""
    return pdf_con_qr(url, [f'GUIA DE REMISION REMITENTE ELECTRONICA {serie}-{int(numero):08d}', 'Representacion impresa'])


XML = 'application/xml'
PDF = 'application/pdf'
SIN_GUIAS = """RECOJO: Av. Los Frutales 450, La Molina
FECHA: 30/11/2026

ENTREGA: Av. Ejército 100, Arequipa - Arequipa - Arequipa
PRODUCTO: Mochilas
CANTIDAD: 3

ENTREGA: Av. Bolognesi 50, Tacna - Tacna - Tacna
PRODUCTO: Monitores
CANTIDAD: 2
"""
CUERPO = """Buenos días, por favor recoger:

RECOJO: Av. Los Frutales 450, La Molina
CONTACTO: Rosa 999 111 222
FECHA: 30/11/2026

ENTREGA: Av. Ejército 100, Arequipa - Arequipa - Arequipa
GUIAS: EG01-1, EG01-2

ENTREGA: Av. Bolognesi 50, Tacna - Tacna - Tacna
GUIAS: EG01-3
"""


class FormatoTest(Base):
    def test_linea_cortada_por_el_correo(self):
        """v1.117.53: Gmail corta la línea larga del RECOJO; la continuación se une a la dirección."""
        p = pedido.leer_texto('RECOJO: Carret. Panamericana Sur Km. 38, BSF Almacenes del Perú, módulo\n'
                              'A-01, Punta Hermosa\nCONTACTO: Despachos 987 654 321\n\n'
                              'ENTREGA: Av. Sánchez Cerro 1250,\nPiura - Piura - Piura\nCANTIDAD: 2\n\nGracias.')
        [r] = p['recojos']
        self.assertEqual(r['direccion'], 'Carret. Panamericana Sur Km. 38, BSF Almacenes del Perú, módulo A-01, '
                                         'Punta Hermosa')
        self.assertEqual(r['entregas'][0]['direccion'], 'Av. Sánchez Cerro 1250, Piura - Piura - Piura')

    def test_lee_varios_recojos_y_entregas(self):
        p = pedido.leer_texto(CUERPO + '\nRECOJO: Panamericana Sur Km 38, Lurín\nENTREGA: Real Plaza, Piura - Piura - '
                                       'Piura\nGUIAS: T003-00015387\nGUIAS: ninguna')
        self.assertEqual(len(p['recojos']), 2)
        r1, r2 = p['recojos']
        self.assertEqual(r1['ubigeo'], '150114')
        self.assertEqual(r1['contacto'], 'Rosa 999 111 222')
        self.assertEqual([e['guias'] for e in r1['entregas']], [['EG01-1', 'EG01-2'], ['EG01-3']])
        self.assertEqual([e['ubigeo'] for e in r1['entregas']], ['040101', '230101'])
        self.assertEqual(r2['ubigeo'], '150119')
        self.assertEqual(r2['entregas'][0]['guias'], ['T003-15387'])
        self.assertEqual(len(p['errores']), 1)
        self.assertIn('SERIE-NÚMERO', p['errores'][0])

    def test_sin_formato_no_hay_recojos(self):
        self.assertEqual(pedido.leer_texto('Hola, tenemos carga para mañana.')['recojos'], [])
        p = pedido.leer_texto('ENTREGA: Arequipa\nGUIAS: EG01-1')
        self.assertIn('ENTREGA antes de RECOJO', p['errores'][0])

    def test_la_plantilla_excel_se_lee_igual_que_el_texto(self):
        p = pedido.leer_excel(pedido.plantilla_excel())
        self.assertEqual(len(p['recojos']), 1)
        r = p['recojos'][0]
        self.assertEqual(r['ubigeo'], '150114')
        self.assertEqual(r['bultos'], 17)
        self.assertEqual([(e['producto'], e['bultos'], e['guias']) for e in r['entregas']],
                         [('Mochilas y cartucheras', 5, []), ('Útiles escolares', 12, [])])
        self.assertEqual(r['entregas'][1]['ubigeo'], '160113')
        self.assertEqual(pedido.leer_texto(pedido.TEXTO_FORMATO)['recojos'][0]['entregas'], r['entregas'])

    def test_sin_guias_con_producto_y_cantidad(self):
        """v1.117.32: el pedido ya no lleva guías; PRODUCTO y CANTIDAD van por ENTREGA (antes de la primera ENTREGA
        valen para todo el RECOJO)."""
        p = pedido.leer_texto('RECOJO: Jr. Cosmos 421, Santiago de Surco\nPRODUCTO: Monitor táctil\n'
                              'ENTREGA: Av. Antigua Panamericana Sur Mz 39 Lt 02, Chilca - Cañete - Lima\nCANTIDAD: 1\n'
                              'ENTREGA: Av. Ejército 100, Arequipa - Arequipa - Arequipa\nTIPO DE PRODUCTO: Mochilas\n'
                              'BULTOS: 4')
        self.assertEqual(p['errores'], [])
        r = p['recojos'][0]
        self.assertEqual(r['ubigeo'], '150140')
        self.assertEqual(r['bultos'], 5)
        self.assertEqual([(e['ubigeo'], e['producto'], e['bultos'], e['guias']) for e in r['entregas']],
                         [('150505', 'Monitor táctil', 1, []), ('040101', 'Mochilas', 4, [])])


class QrDelPdfTest(Base):
    def test_lee_el_qr_de_la_imagen_del_pdf(self):
        for bits in (8, 1):
            with self.subTest(bits=bits):
                self.assertEqual(lector_qr.qr_de_pdf(pdf_con_qr(URL_A, ['Guia EG01-1'], bits=bits)), [URL_A])

    def test_pdf_sin_qr_o_danado(self):
        from .tests_qr_sunat import pdf_texto
        self.assertEqual(lector_qr.qr_de_pdf(pdf_texto(['Sin QR'])), [])
        self.assertEqual(lector_qr.qr_de_pdf(b'%PDF-1.4 roto'), [])


@patch('operador_logistico.lector_qr.obtener_datos_de_enlace',
       side_effect=AssertionError('no se consulta SUNAT en el recojo con pedido'))
class CorreoConFormatoTest(Base):
    def enviar(self, cuerpo, adjuntos):
        procesar_correo(correo('Despachos@Cliente.pe', 'Pedido de recojo', cuerpo, adjuntos))
        return list(SolicitudRecojo.objects.order_by('pk'))

    def adjuntos_ok(self):
        return [('20512345678-09-EG01-1.xml', xml_guia('EG01', 1), XML),
                ('20512345678-09-EG01-1.pdf', pdf_guia('EG01', 1, URL_A), PDF),
                ('20512345678-09-EG01-2.xml', xml_guia('EG01', 2), XML),
                ('guia EG01-2.pdf', pdf_guia('EG01', 2, URL_B), PDF),
                ('EG01-3.xml', xml_guia('EG01', 3, ubigeo='230101', direccion='Av. Bolognesi 50, Tacna'), XML),
                ('otro.pdf', pdf_guia('EG01', 3, URL_C), PDF)]

    def test_pedido_completo_queda_listo_para_ruta(self, _):
        [sol] = self.enviar(CUERPO, self.adjuntos_ok())
        self.assertFalse(sol.observada, sol.observaciones)
        self.assertEqual(sol.almacen, 'Av. Los Frutales 450, La Molina')
        self.assertEqual(sol.almacen_ubigeo, '150114')
        self.assertEqual(sol.contacto, 'Rosa 999 111 222')
        self.assertEqual(len(sol.entregas), 2)
        g1 = GuiaCliente.objects.get(serie='EG01', numero='1')
        self.assertEqual(g1.qr_texto, URL_A)
        self.assertEqual(g1.solicitud, sol)
        self.assertTrue(g1.entrega_direccion.startswith('Av. Ejército 100'))
        self.assertEqual(GuiaCliente.objects.get(numero='3').qr_texto, URL_C)  # por el texto del PDF
        self.assertEqual(sol.guias.count(), 3)
        self.assertIn(sol, list(rr.pendientes(sol.fecha_recojo)))

    def test_dos_direcciones_de_recojo_son_dos_solicitudes(self, _):
        cuerpo = CUERPO + '\nRECOJO: Panamericana Sur Km 38, Lurín\nENTREGA: Av. Ejército 100, Arequipa - ' \
                          'Arequipa - Arequipa\nGUIAS: EG01-4\n'
        s1, s2 = self.enviar(cuerpo, self.adjuntos_ok())
        self.assertEqual((s1.pedido, s2.pedido), (s1.numero, s1.numero))
        self.assertEqual(s2.almacen_ubigeo, '150119')
        self.assertFalse(s1.observada, s1.observaciones)
        self.assertFalse(s2.observada, s2.observaciones)  # v1.117.32: la guía EG01-4 entra al escanearla
        self.assertEqual(s2.guias.count(), 0)
        self.assertIn(s2, list(rr.pendientes(s2.fecha_recojo)))
        self.assertEqual(Oportunidad_de(s1), 1)
        # v1.117.53: un correo es una sola oportunidad en el CRM, con sus dos solicitudes y una sola cotización
        from ventas.models import Cotizacion, Oportunidad
        s1.refresh_from_db()
        s2.refresh_from_db()
        o = Oportunidad.objects.get()
        self.assertEqual((s1.oportunidad_id, s2.oportunidad_id), (o.pk, o.pk))
        self.assertEqual(o.nombre, f'Solicitudes de recojo {s1.numero}, {s2.numero}: {s1.cliente.nombre}'[:150])
        cot = Cotizacion.objects.get(oportunidad=o)
        self.assertEqual(cot.items.count(), s1.guias.count())  # las guías de la primera (la segunda aún no tiene)

    def test_destino_distinto_al_del_pedido_queda_observado(self, _):
        cuerpo = CUERPO.replace('Av. Bolognesi 50, Tacna - Tacna - Tacna', 'Real Plaza, Piura - Piura - Piura')
        [sol] = self.enviar(cuerpo, self.adjuntos_ok())
        self.assertTrue(sol.observada)
        self.assertIn('EG01-3: según su guía va a TACNA, pero el pedido la manda a PIURA', sol.observaciones)

    def test_guia_solo_en_pdf_sin_datos_es_aviso(self, _):
        adjuntos = [a for a in self.adjuntos_ok() if a[0] != '20512345678-09-EG01-2.xml']
        [sol] = self.enviar(CUERPO, adjuntos)
        g2 = GuiaCliente.objects.get(serie='EG01', numero='2')
        self.assertEqual(g2.origen_datos, 'PDF')
        self.assertFalse(g2.datos_completos)
        self.assertEqual(g2.qr_texto, URL_B)
        self.assertFalse(sol.observada, sol.observaciones)  # v1.117.32: aviso, no observación
        self.assertIn('EG01-2: no se pudieron leer sus datos', sol.avisos)

    def test_pedido_sin_guias_ni_adjuntos(self, _):
        """v1.117.32: el pedido normal: RECOJO, ENTREGA, PRODUCTO y CANTIDAD; sin guías ni adjuntos."""
        [sol] = self.enviar(SIN_GUIAS, [])
        self.assertFalse(sol.observada, sol.observaciones)
        self.assertEqual([(e['producto'], e['bultos']) for e in sol.entregas], [('Mochilas', 3), ('Monitores', 2)])
        self.assertEqual(sol.bultos, 5)
        self.assertEqual(sol.guias.count(), 0)
        self.assertIn(sol, list(rr.pendientes(sol.fecha_recojo)))
        destinos = srv.avance_recojo(sol)['destinos']
        self.assertEqual([(d['clave'], d['productos'], d['bultos'], d['total']) for d in destinos],
                         [('AREQUIPA|AREQUIPA', ['Mochilas'], 3, 0), ('TACNA|TACNA', ['Monitores'], 2, 0)])

    def test_sin_producto_es_aviso(self, _):
        [sol] = self.enviar(SIN_GUIAS.replace('PRODUCTO: Monitores\n', ''), [])
        self.assertFalse(sol.observada, sol.observaciones)
        self.assertIn('no dice el tipo de producto', sol.avisos)

    def test_sin_formato_queda_observada_y_fuera_de_ruta(self, _):
        [sol] = self.enviar('Hola, tenemos carga.', [('a.xml', xml_guia('EG01', 9), XML)])
        self.assertTrue(sol.observada)
        self.assertIn('no cumple el formato', sol.observaciones)
        self.assertEqual(sol.guias.count(), 1)
        from django.utils import timezone
        self.assertNotIn(sol, list(rr.pendientes(timezone.localdate())))
        self.assertNotIn(sol.pk, [s['solicitud'] for s in srv.solicitudes_por_recoger(self.admin)])
        with self.assertRaises(rr.ErrorRuta):
            rr.agregar(sol, rr.nueva(sol.creado.date(), self.admin))
        entrada.levantar_observacion(sol, self.admin, 'Se llamó al cliente')
        sol.refresh_from_db()
        self.assertFalse(sol.observada)
        self.assertIn(sol.pk, [s['solicitud'] for s in srv.solicitudes_por_recoger(self.admin)])

    def test_el_pedido_en_excel(self, _):
        from openpyxl import Workbook
        import io
        libro = Workbook()
        h = libro.active
        h.append([t for _, t in pedido.COLUMNAS])
        h.append(['Av. Los Frutales 450', 'La Molina', 'Rosa', '', 'Av. Ejército 100', 'Arequipa - Arequipa - '
                  'Arequipa', 'Mochilas', 2])
        salida = io.BytesIO()
        libro.save(salida)
        [sol] = self.enviar('Adjunto el pedido.', [
            ('pedido.xlsx', salida.getvalue(), 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'),
            ('20512345678-09-EG01-1.xml', xml_guia('EG01', 1), XML),
            ('20512345678-09-EG01-1.pdf', pdf_guia('EG01', 1, URL_A), PDF)])
        self.assertFalse(sol.observada, sol.observaciones)
        self.assertEqual(sol.almacen_ubigeo, '150114')
        self.assertEqual(sol.entregas[0]['producto'], 'Mochilas')
        self.assertEqual(GuiaCliente.objects.get(numero='1').qr_texto, URL_A)


def Oportunidad_de(sol):  # noqa: N802
    from ventas.models import Oportunidad
    return Oportunidad.objects.filter(solicitudes_recojo=sol).count()


@patch('operador_logistico.lector_qr.obtener_datos_de_enlace',
       side_effect=AssertionError('no se consulta SUNAT en el recojo con pedido'))
class RecojoPorDestinoTest(Base):
    def setUp(self):
        super().setUp()
        with patch('operador_logistico.lector_qr.obtener_datos_de_enlace', side_effect=AssertionError):
            procesar_correo(correo('Despachos@Cliente.pe', 'Pedido', CUERPO, CorreoConFormatoTest.adjuntos_ok(None)))
        self.sol = SolicitudRecojo.objects.get()
        self.arequipa = 'AREQUIPA|AREQUIPA'
        self.tacna = 'TACNA|TACNA'

    def test_destinos_de_la_solicitud(self, _):
        destinos = srv.avance_recojo(self.sol)['destinos']
        self.assertEqual([(d['clave'], d['total'], d['faltan']) for d in destinos],
                         [(self.arequipa, 2, 2), (self.tacna, 1, 1)])
        self.assertTrue(destinos[0]['entregas'][0].startswith('Av. Ejército 100'))

    def test_escanea_en_su_destino(self, _):
        info = srv.verificar(self.admin, 'RECOJO', URL_A, solicitud=self.sol, destino=self.arequipa)
        self.assertIn('EG01-1', info['detalle'])
        g = srv.registrar_recojo(self.admin, URL_A, solicitud=self.sol, destino=self.arequipa)
        self.assertEqual(g.estado.codigo, 'CONFIRMADO')
        d = srv.avance_recojo(self.sol)['destinos'][0]
        self.assertEqual((d['recogidas'], d['faltan'], d['guias']), (1, 1, ['EG01-2']))

    def test_rechaza_la_guia_de_otro_destino(self, _):
        with self.assertRaisesMessage(srv.ErrorOperador, 'va a TACNA, no a AREQUIPA'):
            srv.verificar(self.admin, 'RECOJO', URL_C, solicitud=self.sol, destino=self.arequipa)
        with self.assertRaisesMessage(srv.ErrorOperador, 'va a AREQUIPA, no a TACNA'):
            srv.registrar_recojo(self.admin, URL_A, solicitud=self.sol, destino=self.tacna)
        self.assertEqual(GuiaCliente.objects.get(qr_texto=URL_A).estado.codigo, 'ATENDIDO')

    def test_guia_que_no_vino_en_el_pedido_entra_al_escanearla(self, _):
        """v1.117.32: SUNAT no responde: la guía entra igual a la solicitud, en el destino elegido, con sus datos
        pendientes (sin esperar a SUNAT dos veces)."""
        otra = URL_A.replace('QUFB', 'WFla')
        with patch('operador_logistico.lector_qr.obtener_datos_de_enlace', return_value=None) as sunat:
            info = srv.verificar(self.admin, 'RECOJO', otra, solicitud=self.sol, destino=self.arequipa)
            self.assertIn('datos pendientes', info['detalle'])
            g = srv.registrar_recojo(self.admin, otra, solicitud=self.sol, destino=self.arequipa)
        self.assertLessEqual(sunat.call_count, 2)
        g.refresh_from_db()
        self.assertEqual((g.solicitud, g.serie, g.estado.codigo, g.departamento), (self.sol, 'QR', 'CONFIRMADO',
                                                                                  'AREQUIPA'))
        self.assertTrue(g.entrega_direccion.startswith('Av. Ejército 100'))
        self.assertEqual(GuiaCliente.objects.count(), 4)
        d = srv.avance_recojo(self.sol)['destinos'][0]
        self.assertEqual((d['clave'], d['recogidas']), (self.arequipa, 1))

    def test_sunat_dice_otro_destino(self, _):
        from .tests import xml_guia as xg
        datos = lector_qr.leer_documento(xg('EG09', 5, ubigeo='230101', direccion='Tacna'))
        otra = URL_A.replace('QUFB', 'WFlb')
        with patch('operador_logistico.lector_qr.obtener_datos_de_enlace', return_value=datos):
            with self.assertRaisesMessage(srv.ErrorOperador, 'va a TACNA, no a AREQUIPA'):
                srv.verificar(self.admin, 'RECOJO', otra, solicitud=self.sol, destino=self.arequipa)
            with self.assertRaisesMessage(srv.ErrorOperador, 'va a TACNA'):
                srv.registrar_recojo(self.admin, otra, solicitud=self.sol, destino=self.arequipa)
            g = srv.registrar_recojo(self.admin, otra, solicitud=self.sol, destino=self.tacna)
        self.assertEqual((g.serie, g.numero, g.departamento), ('EG09', '5', 'TACNA'))

    def test_quitar_la_guia_escaneada_por_error(self, _):
        g = srv.registrar_recojo(self.admin, URL_A, solicitud=self.sol, destino=self.arequipa)
        d = srv.avance_recojo(self.sol)['destinos'][0]
        self.assertEqual(d['escaneadas'], [{'id': g.pk, 'numero': 'EG01-1', 'quitar': True}])
        self.client.force_login(self.admin)
        j = self.client.post(reverse('operador_logistico:movil_quitar'), {'solicitud': self.sol.pk, 'id': g.pk}).json()
        self.assertTrue(j['ok'], j)
        self.assertEqual(j['mensaje'], f'Guía EG01-1 quitada de {self.sol.numero}')
        self.assertFalse(GuiaCliente.objects.filter(pk=g.pk).exists())
        self.assertEqual(j['recojo']['destinos'][0]['escaneadas'], [])
        self.assertTrue(self.sol.bitacora.filter(detalle='Guía EG01-1 quitada (escaneada por error)').exists())
        # desde la solicitud en el ERP
        g2 = GuiaCliente.objects.get(qr_texto=URL_B)
        url = reverse('operador_logistico:solicitud', args=[self.sol.pk])
        self.assertContains(self.client.get(url), 'Quitar la guía EG01-2')
        r = self.client.post(url, {'accion': 'quitar_guia', 'guia': g2.pk}, follow=True)
        self.assertContains(r, f'Guía EG01-2 quitada de la solicitud {self.sol.numero}.')
        self.assertEqual(self.sol.guias.count(), 1)

    def test_no_se_quita_la_que_ya_tiene_guia_transportista(self, _):
        from logistica.models import Conductor, Vehiculo
        g = srv.registrar_recojo(self.admin, URL_C, solicitud=self.sol, destino=self.tacna)
        confirmar_llegadas(self.sol)
        srv.emitir_transportista_recojo(self.sol, self.admin, Vehiculo.objects.create(placa='A7A897'),
                                        Conductor.objects.create(numero_doc='44799506', nombres='Luis',
                                                                 apellidos='García', licencia='Q44799506'))
        g.refresh_from_db()
        self.assertFalse(srv.puede_quitarse(g))
        with self.assertRaisesMessage(srv.ErrorOperador, 'ya tiene su guía transportista'):
            srv.quitar_guia(g, self.admin)

    def test_lista_corta_por_destino(self, _):
        self.assertEqual(len(srv.pendientes(self.admin, 'RECOJO', self.sol, self.tacna)), 1)
        self.assertEqual(len(srv.pendientes(self.admin, 'RECOJO', self.sol, self.arequipa)), 2)
        self.assertEqual(len(srv.pendientes(self.admin, 'RECOJO', self.sol)), 3)

    def test_celular_envia_el_destino(self, _):
        self.client.force_login(self.admin)
        r = self.client.post(reverse('operador_logistico:movil_registrar'),
                             {'paso': 'RECOJO', 'qr': URL_A, 'solicitud': self.sol.pk, 'grupo_destino': self.tacna})
        self.assertFalse(r.json()['ok'])
        self.assertIn('no a TACNA', r.json()['mensaje'])
        r = self.client.post(reverse('operador_logistico:movil_registrar'),
                             {'paso': 'RECOJO', 'qr': URL_A, 'solicitud': self.sol.pk, 'grupo_destino': self.arequipa})
        self.assertTrue(r.json()['ok'], r.json())
        self.assertEqual(len(r.json()['recojo']['destinos']), 2)


class TransportistaRecojoTest(Base):
    def setUp(self):
        super().setUp()
        from logistica.models import Conductor, Vehiculo
        with patch('operador_logistico.lector_qr.obtener_datos_de_enlace', side_effect=AssertionError):
            procesar_correo(correo('Despachos@Cliente.pe', 'Pedido', CUERPO, CorreoConFormatoTest.adjuntos_ok(None)))
        self.sol = SolicitudRecojo.objects.get()
        self.vehiculo = Vehiculo.objects.create(placa='A7A897', marca='Hyundai')
        self.conductor = Conductor.objects.create(numero_doc='44799506', nombres='Luis', apellidos='García',
                                                  licencia='Q44799506')

    def test_una_guia_transportista_por_punto_de_llegada(self):
        """v1.117.59: ahora una por cada guía del cliente (antes, una por punto de llegada)."""
        for url, dest in ((URL_A, 'AREQUIPA|AREQUIPA'), (URL_B, 'AREQUIPA|AREQUIPA'), (URL_C, 'TACNA|TACNA')):
            srv.registrar_recojo(self.admin, url, solicitud=self.sol, destino=dest)
        confirmar_llegadas(self.sol)
        emitidas = srv.emitir_transportista_recojo(self.sol, self.admin, self.vehiculo, self.conductor)
        self.assertEqual(len(emitidas), 3)
        a = GuiaCliente.objects.get(numero='1').guia_transportista
        self.assertEqual((a.tipo, a.serie, a.llegada_ubigeo), ('31', 'V001', '040101'))
        self.assertEqual(a.remitente, self.cliente)
        self.assertEqual((a.partida_ubigeo, a.partida_direccion), ('150114', 'Av. Los Frutales 450, La Molina'))
        self.assertEqual((a.vehiculo, a.conductor), (self.vehiculo, self.conductor))
        self.assertEqual([i.descripcion for i in a.items.all()], ['MERCADERÍA SEGÚN GUÍA NRO. EG01-1'])
        self.assertEqual([d.numero for d in a.relacionados.all()], ['EG01-1'])
        with self.assertRaisesMessage(srv.ErrorOperador, 'No hay guías recogidas'):
            srv.emitir_transportista_recojo(self.sol, self.admin, self.vehiculo, self.conductor)

    def test_el_producto_del_pedido_va_en_la_guia_transportista(self):
        self.sol.entregas = [dict(e, producto='Mochilas y cartucheras') if e['ubigeo'] == '040101' else e
                             for e in self.sol.entregas]
        self.sol.save(update_fields=['entregas'])
        srv.registrar_recojo(self.admin, URL_A, solicitud=self.sol, destino='AREQUIPA|AREQUIPA')
        confirmar_llegadas(self.sol)
        [gr] = srv.emitir_transportista_recojo(self.sol, self.admin, self.vehiculo, self.conductor)
        self.assertEqual([i.descripcion for i in gr.items.all()],
                         ['MOCHILAS Y CARTUCHERAS SEGÚN GUÍA NRO. EG01-1'])

    def test_solo_las_recogidas_y_desde_la_pantalla(self):
        with self.assertRaisesMessage(srv.ErrorOperador, 'No hay guías recogidas'):
            srv.emitir_transportista_recojo(self.sol, self.admin, self.vehiculo, self.conductor)
        g = srv.registrar_recojo(self.admin, URL_C, solicitud=self.sol, destino='TACNA|TACNA')
        self.client.force_login(self.admin)
        url = reverse('operador_logistico:solicitud', args=[self.sol.pk])
        r = self.client.get(url)
        self.assertContains(r, 'Confirmar y emitir guía transportista')
        self.assertContains(r, 'Entregas del pedido')
        r = self.client.post(url, {'accion': 'transportista', 'vehiculo': self.vehiculo.pk,
                                   'conductor': self.conductor.pk, 'guia': g.pk, f'ok_{g.pk}': '1'}, follow=True)
        self.assertContains(r, 'Guía(s) transportista emitida(s): V001-')
        self.assertEqual(GuiaCliente.objects.exclude(guia_transportista=None).count(), 1)


class PantallasPedidoTest(Base):
    def test_formato_y_plantilla(self):
        self.client.force_login(self.admin)
        r = self.client.get(reverse('operador_logistico:formato_pedido'))
        self.assertContains(r, 'RECOJO: Av. Los Frutales 450')
        self.assertContains(r, 'PRODUCTO: Mochilas y cartucheras')
        self.assertContains(r, 'No lleva guías')
        r = self.client.get(reverse('operador_logistico:plantilla_pedido'))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(pedido.leer_excel(r.content)['recojos'][0]['ubigeo'], '150114')

    def test_observada_en_la_lista_y_levantar(self):
        sol = srv.crear_solicitud(self.cliente, 'MANUAL', mensaje='x')
        entrada.observar(sol, ['Falta la dirección de recojo.'])
        self.client.force_login(self.admin)
        r = self.client.get(reverse('operador_logistico:solicitudes'))
        self.assertContains(r, '1 solicitud(es) observada(s)')
        r = self.client.get(reverse('operador_logistico:solicitudes') + '?estado=OBSERVADA')
        self.assertContains(r, sol.numero)
        url = reverse('operador_logistico:solicitud', args=[sol.pk])
        self.assertContains(self.client.get(url), 'Falta la dirección de recojo.')
        self.client.post(url, {'accion': 'levantar', 'detalle': 'Corregido'})
        sol.refresh_from_db()
        self.assertFalse(sol.observada)

    def test_rutas_avisan_las_de_otro_dia_y_las_observadas(self):
        from datetime import timedelta

        from django.utils import timezone
        hoy = timezone.localdate()
        manana = srv.crear_solicitud(self.cliente, 'MANUAL', mensaje='x', unir=False, fecha=hoy + timedelta(days=1))
        obs = srv.crear_solicitud(self.cliente, 'MANUAL', mensaje='y', unir=False)
        entrada.observar(obs, ['Falta la dirección de recojo.'])
        self.client.force_login(self.admin)
        r = self.client.get(reverse('operador_logistico:rutas'), {'fecha': hoy.isoformat()})
        self.assertContains(r, 'Pedidas para otro día')
        self.assertContains(r, manana.numero)
        self.assertContains(r, f'?fecha={(hoy + timedelta(days=1)).isoformat()}')
        self.assertContains(r, '1 solicitud observada')

    def test_cargar_el_pdf_de_la_guia_desde_la_solicitud(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        sol = srv.crear_solicitud(self.cliente, 'MANUAL', mensaje='x')
        self.client.force_login(self.admin)
        url = reverse('operador_logistico:solicitud', args=[sol.pk])
        r = self.client.post(url, {'accion': 'adjunto', 'archivo': SimpleUploadedFile(
            f'{RUC_CLIENTE}-09-EG05-7.pdf', pdf_guia('EG05', 7, URL_A), content_type=PDF)}, follow=True)
        self.assertContains(r, 'Guía EG05-7 cargada')
        g = GuiaCliente.objects.get(serie='EG05')
        self.assertEqual((g.qr_texto, g.solicitud, g.origen_datos), (URL_A, sol, 'PDF'))


@patch('operador_logistico.lector_qr.obtener_datos_de_enlace',
       side_effect=AssertionError('la guía llenada a mano no consulta SUNAT'))
class GuiaManualTest(Base):
    """v1.117.33: la guía que no se puede escanear se llena a mano (celular y ERP) con los datos de la guía impresa."""
    def setUp(self):
        super().setUp()
        procesar_correo(correo('Despachos@Cliente.pe', 'Pedido', SIN_GUIAS, []))
        self.sol = SolicitudRecojo.objects.get()
        self.arequipa, self.tacna = 'AREQUIPA|AREQUIPA', 'TACNA|TACNA'

    def manual(self, **kw):
        datos = {'serie': 'T003', 'numero': '00015108', 'bultos': '3', 'peso': '12,5', 'destino': self.arequipa}
        datos.update(kw)
        return srv.registrar_guia_manual(self.admin, self.sol, celular=True, **datos)

    def test_en_el_celular_queda_recogida_en_su_destino(self, _):
        g, creada = self.manual(destinatario_doc='20100100100', destinatario_nombre='Tienda  Arequipa',
                                fecha_emision='2026-11-29')
        self.assertTrue(creada)
        g.refresh_from_db()
        self.assertEqual((g.numero_completo, g.emisor_ruc, g.origen_datos, g.estado.codigo, g.solicitud),
                         ('T003-15108', RUC_CLIENTE, 'MANUAL', 'CONFIRMADO', self.sol))
        self.assertTrue(g.datos_completos)
        self.assertEqual((g.departamento, g.llegada_ubigeo, g.bultos, str(g.peso)), ('AREQUIPA', '040101', 3, '12.500'))
        self.assertTrue(g.llegada_direccion.startswith('Av. Ejército 100'))
        self.assertTrue(g.entrega_direccion.startswith('Av. Ejército 100'))
        self.assertEqual((g.destinatario_tipo_doc, g.destinatario_nombre), ('6', 'Tienda Arequipa'))
        self.assertEqual((g.partida_direccion, g.fecha_emision.isoformat()), (self.sol.almacen, '2026-11-29'))
        d = srv.avance_recojo(self.sol)['destinos'][0]
        self.assertEqual((d['clave'], d['recogidas'], d['llegadas'][0]['ubigeo']), (self.arequipa, 1, '040101'))
        self.assertEqual(srv.producto_de(self.sol, g), 'MOCHILAS')
        with self.assertRaisesMessage(srv.ErrorOperador, 'ya fue recogida'):
            self.manual()

    def test_valida_lo_que_se_escribe(self, _):
        for kw, texto in (({'serie': 'T3'}, 'La serie de la guía son 4'), ({'numero': 'abc'}, 'solo dígitos'),
                          ({'peso': '0'}, 'bultos y el peso'), ({'bultos': 'x'}, 'solo números'),
                          ({'emisor_ruc': '123'}, 'RUC del remitente son 11'),
                          ({'destino': None}, 'Falta el punto de llegada'),
                          ({'destino': None, 'llegada_direccion': 'Jr. Uno 1'}, 'Falta el ubigeo de llegada'),
                          ({'llegada_ubigeo': '999999', 'llegada_direccion': 'X'}, 'no está en el catálogo'),
                          ({'llegada_ubigeo': '230101', 'llegada_direccion': 'Av. Bolognesi 9'},
                           'va a TACNA, no a AREQUIPA')):
            with self.subTest(kw=kw), self.assertRaisesMessage(srv.ErrorOperador, texto):
                self.manual(**kw)
        self.assertEqual(GuiaCliente.objects.count(), 0)
        g, _ = self.manual(serie='eg01-77', numero='', destino=self.tacna)  # serie y número juntos
        self.assertEqual((g.numero_completo, g.departamento), ('EG01-77', 'TACNA'))

    def test_otra_direccion_con_su_ubigeo(self, _):
        g, _ = self.manual(llegada_ubigeo='040129', llegada_direccion='Calle Mercaderes 5, Cayma')
        self.assertEqual((g.departamento, g.llegada_direccion), ('AREQUIPA', 'Calle Mercaderes 5, Cayma'))
        self.assertTrue(g.entrega_direccion.startswith('Av. Ejército 100'))  # la ENTREGA del pedido en ese destino

    def test_completa_la_escaneada_sin_datos(self, _):
        g = srv.registrar_recojo(self.admin, f'{RUC_CLIENTE}|09|T003|00015108', solicitud=self.sol,
                                 destino=self.arequipa)
        self.assertFalse(g.datos_completos)
        with self.assertRaisesMessage(srv.ErrorOperador, 'ya fue recogida'):
            self.manual()
        g2, creada = srv.registrar_guia_manual(self.admin, self.sol, 'T003', '15108', 3, '12.5')  # desde el ERP
        self.assertFalse(creada)
        self.assertEqual(g2.pk, g.pk)
        g.refresh_from_db()
        self.assertTrue(g.datos_completos)
        self.assertEqual((g.origen_datos, g.llegada_ubigeo, g.estado.codigo), ('MANUAL', '040101', 'CONFIRMADO'))
        self.assertTrue(g.bitacora.filter(detalle__startswith='Datos llenados a mano').exists())

    def test_celular_con_y_sin_senal(self, _):
        import json
        self.client.force_login(self.admin)
        url = reverse('operador_logistico:movil')
        self.assertContains(self.client.get(url), 'Llenar la guía a mano')
        datos = {'paso': 'RECOJO', 'solicitud': self.sol.pk, 'grupo_destino': self.tacna, 'id_local': 'x1',
                 'manual': json.dumps({'serie': 'T003', 'numero': '9', 'bultos': '2', 'peso': '4',
                                       'direccion': 'Av. Bolognesi 50, Tacna - Tacna - Tacna', 'ubigeo': ''})}
        j = self.client.post(reverse('operador_logistico:movil_registrar'), datos).json()
        self.assertTrue(j['ok'], j)
        self.assertIn('Recogida: guía T003-9 (llenada a mano)', j['mensaje'])
        self.assertEqual([d['recogidas'] for d in j['recojo']['destinos']], [0, 1])
        j = self.client.post(reverse('operador_logistico:movil_registrar'), datos).json()  # reenvío de la cola
        self.assertTrue(j['ok'] and j['repetida'], j)
        self.assertEqual(GuiaCliente.objects.count(), 1)
        datos['manual'] = json.dumps({'serie': 'T003', 'numero': '10', 'bultos': '2', 'peso': '0'})
        j = self.client.post(reverse('operador_logistico:movil_registrar'), datos).json()
        self.assertFalse(j['ok'])
        self.assertIn('bultos y el peso', j['mensaje'])

    def test_desde_el_erp(self, _):
        self.client.force_login(self.admin)
        url = reverse('operador_logistico:solicitud', args=[self.sol.pk])
        self.assertContains(self.client.get(url), 'Llenar una guía a mano')
        r = self.client.post(url, {'accion': 'guia_manual', 'serie': 'T003', 'numero': '21', 'entrega': '1',
                                   'bultos': '2', 'peso': '3.5'}, follow=True)
        self.assertContains(r, 'Guía T003-21 registrada a mano · TACNA')
        self.assertContains(r, 'por recoger')
        g = GuiaCliente.objects.get(numero='21')
        self.assertEqual((g.estado.codigo, g.departamento), ('ATENDIDO', 'TACNA'))
        self.assertEqual(len(srv.pendientes(self.admin, 'RECOJO', self.sol, self.tacna)), 1)  # se elige de la lista
        r = self.client.post(url, {'accion': 'guia_manual', 'serie': 'T003', 'numero': '22', 'entrega': 'otra',
                                   'llegada_direccion': 'Jr. Lima 1', 'llegada_ubigeo': '130101', 'bultos': '1',
                                   'peso': '1'}, follow=True)
        self.assertContains(r, 'Guía T003-22 registrada a mano · TRUJILLO (LA LIBERTAD)')



@patch('operador_logistico.lector_qr.obtener_datos_de_enlace',
       side_effect=AssertionError('la carga sin guía no consulta SUNAT'))
class SinGuiaTest(Base):
    """v1.117.45: el cliente no tiene guía: el operador recoge la carga igual (SG-n) y logística amarra su guía después."""
    def setUp(self):
        super().setUp()
        procesar_correo(correo('Despachos@Cliente.pe', 'Pedido', SIN_GUIAS, []))
        self.sol = SolicitudRecojo.objects.get()
        self.arequipa = 'AREQUIPA|AREQUIPA'

    def recoger(self, **kw):
        datos = {'bultos': '3', 'peso': '12,5', 'contenido': 'cajas  de mochilas', 'destino': self.arequipa}
        datos.update(kw)
        return srv.recoger_sin_guia(self.admin, self.sol, **datos)

    def test_la_guia_la_emitimos_nosotros(self, _):
        """La guía transportista del recojo lleva la carga sin relacionada y luego la ampara en la del despacho."""
        from core.models import Empresa
        from logistica.models import Conductor, Vehiculo
        g = self.recoger()
        grupo = g.consolidado
        srv.confirmar_grupo(grupo, self.admin)
        with self.assertRaisesMessage(srv.ErrorOperador, 'SG-1 se recogió sin guía del cliente: emita primero'):
            srv.emitir_consolidada(grupo, self.admin, llegada_ubigeo='040101', llegada_direccion='Agencia AQP')
        v = Vehiculo.objects.create(placa='A7A897', marca='Hyundai')
        c = Conductor.objects.create(numero_doc='44799506', nombres='Luis', apellidos='García', licencia='Q44799506')
        [gt] = srv.emitir_transportista_recojo(self.sol, self.admin, v, c)
        self.assertEqual((gt.tipo, gt.remitente, gt.numero_bultos), ('31', self.sol.cliente, 3))
        self.assertEqual([i.descripcion for i in gt.items.all()], ['CAJAS DE MOCHILAS (SIN GUÍA DEL REMITENTE)'])
        self.assertFalse(gt.relacionados.exists())
        gr = srv.emitir_consolidada(grupo, self.admin, llegada_ubigeo='040101', llegada_direccion='Agencia AQP')
        self.assertEqual([(d.tipo, d.numero, d.emisor_ruc) for d in gr.relacionados.all()],
                         [('31', f'{gt.serie}-{gt.numero}', Empresa.actual().ruc)])
        self.assertIn(f'según guía transportista {gt.serie}-{gt.numero}', gr.items.get().descripcion)

    def test_recoge_sin_guia_bloquea_el_despacho_y_se_amarra(self, _):
        g = self.recoger(id_local='a1')
        g.refresh_from_db()
        self.assertTrue(g.sin_guia)
        self.assertEqual((g.numero_completo, g.estado.codigo, g.departamento, g.bultos, str(g.peso)),
                         ('SG-1', 'CONFIRMADO', 'AREQUIPA', 3, '12.500'))
        self.assertEqual(g.items[0]['descripcion'], 'cajas de mochilas')
        self.assertTrue(self.sol.bitacora.filter(detalle__contains='recogida sin guía del cliente').exists())
        with self.assertRaises(srv.ErrorOperador) as e:  # el celular reintentó sin señal
            self.recoger(id_local='a1')
        self.assertTrue(e.exception.repetida)
        self.assertEqual(self.recoger().numero_completo, 'SG-2')
        self.assertEqual(srv.pendientes_de_guia(self.sol.guias.all()), ['SG-2', 'SG-1'])
        grupo = g.consolidado
        self.assertIsNotNone(grupo)
        srv.confirmar_grupo(grupo, self.admin)
        with self.assertRaisesMessage(srv.ErrorOperador, 'se recogió sin guía del cliente: emita primero'):
            srv.emitir_consolidada(grupo, self.admin)
        guia = srv.amarrar_guia(g, self.admin, 'T003-15108')
        guia.refresh_from_db()
        self.assertEqual((guia.pk, guia.numero_completo, guia.tipo, guia.emisor_ruc, guia.qr_texto),
                         (g.pk, 'T003-15108', '09', RUC_CLIENTE, ''))
        self.assertFalse(guia.sin_guia)
        self.assertEqual((guia.estado.codigo, guia.bultos), ('CONFIRMADO', 3))
        self.assertTrue(guia.bitacora.filter(detalle__contains='amarrada a la carga SG-1').exists())
        with self.assertRaisesMessage(srv.ErrorOperador, 'ya tiene su número'):
            srv.amarrar_guia(guia, self.admin, 'T003-1')

    def test_amarra_la_guia_que_llego_por_correo(self, _):
        g = self.recoger()
        real, _ = srv.registrar_guia_xml(xml_guia(serie='EG01', numero=7, bultos=2), self.sol.cliente, self.sol)
        self.assertNotEqual(real.pk, g.pk)
        guia = srv.amarrar_guia(g, self.admin, 'EG01', '7')
        self.assertEqual(GuiaCliente.objects.filter(serie='EG01').get().pk, g.pk)  # la del correo ya no está aparte
        self.assertEqual((guia.numero_completo, guia.destinatario_nombre, guia.origen_datos, guia.bultos),
                         ('EG01-7', 'Destino Arequipa SAC', 'XML', 3))
        self.assertTrue(guia.bitacora.filter(detalle__startswith='Guía cargada de su XML').exists())
        self.assertEqual(self.sol.guias.count(), 1)

    def test_valida_lo_que_se_escribe(self, _):
        for kw, texto in (({'contenido': ''}, 'qué se recoge'), ({'peso': '0'}, 'bultos y el peso'),
                          ({'bultos': 'x'}, 'solo números'), ({'destino': None}, 'Falta a dónde va'),
                          ({'llegada_ubigeo': '230101', 'llegada_direccion': 'Av. Bolognesi 9'}, 'no de AREQUIPA')):
            with self.subTest(kw=kw), self.assertRaisesMessage(srv.ErrorOperador, texto):
                self.recoger(**kw)
        self.assertEqual(GuiaCliente.objects.count(), 0)
        g = self.recoger()
        for kw, texto in (({'serie': 'T3', 'numero': '1'}, 'La serie de la guía son 4'),
                          ({'serie': 'T003', 'numero': '1', 'emisor_ruc': '123'}, 'RUC del remitente son 11')):
            with self.subTest(kw=kw), self.assertRaisesMessage(srv.ErrorOperador, texto):
                srv.amarrar_guia(g, self.admin, **kw)

    def test_celular_y_erp(self, _):
        import json
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse('operador_logistico:movil')), 'Recoger sin guía')
        datos = {'paso': 'RECOJO', 'solicitud': self.sol.pk, 'grupo_destino': self.arequipa, 'id_local': 'z9',
                 'manual': json.dumps({'sin_guia': 1, 'contenido': 'Sacos de arroz', 'bultos': '4', 'peso': '200',
                                       'direccion': '', 'ubigeo': ''})}
        j = self.client.post(reverse('operador_logistico:movil_registrar'), datos).json()
        self.assertTrue(j['ok'], j)
        self.assertIn('Recogida sin guía: SG-1 · 4 bulto(s). La guía la emite logística', j['mensaje'])
        j = self.client.post(reverse('operador_logistico:movil_registrar'), datos).json()  # reenvío de la cola
        self.assertTrue(j['ok'] and j['repetida'], j)
        self.assertEqual(GuiaCliente.objects.count(), 1)
        url = reverse('operador_logistico:solicitud', args=[self.sol.pk])
        r = self.client.get(url)
        self.assertContains(r, 'sin guía del cliente')
        self.assertContains(r, 'Amarrar guía')
        g = GuiaCliente.objects.get()
        r = self.client.post(url, {'accion': 'amarrar', 'guia': g.pk, 'serie': 'T003-15108'}, follow=True)
        self.assertContains(r, 'Guía T003-15108 amarrada a la carga SG-1')
        self.assertNotContains(r, 'Amarrar guía')


class SeguimientoTest(TransportistaRecojoTest):
    """v1.117.35: el operador digita los bultos al escanear (van a la guía transportista), la fecha del recojo al
    asignar el operador (sugerida: la pedida o el día del correo) y las guías de la agencia se adjuntan al despacho
    solo para seguimiento, con las solicitudes que amarra."""
    test_una_guia_transportista_por_punto_de_llegada = None  # las de la clase base ya corren allí
    test_el_producto_del_pedido_va_en_la_guia_transportista = None
    test_solo_las_recogidas_y_desde_la_pantalla = None

    def test_bultos_digitados_van_a_la_guia_transportista(self):
        with self.assertRaisesMessage(srv.ErrorOperador, 'cuántos bultos'):
            srv.registrar_recojo(self.admin, URL_A, solicitud=self.sol, destino='AREQUIPA|AREQUIPA', bultos='0')
        g = srv.registrar_recojo(self.admin, URL_A, solicitud=self.sol, destino='AREQUIPA|AREQUIPA', bultos='17')
        g.refresh_from_db()
        self.assertEqual((g.bultos, g.estado.codigo), (17, 'CONFIRMADO'))
        self.assertTrue(g.bitacora.filter(detalle='Recojo en el almacén del cliente · 17 bulto(s)').exists())
        confirmar_llegadas(self.sol)
        [gr] = srv.emitir_transportista_recojo(self.sol, self.admin, self.vehiculo, self.conductor)
        self.assertEqual((gr.numero_bultos, [i.cantidad for i in gr.items.all()]), (17, [17]))

    def test_el_celular_pide_y_envia_los_bultos(self):
        self.client.force_login(self.admin)
        datos = {'paso': 'RECOJO', 'qr': URL_A, 'solicitud': self.sol.pk, 'grupo_destino': 'AREQUIPA|AREQUIPA'}
        j = self.client.post(reverse('operador_logistico:movil_verificar'), datos).json()
        self.assertTrue(j['ok'] and j['bultos'], j)
        j = self.client.post(reverse('operador_logistico:movil_registrar'), {**datos, 'bultos': '5'}).json()
        self.assertTrue(j['ok'], j)
        self.assertIn('Recogida: guía EG01-1 · 5 bulto(s)', j['mensaje'])
        self.assertEqual(GuiaCliente.objects.get(numero='1').bultos, 5)
        r = self.client.get(reverse('operador_logistico:movil'))
        self.assertContains(r, '¿Cuántos bultos o paquetes tiene esta guía?')

    def test_asignar_con_fecha_de_recojo(self):
        from datetime import date
        from django.utils import timezone
        SolicitudRecojo.objects.filter(pk=self.sol.pk).update(fecha_recojo=None)
        self.client.force_login(self.admin)
        url = reverse('operador_logistico:solicitud', args=[self.sol.pk])
        dia_correo = timezone.localdate(self.sol.creado)
        self.assertContains(self.client.get(url), f'value="{dia_correo.isoformat()}"')  # sugerida: el día del correo
        r = self.client.post(url, {'accion': 'asignar', 'operador': self.admin.pk, 'fecha_recojo': '2026-12-05'},
                             follow=True)
        self.assertContains(r, 'recojo el 05/12/2026')
        self.sol.refresh_from_db()
        self.assertEqual((self.sol.operador, self.sol.fecha_recojo), (self.admin, date(2026, 12, 5)))
        self.assertTrue(self.sol.bitacora.filter(detalle__endswith='· recojo el 05/12/2026').exists())
        self.assertContains(self.client.get(url), 'value="2026-12-05"')
        r = self.client.post(url, {'accion': 'asignar', 'operador': '', 'fecha_recojo': ''}, follow=True)
        self.assertContains(r, 'Indique la fecha del recojo')

    def test_guia_de_la_agencia_en_el_despacho(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        g = srv.registrar_recojo(self.admin, URL_A, solicitud=self.sol, destino='AREQUIPA|AREQUIPA', bultos='2')
        g.refresh_from_db()
        c = g.consolidado
        self.assertEqual(c.estado, 'ARMANDO')  # sin confirmar el grupo
        self.client.force_login(self.admin)
        url = reverse('operador_logistico:consolidado', args=[c.pk])
        self.assertContains(self.client.get(url), f'Amarra 1 solicitud(es):</b> <a href="'
                                                   f'{reverse("operador_logistico:solicitud", args=[self.sol.pk])}">'
                                                   f'{self.sol.numero}</a>')
        archivos = [SimpleUploadedFile('agencia.pdf', b'%PDF-1.4 prueba', content_type='application/pdf'),
                    SimpleUploadedFile('agencia.jpg', b'\xff\xd8\xff prueba', content_type='image/jpeg')]
        r = self.client.post(url, {'accion': 'guia_agencia', 'numero': 't001-123', 'archivo': archivos}, follow=True)
        self.assertContains(r, f'2 guía(s) de la agencia adjunta(s) · amarra {self.sol.numero}.')
        docs = srv.guias_agencia(c)
        self.assertEqual([d.descripcion for d in docs], [f'Guía de la agencia T001-123 · {self.sol.numero}'] * 2)
        c.refresh_from_db()
        g.refresh_from_db()
        self.assertEqual((c.estado, g.estado.codigo), ('ARMANDO', 'CONFIRMADO'))  # no cambia nada
        self.assertEqual(self.sol.bitacora.filter(detalle__startswith='Guía de la agencia T001-123 adjunta').count(), 2)
        r = self.client.get(reverse('operador_logistico:solicitud', args=[self.sol.pk]))
        self.assertContains(r, 'Guías de la agencia (seguimiento)')
        self.assertContains(r, f'despacho <a href="{url}">{c.numero}</a>')
        r = self.client.post(url, {'accion': 'guia_agencia', 'numero': ''}, follow=True)
        self.assertContains(r, 'Adjunte el PDF o la foto de la guía de la agencia')


class TransporteDeLaRutaTest(TransportistaRecojoTest):
    """v1.117.41: el vehículo y el conductor se eligen una vez, al asignar la ruta (con su fecha, editable y sugerida
    con la pedida en el correo), y la guía transportista del recojo los toma de ahí."""
    test_una_guia_transportista_por_punto_de_llegada = None  # las de la clase base ya corren allí
    test_el_producto_del_pedido_va_en_la_guia_transportista = None
    test_solo_las_recogidas_y_desde_la_pantalla = None

    def _ruta(self):
        from django.utils import timezone
        ruta = rr.nueva(timezone.localdate(), self.admin)
        rr.agregar(self.sol, ruta)
        return ruta

    def test_la_guia_transportista_usa_el_vehiculo_y_conductor_de_la_ruta(self):
        from datetime import timedelta

        from django.utils import timezone
        ruta = self._ruta()
        dia = timezone.localdate() + timedelta(days=3)
        rr.asignar(ruta, self.admin, 'a7a-897', self.conductor, dia, self.admin)  # placa con guion: es la misma
        ruta.refresh_from_db()
        self.sol.refresh_from_db()
        self.assertEqual((ruta.fecha, ruta.placa, ruta.conductor), (dia, 'A7A-897', self.conductor))
        self.assertEqual((self.sol.fecha_recojo, self.sol.operador), (dia, self.admin))
        self.assertTrue(self.sol.bitacora.filter(detalle=f'Ruta {ruta.numero}: {self.admin.username} · recojo el '
                                                         f'{dia:%d/%m/%Y}').exists())
        self.assertEqual(srv.transporte_del_recojo(self.sol), (self.vehiculo, self.conductor))
        srv.registrar_recojo(self.admin, URL_A, solicitud=self.sol, destino='AREQUIPA|AREQUIPA')
        confirmar_llegadas(self.sol)
        [gr] = srv.emitir_transportista_recojo(self.sol, self.admin)  # sin volver a elegirlos
        self.assertEqual((gr.vehiculo, gr.conductor), (self.vehiculo, self.conductor))

    def test_sin_ruta_ni_eleccion_los_pide(self):
        srv.registrar_recojo(self.admin, URL_A, solicitud=self.sol, destino='AREQUIPA|AREQUIPA')
        confirmar_llegadas(self.sol)
        with self.assertRaisesMessage(srv.ErrorOperador, 'Elija el vehículo y el conductor'):
            srv.emitir_transportista_recojo(self.sol, self.admin)

    def test_la_fecha_no_cambia_si_la_ruta_ya_salio(self):
        from datetime import timedelta
        ruta = self._ruta()
        rr.asignar(ruta, self.admin)
        rr.iniciar(ruta)
        with self.assertRaisesMessage(rr.ErrorRuta, 'ya salió'):
            rr.asignar(ruta, self.admin, fecha=ruta.fecha + timedelta(days=1))
        rr.asignar(ruta, self.admin, fecha=ruta.fecha, conductor=self.conductor)  # misma fecha: sí
        ruta.refresh_from_db()
        self.assertEqual(ruta.conductor, self.conductor)

    def test_pantallas_de_ruta_y_solicitud(self):
        from datetime import timedelta

        from django.utils import timezone
        ruta = self._ruta()
        self.sol.fecha_recojo = timezone.localdate() + timedelta(days=1)
        self.sol.save(update_fields=['fecha_recojo'])
        self.client.force_login(self.admin)
        url = reverse('operador_logistico:rutas')
        r = self.client.get(url, {'fecha': ruta.fecha.isoformat()})
        self.assertContains(r, 'name="fecha_ruta"')
        self.assertContains(r, f'la pedida en el correo es el {self.sol.fecha_recojo:%d/%m/%Y}')
        self.assertContains(r, 'usar esa fecha')
        self.assertContains(r, f'<option value="{self.conductor.pk}">')
        r = self.client.post(url, {'accion': 'asignar', 'ruta': ruta.pk, 'fecha': ruta.fecha.isoformat(),
                                   'fecha_ruta': self.sol.fecha_recojo.isoformat(), 'operador': self.admin.pk,
                                   'placa': 'A7A897', 'conductor': self.conductor.pk}, follow=True)
        self.assertContains(r, f'recojo el {self.sol.fecha_recojo:%d/%m/%Y} · A7A897 · {self.conductor}')
        self.assertContains(r, f'<option value="A7A897" selected>')
        ruta.refresh_from_db()
        self.assertEqual(ruta.fecha, self.sol.fecha_recojo)  # la ruta pasó al día pedido
        srv.registrar_recojo(self.admin, URL_A, solicitud=self.sol, destino='AREQUIPA|AREQUIPA')
        r = self.client.get(reverse('operador_logistico:solicitud', args=[self.sol.pk]))
        self.assertContains(r, f'<option value="{self.vehiculo.pk}" selected>')
        self.assertContains(r, f'<option value="{self.conductor.pk}" selected>')
        self.assertContains(r, f'Ya vienen de la ruta {ruta.numero}')
