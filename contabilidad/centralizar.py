"""Centralización contable por periodo.

Genera los asientos de: compras (libro 08), ventas (libro 14), caja y bancos (libro 01), movimientos de
inventario desde el kardex y diferencia de cambio de las cuentas en dólares (libro 05). Los asientos
automáticos de un periodo se regeneran completos; los manuales y la apertura no se tocan.

Reglas que mantienen los libros iguales a los auxiliares:
- Los importes en soles de cada comprobante (total_pen, igv_pen, ...) y de cada cobro/pago (monto_doc_pen)
  se calculan una sola vez y los usan el registro, las cuentas por cobrar/pagar y la contabilidad.
- La compra de mercadería va a 2811 (por recibir) vía destino de la 6011; el ingreso al almacén según el
  kardex la pasa a 20111. Ventas, guías y ajustes mueven la 20111 por el valor del kardex, y un ajuste final
  deja la 20111 igual a la valorización del inventario al cierre del mes.
- Cada caja o banco usa su propia subcuenta; los cobros/pagos de documentos en dólares registran la
  diferencia de cambio, y al cierre se ajustan los saldos en dólares al tipo de cambio del día.
"""
from collections import defaultdict
from datetime import date
from decimal import Decimal

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from compras.models import Compra
from core.models import Kardex, r2
from finanzas.models import Cuenta, Movimiento
from ventas.models import Venta

from . import pcge
from .models import ORIGENES_FIJOS, Asiento, AsientoLinea, CuentaDefecto, PeriodoContable
from .pcge import admite_centro

D0 = Decimal('0')


class ErrorContable(Exception):
    pass


class Borrador:
    """Acumula líneas de un asiento y las graba cuadradas."""

    def __init__(self, asiento, moneda='PEN', tc=Decimal('1'), en_periodo_cerrado=False, detallar=True):
        self.asiento = asiento
        self.detallar = detallar  # False: las cuentas tal cual (traspasos entre cuentas de la misma rama)
        self.lineas = []
        self.moneda = moneda
        self.tc = tc or Decimal('1')
        # solo la migración del sistema anterior escribe a propósito en un periodo ya cerrado (su ajuste de corte)
        self.en_periodo_cerrado = en_periodo_cerrado

    def add(self, cuenta, debe=D0, haber=D0, tercero=None, documento='', glosa='', centro_costo=None,
            importe_me=None, centro_beneficio=None, moneda=None):
        # la cuenta de 6 dígitos del plan cargado (4212 -> 421211); la de un cliente o proveedor, en la moneda de su
        # documento (421211 MN / 421212 ME), que puede no ser la del banco con que se paga
        general = cuenta
        if self.detallar:
            cuenta = pcge.al_detalle(cuenta, moneda or self.moneda,
                                     emparejar=tercero is not None and pcge.analisis_por_defecto(cuenta.codigo))
        debe, haber = r2(debe), r2(haber)
        # importes negativos pasan al lado contrario
        if debe < 0:
            debe, haber = D0, haber - debe
        if haber < 0:
            debe, haber = debe - haber, D0
        if not debe and not haber:
            return None
        if centro_beneficio is None and centro_costo is not None:
            centro_beneficio = centro_costo.beneficio  # la línea de negocio sale del centro de costo
        del_documento = centro_costo
        if centro_costo is not None and not admite_centro(cuenta):
            centro_costo = None  # la cuenta no lleva centro de costo (balance, compras 60, costo de ventas…)
        linea = AsientoLinea(cuenta=cuenta, debe=debe, haber=haber, tercero=tercero, documento=documento,
                             glosa=glosa[:200], centro_costo=centro_costo, centro_beneficio=centro_beneficio)
        linea.centro_documento = del_documento  # AUD-04: lo hereda su destino analítico aunque esta cuenta no lo lleve
        linea.cuenta_general = general  # su destino (clase 9) si la subcuenta de 6 dígitos no tiene uno propio
        if self.moneda == 'USD' and importe_me is not None:
            linea.debe_me = r2(abs(importe_me)) if debe else D0
            linea.haber_me = r2(abs(importe_me)) if haber else D0
        self.lineas.append(linea)
        return linea

    def neto(self, cuenta_aumenta, contra, importe, **kw):
        """Importe positivo: debe a cuenta_aumenta y haber a contra; negativo al revés."""
        if importe >= 0:
            self.add(cuenta_aumenta, debe=importe, **kw)
            self.add(contra, haber=importe, **kw)
        else:
            self.add(contra, debe=-importe, **kw)
            self.add(cuenta_aumenta, haber=-importe, **kw)

    def invertir(self):
        for l in self.lineas:
            l.debe, l.haber = l.haber, l.debe
            l.debe_me, l.haber_me = l.haber_me, l.debe_me

    def agregar_destinos(self):
        destinos = []
        plan = pcge.plan() if any(l.centro_costo or getattr(l, 'centro_documento', None)
                                  for l in self.lineas) else None
        for l in self.lineas:
            c = l.cuenta
            if not (c.destino_debe_id and c.destino_haber_id):
                c = getattr(l, 'cuenta_general', None) or c
            if c.destino_debe_id and c.destino_haber_id:
                neto = l.debe - l.haber
                if neto:
                    centro = l.centro_costo or getattr(l, 'centro_documento', None)
                    destino = pcge.al_detalle(_destino_por_centro(c.destino_debe, centro, plan))
                    if not l.centro_costo and centro is not None and not admite_centro(destino):
                        centro = None  # el heredado del documento solo va donde la cuenta de destino lo admite
                    destinos.append(AsientoLinea(cuenta=destino, debe=max(neto, D0), haber=max(-neto, D0),
                                                 glosa=f'Destino {l.cuenta.codigo}', centro_costo=centro,
                                                 centro_beneficio=l.centro_beneficio, es_destino=True))
                    destinos.append(AsientoLinea(cuenta=pcge.al_detalle(c.destino_haber), debe=max(-neto, D0),
                                                 haber=max(neto, D0),
                                                 glosa=f'Destino {l.cuenta.codigo}', es_destino=True))
        self.lineas.extend(destinos)

    def grabar(self):
        d = sum(l.debe for l in self.lineas)
        h = sum(l.haber for l in self.lineas)
        if d != h:
            raise ErrorContable(f'{self.asiento.glosa}: no cuadra (debe {d} / haber {h})')
        if not self.lineas:
            return None
        # CON-14: la centralización nunca graba en un periodo cerrado
        periodo = self.asiento.fecha.strftime('%Y%m')
        if not self.en_periodo_cerrado and PeriodoContable.esta_cerrado(periodo):
            raise ErrorContable(f'{self.asiento.glosa}: su fecha {self.asiento.fecha:%d/%m/%Y} cae en el periodo '
                                f'{periodo[4:]}/{periodo[:4]}, que está cerrado.')
        self.asiento.save()
        for l in self.lineas:
            l.asiento, l.norma = self.asiento, self.asiento.norma
        AsientoLinea.objects.bulk_create(self.lineas)
        return self.asiento


_DESTINOS = {}


def _destino_por_centro(destino, centro, plan):
    """Gastos de un centro de producción van al costo de producción (90), de ventas a la 95 y de administración a
    la 94, en vez del destino general de la cuenta (gastos financieros 97 se respetan). PCGE 2026: 911, 913 y 912."""
    if centro is None:
        return destino
    f = pcge.funciones(plan)
    if not destino.codigo.startswith(f['administracion'] + f['ventas']):
        return destino
    codigo = pcge.codigo(centro.DESTINO.get(centro.tipo), plan)
    if not codigo or destino.codigo.startswith(codigo[:2] if plan == pcge.PCGE2019 else codigo):
        return destino
    from erp.empresas import actual
    clave = (actual(), codigo)
    if clave not in _DESTINOS:
        from .models import CuentaContable
        _DESTINOS[clave] = CuentaContable.objects.filter(codigo=codigo).first()
    return _DESTINOS[clave] or destino


def _fin_mes(periodo):
    anio, mes = int(periodo[:4]), int(periodo[4:])
    siguiente = date(anio + (mes == 12), 1 if mes == 12 else mes + 1, 1)
    return date.fromordinal(siguiente.toordinal() - 1)


def _rango(periodo):
    return date(int(periodo[:4]), int(periodo[4:]), 1), _fin_mes(periodo)


def _repartir(total, pesos):
    """[(clave, parte)] de total proporcional a pesos {clave: peso}; el último lleva el redondeo."""
    suma = sum(pesos.values(), D0)
    claves = list(pesos)
    partes, restante = [], total
    for n, k in enumerate(claves):
        parte = restante if n == len(claves) - 1 else r2(total * pesos[k] / suma)
        restante -= parte
        partes.append((k, parte))
    return partes


def _distribucion_compra(compra):
    """{centro de costo: porcentaje} si la compra se repartió en varios centros (en la propia factura o al rendir el
    gasto)."""
    propia = {d.centro_costo: d.porcentaje for d in compra.distribucion.select_related('centro_costo')}
    if propia:
        return propia
    from finanzas.models import DistribucionLinea
    filas = DistribucionLinea.objects.filter(linea__compra=compra).select_related('centro_costo')
    return {d.centro_costo: d.porcentaje for d in filas} or None


def cuenta_caja(cuenta_fin, cta):
    from .automatico import asegurar_subcuenta
    return asegurar_subcuenta(cuenta_fin)


# ---------------------------------------------------------------- ventas
def asiento_saldo_inicial(d, cta, es_venta):
    """Documento pendiente de antes de usar el sistema: 12 (o 42) contra la apertura (5911)."""
    a = Asiento(fecha=d.fecha_emision, libro='05', origen='VENTA' if es_venta else 'COMPRA', moneda=d.moneda,
                tipo_cambio=d.tc_efectivo, glosa=f'Saldo inicial {d.get_tipo_comprobante_display()} '
                                                 f'{d.numero_completo} {d.tercero.nombre}'[:250],
                **({'venta': d} if es_venta else {'compra': d}))
    b = Borrador(a, d.moneda, d.tc_efectivo, en_periodo_cerrado=True)  # apertura: como la migración
    doc = f'{d.tipo_comprobante} {d.numero_completo}'
    tercero_cta = cta['cliente'] if es_venta else (cta['honorarios_por_pagar'] if d.tipo_comprobante == '02'
                                                   else cta['proveedor'])
    # solo lo pendiente: lo ya cobrado o pagado en el sistema anterior no se abre
    pen, me = d.total_pen - d.pagado_anterior_pen, d.total - d.pagado_anterior
    if es_venta:
        b.add(tercero_cta, debe=pen, tercero=d.tercero, documento=doc, importe_me=me)
        b.add(cta['apertura_patrimonio'], haber=pen, documento=doc, glosa='Apertura: cuentas por cobrar')
    else:
        b.add(cta['apertura_patrimonio'], debe=pen, documento=doc, glosa='Apertura: cuentas por pagar')
        b.add(tercero_cta, haber=pen, tercero=d.tercero, documento=doc, importe_me=me)
    return b.grabar()


def fecha_contable(d):
    """CON-14: fecha del asiento del comprobante dentro de su periodo de registro: la emisión si cae en él; si no (una
    factura de setiembre registrada en octubre), la fecha en que se registró o, si tampoco cae, el último día del
    periodo."""
    periodo = d.periodo or d.fecha_emision.strftime('%Y%m')
    if d.fecha_emision.strftime('%Y%m') == periodo:
        return d.fecha_emision
    creado = timezone.localtime(d.creado).date() if getattr(d, 'creado', None) else None
    if creado and creado.strftime('%Y%m') == periodo:
        return creado
    desde, hasta = _rango(periodo)
    return hasta if d.fecha_emision < desde else desde


def asiento_venta(v, cta):
    if v.historico_cancelado:  # historial del sistema anterior: ya está en su contabilidad
        return None
    if v.es_saldo_inicial:
        return asiento_saldo_inicial(v, cta, es_venta=True)
    a = Asiento(fecha=fecha_contable(v), libro='14', origen='VENTA', venta=v, moneda=v.moneda,
                tipo_cambio=v.tc_efectivo,
                glosa=f'{v.get_tipo_comprobante_display()} {v.numero_completo} {v.tercero.nombre}'[:250])
    b = Borrador(a, v.moneda, v.tc_efectivo)
    doc = f'{v.tipo_comprobante} {v.numero_completo}'
    b.add(cta['cliente'], debe=v.total_pen, tercero=v.tercero, documento=doc, importe_me=v.total)
    b.add(cta['igv'], haber=v.igv_pen, documento=doc, importe_me=v.igv)
    b.add(cta['icbper'], haber=v.icbper_pen, documento=doc, importe_me=v.icbper)
    # ingresos: cuenta de ventas de cada producto (sin producto o sin cuenta -> bienes / servicios)
    ingreso = v.base_pen + v.nograv_pen
    # el ingreso se separa por cuenta de ventas y por línea de negocio de cada producto (resultado por línea)
    centro = v.centro_costo
    linea_defecto = centro.beneficio if centro else None
    subt = defaultdict(lambda: D0)
    for i in v.items.select_related('producto__cuenta_venta', 'producto__centro_beneficio'):
        p = i.producto
        if p and p.cuenta_venta_id:
            cuenta = p.cuenta_venta
        else:
            cuenta = cta['ventas_servicios'] if p and p.tipo == 'SERVICIO' else cta['ventas_bienes']
        subt[(cuenta, (p.centro_beneficio if p and p.centro_beneficio_id else linea_defecto))] += i.subtotal
    if not sum(subt.values(), D0):
        subt = {(cta['ventas_bienes'], linea_defecto): Decimal('1')}
    total_items = sum(subt.values(), D0)
    for (cuenta, linea), parte in _repartir(ingreso, subt):
        b.add(cuenta, haber=parte, documento=doc, centro_costo=centro, centro_beneficio=linea,
              importe_me=(v.total - v.igv) * subt[(cuenta, linea)] / total_items)
    if v.ret_pen:
        b.add(cta['igv_retencion'], debe=v.ret_pen, documento=doc, glosa='Retención de IGV del cliente')
        b.add(cta['cliente'], haber=v.ret_pen, tercero=v.tercero, documento=doc, glosa='Retención de IGV del cliente')
    if v.perc_pen:
        b.add(cta['cliente'], debe=v.perc_pen, tercero=v.tercero, documento=doc, glosa='Percepción cobrada')
        b.add(cta['igv_percepcion'], haber=v.perc_pen, documento=doc, glosa='Percepción por pagar')
    if v.es_nota_credito:
        b.invertir()
    return b.grabar()


# ---------------------------------------------------------------- compras
def asiento_compra(c, cta):
    if c.historico_cancelado:
        return None
    if c.es_saldo_inicial:
        return asiento_saldo_inicial(c, cta, es_venta=False)
    a = Asiento(fecha=fecha_contable(c), libro='08', origen='COMPRA', compra=c, moneda=c.moneda,
                tipo_cambio=c.tc_efectivo,
                glosa=f'{c.get_tipo_comprobante_display()} {c.numero_completo} {c.tercero.nombre}'[:250])
    b = Borrador(a, c.moneda, c.tc_efectivo)
    doc = f'{c.tipo_comprobante} {c.numero_completo}'
    honorarios = c.tipo_comprobante == '02'
    ajuste = getattr(c, 'ajuste_pen', D0)  # redondeo del proveedor: a su propia cuenta, no al gasto
    # IGV sin crédito fiscal (compra para operaciones no gravadas o la parte no prorrateada de una común): al costo
    from .prorrata import partir_igv
    igv_credito, igv_costo = partir_igv(c)
    base = c.total_pen - c.igv_pen - ajuste + igv_costo
    clasificacion = c.clasificacion
    if honorarios and clasificacion in ('', 'GASTO'):  # SRV-15: el recibo por honorarios va a la 632 (especialistas)
        clasificacion = 'HONORARIOS'
    cuenta_gasto = c.cuenta_contable or cta.get(f'compra_{clasificacion}') or cta['compra_GASTO']
    # los productos de almacén (suministros, insumos, mercadería) van siempre a su cuenta de compra: ingresan a sus
    # existencias (20-25) y el gasto con su centro de costo nace al consumirlos (requerimiento); en lo demás manda la
    # cuenta elegida en el comprobante y, si no hay, la cuenta de compra de cada producto
    pesos = defaultdict(lambda: D0)
    for i in c.items.select_related('producto__cuenta_compra', 'cuenta_contable'):
        p = i.producto
        if i.cuenta_contable_id and not (p and p.es_inventariable):  # v1.117.42: la cuenta propia de la línea
            pesos[i.cuenta_contable] += i.subtotal
        elif p and p.cuenta_compra_id and (p.es_inventariable or not c.cuenta_contable_id):
            pesos[p.cuenta_compra] += i.subtotal
        else:
            pesos[cuenta_gasto] += i.subtotal
    if not sum(pesos.values(), D0):
        pesos = {cuenta_gasto: Decimal('1')}
    total_items = sum(pesos.values(), D0)
    centros = _distribucion_compra(c)  # factura de una rendición repartida en varios centros de costo
    igv_me_costo = c.igv * igv_costo / c.igv_pen if c.igv_pen else D0
    for cuenta, parte in _repartir(base, pesos):
        me = (c.total - c.igv + igv_me_costo) * pesos[cuenta] / total_items
        if centros:
            for centro, sub in _repartir(parte, centros):
                b.add(cuenta, debe=sub, documento=doc, centro_costo=centro, importe_me=me * centros[centro] / 100)
        else:  # AUD-04: sin centro en la factura, el de su orden de compra
            centro_factura = c.centro_costo or (c.orden_compra.centro_costo if c.orden_compra_id else None)
            b.add(cuenta, debe=parte, documento=doc, centro_costo=centro_factura, importe_me=me)
    b.add(cta['igv'], debe=igv_credito, documento=doc, importe_me=c.igv - igv_me_costo)
    if ajuste > 0:
        b.add(cta.get('redondeo_perdida') or cta['egreso_otro'], debe=ajuste, documento=doc,
              glosa='Diferencia de redondeo del proveedor', importe_me=c.ajuste_redondeo)
    elif ajuste < 0:
        b.add(cta.get('redondeo_ganancia') or cta['ingreso_otro'], haber=-ajuste, documento=doc,
              glosa='Diferencia de redondeo del proveedor', importe_me=-c.ajuste_redondeo)
    cuenta_prov = cta['honorarios_por_pagar'] if honorarios else cta['proveedor']
    if c.ret_pen:
        b.add(cta['retencion_cuarta'] if honorarios else cta['igv_retencion'], haber=c.ret_pen, documento=doc,
              glosa='Retención de renta de 4ta categoría' if honorarios else 'Retención de IGV al proveedor')
    if c.perc_pen:
        b.add(cta['igv_percepcion'], debe=c.perc_pen, documento=doc, glosa='Percepción de IGV')
    b.add(cuenta_prov, haber=c.total_pen - c.ret_pen + c.perc_pen, tercero=c.tercero, documento=doc,
          importe_me=c.total - c.retencion_monto + c.percepcion_monto)
    if c.es_nota_credito:
        b.invertir()
    b.agregar_destinos()
    return b.grabar()


# ---------------------------------------------------------------- caja y bancos
def _asiento_cambio_moneda(salida, entrada, cta, tc_func):
    """v1.117.38: transferencia entre una cuenta en soles y otra en dólares (compra o venta de dólares al banco). Es
    una conversión al T.C. pactado: la cuenta en dólares se registra por los soles que realmente se pagaron o
    recibieron, con su importe en dólares, sin diferencia de cambio. La diferencia con el T.C. de cierre la reconoce
    después el ajuste de fin de mes de las cuentas en dólares."""
    soles = salida if salida.cuenta.moneda == 'PEN' else entrada
    dolares = entrada if soles is salida else salida
    tc = (soles.monto / dolares.monto).quantize(Decimal('0.001')) if dolares.monto else tc_func(salida.fecha)
    a = Asiento(fecha=salida.fecha, libro='01', origen='TESORERIA', movimiento=salida, moneda='USD',
                tipo_cambio=tc, glosa=f'{salida.voucher} {salida.get_concepto_display()} {salida.glosa}'[:250])
    b = Borrador(a, 'USD', tc)

    def me(mov):
        return mov.monto if mov.cuenta.moneda == 'USD' else None

    doc = salida.numero_operacion
    b.add(cuenta_caja(entrada.cuenta, cta), debe=soles.monto, documento=doc, importe_me=me(entrada),
          moneda=entrada.cuenta.moneda)
    b.add(cuenta_caja(salida.cuenta, cta), haber=soles.monto, documento=doc, importe_me=me(salida),
          moneda=salida.cuenta.moneda)
    b.agregar_destinos()
    return b.grabar()


def asiento_movimiento(m, cta, tc_func):
    if m.concepto == 'TRANSFERENCIA' and m.tipo == 'INGRESO' and m.transferencia_par_id:
        return None  # se contabiliza una sola vez desde el egreso
    if m.concepto == 'TRANSFERENCIA' and m.tipo == 'EGRESO':
        par = Movimiento.objects.filter(transferencia_par=m).select_related('cuenta').first()
        if par is not None and par.cuenta.moneda != m.cuenta.moneda:
            return _asiento_cambio_moneda(m, par, cta, tc_func)
    usd = m.cuenta.moneda == 'USD'
    doc_obj = m.venta or m.compra or m.letra
    tc_dia = tc_func(m.fecha) if usd else Decimal('1')
    a = Asiento(fecha=m.fecha, libro='01', origen='TESORERIA', movimiento=m, moneda=m.cuenta.moneda,
                tipo_cambio=tc_dia, glosa=f'{m.voucher} {m.get_concepto_display()} {m.glosa}'[:250])
    b = Borrador(a, m.cuenta.moneda, tc_dia)
    caja = cuenta_caja(m.cuenta, cta)
    # el monto está en la moneda de la cuenta; en soles al T.C. del día si la cuenta es en dólares
    importe_caja = r2(m.monto * tc_dia) if usd else m.monto
    doc = f'{doc_obj.tipo_comprobante} {doc_obj.numero_completo}' if doc_obj else m.numero_operacion
    tercero = m.tercero or (doc_obj.tercero if doc_obj else None)
    if m.cuota_id and m.tipo == 'EGRESO':  # cuota de préstamo o leasing: amortización, interés, comisión e IGV
        c, leasing = m.cuota, m.cuota.prestamo.tipo == 'LEASING'
        doc = f'{c.prestamo.numero} cuota {c.numero}'
        partes = [(cta['leasing_pasivo' if leasing else 'prestamo_pasivo'], c.capital, 'Amortización'),
                  (cta['leasing_interes' if leasing else 'prestamo_interes'], c.interes, 'Intereses'),
                  (cta['mov_GASTO_BANCARIO'], c.comision, 'Comisiones y seguros'), (cta['igv'], c.igv, 'IGV')]
        resto = importe_caja
        centro = c.prestamo.centro_costo  # intereses de la obra o del proyecto que financia (NIC 23)
        for n, (cuenta, importe, glosa) in enumerate(p for p in partes if p[1]):
            en_soles = r2(importe * tc_dia)
            resto -= en_soles
            b.add(cuenta, debe=en_soles, tercero=tercero, documento=doc, glosa=glosa, importe_me=importe,
                  centro_costo=centro if glosa in ('Intereses', 'Comisiones y seguros') else None)
        if resto:  # redondeo del tipo de cambio: al interés
            b.add(partes[1][0], debe=resto, documento=doc, glosa='Redondeo')
        b.add(caja, haber=importe_caja, documento=doc, importe_me=m.monto)
        b.agregar_destinos()
        return b.grabar()
    if m.cuenta_contable_id:
        contra = m.cuenta_contable
    elif m.venta_id:
        contra = cta['cliente']
    elif m.compra_id:
        contra = cta['honorarios_por_pagar'] if m.compra.tipo_comprobante == '02' else cta['proveedor']
    elif m.letra_id:
        contra = cta['letras_cobrar'] if m.letra.tipo == 'COBRAR' else cta['letras_pagar']
    elif m.entrega_id:
        contra = m.entrega.cuenta(cta)  # entrega al responsable (egreso) o devolución del saldo (ingreso)
    elif m.concepto == 'TRANSFERENCIA':
        par = Movimiento.objects.filter(transferencia_par=m).select_related('cuenta').first()
        contra = cuenta_caja(par.cuenta, cta) if par else cta['egreso_otro']
    elif m.concepto == 'ANTICIPO':
        contra = cta['mov_ANTICIPO_INGRESO'] if m.tipo == 'INGRESO' else cta['mov_ANTICIPO_EGRESO']
    else:
        contra = cta.get(f'mov_{m.concepto}') or (cta['ingreso_otro'] if m.tipo == 'INGRESO' else cta['egreso_otro'])
    # el documento se cancela por el importe en soles con su propio tipo de cambio
    importe_doc = m.monto_doc_pen if doc_obj and not m.cuenta_contable_id else importe_caja
    tc_libros = tc_en_libros(m.venta or m.compra, m.fecha) if not m.cuenta_contable_id else None
    if tc_libros:  # FIN-04: ajustado al cierre de un mes anterior, se cancela al T.C. de ese ajuste
        importe_doc = r2(m.monto_doc * tc_libros)
    moneda_doc = getattr(doc_obj, 'moneda', None) if doc_obj and not m.cuenta_contable_id else None
    diferencia = importe_caja - importe_doc
    if m.tipo == 'INGRESO':
        b.add(caja, debe=importe_caja, documento=doc, importe_me=m.monto)
        b.add(contra, haber=importe_doc, tercero=tercero, documento=doc, centro_costo=m.centro_costo,
              importe_me=m.monto, moneda=moneda_doc)
        if diferencia > 0:
            b.add(cta['dif_cambio_ganancia'], haber=diferencia, documento=doc, glosa='Diferencia de cambio')
        elif diferencia < 0:
            b.add(cta['dif_cambio_perdida'], debe=-diferencia, documento=doc, glosa='Diferencia de cambio')
    else:
        b.add(contra, debe=importe_doc, tercero=tercero, documento=doc, centro_costo=m.centro_costo,
              importe_me=m.monto, moneda=moneda_doc)
        b.add(caja, haber=importe_caja, documento=doc, importe_me=m.monto)
        if diferencia > 0:
            b.add(cta['dif_cambio_perdida'], debe=diferencia, documento=doc, glosa='Diferencia de cambio')
        elif diferencia < 0:
            b.add(cta['dif_cambio_ganancia'], haber=-diferencia, documento=doc, glosa='Diferencia de cambio')
    b.agregar_destinos()
    return b.grabar()


def _cuenta_tercero(doc, cta):
    if doc._meta.model_name == 'venta':
        return cta['cliente']
    return cta['honorarios_por_pagar'] if doc.tipo_comprobante == '02' else cta['proveedor']


def asiento_aplicacion(ap, cta, tc_func):
    """Cancelación sin caja: anticipo (122/422), canje por letras (123/423) o rendición (141/102) contra 12 / 42.

    El documento se cancela por su importe en soles (su propio T.C.); la otra cuenta va al T.C. con que se registró
    (día del anticipo o del canje) y la diferencia es diferencia de cambio."""
    doc = ap.documento
    es_venta = ap.venta_id is not None
    moneda_contra = None
    if ap.origen == 'ANTICIPO':
        mov = ap.anticipo
        contra = mov.cuenta_contable or (cta['mov_ANTICIPO_INGRESO'] if es_venta else cta['mov_ANTICIPO_EGRESO'])
        # el anticipo se registró en la moneda de su banco (122101 MN / 122102 ME): se aplica desde esa misma cuenta
        moneda_contra = mov.cuenta.moneda
        tc_contra = tc_func(mov.fecha) if doc.moneda == 'USD' else Decimal('1')
        glosa = f'Aplicación del anticipo {mov.voucher}'
    elif ap.origen == 'CANJE':
        contra = cta['letras_cobrar'] if es_venta else cta['letras_pagar']
        tc_contra, glosa = ap.canje.tc_efectivo, f'Canje por letras {ap.canje.numero}'
    elif ap.origen == 'GARANTIA':  # fondo de garantía: el cliente lo retiene (1683) o se retiene al subcontratista (467)
        contra = cta['obras_garantia'] if es_venta else cta['subcontrato_garantia']
        tc_contra, glosa = doc.tc_efectivo, ap.glosa or 'Fondo de garantía retenido'
    else:
        contra, tc_contra = ap.entrega.cuenta(cta), doc.tc_efectivo
        glosa = f'Pagado con {ap.entrega.get_tipo_display().lower()} {ap.entrega.numero}'
    a = Asiento(fecha=ap.fecha, libro='05', origen='APLICACION', moneda=doc.moneda, tipo_cambio=doc.tc_efectivo,
                glosa=f'{glosa} - {doc} {doc.tercero.nombre}'[:250])
    b = Borrador(a, doc.moneda, doc.tc_efectivo)
    documento = f'{doc.tipo_comprobante} {doc.numero_completo}'
    importe_doc, importe_contra = ap.monto_doc_pen, r2(ap.monto_doc * tc_contra)
    tc_libros = tc_en_libros(doc, ap.fecha)
    if tc_libros:  # FIN-04: el documento ajustado al cierre de un mes anterior se cancela al T.C. de ese ajuste
        importe_doc = r2(ap.monto_doc * tc_libros)
    tercero = ap.entrega.responsable if ap.origen == 'RENDICION' else doc.tercero
    diferencia = importe_contra - importe_doc
    if es_venta:  # 122/123 al debe, 12 al haber
        b.add(contra, debe=importe_contra, tercero=tercero, documento=documento, glosa=glosa, importe_me=ap.monto_doc,
              moneda=moneda_contra)
        b.add(_cuenta_tercero(doc, cta), haber=importe_doc, tercero=doc.tercero, documento=documento, glosa=glosa,
              importe_me=ap.monto_doc)
        if diferencia > 0:
            b.add(cta['dif_cambio_ganancia'], haber=diferencia, documento=documento, glosa='Diferencia de cambio')
        elif diferencia < 0:
            b.add(cta['dif_cambio_perdida'], debe=-diferencia, documento=documento, glosa='Diferencia de cambio')
    else:  # 42 al debe, 422/423/141 al haber
        b.add(_cuenta_tercero(doc, cta), debe=importe_doc, tercero=doc.tercero, documento=documento, glosa=glosa,
              importe_me=ap.monto_doc)
        b.add(contra, haber=importe_contra, tercero=tercero, documento=documento, glosa=glosa, importe_me=ap.monto_doc,
              moneda=moneda_contra)
        if diferencia > 0:
            b.add(cta['dif_cambio_perdida'], debe=diferencia, documento=documento, glosa='Diferencia de cambio')
        elif diferencia < 0:
            b.add(cta['dif_cambio_ganancia'], haber=-diferencia, documento=documento, glosa='Diferencia de cambio')
    return b.grabar()


def asiento_rendiciones(periodo, cta, tc_func):
    """Gastos rendidos sin factura (tickets, movilidad…): gasto (con su destino) contra la entrega a rendir."""
    from finanzas.models import GastoRendicion
    desde, hasta = _rango(periodo)
    gastos = list(GastoRendicion.objects.filter(fecha__range=[desde, hasta]).select_related(
        'entrega__responsable', 'entrega__cuenta_contable', 'cuenta_contable__destino_debe',
        'cuenta_contable__destino_haber', 'centro_costo').order_by('entrega_id', 'fecha', 'id'))
    asientos = 0
    for entrega_id in dict.fromkeys(g.entrega_id for g in gastos):
        lista = [g for g in gastos if g.entrega_id == entrega_id]
        e = lista[0].entrega
        tc = tc_func(hasta) if e.moneda == 'USD' else Decimal('1')
        a = Asiento(fecha=max(g.fecha for g in lista), libro='05', origen='APLICACION', moneda=e.moneda,
                    tipo_cambio=tc, glosa=f'Rendición {e.numero} {e.responsable.nombre} {periodo}'[:250])
        b = Borrador(a, e.moneda, tc)
        total = D0
        for g in lista:
            importe = r2(g.monto * tc)
            total += importe
            doc = f'{g.tipo_documento} {g.numero_documento}'.strip()
            b.add(g.cuenta_contable, debe=importe, documento=doc, centro_costo=g.centro_costo or e.centro_costo,
                  glosa=g.descripcion, importe_me=g.monto)
        b.add(e.cuenta(cta), haber=total, tercero=e.responsable, documento=e.numero, glosa=f'Rendición {e.numero}',
              importe_me=sum(g.monto for g in lista))
        b.agregar_destinos()
        if b.grabar():
            asientos += 1
    return asientos


def asiento_cambio_cierre(periodo, cta, tc_obj):
    """Ajusta las cuentas en dólares al tipo de cambio de cierre que indica cada cuenta contable (compra por
    defecto, por ser activos)."""
    if tc_obj is None:
        return None
    desde, hasta = _rango(periodo)
    a = Asiento(fecha=hasta, libro='05', origen='CAMBIO',
                glosa=f'Diferencia de cambio al cierre {periodo} (T.C. compra {tc_obj.compra}, venta {tc_obj.venta})')
    b = Borrador(a)
    for c in Cuenta.objects.filter(moneda='USD'):
        sub = cuenta_caja(c, cta)
        tc = tc_obj.venta if sub.tipo_cambio == 'VENTA' else tc_obj.compra
        objetivo = r2(c.saldo_al(hasta) * tc)
        agg = AsientoLinea.objects.filter(cuenta=sub, asiento__fecha__lte=hasta).aggregate(d=Sum('debe'), h=Sum('haber'))
        libro = r2((agg['d'] or D0) - (agg['h'] or D0))
        dif = objetivo - libro
        if dif > 0:
            b.add(sub, debe=dif, glosa=f'Ajuste T.C. {c}')
            b.add(cta['dif_cambio_ganancia'], haber=dif, glosa=f'Ajuste T.C. {c}')
        elif dif < 0:
            b.add(cta['dif_cambio_perdida'], debe=-dif, glosa=f'Ajuste T.C. {c}')
            b.add(sub, haber=-dif, glosa=f'Ajuste T.C. {c}')
    # FIN-04: las cuentas por cobrar (12, T.C. compra) y por pagar (42, T.C. venta) en dólares, por documento (NIC 21
    # párr. 23, LIR art. 61): el saldo pendiente al cierre se lleva al T.C. del cierre contra 776 / 676
    for modelo, es_venta in ((Venta, True), (Compra, False)):
        tc = tc_obj.compra if es_venta else tc_obj.venta
        for doc in (modelo.objects.filter(moneda='USD', estado='REGISTRADO', periodo__lte=periodo,
                                          fecha_emision__lte=hasta).exclude(tipo_comprobante__in=('07', '08'))
                    .select_related('tercero').order_by('fecha_emision', 'id')):
            if doc.historico_cancelado:
                continue
            general = _cuenta_tercero(doc, cta)
            lineas = _lineas_documento(doc, general).filter(asiento__fecha__lte=hasta)
            agg = lineas.aggregate(d=Sum('debe'), h=Sum('haber'))
            libro = r2((agg['d'] or D0) - (agg['h'] or D0))
            primera = lineas.select_related('cuenta').first()
            if primera is None:
                continue  # el documento aún no tiene asiento
            saldo = _saldo_me_al(doc, hasta)
            dif = r2(saldo * tc) * (1 if es_venta else -1) - libro
            texto = _doc_texto(doc)
            glosa = f'Ajuste T.C. {texto} ({"compra" if es_venta else "venta"} {tc})'
            if dif > 0:
                b.add(primera.cuenta, debe=dif, tercero=doc.tercero, documento=texto, glosa=glosa, moneda='USD')
                b.add(cta['dif_cambio_ganancia'], haber=dif, documento=texto, glosa=glosa)
            elif dif < 0:
                b.add(cta['dif_cambio_perdida'], debe=-dif, documento=texto, glosa=glosa)
                b.add(primera.cuenta, haber=-dif, tercero=doc.tercero, documento=texto, glosa=glosa, moneda='USD')
    b.agregar_destinos()
    return b.grabar()


def _doc_texto(doc):
    return f'{doc.tipo_comprobante} {doc.numero_completo}'


def _lineas_documento(doc, general):
    """Líneas de la cuenta del cliente o proveedor (y sus subcuentas) de un comprobante y de sus notas."""
    textos = [_doc_texto(doc)] + [_doc_texto(n) for n in doc.notas.filter(estado='REGISTRADO')]
    return AsientoLinea.objects.filter(tercero=doc.tercero, documento__in=textos,
                                       cuenta__codigo__startswith=general.codigo)


def _saldo_me_al(doc, fecha):
    """Lo que falta cobrar o pagar del comprobante en su moneda a una fecha (como ComprobanteBase.saldo)."""
    notas = doc.notas.filter(estado='REGISTRADO', fecha_emision__lte=fecha)
    nc = notas.filter(tipo_comprobante='07').aggregate(s=Sum('total'))['s'] or D0
    nd = notas.filter(tipo_comprobante='08').aggregate(s=Sum('total'))['s'] or D0
    pagado = ((doc.movimientos.filter(fecha__lte=fecha).aggregate(s=Sum('monto_doc'))['s'] or D0)
              + (doc.aplicaciones.filter(fecha__lte=fecha).aggregate(s=Sum('monto_doc'))['s'] or D0))
    return doc.total - nc + nd - doc.retencion_monto + doc.percepcion_monto - pagado - doc.pagado_anterior


def tc_en_libros(doc, fecha):
    """FIN-04: T.C. al que está en libros un comprobante en dólares antes de `fecha` (el del último ajuste de cierre
    que lo tocó), para que el cobro o pago posterior parta del saldo ajustado; None si no se ajustó."""
    if doc is None or doc.moneda != 'USD' or doc._meta.model_name not in ('venta', 'compra'):
        return None
    linea = (AsientoLinea.objects.filter(asiento__origen='CAMBIO', asiento__fecha__lt=fecha, tercero=doc.tercero,
                                         documento=_doc_texto(doc)).select_related('asiento')
             .order_by('-asiento__fecha').first())
    if linea is None:
        return None
    from core.tipo_cambio import obtener
    tc = obtener(linea.asiento.fecha, consultar=False)
    if tc is None:
        return None
    return tc.compra if doc._meta.model_name == 'venta' else tc.venta


# ---------------------------------------------------------------- inventario
def asiento_inventario(periodo, cta):
    """Movimientos del kardex del mes y ajuste final para que cada cuenta de existencias (20, 21, 23, 24, 25)
    iguale la valorización de los productos que la usan.

    Cada producto aporta su juego de cuentas: existencias, costo de ventas y "por recibir" (destino de su
    cuenta de compra, ej. 6011 -> 2811, 6021 -> 2841).
    """
    from core.inventario import valor_inventario
    from core.models import Producto
    from inventario.models import TipoOperacion
    desde, hasta = _rango(periodo)
    tipos = {t.codigo: t for t in TipoOperacion.objects.select_related('cuenta_contable')}
    # las de 6 dígitos del plan cargado: el ajuste final compara el saldo de la misma cuenta en que se registra
    merc_def = pcge.al_detalle(cta['mercaderias'])
    productos = {p.pk: p for p in Producto.objects.select_related(
        'cuenta_existencias', 'cuenta_costo', 'cuenta_compra__destino_debe', 'centro_beneficio')}

    def existencias(p):
        return pcge.al_detalle(p.cuenta_existencias) if p and p.cuenta_existencias_id else merc_def

    def por_recibir(p):
        c = p.cuenta_compra if p and p.cuenta_compra_id else None
        return c.destino_debe if c and c.destino_debe_id and c.destino_debe.codigo.startswith('28') \
            else cta['mercaderia_por_recibir']

    def costo(p):
        return p.cuenta_costo if p and p.cuenta_costo_id else cta['costo_ventas']

    from .models import CuentaContable
    por_codigo = {c.codigo: c for c in CuentaContable.objects.filter(codigo__regex=r'^(61|71)')}
    # manufactura (PCGE): el insumo consumido va a la variación de existencias (61) y el producto obtenido a la
    # variación de la producción almacenada (71), según la cuenta de existencias de cada producto
    VARIACION = {'24': '6121', '25': '6132', '26': '6141', '20': '6111', '23': '7131', '21': '7111'}
    PRODUCCION = {'23': '7131', '21': '7111'}

    from core.models import CuentasTipoProducto
    por_clase = {f.clase: f for f in CuentasTipoProducto.objects.select_related(
        'cuenta_variacion', 'cuenta_produccion', 'cuenta_diferencia_precio')}

    def contra_manufactura(ex, entrada, p=None):
        # primero la cuenta configurada para el tipo de producto (Contabilidad › Cuentas por tipo de producto)
        fila = por_clase.get(p.clase) if p is not None else None
        propia = (fila.cuenta_produccion if entrada else fila.cuenta_variacion) if fila else None
        if propia is not None:
            return propia
        codigo = (PRODUCCION.get(ex.codigo[:2], '7111') if entrada else VARIACION.get(ex.codigo[:2], '6111'))
        return por_codigo.get(codigo)

    grupos = defaultdict(lambda: D0)   # (existencias, contrapartida, glosa, línea) -> variación del inventario
    sin_contra = defaultdict(lambda: D0)  # traslados: solo cambian de almacén o de cuenta de existencias
    for k in Kardex.objects.filter(fecha__range=[desde, hasta]):
        p = productos.get(k.producto_id)
        ex = existencias(p)
        linea = p.centro_beneficio if p and p.centro_beneficio_id else None  # inventario y costo por línea
        valor = r2(k.cantidad * k.costo_unitario) * (1 if k.tipo == 'ENTRADA' else -1)
        if k.origen == 'OPERACION':
            tipo = tipos.get(k.concepto)
            if tipo and tipo.clase == 'MANUFACTURA' and contra_manufactura(ex, k.tipo == 'ENTRADA', p):
                contra = contra_manufactura(ex, k.tipo == 'ENTRADA', p)
                glosa = 'Producción almacenada' if k.tipo == 'ENTRADA' else 'Consumo de insumos en producción'
                grupos[(ex, contra, glosa, linea)] += valor
                continue
            # MAN-15: salida a una orden de producción (y la devolución de su sobrante) = consumo en producción (61);
            # MAN-18: lo descontado al declarar también, y el lote declarado = producción almacenada (71)
            if k.concepto in ('SAL_OP', 'DEV_OP', 'CONS_OP') and contra_manufactura(ex, False, p):
                grupos[(ex, contra_manufactura(ex, False, p), 'Consumo de insumos en producción', linea)] += valor
                continue
            if k.concepto == 'ENT_OP' and contra_manufactura(ex, True, p):
                grupos[(ex, contra_manufactura(ex, True, p), 'Producción almacenada', linea)] += valor
                continue
            if k.cuenta_contra_id:  # consumo con su propia cuenta de gasto y centro de costo (requerimientos)
                grupos[(ex, k.cuenta_contra, f'Consumo: {k.cuenta_contra.nombre[:50]}', linea, k.centro_costo)] += valor
                continue
            if not (tipo and tipo.cuenta_contable_id):
                sin_contra[ex] += valor
                continue
            contra = tipo.cuenta_contable
            # las cuentas generales del tipo se reemplazan por las del producto
            if contra.pk == cta['mercaderia_por_recibir'].pk:
                contra = por_recibir(p)
            elif contra.pk == cta['costo_ventas'].pk:
                contra = costo(p)
            # la glosa con la cuenta que realmente se usa (suministros 285, no «mercaderías» del tipo)
            grupos[(ex, contra, f'{tipo.nombre[:40]} ({contra.codigo} {contra.nombre[:40]})', linea,
                    k.centro_costo)] += valor
        elif k.origen == 'COMPRA':
            grupos[(ex, por_recibir(p), 'Ingreso al almacén de compras', linea)] += valor
        elif k.origen in ('VENTA', 'GUIA'):
            grupos[(ex, costo(p), 'Costo de ventas y despachos', linea)] += valor
        elif k.origen == 'AJUSTE' and k.concepto == 'INICIAL':
            grupos[(ex, cta['inventario_inicial'], 'Inventario inicial', linea)] += valor
        elif k.origen == 'AJUSTE' and k.concepto in ('MERMA', 'CONSUMO'):
            grupos[(ex, cta['inventario_merma'], 'Mermas, faltantes y consumo', linea)] += valor
        elif valor > 0:  # sobrantes y movimientos sin origen
            grupos[(ex, cta['inventario_sobrante'], 'Sobrantes de inventario', linea)] += valor
        else:
            grupos[(ex, cta['inventario_merma'], 'Mermas, faltantes y consumo', linea)] += valor
    a = Asiento(fecha=hasta, libro='05', origen='INVENTARIO', glosa=f'Inventario y costo de ventas {periodo} (kardex)')
    b = Borrador(a)
    for clave, valor in sorted(grupos.items(), key=lambda x: (x[0][0].codigo, x[0][1].codigo)):
        ex, contra, glosa, linea = clave[:4]
        centro = clave[4] if len(clave) > 4 else None
        if valor:
            b.neto(ex, contra, valor, glosa=glosa, centro_beneficio=linea or (centro.beneficio if centro else None),
                   centro_costo=centro)
    # diferencia de precio factura vs recepción: liquida la 28 contra el inventario (lo que sigue en stock) y el
    # costo de ventas (lo ya vendido o consumido)
    from compras.models import AjustePrecioCompra
    vinculados = CuentaContable.objects.filter(codigo=pcge.codigo('6091')).select_related('destino_debe').first()
    for aj in AjustePrecioCompra.objects.filter(fecha__range=[desde, hasta]).select_related('compra', 'importacion'):
        p = productos.get(aj.producto_id)
        doc = f'{aj.compra.tipo_comprobante} {aj.compra.numero_completo}'
        # gastos de importación: salen de la cuenta por recibir a la que los llevó el destino de la 6091
        contra = (vinculados.destino_debe if aj.importacion_id and vinculados and vinculados.destino_debe_id
                  else por_recibir(p))
        glosa = f'Gastos de {aj.importacion}' if aj.importacion_id else 'Diferencia de precio de compra'
        fila = por_clase.get(p.clase) if p is not None and not aj.importacion_id else None
        if fila is not None and fila.cuenta_diferencia_precio_id:  # el tipo de producto tiene su propia cuenta
            b.neto(fila.cuenta_diferencia_precio, contra, (aj.a_inventario or D0) + (aj.a_costo or D0),
                   documento=doc, glosa=glosa)
            continue
        if aj.a_inventario:
            b.neto(existencias(p), contra, aj.a_inventario, documento=doc, glosa=glosa)
        if aj.a_costo:
            b.neto(costo(p), contra, aj.a_costo, documento=doc, glosa=f'{glosa} (mercadería ya vendida)')
    # liquidación del costo real (NIC 2): gasto real de planta que corresponde al producto, contra la variación de la
    # producción almacenada (71): lo que sigue en stock al inventario y lo vendido al costo de ventas, por línea
    from produccion.models import LiquidacionProducto
    for lp in LiquidacionProducto.objects.filter(fecha__range=[desde, hasta]).select_related('liquidacion'):
        p = productos.get(lp.producto_id)
        ex = existencias(p)
        contra = contra_manufactura(ex, True, p) or por_codigo.get('7111')
        linea = p.centro_beneficio if p and p.centro_beneficio_id else None
        glosa = f'Liquidación de costo real {lp.liquidacion.periodo[4:]}/{lp.liquidacion.periodo[:4]}'
        if contra and lp.a_inventario:
            b.neto(ex, contra, lp.a_inventario, glosa=glosa, centro_beneficio=linea)
        if contra and lp.a_costo:
            b.neto(costo(p), contra, lp.a_costo, glosa=f'{glosa} (ya vendido)', centro_beneficio=linea)
    # MAN-18: liquidación de la orden con declaraciones (costo real − estándar declarado): lo que sigue en stock al
    # inventario y lo vendido al costo de ventas, contra la producción almacenada (71); la merma anormal queda en el
    # gasto (no se capitaliza)
    from produccion.models import OrdenProduccion
    for o in OrdenProduccion.objects.filter(liquidada_en__isnull=False, fecha_fin__range=[desde, hasta]):
        p = productos.get(o.producto_id)
        ex = existencias(p)
        contra = contra_manufactura(ex, True, p) or por_codigo.get('7111')
        linea = p.centro_beneficio if p and p.centro_beneficio_id else None
        if contra and o.variacion_inventario:
            b.neto(ex, contra, o.variacion_inventario, documento=o.numero, glosa=f'Liquidación de {o.numero}',
                   centro_beneficio=linea)
        if contra and o.variacion_costo_ventas:
            b.neto(costo(p), contra, o.variacion_costo_ventas, documento=o.numero,
                   glosa=f'Liquidación de {o.numero} (ya vendido)', centro_beneficio=linea)
    # traslados entre cuentas de existencias (ej. manufactura: 2411 -> 2111); el redondeo va al ajuste final
    for ex, valor in sorted(sin_contra.items(), key=lambda x: x[0].codigo):
        b.add(ex, debe=valor, glosa='Traslados y manufactura')
    neto = sum((l.debe - l.haber for l in b.lineas), D0)
    if neto:
        b.add(cta['inventario_sobrante'] if neto > 0 else cta['inventario_merma'], debe=-neto,
              glosa='Redondeo de traslados y manufactura')
    # ajuste por valuación: cada cuenta de existencias debe quedar igual al inventario valorizado del kardex
    objetivo = defaultdict(lambda: D0)
    for fila in valor_inventario(hasta)[0]:
        objetivo[existencias(productos.get(fila['p'].pk))] += fila['valor']
    cuentas_ex = set(objetivo) | {merc_def} | {clave[0] for clave in grupos} | set(sin_contra)
    for ex in sorted(cuentas_ex, key=lambda c: c.codigo):
        # sin los productos en proceso de fin de mes (MAN-18): se revierten al mes siguiente y no son del kardex
        agg = (AsientoLinea.objects.filter(cuenta=ex, asiento__fecha__lte=hasta).exclude(asiento__origen='PROCESO')
               .aggregate(d=Sum('debe'), h=Sum('haber')))
        libro = (agg['d'] or D0) - (agg['h'] or D0) + sum(l.debe - l.haber for l in b.lineas if l.cuenta_id == ex.pk)
        dif = r2(objetivo[ex] - libro)
        if dif > 0:
            b.neto(ex, cta['inventario_sobrante'], dif, glosa='Ajuste por valuación (costo promedio)')
        elif dif < 0:
            b.neto(ex, cta['inventario_merma'], dif, glosa='Ajuste por valuación (costo promedio)')
    b.agregar_destinos()
    return b.grabar()


# ---------------------------------------------------------------- productos en proceso (MAN-18)
def asiento_proceso(periodo, cta):
    """Lo cargado a las órdenes abiertas y aún no declarado queda al cierre como productos en proceso (23) contra la
    variación de la producción almacenada (71); el primer día del mes siguiente se revierte (la orden lo declara o
    lo liquida después). Devuelve los asientos grabados."""
    from datetime import timedelta

    from produccion.parciales import en_proceso
    from .models import CuentaContable
    desde, hasta = _rango(periodo)
    proceso = (CuentaContable.objects.filter(codigo=pcge.codigo('2311'), imputable=True).first()
               or CuentaContable.objects.filter(codigo__startswith='231', imputable=True).order_by('codigo').first())
    variacion = (CuentaContable.objects.filter(codigo=pcge.codigo('7131'), imputable=True).first()
                 or CuentaContable.objects.filter(codigo__startswith='713', imputable=True).order_by('codigo').first())
    if proceso is None or variacion is None:
        return []
    grabados = []
    for fecha, filas, revertir in ((desde, en_proceso(desde - timedelta(days=1)), True), (hasta, en_proceso(hasta), False)):
        if not filas:
            continue
        glosa = (f'Reversión de productos en proceso al {desde - timedelta(days=1):%d/%m/%Y}' if revertir
                 else f'Productos en proceso al {hasta:%d/%m/%Y} (órdenes abiertas)')
        b = Borrador(Asiento(fecha=fecha, libro='05', origen='PROCESO', glosa=glosa))
        for orden, _, _, valor in filas:
            importe = -valor if revertir else valor
            b.neto(proceso, variacion, importe, documento=orden.numero, glosa=f'{orden.numero} {orden.producto.nombre}'[:100])
        b.agregar_destinos()
        asiento = b.grabar()
        if asiento:
            grabados.append(asiento)
    return grabados


# ---------------------------------------------------------------- activos fijos
def asiento_activos(periodo, cta):
    """Depreciación del mes (68 / 39 por centro de costo), reclasificación de activos comprados con otra cuenta
    y bajas (39 + costo neto 655 contra la cuenta del activo). El alta la registra la compra o la apertura."""
    from activos.models import ActivoFijo, Depreciacion
    desde, hasta = _rango(periodo)
    a = Asiento(fecha=hasta, libro='05', origen='ACTIVOS', glosa=f'Activos fijos {periodo}: depreciación y bajas')
    b = Borrador(a)
    for af in (ActivoFijo.objects.exclude(estado='ANULADO').filter(fecha_alta__range=[desde, hasta])
               .exclude(cuenta_origen=None).select_related('categoria__cuenta_activo', 'cuenta_origen')):
        if af.cuenta_origen_id != af.categoria.cuenta_activo_id:
            b.add(af.categoria.cuenta_activo, debe=af.valor, documento=af.codigo, glosa=f'Reclasificación {af}')
            b.add(af.cuenta_origen, haber=af.valor, documento=af.codigo, glosa=f'Reclasificación {af}')
    grupos = defaultdict(lambda: D0)
    for d in Depreciacion.objects.filter(periodo=periodo).select_related(
            'activo__categoria__cuenta_gasto', 'activo__categoria__cuenta_depreciacion', 'activo__centro_costo'):
        cat = d.activo.categoria
        if cat.cuenta_gasto_id and cat.cuenta_depreciacion_id:
            grupos[(cat.cuenta_gasto, cat.cuenta_depreciacion, d.activo.centro_costo)] += d.cuota
    for (gasto, acumulada, centro), valor in sorted(grupos.items(), key=lambda x: (x[0][0].codigo, x[0][1].codigo)):
        b.add(gasto, debe=valor, centro_costo=centro, glosa='Depreciación del mes')
        b.add(acumulada, haber=valor, glosa='Depreciación del mes')
    for af in (ActivoFijo.objects.filter(estado='BAJA', fecha_baja__range=[desde, hasta])
               .select_related('categoria__cuenta_activo', 'categoria__cuenta_depreciacion')
               .prefetch_related('depreciaciones')):
        dep = af.depreciacion_registrada if af.categoria.cuenta_depreciacion_id else D0
        glosa = f'Baja {af} ({af.get_motivo_baja_display()})'
        if dep:
            b.add(af.categoria.cuenta_depreciacion, debe=dep, documento=af.codigo, glosa=glosa)
        b.add(cta['baja_activo'], debe=af.valor - dep, documento=af.codigo, centro_costo=af.centro_costo, glosa=glosa)
        b.add(af.categoria.cuenta_activo, haber=af.valor, documento=af.codigo, glosa=glosa)
    b.agregar_destinos()
    return b.grabar()


# ---------------------------------------------------------------- préstamos y provisiones
def asiento_prestamos(periodo, cta, tc_func):
    """Leasing firmado en el mes: el bien (32) contra la deuda por arrendamiento financiero (4521)."""
    from finanzas.models import Prestamo
    desde, hasta = _rango(periodo)
    a = Asiento(fecha=hasta, libro='05', origen='PRESTAMO', glosa=f'Leasing {periodo}: bienes recibidos')
    b = Borrador(a)
    for p in (Prestamo.objects.filter(tipo='LEASING', fecha_desembolso__range=[desde, hasta])
              .exclude(estado='ANULADO').select_related('entidad', 'cuenta_activo')):
        importe = r2(p.monto * (tc_func(p.fecha_desembolso) if p.moneda == 'USD' else 1))
        b.add(p.cuenta_activo or cta['leasing_activo'], debe=importe, documento=p.numero, glosa=f'{p}: {p.descripcion}')
        b.add(cta['leasing_pasivo'], haber=importe, tercero=p.entidad, documento=p.numero, glosa=str(p))
    return b.grabar()


def asiento_provisiones(periodo, cta):
    """Provisión mensual de gratificaciones (con su bonificación extraordinaria), CTS y vacaciones. Cuando en el
    mes se paga el beneficio en planilla, se revierte lo provisionado hasta lo pagado: el gasto del año queda igual
    a lo devengado."""
    from planillas.provisiones import provisiones_del_mes
    if not PeriodoContable.objects.filter(periodo=periodo, provisiones=True).exists():
        return None
    desde, hasta = _rango(periodo)
    a = Asiento(fecha=hasta, libro='05', origen='PROVISION', glosa=f'Provisión de beneficios sociales {periodo}')
    b = Borrador(a)
    datos = provisiones_del_mes(periodo)
    for clave, (gasto_cta, pasivo_cta) in {'gratificacion': ('prov_gratificacion', 'prov_gratificacion_pasivo'),
                                           'cts': ('prov_cts', 'prov_cts_pasivo'),
                                           'vacaciones': ('prov_vacaciones', 'prov_vacaciones_pasivo')}.items():
        gasto, pasivo = cta[gasto_cta], cta[pasivo_cta]
        total = D0
        for centro, monto in datos['por_centro'][clave].items():
            b.add(gasto, debe=monto, centro_costo=centro, glosa=f'Provisión {clave}')
            total += monto
        b.add(pasivo, haber=total, glosa=f'Provisión {clave}')
        # lo pagado este mes en planillas con la cuenta de gasto del beneficio consume lo provisionado antes
        provisionado = AsientoLinea.objects.filter(
            asiento__origen='PROVISION', cuenta=pasivo, asiento__fecha__lt=desde).aggregate(
            d=Sum('debe'), h=Sum('haber'))
        saldo = (provisionado['h'] or D0) - (provisionado['d'] or D0)
        revertir = min(saldo, datos['pagado'].get(gasto.pk, D0))
        if revertir > 0:
            b.add(pasivo, debe=revertir, glosa=f'Aplicación de la provisión de {clave} pagada')
            b.add(gasto, haber=revertir, glosa=f'Aplicación de la provisión de {clave} pagada')
    b.agregar_destinos()
    return b.grabar()


def asiento_vnr(periodo):
    """Desvalorización de existencias (NIC 2, valor neto realizable): el ajuste de cada prueba registrada en el
    periodo. Provisión: 695 gasto / 29 desvalorización; reversión al revés (reduce el gasto, NIC 2 párr. 34)."""
    from produccion.models import PruebaVNR

    from .models import CuentaContable
    plan = pcge.plan()
    DESVALORIZACION = {ex: (pcge.codigo(prov, plan), pcge.codigo(gasto, plan))
                       for ex, (prov, gasto) in pcge.DESVALORIZACION.items()}
    desde, hasta = _rango(periodo)
    cuentas = {c.codigo: c for c in CuentaContable.objects.filter(codigo__regex=r'^(29|695)')}
    hechos = []
    for prueba in PruebaVNR.objects.filter(fecha__range=[desde, hasta]).order_by('fecha', 'id'):
        a = Asiento(fecha=prueba.fecha, libro='05', origen='VNR', norma=prueba.norma,
                    glosa=f'Desvalorización de existencias al {prueba.fecha:%d/%m/%Y} (valor neto realizable)')
        b = Borrador(a)
        grupos = defaultdict(lambda: D0)
        for l in prueba.lineas.exclude(ajuste=0).select_related('producto__cuenta_existencias',
                                                                 'producto__centro_beneficio'):
            p = l.producto
            ex = p.cuenta_existencias.codigo if p.cuenta_existencias_id else '20'
            provision, gasto = DESVALORIZACION.get(ex[:2], DESVALORIZACION['20'])
            grupos[(provision, gasto, p.centro_beneficio)] += l.ajuste
        for (provision, gasto, linea), ajuste in grupos.items():
            if provision not in cuentas or gasto not in cuentas:
                raise ErrorContable(f'Faltan las cuentas {provision} y {gasto} para la desvalorización de existencias.')
            b.neto(cuentas[gasto], cuentas[provision], ajuste, glosa=a.glosa[:200], centro_beneficio=linea)
        if b.grabar():
            hechos.append(a)
    return hechos


# ---------------------------------------------------------------- proceso del periodo
def periodo_migrado(periodo):
    """¿El periodo termina antes o en la fecha de corte? Sus libros son los del sistema anterior."""
    from core.models import Empresa
    corte = Empresa.actual().fecha_corte_contable
    return bool(corte and _fin_mes(periodo) <= corte)


def centralizar_periodo(periodo):
    from .automatico import periodo_valido
    if not periodo_valido(periodo):
        raise ErrorContable(f'Periodo inválido «{periodo}»: debe ser AAAAMM con mes 01 a 12.')
    if PeriodoContable.esta_cerrado(periodo):
        raise ErrorContable(f'El periodo {periodo} está cerrado.')
    if periodo_migrado(periodo):
        # hasta la fecha de corte los libros son los importados: el ERP no genera asientos (no se duplica)
        with transaction.atomic():
            Asiento.objects.filter(periodo=periodo).exclude(origen__in=ORIGENES_FIJOS).delete()
            PeriodoContable.objects.update_or_create(
                periodo=periodo, defaults={'fecha_centralizacion': timezone.now(), 'pendiente': False})
        return {'compras': 0, 'ventas': 0, 'tesoreria': 0, 'costo': 0, 'errores': [], 'migrado': True}
    cta = CuentaDefecto.mapa()
    _DESTINOS.clear()
    pcge.limpiar_detalle()  # el plan de cuentas al día (subcuentas de 6 dígitos)
    from .prorrata import limpiar
    limpiar()  # coeficiente de la prorrata con las ventas al día
    from core.tipo_cambio import obtener, venta_del_dia
    cache_tc = {}

    def tc_func(fecha):
        if fecha not in cache_tc:
            cache_tc[fecha] = venta_del_dia(fecha)
        return cache_tc[fecha]

    desde, hasta = _rango(periodo)
    resumen = {'compras': 0, 'ventas': 0, 'tesoreria': 0, 'costo': 0, 'errores': []}
    cerrados = set(PeriodoContable.objects.filter(cerrado=True).values_list('periodo', flat=True))

    def otro_periodo(campo, doc):
        """CON-15: el asiento del documento que quedó en otro periodo se reemplaza (nunca se duplica); si ese periodo
        está cerrado no se toca y el documento no se vuelve a contabilizar."""
        if doc.es_saldo_inicial:  # la apertura va en la fecha del documento (como en la migración)
            return
        viejos = Asiento.objects.filter(**{campo: doc}, origen=campo.upper()).exclude(periodo=periodo)
        cerrado = viejos.filter(periodo__in=cerrados).first()
        if cerrado:
            raise ErrorContable(f'{doc}: ya tiene el asiento {cerrado.numero} en el periodo cerrado '
                                f'{cerrado.periodo[4:]}/{cerrado.periodo[:4]}; corríjalo con una nota o un extorno.')
        viejos.delete()

    with transaction.atomic():
        Asiento.objects.filter(periodo=periodo).exclude(origen__in=ORIGENES_FIJOS).delete()
        for c in (Compra.objects.filter(periodo=periodo, estado='REGISTRADO')
                  .select_related('tercero', 'cuenta_contable', 'centro_costo').order_by('fecha_emision', 'id')):
            try:
                otro_periodo('compra', c)
                if asiento_compra(c, cta):
                    resumen['compras'] += 1
            except ErrorContable as exc:
                resumen['errores'].append(str(exc))
        for v in (Venta.objects.filter(periodo=periodo, estado='REGISTRADO').select_related('tercero')
                  .order_by('fecha_emision', 'id')):
            try:
                otro_periodo('venta', v)
                if asiento_venta(v, cta):
                    resumen['ventas'] += 1
            except ErrorContable as exc:
                resumen['errores'].append(str(exc))
        for m in (Movimiento.objects.filter(fecha__range=[desde, hasta])
                  .select_related('cuenta', 'venta', 'compra', 'letra', 'entrega', 'tercero', 'cuenta_contable',
                                  'centro_costo', 'cuota__prestamo')
                  .order_by('fecha', 'id')):
            try:
                if asiento_movimiento(m, cta, tc_func):
                    resumen['tesoreria'] += 1
            except ErrorContable as exc:
                resumen['errores'].append(str(exc))
        from finanzas.models import Aplicacion
        for ap in (Aplicacion.objects.filter(fecha__range=[desde, hasta])
                   .select_related('venta__tercero', 'compra__tercero', 'anticipo__cuenta_contable', 'canje',
                                   'entrega__responsable').order_by('fecha', 'id')):
            try:
                if asiento_aplicacion(ap, cta, tc_func):
                    resumen['tesoreria'] += 1
            except ErrorContable as exc:
                resumen['errores'].append(str(exc))
        try:
            resumen['tesoreria'] += asiento_rendiciones(periodo, cta, tc_func)
        except ErrorContable as exc:
            resumen['errores'].append(str(exc))
        try:
            if asiento_inventario(periodo, cta):
                resumen['costo'] = 1
            asiento_proceso(periodo, cta)
            asiento_activos(periodo, cta)
            from planillas.servicios import asiento_planillas
            asiento_planillas(periodo, cta)
            from obras.construccion_civil import asiento_planillas_civil
            asiento_planillas_civil(periodo, cta)  # antes de activar los costos inmobiliarios del mes
            asiento_provisiones(periodo, cta)
            asiento_vnr(periodo)
            asiento_prestamos(periodo, cta, tc_func)
            # FIN-04: también sin bancos en dólares, por las cuentas por cobrar y por pagar en dólares
            asiento_cambio_cierre(periodo, cta, obtener(hasta) if Cuenta.objects.filter(moneda='USD').exists() or
                                  Venta.objects.filter(moneda='USD').exists() or
                                  Compra.objects.filter(moneda='USD').exists() else None)
            from obras.inmobiliario import asiento_inmobiliario
            asiento_inmobiliario(periodo, cta)  # costos activados y unidades entregadas (usa los gastos del mes)
            from .reparto import regenerar
            regenerar(periodo)  # el reparto de gastos ejecutado, con los gastos al día (al final: los usa todos)
        except ErrorContable as exc:
            resumen['errores'].append(str(exc))
        PeriodoContable.objects.update_or_create(
            periodo=periodo, defaults={'fecha_centralizacion': timezone.now(), 'pendiente': False})
    return resumen
