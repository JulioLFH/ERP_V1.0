"""v1.117.23: acumulador de órdenes para facturar a una fecha de corte.

Las cotizaciones (u órdenes de pedido) aprobadas de los clientes del servicio logístico se acumulan hasta su fecha de
corte y se facturan juntas: una factura por cliente (y por moneda) con todas sus líneas. El día de corte de cada
cliente está en su ficha (1 a 31; 31 = fin de mes) y sugiere a quién facturar; logística puede cambiar la fecha al
generar. La factura queda registrada en Ventas: no se envía a SUNAT desde aquí."""
import calendar
from collections import OrderedDict
from datetime import date, timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

PRODUCTO = ('SRVTRA', 'Servicio de transporte de carga')


class ErrorFacturacion(Exception):
    pass


def _dia(anio, mes, dia):
    return date(anio, mes, min(dia, calendar.monthrange(anio, mes)[1]))


def ultimo_corte(dia_corte, fecha):
    """La fecha de corte más reciente hasta `fecha` (el día del mes, o el último día si el mes es más corto). Sin día
    fijo (0): la misma fecha."""
    if not dia_corte:
        return fecha
    corte = _dia(fecha.year, fecha.month, dia_corte)
    if corte > fecha:
        anterior = fecha.replace(day=1) - timedelta(days=1)
        corte = _dia(anterior.year, anterior.month, dia_corte)
    return corte


def pendientes(hasta):
    """Cotizaciones aprobadas con fecha hasta `hasta`, de clientes del servicio logístico con contrato en CRM ›
    Contratos (v1.117.25: aunque ya haya vencido, lo pedido durante el contrato se factura), aún sin facturar."""
    from ventas.models import ContratoServicio, Cotizacion

    from .models import ClienteLogistico
    clientes = ClienteLogistico.objects.filter(
        tercero_id__in=ContratoServicio.objects.values('tercero_id')).values('tercero_id')
    return Cotizacion.objects.filter(estado='APROBADO', tipo__in=('COT', 'PED'), fecha__lte=hasta, total__gt=0,
                                     tercero_id__in=clientes, ventas__isnull=True,
                                     facturas_acumuladas__isnull=True) \
        .select_related('tercero').order_by('tercero__nombre', 'moneda', 'fecha', 'pk').distinct()


def resumen(hasta):
    """[{cliente, perfil, moneda, cotizaciones, total, corte, sugerido}] por cliente y moneda. `corte` es el último
    corte del cliente hasta `hasta`; `sugerido` = tiene día de corte y algo aprobado hasta ese corte."""
    from .models import ClienteLogistico
    perfiles = {p.tercero_id: p for p in ClienteLogistico.objects.all()}
    filas = OrderedDict()
    for cot in pendientes(hasta):
        perfil = perfiles.get(cot.tercero_id)
        clave = (cot.tercero_id, cot.moneda)
        if clave not in filas:
            dia = perfil.dia_corte if perfil else 0
            filas[clave] = {'clave': f'{cot.tercero_id}-{cot.moneda}', 'cliente': cot.tercero, 'perfil': perfil,
                            'moneda': cot.moneda, 'simbolo': cot.simbolo, 'cotizaciones': [], 'total': Decimal('0'),
                            'dia_corte': dia, 'corte': ultimo_corte(dia, hasta)}
        filas[clave]['cotizaciones'].append(cot)
        filas[clave]['total'] += cot.total
    for f in filas.values():
        f['al_corte'] = [c for c in f['cotizaciones'] if c.fecha <= f['corte']]
        f['sugerido'] = bool(f['dia_corte']) and bool(f['al_corte'])
    return list(filas.values())


def producto_servicio():
    """El servicio «Transporte de carga» (detracción 4 %, código 027) para las líneas de la cotización sin producto."""
    from contabilidad.models import CuentaDefecto
    from core.models import Producto
    codigo, nombre = PRODUCTO
    p = Producto.objects.filter(codigo=codigo).first()
    if p is None:
        p = Producto(codigo=codigo, nombre=nombre, clase='SERVICIO', unidad='ZZ', puede_comprarse=False)
        p.cuenta_venta = CuentaDefecto.mapa().get('ventas_servicios')
        p.detraccion_pct = Decimal('4')
        p.detraccion_codigo = '027'
        p.save()
    return p


def _validar_periodo(fecha):
    from contabilidad.models import PeriodoContable
    if PeriodoContable.esta_cerrado(fecha.strftime('%Y%m')):
        raise ErrorFacturacion(f'El periodo {fecha:%m/%Y} está cerrado.')


@transaction.atomic
def facturar(cliente, moneda, corte, usuario=None, emision=None):
    """Una factura con las cotizaciones aprobadas del cliente hasta `corte`, en esa moneda. Las cotizaciones pasan a
    «Atendido / Facturado» y quedan ligadas a la factura. No se envía a SUNAT."""
    from core.models import Serie
    from ventas.forms import _serie_defecto
    from ventas.models import Venta, VentaItem
    from ventas.seguimiento_pedido import _historial

    from .models import FacturaAcumulada
    emision = emision or timezone.localdate()
    if corte > emision:
        raise ErrorFacturacion('La fecha de corte no puede ser posterior a la fecha de emisión.')
    if cliente.tipo_doc != '6':
        raise ErrorFacturacion(f'{cliente.nombre} no tiene RUC: lo acumulado se factura.')
    cots = list(pendientes(corte).filter(tercero=cliente, moneda=moneda).select_for_update(of=('self',)))
    if not cots:
        raise ErrorFacturacion(f'{cliente.nombre} no tiene cotizaciones aprobadas sin facturar hasta el '
                               f'{corte:%d/%m/%Y}.')
    _validar_periodo(emision)
    dias = cliente.dias_credito or 0
    numeros = [c.numero for c in cots]
    serie, numero = Serie.siguiente('01', _serie_defecto('01'))
    venta = Venta.objects.create(
        tipo_comprobante='01', serie=serie, numero=numero, tercero=cliente, fecha_emision=emision,
        fecha_vencimiento=emision + timedelta(days=dias), forma_pago='CREDITO' if dias else 'CONTADO', cuotas=1,
        tipo_operacion=cots[0].tipo_operacion, moneda=moneda, tipo_cambio=cots[-1].tipo_cambio,
        descontar_stock=False, cotizacion=cots[0] if len(cots) == 1 else None,
        otros_documentos=', '.join(numeros)[:250],
        glosa=f'Servicio logístico acumulado al {corte:%d/%m/%Y}: {", ".join(numeros)}'[:500])
    servicio = None
    for cot in cots:
        for item in cot.items.select_related('producto').order_by('pk'):
            if not item.precio_unitario:
                continue
            if item.producto_id is None:
                servicio = servicio or producto_servicio()
            VentaItem.objects.create(
                documento=venta, producto=item.producto or servicio, cantidad=item.cantidad,
                precio_unitario=item.precio_unitario, descuento_pct=item.descuento_pct,
                afectacion=item.afectacion or 'GRAVADA', descripcion=f'{cot.numero} · {item.descripcion}'[:250])
    if not venta.items.exists():
        raise ErrorFacturacion('Las cotizaciones no tienen líneas con precio.')
    venta.calcular_totales()
    venta.proponer_detraccion()
    venta.save()
    acumulada = FacturaAcumulada.objects.create(venta=venta, cliente=cliente, corte=corte,
                                                creado_por=usuario if getattr(usuario, 'is_authenticated', False)
                                                else None)
    acumulada.cotizaciones.set(cots)
    comprobante = f'{venta.serie}-{venta.numero}'
    for cot in cots:
        type(cot).objects.filter(pk=cot.pk).update(estado='ATENDIDO')
        _historial(cot, 'MODIFICAR', f'Facturada en {comprobante} (acumulado al {corte:%d/%m/%Y}).',
                   {'estado': ['Aprobado', 'Atendido / Facturado']})
    return venta


def facturar_varios(filas, usuario=None, emision=None):
    """filas [(cliente, moneda, corte)] → ([ventas], [(cliente, error)]). Cada cliente va por su cuenta: el error de
    uno no detiene a los demás."""
    ventas, errores = [], []
    for cliente, moneda, corte in filas:
        try:
            ventas.append(facturar(cliente, moneda, corte, usuario, emision))
        except ErrorFacturacion as exc:
            errores.append((cliente, str(exc)))
    return ventas, errores
