"""v1.117.55: el correo del comprobante adjunta la factura aunque no haya OSE (facturación directa con SUNAT): el PDF de
la representación impresa del ERP, y el XML firmado y el CDR guardados en el ERP."""
import os
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from core.models import Empresa
from core.sunat_directo import _guardar_archivos

from . import envio
from .models import Venta


class AdjuntosFacturacionDirectaTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('seed_demo', verbosity=0)
        cls.user = User.objects.create_superuser('adj55', 'a@a.com', 'x')
        cls.venta = Venta.objects.filter(estado='REGISTRADO', tipo_comprobante='01').first()
        _guardar_archivos(cls.venta, 'NOMBRE', b'<Invoice>firmado</Invoice>', b'<ApplicationResponse/>')
        cls.venta.enlace_pdf = ''
        cls.venta.save()

    def setUp(self):
        self.client.force_login(self.user)

    def enviar(self):
        with patch('core.correo.enviar') as enviar:
            r = self.client.post(reverse('ventas:enviar_correo', args=[self.venta.pk]), {'para': 'cliente@correo.pe'})
        self.assertEqual(r.status_code, 302)
        return enviar.call_args.kwargs['adjuntos']

    @patch.object(envio, 'pdf_impreso', return_value=b'%PDF-1.4 prueba')
    def test_adjunta_pdf_xml_y_cdr_guardados(self, pdf):
        base = f'{Empresa.actual().ruc}-01-{self.venta.numero_completo}'
        archivos = {n: (d, t) for n, d, t in self.enviar()}
        self.assertEqual(archivos[f'{base}.pdf'], (b'%PDF-1.4 prueba', 'application/pdf'))
        self.assertEqual(archivos[f'{base}.xml'], (b'<Invoice>firmado</Invoice>', 'application/xml'))
        self.assertEqual(archivos[f'R-{base}.xml'], (b'<ApplicationResponse/>', 'application/xml'))
        pdf.assert_called_once()

    @patch.object(envio, 'pdf_impreso', return_value=None)
    def test_sin_pdf_igual_envia_xml_y_cdr(self, _):
        self.assertEqual(len(self.enviar()), 2)

    @skipUnless(any(os.path.exists(n) for n in envio.NAVEGADORES), 'sin Chrome ni Edge en este equipo')
    def test_pdf_real_de_la_representacion_impresa(self):
        from django.test import RequestFactory
        request = RequestFactory().get('/')
        request.user, request.session = self.user, self.client.session
        datos = envio.pdf_impreso(request, self.venta)
        self.assertTrue(datos and datos.startswith(b'%PDF'))
        self.assertGreater(len(datos), 5000)

    @patch.object(envio, 'NAVEGADORES', [])
    def test_sin_navegador_no_hay_pdf(self):
        self.assertIsNone(envio.pdf_impreso(None, self.venta))

    @patch.object(envio, '_descargar', return_value=('x.pdf', b'%PDF ose', 'application/pdf'))
    def test_con_ose_usa_su_pdf(self, descargar):
        Venta.objects.filter(pk=self.venta.pk).update(enlace_pdf='https://ose.pe/f.pdf')
        with patch.object(envio, 'pdf_impreso') as impreso:
            self.enviar()
        impreso.assert_not_called()
