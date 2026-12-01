"""v1.117.36: transferencia entre una cuenta en soles y otra en dólares con el tipo de cambio pactado."""
from datetime import date
from decimal import Decimal as D
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from contabilidad import pcge
from contabilidad.centralizar import centralizar_periodo
from contabilidad.models import AsientoLinea

from .models import Cuenta, Movimiento

F = date(2025, 5, 12)
P = '202505'


class TransferenciaEntreMonedasTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_superuser('t', 't@t.com', 'x')
        cls.soles = Cuenta.objects.create(nombre='BCP soles', banco='BCP', moneda='PEN', saldo_inicial=D('50000'))
        cls.dolares = Cuenta.objects.create(nombre='BCP dólares', banco='BCP', moneda='USD',
                                            saldo_inicial=D('10000'))
        cls.soles2 = Cuenta.objects.create(nombre='BBVA soles', banco='BBVA', moneda='PEN')

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.addCleanup(pcge.limpiar_detalle)
        p = patch('core.tipo_cambio._consultar', return_value=(D('3.700'), D('3.750')))  # T.C. del día: 3.75
        p.start()
        self.addCleanup(p.stop)
        self.client.force_login(self.user)

    def transferir(self, origen, destino, monto, tc=''):
        return self.client.post(reverse('finanzas:transferencia'), {
            'origen': origen.pk, 'destino': destino.pk, 'fecha': F.isoformat(), 'monto': monto,
            'tipo_cambio': tc, 'numero_operacion': f'OP-{origen.pk}-{destino.pk}'})

    def par(self):
        salida = Movimiento.objects.get(concepto='TRANSFERENCIA', tipo='EGRESO')
        return salida, Movimiento.objects.get(transferencia_par=salida)

    def asiento(self, salida):
        r = centralizar_periodo(P)
        self.assertEqual(r['errores'], [])
        return list(AsientoLinea.objects.filter(asiento__movimiento=salida).select_related('cuenta'))

    def test_de_soles_a_dolares_llega_monto_entre_tc(self):
        r = self.transferir(self.soles, self.dolares, '3800', '3.80')
        self.assertEqual(r.status_code, 302)
        salida, entrada = self.par()
        self.assertEqual((salida.cuenta, salida.monto), (self.soles, D('3800.00')))
        self.assertEqual((entrada.cuenta, entrada.monto), (self.dolares, D('1000.00')))
        self.assertIn('T.C. 3.8', salida.glosa)
        lineas = self.asiento(salida)
        banco_usd = next(l for l in lineas if l.debe_me)
        # v1.117.38: compra de dólares al T.C. pactado, sin diferencia de cambio
        self.assertEqual((banco_usd.debe, banco_usd.debe_me), (D('3800.00'), D('1000.00')))
        self.assertIn(D('3800.00'), [l.haber for l in lineas])  # sale del banco en soles
        self.assertFalse([l for l in lineas if l.glosa == 'Diferencia de cambio'])
        self.assertEqual(lineas[0].asiento.tipo_cambio, D('3.800'))
        self.assertEqual(sum(l.debe for l in lineas), sum(l.haber for l in lineas))

    def test_de_dolares_a_soles_llega_monto_por_tc(self):
        r = self.transferir(self.dolares, self.soles, '1000', '3.78')
        self.assertEqual(r.status_code, 302)
        salida, entrada = self.par()
        self.assertEqual(salida.monto, D('1000.00'))
        self.assertEqual(entrada.monto, D('3780.00'))
        lineas = self.asiento(salida)
        banco_usd = next(l for l in lineas if l.haber_me)
        self.assertEqual((banco_usd.haber, banco_usd.haber_me), (D('3780.00'), D('1000.00')))  # al T.C. pactado
        self.assertIn(D('3780.00'), [l.debe for l in lineas])  # llega al banco en soles
        self.assertFalse([l for l in lineas if l.glosa == 'Diferencia de cambio'])
        self.assertEqual(sum(l.debe for l in lineas), sum(l.haber for l in lineas))

    def test_la_pantalla_muestra_el_tipo_de_cambio(self):
        r = self.client.get(reverse('finanzas:transferencia'))
        self.assertContains(r, 'id="id_tipo_cambio"')
        self.assertContains(r, 'Tipo de cambio pactado')
        self.assertNotContains(r, "style.display = distinta")  # v1.117.37: ya no se oculta

    def test_entre_monedas_exige_el_tipo_de_cambio(self):
        r = self.transferir(self.soles, self.dolares, '3800')
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'Indique el tipo de cambio')
        self.assertFalse(Movimiento.objects.filter(concepto='TRANSFERENCIA').exists())

    def test_misma_moneda_ignora_el_tipo_de_cambio(self):
        r = self.transferir(self.soles, self.soles2, '500', '3.80')
        self.assertEqual(r.status_code, 302)
        salida, entrada = self.par()
        self.assertEqual((salida.monto, entrada.monto), (D('500.00'), D('500.00')))
        self.assertNotIn('T.C.', salida.glosa)

    def test_el_sobregiro_se_mide_en_la_moneda_de_origen(self):
        r = self.transferir(self.dolares, self.soles, '10001', '3.75')  # tiene US$ 10,000
        self.assertEqual(r.status_code, 200)
        self.assertFalse(Movimiento.objects.filter(concepto='TRANSFERENCIA').exists())
