"""Bloque 1: mensajes de los canales del CRM que son pedidos de recojo.

El remitente es la llave: un correo o un WhatsApp crea una Solicitud de recojo (y no una oportunidad) solo si su
dirección o su número coincide con un correo o celular autorizado del cliente (los celulares por sus últimos 9
dígitos) y el cliente tiene contrato (la casilla «Cliente con contrato» o un contrato vigente en CRM › Contratos):
entonces pasa solo a solicitud con sus guías (pedidos). Remitente no registrado o cliente sin contrato: proceso regular
del CRM (oportunidad, cotización). El crédito solo ya no basta (v1.117.14). No se exige ningún texto; las líneas «Almacén:», «Bultos:», «Contacto:» y «Fecha:» se leen si vienen.

Correo: los adjuntos .xml de guías remitente se cargan como guías de la solicitud, los .zip se descomprimen y los PDF
se guardan como sustento. v1.117.31: el mensaje sigue el formato del pedido (RECOJO / ENTREGA / GUIAS, o la plantilla
Excel; ver pedido.py) y las guías llegan solo como adjuntos: del PDF se leen su QR y sus datos (entrada.py). WhatsApp: un documento o una imagen solo se registra como aviso (descargar la media de Meta
es otra etapa); las guías llegan por el QR en el recojo.

v1.117.18: la solicitud también queda en el CRM, como oportunidad «Ganada» del cliente vinculada a la solicitud (un
segundo mensaje que se une a la misma solicitud se anota en esa oportunidad)."""
import io
import logging
import re
import zipfile

from django.db import transaction

from . import servicios

log = logging.getLogger(__name__)
MAX_ADJUNTO = 5 * 1024 * 1024
MAX_EN_ZIP = 200  # archivos por .zip (y 20 MB descomprimidos en total)
MAX_ZIP_TOTAL = 20 * 1024 * 1024


def activo():
    """El módulo está activo en la empresa (giro «Operador logístico» y dentro del plan)."""
    from core.modulos import modulo_activo
    try:
        return modulo_activo('operador_logistico')
    except Exception:  # noqa: BLE001  (un canal nunca debe caerse por esto: sigue al CRM)
        log.exception('No se pudo saber si el operador logístico está activo')
        return False


# ---------------------------------------------------------------- correo
def _cabecera(mensaje, nombre):
    from email.header import decode_header, make_header
    valor = mensaje.get(nombre, '') or ''
    try:
        return str(make_header(decode_header(valor)))
    except Exception:  # noqa: BLE001  (cabeceras mal codificadas)
        return valor


def _cuerpo(mensaje):
    html = ''
    for parte in mensaje.walk():
        if parte.get_filename():
            continue
        tipo = parte.get_content_type()
        if tipo in ('text/plain', 'text/html'):
            carga = parte.get_payload(decode=True) or b''
            texto = carga.decode(parte.get_content_charset() or 'utf-8', errors='replace')
            if tipo == 'text/plain':
                return texto
            html = html or texto
    if html:  # solo HTML: sin etiquetas, con saltos de línea en los bloques
        html = re.sub(r'(?is)<(script|style).*?</\1>', '', html)
        html = re.sub(r'(?i)<br\s*/?>|</(p|div|tr|li)>', '\n', html)
        return re.sub(r'<[^>]+>', '', html)
    return ''


def _adjuntos(mensaje):
    """[(nombre, bytes)] de los adjuntos, con los .zip descomprimidos."""
    archivos = []
    for parte in mensaje.walk():
        nombre = parte.get_filename()
        if not nombre:
            continue
        nombre = _cabecera({'n': nombre}, 'n') if '=?' in nombre else nombre
        datos = parte.get_payload(decode=True) or b''
        if len(datos) > MAX_ADJUNTO * 4:
            continue
        if nombre.lower().endswith('.zip'):
            archivos += _del_zip(nombre, datos)
        else:
            archivos.append((nombre, datos))
    return archivos


def _del_zip(nombre, datos):
    archivos, total = [], 0
    try:
        with zipfile.ZipFile(io.BytesIO(datos)) as z:
            for info in z.infolist()[:MAX_EN_ZIP]:
                if info.is_dir() or info.file_size > MAX_ADJUNTO * 4:
                    continue
                total += info.file_size
                if total > MAX_ZIP_TOTAL:
                    break
                base = info.filename.replace('\\', '/').rsplit('/', 1)[-1]
                if base.lower().endswith(('.xml', '.pdf')):
                    archivos.append((base, z.read(info)))
    except (zipfile.BadZipFile, RuntimeError, ValueError):
        log.warning('Adjunto %s: no es un .zip válido', nombre)
    return archivos


def correo_a_solicitud(mensaje):
    """Correo del buzón comercial -> Solicitud de recojo si el remitente es un correo autorizado de un cliente con
    contrato. Devuelve la solicitud o None (el correo sigue al CRM)."""
    from email.utils import parseaddr
    if not activo():
        return None
    _, direccion = parseaddr(mensaje.get('From', ''))
    cliente = servicios.cliente_autorizado('CORREO', direccion)
    if cliente is None:
        return None
    asunto = _cabecera(mensaje, 'Subject')
    cuerpo = _cuerpo(mensaje).strip()
    with transaction.atomic():
        # v1.117.31: con el formato del pedido, una solicitud por cada RECOJO; las guías, de los adjuntos
        from .entrada import procesar_pedido
        solicitudes = procesar_pedido(cliente.tercero, 'CORREO', direccion.lower(), asunto, cuerpo,
                                      _adjuntos(mensaje))
        al_crm(solicitudes, 'CORREO', f'{asunto}\n{cuerpo}'.strip(), email=direccion.lower())
    return solicitudes[0]


def al_crm(solicitudes, origen, texto, email='', telefono=''):
    """v1.117.18: deja las solicitudes en el CRM como oportunidad ganada del cliente (origen Correo o WhatsApp),
    vinculada a ellas. Si el mensaje se unió a una solicitud que ya tenía oportunidad, se anota en ella.
    v1.117.53: un mensaje es una sola oportunidad aunque traiga varios RECOJO (antes salía una por solicitud)."""
    from django.utils import timezone

    from ventas.models import CambioEtapa, ConfigCRM, Oportunidad

    from .cotizacion import al_cargar_guia, cotizacion_de, crear_borrador
    if not isinstance(solicitudes, (list, tuple)):
        solicitudes = [solicitudes]
    medio = dict(Oportunidad.ORIGENES).get(origen, origen).lower()
    o, anotadas = None, set()
    for sol in solicitudes:
        if not sol.oportunidad_id:
            continue
        o = sol.oportunidad
        if o.pk not in anotadas:
            anotadas.add(o.pk)
            o.notas = f'{o.notas}\n---\nOtro mensaje por {medio}:\n{texto}'.strip()[:10000]
            o.save(update_fields=['notas'])
        if cotizacion_de(sol) is None:
            crear_borrador(sol, o)
        else:
            for g in sol.guias.all():
                al_cargar_guia(g)
    nuevas = [s for s in solicitudes if not s.oportunidad_id]
    if not nuevas:
        return o
    hoy = timezone.localdate()
    numeros = ', '.join(s.numero for s in nuevas)
    titulo = f'Solicitud de recojo {numeros}' if len(nuevas) == 1 else f'Solicitudes de recojo {numeros}'
    primera = nuevas[0]
    o = Oportunidad.objects.create(
        nombre=f'{titulo}: {primera.cliente.nombre}'[:150], tercero=primera.cliente,
        contacto=(primera.contacto or '')[:120], email=email[:254], telefono=telefono[:40], etapa='GANADA',
        fecha_cierre=hoy, origen=origen, responsable=ConfigCRM.actual().responsable_web,
        notas=f'{texto}\n(Recibida por {medio}: creó {titulo.lower()} del operador logístico)'.strip()[:10000])
    Oportunidad.objects.filter(pk=o.pk).update(cerrada_en=hoy)
    CambioEtapa.objects.create(oportunidad=o, de='', a='GANADA')
    for sol in nuevas:
        sol.oportunidad = o
        sol.save(update_fields=['oportunidad'])
    crear_borrador(primera, o)  # v1.117.21: con su cotización en borrador, una línea por guía (de todas)
    return o


# ---------------------------------------------------------------- WhatsApp
MEDIOS = {'image': 'una imagen', 'document': 'un documento', 'audio': 'un audio', 'video': 'un video',
          'sticker': 'un sticker'}


def whatsapp_a_solicitud(mensaje):
    """Mensaje de WhatsApp (webhook de Meta) -> Solicitud de recojo si el número es un celular autorizado. Devuelve la
    solicitud o None (sigue a la bandeja del CRM)."""
    telefono = mensaje.get('from', '')
    if not telefono or not activo():
        return None
    cliente = servicios.cliente_autorizado('CELULAR', telefono)
    if cliente is None:
        return None
    tipo = mensaje.get('type')
    aviso = ''
    if tipo == 'text':
        texto = mensaje.get('text', {}).get('body', '')
    elif tipo in MEDIOS:
        media = mensaje.get(tipo, {})
        texto = media.get('caption', '')
        archivo = media.get('filename') or ''
        aviso = f'Envió {MEDIOS[tipo]}{f" ({archivo})" if archivo else ""} por WhatsApp: véalo en el teléfono de ' \
                f'la empresa'
    elif tipo == 'interactive':
        i = mensaje.get('interactive', {})
        texto = (i.get('button_reply') or i.get('list_reply') or {}).get('title', '')
    elif tipo == 'button':
        texto = mensaje.get('button', {}).get('text', '')
    else:
        texto = ''
    with transaction.atomic():
        from .entrada import procesar_pedido  # v1.117.31: el mismo formato del pedido que por correo
        solicitudes = procesar_pedido(cliente.tercero, 'WHATSAPP', f'+{telefono.lstrip("+")}', '',
                                      texto or (f'({aviso})' if aviso else '(mensaje sin texto)'))
        for sol in solicitudes:
            if aviso:
                sol.avisos = '\n'.join(filter(None, [sol.avisos, aviso]))[:5000]
                sol.save(update_fields=['avisos'])
        al_crm(solicitudes, 'WHATSAPP', texto or aviso or '(mensaje sin texto)', telefono=f'+{telefono.lstrip("+")}')
    return solicitudes[0]
