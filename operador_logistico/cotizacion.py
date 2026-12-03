"""v1.117.21: la solicitud de recojo que entra por correo o WhatsApp deja en el CRM su oportunidad ganada y, ligada a
ella, una cotización en borrador (estado Pendiente) con una línea por guía del cliente: número, destino, bultos y peso.
El precio queda en 0 para que comercial lo complete; nunca se inventa una tarifa.

Mientras la cotización siga en borrador (Pendiente y sin enviar a aprobación), las guías que se cargan después (otro
XML, un QR escaneado en el recojo) agregan su línea, y la de una guía que se completa actualiza su descripción."""
from decimal import Decimal

PREFIJO = 'Guía '
GENERICA = 'Recojo y transporte de carga'


def _modelos():
    try:
        from ventas.models import Cotizacion, CotizacionItem
    except ImportError:  # sin el módulo de ventas no hay cotización
        return None, None
    return Cotizacion, CotizacionItem


def descripcion(guia):
    partes = [f'{PREFIJO}{guia.numero_completo}']
    if guia.destino:
        partes.append(f'destino {guia.destino}')
    if guia.destinatario_nombre:
        partes.append(guia.destinatario_nombre)
    if guia.bultos:
        partes.append(f'{guia.bultos} bulto{"s" if guia.bultos != 1 else ""}')
    if guia.peso:
        unidad = 'kg' if guia.unidad_peso in ('KGM', '') else guia.unidad_peso.lower()
        partes.append(f'{guia.peso.normalize():f} {unidad}')
    if not guia.datos_completos:
        partes.append('datos pendientes')
    return f'Servicio de transporte de carga · {" · ".join(partes)}'[:250]


def cotizacion_de(sol):
    """La cotización en borrador de la solicitud (la de su oportunidad), o None."""
    Cotizacion, _ = _modelos()
    if Cotizacion is None or sol is None or not sol.oportunidad_id:
        return None
    return Cotizacion.objects.filter(oportunidad_id=sol.oportunidad_id, tipo='COT').order_by('pk').first()


def es_borrador(cot):
    return cot is not None and cot.estado == 'PENDIENTE' and not cot.niveles


def crear_borrador(sol, oportunidad):
    """Cotización en borrador ligada a la oportunidad ganada de la solicitud. Si ya tiene una, solo la completa."""
    Cotizacion, _ = _modelos()
    if Cotizacion is None or oportunidad is None:
        return None
    cot = Cotizacion.objects.filter(oportunidad=oportunidad, tipo='COT').order_by('pk').first()
    if cot is None:
        from core.models import Serie
        serie, numero = Serie.siguiente('COT', 'CT01')  # la misma serie que la pantalla de Ventas
        cliente = sol.cliente
        sols = _del_mensaje(sol)
        cual = (f'de la solicitud de recojo {sol.numero}' if len(sols) == 1 else
                f'de las solicitudes de recojo {", ".join(s.numero for s in sols)}')
        cot = Cotizacion.objects.create(
            tipo='COT', numero=f'{serie}-{numero}', tercero=cliente, oportunidad=oportunidad,
            condicion_pago=f'Crédito {cliente.dias_credito} días' if cliente.dias_credito else 'Contado',
            glosa=(f'Borrador {cual} ({sol.get_canal_display().lower()}): '
                   f'complete el precio de cada línea antes de enviarla.'))
        oportunidad.cotizacion = cot
        oportunidad.save(update_fields=['cotizacion'])
    completar(cot, sol)
    return cot


def _del_mensaje(sol):
    """v1.117.53: las solicitudes que comparten la oportunidad (un mensaje con varios RECOJO) comparten también la
    cotización: sus líneas son las guías de todas."""
    if not sol.oportunidad_id:
        return [sol]
    return list(type(sol).objects.filter(oportunidad_id=sol.oportunidad_id).order_by('pk')) or [sol]


def completar(cot, sol):
    """Una línea por guía de la solicitud (sin repetir) y la descripción al día; la línea genérica solo mientras no
    haya guías. Los precios que comercial ya puso no se tocan."""
    _, CotizacionItem = _modelos()
    if not es_borrador(cot):
        return cot
    lineas = {i.descripcion.split(' · ')[1] if ' · ' in i.descripcion else i.descripcion: i
              for i in cot.items.all()}
    sols = _del_mensaje(sol)
    from .models import GuiaCliente
    guias = list(GuiaCliente.objects.filter(solicitud__in=sols).order_by('solicitud_id', 'serie', 'numero', 'pk'))
    cambio = False
    numeros = {f'{PREFIJO}{g.numero_completo}' for g in guias}
    for clave, linea in list(lineas.items()):  # v1.117.34: la de una guía que ya no está (sin precio) sale
        if clave.startswith(PREFIJO) and clave not in numeros and not linea.precio_unitario:
            linea.delete()
            del lineas[clave]
            cambio = True
    for g in guias:
        texto = descripcion(g)
        linea = lineas.get(f'{PREFIJO}{g.numero_completo}')
        if linea is None:
            CotizacionItem.objects.create(documento=cot, descripcion=texto, cantidad=Decimal('1'))
            cambio = True
        elif linea.descripcion != texto:
            linea.descripcion = texto
            linea.save(update_fields=['descripcion'])
    genericas = [i for i in cot.items.all() if i.descripcion.startswith(GENERICA)]
    if guias and genericas and not any(i.precio_unitario for i in genericas):
        for i in genericas:
            i.delete()
        cambio = True
    if not guias and not cot.items.exists():
        total = sum(s.bultos or 0 for s in sols)
        bultos = f' ({total} bultos indicados)' if total else ''
        cuales = (f'solicitud {sol.numero}' if len(sols) == 1 else
                  f'solicitudes {", ".join(s.numero for s in sols)}')
        CotizacionItem.objects.create(documento=cot, descripcion=f'{GENERICA} · {cuales}{bultos}'[:250],
                                      cantidad=Decimal('1'))
        cambio = True
    if cambio:
        cot.calcular_totales()
        cot.save()
    return cot


def al_quitar_guia(sol, numero):
    """v1.117.32: la guía que se quitó (escaneada por error) sale de la cotización en borrador; sin guías vuelve la
    línea genérica."""
    cot = cotizacion_de(sol)
    if not es_borrador(cot):
        return
    for i in cot.items.all():
        partes = i.descripcion.split(' · ')
        if f'{PREFIJO}{numero}' in partes:
            i.delete()
    completar(cot, sol)
    cot.calcular_totales()
    cot.save()


def al_renombrar(guia, anterior):
    """v1.117.34: la guía escaneada como «QR-…» (SUNAT no respondió) que luego toma su serie y número reales: su línea
    de la cotización en borrador pasa al número real (con el precio que ya tenga), sin dejar otra línea."""
    if not guia.solicitud_id or anterior == guia.numero_completo:
        return
    cot = cotizacion_de(guia.solicitud)
    if not es_borrador(cot):
        return
    for i in cot.items.all():
        if f'{PREFIJO}{anterior}' in i.descripcion.split(' · '):
            i.descripcion = descripcion(guia)
            i.save(update_fields=['descripcion'])
            break


def al_cargar_guia(guia):
    """Guía nueva o completada en una solicitud que ya tiene su cotización en borrador: entra o se actualiza su línea."""
    if not guia.solicitud_id:
        return
    cot = cotizacion_de(guia.solicitud)
    if es_borrador(cot):
        completar(cot, guia.solicitud)
