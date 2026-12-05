"""v1.117.63: un recibo por honorarios de más de S/ 1,500 lleva el 8 % de retención salvo «Sin retención de 4ta»."""
from decimal import Decimal as D
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from contabilidad import pcge
from contabilidad.models import CentroCosto
from core.models import Empresa, Tercero

from .models import Compra


class SinRetencionCuartaTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('seed_demo', verbosity=0)
        cls.user = User.objects.create_superuser('t', 't@t.com', 'x')
        cls.prov = Tercero.objects.create(tipo='PROVEEDOR', tipo_doc='6', numero_doc='10266933318',
                                          nombre='ABANTO AREVALO JACQUELINE')
        cls.centro = CentroCosto.objects.filter(activo=True).first()

    def setUp(self):
        Empresa.objects.update(exigir_orden_compra=False, bloquear_deuda_vencida=False)
        self.addCleanup(pcge.limpiar_detalle)
        self.client.force_login(self.user)
        p = patch('core.tipo_cambio._consultar', return_value=(D('3.441'), D('3.450')))
        p.start()
        self.addCleanup(p.stop)

    def datos(self, numero, monto, tipo='02', pct='0', sin=False):
        d = {
            'tipo_comprobante': tipo, 'serie': 'E001', 'numero': numero, 'tercero': self.prov.pk,
            'fecha_emision': '2026-10-26', 'fecha_vencimiento': '', 'periodo': '',
            'clasificacion': 'HONORARIOS' if tipo == '02' else 'SERVICIO',
            'forma_pago': 'CONTADO', 'moneda': 'PEN', 'tipo_cambio': '1',
            'tipo_operacion': 'INAFECTA' if tipo == '02' else 'GRAVADA',
            'detraccion_pct': '0', 'retencion_pct': pct, 'percepcion_pct': '0', 'icbper': '0', 'otros_cargos': '0',
            'glosa': '', 'ingresar_almacen': '', 'centro_costo': self.centro.pk,
            'items-TOTAL_FORMS': '1', 'items-INITIAL_FORMS': '0', 'items-MIN_NUM_FORMS': '1',
            'items-MAX_NUM_FORMS': '1000',
            'items-0-descripcion': 'SERVICIO DE CONSULTORIA', 'items-0-cantidad': '1', 'items-0-precio_unitario': monto,
        }
        if sin:
            d['sin_retencion_cuarta'] = 'on'
        return d

    @staticmethod
    def errores(r):
        if r.status_code != 200 or not r.context:
            return ''
        return f"{r.context['form'].errors.as_text()} {[f.errors for f in r.context['formset'].forms]}"

    def registrar(self, *a, **kw):
        return self.client.post(reverse('compras:nuevo'), self.datos(*a, **kw))

    def test_mas_de_1500_retiene_el_8(self):
        r = self.registrar('79', '15000')
        self.assertEqual(r.status_code, 302, self.errores(r))
        c = Compra.objects.get(numero='79')
        self.assertEqual(c.retencion_monto, D('1200.00'))

    def test_sin_retencion_de_cuarta_no_retiene(self):
        r = self.registrar('80', '15000', sin=True)
        self.assertEqual(r.status_code, 302, self.errores(r))
        c = Compra.objects.get(numero='80')
        self.assertTrue(c.sin_retencion_cuarta)
        self.assertEqual(c.retencion_monto, D('0'))
        self.assertEqual(c.total, D('15000.00'))

    def test_hasta_1500_no_retiene(self):
        self.registrar('81', '1500')
        self.assertEqual(Compra.objects.get(numero='81').retencion_monto, D('0'))

    def test_marcar_sin_retencion_y_poner_porcentaje_es_error(self):
        r = self.registrar('82', '15000', pct='8', sin=True)
        self.assertEqual(r.status_code, 200)
        self.assertFalse(Compra.objects.filter(numero='82').exists())
        self.assertContains(r, 'deje el % de retención en 0')

    def test_editar_y_marcar_sin_retencion_la_quita(self):
        self.registrar('83', '15000')
        c = Compra.objects.get(numero='83')
        self.assertEqual(c.retencion_monto, D('1200.00'))
        d = self.datos('83', '15000', sin=True)
        it = c.items.get()
        d.update({'items-INITIAL_FORMS': '1', 'items-0-id': it.pk})
        r = self.client.post(reverse('compras:editar', args=[c.pk]), d)
        self.assertEqual(r.status_code, 302, self.errores(r))
        c.refresh_from_db()
        self.assertEqual(c.retencion_monto, D('0'))

    def test_en_otro_tipo_la_casilla_no_se_guarda(self):
        prov = Tercero.objects.filter(tipo='PROVEEDOR', tipo_doc='6').exclude(pk=self.prov.pk).first()
        d = self.datos('84', '1000', tipo='01', sin=True)
        d.update({'serie': 'F001', 'tercero': prov.pk})
        r = self.client.post(reverse('compras:nuevo'), d)
        self.assertEqual(r.status_code, 302, self.errores(r))
        self.assertFalse(Compra.objects.get(serie='F001', numero='84').sin_retencion_cuarta)
