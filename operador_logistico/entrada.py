"""v1.117.31: el pedido de recojo con formato → solicitudes de recojo.

Un mensaje (correo, WhatsApp o lo que llegue al CRM) con el formato de pedido.py se convierte en una solicitud por
cada RECOJO (cada dirección de recojo es una parada de la ruta) con sus entregas (destino, producto y bultos).
v1.117.32: el pedido ya no trae guías: entran a la solicitud cuando el operador las escanea en el recojo, en el
destino que eligió. Si igual vienen guías adjuntas (XML o PDF), se cargan en su solicitud como antes. Lo que no
cumple el formato queda como observación: la solicitud «Observada» no sale a ruta hasta que logística la revise."""
import re

from django.db import transaction

from . import lector_qr, pedido, servicios as srv, xml_guias
from .models import BitacoraEstado, EstadoLogistico, GuiaCliente

ARCHIVO_GUIA = re.compile(r'(\d{11})-(09|31)-([A-Z0-9]{4})-0*(\d{1,8})', re.IGNORECASE)
MAX_ADJUNTO = 5 * 1024 * 1024


def _clave(serie, numero):
    return f'{serie.upper()}-{int(numero)}'


def _sustento(obj, contenido, nombre, descripcion, usuario=None):
    from core.sustentos import de, guardar_archivo, vincular
    if not contenido or len(contenido) > MAX_ADJUNTO or de(obj).filter(archivo__nombre=nombre[:150]).exists():
        return
    minus = nombre.lower()
    tipo = 'application/pdf' if minus.endswith('.pdf') else 'application/xml' if minus.endswith('.xml') else \
        'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' if minus.endswith('.xlsx') else ''
    u = srv._usuario(usuario)
    vincular(obj, guardar_archivo(None, u, datos=contenido, nombre=nombre[:150], tipo=tipo), u, descripcion)


def agrupar_adjuntos(adjuntos, listadas=()):
    """Adjuntos del mensaje → ({'T003-15387': {xml, pdf, datos, qr, ruc, nombres}}, excels, otros).
    El PDF se reconoce como guía por sus datos (PDF de SUNAT), por su nombre (RUC-09-SERIE-NÚMERO) o porque su texto
    nombra una de las guías del pedido."""
    guias, excels, otros = {}, [], []
    listadas = list(listadas)
    for nombre, datos in adjuntos:
        minus = nombre.lower()
        if minus.endswith(('.xlsx', '.xlsm')):
            excels.append((nombre, datos))
            continue
        if minus.endswith('.xml') and xml_guias.es_guia(datos):
            try:
                leidos = xml_guias.leer(datos)
            except xml_guias.ErrorXML as exc:
                otros.append((nombre, datos, f'{nombre}: {exc}'))
                continue
            g = guias.setdefault(_clave(leidos['serie'], leidos['numero']), {'nombres': []})
            g.update(xml=datos, datos=leidos, ruc=leidos['emisor_ruc'])
            g['nombres'].append(nombre)
            continue
        if minus.endswith('.pdf') and 0 < len(datos) <= MAX_ADJUNTO:
            try:
                leidos = lector_qr.leer_pdf(datos)
            except Exception:  # noqa: BLE001  (un PDF que no es de SUNAT: su QR y su nombre bastan)
                leidos = None
            clave = ruc = ''
            if leidos and leidos.get('serie') and str(leidos.get('numero') or '').isdigit():
                clave, ruc = _clave(leidos['serie'], leidos['numero']), leidos.get('emisor_ruc') or ''
            m = ARCHIVO_GUIA.search(nombre)
            if not clave and m:
                clave, ruc = _clave(m.group(3), m.group(4)), m.group(1)
            if not clave:
                en_nombre = pedido.guias_de_texto(nombre)
                clave = next((g for g in en_nombre if g in listadas), en_nombre[0] if en_nombre else '')
            if not clave and listadas:
                try:
                    texto = lector_qr._texto_pdf(datos)
                except Exception:  # noqa: BLE001
                    texto = ''
                clave = next((g for g in pedido.guias_de_texto(texto) if g in listadas), '')
            if clave:
                g = guias.setdefault(clave, {'nombres': []})
                g['pdf'] = datos
                g['qr'] = next(iter(lector_qr.qr_de_pdf(datos)), '')
                g['ruc'] = g.get('ruc') or ruc
                if not g.get('datos') and leidos and leidos.get('serie'):
                    g['datos_pdf'] = leidos
                g['nombres'].append(nombre)
                continue
        otros.append((nombre, datos, ''))
    return guias, excels, otros


def registrar_guia_adjunta(cliente, solicitud, clave, archivos, entrega='', usuario=None):
    """La guía del cliente desde sus adjuntos (XML y/o PDF), en su solicitud y con su dirección de entrega. Si ya
    estaba, la completa. Devuelve la guía."""
    serie, _, numero = clave.partition('-')
    ruc = archivos.get('ruc') or cliente.numero_doc
    if archivos.get('xml'):
        guia, _ = srv.registrar_guia_xml(archivos['xml'], cliente, solicitud, usuario)
    else:
        guia = GuiaCliente.objects.filter(emisor_ruc=ruc, tipo='09', serie=serie, numero=numero).first()
        if guia is None and archivos.get('qr'):
            guia = GuiaCliente.objects.filter(qr_texto=archivos['qr']).first()
            if guia is not None and guia.serie == 'QR' and numero:
                # v1.117.32: se escaneó sin poder leer SUNAT (quedó con el código del QR): su PDF trae serie y número
                anterior = guia.numero_completo
                guia.serie, guia.numero, guia.emisor_ruc = serie, numero, ruc
                guia.save(update_fields=['serie', 'numero', 'emisor_ruc'])
                from .cotizacion import al_renombrar
                al_renombrar(guia, anterior)  # v1.117.34: su línea de la cotización pasa al número real
        datos = archivos.get('datos_pdf')
        if guia is None:
            guia = GuiaCliente(cliente=cliente, solicitud=solicitud, emisor_ruc=ruc, tipo='09', serie=serie,
                               numero=numero, origen_datos='PDF', datos_completos=False,
                               emisor_nombre=cliente.nombre if ruc == cliente.numero_doc else '')
            if datos:
                srv._datos_qr(guia, datos)
                guia.datos_completos = bool(datos.get('completos'))
            srv.cambiar_estado(guia, EstadoLogistico.el_inicial().codigo, usuario, 'SISTEMA',
                               f'Guía cargada de su PDF adjunto ({solicitud.numero})'
                               + ('' if guia.datos_completos else ' · datos pendientes'))
            srv.asignar_grupo(guia)
            srv._a_cotizacion(guia)
        elif not guia.datos_completos and datos:
            srv._datos_qr(guia, datos)
            guia.datos_completos = bool(datos.get('completos'))
            guia.save()
            srv.asignar_grupo(guia)
            srv._a_cotizacion(guia)
    cambios = []
    if guia.solicitud_id is None:
        guia.solicitud = solicitud
        cambios.append('solicitud')
    if archivos.get('qr') and guia.qr_texto != archivos['qr']:
        guia.qr_texto = archivos['qr']
        cambios.append('qr_texto')
    if entrega and guia.entrega_direccion != entrega[:250]:
        guia.entrega_direccion = entrega[:250]
        cambios.append('entrega_direccion')
    if cambios:
        guia.save(update_fields=cambios)
    for nombre in archivos.get('nombres', []):
        contenido = archivos.get('xml') if nombre.lower().endswith('.xml') else archivos.get('pdf')
        _sustento(guia, contenido, nombre, f'Adjunto del pedido {solicitud.numero}', usuario)
    return guia


def _provincia(ubigeo):
    from core import ubigeo as ub
    fila = ub.tabla().get(ubigeo or '')
    if not fila:
        return ''
    return f'{fila[1]} ({fila[0]})'.upper() if fila[1] != fila[0] else fila[0].upper()


def revisar_guia(guia, archivos, entrega):
    """(observaciones, avisos) de una guía del pedido."""
    obs, avisos = [], []
    n = guia.numero_completo
    if not guia.datos_completos:  # v1.117.32: aviso (las guías escaneadas también llegan sin datos y van a ruta)
        avisos.append(f'{n}: no se pudieron leer sus datos del PDF; adjunte su XML o complételos en la guía.')
    if entrega is not None:
        if entrega.get('ubigeo') and guia.llegada_ubigeo and entrega['ubigeo'][:4] != guia.llegada_ubigeo[:4]:
            obs.append(f'{n}: según su guía va a {guia.destino or _provincia(guia.llegada_ubigeo)}, pero el pedido '
                       f'la manda a {_provincia(entrega["ubigeo"])} ({entrega["direccion"]}).')
    if archivos.get('pdf') and not archivos.get('qr'):
        avisos.append(f'{n}: no se pudo leer el QR de su PDF; en el recojo el operador la elige de la lista.')
    elif not archivos.get('pdf'):
        avisos.append(f'{n}: vino sin PDF; en el recojo el operador la elige de la lista.')
    return obs, avisos


@transaction.atomic
def procesar_pedido(tercero, canal, remitente='', asunto='', cuerpo='', adjuntos=(), usuario=None, operador=None):
    """Mensaje del cliente → [solicitudes]. Con el formato, una solicitud por RECOJO; sin él, una sola solicitud
    (como antes) que queda Observada."""
    texto = f'{asunto}\n{cuerpo}'.strip()
    del_texto = pedido.leer_texto(texto)
    listadas = [g for r in del_texto['recojos'] for e in r['entregas'] for g in e['guias']]
    archivos, excels, otros = agrupar_adjuntos(adjuntos, listadas)
    ped = pedido.leer(texto, excels)
    obs, avisos = {}, {}
    solicitudes, destino = [], {}  # destino: guía → (solicitud, entrega)
    if not ped['recojos']:
        sol = srv.crear_solicitud(tercero, canal, remitente, asunto, texto, usuario, operador=operador)
        solicitudes.append(sol)
        obs[sol.pk] = ['El pedido no cumple el formato: faltan las líneas RECOJO, ENTREGA y GUIAS (o la plantilla '
                       'Excel). Se tomó el almacén de la ficha del cliente.']
    else:
        for r in ped['recojos']:
            sol = srv.crear_solicitud(tercero, canal, remitente, asunto, texto, usuario, unir=False, operador=operador,
                                      almacen=r['direccion'] or None, contacto=r['contacto'] or None,
                                      bultos=r['bultos'], fecha=r['fecha'])
            sol.almacen_ubigeo = r['ubigeo'] or sol.almacen_ubigeo
            sol.entregas = [{'direccion': e['direccion'], 'ubigeo': e['ubigeo'], 'producto': e.get('producto', ''),
                             'bultos': e.get('bultos'), 'guias': e['guias']} for e in r['entregas']]
            sol.pedido = solicitudes[0].numero if solicitudes else sol.numero
            sol.save(update_fields=['almacen_ubigeo', 'entregas', 'pedido'])
            solicitudes.append(sol)
            o = obs.setdefault(sol.pk, [])
            if not r['direccion']:
                o.append('Falta la dirección de recojo (RECOJO): se tomó la de la ficha del cliente.')
            elif not r['ubigeo']:
                o.append(f'No se reconoció el distrito de la dirección de recojo «{r["direccion"]}»: escríbalo '
                         f'(ej. «…, La Molina») para armar la ruta.')
            if not r['entregas']:
                o.append('El RECOJO no tiene ninguna ENTREGA (a dónde va).')
            for e in r['entregas']:
                if e['direccion'] and not e['ubigeo']:
                    avisos.setdefault(sol.pk, []).append(
                        f'No se reconoció el destino de la ENTREGA «{e["direccion"]}» (falta distrito - provincia - '
                        f'departamento): al escanear, sus guías toman el destino que dice cada guía.')
                if not e.get('producto'):
                    avisos.setdefault(sol.pk, []).append(
                        f'La ENTREGA «{e["direccion"]}» no dice el tipo de producto (PRODUCTO): la guía transportista '
                        f'dirá «MERCADERÍA».')
                for g in e['guias']:
                    destino.setdefault(g, (sol, e))
        if ped['errores']:
            obs[solicitudes[0].pk] = ped['errores'] + obs[solicitudes[0].pk]
    principal = solicitudes[0]
    for clave, arch in archivos.items():  # v1.117.32: guías adjuntas (opcional: lo normal es escanearlas)
        sol, entrega = destino.get(clave, (None, None))
        if sol is None:
            sol = principal
            if len(solicitudes) > 1:
                avisos.setdefault(sol.pk, []).append(f'{clave}: vino adjunta sin decir de qué RECOJO es; quedó en '
                                                     f'{sol.numero}.')
        guia = registrar_guia_adjunta(tercero, sol, clave, arch, entrega['direccion'] if entrega else '', usuario)
        if guia.solicitud_id != sol.pk:
            obs[sol.pk].append(f'{clave}: ya estaba en la solicitud {guia.solicitud.numero}.')
            continue
        o, a = revisar_guia(guia, arch, entrega)
        obs[sol.pk] += o
        avisos.setdefault(sol.pk, []).extend(a + [f'Guía {guia.numero_completo} cargada de '
                                                  f'{", ".join(arch.get("nombres", []))}'])
    for nombre, contenido, aviso in otros:
        if nombre.lower().endswith(('.pdf', '.xml')):
            _sustento(principal, contenido, nombre, f'Adjunto del mensaje: {nombre}', usuario)
            avisos.setdefault(principal.pk, []).append(aviso or f'{nombre} guardado como sustento (no se reconoció '
                                                                f'como guía)')
    for nombre, contenido in excels:
        _sustento(principal, contenido, nombre, f'Pedido en Excel: {nombre}', usuario)
    for sol in solicitudes:
        sol.refresh_from_db()
        if avisos.get(sol.pk):
            sol.avisos = '\n'.join(filter(None, [sol.avisos, *avisos[sol.pk]]))[:5000]
        observar(sol, obs.get(sol.pk), usuario, guardar=False)
        sol.save(update_fields=['avisos', 'observaciones'])
    return solicitudes


def observar(sol, observaciones, usuario=None, guardar=True):
    """Deja la solicitud Observada (no sale a ruta) con lo que falta corregir, en la bitácora."""
    ya = set((sol.observaciones or '').splitlines())
    observaciones = [o for o in dict.fromkeys(observaciones or []) if o and o not in ya]
    if not observaciones:
        return
    sol.observaciones = '\n'.join(filter(None, [sol.observaciones, *observaciones]))[:5000]
    BitacoraEstado.objects.create(solicitud=sol, de=sol.get_estado_display(), a=sol.get_estado_display(),
                                  usuario=srv._usuario(usuario), origen='SISTEMA',
                                  detalle=f'Observada: {observaciones[0]}'[:250])
    if guardar:
        sol.save(update_fields=['observaciones'])


@transaction.atomic
def levantar_observacion(sol, usuario=None, detalle=''):
    """Logística revisó la solicitud: sale de Observada y ya puede ir a una ruta."""
    if not sol.observada:
        raise srv.ErrorOperador('La solicitud no tiene observaciones.')
    sol.observaciones = ''
    sol.save(update_fields=['observaciones'])
    BitacoraEstado.objects.create(solicitud=sol, de=sol.get_estado_display(), a=sol.get_estado_display(),
                                  usuario=srv._usuario(usuario), origen='PANTALLA',
                                  detalle=f'Observación levantada{f": {detalle}" if detalle else ""}'[:250])


def cargar_adjunto(sol, nombre, contenido, usuario=None):
    """Desde la solicitud en el ERP: un XML o PDF de guía (o un Excel con el pedido no se acepta aquí). Devuelve la
    guía."""
    listadas = [g for e in (sol.entregas or []) for g in e.get('guias', [])]
    archivos, _, _ = agrupar_adjuntos([(nombre, contenido)], listadas)
    if not archivos:
        raise srv.ErrorOperador(f'{nombre}: no se reconoció como guía (adjunte el XML, o el PDF con la serie y el '
                                f'número en su nombre, ej. 20123456789-09-T003-15387.pdf).')
    clave, arch = next(iter(archivos.items()))
    entrega = next((e for e in (sol.entregas or []) if clave in e.get('guias', [])), None)
    guia = registrar_guia_adjunta(sol.cliente, sol, clave, arch, entrega['direccion'] if entrega else '', usuario)
    if guia.solicitud_id != sol.pk:
        raise srv.ErrorOperador(f'La guía {guia.numero_completo} ya está en la solicitud {guia.solicitud.numero}.')
    return guia
