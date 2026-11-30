"""Qué trae el QR que escanea el operador.

- La hoja de despacho de un consolidado (la imprime Ceiba): «CEIBA-OL|CONSOLIDADO|CL-000001|TOKEN».
- La guía electrónica del cliente: PENDIENTE DE VALIDAR con guías reales (validaciones del requerimiento, bloque 2).
  Se cree que el QR de la GRE lleva a un PDF de SUNAT. Mientras no se pruebe con 5 a 10 guías reales, el lector
  reconoce estos formatos y nunca inventa datos:
    · texto con barras «RUC|09|SERIE|NÚMERO|…» (como el QR de los comprobantes): identifica la guía;
    · un enlace (http…): se guarda tal cual. Si es el enlace de SUNAT de la GRE (v1.117.17), se descarga la guía y se
      leen sus datos (obtener_datos_de_enlace); si no se puede, la guía queda con «datos pendientes» hasta que llegue
      su XML por correo;
    · «SERIE-NÚMERO» suelto (ej. T001-123 o EG01-45): identifica la guía si ya se cargó.
- La guía transportista (31) del servicio de transporte: mismo formato con tipo 31."""
import contextlib
import re
import threading
import time
from urllib.parse import parse_qs, urlparse

PATRON_SERIE = re.compile(r'\b([A-Z0-9]{4})-0*(\d{1,8})\b')


class Lectura:
    """Resultado de interpretar el QR."""

    def __init__(self, texto, clase, ruc='', tipo='', serie='', numero='', url='', token=''):
        self.texto, self.clase = texto, clase
        self.ruc, self.tipo, self.serie, self.numero, self.url, self.token = ruc, tipo, serie, numero, url, token

    @property
    def identifica_guia(self):
        return bool(self.serie and self.numero)

    def __repr__(self):
        return f'<Lectura {self.clase} {self.ruc} {self.tipo} {self.serie}-{self.numero}>'


def interpretar(texto):
    texto = (texto or '').strip()
    if not texto:
        return Lectura('', 'VACIO')
    partes = [p.strip() for p in texto.split('|')]
    if len(partes) >= 4 and partes[0] == 'CEIBA-OL' and partes[1] == 'CONSOLIDADO':
        return Lectura(texto, 'CONSOLIDADO', serie='CL', numero=partes[2], token=partes[3] if len(partes) > 3 else '')
    if len(partes) >= 4 and re.fullmatch(r'\d{11}', partes[0]) and re.fullmatch(r'\d{2}', partes[1]) \
            and re.fullmatch(r'[A-Z0-9]{4}', partes[2].upper()) and partes[3].lstrip('0').isdigit():
        return Lectura(texto, 'GUIA', ruc=partes[0], tipo=partes[1], serie=partes[2].upper(),
                       numero=str(int(partes[3])))
    if texto.lower().startswith(('http://', 'https://')):
        lectura = Lectura(texto, 'ENLACE', url=texto)
        _datos_del_enlace(lectura)
        return lectura
    m = PATRON_SERIE.search(texto.upper())
    if m:
        ruc = re.search(r'\b(\d{11})\b', texto)
        return Lectura(texto, 'GUIA', ruc=ruc.group(1) if ruc else '', serie=m.group(1), numero=str(int(m.group(2))))
    return Lectura(texto, 'DESCONOCIDO')


def _datos_del_enlace(lectura):
    """Algunos enlaces llevan la serie y el número en los parámetros: se aprovechan sin descargar nada."""
    try:
        q = parse_qs(urlparse(lectura.url).query)
    except ValueError:
        return
    serie = (q.get('serie') or [''])[0].upper()
    numero = (q.get('numero') or q.get('correlativo') or [''])[0].lstrip('0')
    if re.fullmatch(r'[A-Z0-9]{4}', serie) and numero.isdigit():
        lectura.serie, lectura.numero = serie, numero
        lectura.ruc = ((q.get('ruc') or q.get('numRuc') or [''])[0])[:11]
        lectura.tipo = ((q.get('tipo') or q.get('codCpe') or ['09'])[0])[:2]


# ---------------------------------------------------------------- v1.117.17: datos de la guía desde el QR de SUNAT
# El QR de la representación impresa de la GRE lleva a SUNAT («…/gre/comprobantes/descargaqr?hashqr=…»), que devuelve
# la guía (PDF; si fuera el XML o un .zip con el XML, también se lee). Solo se descargan enlaces https de sunat.gob.pe
# (nunca otra dirección que venga en un QR), con tiempo y tamaño limitados. Lo que el PDF no trae claro queda
# pendiente: nunca se inventa. VALIDAR con 5 a 10 guías reales: el formato del PDF de SUNAT puede cambiar.
TIEMPO_SUNAT = 45  # v1.117.30: SUNAT a veces tarda más de 15 s en armar el PDF
TIEMPO_ESCANEO = 10  # v1.117.32: al escanear en el recojo no se hace esperar al operador (la guía queda pendiente)
FALLO_RECORDADO = 60  # s: si SUNAT no respondió, el «Confirmar» que sigue al escaneo no vuelve a esperarlo
MAX_BYTES = 5 * 1024 * 1024
_CACHE = {}  # url -> datos (el celular verifica y luego confirma: una sola descarga)
_FALLOS = {}  # url -> hora del último intento fallido
_local = threading.local()


@contextlib.contextmanager
def espera_sunat(segundos):
    """v1.117.32: lo máximo que se espera a SUNAT dentro del bloque (None: TIEMPO_SUNAT)."""
    antes = getattr(_local, 'tiempo', None)
    _local.tiempo = segundos
    try:
        yield
    finally:
        _local.tiempo = antes

MOTIVOS = [('VENTA SUJETA A CONFIRMACION', '14'), ('VENTA CON ENTREGA A TERCEROS', '03'), ('VENTA', '01'),
           ('COMPRA', '02'), ('TRASLADO ENTRE ESTABLECIMIENTOS', '04'), ('CONSIGNACION', '05'),
           ('DEVOLUCION', '06'), ('RECOJO DE BIENES TRANSFORMADOS', '07'), ('IMPORTACION', '08'),
           ('EXPORTACION', '09'), ('EMISOR ITINERANTE', '18'), ('ZONA PRIMARIA', '19'),
           ('TRASLADO DE BIENES PARA TRANSFORMACION', '17'), ('OTROS', '13')]


def es_enlace_sunat(url):
    try:
        u = urlparse(url or '')
    except ValueError:
        return False
    host = (u.hostname or '').lower()
    return u.scheme == 'https' and (host == 'sunat.gob.pe' or host.endswith('.sunat.gob.pe'))


def _descargar(url):
    """Bytes de lo que devuelve SUNAT (sin seguir redirecciones fuera de sunat.gob.pe) o None."""
    import urllib.request

    class SoloSunat(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, nueva):
            if not es_enlace_sunat(nueva):
                return None
            return super().redirect_request(req, fp, code, msg, headers, nueva)

    abridor = urllib.request.build_opener(SoloSunat)
    pedido = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 (Ceiba ERP)',
                                                  'Accept': 'application/pdf,application/xml,*/*'})
    with abridor.open(pedido, timeout=getattr(_local, 'tiempo', None) or TIEMPO_SUNAT) as r:
        datos = r.read(MAX_BYTES + 1)
    return datos if len(datos) <= MAX_BYTES else None


def obtener_datos_de_enlace(url):
    """dict con los datos de la guía (mismas claves que el XML, más 'completos') desde el enlace de SUNAT del QR, o
    None si no es de SUNAT, no se pudo descargar o no se reconoce."""
    if not es_enlace_sunat(url):
        return None
    if url in _CACHE:
        return _CACHE[url]
    if time.monotonic() - _FALLOS.get(url, -FALLO_RECORDADO) < FALLO_RECORDADO:
        return None
    import logging
    try:
        contenido = _descargar(url)
    except Exception as exc:  # sin señal, SUNAT caído, enlace vencido: la guía espera su XML
        logging.getLogger(__name__).warning('QR de SUNAT: no se pudo descargar la guía (%s)', exc)
        _FALLOS[url] = time.monotonic()
        if len(_FALLOS) > 200:
            _FALLOS.pop(next(iter(_FALLOS)))
        return None
    datos = leer_documento(contenido) if contenido else None
    if datos is not None:
        # v1.117.29: el documento tal cual lo dio SUNAT, para guardarlo en la guía como sustento
        datos['documento'] = contenido
        datos['documento_ext'] = 'zip' if contenido[:2] == b'PK' else 'xml' if contenido.lstrip()[:1] == b'<' \
            else 'pdf'
        _CACHE[url] = datos
        if len(_CACHE) > 200:
            _CACHE.pop(next(iter(_CACHE)))
    return datos


def leer_documento(contenido):
    """La guía que devolvió SUNAT: PDF, XML o .zip con el XML."""
    import io
    import zipfile
    from . import xml_guias
    if contenido[:2] == b'PK':
        try:
            with zipfile.ZipFile(io.BytesIO(contenido)) as z:
                xml = next((n for n in z.namelist() if n.lower().endswith('.xml')), None)
                contenido = z.read(xml) if xml else b''
        except zipfile.BadZipFile:
            return None
    if contenido.lstrip()[:1] == b'<':
        try:
            datos = xml_guias.leer(contenido)
        except xml_guias.ErrorXML:
            return None
        datos['completos'] = True
        return datos
    if contenido[:5] == b'%PDF-':
        return leer_pdf(contenido)
    return None


def _sin_tildes(texto):
    import unicodedata
    return ''.join(c for c in unicodedata.normalize('NFD', texto) if unicodedata.category(c) != 'Mn')


def _texto_pdf(contenido, disposicion=False):
    """Texto del PDF. disposicion=True: respeta la posición en la página (v1.117.29: en el PDF de SUNAT el texto
    corrido deja los valores antes que sus etiquetas, en dos columnas)."""
    import io
    from pypdf import PdfReader
    try:
        lector = PdfReader(io.BytesIO(contenido))
        if disposicion:
            return '\n'.join((p.extract_text(extraction_mode='layout') or '') for p in lector.pages[:5])
        return '\n'.join((p.extract_text() or '') for p in lector.pages[:5])
    except Exception:
        return ''


def _fecha_pdf(texto):
    from datetime import date
    m = re.search(r'(\d{2})[/-](\d{2})[/-](\d{4})', texto or '')
    if not m:
        return None
    try:
        return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    except ValueError:
        return None


def ubigeo_de_texto(direccion):
    """Ubigeo INEI cuyo departamento, provincia y distrito aparecen en la dirección (el distrito más largo gana:
    «Veintiséis de Octubre» antes que «Piura»). '' si no se reconoce."""
    from core import ubigeo
    m = re.search(r'\b(\d{6})\b', direccion or '')
    if m and ubigeo.existe(m.group(1)):
        return m.group(1)
    texto = ' ' + re.sub(r'[^A-Z0-9]+', ' ', _sin_tildes(direccion or '').upper()) + ' '
    mejor, largo = '', 0
    for codigo, (dep, prov, dist) in ubigeo.tabla().items():
        nombres = [' ' + re.sub(r'[^A-Z0-9]+', ' ', _sin_tildes(x).upper()).strip() + ' ' for x in (dep, prov, dist)]
        if all(n in texto for n in nombres) and len(nombres[2]) > largo:
            mejor, largo = codigo, len(nombres[2])
    return mejor


def _tramo(texto, etiqueta, fin):
    """Lo que sigue a la etiqueta hasta la próxima etiqueta conocida."""
    m = re.search(etiqueta + r'\s*:?\s*(.+?)\s*(?=' + fin + r'|$)', texto, re.I | re.S)
    return re.sub(r'\s+', ' ', m.group(1)).strip(' :-') if m else ''


ETIQUETAS = (r'Punto\s+de\s+partida|Punto\s+de\s+llegada|Datos\s+del|Destinatario|Motivo|Modalidad|Peso\s+bruto|'
             r'N[uú]mero\s+de\s+bultos|Cantidad\s+de\s+bultos|Fecha\s+de|Bienes\s+por\s+transportar|Indicador|'
             r'Observaci[oó]n|Unidad\s+de\s+medida|Documentos?\s+relacionados?|Representaci[oó]n')


def _columna(lineas, planas, etiqueta):
    """Valor de una etiqueta según la disposición de la página: lo que sigue en su línea (hasta la otra columna) y
    las líneas de abajo que siguen en la misma columna (direcciones en varias líneas)."""
    patron = re.compile(etiqueta + r'\s*:?[ \t]*', re.I)
    for i, plana in enumerate(planas):
        m = patron.search(plana)
        if not m:
            continue
        col = m.end()
        linea = lineas[i] if len(lineas[i]) == len(plana) else plana
        partes = [re.split(r'\s{3,}', linea[col:].strip())[0]] if linea[col:].strip() else []
        for j in range(i + 1, len(lineas)):
            sig = lineas[j] if len(lineas[j]) == len(planas[j]) else planas[j]
            if not sig.strip():
                continue
            if col < 2 or sig[:col - 1].strip() or not sig[col - 1:].strip() or not partes:
                break
            partes.append(re.split(r'\s{3,}', sig.strip())[0])
        return re.sub(r'\s+', ' ', ' '.join(partes)).strip(' :-')
    return ''


UNIDADES_PDF = {'UNIDAD': 'NIU', 'UNIDADES': 'NIU', 'CAJA': 'BX', 'CAJAS': 'BX', 'KILOGRAMO': 'KGM',
                'KILOGRAMOS': 'KGM', 'PAQUETE': 'PK', 'BOLSA': 'BG', 'DOCENA': 'DZN', 'LITRO': 'LTR', 'METRO': 'MTR',
                'MILLAR': 'MIL', 'ROLLO': 'RO', 'JUEGO': 'SET', 'PAR': 'PR', 'GALON': 'GLL', 'TONELADA': 'TNE'}
DOC_DESTINATARIO = (r'(?:-\s*)?(REGISTRO\s+UNICO\s+DE\s+CONTRIBUYENTES|DOCUMENTO\s+NACIONAL\s+DE\s+IDENTIDAD|'
                    r'CARNET\s+DE\s+EXTRANJERIA|PASAPORTE|RUC|DNI|C\.?E\.?)\s*(?:N[^\w\s]?|NRO\.?|NUMERO)?\s*:?\s*'
                    r'(\d{8,12})')


def leer_pdf(contenido):
    """Datos de la guía desde el PDF de SUNAT. v1.117.29: se lee según la disposición de la página (etiqueta y valor
    en la misma línea o en la misma columna); si no se puede, como texto corrido. Lo que no se encuentra queda vacío
    (el PDF de SUNAT no trae el número de bultos: queda en 0 hasta completarlo)."""
    disp = _texto_pdf(contenido, disposicion=True)
    if disp.strip():
        datos = _leer_disposicion(disp)
        if datos is not None:
            return datos
    return _leer_corrido(contenido)


def _leer_disposicion(texto):
    lineas = [x.rstrip() for x in texto.splitlines()]
    planas = [_sin_tildes(x) for x in lineas]
    plano = '\n'.join(planas)
    ruc = re.search(r'R\.?U\.?C\.?\s*(?:N[^\w\s]?)?\s*:?\s*(\d{11})', plano, re.I)
    sn = re.search(r'N[^\w\s]?\s*([A-Z][A-Z0-9]{3})\s*[-–]\s*0*(\d{1,8})\b', plano) or \
        re.search(r'\b([A-Z][A-Z0-9]{3})\s*[-–]\s*(?:N[^\w\s]*\s*)?0*(\d{1,8})\b', plano)
    if not (ruc and sn):
        return None
    col = lambda etiqueta: _columna(lineas, planas, etiqueta)  # noqa: E731
    # remitente: lo que está a la izquierda del RUC en su línea (o la línea de arriba)
    n_linea = plano.count('\n', 0, ruc.start())
    pos = ruc.start() - (plano.rfind('\n', 0, ruc.start()) + 1)
    base = lineas[n_linea] if len(lineas[n_linea]) == len(planas[n_linea]) else planas[n_linea]
    trozos = [p for p in re.split(r'\s{3,}', base[:pos].strip()) if p]
    if not trozos:
        arriba = next((x for x in reversed(lineas[:n_linea]) if x.strip()), '')
        trozos = [p for p in re.split(r'\s{3,}', arriba.strip()) if p]
    nombre_emisor = (trozos[-1] if trozos else '')[:200]
    motivo_txt = _sin_tildes(col(r'Motivo\s+de(?:l)?\s+traslado')).upper()
    motivo = next((c for nombre, c in MOTIVOS if nombre in motivo_txt), '13' if motivo_txt else '')
    dest = col(r'(?:Datos\s+del\s+)?Destinatario')
    dest_doc = re.search(DOC_DESTINATARIO, _sin_tildes(dest), re.I)
    dest_nombre = dest
    if dest_doc:  # «Mall Iquitos - REGISTRO ÚNICO DE CONTRIBUYENTES N° 2050…» o «RUC 2048… - DISTRIBUIDORA …»
        dest_nombre = dest[:dest_doc.start()].strip(' -:,') or dest[dest_doc.end():]
    dest_nombre = re.sub(r'\b(Raz[oó]n\s+social|Apellidos\s+y\s+nombres|Denominaci[oó]n)\b\s*:?', '', dest_nombre,
                         flags=re.I)
    peso_txt = col(r'Peso\s+bruto\s+total(?:\s+de\s+la\s+carga)?') or col(r'Peso\s+bruto')
    m_peso = re.search(r'(\d[\d.,]*)', re.sub(r'\(\w+\)', '', peso_txt))
    m_unidad = re.search(r'\((\w+)\)', peso_txt)
    unidad = (col(r'Unidad\s+de\s+medida\s+del\s+peso\s+bruto') or (m_unidad.group(1) if m_unidad else '')
              or 'KGM').upper()[:3]
    bultos = re.search(r'(?:N[uú]mero|Cantidad)\s+de\s+bultos(?:\s+o\s+pallets)?\s*:?\s*(\d+)', plano, re.I)
    partida = col(r'Punto\s+de\s+partida')
    llegada = col(r'Punto\s+de\s+llegada')
    from decimal import Decimal, InvalidOperation
    try:
        valor_peso = Decimal(m_peso.group(1).replace(',', '')) if m_peso else Decimal('0')
    except InvalidOperation:
        valor_peso = Decimal('0')
    items = []
    for linea in lineas:  # «1  NO  0000011309  …  0000011309 - CARTUCHERA LUCK AZUL  UNIDAD  3.00»
        if not re.match(r'\s*\d{1,4}\s+(?:SI|NO)\s+\S', linea):
            continue
        partes = re.split(r'\s{2,}', linea.strip())
        if len(partes) < 5 or not re.fullmatch(r'[\d.,]+', partes[-1]):
            continue
        codigo, descripcion = partes[2], partes[-3]
        descripcion = re.sub(r'^' + re.escape(codigo) + r'\s*-\s*', '', descripcion)
        unidad_item = _sin_tildes(partes[-2]).upper()
        items.append({'descripcion': descripcion[:250], 'codigo': codigo[:30],
                      'cantidad': partes[-1].replace(',', ''),
                      'unidad': UNIDADES_PDF.get(unidad_item, unidad_item[:3] or 'NIU')})
    datos = {
        'tipo': '09', 'serie': sn.group(1).upper(), 'numero': str(int(sn.group(2))),
        'emisor_ruc': ruc.group(1), 'emisor_nombre': nombre_emisor,
        'fecha_emision': _fecha_pdf(col(r'Fecha\s+(?:y\s+hora\s+)?de\s+emision')),
        'fecha_traslado': _fecha_pdf(col(r'Fecha\s+de\s+(?:inicio\s+de(?:l)?\s+traslado|entrega\s+de\s+bienes\s+al\s+'
                                         r'transportista)')),
        'motivo_traslado': motivo,
        'destinatario_tipo_doc': ('6' if len(dest_doc.group(2)) == 11 else '1') if dest_doc else '',
        'destinatario_doc': dest_doc.group(2) if dest_doc else '',
        'destinatario_nombre': re.sub(r'\s+', ' ', dest_nombre).strip(' :-,')[:200],
        'partida_direccion': partida[:250], 'partida_ubigeo': ubigeo_de_texto(partida),
        'llegada_direccion': llegada[:250], 'llegada_ubigeo': ubigeo_de_texto(llegada),
        'peso': valor_peso, 'unidad_peso': {'KG': 'KGM'}.get(unidad, unidad),
        'bultos': int(bultos.group(1)) if bultos else 0, 'items': items,
    }
    datos['completos'] = bool(datos['llegada_direccion'] and datos['llegada_ubigeo'] and datos['partida_direccion']
                              and datos['peso'] > 0)
    return datos


def _leer_corrido(contenido):
    """Lectura anterior (texto corrido), por si el PDF no se puede leer según su disposición."""
    texto = _texto_pdf(contenido)
    if not texto.strip():
        return None  # PDF de imagen: sin texto que leer
    plano = _sin_tildes(texto)
    ruc = re.search(r'R\.?U\.?C\.?\s*(?:N[°ºo.]*)?\s*:?\s*(\d{11})', plano, re.I)
    sn = re.search(r'\b([A-Z][A-Z0-9]{3})\s*[-–]\s*(?:N[°ºo.]*\s*)?0*(\d{1,8})\b', plano)
    if not (ruc and sn):
        return None
    motivo_txt = _sin_tildes(_tramo(plano, r'Motivo\s+(?:de(?:l)?\s+)?traslado', ETIQUETAS)).upper()
    motivo = next((c for nombre, c in MOTIVOS if nombre in motivo_txt), '13' if motivo_txt else '')
    dest = _tramo(plano, r'(?:Datos\s+del\s+)?Destinatario', ETIQUETAS)
    dest_doc = re.search(r'(RUC|DNI|CE|C\.E\.|PASAPORTE)?\s*(?:N[°ºo.]*)?\s*:?\s*(\d{8,11})', dest, re.I)
    dest_nombre = dest
    if dest_doc:
        dest_nombre = (dest[:dest_doc.start()] + ' ' + dest[dest_doc.end():])
    dest_nombre = re.sub(r'\b(RUC|DNI|Raz[oó]n\s+social|Apellidos\s+y\s+nombres|Denominaci[oó]n)\b\s*:?', '',
                         dest_nombre, flags=re.I)
    peso = re.search(r'Peso\s+bruto[^:\d]*(?:\((\w+)\))?\s*:?\s*([\d.,]+)\s*(KGM|KG|TNE)?', plano, re.I)
    bultos = re.search(r'(?:N[uú]mero|Cantidad)\s+de\s+bultos(?:\s+o\s+pallets)?\s*:?\s*(\d+)', plano, re.I)
    partida = _tramo(texto, r'Punto\s+de\s+partida', ETIQUETAS)
    llegada = _tramo(texto, r'Punto\s+de\s+llegada', ETIQUETAS)
    nombre_emisor = ''
    antes = plano[:ruc.start()].strip().splitlines()
    if antes:
        nombre_emisor = antes[-1].strip()[:200]
    from decimal import Decimal, InvalidOperation
    try:
        valor_peso = Decimal((peso.group(2) if peso else '0').replace(',', ''))
    except InvalidOperation:
        valor_peso = Decimal('0')
    tipo_doc = ''
    if dest_doc:
        tipo_doc = '6' if len(dest_doc.group(2)) == 11 else '1'
    datos = {
        'tipo': '09', 'serie': sn.group(1).upper(), 'numero': str(int(sn.group(2))),
        'emisor_ruc': ruc.group(1), 'emisor_nombre': nombre_emisor,
        'fecha_emision': _fecha_pdf(_tramo(plano, r'Fecha\s+(?:y\s+hora\s+)?de\s+emision', ETIQUETAS)),
        'fecha_traslado': _fecha_pdf(_tramo(plano, r'Fecha\s+(?:de\s+)?inicio\s+(?:de(?:l)?\s+)?traslado', ETIQUETAS)),
        'motivo_traslado': motivo,
        'destinatario_tipo_doc': tipo_doc, 'destinatario_doc': dest_doc.group(2) if dest_doc else '',
        'destinatario_nombre': re.sub(r'\s+', ' ', dest_nombre).strip(' :-,')[:200],
        'partida_direccion': partida[:250], 'partida_ubigeo': ubigeo_de_texto(partida),
        'llegada_direccion': llegada[:250], 'llegada_ubigeo': ubigeo_de_texto(llegada),
        'peso': valor_peso, 'unidad_peso': {'KG': 'KGM'}.get(u := ((peso.group(1) or peso.group(3) or 'KGM') if peso
                                                              else 'KGM').upper()[:3], u),
        'bultos': int(bultos.group(1)) if bultos else 0, 'items': [],
    }
    datos['completos'] = bool(datos['llegada_direccion'] and datos['llegada_ubigeo'] and datos['partida_direccion']
                              and datos['peso'] > 0)
    return datos


# ---------------------------------------------------------------- v1.117.31: el QR que viene dentro del PDF adjunto
# SUNAT no atiende la descarga del QR desde servidores fuera del Perú: las guías llegan como adjuntos del pedido y
# el QR se lee del PDF al recibirlo (zxing-cpp). Así, al escanear la guía en el recojo, su enlace ya identifica la
# guía cargada (GuiaCliente.qr_texto) sin descargar nada.
MAX_PIXELES = 40_000_000


def _gris(imagen):
    """(ancho, alto, bytes en escala de grises) de una imagen del PDF, o None si su formato no se puede leer sin
    librerías de imágenes (JPEG, paletas, CMYK)."""
    filtro = imagen.get('/Filter')
    filtros = [str(f) for f in filtro] if isinstance(filtro, list) else [str(filtro)] if filtro else []
    if any(f in ('/DCTDecode', '/JPXDecode', '/JBIG2Decode', '/CCITTFaxDecode') for f in filtros):
        return None
    ancho, alto = int(imagen.get('/Width', 0)), int(imagen.get('/Height', 0))
    if not ancho or not alto or ancho * alto > MAX_PIXELES:
        return None
    bits = int(imagen.get('/BitsPerComponent', 1 if imagen.get('/ImageMask') else 8))
    espacio = imagen.get('/ColorSpace')
    espacio = str(espacio) if not isinstance(espacio, list) else ''
    datos = imagen.get_data()
    if bits == 1:
        fila = (ancho + 7) // 8
        if len(datos) < fila * alto:
            return None
        decode = imagen.get('/Decode')
        invertir = bool(decode) and float(decode[0]) == 1
        claro, oscuro = (0, 255) if invertir else (255, 0)
        px = bytearray(ancho * alto)
        for y in range(alto):
            r = datos[y * fila:(y + 1) * fila]
            base = y * ancho
            for x in range(ancho):
                px[base + x] = claro if (r[x >> 3] >> (7 - (x & 7))) & 1 else oscuro
        return ancho, alto, bytes(px)
    if bits != 8:
        return None
    if espacio == '/DeviceGray' and len(datos) >= ancho * alto:
        return ancho, alto, bytes(datos[:ancho * alto])
    if espacio == '/DeviceRGB' and len(datos) >= ancho * alto * 3:
        return ancho, alto, bytes((datos[i] * 30 + datos[i + 1] * 59 + datos[i + 2] * 11) // 100
                                  for i in range(0, ancho * alto * 3, 3))
    return None


def _imagenes(recursos, profundidad=0):
    if recursos is None or profundidad > 3:
        return
    xobjetos = recursos.get('/XObject')
    if xobjetos is None:
        return
    for _, ref in xobjetos.get_object().items():
        obj = ref.get_object()
        if obj.get('/Subtype') == '/Image':
            yield obj
        elif obj.get('/Subtype') == '/Form':
            yield from _imagenes(obj.get('/Resources'), profundidad + 1)


def qr_de_pdf(contenido):
    """Textos de los QR que trae el PDF (primero los enlaces de SUNAT). [] si no hay o no se pueden leer."""
    import io
    import logging
    try:
        import zxingcpp
        from pypdf import PdfReader
        lector = PdfReader(io.BytesIO(contenido))
    except Exception:  # noqa: BLE001  (PDF dañado o falta la librería: la guía se elige de la lista)
        logging.getLogger(__name__).warning('No se pudo abrir el PDF para leer su QR', exc_info=True)
        return []
    textos = []
    for pagina in lector.pages[:5]:
        try:
            imagenes = list(_imagenes(pagina.get('/Resources')))
        except Exception:  # noqa: BLE001
            continue
        for imagen in imagenes:
            try:
                gris = _gris(imagen)
            except Exception:  # noqa: BLE001
                gris = None
            if gris is None:
                continue
            ancho, alto, px = gris
            margen = max(8, ancho // 10)  # zona en blanco alrededor: zxing la necesita
            total = ancho + 2 * margen
            lienzo = bytearray(b'\xff' * (total * (alto + 2 * margen)))
            for y in range(alto):
                inicio = (y + margen) * total + margen
                lienzo[inicio:inicio + ancho] = px[y * ancho:(y + 1) * ancho]
            vista = memoryview(bytes(lienzo)).cast('B', (alto + 2 * margen, total))
            try:
                leidos = zxingcpp.read_barcodes(vista, formats=zxingcpp.BarcodeFormat.QRCode)
            except Exception:  # noqa: BLE001
                continue
            textos += [b.text.strip() for b in leidos if b.text and b.text.strip() not in textos]
    return sorted(textos, key=lambda t: not es_enlace_sunat(t))
