"""Flujo de Go Just In Time: cada escaneo o foto cambia el estado de la guía del cliente y queda en la bitácora.

Canales → Solicitud (Asignado) → Recojo con QR guía por guía (Confirmado; la solicitud pasa a Atendido con la última) →
Planificación por destino (operador de destino de cada guía) → Guía consolidada (En trayecto) → Transporte tercero →
Llegada con QR y foto del recibo (Por entregar) → sale a reparto con la guía del último tramo (En reparto) o queda en
custodia en la casa del operador de destino (En custodia) hasta salir → Entrega con foto, DNI y firma (Entregado).
v1.117.23: no hay almacén de Go: del recojo la carga va directo al transporte; la custodia solo existe en destino."""
import hashlib
import json
import re
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Count, F, Q, Sum
from django.utils import timezone

from . import lector_qr, xml_guias
from .models import (BitacoraEstado, ClienteLogistico, ConfigOperador, Consolidado, EstadoLogistico, GuiaCliente,
                     OperadorRecojo, RemitenteAutorizado, SolicitudRecojo, TIPOS_CARGA, solo_digitos)

D0 = Decimal('0')
# orden del flujo normal (para no retroceder por un escaneo repetido)
FLUJO = ['ATENDIDO', 'CONFIRMADO', 'EN_TRAYECTO', 'POR_ENTREGAR', 'EN_CUSTODIA', 'EN_REPARTO', 'ENTREGADO']
PASOS = {'RECOJO': 'Recojo en el almacén del cliente', 'EMBARQUE': 'Entrega en la agencia (guía de envío)',
         'LLEGADA': 'Recojo en la agencia de destino',
         'REPARTO': 'Salida a reparto (desde custodia)', 'ENTREGA': 'Entrega al destinatario'}
# v1.117.23: al recibir el despacho en destino, el operador elige qué pasa con la carga
AL_LLEGAR = {'REPARTO': 'Sale a reparto al cliente', 'CUSTODIA': 'Queda en custodia en mi casa'}
# v1.117.59: al entregar, dos opciones: entregado con las 4 fotos de las guías, o en custodia para otra coordinación
AL_ENTREGAR = {'ENTREGADO': 'Entregado: 4 fotos de las guías', 'CUSTODIA': 'En custodia (otra coordinación)'}
FOTOS_ENTREGA = 4
# v1.117.24: guías que aún no viajan y se planifican por destino (antes y después del recojo)
PLANIFICABLES = ('ATENDIDO', 'CONFIRMADO')
MAX_LISTA = 15


class ErrorOperador(Exception):
    """Error que se le muestra al operador en palabras simples."""

    def __init__(self, mensaje, repetida=False):
        super().__init__(mensaje)
        self.repetida = repetida


def _posicion(codigo):
    return FLUJO.index(codigo) if codigo in FLUJO else -1


# ---------------------------------------------------------------- estados y bitácora
def cambiar_estado(guia, codigo, usuario=None, origen='SISTEMA', detalle='', latitud=None, longitud=None,
                   ahora=None):
    """Cambia el estado de la guía del cliente y lo deja en la bitácora con el tiempo en el estado anterior."""
    nuevo = EstadoLogistico.de(codigo)
    if guia.pk and guia.estado_id == nuevo.pk:
        return False
    ahora = ahora or timezone.now()
    anterior = guia.estado if guia.estado_id else None
    segundos = max(int((ahora - guia.estado_desde).total_seconds()), 0) if anterior and guia.estado_desde else None
    guia.estado, guia.estado_desde = nuevo, ahora
    if guia.pk:
        guia.save(update_fields=['estado', 'estado_desde'])
    else:
        guia.save()
    BitacoraEstado.objects.create(guia=guia, de=anterior.nombre if anterior else '', a=nuevo.nombre, estado=nuevo,
                                  usuario=_usuario(usuario), fecha=ahora, segundos_anterior=segundos, origen=origen,
                                  detalle=(detalle or '')[:250], latitud=_coord(latitud), longitud=_coord(longitud))
    return True


def _estado_solicitud(sol, nuevo, usuario=None, origen='SISTEMA', detalle='', ahora=None):
    ahora = ahora or timezone.now()
    previo = sol.bitacora.order_by('-fecha', '-id').first()
    desde = previo.fecha if previo else sol.creado
    anterior = dict(SolicitudRecojo.ESTADOS).get(sol.estado, '') if sol.pk and previo else ''
    sol.estado = nuevo
    BitacoraEstado.objects.create(solicitud=sol, de=anterior, a=dict(SolicitudRecojo.ESTADOS)[nuevo],
                                  usuario=_usuario(usuario), fecha=ahora, origen=origen, detalle=(detalle or '')[:250],
                                  segundos_anterior=max(int((ahora - desde).total_seconds()), 0) if previo else None)


def _usuario(usuario):
    return usuario if usuario is not None and getattr(usuario, 'is_authenticated', False) else None


def _coord(valor):
    try:
        return round(Decimal(str(valor)), 6) if valor not in (None, '') else None
    except ArithmeticError:
        return None


# ---------------------------------------------------------------- clientes y solicitudes
def perfil(tercero):
    return ClienteLogistico.objects.filter(tercero=tercero).first()


def cliente_autorizado(tipo, valor):
    """ClienteLogistico cuyo correo o celular autorizado coincide con el remitente, si puede pedir recojos."""
    clave = RemitenteAutorizado.normalizar(tipo, valor)
    if not clave or (tipo == 'CELULAR' and len(clave) < 9):
        return None
    r = RemitenteAutorizado.objects.filter(tipo=tipo, clave=clave).select_related('cliente__tercero').first()
    return r.cliente if r and r.cliente.habilitado else None


CAMPOS_MENSAJE = {'almacen': r'almac[eé]n', 'bultos': r'bultos?', 'contacto': r'contacto', 'fecha': r'fecha'}


def leer_campos(texto):
    """Líneas opcionales del mensaje: «Almacén: …», «Bultos: …», «Contacto: …», «Fecha: …». Lo demás se ignora."""
    datos = {}
    for linea in (texto or '').splitlines():
        for campo, patron in CAMPOS_MENSAJE.items():
            m = re.match(rf'^\s*\*?\s*{patron}\s*\*?\s*[:=]\s*\*?\s*(.+?)\s*\*?\s*$', linea, re.IGNORECASE)
            if m and campo not in datos:
                datos[campo] = m.group(1).strip()
    if 'bultos' in datos:
        n = re.search(r'\d+', datos['bultos'])
        datos['bultos'] = int(n.group()) if n else None
    if 'fecha' in datos:
        datos['fecha'] = _fecha_texto(datos['fecha'])
    return datos


def _fecha_texto(texto):
    texto = (texto or '').strip().lower()
    hoy = timezone.localdate()
    if texto.startswith('hoy'):
        return hoy
    if texto.startswith(('mañana', 'manana')):
        return hoy + timedelta(days=1)
    m = re.match(r'(\d{4})-(\d{1,2})-(\d{1,2})', texto)
    if m:
        y, mes, d = (int(x) for x in m.groups())
    else:
        m = re.match(r'(\d{1,2})[/.-](\d{1,2})(?:[/.-](\d{2,4}))?', texto)
        if not m:
            return None
        d, mes = int(m.group(1)), int(m.group(2))
        y = int(m.group(3)) if m.group(3) else hoy.year
        y += 2000 if y < 100 else 0
    try:
        return date(y, mes, d)
    except ValueError:
        return None


def solicitud_abierta(tercero, hoy=None):
    """Solicitud del cliente aún sin atender creada hoy: un segundo mensaje del mismo día se suma a ella."""
    hoy = hoy or timezone.localdate()
    inicio = timezone.make_aware(datetime.combine(hoy, time.min))
    return SolicitudRecojo.objects.filter(cliente=tercero, estado='ASIGNADO', creado__gte=inicio).order_by('-pk').first()


@transaction.atomic
def crear_solicitud(tercero, canal='MANUAL', remitente='', asunto='', mensaje='', usuario=None, unir=True,
                    operador=None, **campos):
    """Solicitud de recojo (estado Asignado). El almacén de origen sale de la ficha del cliente; las líneas opcionales
    del mensaje lo completan o cambian."""
    leidos = {**leer_campos(mensaje), **{k: v for k, v in campos.items() if v not in (None, '')}}
    sol = solicitud_abierta(tercero) if unir else None
    if sol is not None:
        sol.mensaje = f'{sol.mensaje}\n---\n{mensaje}'.strip()[:10000]
        for campo in ('bultos', 'contacto'):
            if leidos.get(campo) and not getattr(sol, campo):
                setattr(sol, campo, leidos[campo])
        if leidos.get('fecha') and not sol.fecha_recojo:
            sol.fecha_recojo = leidos['fecha']
        sol.save()
        BitacoraEstado.objects.create(solicitud=sol, de=sol.get_estado_display(), a=sol.get_estado_display(),
                                      usuario=_usuario(usuario), origen='CANAL' if canal != 'MANUAL' else 'PANTALLA',
                                      detalle=f'Otro mensaje del cliente por {dict(SolicitudRecojo.CANALES)[canal]}')
        return sol
    p = perfil(tercero)
    sol = SolicitudRecojo(cliente=tercero, canal=canal, remitente=(remitente or '')[:150],
                          asunto=(asunto or '')[:200], mensaje=(mensaje or '')[:10000],
                          almacen=(leidos.get('almacen') or (p.direccion_recojo if p else tercero.direccion))[:250],
                          almacen_ubigeo=(p.almacen_ubigeo if p else '') or tercero.ubigeo or '',
                          bultos=leidos.get('bultos'), contacto=(leidos.get('contacto') or (p.contacto if p else ''))[:120],
                          fecha_recojo=leidos.get('fecha'), operador=operador)
    sol.save()
    _estado_solicitud(sol, 'ASIGNADO', usuario, 'CANAL' if canal != 'MANUAL' else 'PANTALLA',
                      f'Llegó por {sol.get_canal_display()}{f" de {remitente}" if remitente else ""}')
    sol.save(update_fields=['estado'])
    return sol


# ---------------------------------------------------------------- guías del cliente
def buscar_guia(lectura):
    """GuiaCliente que corresponde al QR leído (por RUC, serie y número; o por el enlace)."""
    if lectura.clase == 'ENLACE' and not lectura.identifica_guia:
        return GuiaCliente.objects.filter(qr_texto=lectura.texto).first()
    if not lectura.identifica_guia:
        return None
    qs = GuiaCliente.objects.filter(serie=lectura.serie, numero=lectura.numero)
    if lectura.ruc:
        qs = qs.filter(emisor_ruc=lectura.ruc)
    if lectura.tipo:
        qs = qs.filter(tipo=lectura.tipo)
    return qs.first() if qs.count() == 1 else None


def _datos_xml(guia, datos):
    for campo in ('emisor_nombre', 'fecha_emision', 'fecha_traslado', 'motivo_traslado', 'destinatario_tipo_doc',
                  'destinatario_doc', 'destinatario_nombre', 'partida_ubigeo', 'partida_direccion', 'llegada_ubigeo',
                  'llegada_direccion', 'bultos', 'peso', 'unidad_peso', 'items'):
        setattr(guia, campo, datos[campo])
    guia.poner_destino()
    guia.datos_completos = True
    _proponer_operador(guia)


def _proponer_operador(guia):
    """v1.117.23: con el destino conocido, el operador de destino de su provincia o departamento (si no tiene)."""
    if guia.operador_destino_id is None and guia.departamento:
        from .models import OperadorDestino
        guia.operador_destino = OperadorDestino.para(guia.departamento, guia.provincia)


@transaction.atomic
def registrar_guia_xml(contenido, cliente, solicitud=None, usuario=None):
    """Carga la guía del cliente desde su XML sin digitar. Si ya estaba (escaneada antes sin datos), la completa.
    Devuelve (guía, creada)."""
    datos = xml_guias.leer(contenido)
    guia = GuiaCliente.objects.filter(emisor_ruc=datos['emisor_ruc'], tipo='09', serie=datos['serie'],
                                      numero=datos['numero']).first()
    if guia is not None:
        if not guia.datos_completos:
            _datos_xml(guia, datos)
            guia.origen_datos = guia.origen_datos if guia.origen_datos != 'MANUAL' else 'XML'
            if solicitud is not None and guia.solicitud_id is None:
                guia.solicitud = solicitud
            guia.save()
            asignar_grupo(guia)
            _a_cotizacion(guia)
        return guia, False
    guia = GuiaCliente(cliente=cliente, solicitud=solicitud, emisor_ruc=datos['emisor_ruc'], tipo='09',
                       serie=datos['serie'], numero=datos['numero'], origen_datos='XML')
    _datos_xml(guia, datos)
    cambiar_estado(guia, EstadoLogistico.el_inicial().codigo, usuario, 'SISTEMA',
                   f'Guía cargada de su XML{f" (solicitud {solicitud.numero})" if solicitud else ""}')
    asignar_grupo(guia)  # v1.117.24: su ruta de destino se planifica con la ruta de recojo
    _a_cotizacion(guia)
    return guia, True


@transaction.atomic
def completar_manual(guia, usuario=None, destinatario_doc='', destinatario_nombre='', llegada_ubigeo='',
                     llegada_direccion='', bultos=None, peso=None):
    """v1.117.25: datos de la guía escaneada sin XML, digitados por logística desde la guía impresa: con la llegada
    queda con destino y entra al grupo de su departamento."""
    from decimal import Decimal, InvalidOperation
    llegada_ubigeo = (llegada_ubigeo or '').strip()
    if not (len(llegada_ubigeo) == 6 and llegada_ubigeo.isdigit()):
        raise ErrorOperador('El ubigeo de llegada son 6 dígitos (por ejemplo 230101).')
    if not (llegada_direccion or '').strip():
        raise ErrorOperador('Falta la dirección de llegada.')
    try:
        bultos = int(bultos or 0)
        peso = Decimal(str(peso or '0').replace(',', '.'))
    except (ValueError, InvalidOperation):
        raise ErrorOperador('Revise los bultos y el peso.')
    if bultos <= 0 or peso <= 0:
        raise ErrorOperador('Indique los bultos y el peso (kg) de la guía.')
    guia.llegada_ubigeo, guia.llegada_direccion = llegada_ubigeo, llegada_direccion.strip()[:250]
    guia.destinatario_doc = (destinatario_doc or '').strip()[:15] or guia.destinatario_doc
    if guia.destinatario_doc:
        guia.destinatario_tipo_doc = '6' if len(guia.destinatario_doc) == 11 else '1'
    guia.destinatario_nombre = (destinatario_nombre or '').strip()[:200] or guia.destinatario_nombre
    guia.bultos, guia.peso, guia.unidad_peso = bultos, peso, 'KGM'
    guia.poner_destino()
    if not guia.departamento:
        raise ErrorOperador(f'El ubigeo {llegada_ubigeo} no está en el catálogo del INEI.')
    guia.datos_completos = True
    if guia.origen_datos == 'QR':
        guia.origen_datos = 'MANUAL'
    _proponer_operador(guia)
    guia.save()
    BitacoraEstado.objects.create(guia=guia, de=guia.estado.nombre, a=guia.estado.nombre, estado=guia.estado,
                                  usuario=_usuario(usuario), origen='PANTALLA',
                                  detalle=f'Datos completados a mano: llegada a {guia.destino}')
    if _fuera_de_su_grupo(guia):
        anterior = guia.consolidado
        guia.consolidado = None
        guia.save(update_fields=['consolidado'])
        _anular_si_vacio(anterior)
    asignar_grupo(guia)
    _a_cotizacion(guia)
    return guia


def completar_desde_sunat(guia, usuario=None, datos=None, origen='PANTALLA'):
    """v1.117.30: vuelve a leer de SUNAT (por el enlace de su QR) la guía que quedó sin datos porque SUNAT tardó o no
    respondió. Si quedó como «QR-…» toma su serie y número reales. True si llegaron datos."""
    if guia.datos_completos or not lector_qr.es_enlace_sunat(guia.qr_texto):
        return False
    if not datos:  # v1.117.32: volver a leer es a pedido: no cuenta el fallo reciente
        lector_qr._FALLOS.pop(guia.qr_texto, None)
    datos = datos or lector_qr.obtener_datos_de_enlace(guia.qr_texto)
    if not datos:
        return False
    with transaction.atomic():
        guia = GuiaCliente.objects.select_for_update().get(pk=guia.pk)
        anterior = guia.numero_completo
        if guia.serie == 'QR' and datos.get('serie') and datos.get('numero'):
            ruc = datos.get('emisor_ruc') or guia.emisor_ruc
            otra = GuiaCliente.objects.filter(emisor_ruc=ruc, tipo='09', serie=datos['serie'],
                                              numero=datos['numero']).exclude(pk=guia.pk).exists()
            if not otra:
                guia.emisor_ruc, guia.serie, guia.numero = ruc, datos['serie'], datos['numero']
        _datos_qr(guia, datos)
        guia.datos_completos = guia.datos_completos or bool(datos.get('completos'))
        guia.save()
        from .cotizacion import al_renombrar
        al_renombrar(guia, anterior)  # v1.117.34: la línea «Guía QR-…» pasa al número real
        _guardar_documento_sunat(guia, datos, usuario)
        BitacoraEstado.objects.create(guia=guia, de=guia.estado.nombre, a=guia.estado.nombre, estado=guia.estado,
                                      usuario=_usuario(usuario), origen=origen,
                                      detalle=f'Datos leídos de SUNAT (QR): {guia.numero_completo}'
                                              + (f', llegada a {guia.destino}' if guia.destino else ''))
        if _fuera_de_su_grupo(guia):
            anterior = guia.consolidado
            guia.consolidado = None
            guia.save(update_fields=['consolidado'])
            _anular_si_vacio(anterior)
        asignar_grupo(guia)
        _a_cotizacion(guia)
    return True


def _a_cotizacion(guia):
    """v1.117.21: la guía entra (o se actualiza) en la cotización en borrador de su solicitud."""
    from .cotizacion import al_cargar_guia
    al_cargar_guia(guia)


def _guia_desde_qr(lectura, cliente, solicitud, usuario):
    """Guía nueva a partir del QR (sin XML todavía): los datos que el QR no trae quedan pendientes, nunca inventados."""
    if lectura.identifica_guia:
        serie, numero = lectura.serie, lectura.numero
    else:  # un enlace sin serie ni número: la misma guía vuelve a reconocerse por su enlace
        serie, numero = 'QR', hashlib.sha1(lectura.texto.encode()).hexdigest()[:10].upper()
    datos = getattr(lectura, 'datos', None)
    if datos is None and lectura.url and not getattr(lectura, 'sunat_leido', False):
        datos = lector_qr.obtener_datos_de_enlace(lectura.url)
        lectura.datos = datos
    guia = GuiaCliente(cliente=cliente, solicitud=solicitud, emisor_ruc=lectura.ruc or cliente.numero_doc,
                       emisor_nombre=cliente.nombre if (lectura.ruc or cliente.numero_doc) == cliente.numero_doc
                       else '', tipo=lectura.tipo or '09', serie=serie, numero=numero, origen_datos='QR',
                       qr_texto=lectura.texto, datos_completos=False)
    if datos:
        _datos_qr(guia, datos)
    return guia


def _datos_qr(guia, datos):
    """v1.117.17: datos leídos de SUNAT por el QR. Completos, como el XML; si no, solo lo que se leyó (lo demás queda
    pendiente hasta que llegue el XML)."""
    if datos.get('completos'):
        _datos_xml(guia, datos)
        return
    for campo in ('emisor_nombre', 'fecha_emision', 'fecha_traslado', 'motivo_traslado', 'destinatario_tipo_doc',
                  'destinatario_doc', 'destinatario_nombre', 'partida_ubigeo', 'partida_direccion', 'llegada_ubigeo',
                  'llegada_direccion', 'bultos', 'peso', 'unidad_peso', 'items'):
        if datos.get(campo):
            setattr(guia, campo, datos[campo])
    guia.poner_destino()
    _proponer_operador(guia)


def _resumen_sunat(datos):
    """v1.117.29: lo que el celular muestra de los datos leídos de SUNAT al escanear («· a LORETO · 119.41 kg · 37
    ítems»), o «· datos pendientes» si no llegaron."""
    if not datos:
        return ' · datos pendientes'
    from core import ubigeo
    fila = ubigeo.tabla().get(datos.get('llegada_ubigeo') or '')
    partes = [f'a {fila[2]} ({fila[0]})'.upper()] if fila else []
    if datos.get('destinatario_nombre'):
        partes.append(datos['destinatario_nombre'][:40])
    if datos.get('peso'):
        partes.append(f'{datos["peso"]} kg')
    if datos.get('items'):
        partes.append(f'{len(datos["items"])} ítem{"s" if len(datos["items"]) != 1 else ""}')
    return ''.join(f' · {p}' for p in partes) or ' · datos pendientes'


def _guardar_documento_sunat(guia, datos, usuario=None):
    """v1.117.29: el documento que devolvió SUNAT por el QR (PDF, XML o .zip) queda como sustento de la guía, una
    sola vez: se puede ver y volver a leer sin descargarlo de nuevo."""
    doc = (datos or {}).get('documento')
    if not doc or guia is None or guia.pk is None:
        return
    from core.sustentos import de, guardar_archivo, vincular
    ext = (datos or {}).get('documento_ext') or 'pdf'
    nombre = f'{guia.emisor_ruc}-09-{guia.serie}-{guia.numero}-SUNAT.{ext}'
    if de(guia).filter(archivo__nombre=nombre).exists():
        return
    tipo = {'pdf': 'application/pdf', 'xml': 'application/xml', 'zip': 'application/zip'}.get(ext, '')
    u = _usuario(usuario)
    vincular(guia, guardar_archivo(None, u, datos=doc, nombre=nombre, tipo=tipo), u, 'Guía descargada de SUNAT (QR)')


def _leer_sunat(lectura):
    """Si el QR es el enlace de SUNAT de la guía, descarga sus datos y los pone en la lectura (RUC, serie y número),
    para reconocer la guía aunque se haya cargado antes por su XML."""
    if lectura.clase != 'ENLACE' or lectura.identifica_guia or not lector_qr.es_enlace_sunat(lectura.url):
        return
    datos = lector_qr.obtener_datos_de_enlace(lectura.url)
    lectura.sunat_leido = True
    if datos:
        lectura.datos = datos
        lectura.ruc, lectura.tipo = datos['emisor_ruc'], '09'
        lectura.serie, lectura.numero = datos['serie'], datos['numero']


def _solicitud_para(guia_o_cliente, usuario):
    """Solicitud abierta a la que pertenece la guía: la suya, la del cliente emisor o la única asignada al operador."""
    if isinstance(guia_o_cliente, GuiaCliente) and guia_o_cliente.solicitud_id:
        return guia_o_cliente.solicitud
    tercero = guia_o_cliente.cliente if isinstance(guia_o_cliente, GuiaCliente) else guia_o_cliente
    if tercero is not None:
        sol = SolicitudRecojo.objects.filter(cliente=tercero, estado='ASIGNADO').order_by('creado').first()
        if sol:
            return sol
    if usuario is not None and getattr(usuario, 'is_authenticated', False):
        propias = list(SolicitudRecojo.objects.filter(estado='ASIGNADO', operador=usuario)[:2])
        if len(propias) == 1:
            return propias[0]
    return None


def _tercero_por_ruc(ruc):
    from core.models import Tercero
    return Tercero.objects.filter(numero_doc=ruc).order_by('pk').first() if ruc else None


# ---------------------------------------------------------------- pasos del operador (celular)
def _guia_de_qr(qr, guia_id, permitir_nueva=False, usuario=None, sunat=True):
    """(guía, lectura, origen) a partir del QR o de la guía elegida de la lista. sunat=False: no se consulta SUNAT.
    v1.117.32: en el recojo de una solicitud elegida sí (sus guías entran al escanearlas), con poca espera."""
    if guia_id:
        guia = GuiaCliente.objects.filter(pk=guia_id).select_related('estado').first()
        if guia is None:
            raise ErrorOperador('Esa guía ya no está en la lista.')
        return guia, None, 'LISTA'
    lectura = lector_qr.interpretar(qr)
    if lectura.clase == 'VACIO':
        raise ErrorOperador('No se leyó ningún código. Vuelva a escanear o elija la guía de la lista.')
    if lectura.clase == 'CONSOLIDADO':
        raise ErrorOperador('Ese código es de una hoja de despacho, no de una guía del cliente.')
    if lectura.clase == 'DESCONOCIDO':
        raise ErrorOperador('Este código no es de una guía. Elija la guía de la lista.')
    guia = buscar_guia(lectura)
    if not sunat:
        pass
    elif guia is None:  # v1.117.17: el QR de SUNAT trae la guía (RUC, serie y número)
        _leer_sunat(lectura)
        if lectura.identifica_guia:
            guia = buscar_guia(lectura)
            if guia is not None and not guia.datos_completos and getattr(lectura, 'datos', None):
                _datos_qr(guia, lectura.datos)
                guia.datos_completos = guia.datos_completos or bool(lectura.datos.get('completos'))
                guia.save()
                _guardar_documento_sunat(guia, lectura.datos, usuario)
    elif not guia.datos_completos and lectura.clase == 'ENLACE' and lector_qr.es_enlace_sunat(lectura.url):
        # v1.117.30: escaneada antes sin datos (SUNAT tardó): al volver a escanear se intenta otra vez
        if completar_desde_sunat(guia, usuario, origen='ESCANEO'):
            guia = GuiaCliente.objects.select_related('estado').get(pk=guia.pk)
    if guia is None and not permitir_nueva:
        guia = _guia_por_ultimo_tramo(lectura)
    if guia is None and not permitir_nueva:
        raise ErrorOperador('No encontramos esta guía. Elija la guía de la lista.')
    return guia, lectura, 'ESCANEO'


def _guia_por_ultimo_tramo(lectura):
    """La guía del último tramo (de la empresa) también identifica la guía del cliente que lleva."""
    if not lectura.identifica_guia:
        return None
    return GuiaCliente.objects.filter(ultimo_tramo__serie=lectura.serie,
                                      ultimo_tramo__numero=lectura.numero.zfill(8)).first()


def faltan_recoger(solicitud):
    """Guías de la solicitud que todavía no se escanearon en el almacén del cliente."""
    return list(solicitud.guias.filter(estado__codigo='ATENDIDO').order_by('serie', 'numero', 'pk'))


def progreso_recojo(solicitud):
    """v1.117.20: «SR-000007: 2 de 5 guías recogidas · faltan T001-513, T001-514»."""
    if solicitud is None:
        return ''
    total = solicitud.guias.count()
    faltan = faltan_recoger(solicitud)
    if not faltan:
        return f'Recojo completo de {solicitud.numero} ({total} guía{"s" if total != 1 else ""})'
    nombres = [g.numero_completo for g in faltan[:4]] + ([f'y {len(faltan) - 4} más'] if len(faltan) > 4 else [])
    return f'{solicitud.numero}: {total - len(faltan)} de {total} guías recogidas · faltan {", ".join(nombres)}'


def _ya_recogida(guia):
    sol = guia.solicitud if guia.solicitud_id else None
    extra = f' · {progreso_recojo(sol)}' if sol is not None and sol.estado == 'ASIGNADO' else ''
    return ErrorOperador(f'La guía {guia.numero_completo} ya fue recogida ({guia.estado.nombre}){extra}.',
                         repetida=True)


def _cerrar_solicitud(solicitud, usuario, origen, detalle, latitud=None, longitud=None, ahora=None):
    solicitud.atendida_en, solicitud.atendida_por = ahora, _usuario(usuario)
    if latitud not in (None, '') and longitud not in (None, ''):
        solicitud.latitud, solicitud.longitud = _coord(latitud), _coord(longitud)
    _estado_solicitud(solicitud, 'ATENDIDO', usuario, origen, detalle, ahora)
    solicitud.save()
    from .rutas import al_recoger  # v1.117.15: aprende la ubicación del almacén y cierra la ruta terminada
    al_recoger(solicitud)


def _solicitud_elegida(solicitud):
    """v1.117.27: la solicitud que el operador eligió en el celular, si sigue por recoger."""
    if solicitud is None:
        return None
    solicitud = SolicitudRecojo.objects.select_related('cliente').get(pk=solicitud.pk)
    if solicitud.estado != 'ASIGNADO':
        raise ErrorOperador(f'La solicitud {solicitud.numero} ya no está por recoger '
                            f'({solicitud.get_estado_display()}). Vuelva a sus solicitudes.')
    return solicitud


def _de_otra_solicitud(guia, cliente, elegida):
    """v1.117.27: la guía escaneada es de otra solicitud que la elegida → el motivo; si no, None."""
    if elegida is None:
        return None
    otra = None
    if guia is not None and guia.solicitud_id and guia.solicitud_id != elegida.pk:
        otra = guia.solicitud
    elif guia is None and cliente is not None and cliente.pk != elegida.cliente_id:
        otra = SolicitudRecojo.objects.filter(cliente=cliente, estado='ASIGNADO').order_by('creado').first()
    if otra is None:
        return None
    return ErrorOperador(f'Esta guía es de la solicitud {otra.numero} ({otra.cliente.nombre}), no de '
                         f'{elegida.numero}. Vuelva a sus solicitudes y elija esa.')


def clave_destino(guia):
    """v1.117.31: el destino de la guía para el recojo por destino: «DEPARTAMENTO|PROVINCIA» ('' sin destino)."""
    return f'{guia.departamento}|{guia.provincia}' if guia.departamento else ''


def clave_ubigeo(codigo):
    """v1.117.32: el destino «DEPARTAMENTO|PROVINCIA» de un ubigeo (el de una ENTREGA del pedido), '' si no se conoce."""
    from core import ubigeo
    fila = ubigeo.tabla().get(codigo or '')
    return f'{fila[0].upper()}|{fila[1].upper()}' if fila else ''


def nombre_destino(clave):
    dep, _, prov = (clave or '').partition('|')
    if not dep:
        return 'Sin destino reconocido'
    return f'{prov} ({dep})' if prov and prov != dep else dep


def puede_quitarse(guia):
    """v1.117.32: la guía escaneada por error se puede quitar mientras no tenga su guía transportista ni haya salido en
    un despacho."""
    return not guia.guia_transportista_id and _posicion(guia.estado.codigo) <= _posicion('CONFIRMADO') and \
        (not guia.consolidado_id or guia.consolidado.estado == 'ARMANDO')


def destinos_de(solicitud):
    """Los destinos de la solicitud, para escanear destino por destino: [{clave, nombre, entregas, productos, bultos,
    total, recogidas, faltan, guias, escaneadas, llegadas}]. v1.117.32: salen de las ENTREGAS del pedido (aún sin guías: las
    guías entran al escanearlas) y de las guías ya cargadas; guias: las cargadas que faltan escanear; escaneadas: las
    recogidas, con si se pueden quitar."""
    destinos = {}

    def destino(clave):
        return destinos.setdefault(clave, {'clave': clave, 'nombre': nombre_destino(clave), 'entregas': [],
                                           'productos': [], 'bultos': 0, 'total': 0, 'recogidas': 0, 'guias': [],
                                           'escaneadas': [], 'llegadas': []})
    for e in solicitud.entregas or []:
        d = destino(clave_ubigeo(e.get('ubigeo')))
        if e.get('direccion') and e['direccion'] not in d['entregas']:
            d['entregas'].append(e['direccion'])
            if e.get('ubigeo'):  # v1.117.33: para llenar la guía a mano con su punto de llegada
                d['llegadas'].append({'direccion': e['direccion'], 'ubigeo': e['ubigeo']})
        if e.get('producto') and e['producto'] not in d['productos']:
            d['productos'].append(e['producto'])
        d['bultos'] += e.get('bultos') or 0
    for g in solicitud.guias.select_related('estado', 'consolidado').order_by('departamento', 'provincia', 'serie',
                                                                             'numero', 'pk'):
        d = destino(clave_destino(g))
        d['total'] += 1
        if g.estado.codigo == 'ATENDIDO':
            d['guias'].append(g.numero_completo)
        else:
            d['recogidas'] += 1
            d['escaneadas'].append({'id': g.pk, 'numero': g.numero_completo, 'quitar': puede_quitarse(g)})
        if g.entrega_direccion and g.entrega_direccion not in d['entregas']:
            d['entregas'].append(g.entrega_direccion)
    for d in destinos.values():
        d['faltan'] = len(d['guias'])
    return sorted(destinos.values(), key=lambda d: (d['clave'] == '', d['nombre']))


def _error_destino(numero, va_a, destino):
    return ErrorOperador(f'La guía {numero} va a {va_a or "un destino sin definir"}, no a {nombre_destino(destino)}. '
                         f'Sepárela y escanéela en el destino {va_a or "que corresponde"}.')


def _validar_destino(guia, elegida, destino):
    """v1.117.31: el operador escanea por destino: la guía tiene que ir al destino que eligió. v1.117.32: si la guía
    todavía no dice a dónde va (SUNAT no respondió), toma el destino elegido (_poner_entrega)."""
    if elegida is None or destino in (None, '') or not guia.departamento or clave_destino(guia) == destino:
        return
    raise _error_destino(guia.numero_completo, guia.destino, destino)


def _validar_destino_lectura(lectura, elegida, destino):
    """Lo mismo con la guía que aún no está en Ceiba, con lo que se leyó de SUNAT (si respondió)."""
    datos = getattr(lectura, 'datos', None) if lectura is not None else None
    if elegida is None or destino in (None, '') or not datos or not datos.get('llegada_ubigeo'):
        return
    clave = clave_ubigeo(datos['llegada_ubigeo'])
    if clave and clave != destino:
        raise _error_destino(f'{datos.get("serie", "")}-{datos.get("numero", "")}', nombre_destino(clave), destino)


def _poner_entrega(guia, elegida, destino):
    """v1.117.32: la guía escaneada en el destino elegido: si su guía no dice a dónde va, queda en ese destino (para
    agruparla; su punto de llegada sigue pendiente hasta tener sus datos) y con la dirección de entrega del pedido."""
    if elegida is None:
        return
    cambios = []
    if not guia.departamento and destino:
        guia.departamento, _, guia.provincia = destino.partition('|')
        cambios += ['departamento', 'provincia']
    if not guia.entrega_direccion:
        clave = clave_destino(guia)
        entrega = next((e for e in elegida.entregas or [] if e.get('direccion') and clave
                        and clave_ubigeo(e.get('ubigeo')) == clave), None)
        if entrega is not None:
            guia.entrega_direccion = entrega['direccion'][:250]
            cambios.append('entrega_direccion')
    if cambios:
        guia.save(update_fields=cambios)


@transaction.atomic
def quitar_guia(guia, usuario=None, origen='PANTALLA'):
    """v1.117.32: quita la guía que se escaneó por error (de otro cliente, otro destino o repetida): sale de su
    solicitud, de su despacho en armado y de la cotización en borrador, y queda en la bitácora de la solicitud."""
    guia = GuiaCliente.objects.select_for_update(of=('self',)).select_related('estado', 'solicitud', 'consolidado').get(pk=guia.pk)
    if guia.guia_transportista_id:
        raise ErrorOperador(f'La guía {guia.numero_completo} ya tiene su guía transportista '
                            f'{guia.guia_transportista.serie}-{guia.guia_transportista.numero}: anúlela primero.')
    if not puede_quitarse(guia):
        raise ErrorOperador(f'La guía {guia.numero_completo} ya salió ({guia.estado.nombre}): no se puede quitar.')
    sol, grupo, numero = guia.solicitud, guia.consolidado, guia.numero_completo
    from core.sustentos import de
    de(guia).delete()
    guia.delete()
    _anular_si_vacio(grupo)
    if sol is not None:
        from .cotizacion import al_quitar_guia
        al_quitar_guia(sol, numero)
        BitacoraEstado.objects.create(solicitud=sol, de=sol.get_estado_display(), a=sol.get_estado_display(),
                                      usuario=_usuario(usuario), origen=origen,
                                      detalle=f'Guía {numero} quitada (escaneada por error)')
    return sol, numero


# ---------------------------------------------------------------- v1.117.33: guía llenada a mano
def _llegada_de(solicitud, destino, ubigeo='', direccion=''):
    """Punto de llegada de la guía llenada a mano: el ubigeo y la dirección escritos o, sin ubigeo, la ENTREGA del
    pedido en ese destino (la de esa dirección, o la única)."""
    ubigeo, direccion = re.sub(r'\D', '', ubigeo or ''), ' '.join((direccion or '').split())
    if not ubigeo:
        entregas = [e for e in solicitud.entregas or [] if e.get('ubigeo')
                    and (not destino or clave_ubigeo(e['ubigeo']) == destino)]
        elegida = next((e for e in entregas if direccion and e.get('direccion') == direccion), None) \
            or (entregas[0] if len(entregas) == 1 else None)
        if elegida is not None:
            ubigeo, direccion = elegida['ubigeo'], direccion or elegida.get('direccion', '')
    return ubigeo, direccion


def _numero_guia(serie, numero):
    """('T003', '15108') a partir de lo que se escribió (también «T003-00015108» en la serie)."""
    serie = re.sub(r'\s', '', serie or '').upper()
    numero = re.sub(r'\s', '', numero or '')
    if '-' in serie and not numero:
        serie, _, numero = serie.partition('-')
    if not re.fullmatch(r'[A-Z0-9]{4}', serie):
        raise ErrorOperador('La serie de la guía son 4 letras o números (por ejemplo T003 o EG01).')
    if not numero.isdigit() or not 0 < int(numero) < 10 ** 8:
        raise ErrorOperador('El número de la guía son solo dígitos, hasta 8 (por ejemplo 15108).')
    return serie, str(int(numero))


def _fecha_guia(valor):
    if not valor:
        return None
    if isinstance(valor, date):
        return valor
    try:
        return date.fromisoformat(str(valor)[:10])
    except ValueError:
        return _fecha_texto(str(valor))


def destino_de_grupo(guia):
    """v1.117.49: (departamento, provincia) del despacho al que va la guía: la guía remitente agrupa por los dos."""
    return guia.departamento, guia.provincia or guia.departamento


def _fuera_de_su_grupo(guia):
    """La guía está en un despacho abierto de otro destino (departamento o, v1.117.49, provincia)."""
    return bool(guia.consolidado_id and guia.consolidado.abierto and guia.departamento
                and (guia.consolidado.departamento, guia.consolidado.provincia) != destino_de_grupo(guia))


def _reubicar(guia):
    """Con su destino ya conocido, la guía sale del despacho en armado de otro destino."""
    if _fuera_de_su_grupo(guia):
        anterior = guia.consolidado
        guia.consolidado = None
        guia.save(update_fields=['consolidado'])
        _anular_si_vacio(anterior)


def _marcar_recogida(guia, solicitud, usuario, origen, detalle, latitud=None, longitud=None, ahora=None):
    """La guía queda recogida en el almacén del cliente (Confirmada, con hora y GPS)."""
    guia.solicitud = solicitud
    guia.recogida_en, guia.recogida_por = ahora, _usuario(usuario)
    guia.recojo_latitud, guia.recojo_longitud = _coord(latitud), _coord(longitud)
    guia.save(update_fields=['solicitud', 'recogida_en', 'recogida_por', 'recojo_latitud', 'recojo_longitud'])
    cambiar_estado(guia, 'CONFIRMADO', usuario, origen, detalle, latitud, longitud, ahora)
    asignar_grupo(guia)


@transaction.atomic
def registrar_guia_manual(usuario, solicitud, serie='', numero='', bultos=None, peso=None, destino=None,
                          emisor_ruc='', llegada_ubigeo='', llegada_direccion='', destinatario_doc='',
                          destinatario_nombre='', fecha_emision=None, latitud=None, longitud=None, ahora=None,
                          celular=False):
    """v1.117.33: la guía que no se puede escanear (sin QR, QR dañado o ilegible) se llena a mano con lo relevante de la
    guía impresa: serie y número, RUC del remitente (si no es el cliente), punto de llegada (la ENTREGA del pedido en
    el destino elegido u otra dirección con su ubigeo), bultos y peso; el destinatario y la fecha, si se leen. Entra a
    la solicitud con sus datos completos, como una escaneada.
    En el celular (celular=True) el operador la tiene en la mano: queda recogida (Confirmada) en el destino elegido.
    En el ERP queda por recoger si la solicitud sigue abierta, o recogida si ya se atendió.
    Si la guía ya estaba sin datos (escaneada cuando SUNAT no respondió), la completa. Devuelve (guía, creada)."""
    from decimal import InvalidOperation
    ahora = ahora or timezone.now()
    if solicitud is None:
        raise ErrorOperador('Elija la solicitud de recojo.')
    sol = _solicitud_elegida(solicitud) if celular else \
        SolicitudRecojo.objects.select_related('cliente').get(pk=solicitud.pk)
    if sol.estado == 'ANULADA':
        raise ErrorOperador(f'La solicitud {sol.numero} está anulada.')
    serie, numero = _numero_guia(serie, numero)
    ruc = re.sub(r'\D', '', emisor_ruc or '') or sol.cliente.numero_doc
    if len(ruc) != 11:
        raise ErrorOperador('El RUC del remitente son 11 dígitos (déjelo vacío si la guía es del cliente).')
    try:
        bultos = int(str(bultos or 0).strip() or 0)
        peso = Decimal(str(peso or '0').strip().replace(',', '.') or '0')
    except (ValueError, InvalidOperation):
        raise ErrorOperador('Revise los bultos y el peso: solo números.')
    if bultos <= 0 or peso <= 0:
        raise ErrorOperador('Indique los bultos y el peso (kg) que dice la guía.')
    guia = GuiaCliente.objects.select_for_update(of=('self',)).select_related('estado', 'solicitud') \
        .filter(emisor_ruc=ruc, tipo='09', serie=serie, numero=numero).first()
    if not destino and guia is not None and guia.departamento:  # ya escaneada en su destino
        destino = clave_destino(guia)
    ubigeo, direccion = _llegada_de(sol, destino, llegada_ubigeo, llegada_direccion)
    if not direccion:
        raise ErrorOperador('Falta el punto de llegada: elija la entrega del pedido o escriba la dirección a donde va '
                            'la guía, con su ubigeo.')
    if not (len(ubigeo) == 6 and ubigeo.isdigit()):
        raise ErrorOperador('Falta el ubigeo de llegada (6 dígitos, por ejemplo 200101): esa dirección no está en el '
                            'pedido.')
    clave = clave_ubigeo(ubigeo)
    if not clave:
        raise ErrorOperador(f'El ubigeo {ubigeo} no está en el catálogo del INEI.')
    if destino and clave != destino:
        raise _error_destino(f'{serie}-{numero}', nombre_destino(clave), destino)
    remitente = sol.cliente if ruc == sol.cliente.numero_doc else _tercero_por_ruc(ruc)
    if sol.estado == 'ASIGNADO':
        error = _de_otra_solicitud(None, remitente, sol) if remitente is not None else None
        if error:
            raise error
    recogida = celular or sol.estado == 'ATENDIDO'
    creada = guia is None
    if guia is not None:
        if guia.solicitud_id and guia.solicitud_id != sol.pk:
            raise ErrorOperador(f'La guía {guia.numero_completo} ya está en la solicitud {guia.solicitud.numero}.')
        if recogida and _posicion(guia.estado.codigo) >= _posicion('CONFIRMADO'):
            raise _ya_recogida(guia)
        if guia.datos_completos and not recogida:
            raise ErrorOperador(f'La guía {guia.numero_completo} ya está en la solicitud con sus datos.')
        if guia.datos_completos:
            _validar_destino(guia, sol, destino)
    else:
        guia = GuiaCliente(cliente=sol.cliente, solicitud=sol, emisor_ruc=ruc, tipo='09', serie=serie, numero=numero,
                           origen_datos='MANUAL', datos_completos=False)
    if not guia.datos_completos:
        guia.emisor_nombre = guia.emisor_nombre or (remitente.nombre[:200] if remitente is not None else '')
        guia.fecha_emision = _fecha_guia(fecha_emision) or guia.fecha_emision
        guia.partida_ubigeo = guia.partida_ubigeo or sol.almacen_ubigeo
        guia.partida_direccion = guia.partida_direccion or sol.almacen[:250]
        guia.llegada_ubigeo, guia.llegada_direccion = ubigeo, direccion[:250]
        doc = re.sub(r'\D', '', destinatario_doc or '')[:15]
        if doc:
            guia.destinatario_doc, guia.destinatario_tipo_doc = doc, '6' if len(doc) == 11 else '1'
        guia.destinatario_nombre = ' '.join((destinatario_nombre or '').split())[:200] or guia.destinatario_nombre
        guia.bultos, guia.peso, guia.unidad_peso = bultos, peso, 'KGM'
        guia.departamento = guia.provincia = ''
        guia.poner_destino()
        guia.datos_completos = True
        if guia.origen_datos in ('QR', 'LISTA'):
            guia.origen_datos = 'MANUAL'
        _proponer_operador(guia)
        en_pedido = next((e for e in sol.entregas or [] if e.get('direccion') == direccion), None)
        if en_pedido is not None and not guia.entrega_direccion:
            guia.entrega_direccion = direccion[:250]
        guia.solicitud = guia.solicitud or sol
        donde = 'en el celular' if celular else 'en la solicitud'
        if creada:
            cambiar_estado(guia, EstadoLogistico.el_inicial().codigo, usuario, 'PANTALLA',
                           f'Guía llenada a mano {donde} (solicitud {sol.numero})', latitud, longitud, ahora)
        else:
            guia.save()
            BitacoraEstado.objects.create(guia=guia, de=guia.estado.nombre, a=guia.estado.nombre, estado=guia.estado,
                                          usuario=_usuario(usuario), origen='PANTALLA',
                                          detalle=f'Datos llenados a mano {donde}: llegada a {guia.destino}')
            _reubicar(guia)
        asignar_grupo(guia)
        _a_cotizacion(guia)
    _poner_entrega(guia, sol, destino)
    if recogida:
        _marcar_recogida(guia, sol, usuario, 'PANTALLA', 'Recojo en el almacén del cliente (guía llenada a mano)'
                         if celular else 'Guía llenada a mano después del recojo', latitud, longitud, ahora)
    return guia, creada



# ---------------------------------------------------------------- v1.117.45: recojo sin guía del cliente
SIN_GUIA = 'SG'  # tipo y serie de la carga recogida sin guía del cliente (SG-1, SG-2… por cliente)


def pendientes_de_guia(guias):
    """Las cargas sin guía del cliente que aún no tienen nuestra guía transportista del recojo."""
    return [g.numero_completo for g in guias if g.tipo == SIN_GUIA and not g.guia_transportista_id]


def contenido_de(guia):
    """Lo que se recogió sin guía («cajas de mochilas»), en mayúsculas."""
    return ((guia.items or [{}])[0].get('descripcion') or 'MERCADERÍA').strip().upper()


def documento_de(guia):
    """(tipo, número, RUC) del documento que ampara la guía del cliente en la guía del despacho: su guía remitente,
    o la carga sin guía del cliente, nuestra guía transportista del recojo."""
    if guia.tipo == SIN_GUIA and guia.guia_transportista_id:
        from core.models import Empresa
        gt = guia.guia_transportista
        return '31', f'{gt.serie}-{gt.numero}', Empresa.actual().ruc
    return '09', guia.numero_completo, guia.emisor_ruc


@transaction.atomic
def recoger_sin_guia(usuario, solicitud, bultos=None, peso=None, contenido='', destino=None, llegada_ubigeo='',
                     llegada_direccion='', latitud=None, longitud=None, ahora=None, id_local='', celular=True):
    """v1.117.45: el cliente entrega la carga sin su guía remitente. El operador la recoge igual con sus bultos, peso,
    qué es y a dónde va: queda «SG-n» (recogida, pendiente de la guía del cliente) en la solicitud, su despacho y su
    cotización. La guía la emitimos nosotros: la guía transportista del recojo (sin guía del cliente relacionada), que
    luego ampara la carga en la guía del despacho. Si el cliente envía su guía después, se amarra (amarrar_guia)."""
    from decimal import InvalidOperation
    ahora = ahora or timezone.now()
    if solicitud is None:
        raise ErrorOperador('Elija la solicitud de recojo.')
    sol = _solicitud_elegida(solicitud) if celular else \
        SolicitudRecojo.objects.select_related('cliente').get(pk=solicitud.pk)
    if sol.estado == 'ANULADA':
        raise ErrorOperador(f'La solicitud {sol.numero} está anulada.')
    marca = f'{SIN_GUIA}:{id_local}' if id_local else ''
    if marca:  # el celular reintentó sin señal: ya quedó registrada
        previa = GuiaCliente.objects.filter(tipo=SIN_GUIA, qr_texto=marca).first()
        if previa is not None:
            raise ErrorOperador(f'La carga {previa.numero_completo} ya quedó registrada.', repetida=True)
    try:
        bultos = int(str(bultos or 0).strip() or 0)
        peso = Decimal(str(peso or '0').strip().replace(',', '.') or '0')
    except (ValueError, InvalidOperation):
        raise ErrorOperador('Revise los bultos y el peso: solo números.')
    if bultos <= 0 or peso <= 0:
        raise ErrorOperador('Indique los bultos y el peso (kg) de la carga.')
    contenido = ' '.join((contenido or '').split())[:250]
    if len(contenido) < 3:
        raise ErrorOperador('Escriba qué se recoge (por ejemplo «cajas de mochilas»).')
    ubigeo, direccion = _llegada_de(sol, destino, llegada_ubigeo, llegada_direccion)
    if not direccion:
        raise ErrorOperador('Falta a dónde va: elija la entrega del pedido o escriba la dirección con su ubigeo.')
    if not (len(ubigeo) == 6 and ubigeo.isdigit()):
        raise ErrorOperador('Falta el ubigeo de llegada (6 dígitos, por ejemplo 200101): esa dirección no está en el '
                            'pedido.')
    clave = clave_ubigeo(ubigeo)
    if not clave:
        raise ErrorOperador(f'El ubigeo {ubigeo} no está en el catálogo del INEI.')
    if destino and clave != destino:
        raise ErrorOperador(f'Esa dirección es de {nombre_destino(clave)}, no de {nombre_destino(destino)}: '
                            f'recoja la carga en el destino que corresponde.')
    ruc = sol.cliente.numero_doc
    usados = GuiaCliente.objects.filter(emisor_ruc=ruc, tipo=SIN_GUIA).values_list('numero', flat=True)
    numero = str(max([int(n) for n in usados if str(n).isdigit()] or [0]) + 1)
    guia = GuiaCliente(cliente=sol.cliente, solicitud=sol, emisor_ruc=ruc, emisor_nombre=sol.cliente.nombre[:200],
                       tipo=SIN_GUIA, serie=SIN_GUIA, numero=numero, origen_datos='MANUAL', datos_completos=True,
                       qr_texto=marca, partida_ubigeo=sol.almacen_ubigeo, partida_direccion=sol.almacen[:250],
                       llegada_ubigeo=ubigeo, llegada_direccion=direccion[:250], bultos=bultos, peso=peso,
                       unidad_peso='KGM', items=[{'descripcion': contenido, 'cantidad': str(bultos),
                                                  'unidad': 'BULTOS'}],
                       # v1.117.59: la llegada la escribió quien recogió: queda confirmada
                       grt_llegada_confirmada_en=ahora or timezone.now(), grt_llegada_confirmada_por=_usuario(usuario))
    guia.poner_destino()
    _proponer_operador(guia)
    if next((e for e in sol.entregas or [] if e.get('direccion') == direccion), None) is not None:
        guia.entrega_direccion = direccion[:250]
    donde = 'en el celular' if celular else 'en la solicitud'
    cambiar_estado(guia, EstadoLogistico.el_inicial().codigo, usuario, 'PANTALLA',
                   f'Carga recogida sin guía del cliente {donde} (solicitud {sol.numero}): {contenido}', latitud,
                   longitud, ahora)
    asignar_grupo(guia)
    _a_cotizacion(guia)
    _poner_entrega(guia, sol, destino)
    _marcar_recogida(guia, sol, usuario, 'PANTALLA', 'Recojo en el almacén del cliente sin su guía (pendiente)',
                     latitud, longitud, ahora)
    BitacoraEstado.objects.create(solicitud=sol, de=sol.get_estado_display(), a=sol.get_estado_display(),
                                  usuario=_usuario(usuario), origen='PANTALLA',
                                  detalle=f'Carga {guia.numero_completo} recogida sin guía del cliente ({bultos} '
                                          f'bulto(s) · {contenido}): se emite nuestra guía transportista')
    return guia


@transaction.atomic
def amarrar_guia(carga, usuario=None, serie='', numero='', emisor_ruc=''):
    """v1.117.45: la guía que el cliente envió después se amarra a la carga recogida sin guía (SG-n): la carga toma su
    serie y número (y sus datos, si la guía ya llegó por correo, que deja de estar aparte). Sigue con sus bultos, su
    estado, su despacho y su bitácora. Devuelve la guía."""
    guia = GuiaCliente.objects.select_for_update(of=('self',)).select_related('estado', 'solicitud', 'cliente') \
        .get(pk=carga.pk)
    if guia.tipo != SIN_GUIA:
        raise ErrorOperador(f'La guía {guia.numero_completo} ya tiene su número.')
    serie, numero = _numero_guia(serie, numero)
    ruc = re.sub(r'\D', '', emisor_ruc or '') or guia.cliente.numero_doc
    if len(ruc) != 11:
        raise ErrorOperador('El RUC del remitente son 11 dígitos (déjelo vacío si la guía es del cliente).')
    anterior, sol = guia.numero_completo, guia.solicitud
    otra = GuiaCliente.objects.select_for_update(of=('self',)).select_related('estado', 'solicitud') \
        .filter(emisor_ruc=ruc, tipo='09', serie=serie, numero=numero).first()
    if otra is None and not emisor_ruc and sol is not None:  # la de otro remitente que ya está en la solicitud
        otra = GuiaCliente.objects.select_for_update(of=('self',)).select_related('estado', 'solicitud')             .filter(solicitud=sol, tipo='09', serie=serie, numero=numero).first()
        ruc = otra.emisor_ruc if otra is not None else ruc
    if otra is not None:  # ya llegó por correo (o se cargó su XML/PDF): sus datos pasan a la carga
        if otra.solicitud_id and otra.solicitud_id != guia.solicitud_id:
            raise ErrorOperador(f'La guía {otra.numero_completo} es de otra solicitud ({otra.solicitud.numero}).')
        if otra.guia_transportista_id or _posicion(otra.estado.codigo) >= _posicion('CONFIRMADO'):
            raise ErrorOperador(f'La guía {otra.numero_completo} ya se recogió aparte: no es la de esta carga.')
        if otra.datos_completos:
            for campo in ('emisor_nombre', 'fecha_emision', 'fecha_traslado', 'motivo_traslado',
                          'destinatario_tipo_doc', 'destinatario_doc', 'destinatario_nombre', 'items'):
                setattr(guia, campo, getattr(otra, campo))
            if otra.llegada_ubigeo and otra.llegada_direccion:  # a donde dice la guía
                guia.llegada_ubigeo, guia.llegada_direccion = otra.llegada_ubigeo, otra.llegada_direccion
                guia.departamento = guia.provincia = ''
                guia.poner_destino()
        guia.origen_datos = otra.origen_datos
        guia.entrega_direccion = guia.entrega_direccion or otra.entrega_direccion
        qr, grupo, numero_otra = otra.qr_texto, otra.consolidado, otra.numero_completo
        BitacoraEstado.objects.filter(guia=otra).update(guia=guia)
        from core.sustentos import de
        de(otra).update(object_id=guia.pk)
        otra.delete()
        _anular_si_vacio(grupo)
        if sol is not None:
            from .cotizacion import al_quitar_guia
            al_quitar_guia(sol, numero_otra)
    else:
        qr = ''
        if ruc != guia.cliente.numero_doc:
            remitente = _tercero_por_ruc(ruc)
            guia.emisor_nombre = remitente.nombre[:200] if remitente is not None else ''
    guia.tipo, guia.serie, guia.numero, guia.emisor_ruc, guia.qr_texto = '09', serie, numero, ruc, qr
    guia.save()
    from .cotizacion import al_renombrar
    al_renombrar(guia, anterior)
    _reubicar(guia)
    asignar_grupo(guia)
    _a_cotizacion(guia)
    detalle = f'Guía del cliente {guia.numero_completo} amarrada a la carga {anterior} recogida sin guía'
    BitacoraEstado.objects.create(guia=guia, de=guia.estado.nombre, a=guia.estado.nombre, estado=guia.estado,
                                  usuario=_usuario(usuario), origen='PANTALLA', detalle=detalle)
    if sol is not None:
        BitacoraEstado.objects.create(solicitud=sol, de=sol.get_estado_display(), a=sol.get_estado_display(),
                                      usuario=_usuario(usuario), origen='PANTALLA', detalle=detalle)
    return guia


def _bultos(valor):
    """v1.117.35: los bultos (paquetes) que el operador digita al escanear: un entero mayor que 0, o None si no vino."""
    if valor in (None, ''):
        return None
    texto = str(valor).strip()
    if not texto.isdigit() or int(texto) < 1 or int(texto) > 99999:
        raise ErrorOperador('Indique cuántos bultos o paquetes tiene la guía (un número mayor que 0).')
    return int(texto)


@transaction.atomic
def asignar_solicitud(solicitud, operador=None, fecha=None, usuario=None):
    """v1.117.35: logística asigna el operador de recojo y la fecha del recojo (sugerida: la pedida o el día en que
    llegó el correo). Queda en la bitácora."""
    sol = SolicitudRecojo.objects.select_for_update(of=('self',)).select_related('ruta').get(pk=solicitud.pk)
    if sol.estado != 'ASIGNADO':
        raise ErrorOperador(f'La solicitud {sol.numero} ya no está por recoger ({sol.get_estado_display()}).')
    fecha = fecha or sol.fecha_recojo or timezone.localdate(sol.creado)
    if sol.ruta_id and sol.ruta.fecha != fecha:
        raise ErrorOperador(f'{sol.numero} ya está en la ruta {sol.ruta.numero} del {sol.ruta.fecha:%d/%m/%Y}: '
                            f'quítela de esa ruta para cambiar la fecha del recojo.')
    sol.operador, sol.fecha_recojo = operador, fecha
    sol.save(update_fields=['operador', 'fecha_recojo'])
    quien = (operador.get_full_name() or operador.username) if operador else 'cualquier operador'
    BitacoraEstado.objects.create(solicitud=sol, de=sol.get_estado_display(), a=sol.get_estado_display(),
                                  usuario=_usuario(usuario), origen='PANTALLA',
                                  detalle=f'Asignada a {quien} · recojo el {fecha:%d/%m/%Y}'[:250])
    return sol


# ---------------------------------------------------------------- v1.117.35: guías de la agencia (seguimiento)
GUIA_AGENCIA = 'Guía de la agencia'
DOCS_AGENCIA = (GUIA_AGENCIA, 'Guía de envío de la agencia', 'Documento del transportista')


def solicitudes_de_despacho(grupo):
    """Las solicitudes de recojo que amarra el despacho (las de sus guías)."""
    return list(SolicitudRecojo.objects.filter(guias__consolidado=grupo).distinct().select_related('cliente')
                .order_by('numero'))


def guias_agencia(grupo):
    """Los documentos de la agencia adjuntos al despacho (guía de la agencia, guía de envío, documento del
    transportista): solo para seguimiento."""
    from core.sustentos import de
    return [s for s in de(grupo).order_by('creado', 'pk') if s.descripcion.startswith(DOCS_AGENCIA)]


def guias_agencia_de_solicitud(sol):
    """[(despacho, documento)] de la agencia de los despachos que llevan guías de la solicitud."""
    return [(c, s) for c in Consolidado.objects.filter(guias__solicitud=sol).distinct().order_by('pk')
            for s in guias_agencia(c)]


@transaction.atomic
def adjuntar_guia_agencia(grupo, archivo, usuario=None, numero=''):
    """v1.117.35: la guía de la agencia (PDF o foto) se adjunta al despacho solo para darle seguimiento: no pide
    confirmar el grupo, no se lee y no cambia el estado de las guías. Queda en la bitácora de las solicitudes que el
    despacho amarra."""
    from core.sustentos import ErrorSustento, adjuntar
    if grupo.estado == 'ANULADO':
        raise ErrorOperador(f'El despacho {grupo.numero} está anulado.')
    if archivo is None:
        raise ErrorOperador('Adjunte el PDF o la foto de la guía de la agencia.')
    numero = ' '.join((numero or '').split()).upper()[:30]
    sols = solicitudes_de_despacho(grupo)
    nombre = f'{GUIA_AGENCIA} {numero}'.strip()
    try:
        doc = adjuntar(grupo, archivo, _usuario(usuario),
                       (nombre + (f' · {", ".join(s.numero for s in sols)}' if sols else ''))[:200])
    except ErrorSustento as exc:
        raise ErrorOperador(str(exc))
    for sol in sols:
        BitacoraEstado.objects.create(solicitud=sol, de=sol.get_estado_display(), a=sol.get_estado_display(),
                                      usuario=_usuario(usuario), origen='PANTALLA',
                                      detalle=f'{nombre} adjunta en el despacho {grupo.numero} ({grupo.destino})'[:250])
    return doc, sols


def _cargas(valor):
    """v1.117.59: la carga que el operador registra al recoger la guía: [{'tipo', 'cantidad'}] desde el JSON del
    celular (varios tipos por guía: sacos / paquetes, cajas, toppers). Un tipo repetido se suma. [] si no vino."""
    if valor in (None, '', '[]'):
        return []
    if isinstance(valor, str):
        try:
            valor = json.loads(valor)
        except ValueError:
            raise ErrorOperador('No se pudo leer la carga: vuelva a llenarla.')
    if not isinstance(valor, list):
        raise ErrorOperador('No se pudo leer la carga: vuelva a llenarla.')
    tipos, suma = dict(TIPOS_CARGA), {}
    for fila in valor:
        fila = fila if isinstance(fila, dict) else {}
        tipo = str(fila.get('tipo') or '').strip().upper()
        if tipo not in tipos:
            raise ErrorOperador(f'Elija el tipo de carga: {", ".join(n.lower() for n in tipos.values())}.')
        texto = str(fila.get('cantidad') or '').strip()
        if not texto.isdigit() or not 1 <= int(texto) <= 99999:
            raise ErrorOperador(f'Indique cuántos {tipos[tipo].lower()} son (un número mayor que 0).')
        suma[tipo] = suma.get(tipo, 0) + int(texto)
    return [{'tipo': t, 'cantidad': n} for t, n in suma.items()]


def _peso(valor):
    """v1.117.59: el peso en kg que el operador confirma (sugerido: el de la guía del cliente), o None si no vino."""
    if valor in (None, ''):
        return None
    try:
        peso = Decimal(str(valor).strip().replace(',', '.'))
    except ArithmeticError:
        raise ErrorOperador('El peso no es un número (por ejemplo 12.5).')
    if not peso.is_finite() or peso <= 0 or peso > 999999:
        raise ErrorOperador('Indique el peso en kilos (un número mayor que 0).')
    return peso.quantize(Decimal('0.001'))


def poner_llegada_grt(guia, ubigeo='', direccion='', usuario=None, confirmar=False, ahora=None):
    """v1.117.59: el punto de llegada de la guía transportista de esta guía. Lo sugiere la guía del cliente; el
    operador o administración lo edita, y la guía transportista solo se emite cuando alguien confirma que es correcto."""
    if guia.guia_transportista_id:
        raise ErrorOperador(f'La guía {guia.numero_completo} ya tiene su guía transportista: su punto de llegada ya no '
                            f'se cambia.')
    actual_u, actual_d = guia.llegada_grt
    ubigeo = (ubigeo or '').strip() or actual_u
    direccion = ' '.join((direccion or '').split()) or actual_d
    if not direccion:
        raise ErrorOperador(f'Escriba la dirección de llegada de la guía {guia.numero_completo}.')
    if not ubigeo:
        raise ErrorOperador(f'Indique el ubigeo de llegada de la guía {guia.numero_completo} (6 números, por ejemplo '
                            f'150115).')
    ubigeo = _ubigeo_valido(ubigeo)
    cambio = (ubigeo, direccion[:250]) != (actual_u, actual_d)
    if not cambio and not confirmar:
        return guia
    guia.grt_llegada_ubigeo, guia.grt_llegada_direccion = ubigeo, direccion[:250]
    campos = ['grt_llegada_ubigeo', 'grt_llegada_direccion']
    if confirmar:
        guia.grt_llegada_confirmada_en, guia.grt_llegada_confirmada_por = ahora or timezone.now(), _usuario(usuario)
        campos += ['grt_llegada_confirmada_en', 'grt_llegada_confirmada_por']
    guia.save(update_fields=campos)
    from core import ubigeo as tabla
    fila = tabla.tabla().get(ubigeo)
    lugar = f' ({fila[2]} - {fila[1]} - {fila[0]})' if fila else ''
    accion = ('confirmada y editada' if cambio else 'confirmada') if confirmar else 'editada'
    BitacoraEstado.objects.create(
        guia=guia, de=guia.estado.nombre, a=guia.estado.nombre, estado=guia.estado, usuario=_usuario(usuario),
        origen='PANTALLA', detalle=f'Llegada de la guía transportista {accion}: {direccion}{lugar}'[:250])
    return guia


def lugar_ubigeo(ubigeo):
    """«La Victoria - Lima - Lima» del ubigeo, o ''."""
    from core import ubigeo as tabla
    fila = tabla.tabla().get(ubigeo or '')
    return f'{fila[2]} - {fila[1]} - {fila[0]}' if fila else ''


def _emitir_al_recoger(guia, solicitud, usuario):
    """v1.117.59: con el punto de llegada confirmado, la guía transportista de la guía se emite en el mismo recojo,
    con el vehículo y el conductor de la ruta. Si falta algo, el recojo igual queda y la guía transportista espera en
    la solicitud. Devuelve (guía transportista o None, motivo)."""
    if not guia.llegada_grt_confirmada or guia.guia_transportista_id or solicitud is None:
        return None, ''
    try:
        with transaction.atomic():
            return emitir_transportista_recojo(solicitud, usuario, guias=[guia])[0], ''
    except ErrorOperador as exc:
        return None, str(exc)


@transaction.atomic
def registrar_recojo(usuario, qr='', guia_id=None, latitud=None, longitud=None, ahora=None, solicitud=None,
                     destino=None, bultos=None, cargas=None, peso=None, llegada=None):
    """El operador escanea el QR de la guía en el almacén del cliente: esa guía queda Confirmada con hora y GPS.
    v1.117.20: guía por guía; la solicitud pasa a Atendido cuando se escanea la última de sus guías (o cuando el
    operador termina el recojo aunque falte alguna: terminar_recojo).
    v1.117.27: con la solicitud elegida en el celular, la guía entra a esa solicitud (una solicitud tiene varias
    guías) y la solicitud no se cierra sola: se cierra cuando el operador toca «Finalizar».
    v1.117.59: cargas (varios tipos por guía), peso (sugerido el de la guía, editable) y llegada ({'ubigeo',
    'direccion', 'confirmada'}): con la llegada confirmada se emite en el acto la guía transportista de esta guía."""
    ahora = ahora or timezone.now()
    cargas = _cargas(cargas)
    bultos = sum(c['cantidad'] for c in cargas) if cargas else _bultos(bultos)  # v1.117.35 / v1.117.59
    peso = _peso(peso)
    elegida = _solicitud_elegida(solicitud)
    # v1.117.32: las guías entran a la solicitud al escanearlas; SUNAT se consulta sin hacer esperar al operador
    with lector_qr.espera_sunat(lector_qr.TIEMPO_ESCANEO if elegida is not None else None):
        guia, lectura, origen = _guia_de_qr(qr, guia_id, permitir_nueva=True, usuario=usuario)
    if guia is None:
        cliente = _tercero_por_ruc(lectura.ruc)
        error = _de_otra_solicitud(None, cliente, elegida)
        if error:
            raise error
        _validar_destino_lectura(lectura, elegida, destino)
        solicitud = elegida or (_solicitud_para(cliente, usuario) if cliente else _solicitud_para(None, usuario))
        if solicitud is None:
            raise ErrorOperador('No hay una solicitud de recojo abierta para esta guía. Avise a logística.')
        guia = _guia_desde_qr(lectura, cliente or solicitud.cliente, solicitud, usuario)
        cambiar_estado(guia, EstadoLogistico.el_inicial().codigo, usuario, 'ESCANEO',
                       'Guía creada al escanear su QR' + (' (datos de SUNAT)' if guia.datos_completos else
                                                          ' (datos pendientes)'),
                       latitud, longitud, ahora)
        _guardar_documento_sunat(guia, getattr(lectura, 'datos', None), usuario)
        _a_cotizacion(guia)
    elif lectura is not None and not guia.qr_texto:
        guia.qr_texto = lectura.texto
        guia.save(update_fields=['qr_texto'])
    if _posicion(guia.estado.codigo) >= _posicion('CONFIRMADO'):
        raise _ya_recogida(guia)
    error = _de_otra_solicitud(guia, None, elegida)
    if error:
        raise error
    _validar_destino(guia, elegida, destino)
    _poner_entrega(guia, elegida, destino)
    solicitud = guia.solicitud if guia.solicitud_id else (elegida or _solicitud_para(guia, usuario))
    campos = []
    if bultos:
        guia.bultos = bultos
        campos.append('bultos')
    if cargas:
        guia.cargas = cargas
        campos.append('cargas')
    if peso is not None:
        guia.peso, guia.unidad_peso = peso, 'KGM'
        campos += ['peso', 'unidad_peso']
    if campos:
        guia.save(update_fields=campos)
    _marcar_recogida(guia, solicitud, usuario, origen, 'Recojo en el almacén del cliente'
                     + (f' · {guia.texto_cargas}' if cargas else f' · {bultos} bulto(s)' if bultos else '')
                     + (f' · {peso} kg' if peso is not None else ''), latitud, longitud, ahora)
    if bultos or peso is not None:
        _a_cotizacion(guia)  # su línea de la cotización en borrador lleva los bultos
    guia.grt_emitida, guia.grt_pendiente = None, ''
    if llegada and (llegada.get('confirmada') or llegada.get('ubigeo') or llegada.get('direccion')):
        # v1.117.59: el punto de llegada de su guía transportista, confirmado o editado en el celular
        poner_llegada_grt(guia, llegada.get('ubigeo', ''), llegada.get('direccion', ''), usuario,
                          bool(llegada.get('confirmada')), ahora)
        guia.grt_emitida, guia.grt_pendiente = _emitir_al_recoger(guia, solicitud, usuario)
    if elegida is None and solicitud is not None and solicitud.estado == 'ASIGNADO' and not faltan_recoger(solicitud):
        _cerrar_solicitud(solicitud, usuario, origen, f'Recojo completo: última guía {guia.numero_completo}',
                          latitud, longitud, ahora)
    return guia


@transaction.atomic
def terminar_recojo(usuario, solicitud, latitud=None, longitud=None, ahora=None, origen='PANTALLA'):
    """v1.117.20: el operador cierra el recojo aunque falten guías por escanear (el bulto no estaba). La solicitud pasa
    a Atendido y cada guía que faltó queda en la bitácora como «sin escanear» (sigue en Atendido, no se recogió)."""
    ahora = ahora or timezone.now()
    solicitud = SolicitudRecojo.objects.select_for_update().get(pk=solicitud.pk)
    if solicitud.estado != 'ASIGNADO':
        raise ErrorOperador(f'La solicitud {solicitud.numero} ya no está por recoger '
                            f'({solicitud.get_estado_display()}).', repetida=solicitud.estado == 'ATENDIDO')
    faltan = faltan_recoger(solicitud)
    if len(faltan) == solicitud.guias.count():  # v1.117.27: también sin ninguna guía cargada
        raise ErrorOperador('Todavía no se escaneó ninguna guía de esta solicitud. Escanee al menos una o avise a '
                            'logística.')
    for g in faltan:
        BitacoraEstado.objects.create(guia=g, de=g.estado.nombre, a=g.estado.nombre, estado=g.estado,
                                      usuario=_usuario(usuario), fecha=ahora, origen=origen,
                                      detalle=f'Sin escanear: no se recogió al terminar el recojo de {solicitud.numero}',
                                      latitud=_coord(latitud), longitud=_coord(longitud))
    detalle = 'Recojo terminado' + (f'; sin escanear: {", ".join(g.numero_completo for g in faltan)}' if faltan else '')
    _cerrar_solicitud(solicitud, usuario, origen, detalle, latitud, longitud, ahora)
    return solicitud, faltan


def recojo_abierto(solicitud):
    """Para el celular: la solicitud a medio recoger (número, cuántas faltan y cuáles) o None."""
    if solicitud is None or solicitud.estado != 'ASIGNADO':
        return None
    faltan = faltan_recoger(solicitud)
    if not faltan:
        return None
    return {'solicitud': solicitud.pk, 'numero': solicitud.numero, 'faltan': len(faltan),
            'guias': [g.numero_completo for g in faltan[:10]], 'total': solicitud.guias.count()}


def avance_recojo(solicitud):
    """v1.117.27: para el celular, el avance de la solicitud elegida: cuántas guías se escanearon y cuáles faltan (de
    las que llegaron por XML). None si ya no está por recoger."""
    if solicitud is None or solicitud.estado != 'ASIGNADO':
        return None
    faltan = faltan_recoger(solicitud)
    total = solicitud.guias.count()
    return {'solicitud': solicitud.pk, 'numero': solicitud.numero, 'cliente': solicitud.cliente.nombre,
            'total': total, 'recogidas': total - len(faltan), 'faltan': len(faltan),
            'guias': [g.numero_completo for g in faltan[:10]], 'destinos': destinos_de(solicitud)}


def texto_avance(solicitud):
    """«SR-000013: 2 guías escaneadas · faltan T001-533» (la solicitud sigue abierta hasta «Finalizar»)."""
    a = avance_recojo(solicitud)
    if a is None:
        return progreso_recojo(solicitud)
    texto = f'{a["numero"]}: {a["recogidas"]} guía{"s" if a["recogidas"] != 1 else ""} escaneada' \
            f'{"s" if a["recogidas"] != 1 else ""}'
    if a['faltan']:
        nombres = a['guias'][:4] + ([f'y {a["faltan"] - 4} más'] if a['faltan'] > 4 else [])
        texto += f' · faltan {", ".join(nombres)}'
    return texto


def solicitudes_por_recoger(usuario, hoy=None):
    """v1.117.27: lo primero que ve el operador en el celular: las solicitudes de recojo por atender, en el orden de
    su ruta (luego las de su nombre, las de otras rutas y las sueltas), cada una con sus guías.
    v1.117.48: también las que él recogió hoy (o las de su ruta de hoy), que siguen en la lista con el estado
    «Recepcionado» en vez de desaparecer; las por recoger dicen «En espera»."""
    from django.db.models import Case, IntegerField, Value, When

    from . import rutas as rr
    hoy = hoy or timezone.localdate()
    por_recoger = Q(estado='ASIGNADO', observaciones='') & (
        Q(operador=usuario) | Q(operador__isnull=True) | Q(ruta__operador=usuario))
    recogidas_hoy = Q(estado='ATENDIDO') & (
        (Q(atendida_en__date=hoy) & (Q(operador=usuario) | Q(atendida_por=usuario) | Q(ruta__operador=usuario)))
        | Q(ruta__operador=usuario, ruta__fecha=hoy))
    qs = SolicitudRecojo.objects.filter(por_recoger | recogidas_hoy) \
        .select_related('cliente', 'ruta').annotate(mia=Case(
            When(ruta__operador=usuario, then=Value(0)), When(operador=usuario, then=Value(1)),
            When(ruta__isnull=False, then=Value(2)), default=Value(3), output_field=IntegerField())) \
        .order_by('mia', F('ruta').asc(nulls_last=True), 'orden_ruta', 'creado')
    perfiles = {p.tercero_id: p for p in ClienteLogistico.objects.all()}
    lista = []
    for sol in qs[:MAX_LISTA]:
        d = rr.detalle(sol, perfiles.get(sol.cliente_id))
        a = avance_recojo(sol) or recepcionada(sol)
        if sol.ruta_id is None:
            parada = ''
        elif sol.ruta.operador_id == getattr(usuario, 'pk', None):
            parada = f'Parada {sol.orden_ruta}'
        else:
            parada = f'{sol.ruta.numero} · parada {sol.orden_ruta}'
        lista.append({**a, 'parada': parada, 'almacen': sol.almacen or '', 'distrito': d['distrito'] or '',
                      'contacto': sol.contacto or '', 'bultos': d['bultos']})
    return lista


def recepcionada(solicitud):
    """v1.117.48: para el celular, la solicitud ya recogida: cuántas guías se recogieron y a qué hora."""
    faltan = len(faltan_recoger(solicitud))
    total = solicitud.guias.count()
    hora = timezone.localtime(solicitud.atendida_en).strftime('%H:%M') if solicitud.atendida_en else ''
    return {'solicitud': solicitud.pk, 'numero': solicitud.numero, 'cliente': solicitud.cliente.nombre,
            'total': total, 'recogidas': total - faltan, 'faltan': 0, 'guias': [], 'destinos': [],
            'recepcionada': True, 'hora': hora, 'sin_escanear': faltan}


def solicitud_en_recojo(usuario):
    """La solicitud que el operador está recogiendo: la última con alguna guía ya escaneada y otras por escanear."""
    ultima = GuiaCliente.objects.filter(solicitud__estado='ASIGNADO', estado__codigo='CONFIRMADO') \
        .filter(Q(solicitud__operador=usuario) | Q(solicitud__operador__isnull=True)) \
        .select_related('solicitud').order_by('-recogida_en', '-pk').first()
    return ultima.solicitud if ultima else None


# ---------------------------------------------------------------- planificación por destino
def asignar_grupo(guia):
    """La guía con destino conocido (desde su XML, antes del recojo) entra sola al grupo abierto de su departamento
    y provincia de destino (v1.117.49: otra vez por los dos; la v1.117.25 agrupaba solo por departamento), de
    cualquier cliente. v1.117.24: el grupo nuevo hereda la ruta de destino del último despacho a ese destino
    (agencia, sedes, llegada y operador), que logística ajusta al armar la ruta de recojo."""
    if guia.consolidado_id or not guia.departamento or not guia.estado_id or guia.estado.codigo not in PLANIFICABLES:
        return None
    departamento, provincia = destino_de_grupo(guia)
    grupo = Consolidado.objects.filter(departamento=departamento, provincia=provincia, estado='ARMANDO') \
        .order_by('pk').first()
    if grupo is None:
        grupo = _grupo_nuevo(departamento, provincia)
    if grupo.operador_destino_id is None and guia.operador_destino_id:
        grupo.operador_destino_id = guia.operador_destino_id
        grupo.save(update_fields=['operador_destino'])
    guia.consolidado = grupo
    guia.operador_destino_id = grupo.operador_destino_id
    guia.save(update_fields=['consolidado', 'operador_destino'])
    return grupo


PLAN = ('transportista_id', 'embarque_ubigeo', 'embarque_direccion', 'agencia_destino_id', 'llegada_ubigeo',
        'llegada_direccion', 'operador_destino_id', 'sede_embarque_id', 'sede_llegada_id')


def _grupo_nuevo(departamento, provincia=''):
    provincia = provincia or departamento
    return Consolidado.objects.create(departamento=departamento, provincia=provincia,
                                      **_plan_anterior(departamento, provincia))


def _plan_anterior(departamento, provincia=''):
    """La ruta de destino del último despacho a esa provincia (o, si no hubo, a ese departamento), para no volver a
    planificarla cada día."""
    qs = Consolidado.objects.filter(departamento=departamento).exclude(estado='ANULADO') \
        .exclude(transportista__isnull=True, llegada_direccion='').order_by('-pk')
    previo = qs.filter(provincia=provincia or departamento).first() or qs.first()
    return {c: getattr(previo, c) for c in PLAN} if previo else {}


def _anular_si_vacio(grupo):
    if grupo is not None and grupo.estado == 'ARMANDO' and not grupo.guias.exists():
        grupo.estado = 'ANULADO'
        grupo.save(update_fields=['estado'])


def _nombre(u):
    return (u.get_full_name() or u.username) if u is not None else 'sin operador'


# ---------------------------------------------------------------- v1.117.49: agencias de envío y sus sedes
@transaction.atomic
def _ubigeo_valido(ubigeo, opcional=False):
    from core import ubigeo as tabla_ubigeo
    ubigeo = (ubigeo or '').strip()
    if opcional and not ubigeo:
        return ''
    if ubigeo.isdigit() and len(ubigeo) == 5:  # v1.117.52: 15033 es el código postal, no el ubigeo
        raise ErrorOperador(f'«{ubigeo}» es un código postal: el ubigeo tiene 6 números '
                            f'(La Victoria es 150115). Elija departamento, provincia y distrito y se completa solo.')
    if not (len(ubigeo) == 6 and ubigeo.isdigit()) or ubigeo not in tabla_ubigeo.tabla():
        raise ErrorOperador(f'El ubigeo «{ubigeo}» no es válido: tiene 6 números; elija departamento, provincia y '
                            f'distrito y se completa solo (La Victoria es 150115).')
    return ubigeo


def registrar_agencia(ruc, razon_social, nombre='', telefono='', usuario=None, direccion='', ubigeo=''):
    """La agencia de envío con su RUC (va como transportista en la guía remitente). Si el RUC ya está como cliente o
    proveedor se usa ese tercero (pasa a proveedor también). v1.117.50: con su dirección fiscal y ubigeo."""
    from core.models import Tercero

    from .models import AgenciaEnvio
    ruc, razon_social = re.sub(r'\D', '', ruc or ''), (razon_social or '').strip()
    if len(ruc) != 11:
        raise ErrorOperador('El RUC de la agencia tiene 11 dígitos.')
    ubigeo = _ubigeo_valido(ubigeo, opcional=True)
    tercero = Tercero.objects.filter(numero_doc=ruc).first()
    if tercero is None:
        if len(razon_social) < 3:
            raise ErrorOperador('Escriba la razón social de la agencia (como figura en su RUC).')
        tercero = Tercero.objects.create(tipo='PROVEEDOR', tipo_doc='6', numero_doc=ruc, nombre=razon_social[:200],
                                         telefono=(telefono or '').strip()[:50])
    elif tercero.tipo == 'CLIENTE':
        tercero.tipo = 'AMBOS'
        tercero.save(update_fields=['tipo'])
    if (direccion or '').strip() or ubigeo:
        tercero.direccion = (direccion or '').strip()[:250] or tercero.direccion
        tercero.ubigeo = ubigeo or tercero.ubigeo
        tercero.save(update_fields=['direccion', 'ubigeo'])
    agencia, creada = AgenciaEnvio.objects.get_or_create(tercero=tercero)
    agencia.nombre = (nombre or '').strip()[:120] or agencia.nombre
    agencia.telefono = (telefono or '').strip()[:50] or agencia.telefono
    agencia.activa = True
    agencia.save()
    return agencia, creada


@transaction.atomic
def editar_agencia(agencia, razon_social='', nombre='', telefono='', direccion='', ubigeo=''):
    """v1.117.50: corrige la agencia: nombre comercial, razón social, teléfono, dirección fiscal y ubigeo (el RUC no
    cambia: es otra agencia)."""
    razon_social = (razon_social or '').strip()
    if len(razon_social) < 3:
        raise ErrorOperador('Escriba la razón social de la agencia (como figura en su RUC).')
    t = agencia.tercero
    t.nombre, t.direccion = razon_social[:200], (direccion or '').strip()[:250]
    t.ubigeo = _ubigeo_valido(ubigeo, opcional=True)
    t.save(update_fields=['nombre', 'direccion', 'ubigeo'])
    agencia.nombre, agencia.telefono = (nombre or '').strip()[:120], (telefono or '').strip()[:50]
    agencia.save(update_fields=['nombre', 'telefono'])
    return agencia


def _datos_sede(nombre, direccion, ubigeo, embarque, llegada, telefono):
    nombre, direccion = (nombre or '').strip(), (direccion or '').strip()
    if len(direccion) < 5:
        raise ErrorOperador('Escriba la dirección de la sede.')
    ubigeo = _ubigeo_valido(ubigeo)
    if not (embarque or llegada):
        raise ErrorOperador('Marque si en la sede se deja la carga, si llega carga, o ambas.')
    return {'nombre': (nombre or direccion)[:80], 'direccion': direccion[:250], 'ubigeo': ubigeo,
            'embarque': bool(embarque), 'llegada': bool(llegada), 'telefono': (telefono or '').strip()[:50]}


def agregar_sede(agencia, nombre='', direccion='', ubigeo='', embarque=False, llegada=False, telefono=''):
    from .models import SedeAgencia
    return SedeAgencia.objects.create(agencia=agencia,
                                      **_datos_sede(nombre, direccion, ubigeo, embarque, llegada, telefono))


@transaction.atomic
def editar_sede(sede, nombre='', direccion='', ubigeo='', embarque=False, llegada=False, telefono=''):
    """v1.117.50: corrige la sede (nombre, dirección, ubigeo, uso, teléfono). Los despachos que aún no salen y la
    usan toman la dirección y el ubigeo nuevos; los ya emitidos no cambian (su guía ya salió así)."""
    for campo, valor in _datos_sede(nombre, direccion, ubigeo, embarque, llegada, telefono).items():
        setattr(sede, campo, valor)
    sede.save()
    abiertos = Consolidado.objects.filter(estado__in=('ARMANDO', 'CONFIRMADO'))
    n = abiertos.filter(sede_embarque=sede).update(embarque_direccion=sede.direccion, embarque_ubigeo=sede.ubigeo)
    n += abiertos.filter(sede_llegada=sede).update(llegada_direccion=sede.direccion, llegada_ubigeo=sede.ubigeo)
    return sede, n


def sedes(embarque=None, llegada=None):
    from .models import SedeAgencia
    qs = SedeAgencia.objects.filter(activa=True, agencia__activa=True).select_related('agencia__tercero')
    if embarque:
        qs = qs.filter(embarque=True)
    if llegada:
        qs = qs.filter(llegada=True)
    return qs.order_by('agencia__nombre', 'departamento', 'provincia', 'nombre')


def sedes_de_llegada(grupo):
    """Las sedes de llegada en el destino del grupo: primero las de su provincia, luego las de su departamento."""
    return sorted((s for s in sedes(llegada=True) if s.departamento == grupo.departamento),
                  key=lambda s: (s.provincia != grupo.provincia, str(s.agencia), s.nombre))


@transaction.atomic
def planificar_destino(grupo, usuario=None, transportista=None, embarque_ubigeo='', embarque_direccion='',
                       llegada_ubigeo='', llegada_direccion='', operador=None, fecha_envio=None, sede_embarque=None,
                       sede_llegada=None):
    """v1.117.24: la ruta de destino del grupo, planificada al armar la ruta de recojo: qué agencia o transportista
    lo lleva, en qué agencia lo dejan los operadores de recojo (embarque), a qué agencia llega y qué operador lo recoge
    allá. Sin dirección de embarque se toma la del transportista. v1.117.49: con las sedes registradas de la agencia
    de envío, su dirección y ubigeo van solos."""
    if not grupo.abierto:
        raise ErrorOperador(f'El despacho {grupo.numero} ya salió: su ruta de destino no se cambia (el operador de '
                            f'destino sí, en el despacho).')
    for sede in (sede_embarque, sede_llegada):
        if sede is None:
            continue
        if transportista is not None and sede.agencia.tercero_id != transportista.pk:
            raise ErrorOperador(f'La sede «{sede.nombre}» es de {sede.agencia}: elija una sede de la misma agencia.')
        transportista = transportista or sede.agencia.tercero
    if sede_embarque is not None:
        embarque_ubigeo, embarque_direccion = sede_embarque.ubigeo, sede_embarque.direccion
    if sede_llegada is not None:
        llegada_ubigeo, llegada_direccion = sede_llegada.ubigeo, sede_llegada.direccion
        grupo.agencia_destino = sede_llegada.agencia.tercero
    elif grupo.sede_llegada_id and llegada_direccion != grupo.llegada_direccion:
        grupo.agencia_destino = None
    grupo.sede_embarque, grupo.sede_llegada = sede_embarque, sede_llegada
    embarque_ubigeo = (embarque_ubigeo or '').strip() or (transportista.ubigeo if transportista else '') or ''
    embarque_direccion = (embarque_direccion or '').strip() or (transportista.direccion if transportista else '') or ''
    llegada_ubigeo, llegada_direccion = (llegada_ubigeo or '').strip(), (llegada_direccion or '').strip()
    for u in (embarque_ubigeo, llegada_ubigeo):
        if u and not (len(u) == 6 and u.isdigit()):
            raise ErrorOperador(f'El ubigeo «{u}» no es válido: son 6 dígitos (por ejemplo 150101).')
    grupo.transportista = transportista
    grupo.embarque_ubigeo, grupo.embarque_direccion = embarque_ubigeo, embarque_direccion[:250]
    grupo.llegada_ubigeo, grupo.llegada_direccion = llegada_ubigeo, llegada_direccion[:250]
    grupo.fecha_envio = fecha_envio  # v1.117.25
    grupo.save(update_fields=['transportista', 'embarque_ubigeo', 'embarque_direccion', 'llegada_ubigeo',
                              'llegada_direccion', 'fecha_envio', 'sede_embarque', 'sede_llegada', 'agencia_destino'])
    if (operador.pk if operador else None) != grupo.operador_destino_id:
        asignar_operador_destino(grupo, operador, usuario)
    return grupo


@transaction.atomic
def asignar_operador_destino(grupo, operador, usuario=None):
    """El operador de destino de un despacho (y de todas sus guías) mientras aún no se recibe en destino."""
    if grupo.estado not in ('ARMANDO', 'CONFIRMADO', 'EMITIDO', 'EN_TRAYECTO'):
        raise ErrorOperador(f'El despacho {grupo.numero} ya se recibió en destino.')
    grupo.operador_destino = operador
    grupo.save(update_fields=['operador_destino'])
    for g in grupo.guias.select_related('estado').exclude(operador_destino=operador):
        g.operador_destino = operador
        g.save(update_fields=['operador_destino'])
        BitacoraEstado.objects.create(guia=g, de=g.estado.nombre, a=g.estado.nombre, estado=g.estado,
                                      usuario=_usuario(usuario), origen='PANTALLA',
                                      detalle=f'Operador de destino del despacho {grupo.numero}: {_nombre(operador)}')
    return grupo


def tablero():
    """[(grupo, [guías])] de los grupos abiertos y las guías recogidas que aún no tienen destino."""
    grupos = []
    for g in Consolidado.objects.filter(estado__in=('ARMANDO', 'CONFIRMADO')).order_by(
            F('fecha_envio').asc(nulls_last=True), 'departamento', 'provincia', 'pk'):
        guias = list(g.guias.select_related('estado', 'cliente').order_by('creado'))
        grupos.append((g, guias))
    sin_destino = GuiaCliente.objects.filter(consolidado__isnull=True, estado__codigo__in=PLANIFICABLES) \
        .select_related('estado', 'cliente')
    return grupos, list(sin_destino)


@transaction.atomic
def mover_guia(guia, grupo, usuario=None):
    """Logística mueve una guía a otro grupo de su mismo destino (o la saca a uno nuevo). Un grupo lleva un solo
    departamento y provincia (v1.117.49): no se mezclan destinos."""
    if guia.consolidado_id and not guia.consolidado.abierto:
        raise ErrorOperador('La guía ya viaja en una guía consolidada emitida.')
    if guia.estado.codigo not in PLANIFICABLES:
        raise ErrorOperador('Solo se planifican las guías que aún no viajan (Atendido o Confirmado).')
    if grupo is None:
        if not guia.departamento:
            raise ErrorOperador('La guía no tiene destino: espere su XML o complete su punto de llegada.')
        grupo = _grupo_nuevo(*destino_de_grupo(guia))
    if not grupo.abierto:
        raise ErrorOperador(f'El grupo {grupo.numero} ya no está abierto.')
    if guia.departamento and (grupo.departamento, grupo.provincia) != destino_de_grupo(guia):
        raise ErrorOperador(f'La guía {guia.numero_completo} va a {guia.destino}: no puede ir en el grupo '
                            f'{grupo.numero} de {grupo.destino}.')
    anterior = guia.consolidado
    guia.consolidado = grupo
    guia.operador_destino_id = grupo.operador_destino_id  # quien recibe es el operador del grupo
    guia.save(update_fields=['consolidado', 'operador_destino'])
    BitacoraEstado.objects.create(guia=guia, de=guia.estado.nombre, a=guia.estado.nombre, estado=guia.estado,
                                  usuario=_usuario(usuario), origen='PANTALLA',
                                  detalle=f'Movida de {anterior.numero if anterior else "sin grupo"} a {grupo.numero}')
    _anular_si_vacio(anterior)
    return grupo


def confirmar_grupo(grupo, usuario=None):
    if grupo.estado != 'ARMANDO':
        raise ErrorOperador('El grupo ya fue confirmado.')
    if not grupo.guias.exists():
        raise ErrorOperador('El grupo no tiene guías.')
    # v1.117.59: confirmar el grupo desde administración confirma para despacho lo que ya se recogió de él
    marcar_para_despacho([g for g in grupo.guias.select_related('estado') if g.estado.codigo == 'CONFIRMADO'],
                         usuario, detalle=f'Confirmada para despacho en {grupo.numero}')
    grupo.estado, grupo.confirmado_en, grupo.confirmado_por = 'CONFIRMADO', timezone.now(), _usuario(usuario)
    grupo.save(update_fields=['estado', 'confirmado_en', 'confirmado_por'])
    return grupo


# ---------------------------------------------------------------- v1.117.59: rutas confirmadas para despacho
def marcar_para_despacho(guias, usuario=None, ahora=None, detalle='Confirmada para despacho'):
    """Las guías recogidas quedan listas para viajar en la guía remitente de su destino (entran a su grupo)."""
    ahora = ahora or timezone.now()
    grupos = {}
    for g in guias:
        if g.estado.codigo != 'CONFIRMADO' or g.despacho_listo_en:
            continue
        g.despacho_listo_en, g.despacho_listo_por = ahora, _usuario(usuario)
        g.save(update_fields=['despacho_listo_en', 'despacho_listo_por'])
        if g.consolidado_id is None or not g.consolidado.abierto:
            if g.consolidado_id:
                g.consolidado = None
            asignar_grupo(g)
        BitacoraEstado.objects.create(guia=g, de=g.estado.nombre, a=g.estado.nombre, estado=g.estado,
                                      usuario=_usuario(usuario), fecha=ahora, origen='PANTALLA', detalle=detalle[:250])
        if g.consolidado_id:
            grupos[g.consolidado_id] = g.consolidado
    return list(grupos.values())


@transaction.atomic
def confirmar_despacho(usuario, ruta=None, ahora=None):
    """v1.117.59: el operador finaliza su ruta y la confirma para despacho: lo recogido pasa al consolidado de su
    departamento y provincia y queda listo para la guía remitente, que se emite cuando se quiera (con una sola ruta
    o con varias juntas). Sin ruta: lo que el operador recogió hoy. Devuelve (grupos, cuántas guías)."""
    from . import rutas as rr
    ahora = ahora or timezone.now()
    if ruta is None:
        ruta = rr.ruta_del_operador(usuario)
    if ruta is not None:
        faltan = list(ruta.paradas.filter(estado='ASIGNADO').values_list('numero', flat=True))
        if faltan:
            raise ErrorOperador(f'Antes de finalizar la ruta termine el recojo de {", ".join(faltan[:5])} (toque la '
                                f'solicitud y «Finalizar»).')
        qs = GuiaCliente.objects.filter(solicitud__ruta=ruta)
    else:
        qs = GuiaCliente.objects.filter(recogida_por=_usuario(usuario), recogida_en__date=timezone.localdate(ahora))
    guias = list(qs.filter(estado__codigo='CONFIRMADO', despacho_listo_en__isnull=True)
                 .select_related('estado', 'consolidado'))
    if not guias:
        raise ErrorOperador('No hay guías recogidas por confirmar para despacho' + (
            f' en la ruta {ruta.numero}.' if ruta is not None else ' hoy.'))
    donde = f'ruta {ruta.numero}' if ruta is not None else 'recojo del día'
    grupos = marcar_para_despacho(guias, usuario, ahora, f'Confirmada para despacho ({donde})')
    if ruta is not None:
        ruta.despacho_en, ruta.despacho_por = ahora, _usuario(usuario)
        campos = ['despacho_en', 'despacho_por']
        if ruta.estado != 'CERRADA':
            ruta.estado = 'CERRADA'
            campos.append('estado')
        ruta.save(update_fields=campos)
    return grupos, len(guias)


def despachos_listos(usuario=None):
    """v1.117.59: para el celular y el tablero, los grupos abiertos con guías confirmadas para despacho: destino,
    cuántas van, cuántas esperan otra ruta y si ya se puede emitir su guía remitente (agencia de destino)."""
    lista = []
    for grupo in Consolidado.objects.filter(estado__in=('ARMANDO', 'CONFIRMADO')).order_by('departamento', 'provincia'):
        guias = list(grupo.guias.select_related('estado'))
        listas = [g for g in guias if g.despacho_listo_en and g.estado.codigo == 'CONFIRMADO']
        if not listas:
            continue
        falta = '' if (grupo.sede_llegada_id or grupo.agencia_destino_id or grupo.llegada_direccion) else \
            'falta la agencia de destino: logística la elige en la planificación'
        lista.append({'id': grupo.pk, 'numero': grupo.numero, 'destino': grupo.destino, 'listas': len(listas),
                      'esperan': len(guias) - len(listas), 'bultos': sum(g.bultos or 0 for g in listas),
                      'agencia': agencia_de(grupo), 'falta': falta})
    return lista


# ---------------------------------------------------------------- guías de remisión de la empresa
def _empresa_tercero():
    """La propia empresa como tercero (destinataria de la consolidada si no hay agencia de destino)."""
    from core.models import Empresa, Tercero
    empresa = Empresa.actual()
    t = Tercero.objects.filter(numero_doc=empresa.ruc).order_by('pk').first()
    if t is None:
        t = Tercero.objects.create(tipo='AMBOS', tipo_doc='6', numero_doc=empresa.ruc, nombre=empresa.razon_social,
                                   direccion=empresa.direccion or '', ubigeo=empresa.ubigeo or '')
    return t


def _destinatario(guia):
    """Tercero del destinatario de la guía del cliente (se crea si no está en Contactos)."""
    from core.models import Tercero
    doc = (guia.destinatario_doc or '').strip()
    t = Tercero.objects.filter(numero_doc=doc).order_by('pk').first() if doc else None
    if t is None:
        tipo_doc = guia.destinatario_tipo_doc if guia.destinatario_tipo_doc in dict(Tercero.TIPOS_DOC) else (
            '6' if len(doc) == 11 else '1' if len(doc) == 8 else '0')
        t = Tercero.objects.create(tipo='CLIENTE', tipo_doc=tipo_doc, numero_doc=doc or '-',
                                   nombre=(guia.destinatario_nombre or 'Destinatario')[:200],
                                   direccion=guia.llegada_direccion[:250], ubigeo=guia.llegada_ubigeo)
    return t


def _peso_kg(guia):
    return (guia.peso or D0) * (1000 if guia.unidad_peso == 'TNE' else 1)


def _enviar_si_automatico(guia_remision):
    """Igual que al emitir una guía en Logística: si la empresa tiene el envío automático a SUNAT, se envía."""
    from core import sunat
    from core.models import FacturacionConfig
    from logistica.models import GuiaRemision
    cfg = FacturacionConfig.actual()
    if cfg.activa and cfg.envio_automatico:
        def enviar():
            try:
                sunat.enviar_guia(GuiaRemision.objects.get(pk=guia_remision.pk))
            except sunat.ErrorFacturacion:
                pass  # queda en ERROR; se reenvía desde la guía
        transaction.on_commit(enviar)


def _nueva_guia(partida_ubigeo, partida_direccion, llegada_ubigeo, llegada_direccion, destinatario, serie, guias,
                relacionados, transportista=None, fecha=None, observaciones=''):
    from core.models import Serie
    from logistica.models import DocumentoRelacionado, GuiaItem, GuiaRemision
    cfg = ConfigOperador.actual()
    serie, numero = Serie.siguiente('09', serie)
    fecha = fecha or timezone.localdate()
    gr = GuiaRemision.objects.create(
        tipo='09', serie=serie, numero=numero, fecha_emision=fecha, fecha_traslado=fecha,
        motivo_traslado=cfg.motivo_traslado, descripcion_motivo=cfg.descripcion_motivo[:100],
        modalidad='01' if transportista else '02', destinatario=destinatario, transportista=transportista,
        partida_ubigeo=partida_ubigeo, partida_direccion=partida_direccion[:250], llegada_ubigeo=llegada_ubigeo,
        llegada_direccion=llegada_direccion[:250], peso_bruto=sum((_peso_kg(g) for g in guias), D0) or Decimal('1'),
        unidad_peso='KGM', numero_bultos=sum(g.bultos for g in guias) or len(guias), efecto_stock='NINGUNO',
        observaciones=observaciones[:500])
    for g in guias:
        _, ampara, _ = documento_de(g)  # v1.117.45: sin guía del cliente, nuestra guía transportista del recojo
        GuiaItem.objects.create(documento=gr, descripcion=(f'Mercadería de {g.emisor_nombre or g.emisor_ruc} según '
                                                           f'guía {"transportista " if ampara != g.numero_completo else ""}'
                                                           f'{ampara}')[:250],
                                unidad='NIU', cantidad=g.bultos or 1)
    vistos = set()
    for tipo, num, ruc in relacionados:
        if (tipo, num, ruc) not in vistos:
            vistos.add((tipo, num, ruc))
            DocumentoRelacionado.objects.create(guia=gr, tipo=tipo, numero=num, emisor_ruc=ruc)
    return gr


def por_emitir_transportista(solicitud):
    """v1.117.31: guías recogidas de la solicitud que aún no tienen su guía transportista del recojo."""
    return [g for g in solicitud.guias.select_related('estado').order_by('serie', 'numero', 'pk')
            if g.guia_transportista_id is None and g.estado.codigo != 'ATENDIDO']


@transaction.atomic
def transporte_del_recojo(solicitud):
    """v1.117.41: (vehículo, conductor) de Logística con que se hizo el recojo, tomados de su ruta (placa y conductor
    elegidos al asignarla) o, si no, de la placa habitual y el conductor del operador. Para no pedirlos dos veces."""
    from .rutas import conductor_de
    ruta = solicitud.ruta if solicitud.ruta_id else None
    operador = (ruta.operador if ruta and ruta.operador_id else None) or solicitud.operador or solicitud.atendida_por
    placa = (ruta.placa if ruta else '') or ''
    if not placa and operador is not None:
        ficha = OperadorRecojo.objects.filter(usuario=operador).first()
        placa = ficha.placa if ficha else ''
    vehiculo = vehiculo_por_placa(placa)
    conductor = (ruta.conductor if ruta and ruta.conductor_id and ruta.conductor.activo else None) or         conductor_de(operador)
    return vehiculo, conductor


def _placa_sin_guion(placa):
    return ''.join(c for c in (placa or '') if c.isalnum()).upper()


def vehiculo_por_placa(placa):
    """El vehículo activo de Logística con esa placa (con o sin guion)."""
    from logistica.models import Vehiculo
    clave = _placa_sin_guion(placa)
    if not clave:
        return None
    return next((v for v in Vehiculo.objects.filter(activo=True) if _placa_sin_guion(v.placa) == clave), None)


def emitir_transportista_recojo(solicitud, usuario=None, vehiculo=None, conductor=None, fecha=None, guias=None):
    """v1.117.31: la guía de remisión transportista (31) del recojo: la empresa traslada la mercadería del cliente
    desde su almacén hasta el punto de llegada. Lleva «Mercadería según guía …» y la guía del cliente como documento
    relacionado. Después, la guía remitente de la empresa las agrupa por destino (emitir_consolidada).
    v1.117.59: una guía transportista por cada guía del cliente (antes, una por punto de llegada), solo de las que
    tienen su punto de llegada confirmado (por el operador en el recojo o por administración); peso y carga, los que
    registró el operador. guias: solo esas (el recojo de una guía en el celular). Devuelve las guías emitidas."""
    from logistica.models import DocumentoRelacionado, GuiaItem, GuiaRemision
    if vehiculo is None or conductor is None:  # v1.117.41: los de la ruta del recojo
        ruta_v, ruta_c = transporte_del_recojo(solicitud)
        vehiculo, conductor = vehiculo or ruta_v, conductor or ruta_c
    candidatas = por_emitir_transportista(solicitud)
    if guias is not None:
        ids = {g.pk for g in guias}
        candidatas = [g for g in candidatas if g.pk in ids]
    if not candidatas:
        raise ErrorOperador('No hay guías recogidas sin su guía transportista.')
    guias = [g for g in candidatas if g.llegada_grt_confirmada]
    if not guias:
        raise ErrorOperador(f'Confirme el punto de llegada de {", ".join(g.numero_completo for g in candidatas[:5])} '
                            f'antes de emitir su guía transportista.')
    if vehiculo is None or conductor is None:
        raise ErrorOperador('Elija el vehículo y el conductor que hicieron el recojo.')
    sin_datos = [g.numero_completo for g in guias if not g.datos_completos or not all(g.llegada_grt)]
    if sin_datos:
        raise ErrorOperador(f'Faltan los datos de {", ".join(sin_datos[:5])} (punto de llegada): complételos con su '
                            f'XML o a mano antes de emitir.')
    partida_ubigeo = solicitud.almacen_ubigeo or guias[0].partida_ubigeo
    partida_direccion = solicitud.almacen or guias[0].partida_direccion
    if not partida_ubigeo or not partida_direccion:
        raise ErrorOperador('Falta la dirección o el distrito del almacén de recojo de la solicitud.')
    cfg = ConfigOperador.actual()
    fecha = fecha or timezone.localdate()
    nombres = dict(TIPOS_CARGA)
    emitidas = []
    for g in guias:
        llegada_ubigeo, llegada_direccion = g.llegada_grt
        serie, numero = _serie_siguiente('31', cfg.serie_transportista)
        gr = GuiaRemision.objects.create(
            tipo='31', serie=serie, numero=numero, fecha_emision=fecha, fecha_traslado=fecha,
            motivo_traslado=g.motivo_traslado if g.motivo_traslado in dict(
                GuiaRemision._meta.get_field('motivo_traslado').choices) else cfg.motivo_traslado,
            descripcion_motivo=cfg.descripcion_motivo[:100], modalidad='02', remitente=solicitud.cliente,
            destinatario=_destinatario(g), vehiculo=vehiculo, conductor=conductor,
            partida_ubigeo=partida_ubigeo, partida_direccion=partida_direccion[:250],
            llegada_ubigeo=llegada_ubigeo, llegada_direccion=llegada_direccion[:250],
            peso_bruto=_peso_kg(g) or Decimal('1'), unidad_peso='KGM',
            numero_bultos=g.bultos or sum(c['cantidad'] for c in g.cargas or []) or 1, efecto_stock='NINGUNO',
            observaciones=f'Recojo {solicitud.numero} · guía {g.numero_completo} de {solicitud.cliente.nombre}'[:500])
        if g.tipo == SIN_GUIA:  # v1.117.45: el cliente no tiene guía: la ampara esta guía (sin relacionada)
            base = f'{contenido_de(g)} (SIN GUÍA DEL REMITENTE)'
        else:
            base = f'{producto_de(solicitud, g)} SEGÚN GUÍA NRO. {g.numero_completo}'
            DocumentoRelacionado.objects.create(guia=gr, tipo='09', numero=g.numero_completo,
                                                emisor_ruc=g.emisor_ruc)
        for c in g.cargas or [{'tipo': '', 'cantidad': g.bultos or 1}]:  # v1.117.59: una línea por tipo de carga
            tipo = nombres.get(c['tipo'], '').upper()
            GuiaItem.objects.create(documento=gr, descripcion=(f'{tipo}: {base}' if tipo else base)[:250],
                                    unidad='NIU', cantidad=c['cantidad'])
        g.guia_transportista = gr
        g.save(update_fields=['guia_transportista'])
        BitacoraEstado.objects.create(guia=g, de=g.estado.nombre, a=g.estado.nombre, estado=g.estado,
                                      usuario=_usuario(usuario), origen='PANTALLA',
                                      detalle=f'Guía transportista del recojo {gr.serie}-{gr.numero}')
        _enviar_si_automatico(gr)
        emitidas.append(gr)
    BitacoraEstado.objects.create(solicitud=solicitud, de=solicitud.get_estado_display(),
                                  a=solicitud.get_estado_display(), usuario=_usuario(usuario), origen='PANTALLA',
                                  detalle='Guía(s) transportista del recojo: ' +
                                          ', '.join(f'{x.serie}-{x.numero}' for x in emitidas)[:200])
    return emitidas


def por_confirmar_llegada(solicitud):
    """v1.117.59: guías recogidas sin guía transportista que esperan que alguien confirme su punto de llegada."""
    return [g for g in por_emitir_transportista(solicitud) if not g.llegada_grt_confirmada]


def producto_de(solicitud, guia):
    """v1.117.32: el tipo de producto que el pedido dio para la ENTREGA de esa guía (en mayúsculas), o MERCADERÍA. La
    entrega de la guía: la que la listó, la de su dirección de entrega o la de su destino."""
    numero = f'{guia.serie}-{int(guia.numero)}' if str(guia.numero).isdigit() else guia.numero_completo
    entregas = [e for e in solicitud.entregas or [] if (e.get('producto') or '').strip()]
    clave = clave_destino(guia)
    for prueba in (lambda e: numero in e.get('guias', []),
                   lambda e: guia.entrega_direccion and e.get('direccion') == guia.entrega_direccion,
                   lambda e: clave and clave_ubigeo(e.get('ubigeo')) == clave):
        e = next((e for e in entregas if prueba(e)), None)
        if e is not None:
            return e['producto'].strip().upper()
    return 'MERCADERÍA'


def _serie_siguiente(tipo, serie):
    from core.models import Serie
    return Serie.siguiente(tipo, serie)


@transaction.atomic
def emitir_consolidada(grupo, usuario=None, agencia=None, llegada_ubigeo='', llegada_direccion='', transportista=None,
                       fecha=None):
    """Una guía remitente de la empresa por grupo, con todas las guías del grupo como documentos relacionados
    (llenados solos). v1.117.25: el despacho queda «Por entregar en la agencia»; las guías pasan a En trayecto
    cuando el operador de recojo la entrega en la agencia y carga la guía de envío (registrar_embarque)."""
    from core.models import Almacen, Empresa
    from logistica.views import punto_partida
    if not grupo.abierto:  # v1.117.59: se emite cuando se quiera, con lo confirmado para despacho
        raise ErrorOperador(f'El despacho {grupo.numero} ya tiene su guía remitente.')
    todas = list(grupo.guias.select_related('estado'))
    if not todas:
        raise ErrorOperador('El grupo no tiene guías.')
    recogidas = [g for g in todas if g.estado.codigo != 'ATENDIDO']
    if not recogidas:
        raise ErrorOperador('Todavía no se recoge ninguna guía de este grupo.')
    guias = [g for g in recogidas if g.despacho_listo_en]  # v1.117.59: de las rutas confirmadas para despacho
    if not guias:
        raise ErrorOperador(f'Ninguna guía de {grupo.destino} está confirmada para despacho: el operador finaliza su '
                            f'ruta en el celular (o confírmela en Rutas o aquí, «Confirmar para despacho»).')
    sin_guia = pendientes_de_guia(guias)  # v1.117.45: la carga sin guía del cliente va con nuestra GRE-T
    if sin_guia:
        raise ErrorOperador(f'{", ".join(sin_guia[:5])} se recogió sin guía del cliente: emita primero su guía '
                            f'transportista del recojo (en su solicitud) o mueva la carga a otro grupo.')
    sin_datos = [g.numero_completo for g in guias if not g.datos_completos or g.serie == 'QR']
    if sin_datos:
        raise ErrorOperador(f'Faltan los datos de {len(sin_datos)} guía(s) ({", ".join(sin_datos[:5])}): espere su '
                            f'XML o muévalas a otro grupo.')
    # v1.117.49: la sede de llegada registrada de la agencia manda sobre la dirección general de la empresa
    sede = grupo.sede_llegada if grupo.sede_llegada_id and (agencia is None or agencia.pk == grupo.agencia_destino_id) \
        else None
    agencia = agencia or grupo.agencia_destino
    transportista = transportista or grupo.transportista
    llegada_ubigeo = llegada_ubigeo or (sede.ubigeo if sede else '') or (agencia.ubigeo if agencia else '') \
        or grupo.llegada_ubigeo
    llegada_direccion = llegada_direccion or (sede.direccion if sede else '') \
        or (agencia.direccion if agencia else '') or grupo.llegada_direccion
    if not llegada_ubigeo or not llegada_direccion:
        raise ErrorOperador('Indique la agencia de destino (ubigeo y dirección de llegada).')
    cfg = ConfigOperador.actual()
    empresa = Empresa.actual()
    if grupo.embarque_ubigeo and grupo.embarque_direccion:  # v1.117.24: parte de la agencia de embarque
        partida_ubigeo, partida_direccion = grupo.embarque_ubigeo, grupo.embarque_direccion
    else:
        partida_ubigeo, partida_direccion = punto_partida(cfg.almacen or Almacen.principal(), empresa)
    quedan = [g for g in todas if g not in guias]
    for g in quedan:  # las que no se recogieron (o no se confirman para despacho) pasan al siguiente despacho
        g.consolidado = None
        g.save(update_fields=['consolidado'])
        BitacoraEstado.objects.create(guia=g, de=g.estado.nombre, a=g.estado.nombre, estado=g.estado,
                                      usuario=_usuario(usuario), origen='SISTEMA',
                                      detalle=f'No viaja en {grupo.numero}: ' + (
                                          'aún no se recoge' if g.estado.codigo == 'ATENDIDO'
                                          else 'su ruta aún no se confirma para despacho'))
    gr = _nueva_guia(partida_ubigeo, partida_direccion, llegada_ubigeo, llegada_direccion,
                     agencia or _empresa_tercero(), cfg.serie_consolidada, guias,
                     [documento_de(g) for g in guias], transportista, fecha,
                     f'Consolidado {grupo.numero} · {len(guias)} guía(s) de clientes hacia {grupo.destino}')
    grupo.guia, grupo.agencia_destino, grupo.transportista = gr, agencia, transportista or grupo.transportista
    grupo.llegada_ubigeo, grupo.llegada_direccion, grupo.estado = llegada_ubigeo, llegada_direccion[:250], 'EMITIDO'
    if grupo.confirmado_en is None:  # v1.117.59: sin pasar por «Confirmar grupo»
        grupo.confirmado_en, grupo.confirmado_por = timezone.now(), _usuario(usuario)
    grupo.save()
    for g in quedan:
        asignar_grupo(g)
    # v1.117.25: las guías siguen Confirmadas hasta que se entregan en la agencia (registrar_embarque)
    _enviar_si_automatico(gr)
    return gr


@transaction.atomic
def registrar_transportista(grupo, usuario=None, transportista=None, tipo='', numero='', fecha=None, peso=None,
                            bultos=None, qr='', archivo=None):
    """Documento del transporte tercero (su guía transportista o su recibo, por QR o foto), ligado a la consolidada."""
    if grupo.estado in ('ARMANDO', 'ANULADO', 'CERRADO'):
        raise ErrorOperador('Primero confirme el grupo.')
    lectura = lector_qr.interpretar(qr) if qr else None
    if lectura is not None and lectura.identifica_guia:
        numero = numero or f'{lectura.serie}-{lectura.numero}'
        tipo = tipo or ('31' if lectura.tipo in ('31', '') else 'RECIBO')
        transportista = transportista or _tercero_por_ruc(lectura.ruc)
    if not (numero or archivo or qr):
        raise ErrorOperador('Escanee el QR o tome la foto del documento del transportista.')
    grupo.transportista = transportista or grupo.transportista
    grupo.doc_transportista_tipo = tipo or grupo.doc_transportista_tipo or ('31' if numero else 'RECIBO')
    grupo.doc_transportista_numero = (numero or grupo.doc_transportista_numero)[:30]
    grupo.doc_transportista_fecha = fecha or grupo.doc_transportista_fecha or timezone.localdate()
    grupo.doc_transportista_peso = peso if peso not in (None, '') else grupo.doc_transportista_peso
    grupo.doc_transportista_bultos = bultos if bultos not in (None, '') else grupo.doc_transportista_bultos
    grupo.doc_transportista_qr = qr or grupo.doc_transportista_qr
    grupo.save()
    if archivo is not None:
        from core.sustentos import adjuntar
        adjuntar(grupo, archivo, _usuario(usuario), 'Documento del transportista')
    if grupo.estado == 'EMITIDO':  # v1.117.25: logística lo registra por el operador
        _en_trayecto(grupo, usuario, 'PANTALLA')
    return grupo


def _en_trayecto(grupo, usuario=None, origen='PANTALLA', latitud=None, longitud=None, ahora=None):
    ahora = ahora or timezone.now()
    grupo.estado, grupo.embarcado_en, grupo.embarcado_por = 'EN_TRAYECTO', ahora, _usuario(usuario)
    grupo.save(update_fields=['estado', 'embarcado_en', 'embarcado_por'])
    agencia = agencia_de(grupo) + (f' (sede {grupo.sede_embarque.nombre})' if grupo.sede_embarque_id else '')
    doc = f' · guía de envío {grupo.doc_transportista_numero}' if grupo.doc_transportista_numero else ''
    for g in grupo.guias.select_related('estado'):
        if g.estado.codigo == 'CONFIRMADO':
            cambiar_estado(g, 'EN_TRAYECTO', usuario, origen, f'Entregada en {agencia}{doc}', latitud, longitud,
                           ahora)


def agencia_de(grupo):
    """v1.117.49: la agencia del despacho como la conoce el operador (nombre comercial de la sede registrada)."""
    if grupo.sede_embarque_id:
        return str(grupo.sede_embarque.agencia)
    return grupo.transportista.nombre if grupo.transportista_id else 'la agencia'


def _donde_se_recoge(grupo):
    """v1.117.59: la sede de la agencia de destino donde se recoge el despacho (o su dirección)."""
    if grupo.sede_llegada_id:
        return f'sede {grupo.sede_llegada.nombre}'[:80]
    return (grupo.llegada_direccion or '')[:70]


def donde_se_deja(grupo):
    """«Sede La Victoria · Av. Luna Pizarro 123» o solo la dirección de embarque escrita a mano."""
    if grupo.sede_embarque_id:
        return f'Sede {grupo.sede_embarque.nombre} · {grupo.embarque_direccion}'
    return grupo.embarque_direccion


@transaction.atomic
def registrar_embarque(usuario, qr='', consolidado_id=None, foto=None, numero='', latitud=None, longitud=None,
                       ahora=None):
    """v1.117.25: el operador de recojo entrega la carga en la agencia de embarque y carga la guía de envío (foto y,
    si la tiene a mano, su número): el despacho y sus guías pasan a En trayecto."""
    grupo, origen = _consolidado_de_qr(qr, consolidado_id)
    if grupo.estado in ('EN_TRAYECTO', 'EN_DESTINO', 'CERRADO'):
        raise ErrorOperador(f'El despacho {grupo.numero} ya se entregó en la agencia.', repetida=True)
    if grupo.estado != 'EMITIDO':
        raise ErrorOperador('Este despacho todavía no tiene su guía consolidada: avise a logística.')
    if foto is None:
        raise ErrorOperador('Falta la foto de la guía de envío.')
    from core.sustentos import adjuntar, validar_imagen
    validar_imagen(foto)
    adjuntar(grupo, foto, _usuario(usuario), 'Guía de envío de la agencia (entrega en la agencia)')
    numero = (numero or '').strip().upper()[:30]
    if numero:
        grupo.doc_transportista_numero = numero
    grupo.doc_transportista_tipo = grupo.doc_transportista_tipo or ('31' if numero else 'RECIBO')
    grupo.doc_transportista_fecha = grupo.doc_transportista_fecha or timezone.localdate()
    grupo.save(update_fields=['doc_transportista_numero', 'doc_transportista_tipo', 'doc_transportista_fecha'])
    _en_trayecto(grupo, usuario, 'FOTO' if origen == 'ESCANEO' else origen, latitud, longitud, ahora)
    return grupo


def _consolidado_de_qr(qr, consolidado_id):
    if consolidado_id:
        g = Consolidado.objects.filter(pk=consolidado_id).first()
        if g is None:
            raise ErrorOperador('Ese despacho ya no está en la lista.')
        return g, 'LISTA'
    lectura = lector_qr.interpretar(qr)
    if lectura.clase == 'VACIO':
        raise ErrorOperador('No se leyó ningún código. Vuelva a escanear o elija el despacho de la lista.')
    if lectura.clase == 'CONSOLIDADO':
        g = Consolidado.objects.filter(numero=lectura.numero, token=lectura.token).first()
        if g is None:
            raise ErrorOperador('Esta hoja de despacho no es válida.')
        return g, 'ESCANEO'
    if lectura.identifica_guia:
        g = Consolidado.objects.filter(Q(guia__serie=lectura.serie, guia__numero=lectura.numero.zfill(8)) |
                                       Q(doc_transportista_numero__iexact=f'{lectura.serie}-{lectura.numero}')).first()
        if g is None and lectura.ruc:
            g = Consolidado.objects.filter(doc_transportista_numero__iendswith=f'-{lectura.numero}',
                                           doc_transportista_numero__istartswith=lectura.serie,
                                           transportista__numero_doc=lectura.ruc).first()
        if g is not None:
            return g, 'ESCANEO'
    raise ErrorOperador('Este código no es de una guía consolidada ni de un transportista. Elija de la lista.')


@transaction.atomic
def registrar_llegada(usuario, qr='', consolidado_id=None, foto=None, latitud=None, longitud=None, ahora=None,
                      destino='REPARTO'):
    """El operador de destino escanea el QR de la consolidada (o de la del transportista) y toma la foto del recibo:
    todas las guías del grupo pasan a Por entregar. v1.117.23: el operador elige si sale a reparto (Ceiba genera la
    guía del último tramo: En reparto) o si queda en custodia en su casa (En custodia) hasta salir a reparto."""
    ahora = ahora or timezone.now()
    if destino not in AL_LLEGAR:
        raise ErrorOperador('Elija si sale a reparto o queda en custodia.')
    grupo, origen = _consolidado_de_qr(qr, consolidado_id)
    if grupo.estado in ('EN_DESTINO', 'CERRADO'):
        raise ErrorOperador(f'El despacho {grupo.numero} ya se recibió.', repetida=True)
    if grupo.estado != 'EN_TRAYECTO':
        raise ErrorOperador('Este despacho todavía no salió (falta su guía consolidada).')
    if foto is None:
        raise ErrorOperador('Falta la foto del recibo.')
    from core.sustentos import adjuntar, validar_imagen
    validar_imagen(foto)
    sustento = adjuntar(grupo, foto, _usuario(usuario), 'Foto del recibo en la llegada a destino')
    grupo.estado, grupo.recibido_en, grupo.recibido_por = 'EN_DESTINO', ahora, _usuario(usuario)
    grupo.latitud, grupo.longitud = _coord(latitud), _coord(longitud)
    if grupo.operador_destino_id is None and _usuario(usuario) is not None:
        grupo.operador_destino = usuario
    grupo.save()
    guias = list(grupo.guias.select_related('estado'))
    for g in guias:
        cambiar_estado(g, 'POR_ENTREGAR', usuario, 'FOTO' if origen == 'ESCANEO' else origen,
                       f'Recepción en destino del consolidado {grupo.numero}', latitud, longitud, ahora)
    if destino == 'CUSTODIA':
        quien = _nombre(_usuario(usuario) or grupo.operador_destino)
        for g in guias:
            cambiar_estado(g, 'EN_CUSTODIA', usuario, 'PANTALLA', f'Queda en custodia en la casa de {quien}',
                           latitud, longitud, ahora)
    else:
        generar_ultimo_tramo(grupo, usuario, sustento.archivo, ahora)
    return grupo


def _foto_recibo(grupo):
    from core.sustentos import de
    s = de(grupo).order_by('pk').first()
    return s.archivo if s else None


@transaction.atomic
def registrar_reparto(usuario, qr='', guia_id=None, latitud=None, longitud=None, ahora=None):
    """v1.117.23: la guía sale de la custodia (casa del operador de destino) a reparto: Ceiba genera su guía del
    último tramo (con las de su mismo destinatario que también están en custodia) y pasa a En reparto."""
    ahora = ahora or timezone.now()
    guia, _, _ = _guia_de_qr(qr, guia_id)
    if guia.estado.codigo in ('EN_REPARTO', 'ENTREGADO'):
        raise ErrorOperador(f'La guía {guia.numero_completo} ya salió a reparto ({guia.estado.nombre}).',
                            repetida=True)
    if guia.estado.codigo != 'EN_CUSTODIA':
        raise ErrorOperador('Esta guía no está en custodia en destino.')
    juntas = [guia]
    if ConfigOperador.actual().ultimo_tramo_por == 'DESTINATARIO' and guia.consolidado_id:
        juntas += list(guia.consolidado.guias.filter(
            estado__codigo='EN_CUSTODIA', ultimo_tramo__isnull=True, destinatario_doc=guia.destinatario_doc,
            llegada_ubigeo=guia.llegada_ubigeo, llegada_direccion=guia.llegada_direccion).exclude(pk=guia.pk))
    emitidas = generar_ultimo_tramo(guia.consolidado, usuario, _foto_recibo(guia.consolidado), ahora, guias=juntas)
    return guia, emitidas


def generar_ultimo_tramo(grupo, usuario=None, foto_recibo=None, ahora=None, guias=None):
    """Guía de la agencia de destino a la ubicación del cliente, con la guía del cliente, la consolidada y la del
    transportista como relacionadas y la foto del recibo adjunta. `guias`: solo esas (las que salen de custodia)."""
    from core.models import Empresa
    from core.sustentos import vincular
    cfg = ConfigOperador.actual()
    empresa = Empresa.actual()
    grupos = {}
    lista = guias if guias is not None else grupo.guias.select_related('estado').filter(ultimo_tramo__isnull=True)
    for g in lista:
        clave = (g.destinatario_doc, g.llegada_ubigeo, g.llegada_direccion) if cfg.ultimo_tramo_por == 'DESTINATARIO' \
            else (g.pk,)
        grupos.setdefault(clave, []).append(g)
    emitidas = []
    for guias in grupos.values():
        primera = guias[0]
        relacionados = [documento_de(g) for g in guias]  # v1.117.45: sin guía del cliente, nuestra GRE-T
        if grupo.guia_id:
            relacionados.append(('09', f'{grupo.guia.serie}-{int(grupo.guia.numero)}', empresa.ruc))
        if grupo.doc_transportista_tipo == '31' and grupo.doc_transportista_numero and grupo.transportista_id:
            relacionados.append(('31', grupo.doc_transportista_numero.upper(), grupo.transportista.numero_doc))
        gr = _nueva_guia(grupo.llegada_ubigeo, grupo.llegada_direccion, primera.llegada_ubigeo,
                         primera.llegada_direccion, _destinatario(primera), cfg.serie_ultimo_tramo, guias,
                         relacionados, observaciones=f'Último tramo del consolidado {grupo.numero}')
        if foto_recibo is not None:
            vincular(gr, foto_recibo, _usuario(usuario), 'Foto del recibo del transportista')
        for g in guias:
            g.ultimo_tramo = gr
            g.save(update_fields=['ultimo_tramo'])
            cambiar_estado(g, 'EN_REPARTO', usuario, 'SISTEMA', f'Guía del último tramo {gr.numero_completo}',
                           ahora=ahora)
        _enviar_si_automatico(gr)
        emitidas.append(gr)
    return emitidas


@transaction.atomic
def crear_hoja_reparto(grupo, usuario=None):
    """Hoja de reparto de Distribución con las guías del último tramo del grupo (paradas con su destinatario)."""
    from distribucion import servicios as dist
    from distribucion.models import HojaReparto
    guias = {g.ultimo_tramo for g in grupo.guias.select_related('ultimo_tramo') if g.ultimo_tramo_id}
    if not guias:
        raise ErrorOperador('El grupo aún no tiene guías del último tramo.')
    hoja = HojaReparto.objects.create(zona=grupo.destino[:80], creado_por=_usuario(usuario),
                                      observaciones=f'Consolidado {grupo.numero}')
    dist.agregar(hoja, sorted(guias, key=lambda g: g.pk), [])
    grupo.hoja_reparto = hoja
    grupo.save(update_fields=['hoja_reparto'])
    return hoja


@transaction.atomic
def registrar_entrega(usuario, qr='', guia_id=None, foto=None, dni='', nombre='', firma='', latitud=None,
                      longitud=None, ahora=None, fotos=None):
    """Prueba de entrega. Entrega juntas las guías del cliente que van en la misma guía del último tramo.
    v1.117.59: la prueba son las 4 fotos de las guías (obligatorias); el DNI y la firma ya no se piden (si vienen,
    se guardan)."""
    ahora = ahora or timezone.now()
    guia, _, origen = _guia_de_qr(qr, guia_id)
    if guia.estado.codigo == 'ENTREGADO':
        raise ErrorOperador('Esta guía ya fue entregada.', repetida=True)
    _puede_entregarse(guia)
    dni = solo_digitos(dni)
    fotos = [f for f in (fotos or []) if f is not None] or ([foto] if foto is not None else [])
    if len(fotos) != FOTOS_ENTREGA:
        raise ErrorOperador(f'Tome las {FOTOS_ENTREGA} fotos de las guías (lleva {len(fotos)}).')
    if dni and len(dni) not in (8, 9, 11, 12):
        raise ErrorOperador('El DNI de quien recibe tiene 8 dígitos.')
    if firma and not firma.startswith('data:image/png;base64,'):
        firma = ''
    from core.sustentos import adjuntar, validar_imagen
    for f in fotos:
        validar_imagen(f)
    adjuntos = [adjuntar(guia, f, _usuario(usuario), f'Foto de la entrega ({i} de {len(fotos)})')
                for i, f in enumerate(fotos, 1)]
    sustento = adjuntos[0]
    juntas = [guia]
    if guia.ultimo_tramo_id:
        juntas += list(GuiaCliente.objects.filter(ultimo_tramo=guia.ultimo_tramo).exclude(pk=guia.pk)
                       .select_related('estado').exclude(estado__codigo='ENTREGADO'))
    for g in juntas:
        g.entregado_en, g.entregado_por = ahora, _usuario(usuario)
        g.receptor_dni, g.receptor_nombre, g.firma = dni[:15], (nombre or '')[:120], firma[:200000]
        g.entrega_latitud, g.entrega_longitud = _coord(latitud), _coord(longitud)
        g.save()
        if g is not guia:
            from core.sustentos import vincular
            for i, a in enumerate(adjuntos, 1):
                vincular(g, a.archivo, _usuario(usuario), f'Foto de la entrega ({i} de {len(adjuntos)})')
        quien = ' '.join(x for x in (f'DNI {dni}' if dni else '', nombre) if x)
        cambiar_estado(g, 'ENTREGADO', usuario, origen, f'Entregada con {len(adjuntos)} foto(s) de las guías'
                       + (f' · recibió {quien}' if quien else ''), latitud, longitud, ahora)
    if guia.ultimo_tramo_id:  # la parada de la hoja de reparto queda entregada
        from distribucion.models import Parada
        for p in Parada.objects.filter(guia=guia.ultimo_tramo, estado='PENDIENTE'):
            p.estado, p.recibido_por = 'ENTREGADO', (' '.join(x for x in (nombre, f'DNI {dni}' if dni else '') if x)
                                                     or 'Con fotos de las guías')[:120]
            p.entregado_en, p.latitud, p.longitud = ahora, _coord(latitud), _coord(longitud)
            p.save()
    _cerrar_si_entregado(guia.consolidado)
    return guia


@transaction.atomic
def dejar_en_custodia(usuario, qr='', guia_id=None, latitud=None, longitud=None, ahora=None):
    """v1.117.59: al momento de entregar no se pudo: la guía (y las que van en su misma guía del último tramo) queda
    en custodia del operador de destino para otra coordinación; luego vuelve a salir a reparto."""
    ahora = ahora or timezone.now()
    guia, _, origen = _guia_de_qr(qr, guia_id)
    if guia.estado.codigo == 'EN_CUSTODIA':
        raise ErrorOperador('Esta guía ya está en custodia.', repetida=True)
    if guia.estado.codigo == 'ENTREGADO':
        raise ErrorOperador('Esta guía ya fue entregada.', repetida=True)
    _puede_entregarse(guia)
    juntas = [guia]
    if guia.ultimo_tramo_id:
        juntas += list(GuiaCliente.objects.filter(ultimo_tramo=guia.ultimo_tramo).exclude(pk=guia.pk)
                       .select_related('estado').filter(estado__codigo__in=('POR_ENTREGAR', 'EN_REPARTO')))
    quien = _nombre(_usuario(usuario) or guia.operador_destino)
    for g in juntas:
        cambiar_estado(g, 'EN_CUSTODIA', usuario, origen, f'No se entregó: queda en custodia de {quien} para otra '
                       f'coordinación', latitud, longitud, ahora)
    return guia


def _puede_entregarse(guia):
    if guia.estado.codigo == 'EN_CUSTODIA':
        raise ErrorOperador('Esta guía está en custodia: primero «Salida a reparto (desde custodia)» para emitir su '
                            'guía del último tramo.')
    if guia.estado.codigo not in ('POR_ENTREGAR', 'EN_REPARTO'):
        raise ErrorOperador('Esta guía todavía no llegó a destino.')


def _cerrar_si_entregado(grupo):
    if grupo is not None and grupo.estado == 'EN_DESTINO' and \
            not grupo.guias.exclude(estado__codigo='ENTREGADO').exists():
        grupo.estado = 'CERRADO'
        grupo.save(update_fields=['estado'])


# ---------------------------------------------------------------- verificación al escanear (sin cambiar nada)
PIDE_FOTO = {'EMBARQUE': 'Tome la foto de la guía de envío', 'LLEGADA': 'Tome la foto del recibo',
             'ENTREGA': 'Tome las 4 fotos de las guías'}


def verificar(usuario, paso, qr='', ident=None, solicitud=None, destino=None):
    """Lo que el celular muestra apenas escanea (verde o rojo) antes de «Confirmar». No cambia nada.
    v1.117.27: en el recojo, solicitud es la que el operador eligió: la guía tiene que ser de esa solicitud."""
    if paso not in PASOS:
        raise ErrorOperador('Elija qué está haciendo.')
    elegida = _solicitud_elegida(solicitud) if paso == 'RECOJO' else None
    if paso == 'EMBARQUE':
        grupo, _ = _consolidado_de_qr(qr, ident)
        if grupo.estado in ('EN_TRAYECTO', 'EN_DESTINO', 'CERRADO'):
            raise ErrorOperador(f'El despacho {grupo.numero} ya se entregó en la agencia.', repetida=True)
        if grupo.estado != 'EMITIDO':
            raise ErrorOperador('Este despacho todavía no tiene su guía consolidada: avise a logística.')
        return {'titulo': f'Entregar en {agencia_de(grupo)}', 'detalle': f'{grupo.numero} · {grupo.destino} · '
                f'{grupo.guias.count()} guía(s)' + (f' · {donde_se_deja(grupo)}' if donde_se_deja(grupo) else ''),
                'foto': PIDE_FOTO['EMBARQUE'], 'dni': False, 'numero': True}
    if paso == 'LLEGADA':
        grupo, _ = _consolidado_de_qr(qr, ident)
        if grupo.estado in ('EN_DESTINO', 'CERRADO'):
            raise ErrorOperador(f'El despacho {grupo.numero} ya se recibió.', repetida=True)
        if grupo.estado != 'EN_TRAYECTO':
            raise ErrorOperador('Este despacho todavía no salió (falta su guía consolidada).')
        return {'titulo': f'Despacho a {grupo.destino}', 'detalle': f'{grupo.numero} · {grupo.guias.count()} guía(s)',
                'foto': PIDE_FOTO['LLEGADA'], 'dni': False, 'opciones': AL_LLEGAR}
    with lector_qr.espera_sunat(lector_qr.TIEMPO_ESCANEO if elegida is not None else None):
        guia, lectura, _ = _guia_de_qr(qr, ident, permitir_nueva=paso == 'RECOJO')
    if guia is None:  # recojo de una guía que aún no está en Ceiba: se crea al confirmar
        cliente = _tercero_por_ruc(lectura.ruc)
        error = _de_otra_solicitud(None, cliente, elegida)
        if error:
            raise error
        _validar_destino_lectura(lectura, elegida, destino)
        sol = elegida or (_solicitud_para(cliente, usuario) if cliente else _solicitud_para(None, usuario))
        if sol is None:
            raise ErrorOperador('No hay una solicitud de recojo abierta para esta guía. Avise a logística.')
        numero = f'{lectura.serie}-{lectura.numero}' if lectura.identifica_guia else 'del código escaneado'
        datos = getattr(lectura, 'datos', None) or {}
        return {'titulo': (cliente or sol.cliente).nombre,
                'detalle': f'Guía {numero}{_resumen_sunat(datos or None)} · solicitud {sol.numero}',
                'foto': '', 'dni': False, 'bultos': True,  # v1.117.35: el operador digita los bultos
                'bultos_guia': datos.get('bultos') or 0,
                **_pide_carga(datos.get('peso'), datos.get('unidad_peso'), datos.get('llegada_ubigeo') or '',
                              datos.get('llegada_direccion') or '')}
    codigo = guia.estado.codigo
    if paso == 'RECOJO' and _posicion(codigo) >= _posicion('CONFIRMADO'):
        raise _ya_recogida(guia)
    if paso == 'RECOJO':
        error = _de_otra_solicitud(guia, None, elegida)
        if error:
            raise error
        _validar_destino(guia, elegida, destino)
    if paso == 'REPARTO':
        if codigo in ('EN_REPARTO', 'ENTREGADO'):
            raise ErrorOperador(f'La guía {guia.numero_completo} ya salió a reparto ({guia.estado.nombre}).',
                                repetida=True)
        if codigo != 'EN_CUSTODIA':
            raise ErrorOperador('Esta guía no está en custodia en destino.')
        return {'titulo': guia.destinatario_nombre or 'Destinatario', 'detalle': f'Guía {guia.numero_completo} · '
                f'{guia.llegada_direccion[:60]}', 'foto': '', 'dni': False}
    if paso == 'ENTREGA':
        if codigo == 'ENTREGADO':
            raise ErrorOperador('Esta guía ya fue entregada.', repetida=True)
        _puede_entregarse(guia)
        return {'titulo': guia.destinatario_nombre or 'Destinatario', 'detalle': f'Guía {guia.numero_completo} · '
                f'{guia.llegada_direccion[:60]}', 'foto': PIDE_FOTO['ENTREGA'], 'dni': False,
                'fotos': FOTOS_ENTREGA, 'opciones_entrega': AL_ENTREGAR}  # v1.117.59
    return {'titulo': guia.emisor_nombre or guia.cliente.nombre,
            'detalle': f'Guía {guia.numero_completo} · {guia.bultos} bulto(s)'
                       f'{f" · {guia.destino}" if guia.destino else ""}', 'foto': '', 'dni': False,
            'bultos': paso == 'RECOJO', 'bultos_guia': guia.bultos or 0,
            **(_pide_carga(guia.peso, guia.unidad_peso, *guia.llegada_grt) if paso == 'RECOJO' else {})}


def _pide_carga(peso, unidad, llegada_ubigeo, llegada_direccion):
    """v1.117.59: lo que el celular pide al recoger: los tipos de carga, el peso sugerido (el de la guía del cliente,
    editable) y el punto de llegada de su guía transportista (para confirmarlo o editarlo)."""
    try:
        kg = Decimal(str(peso or 0)) * (1000 if unidad == 'TNE' else 1)
    except ArithmeticError:
        kg = D0
    return {'carga': True, 'tipos': [{'clave': k, 'nombre': n} for k, n in TIPOS_CARGA],
            'peso_guia': str(kg.normalize()) if kg > 0 else '',
            'llegada': {'ubigeo': llegada_ubigeo or '', 'direccion': llegada_direccion or '',
                        'lugar': lugar_ubigeo(llegada_ubigeo)}}


def registrar(usuario, paso, qr='', ident=None, foto=None, dni='', firma='', latitud=None, longitud=None, ahora=None,
              destino='', numero='', solicitud=None, destino_recojo=None, bultos=None, cargas=None, peso=None,
              llegada=None, fotos=None):
    """Confirma el paso del celular. Devuelve el texto que se le muestra al operador. v1.117.31: destino_recojo, el
    destino que el operador eligió en el recojo («DEPARTAMENTO|PROVINCIA»). v1.117.35: bultos, los que digitó."""
    if paso == 'RECOJO':
        g = registrar_recojo(usuario, qr, ident, latitud, longitud, ahora, solicitud, destino_recojo, bultos, cargas,
                             peso, llegada)
        if not g.solicitud_id:
            progreso = ''
        else:
            progreso = texto_avance(g.solicitud) if solicitud is not None else progreso_recojo(g.solicitud)
        if g.grt_emitida is not None:  # v1.117.59
            grt = f' · guía transportista {g.grt_emitida.serie}-{g.grt_emitida.numero}'
        elif llegada and not llegada.get('confirmada'):
            grt = ' · guía transportista pendiente: falta confirmar el punto de llegada'
        elif g.grt_pendiente:
            grt = f' · guía transportista pendiente: {g.grt_pendiente}'
        else:
            grt = ''
        carga = f' · {g.texto_cargas}' if g.cargas else f' · {g.bultos} bulto(s)' if bultos not in (None, '') else ''
        return f'Recogida: guía {g.numero_completo}{carga}{grt}' + (f' · {progreso}' if progreso else '')
    if paso == 'EMBARQUE':
        c = registrar_embarque(usuario, qr, ident, foto, numero, latitud, longitud, ahora)
        return f'Entregado en la agencia: {c.guias.count()} guía(s) del despacho {c.numero} a {c.destino} · En trayecto'
    if paso == 'LLEGADA':
        destino = destino or 'REPARTO'
        c = registrar_llegada(usuario, qr, ident, foto, latitud, longitud, ahora, destino)
        n = c.guias.count()
        return f'Recibido: {n} guía(s) del despacho {c.numero} · ' + (
            'quedan en custodia en su casa' if destino == 'CUSTODIA' else 'salen a reparto')
    if paso == 'REPARTO':
        g, emitidas = registrar_reparto(usuario, qr, ident, latitud, longitud, ahora)
        guia_ut = f' · guía del último tramo {emitidas[0].numero_completo}' if emitidas else ''
        return f'Sale a reparto: guía {g.numero_completo}{guia_ut}'
    if paso == 'ENTREGA':
        if destino == 'CUSTODIA':  # v1.117.59: no se pudo entregar: otra coordinación
            g = dejar_en_custodia(usuario, qr, ident, latitud, longitud, ahora)
            return f'En custodia: guía {g.numero_completo} · para otra coordinación'
        g = registrar_entrega(usuario, qr, ident, foto, dni, '', firma, latitud, longitud, ahora, fotos)
        return f'Entregada: guía {g.numero_completo}'
    raise ErrorOperador('Elija qué está haciendo.')


# ---------------------------------------------------------------- listas cortas del celular
def pendientes(usuario, paso, solicitud=None, destino=None):
    """Lista corta de lo pendiente para elegir sin teclear cuando el QR no se lee. v1.117.27: en el recojo, solo las
    guías de la solicitud elegida (v1.117.31: y del destino elegido)."""
    if paso == 'SOLICITUDES':
        return solicitudes_por_recoger(usuario)
    if paso == 'RECOJO':
        qs = GuiaCliente.objects.filter(estado__codigo='ATENDIDO', solicitud__estado='ASIGNADO')
        if solicitud is not None:
            qs = qs.filter(solicitud=solicitud)
            if destino is not None:
                dep, _, prov = destino.partition('|')
                qs = qs.filter(departamento=dep, provincia=prov) if dep else qs.filter(departamento='')
        else:
            qs = qs.filter(Q(solicitud__operador=usuario) | Q(solicitud__operador__isnull=True))
        # v1.117.15: en el orden de su ruta de recojo; v1.117.17: primero su ruta («Parada N»), luego las de otras
        # rutas (con el número de la ruta) y al final las que no están en ninguna
        from django.db.models import Case, IntegerField, Value, When
        qs = qs.select_related('cliente', 'solicitud__ruta').annotate(mia=Case(
            When(solicitud__ruta__operador=usuario, then=Value(0)), When(solicitud__ruta__isnull=False, then=Value(1)),
            default=Value(2), output_field=IntegerField())).order_by(
            'mia', F('solicitud__ruta').asc(nulls_last=True), 'solicitud__orden_ruta', 'solicitud__creado')

        def parada(g):
            ruta = g.solicitud.ruta if g.solicitud else None
            if ruta is None:
                return ''
            return f'Parada {g.solicitud.orden_ruta} · ' if ruta.operador_id == getattr(usuario, 'pk', None) \
                else f'{ruta.numero} · parada {g.solicitud.orden_ruta} · '
        return [{'id': g.pk, 'titulo': g.emisor_nombre or g.cliente.nombre, 'detalle':
                 parada(g) + f'Guía {g.numero_completo} · {g.bultos} bulto(s)', 'qr': g.qr_texto, 'serie': g.serie,
                 'numero': g.numero} for g in qs[:MAX_LISTA]]
    if paso == 'EMBARQUE':  # v1.117.25: despachos con su consolidada, por entregar en la agencia
        qs = Consolidado.objects.filter(estado='EMITIDO').select_related(
            'guia', 'transportista', 'sede_embarque__agencia__tercero').order_by(
            F('fecha_envio').asc(nulls_last=True), 'creado')
        return [{'id': c.pk, 'titulo': f'{c.destino} · {agencia_de(c)}',
                 'detalle': f'{c.numero} · {c.guias.count()} guía(s)'
                            + (f' · envío {c.fecha_envio:%d/%m}' if c.fecha_envio else '')
                            + (f' · {donde_se_deja(c)[:70]}' if donde_se_deja(c) else ''),
                 'qr': c.qr_texto, 'serie': c.guia.serie if c.guia_id else '',
                 'numero': str(int(c.guia.numero)) if c.guia_id else ''} for c in qs[:MAX_LISTA]]
    suyo = Q(operador_destino=usuario) | Q(operador_destino__isnull=True)
    if paso == 'LLEGADA':
        # v1.117.59: el agente de recepción ve sus recojos en la agencia: cuál agencia y sede, la guía de envío, cuántas
        # guías y bultos
        qs = Consolidado.objects.filter(estado='EN_TRAYECTO').filter(suyo).select_related(
            'guia', 'transportista', 'sede_embarque__agencia__tercero', 'sede_llegada').annotate(
            n_guias=Count('guias'), n_bultos=Sum('guias__bultos')).order_by('creado')
        return [{'id': c.pk, 'titulo': f'{c.destino} · {agencia_de(c)}', 'detalle': ' · '.join(x for x in (
                    f'Recoger en {_donde_se_recoge(c)}' if _donde_se_recoge(c) else '',
                    f'guía de envío {c.doc_transportista_numero}' if c.doc_transportista_numero else '',
                    f'{c.n_guias} guía(s) · {c.n_bultos or 0} bulto(s)', c.numero) if x),
                 'qr': c.qr_texto, 'serie': c.guia.serie if c.guia_id else '',
                 'numero': str(int(c.guia.numero)) if c.guia_id else ''} for c in qs[:MAX_LISTA]]
    if paso == 'REPARTO':
        qs = GuiaCliente.objects.filter(estado__codigo='EN_CUSTODIA').filter(suyo).order_by('estado_desde')
        return [{'id': g.pk, 'titulo': g.destinatario_nombre or 'Destinatario', 'detalle':
                 f'{g.llegada_direccion[:60]} · guía {g.numero_completo}', 'qr': g.qr_texto, 'serie': g.serie,
                 'numero': g.numero} for g in qs[:MAX_LISTA]]
    if paso == 'ENTREGA':
        qs = GuiaCliente.objects.filter(estado__codigo__in=('POR_ENTREGAR', 'EN_REPARTO')).filter(suyo) \
            .order_by('estado_desde')
        return [{'id': g.pk, 'titulo': g.destinatario_nombre or 'Destinatario', 'detalle':
                 f'{g.llegada_direccion[:60]} · guía {g.numero_completo}', 'qr': g.qr_texto, 'serie': g.serie,
                 'numero': g.numero} for g in qs[:MAX_LISTA]]
    return []


# ---------------------------------------------------------------- costo por guía (pago al transportista)
def costos(grupo):
    """Gastos de rendición cargados a la guía consolidada del grupo, repartidos entre sus guías por peso (o por
    bultos si no hay peso). Devuelve (total S/, [(guía, costo)])."""
    from finanzas.models_rendicion import LineaGasto
    total = D0
    if grupo.guia_id:
        for linea in LineaGasto.objects.filter(guia_consolidada=grupo.guia).exclude(estado='RECHAZADA'):
            total += (linea.total * (linea.tipo_cambio if linea.moneda != 'PEN' else 1)).quantize(Decimal('0.01'))
    guias = list(grupo.guias.all())
    base = sum((_peso_kg(g) for g in guias), D0)
    usar_peso = base > 0
    if not usar_peso:
        base = Decimal(sum(g.bultos or 1 for g in guias))
    filas = []
    for g in guias:
        parte = (_peso_kg(g) if usar_peso else Decimal(g.bultos or 1)) / base if base else D0
        filas.append((g, (total * parte).quantize(Decimal('0.01'))))
    return total, filas

