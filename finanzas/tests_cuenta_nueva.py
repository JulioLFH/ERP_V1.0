"""v1.117.40: un banco no se crea solo con el nombre y no se repite el nombre en la misma moneda."""
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from contabilidad import pcge

from .models import Cuenta


class CuentaNuevaTest(TestCase):
    def setUp(self):
        self.addCleanup(pcge.limpiar_detalle)
        self.client.force_login(User.objects.create_superuser('t', 't@t.com', 'x'))

    def crear(self, **datos):
        base = {'tipo': 'BANCO', 'nombre': 'BANCO INTERBANK', 'banco': 'INTERBANK', 'numero': '200-3008933675',
                'cci': '', 'moneda': 'PEN', 'incluir_en_efe': 'on', 'tipo_efectivo': '', 'cuenta_contable': '',
                'saldo_inicial': '0.00', 'activo': 'on'}
        base.update(datos)
        return self.client.post(reverse('finanzas:cuenta_nueva'), base)

    def test_banco_solo_con_el_nombre_no_se_guarda(self):
        r = self.crear(banco='', numero='')
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'Elija el banco.')
        self.assertContains(r, 'Indique el número de cuenta.')
        self.assertFalse(Cuenta.objects.exists())

    def test_banco_completo_se_guarda_con_su_subcuenta(self):
        self.assertEqual(self.crear().status_code, 302)
        c = Cuenta.objects.get()
        self.assertEqual((c.banco, c.numero), ('INTERBANK', '200-3008933675'))
        self.assertTrue(c.cuenta_contable_id)

    def test_mismo_nombre_en_la_misma_moneda_avisa(self):
        self.crear()
        r = self.crear(nombre='banco interbank ', numero='200-3008933676')
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'Ya existe la cuenta')
        self.assertEqual(Cuenta.objects.count(), 1)

    def test_mismo_nombre_en_otra_moneda_si_se_puede(self):
        self.crear()
        self.assertEqual(self.crear(moneda='USD', numero='200-3008933677').status_code, 302)
        self.assertEqual(Cuenta.objects.count(), 2)

    def test_caja_no_pide_banco_ni_numero(self):
        r = self.crear(tipo='CAJA', nombre='Caja chica', banco='', numero='')
        self.assertEqual(r.status_code, 302)
