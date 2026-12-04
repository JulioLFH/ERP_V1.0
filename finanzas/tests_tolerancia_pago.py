"""v1.117.61: tolerancia de pagos (Ajustes › Empresa, ±1 por defecto). En Tesorería › Pagos, pagar de más dentro de
la tolerancia aplica el saldo a la factura y deja el exceso como anticipo al proveedor (mismo N° de operación); más
allá de la tolerancia, o en cobranzas, se sigue rechazando."""
from decimal import Decimal as D
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from compras.models import Compra
from compras.tests_detraccion import DetraccionTest
from core.models import Empresa, Producto, Tercero

from .models import Cuenta, Movimiento


class ToleranciaPagoTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('seed_demo', verbosity=0)
        cls.user = User.objects.create_superuser('tp', 'tp@t.com', 'x')
        cls.servicio = Producto.objects.get(codigo='P003')
        cls.servicio.detraccion_codigo, cls.servicio.detraccion_pct = '18', D('12')
        cls.servicio.save()
        cls.prov = Tercero.objects.filter(tipo='PROVEEDOR', tipo_doc='6').first()
        Cuenta.objects.filter(es_detracciones=True).update(activo=False)
        cls.bn = Cuenta.objects.create(nombre='BN detracciones', banco='BN', es_detracciones=True,
                                       numero='00-068-123456', saldo_inicial=D('10000'))

    setUp = DetraccionTest.setUp
    compra = DetraccionTest.compra

    def pagar(self, c, monto, **extra):
        return self.client.post(reverse('finanzas:pago') + f'?doc={c.pk}&detraccion=1', {
            'cuenta': self.bn.pk, 'fecha': '2026-10-05', 'medio_pago': 'DEPOSITO', 'numero_operacion': '000068',
            'es_detraccion': 'on', f'monto_{c.pk}': monto, **extra}, follow=True)

    def test_un_sol_de_mas_queda_como_anticipo(self):
        c, _ = self.compra('31', '1000', pct='12')  # 1180, detracción 141.60
        r = self.pagar(c, '1181')
        self.assertContains(r, 'anticipo al proveedor')
        det = Movimiento.objects.get(compra=c)
        self.assertEqual((det.concepto, det.monto, det.monto_doc), ('DETRACCION', D('1180.00'), D('1180.00')))
        ant = Movimiento.objects.get(concepto='ANTICIPO', numero_operacion='000068')
        self.assertEqual((ant.tipo, ant.monto, ant.tercero, ant.cuenta, ant.anticipo_disponible),
                         ('EGRESO', D('1.00'), self.prov, self.bn, D('1.00')))
        self.assertEqual(Compra.objects.con_saldos().get(pk=c.pk).saldo, 0)

    def test_fuera_de_la_tolerancia_se_rechaza(self):
        c, _ = self.compra('32', '1000', pct='12')
        r = self.pagar(c, '1181.01')
        self.assertContains(r, 'la tolerancia de pagos es ±1.00')
        self.assertFalse(Movimiento.objects.filter(numero_operacion='000068').exists())

    def test_tolerancia_configurable_en_ajustes(self):
        Empresa.objects.update(tolerancia_pago=D('0'))
        c, _ = self.compra('33', '1000', pct='12')
        self.assertContains(self.pagar(c, '1180.50'), 'el monto supera el saldo')
        self.assertFalse(Movimiento.objects.filter(numero_operacion='000068').exists())
        Empresa.objects.update(tolerancia_pago=D('5'))
        self.pagar(c, '1184')
        self.assertEqual(Movimiento.objects.get(concepto='ANTICIPO', numero_operacion='000068').monto, D('4.00'))
        r = self.client.get(reverse('empresa'))
        self.assertContains(r, 'name="tolerancia_pago"')

    def test_por_defecto_es_un_sol(self):
        self.assertEqual(Empresa.actual().tolerancia_pago, D('1'))
