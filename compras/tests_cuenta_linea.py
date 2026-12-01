"""v1.117.42: una factura de compra con varios conceptos, cada línea a su propia cuenta contable."""
from decimal import Decimal as D
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from contabilidad import pcge
from contabilidad.centralizar import centralizar_periodo
from contabilidad.models import AsientoLinea, CentroCosto, CuentaContable
from core.models import Empresa, Producto, Tercero

from .models import Compra


class CuentaPorLineaTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('seed_demo', verbosity=0)
        cls.user = User.objects.create_superuser('t', 't@t.com', 'x')
        cls.prov = Tercero.objects.filter(tipo='PROVEEDOR', tipo_doc='6').first()
        imputable = CuentaContable.objects.filter(imputable=True)
        cls.servicios = imputable.filter(codigo__startswith='636').order_by('codigo').first()
        cls.suministros = imputable.filter(codigo__startswith='656').order_by('codigo').first()
        cls.centro = CentroCosto.objects.filter(activo=True).first()

    def setUp(self):
        Empresa.objects.update(exigir_orden_compra=False, bloquear_deuda_vencida=False)
        self.addCleanup(pcge.limpiar_detalle)
        self.client.force_login(self.user)
        p = patch('core.tipo_cambio._consultar', return_value=(D('3.441'), D('3.450')))
        p.start()
        self.addCleanup(p.stop)

    def registrar(self, numero, lineas, centro=True):
        data = {
            'tipo_comprobante': '01', 'serie': 'F800', 'numero': numero, 'tercero': self.prov.pk,
            'fecha_emision': '2026-10-01', 'fecha_vencimiento': '', 'periodo': '', 'clasificacion': 'GASTO',
            'forma_pago': 'CONTADO', 'moneda': 'PEN', 'tipo_cambio': '1', 'tipo_operacion': 'GRAVADA',
            'detraccion_pct': '0', 'retencion_pct': '0', 'percepcion_pct': '0', 'icbper': '0', 'otros_cargos': '0',
            'glosa': '', 'centro_costo': self.centro.pk if centro else '', 'ingresar_almacen': '',
            'items-TOTAL_FORMS': str(len(lineas)), 'items-INITIAL_FORMS': '0', 'items-MIN_NUM_FORMS': '1',
            'items-MAX_NUM_FORMS': '1000',
        }
        for n, (desc, precio, cuenta, producto) in enumerate(lineas):
            data.update({f'items-{n}-descripcion': desc, f'items-{n}-cantidad': '1',
                         f'items-{n}-precio_unitario': precio, f'items-{n}-producto': producto or '',
                         f'items-{n}-cuenta_contable': cuenta.pk if cuenta else ''})
        return self.client.post(reverse('compras:nuevo'), data)

    def test_cada_linea_va_a_su_cuenta(self):
        r = self.registrar('1', [('Mantenimiento', '1000', self.servicios, None),
                                 ('Útiles de oficina', '200', self.suministros, None)])
        self.assertEqual(r.status_code, 302, r.content[:3000] if r.status_code == 200 else '')
        c = Compra.objects.get(serie='F800', numero='1')
        self.assertEqual([i.cuenta_contable for i in c.items.all()], [self.servicios, self.suministros])
        self.assertEqual(centralizar_periodo('202610')['errores'], [])
        debe = {}
        for l in AsientoLinea.objects.filter(asiento__compra=c).select_related('cuenta'):
            debe[l.cuenta.codigo] = debe.get(l.cuenta.codigo, D0) + l.debe
        self.assertEqual(debe[pcge.al_detalle(self.servicios, 'PEN').codigo], D('1000.00'))
        self.assertEqual(debe[pcge.al_detalle(self.suministros, 'PEN').codigo], D('200.00'))
        r = self.client.get(reverse('compras:detalle', args=[c.pk]))
        self.assertContains(r, self.servicios.codigo)

    def test_el_formulario_muestra_la_cuenta_de_la_linea(self):
        r = self.client.get(reverse('compras:nuevo'))
        self.assertContains(r, 'items-0-cuenta_contable')
        r = self.client.get(reverse('ventas:nuevo'))
        self.assertNotContains(r, 'items-0-cuenta_contable')

    def test_producto_de_almacen_no_lleva_cuenta_propia(self):
        bien = Producto.objects.filter(tipo='BIEN', activo=True, es_plantilla=False).first()
        r = self.registrar('2', [('Mercadería', '100', self.servicios, bien.pk)])
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'Los productos de almacén van a su cuenta de compra')

    def test_cuenta_que_exige_centro_pide_el_centro(self):
        r = self.registrar('3', [('Mantenimiento', '1000', self.servicios, None)], centro=False)
        self.assertEqual(r.status_code, 200)
        self.assertFalse(Compra.objects.filter(serie='F800', numero='3').exists())


D0 = D('0')
