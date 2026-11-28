"""v1.117.23: acumulador de órdenes. Las cotizaciones aprobadas de los clientes del servicio logístico se facturan
juntas a una fecha de corte: una factura por cliente; el día de corte de la ficha sugiere a quién le toca."""
from datetime import date, timedelta
from decimal import Decimal as D

from django.urls import reverse
from django.utils import timezone

from core.models import Producto, Tercero
from ventas.models import Cotizacion, CotizacionItem, Venta

from . import facturacion as fac
from .models import ClienteLogistico, FacturaAcumulada
from .tests import Base


class FacturacionAcumuladaTest(Base):
    def cot(self, cliente=None, fecha=None, precio='100', estado='APROBADO', producto=None, n=[0]):
        n[0] += 1
        c = Cotizacion.objects.create(tipo='COT', numero=f'CT99-{n[0]}', tercero=cliente or self.cliente,
                                      fecha=fecha or timezone.localdate(), estado=estado)
        CotizacionItem.objects.create(documento=c, descripcion='Servicio de transporte de carga · Guía EG01-1',
                                      cantidad=D('1'), precio_unitario=D(precio), afectacion='GRAVADA',
                                      producto=producto)
        c.calcular_totales()
        c.save()
        return c

    def test_ultimo_corte(self):
        self.assertEqual(fac.ultimo_corte(15, date(2026, 11, 20)), date(2026, 11, 15))
        self.assertEqual(fac.ultimo_corte(15, date(2026, 11, 10)), date(2026, 10, 15))
        self.assertEqual(fac.ultimo_corte(31, date(2026, 11, 30)), date(2026, 11, 30))  # fin de mes
        self.assertEqual(fac.ultimo_corte(31, date(2026, 11, 29)), date(2026, 10, 31))
        self.assertEqual(fac.ultimo_corte(30, date(2026, 3, 1)), date(2026, 2, 28))
        self.assertEqual(fac.ultimo_corte(0, date(2026, 11, 29)), date(2026, 11, 29))

    def test_una_factura_por_cliente_con_sus_cotizaciones(self):
        hoy = timezone.localdate()
        a = self.cot(fecha=hoy - timedelta(days=3))
        b = self.cot(fecha=hoy - timedelta(days=1), precio='250')
        self.cot(estado='PENDIENTE')  # borrador: no entra
        self.cot(precio='0')  # sin precio: no entra
        sin_ficha = Tercero.objects.create(tipo='CLIENTE', tipo_doc='6', numero_doc='20999999991', nombre='Otro SAC')
        self.cot(cliente=sin_ficha)  # no es cliente del servicio logístico
        filas = fac.resumen(hoy)
        self.assertEqual(len(filas), 1)
        self.assertEqual([c.pk for c in filas[0]['cotizaciones']], [a.pk, b.pk])
        self.assertEqual(filas[0]['total'], a.total + b.total)
        self.assertFalse(filas[0]['sugerido'])  # sin día de corte
        venta = fac.facturar(self.cliente, 'PEN', hoy, self.admin)
        self.assertEqual((venta.tipo_comprobante, venta.tercero, venta.forma_pago), ('01', self.cliente, 'CREDITO'))
        self.assertEqual(venta.fecha_vencimiento, hoy + timedelta(days=30))
        self.assertEqual(venta.base_imponible, D('350.00'))
        self.assertEqual(venta.items.count(), 2)
        self.assertIn(a.numero, venta.otros_documentos)
        self.assertEqual(venta.items.first().producto.codigo, 'SRVTRA')  # la línea sin producto
        self.assertEqual(set(Cotizacion.objects.filter(pk__in=[a.pk, b.pk]).values_list('estado', flat=True)),
                         {'ATENDIDO'})
        acumulada = FacturaAcumulada.objects.get(venta=venta)
        self.assertEqual(set(acumulada.cotizaciones.values_list('pk', flat=True)), {a.pk, b.pk})
        self.assertEqual(Venta.objects.filter(tercero=self.cliente).count(), 1)
        with self.assertRaises(fac.ErrorFacturacion):  # ya no queda nada por facturar
            fac.facturar(self.cliente, 'PEN', hoy, self.admin)
        self.assertEqual(fac.resumen(hoy), [])

    def test_corte_deja_lo_posterior_para_el_siguiente(self):
        hoy = timezone.localdate()
        antes = self.cot(fecha=hoy - timedelta(days=10))
        despues = self.cot(fecha=hoy)
        venta = fac.facturar(self.cliente, 'PEN', hoy - timedelta(days=5))
        self.assertEqual(list(venta.acumulado_logistico.cotizaciones.values_list('pk', flat=True)), [antes.pk])
        self.assertEqual(Cotizacion.objects.get(pk=despues.pk).estado, 'APROBADO')
        with self.assertRaises(fac.ErrorFacturacion):
            fac.facturar(self.cliente, 'PEN', hoy + timedelta(days=1))  # corte futuro

    def test_dia_de_corte_sugiere(self):
        hoy = timezone.localdate()
        ClienteLogistico.objects.filter(pk=self.perfil.pk).update(dia_corte=hoy.day)
        self.cot(fecha=hoy)
        fila = fac.resumen(hoy)[0]
        self.assertTrue(fila['sugerido'])
        self.assertEqual(fila['corte'], hoy)

    def test_producto_de_la_linea_se_respeta(self):
        p = Producto.objects.filter(clase='SERVICIO').first() or Producto.objects.create(
            codigo='SRVX', nombre='Flete', clase='SERVICIO', unidad='ZZ')
        self.cot(producto=p)
        venta = fac.facturar(self.cliente, 'PEN', timezone.localdate())
        self.assertEqual(venta.items.get().producto, p)

    def test_pantalla_y_ficha(self):
        self.cot()
        self.client.force_login(self.admin)
        url = reverse('operador_logistico:facturacion')
        self.assertContains(self.client.get(url), self.cliente.nombre)
        hoy = timezone.localdate().isoformat()
        clave = f'{self.cliente.pk}-PEN'
        r = self.client.post(url, {'hasta': hoy, 'clientes': [clave], f'corte_{clave}': hoy})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(FacturaAcumulada.objects.count(), 1)
        self.assertContains(self.client.get(url), 'Últimas facturas de lo acumulado')
        r = self.client.post(reverse('operador_logistico:cliente', args=[self.cliente.pk]), {
            'servicio_logistico': 'on', 'correos': 'despachos@cliente.pe', 'celulares': '', 'almacen_direccion': 'X',
            'almacen_ubigeo': '070101', 'almacen_referencia': '', 'contacto': 'Rosa', 'dia_corte': '31'})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(ClienteLogistico.objects.get(pk=self.perfil.pk).dia_corte, 31)

    def test_generar_exige_permiso_de_ventas(self):
        self.cot()
        u = self.usuario('logistica', ['operador_logistico'], ['operador_logistico.planificar'])
        self.client.force_login(u)
        url = reverse('operador_logistico:facturacion')
        clave = f'{self.cliente.pk}-PEN'
        r = self.client.post(url, {'clientes': [clave]})
        self.assertIn(r.status_code, (302, 403))
        self.assertFalse(FacturaAcumulada.objects.exists())
