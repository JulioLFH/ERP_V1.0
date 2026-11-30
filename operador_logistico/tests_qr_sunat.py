"""v1.117.17: el QR de la guía electrónica lleva a SUNAT; al escanearlo se descarga la guía y se leen sus datos.
Nunca se consulta SUNAT en las pruebas: la descarga se simula con un PDF armado aquí."""
from decimal import Decimal as D
from unittest.mock import patch

from . import lector_qr
from . import servicios as srv
from .models import GuiaCliente
from .tests import RUC_CLIENTE, Base, xml_guia

URL = 'https://e-factura.sunat.gob.pe/v1/contribuyente/gre/comprobantes/descargaqr?hashqr=QUJDRDEyMzQ%3D'


def pdf_texto(lineas):
    """PDF mínimo con texto (como la representación impresa de SUNAT) para probar la lectura."""
    def esc(s):
        return s.replace('\\', '\\\\').replace('(', '\\(').replace(')', '\\)')
    flujo = ('BT /F1 9 Tf 30 800 Td 12 TL ' + ' '.join(f'({esc(x)}) Tj T*' for x in lineas) + ' ET').encode('latin-1')
    objetos = [b'<< /Type /Catalog /Pages 2 0 R >>',
               b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
               b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R '
               b'/Resources << /Font << /F1 5 0 R >> >> >>',
               b'<< /Length %d >>\nstream\n' % len(flujo) + flujo + b'\nendstream',
               b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>']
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


def pdf_posiciones(textos):
    """PDF con cada texto en su posición (x, y): como el de SUNAT, a dos columnas."""
    def esc(s):
        return s.replace('\\', '\\\\').replace('(', '\\(').replace(')', '\\)')
    flujo = ' '.join(f'BT /F1 8 Tf 1 0 0 1 {x} {y} Tm ({esc(t)}) Tj ET' for x, y, t in textos).encode('latin-1')
    objetos = [b'<< /Type /Catalog /Pages 2 0 R >>',
               b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
               b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 842] /Contents 4 0 R '
               b'/Resources << /Font << /F1 5 0 R >> >> >>',
               b'<< /Length %d >>\nstream\n' % len(flujo) + flujo + b'\nendstream',
               b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>']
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


def pdf_sunat_columnas(numero='00000555'):
    """v1.117.29: la representación de SUNAT pone partida y llegada en la columna derecha, con la dirección en varias
    líneas; en texto corrido los valores salen antes que sus etiquetas. Datos ficticios."""
    return pdf_posiciones([
        (100, 800, 'CLIENTE LOGÍSTICO SAC'), (430, 800, f'RUC N°{RUC_CLIENTE}'),
        (430, 788, f'N° EG07 - {numero}'),
        (100, 770, 'Fecha y hora de emisión :'), (220, 770, '27/11/2026 05:08 PM'),
        (30, 750, 'Fecha de entrega de Bienes al  transportista:27/11/2026'), (300, 750, 'Punto de Partida'),
        (380, 750, 'AV. EL SOL 123 PARQUE INDUSTRIAL -'), (380, 740, 'VILLA EL SALVADOR - LIMA - LIMA'),
        (30, 725, 'Motivo de Traslado :Venta'),
        (300, 710, 'Punto de llegada'), (380, 710, 'AV. GRAU 820, PIURA - VEINTISEIS DE'),
        (380, 700, 'OCTUBRE - PIURA - PIURA'),
        (30, 685, 'Datos del Destinatario :BODEGAS PIURA SAC - REGISTRO ÚNICO DE CONTRIBUYENTES N° 20481234567'),
        (30, 665, 'Bienes por transportar:'),
        (30, 650, '1'), (60, 650, 'NO'), (100, 650, '0000011309'), (250, 650, '0000011309 - CAJAS DE REPUESTOS'),
        (460, 650, 'CAJA'), (540, 650, '6.00'),
        (30, 630, 'Unidad de Medida del Peso Bruto:'), (220, 630, 'KGM'),
        (30, 620, 'Peso Bruto total de la carga:'), (220, 620, '85.50'),
    ])


def pdf_gre(ruc=RUC_CLIENTE, serie='EG07', numero='00000088'):
    return pdf_texto([
        'GUÍA DE REMISIÓN ELECTRÓNICA REMITENTE',
        'CLIENTE LOGÍSTICO SAC',
        f'RUC N° {ruc}',
        f'{serie} - N° {numero}',
        'Fecha y hora de emisión: 27/11/2026 09:15',
        'Fecha de inicio de Traslado: 27/11/2026',
        'Motivo de Traslado: VENTA',
        'Datos del Destinatario: RUC 20481234567 - DISTRIBUIDORA NORTE PIURA SAC',
        'Punto de Partida: AV. EL SOL 123 PARQUE INDUSTRIAL - LIMA - LIMA - VILLA EL SALVADOR',
        'Punto de Llegada: AA.HH. VILLA PERU CANADA MZ B LT 5 - PIURA - PIURA - VEINTISEIS DE OCTUBRE',
        'Peso Bruto Total de la Carga (KGM): 85.500',
        'Número de Bultos: 6',
        'Bienes por transportar: CAJAS DE REPUESTOS',
    ])


class QRSunatTest(Base):
    def setUp(self):
        super().setUp()
        lector_qr._CACHE.clear()
        lector_qr._FALLOS.clear()
        self.sol = srv.crear_solicitud(self.cliente, 'MANUAL', mensaje='Bultos: 6')

    def test_lee_el_pdf_de_sunat(self):
        d = lector_qr.leer_documento(pdf_gre())
        self.assertEqual((d['emisor_ruc'], d['serie'], d['numero']), (RUC_CLIENTE, 'EG07', '88'))
        self.assertEqual((d['partida_ubigeo'], d['llegada_ubigeo']), ('150142', '200115'))  # Villa El Salvador · 26 de Octubre
        self.assertIn('AA.HH. VILLA PERU CANADA', d['llegada_direccion'])
        self.assertEqual((d['peso'], d['unidad_peso'], d['bultos'], d['motivo_traslado']), (D('85.500'), 'KGM', 6, '01'))
        self.assertEqual((d['destinatario_doc'], d['destinatario_tipo_doc']), ('20481234567', '6'))
        self.assertEqual(d['destinatario_nombre'], 'DISTRIBUIDORA NORTE PIURA SAC')
        self.assertEqual(str(d['fecha_traslado']), '2026-11-27')
        self.assertTrue(d['completos'])

    def test_lee_el_pdf_de_sunat_a_dos_columnas(self):
        d = lector_qr.leer_documento(pdf_sunat_columnas())
        self.assertEqual((d['emisor_ruc'], d['emisor_nombre'], d['serie'], d['numero']),
                         (RUC_CLIENTE, 'CLIENTE LOGÍSTICO SAC', 'EG07', '555'))
        self.assertEqual(d['partida_direccion'], 'AV. EL SOL 123 PARQUE INDUSTRIAL - VILLA EL SALVADOR - LIMA - LIMA')
        self.assertEqual(d['llegada_direccion'], 'AV. GRAU 820, PIURA - VEINTISEIS DE OCTUBRE - PIURA - PIURA')
        self.assertEqual((d['partida_ubigeo'], d['llegada_ubigeo']), ('150142', '200115'))
        self.assertEqual((d['destinatario_nombre'], d['destinatario_doc'], d['destinatario_tipo_doc']),
                         ('BODEGAS PIURA SAC', '20481234567', '6'))
        self.assertEqual((d['peso'], d['unidad_peso'], d['motivo_traslado']), (D('85.50'), 'KGM', '01'))
        self.assertEqual((str(d['fecha_emision']), str(d['fecha_traslado'])), ('2026-11-27', '2026-11-27'))
        self.assertEqual(d['items'], [{'descripcion': 'CAJAS DE REPUESTOS', 'codigo': '0000011309',
                                       'cantidad': '6.00', 'unidad': 'BX'}])
        self.assertEqual(d['bultos'], 0)  # el PDF de SUNAT no trae los bultos
        self.assertTrue(d['completos'])

    def test_el_documento_de_sunat_queda_en_la_guia(self):
        from core.sustentos import de
        with patch.object(lector_qr, '_descargar', return_value=pdf_sunat_columnas('00000777')):
            g = srv.registrar_recojo(self.admin, URL)  # sin solicitud elegida (con pedido no se consulta SUNAT)
        g.refresh_from_db()
        self.assertEqual((g.numero, g.datos_completos, g.departamento, len(g.items)), ('777', True, 'PIURA', 1))
        docs = list(de(g))
        self.assertEqual([s.archivo.nombre for s in docs], [f'{RUC_CLIENTE}-09-EG07-777-SUNAT.pdf'])
        self.assertEqual(docs[0].descripcion, 'Guía descargada de SUNAT (QR)')
        self.assertIn('datos de SUNAT', g.bitacora.first().detalle)

    def test_sunat_lento_se_reintenta_al_volver_a_escanear(self):
        """v1.117.30: SUNAT tardó y la guía quedó «QR-…» sin datos; al escanearla otra vez se completa."""
        type(self.sol).objects.filter(pk=self.sol.pk).update(operador=self.admin)  # sin datos: la del operador
        with patch.object(lector_qr, '_descargar', side_effect=TimeoutError('The read operation timed out')):
            g = srv.registrar_recojo(self.admin, URL)  # sin solicitud elegida (con pedido no se consulta SUNAT)
        g.refresh_from_db()
        self.assertEqual((g.serie, g.datos_completos), ('QR', False))
        with patch.object(lector_qr, '_descargar', return_value=pdf_sunat_columnas('00000901')):
            with self.assertRaises(srv.ErrorOperador) as e:  # ya estaba recogida: solo se completan sus datos
                srv.verificar(self.admin, 'RECOJO', URL)
        self.assertIn('EG07-901 ya fue recogida', str(e.exception))
        g.refresh_from_db()
        self.assertEqual((g.serie, g.numero, g.datos_completos, g.departamento, g.estado.codigo),
                         ('EG07', '901', True, 'PIURA', 'CONFIRMADO'))
        self.assertTrue(g.bitacora.filter(detalle__startswith='Datos leídos de SUNAT (QR): EG07-901').exists())
        from core.sustentos import de
        self.assertEqual(de(g).count(), 1)

    def test_boton_leer_otra_vez_de_sunat(self):
        from django.urls import reverse
        type(self.sol).objects.filter(pk=self.sol.pk).update(operador=self.admin)  # sin datos: la del operador
        with patch.object(lector_qr, '_descargar', side_effect=TimeoutError('lento')):
            g = srv.registrar_recojo(self.admin, URL)  # sin solicitud elegida (con pedido no se consulta SUNAT)
        self.client.force_login(self.admin)
        url = reverse('operador_logistico:guia', args=[g.pk])
        self.assertContains(self.client.get(url), 'Leer otra vez de SUNAT')
        with patch.object(lector_qr, '_descargar', side_effect=TimeoutError('lento')):
            r = self.client.post(url, {'accion': 'sunat'}, follow=True)
        self.assertContains(r, 'SUNAT no respondió')
        with patch.object(lector_qr, '_descargar', return_value=pdf_sunat_columnas('00000902')):
            r = self.client.post(url, {'accion': 'sunat'}, follow=True)
        self.assertContains(r, 'Datos leídos de SUNAT: guía EG07-902, va a PIURA.')
        self.assertNotContains(r, 'Leer otra vez de SUNAT')

    def test_solo_descarga_enlaces_https_de_sunat(self):
        self.assertTrue(lector_qr.es_enlace_sunat(URL))
        for otro in ('http://e-factura.sunat.gob.pe/x', 'https://sunat.gob.pe.malo.com/x', 'https://evil.com/?sunat.gob.pe',
                     'https://127.0.0.1/descargaqr'):
            self.assertFalse(lector_qr.es_enlace_sunat(otro), otro)
        with patch.object(lector_qr, '_descargar') as descarga:
            self.assertIsNone(lector_qr.obtener_datos_de_enlace('https://evil.com/descargaqr?hashqr=1'))
            descarga.assert_not_called()

    def test_escanear_el_qr_reconoce_la_guia_que_llego_por_xml(self):
        guia, _ = srv.registrar_guia_xml(xml_guia(serie='EG07', numero=88), self.cliente, self.sol)
        with patch.object(lector_qr, '_descargar', return_value=pdf_gre()) as descarga:
            info = srv.verificar(self.admin, 'RECOJO', URL)
            self.assertIn('EG07-', info['detalle'])
            g = srv.registrar_recojo(self.admin, URL)
        self.assertEqual(descarga.call_count, 1)  # verificar y confirmar: una sola descarga
        self.assertEqual(g.pk, guia.pk)
        self.assertEqual(GuiaCliente.objects.count(), 1)  # sin duplicar la guía
        g.refresh_from_db()
        self.assertEqual((g.estado.codigo, g.qr_texto), ('CONFIRMADO', URL))
        self.assertEqual(srv.buscar_guia(lector_qr.interpretar(URL)).pk, guia.pk)  # el ingreso la reconoce por su QR

    def test_escanear_el_qr_crea_la_guia_con_los_datos_de_sunat(self):
        with patch.object(lector_qr, '_descargar', return_value=pdf_gre(numero='123')):
            g = srv.registrar_recojo(self.admin, URL)
        g.refresh_from_db()
        self.assertEqual((g.serie, g.numero, g.origen_datos, g.datos_completos), ('EG07', '123', 'QR', True))
        self.assertEqual((g.llegada_ubigeo, g.departamento, g.bultos), ('200115', 'PIURA', 6))
        self.assertEqual(g.solicitud, self.sol)

    def test_sin_conexion_a_sunat_la_guia_queda_pendiente(self):
        self.sol.operador = self.admin  # sin RUC en el QR: va a la solicitud asignada al operador
        self.sol.save()
        with patch.object(lector_qr, '_descargar', side_effect=OSError('sin señal')):
            g = srv.registrar_recojo(self.admin, URL)
        g.refresh_from_db()
        self.assertEqual((g.serie, g.datos_completos, g.qr_texto), ('QR', False, URL))

    def test_xml_dentro_de_un_zip(self):
        import io
        import zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as z:
            z.writestr(f'{RUC_CLIENTE}-09-EG07-9.xml', xml_guia(serie='EG07', numero=9))
        d = lector_qr.leer_documento(buf.getvalue())
        self.assertEqual((d['serie'], d['numero'], d['completos']), ('EG07', '9', True))
